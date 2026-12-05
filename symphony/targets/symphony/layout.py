"""Place a loop's sole backedge test after its latch when edge copies coalesce."""

from dataclasses import replace

from ...middle.analysis.cfg import build_cfg
from ...middle.ir import INVERT_COMPARISON, BasicBlock, Instruction


CONDITIONAL = ("branch_if", "cbranch_if")


def backedge_layout(function, registers):
    """Return a machine-only layout without changing the allocated IR.

    SSA destruction can put a conditional test before the body, even though
    only the latch can reach it. Its continuing edge then passes through a
    copy trampoline. Once allocation makes those copies no-ops, put the test
    directly after the latch and branch backward to the body. The exit keeps
    its own edge and can still perform any copies it needs.
    """
    laid_out = replace(function, blocks=[
        BasicBlock(block.label, list(block.instructions)) for block in function.blocks
    ])
    while _place_backedge_test(laid_out, registers):
        pass
    return laid_out.instructions


def _place_backedge_test(function, registers):
    cfg = build_cfg(function)
    for index, test in enumerate(cfg.blocks[1:-2], 1):
        branch = test.terminator()
        if branch is None or branch.op not in CONDITIONAL or len(test.predecessors) != 1:
            continue
        bridge, body = cfg.blocks[index + 1:index + 3]
        exit_label = cfg.label_blocks.get(branch.extra[1], branch.extra[1])
        if bridge.label == exit_label or bridge.predecessors != [test.label]:
            continue
        jump = bridge.terminator()
        if jump is None or jump.op != "jump" or bridge.successors != [body.label]:
            continue
        if any(
            item.op != "label" and (
                item.op != "copy" or item.dst not in registers
                or registers[item.dst] != registers.get(item.args[0])
            )
            for item in bridge.instructions[:-1]
        ):
            continue
        latch = cfg.by_label[test.predecessors[0]]
        latch_jump = latch.terminator()
        if (
            cfg.index_of(latch.label) < index + 2
            or latch_jump is None or latch_jump.op != "jump"
            or latch.successors != [test.label]
        ):
            continue

        condition = branch.extra[0]
        inverted = not condition if branch.op == "branch_if" else INVERT_COMPARISON[condition]
        test.instructions[-1] = replace(branch, extra=(inverted, body.label))
        latch.instructions.pop()
        bridge.instructions = [Instruction("jump", extra=exit_label)]

        previous = cfg.blocks[index - 1]
        previous_jump = previous.terminator()
        if (
            previous_jump is not None and previous_jump.op == "jump"
            and previous.successors == [body.label]
        ):
            # The preheader now falls directly into the body.
            previous.instructions.pop()
        function.blocks = []
        for block in cfg.blocks:
            if block is test or block is bridge:
                continue
            function.blocks.append(block)
            if block is latch:
                function.blocks.append(test)
                next_index = cfg.index_of(latch.label) + 1
                if next_index == len(cfg.blocks) or cfg.blocks[next_index].label != exit_label:
                    function.blocks.append(bridge)
        return True
    return False
