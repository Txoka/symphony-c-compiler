"""Compare complete induction forms with setup, loop work and live ranges."""

from dataclasses import replace

from ..analysis.cfg import build_cfg
from ..analysis.dominance import build_dominator_tree, find_natural_loops
from ..analysis.profitability import live_pressure_by_block
from ..analysis.scalar_evolution import counted_range
from ..ir import BasicBlock, Instruction
from .induction import (
    _insert_before_terminator, _step_from, convert_pointer_limit_loops,
    reduce_induction_strength, scale_bounded_inductions,
)
from .optimizations import enabled


def _carry_scaled_index(function, header_label, *, products=False):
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
            if item.op != "binary" or not item.type.integer or item.type.size != 4:
                continue
            index, amount = item.args
            if products and item.extra == "*":
                if amount not in constants:
                    index, amount = amount, index
                factor = constants.get(amount)
                if factor is None or abs(factor) <= 1 or abs(factor).bit_count() == 1:
                    continue
                # Reinterpretations of a machine word preserve modular recurrences.
                if not definitions[index].type.integer or definitions[index].type.size != 4:
                    continue
                while definitions[index].op in ("cast", "copy"):
                    source = definitions[index].args[0]
                    if not definitions[source].type.integer or definitions[source].type.size != 4:
                        break
                    index = source
            elif not products and item.extra == "<<" and 0 < constants.get(amount, 0) < 32:
                factor = 1 << constants[amount]
            else:
                continue
            scales.setdefault((index, factor, item.type), []).append(item)

    def fresh(op, args, type_, extra):
        value = function.values
        function.values += 1
        return Instruction(op, value, args, type_, extra)

    changed = False
    for (index, factor, type_), uses in scales.items():
        phi = definitions[index]
        if (len(uses) < 2 or phi.op != "phi" or not phi.type.integer or phi.type.size != type_.size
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
        if (not updates or any(step is None for step in updates.values())
                or any(definitions[incoming[label]].type.size != phi.type.size for label in updates)):
            continue

        setup = []
        start = incoming[entry]
        if phi.type != type_:
            cast = fresh("cast", (start,), type_, None)
            setup.append(cast)
            start = cast.dst
        operation, scale = ("*", factor) if products else ("<<", factor.bit_length() - 1)
        amount = fresh("const", (), type_, scale)
        initial = fresh("binary", (start, amount.dst), type_, operation)
        _insert_before_terminator(cfg.by_label[entry], [*setup, amount, initial])
        carried = fresh("phi", (), type_, ())
        operands = [(entry, initial.dst)]
        for label, (operator, step) in sorted(updates.items()):
            # Multiplication by the scale distributes over target-width add/sub.
            stride = (constants[step] * factor) & 0xffffffff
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


def carry_constant_products(function):
    """Keep shared scaled indices before scalar lowering expands multiplication."""
    if sum(i.op == "binary" and i.extra == "*" for i in function.instructions) < 2:
        return
    cfg = build_cfg(function)
    loops = find_natural_loops(build_dominator_tree(cfg))
    for loop in sorted(loops, key=lambda item: (len(item.blocks), item.header)):
        _carry_scaled_index(function, loop.header, products=True)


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


def _eligible_induction_forms(cfg, loop):
    """Check necessary shape constraints before copying a function for a trial."""
    header = cfg.by_label[loop.header]
    phis = {item.dst for item in header.instructions if item.op == "phi"}
    if not phis or sum(p not in loop.blocks for p in header.predecessors) != 1:
        return set()

    forms = set()
    test = header.terminator()
    if (test is not None and test.op == "cbranch_if" and test.extra[0] in (">", ">=")
            and test.type.integer and test.type.size == 4 and not test.type.signed
            and test.args[0] in phis):
        forms.add(scale_bounded_inductions)

    shifts = set()
    has_add = False
    for label in loop.blocks:
        for item in cfg.by_label[label].instructions:
            if item.op != "binary":
                continue
            if item.extra == "+":
                has_add = True
            if item.extra == "<<" and item.args[0] in phis and item.type.integer and item.type.size == 4:
                key = item.args[0], item.type
                if key in shifts:
                    forms.add(_carry_scaled_index)
                shifts.add(key)
    if has_add:
        forms.add(_cursor)
    if len(phis) > 1 or has_add and enabled("scaled_induction_strength_reduction"):
        forms.add(_end_test)
    return forms


def plan_inductions(function, clean):
    """Keep the original index or select a scaled, cursor, or end-test form."""
    cfg = build_cfg(function)
    loops = sorted(find_natural_loops(build_dominator_tree(cfg)),
                   key=lambda loop: (len(loop.blocks), loop.header))
    saving = 0
    choices = []
    if enabled("scale_bounded_inductions"):
        choices.extend((scale_bounded_inductions, _carry_scaled_index))
    if enabled("scaled_induction_strength_reduction"):
        choices.append(_cursor)
    if enabled("pointer_limit_loops"):
        choices.append(_end_test)
    filtered = enabled("filter_induction_trials")
    for loop in loops:
        if filtered:
            eligible = _eligible_induction_forms(cfg, loop)
            variants = [choice for choice in choices if choice in eligible]
        else:
            variants = choices
        if not variants:
            continue
        depth = sum(loop.blocks <= enclosing.blocks for enclosing in loops)
        definitions = {item.dst: item for item in function.instructions if item.dst is not None}
        proof = counted_range(cfg, loop, definitions)
        trips = (proof[1].max_iterations if proof is not None and proof[1].exact
                 else enabled("loop_unknown_trip_count"))
        weight = max(1, trips) * enabled("loop_depth_weight") ** (depth - 1)
        original_cost = best_cost = None
        best = None
        labels = {block.label for block in function.blocks}
        for transform in variants:
            # These transforms and scalar cleanup edit block lists and
            # instruction fields. Their types and operand payloads are read-only.
            variant = replace(function, blocks=[
                BasicBlock(block.label, [
                    Instruction(item.op, item.dst, item.args, item.type, item.extra)
                    for item in block.instructions
                ])
                for block in function.blocks
            ])
            if not transform(variant, header_label=loop.header):
                continue
            clean(variant)
            # The estimate relies on stable block identities. Leave CFG-changing
            # transformations to their existing dedicated profitability checks.
            if {block.label for block in variant.blocks} != labels:
                continue
            if original_cost is None:
                original_cost = best_cost = _cost(function, loop, weight)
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
