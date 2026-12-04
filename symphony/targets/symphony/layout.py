"""Place a loop's sole backedge test after its latch when edge copies coalesce."""

from dataclasses import replace

from ...middle.analysis.cfg import build_cfg
from ...middle.analysis.dominance import build_dominator_tree, find_natural_loops
from ...middle.ir import INVERT_COMPARISON, BasicBlock, Instruction
from ...middle.ssa.optimizations import enabled
from ...middle.ssa.sccp import _fold_binary
from ...middle.ssa.value_numbering import affine_word_values


CONDITIONAL = ("branch_if", "cbranch_if")


def backedge_layout(function, registers):
    return layout_backedges(function, registers).instructions


def layout_backedges(function, registers):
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
    if enabled("unsigned_stride_loop_rotation"):
        while _rotate_unsigned_stride_loop(laid_out):
            pass
    return laid_out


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
        known_entry = len(operands) == 2 and _fold_binary(operator, *operands, branch.type) == 0
        if (
            not known_entry and enabled("affine_loop_entry_tests")
            and branch.type.size == 4 and operator in ("==", "!=")
        ):
            def unique(value):
                items = definitions.get(value, ())
                return items[0] if len(items) == 1 else None

            affine, _, _ = affine_word_values(unique)

            def incoming(value):
                item = values.get(value)
                if item is not None and item.op == "copy":
                    return affine(item.args[0])
                return affine(value)

            left, right = map(incoming, branch.args)
            # After SSA destruction, a leaf with multiple definitions
            # could change between the preheader and the comparison.
            stable = all(
                (leaf := unique(value)) is not None
                and leaf.op in ("local_addr", "global_addr", "param")
                for value, _ in left[1]
            )
            if stable and left[1] == right[1]:
                known_entry = (left[0] != right[0]) if operator == "==" else (left[0] == right[0])
        if not known_entry:
            continue
        header.instructions.pop()
        latch.instructions[-1] = replace(
            branch, extra=(INVERT_COMPARISON[operator], body.label),
        )
        return True
    return False

def _positive_shift_entry(cfg, header, latch, value, definitions):
    """Prove the incoming shift value from a bounded positive outer IV."""
    entries = [p for p in header.predecessors if p != latch.label]
    if len(entries) != 1:
        return False
    incoming = cfg.by_label[entries[0]]
    copy = next((item for item in reversed(incoming.instructions) if item.dst == value), None)
    if copy is None or copy.op != "copy":
        return False
    source = copy.args[0]

    def unique(value):
        items = definitions.get(value, ())
        return items[0] if len(items) == 1 else None

    writes = definitions.get(source, ())
    if len(writes) != 2 or any(item.op != "copy" for item in writes):
        return False
    initial, step_copy = writes
    if (item := unique(initial.args[0])) is None or item.op != "const":
        initial, step_copy = step_copy, initial
    initial_value = unique(initial.args[0])
    update = unique(step_copy.args[0])
    if (
        initial_value is None or initial_value.op != "const" or initial_value.extra <= 0
        or update is None or update.op != "binary" or update.extra != "+"
        or update.args[0] != source or update.type != initial.type or update.type.size != 4
    ):
        return False
    step = unique(update.args[1])
    if step is None or step.op != "const" or step.extra <= 0:
        return False
    dominators = build_dominator_tree(cfg)
    for loop in find_natural_loops(dominators):
        if incoming.label not in loop.blocks or len(loop.back_edges) != 1:
            continue
        backedge, head = next(iter(loop.back_edges))
        tail = cfg.by_label[backedge]
        test = tail.terminator()
        if (
            not any(item is step_copy for item in tail.instructions)
            or test is None or test.op != "cbranch_if" or test.extra[0] != "<"
            or test.args[0] != source or test.type != update.type
            or cfg.label_blocks.get(test.extra[1], test.extra[1]) != head
        ):
            continue
        initial_block = next(
            block.label for block in cfg.blocks
            if any(item is initial for item in block.instructions)
        )
        if initial_block in loop.blocks or not dominators.dominates(initial_block, head):
            continue
        bound = unique(test.args[1])
        if bound is None or bound.op != "const" or bound.extra <= 0:
            continue
        limit = (1 << (31 if update.type.signed else 32)) - 1
        if max(initial_value.extra, bound.extra - 1) + step.extra <= limit:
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
        if enabled("positive_shift_countdown_entry") and _positive_shift_entry(
            cfg, header, latch, value, definitions,
        ):
            header.instructions.pop()
        else:
            header.instructions[-1] = Instruction("jump", extra=test_label)
        latch.instructions.pop()
        function.blocks.insert(exit_index, BasicBlock(
            test_label, [replace(branch, extra=(True, body.label))],
        ))
        return True
    return False


def _rotate_unsigned_stride_loop(function):
    """Share an unsigned stride loop’s entry and backedge test."""
    cfg = build_cfg(function)
    definitions = {}
    for block in cfg.blocks:
        for item in block.instructions:
            if item.dst is not None:
                definitions.setdefault(item.dst, []).append(item)

    loops = {loop.header: loop for loop in find_natural_loops(build_dominator_tree(cfg))}
    for index, header in enumerate(cfg.blocks[:-2]):
        branch = header.terminator()
        if (
            branch is None or branch.op != "cbranch_if" or branch.extra[0] != ">="
            or branch.type.size != 4 or branch.type.signed
            or any(item.op != "label" for item in header.instructions[:-1])
        ):
            continue
        exit_label = cfg.label_blocks.get(branch.extra[1], branch.extra[1])
        exit_index = cfg.index_of(exit_label)
        if exit_index <= index + 1:
            continue
        body = cfg.blocks[index + 1:exit_index]
        latch = body[-1]
        jump = latch.terminator()
        loop = loops.get(header.label)
        if (
            jump is None or jump.op != "jump" or latch.successors != [header.label]
            or loop is None or loop.back_edges != {(latch.label, header.label)}
            or loop.blocks != {header.label, *(block.label for block in body)}
            or not any(item.op == "store" for block in body for item in block.instructions)
        ):
            continue
        cursor, bound = branch.args
        if any(item.dst == bound for block in body for item in block.instructions):
            continue
        update = next((item for item in reversed(latch.instructions) if item.dst == cursor), None)
        if update is None:
            continue
        if update.op == "copy":
            sources = definitions.get(update.args[0], ())
            if len(sources) != 1 or not any(sources[0] is item for item in latch.instructions):
                continue
            update = sources[0]
        if update.op != "binary" or update.extra != "+" or update.args[0] != cursor:
            continue
        step = definitions.get(update.args[1], ())
        if len(step) != 1 or step[0].op != "const" or not 0 < step[0].extra <= 0xFFFF:
            continue

        test_label = header.label + ".bottom_test"
        while test_label in cfg.by_label or test_label in cfg.label_blocks:
            test_label += "_"
        header.instructions[-1] = Instruction("jump", extra=test_label)
        latch.instructions.pop()
        function.blocks.insert(exit_index, BasicBlock(
            test_label, [replace(branch, extra=("<", body[0].label))],
        ))
        return True
    return False
