"""Place a loop's sole backedge test after its latch when edge copies coalesce."""

from dataclasses import replace

from ...middle.analysis.cfg import build_cfg
from ...middle.ir import INVERT_COMPARISON, BasicBlock, Instruction
from ...middle.ssa.optimizations import enabled
from ...middle.ssa.sccp import _fold_binary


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
    if enabled("known_entry_loop_rotation"):
        while _rotate_known_entry_loop(laid_out):
            pass
    if enabled("shift_countdown_loop_rotation"):
        while _rotate_shift_countdown(laid_out):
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

def _rotate_known_entry_loop(function):
    """Relocate a test to its latch if the preheader proves the entry edge."""
    cfg = build_cfg(function)
    # Once SSA is destroyed, only a unique global definition or a definition
    # in the preheader can establish the incoming value.
    definitions = {}
    for block in cfg.blocks:
        for item in block.instructions:
            if item.dst is not None:
                definitions.setdefault(item.dst, []).append(item)

    for index in range(1, len(cfg.blocks) - 2):
        preheader, header, body = cfg.blocks[index - 1:index + 2]
        branch = header.terminator()
        if (
            branch is None or branch.op != "cbranch_if"
            or any(item.op != "label" for item in header.instructions[:-1])
            or len(header.predecessors) != 2 or preheader.label not in header.predecessors
            or preheader.successors != [header.label]
        ):
            continue
        operator, target = branch.extra
        exit_label = cfg.label_blocks.get(target, target)
        exit_index = cfg.index_of(exit_label)
        if exit_index <= index + 2:
            continue
        latch = cfg.blocks[exit_index - 1]
        jump = latch.terminator()
        if (
            latch.label not in header.predecessors or jump is None or jump.op != "jump"
            or latch.successors != [header.label]
        ):
            continue

        values = {item.dst: item for item in preheader.instructions if item.dst is not None}
        operands = []
        for value in branch.args:
            seen = set()
            while value not in seen:
                seen.add(value)
                item = values.get(value)
                if item is None:
                    candidates = definitions.get(value, ())
                    item = candidates[0] if len(candidates) == 1 else None
                if item is None or item.op != "copy":
                    break
                value = item.args[0]
                if len(definitions.get(value, ())) != 1:
                    item = None
                    break
            else:
                item = None
            if item is None or item.op != "const":
                break
            operands.append(item.extra)
        if len(operands) != 2 or _fold_binary(operator, *operands, branch.type) != 0:
            continue
        header.instructions.pop()
        latch.instructions[-1] = replace(
            branch, extra=(INVERT_COMPARISON[operator], body.label),
        )
        return True
    return False

def _rotate_shift_countdown(function):
    """Use one bottom test for a shift-to-zero loop, including zero trips."""
    cfg = build_cfg(function)
    definitions = {}
    for block in cfg.blocks:
        for item in block.instructions:
            if item.dst is not None:
                definitions.setdefault(item.dst, []).append(item)
    for index, header in enumerate(cfg.blocks[:-2]):
        branch = header.terminator()
        if (
            branch is None or branch.op != "branch_if" or branch.extra[0]
            or any(item.op != "label" for item in header.instructions[:-1])
        ):
            continue
        target = branch.extra[1]
        exit_index = cfg.index_of(cfg.label_blocks.get(target, target))
        if exit_index <= index + 2:
            continue
        latch = cfg.blocks[exit_index - 1]
        jump = latch.terminator()
        if jump is None or jump.op != "jump" or latch.successors != [header.label]:
            continue
        value = branch.args[0]
        update = next((item for item in reversed(latch.instructions) if item.dst == value), None)
        if update is None:
            continue
        if update.op == "copy":
            sources = definitions.get(update.args[0], ())
            if len(sources) != 1:
                continue
            update = sources[0]
        if update.op != "binary" or update.extra != ">>" or update.args[0] != value:
            continue
        counts = definitions.get(update.args[1], ())
        if len(counts) != 1 or counts[0].op != "const" or counts[0].extra != 1:
            continue
        # The existing guard jumps to the shared test, not into the body.
        # This leaves its zero-trip behavior intact and avoids duplicating cmp.
        test_label = header.label + ".bottom_test"
        while test_label in cfg.by_label or test_label in cfg.label_blocks:
            test_label += "_"
        body = cfg.blocks[index + 1]
        header.instructions[-1] = Instruction("jump", extra=test_label)
        latch.instructions.pop()
        function.blocks.insert(exit_index, BasicBlock(
            test_label, [replace(branch, extra=(True, body.label))],
        ))
        return True
    return False
