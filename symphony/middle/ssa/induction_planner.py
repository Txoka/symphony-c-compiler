"""Compare complete induction forms with setup, loop work and live ranges."""

from copy import deepcopy

from ..analysis.cfg import build_cfg
from ..analysis.dominance import build_dominator_tree, find_natural_loops
from ..analysis.profitability import live_pressure_by_block
from ..analysis.scalar_evolution import counted_range
from ..ir import Instruction
from .induction import (
    _insert_before_terminator, _step_from, convert_pointer_limit_loops,
    reduce_induction_strength, scale_bounded_inductions,
)
from .optimizations import enabled


def _carry_scaled_index(function, header_label):
    """Reuse a scaled induction on every edge, including unbounded loops."""
    cfg = build_cfg(function)
    loop = next(loop for loop in find_natural_loops(build_dominator_tree(cfg))
                if loop.header == header_label)
    header = cfg.by_label[header_label]
    entries = [label for label in header.predecessors if label not in loop.blocks]
    if len(entries) != 1:
        return False

    definitions = {item.dst: item for item in function.instructions if item.dst is not None}
    constants = {value: item.extra for value, item in definitions.items() if item.op == "const"}
    scales = {}
    for block in cfg.blocks:
        if block.label not in loop.blocks:
            continue
        for item in block.instructions:
            if (item.op == "binary" and item.extra == "<<" and item.type.integer
                    and item.type.size == 4 and 0 < constants.get(item.args[1], 0) < 32):
                scales.setdefault((item.args[0], constants[item.args[1]], item.type), []).append(item)

    def fresh(op, args, type_, extra):
        value = function.values
        function.values += 1
        return Instruction(op, value, args, type_, extra)

    changed = False
    for (index, shift, type_), uses in scales.items():
        phi = definitions[index]
        if (len(uses) < 2 or phi.op != "phi" or phi.type != type_
                or not any(item is phi for item in header.instructions)):
            continue
        incoming = dict(phi.extra)
        entry = entries[0]
        if incoming.get(entry) is None:
            continue
        updates = {
            label: _step_from(definitions.get(incoming.get(label)), index, constants, lambda v: v)
            for label in header.predecessors if label in loop.blocks
        }
        if not updates or any(step is None for step in updates.values()):
            continue

        amount = fresh("const", (), type_, shift)
        initial = fresh("binary", (incoming[entry], amount.dst), type_, "<<")
        _insert_before_terminator(cfg.by_label[entry], [amount, initial])
        carried = fresh("phi", (), type_, ())
        operands = [(entry, initial.dst)]
        for label, (operator, step) in sorted(updates.items()):
            # Multiplication by the scale distributes over target-width add/sub.
            stride = (constants[step] << shift) & 0xffffffff
            if type_.signed and stride >= 1 << 31:
                stride -= 1 << 32
            constant = fresh("const", (), type_, stride)
            update = fresh("binary", (carried.dst, constant.dst), type_, operator)
            _insert_before_terminator(cfg.by_label[label], [constant, update])
            operands.append((label, update.dst))
        carried.extra = tuple(operands)
        header.instructions.insert(header.instructions.index(phi), carried)
        for item in uses:
            item.op, item.args, item.extra = "copy", (carried.dst,), None
        changed = True
    if changed:
        function.blocks = cfg.blocks
    return changed


def _cost(function, loop, weight):
    cfg = build_cfg(function)
    pressure = live_pressure_by_block(function)
    budget = enabled("loop_register_budget")
    return sum(
        (weight if block.label in loop.blocks else 1)
        * (sum(item.op not in ("label", "const", "global_addr", "local_addr", "phi")
               for item in block.instructions)
           + 2 * max(0, pressure[block.label] - budget))
        for block in cfg.blocks
    )


def plan_inductions(function, clean):
    """Keep the original index or select a scaled, cursor, or end-test form."""
    cfg = build_cfg(function)
    loops = sorted(find_natural_loops(build_dominator_tree(cfg)),
                   key=lambda loop: (len(loop.blocks), loop.header))
    saving = 0
    for loop in loops:
        depth = sum(loop.blocks <= enclosing.blocks for enclosing in loops)
        definitions = {item.dst: item for item in function.instructions if item.dst is not None}
        proof = counted_range(cfg, loop, definitions)
        trips = (proof[1].max_iterations if proof is not None and proof[1].exact
                 else enabled("loop_unknown_trip_count"))
        weight = max(1, trips) * enabled("loop_depth_weight") ** (depth - 1)
        choices = []
        if enabled("scale_bounded_inductions"):
            choices.extend((scale_bounded_inductions, _carry_scaled_index))
        if enabled("scaled_induction_strength_reduction"):
            choices.append(_cursor)
        if enabled("pointer_limit_loops"):
            choices.append(_end_test)
        original_cost = best_cost = _cost(function, loop, weight)
        best = None
        for transform in choices:
            variant = deepcopy(function)
            if not transform(variant, header_label=loop.header):
                continue
            clean(variant)
            # The estimate relies on stable block identities. Leave CFG-changing
            # transformations to their existing dedicated profitability checks.
            if {block.label for block in variant.blocks} != {block.label for block in function.blocks}:
                continue
            cost = _cost(variant, loop, weight)
            if cost < best_cost:
                best_cost, best = cost, variant
        if best is not None:
            function.blocks, function.values = best.blocks, best.values
            cfg = build_cfg(function)
            saving += original_cost - best_cost
    return saving


def _cursor(function, *, header_label):
    return reduce_induction_strength(function, allow_scaled=True, header_label=header_label)


def _end_test(function, *, header_label):
    if enabled("scaled_induction_strength_reduction"):
        _cursor(function, header_label=header_label)
    return convert_pointer_limit_loops(function, header_label=header_label)
