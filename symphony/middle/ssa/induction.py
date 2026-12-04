"""SSA-native induction-variable strength reduction.

For a header phi ``i = phi(entry, i.next...)`` whose back-edge values are
``i +/- constant``, replace a repeated loop computation ``base + i`` with a
derived recurrence:

    address.entry = base + i.entry
    address = phi(address.entry, address.next...)
    address.next = address +/- constant

The transformation is driven entirely by phi edges. Unlike the former
mutable-value pass, it does not require one update site or require that the
update dominate every use in the loop; each back edge gets its own derived
update and every use of the header phi observes the right iteration value.
"""

from ..analysis.cfg import TERMINATORS, build_cfg
from ..analysis.dominance import build_dominator_tree, find_natural_loops
from ..analysis.scalar_evolution import counted_range
from ..analysis.profitability import (
    LoopTransformationCost,
    exact_trip_count,
    peak_live_values,
    profitable,
)
from ..ir import Instruction
from .optimizations import enabled


def _insert_before_terminator(block, instructions):
    position = len(block.instructions)
    if block.terminator() is not None:
        position -= 1
    block.instructions[position:position] = instructions


def _step_from(definition, induction_value, constants, resolve):
    """Return ``(operator, constant_value)`` for one recurrence update."""
    if definition is None or definition.op != "binary":
        return None
    left, right = (resolve(value) for value in definition.args)
    if definition.extra == "+":
        if left == induction_value and right in constants:
            return "+", right
        if right == induction_value and left in constants:
            return "+", left
    elif definition.extra == "-" and left == induction_value and right in constants:
        return "-", right
    return None


def _matching_scaled_addresses(cfg, loop, original, index, base, scale,
                               definitions, constants, resolve):
    """Find address expressions computing the same bits from one index."""
    operator, operand, type_ = scale
    for block in cfg.blocks:
        if block.label not in loop.blocks:
            continue
        for item in block.instructions:
            if (
                item is original or item.op != "binary" or item.extra != "+"
                or item.type != original.type
            ):
                continue
            left, right = map(resolve, item.args)
            if right == base:
                left, right = right, left
            offset = definitions.get(right)
            if (
                left != base or offset is None or offset.op != "binary"
                or offset.extra != operator or offset.type != type_
            ):
                continue
            lhs, rhs = (resolve(value, representation=True) for value in offset.args)
            if operator == "*" and rhs == index:
                lhs, rhs = rhs, lhs
            if lhs == index and rhs in constants and constants[rhs] == constants[operand]:
                yield item


def reduce_induction_strength(function, allow_scaled=False, scaled_only=False, *, header_label=None):
    """Turn loop-local ``base + induction_phi`` expressions into recurrences."""
    changed = False
    while True:
        cfg = build_cfg(function)
        if not cfg.blocks:
            return changed
        dominators = build_dominator_tree(cfg)
        loops = sorted(find_natural_loops(dominators), key=lambda loop: len(loop.blocks))

        definitions = {}
        def_block = {}
        constants = {}
        pressure_peak = None
        for block in cfg.blocks:
            for instruction in block.instructions:
                if instruction.dst is not None:
                    definitions[instruction.dst] = instruction
                    def_block[instruction.dst] = block.label
                if instruction.op == "const":
                    constants[instruction.dst] = instruction.extra

        def resolve(value, representation=False):
            """Look through SSA copies and representation-preserving casts."""
            seen = set()
            while value not in seen:
                seen.add(value)
                instruction = definitions.get(value)
                if instruction is None or instruction.op not in ("copy", "cast"):
                    break
                source = instruction.args[0]
                source_definition = definitions.get(source)
                if instruction.op == "cast" and source_definition is not None:
                    same_type = source_definition.type == instruction.type
                    same_representation = (
                        representation
                        and enabled("representation_preserving_induction_casts")
                        and source_definition.type.integer
                        and instruction.type.integer
                        and source_definition.type.size == instruction.type.size
                    )
                    if not (same_type or same_representation):
                        break
                value = source
            return value

        rewrite = None
        for loop in loops:
            if header_label is not None and loop.header != header_label:
                continue
            header = cfg.by_label[loop.header]
            outside = [p for p in header.predecessors if p not in loop.blocks]
            if len(outside) != 1:
                continue
            preheader = outside[0]
            for phi in (item for item in header.instructions if item.op == "phi"):
                operands = dict(phi.extra)
                entry_value = operands.get(preheader)
                if entry_value is None:
                    continue
                terminator = header.terminator()
                predicate = (
                    definitions.get(terminator.args[0])
                    if terminator is not None and terminator.op == "branch_if"
                    else terminator
                )
                constant_bounded = (
                    entry_value in constants
                    and predicate is not None
                    and predicate.op in ("binary", "cbranch_if")
                    and phi.dst in predicate.args
                    and any(
                        value != phi.dst and resolve(value) in constants
                        for value in predicate.args
                    )
                )
                evaluable_region = all(
                        item.op in (
                            "label", "phi", "const", "global_addr", "copy", "cast",
                            "unary", "binary", "load", "jump", "branch_if", "cbranch_if",
                        )
                        for label in loop.blocks
                        for item in cfg.by_label[label].instructions
                    )
                if constant_bounded and evaluable_region:
                    # Leave fully bounded constant loops in their scalar form;
                    # the bounded evaluator can remove the whole region.
                    continue
                updates = {}
                for predecessor in header.predecessors:
                    if predecessor not in loop.blocks:
                        continue
                    update_value = operands.get(predecessor)
                    resolved_update = resolve(update_value)
                    step = _step_from(
                        definitions.get(resolved_update), phi.dst, constants, resolve
                    )
                    if step is None:
                        updates = {}
                        break
                    updates[predecessor] = step
                if not updates:
                    continue
                update_values = {
                    resolve(operands[predecessor]) for predecessor in updates
                }

                for label in sorted(loop.blocks):
                    for instruction in cfg.by_label[label].instructions:
                        if instruction.op != "binary" or instruction.extra != "+":
                            continue
                        if instruction.dst in update_values:
                            continue
                        left, right = (resolve(value) for value in instruction.args)
                        scale = None
                        representation_cast = False
                        if right == phi.dst:
                            base = left
                        elif left == phi.dst:
                            base = right
                        else:
                            offset, base = (right, left)
                            offset_definition = definitions.get(offset)
                            if (
                                offset_definition is None
                                or offset_definition.op != "binary"
                                or offset_definition.extra not in ("*", "<<")
                            ):
                                continue
                            offset_left, offset_right = (
                                resolve(value) for value in offset_definition.args
                            )
                            if offset_left == phi.dst and offset_right in constants:
                                scale_operand = offset_right
                            elif (
                                offset_definition.extra == "*"
                                and offset_right == phi.dst
                                and offset_left in constants
                            ):
                                scale_operand = offset_left
                            else:
                                offset_left, offset_right = (
                                    resolve(value, representation=True)
                                    for value in offset_definition.args
                                )
                                if offset_left == phi.dst and offset_right in constants:
                                    scale_operand = offset_right
                                elif (
                                    offset_definition.extra == "*"
                                    and offset_right == phi.dst
                                    and offset_left in constants
                                ):
                                    scale_operand = offset_left
                                else:
                                    continue
                                representation_cast = True
                            scale = (offset_definition.extra, scale_operand,
                                     offset_definition.type)
                        if scale is not None and not allow_scaled:
                            continue
                        if scale is None and scaled_only:
                            continue
                        equivalent = [instruction]
                        replaces_base = False
                        if scale is not None and enabled("shared_scaled_address_recurrences"):
                            equivalent.extend(_matching_scaled_addresses(
                                cfg, loop, instruction, phi.dst, base, scale,
                                definitions, constants, resolve,
                            ))
                            if len(equivalent) > 1:
                                # Reusing a cursor costs no extra live word
                                # when these sites were the base's only uses.
                                replaced = {id(item) for item in equivalent}
                                replaces_base = all(
                                    id(item) in replaced
                                    for block in cfg.blocks for item in block.instructions
                                    if base in (
                                        tuple(value for _, value in item.extra)
                                        if item.op == "phi" else item.args
                                    )
                                )
                        if scale is not None and (constant_bounded or representation_cast):
                            if constant_bounded and not enabled("loop_profitability"):
                                continue
                            if enabled("loop_profitability"):
                                if pressure_peak is None:
                                    pressure_peak = peak_live_values(function)
                                trip_count = None
                                if constant_bounded:
                                    steps = {
                                        constants[constant]
                                        if operator == "+" else -constants[constant]
                                        for operator, constant in updates.values()
                                    }
                                    if len(steps) != 1:
                                        continue
                                    predicate_operator = (
                                        predicate.extra[0]
                                        if predicate.op == "cbranch_if"
                                        else predicate.extra
                                    )
                                    if predicate.args[1] == phi.dst:
                                        predicate_operator = {
                                            "<": ">", "<=": ">=", ">": "<",
                                            ">=": "<=", "==": "==", "!=": "!=",
                                        }.get(predicate_operator)
                                    target = cfg.label_blocks.get(
                                        terminator.extra[1], terminator.extra[1]
                                    )
                                    continue_operator = (
                                        predicate_operator if target in loop.blocks
                                        else {
                                            "==": "!=", "!=": "==", "<": ">=",
                                            "<=": ">", ">": "<=", ">=": "<",
                                        }.get(predicate_operator)
                                    )
                                    other = next(
                                        value for value in predicate.args
                                        if value != phi.dst
                                    )
                                    trip_count = exact_trip_count(
                                        constants[entry_value], next(iter(steps)),
                                        continue_operator, constants[resolve(other)],
                                        phi.type,
                                        simulation_limit=enabled(
                                            "loop_trip_count_analysis_limit"
                                        ),
                                    )
                                depth = sum(
                                    loop.blocks <= enclosing.blocks for enclosing in loops
                                )
                                cost = LoopTransformationCost(
                                    trip_count=trip_count,
                                    loop_depth=depth,
                                    setup=2,
                                    before_each=2 * len(equivalent) if replaces_base else 2,
                                    after_each=1,
                                    pressure=0 if replaces_base else 1,
                                    pressure_each=(
                                        0 if replaces_base else max(
                                            0, pressure_peak + 1 - enabled("loop_register_budget"),
                                        )
                                    ),
                                )
                                if not profitable(
                                    cost,
                                    unknown_trip_count=enabled("loop_unknown_trip_count"),
                                    depth_weight=enabled("loop_depth_weight"),
                                ):
                                    continue
                        base_block = def_block.get(base)
                        if base_block is None or base_block in loop.blocks:
                            continue
                        if not dominators.dominates(base_block, preheader):
                            continue
                        rewrite = (loop, header, preheader, phi, entry_value, updates,
                                   equivalent if replaces_base else [instruction], base, scale)
                        break
                    if rewrite is not None:
                        break
                if rewrite is not None:
                    break
            if rewrite is not None:
                break

        if rewrite is None:
            return changed

        loop, header, preheader, phi, entry_value, updates, derived_addresses, base, scale = rewrite
        derived = derived_addresses[0]
        entry_address = function.values
        function.values += 1
        address_phi = function.values
        function.values += 1
        entry_offset = entry_value
        setup = []
        if scale is not None:
            scale_operator, scale_operand, scale_type = scale
            entry_offset = function.values
            function.values += 1
            setup.append(Instruction(
                "binary", entry_offset, (entry_value, scale_operand),
                scale_type, scale_operator,
            ))
        setup.append(
            Instruction("binary", entry_address, (base, entry_offset), derived.type, "+")
        )
        _insert_before_terminator(
            cfg.by_label[preheader],
            setup,
        )

        phi_operands = [(preheader, entry_address)]
        for predecessor, (operator, constant_value) in sorted(updates.items()):
            next_address = function.values
            function.values += 1
            step_value = constant_value
            step_setup = []
            if scale is not None:
                scale_operator, scale_operand, scale_type = scale
                step_value = function.values
                function.values += 1
                step_setup.append(Instruction(
                    "binary", step_value, (constant_value, scale_operand),
                    scale_type, scale_operator,
                ))
            _insert_before_terminator(
                cfg.by_label[predecessor],
                step_setup + [
                    Instruction(
                        "binary",
                        next_address,
                        (address_phi, step_value),
                        derived.type,
                        operator,
                    )
                ],
            )
            phi_operands.append((predecessor, next_address))

        insert_at = next(
            (i for i, item in enumerate(header.instructions) if item.op not in ("label", "phi")),
            len(header.instructions),
        )
        header.instructions.insert(
            insert_at,
            Instruction(
                "phi",
                address_phi,
                (),
                derived.type,
                tuple(sorted(phi_operands, key=lambda pair: pair[0])),
            ),
        )
        replaced = {id(item) for item in derived_addresses}
        for block in function.blocks:
            for index, instruction in enumerate(block.instructions):
                if id(instruction) in replaced:
                    block.instructions[index] = Instruction(
                        "copy", instruction.dst, (address_phi,), instruction.type
                    )
        changed = True


def reduce_scaled_induction_strength(function):
    """Add affine scaled derived recurrences without changing the narrow pass."""
    return reduce_induction_strength(function, allow_scaled=True, scaled_only=True)


def convert_pointer_limit_loops(function, *, header_label=None):
    """Compare a derived pointer recurrence with ``base + bound`` at loop exit."""
    cfg = build_cfg(function)
    if not cfg.blocks:
        return False
    dominators = build_dominator_tree(cfg)
    definitions = {
        item.dst: item
        for block in cfg.blocks
        for item in block.instructions
        if item.dst is not None
    }
    def_block = {
        item.dst: block.label
        for block in cfg.blocks
        for item in block.instructions
        if item.dst is not None
    }
    uses = {}
    for block in cfg.blocks:
        for item in block.instructions:
            operands = (
                (value for _, value in item.extra if value is not None)
                if item.op == "phi"
                else item.args
            )
            for value in operands:
                uses.setdefault(value, []).append(item)

    for loop in sorted(find_natural_loops(dominators), key=lambda item: len(item.blocks)):
        if header_label is not None and loop.header != header_label:
            continue
        header = cfg.by_label[loop.header]
        outside = [value for value in header.predecessors if value not in loop.blocks]
        condition = header.terminator()
        if len(outside) != 1 or condition is None:
            continue
        predicate = condition
        if condition.op == "branch_if":
            predicate = definitions.get(condition.args[0])
            if predicate is not None and uses.get(predicate.dst) != [condition]:
                # Rewriting a shared Boolean definition would silently change
                # the type and meaning observed by its other consumers.
                continue
        predicate_operator = (
            predicate.extra[0] if predicate is not None and predicate.op == "cbranch_if"
            else predicate.extra if predicate is not None else None
        )
        if (
            predicate is None
            or predicate.op not in ("binary", "cbranch_if")
            or predicate_operator not in ("<", "<=", ">", ">=", "==", "!=")
        ):
            continue
        preheader = outside[0]
        phis = [item for item in header.instructions if item.op == "phi"]
        for index_phi in phis:
            if not index_phi.type.integer:
                continue
            if index_phi.dst not in predicate.args:
                continue
            bound = predicate.args[1] if predicate.args[0] == index_phi.dst else predicate.args[0]
            if def_block.get(bound) in loop.blocks:
                continue
            index_operands = dict(index_phi.extra)
            entry_index = index_operands.get(preheader)
            if entry_index is None:
                continue
            entry_definition = definitions.get(entry_index)
            if (
                entry_definition is not None
                and entry_definition.op == "binary"
                and entry_definition.extra == "+"
                and any(
                    definitions.get(value) is not None
                    and definitions[value].type.kind == "pointer"
                    for value in entry_definition.args
                )
            ):
                # This is already an address recurrence. Treating it as the
                # scalar index on a later fixed-point iteration can convert a
                # second cursor against the first cursor's pointer limit.
                continue
            for pointer_phi in phis:
                if pointer_phi is index_phi:
                    continue
                pointer_operands = dict(pointer_phi.extra)
                entry_pointer = definitions.get(pointer_operands.get(preheader))
                if entry_pointer is None or entry_pointer.op != "binary" or entry_pointer.extra != "+":
                    continue
                base, entry_offset = entry_pointer.args
                if definitions.get(base) is None or definitions[base].type.kind != "pointer":
                    base, entry_offset = entry_offset, base
                if definitions.get(base) is None or definitions[base].type.kind != "pointer":
                    continue
                scale = None
                if entry_offset != entry_index:
                    offset = definitions.get(entry_offset)
                    if offset is None or offset.op != "binary" or offset.extra not in ("*", "<<"):
                        continue
                    if offset.args[0] == entry_index:
                        scale_operand = offset.args[1]
                    elif offset.extra == "*" and offset.args[1] == entry_index:
                        scale_operand = offset.args[0]
                    else:
                        continue
                    scale = (offset.extra, scale_operand, offset.type)
                if scale is None:
                    # A byte-stride cursor already has the cheapest possible
                    # update; replacing its integer exit can add setup and
                    # register pressure without removing per-iteration work.
                    continue
                if def_block.get(base) in loop.blocks:
                    continue
                matched = True
                for latch, _ in loop.back_edges:
                    index_update = definitions.get(index_operands.get(latch))
                    pointer_update = definitions.get(pointer_operands.get(latch))
                    same_step = False
                    if index_update is not None and pointer_update is not None:
                        pointer_step = pointer_update.args[1]
                        if scale is None:
                            same_step = pointer_step == index_update.args[1]
                        else:
                            scaled = definitions.get(pointer_step)
                            same_step = bool(
                                scaled is not None
                                and scaled.op == "binary"
                                and scaled.extra == scale[0]
                                and scaled.args == (index_update.args[1], scale[1])
                            )
                    if not (
                        index_update is not None
                        and pointer_update is not None
                        and index_update.op == pointer_update.op == "binary"
                        and index_update.extra == pointer_update.extra
                        and index_update.extra in ("+", "-")
                        and same_step
                        and index_update.args[0] == index_phi.dst
                        and pointer_update.args[0] == pointer_phi.dst
                    ):
                        matched = False
                        break
                if not matched:
                    continue
                end_pointer = function.values
                function.values += 1
                bound_offset = bound
                setup = []
                if scale is not None:
                    bound_offset = function.values
                    function.values += 1
                    setup.append(Instruction(
                        "binary", bound_offset, (bound, scale[1]), scale[2], scale[0]
                    ))
                setup.append(Instruction(
                    "binary", end_pointer, (base, bound_offset), pointer_phi.type, "+"
                ))
                _insert_before_terminator(
                    cfg.by_label[preheader],
                    setup,
                )
                args = list(predicate.args)
                args[args.index(index_phi.dst)] = pointer_phi.dst
                args[args.index(bound)] = end_pointer
                predicate.args = tuple(args)
                predicate.type = pointer_phi.type
                return True
    return False


def merge_equal_inductions(function):
    """Share loop phis with equal initial values and equal steps on every latch."""
    cfg = build_cfg(function)
    definitions = {
        item.dst: item for block in cfg.blocks for item in block.instructions
        if item.dst is not None
    }
    constants = {
        value: item.extra for value, item in definitions.items()
        if item.op == "const"
    }

    def resolve(value):
        while value in definitions and definitions[value].op == "copy":
            value = definitions[value].args[0]
        return value

    changed = False
    for loop in find_natural_loops(build_dominator_tree(cfg)):
        header = cfg.by_label[loop.header]
        signatures = {}
        copies = {}
        for phi in header.instructions:
            if phi.op != "phi" or not phi.type.integer:
                continue
            signature = {}
            for predecessor, incoming in phi.extra:
                value = resolve(incoming)
                if value is None:
                    break
                if predecessor not in loop.blocks:
                    signature[predecessor] = (
                        ("constant", constants[value]) if value in constants else ("value", value)
                    )
                else:
                    update = _step_from(definitions.get(value), phi.dst, constants, resolve)
                    if update is None:
                        break
                    operator, operand = update
                    step = constants[operand]
                    signature[predecessor] = ("step", step if operator == "+" else -step)
            else:
                key = phi.type, tuple(sorted(signature.items()))
                first = signatures.setdefault(key, phi.dst)
                if first != phi.dst:
                    copies[phi.dst] = Instruction("copy", phi.dst, (first,), phi.type)
        if copies:
            header.instructions = [
                item for item in header.instructions if item.dst not in copies
            ]
            position = next(
                (i for i, item in enumerate(header.instructions)
                 if item.op not in ("label", "phi")),
                len(header.instructions),
            )
            header.instructions[position:position] = copies.values()
            changed = True
    return changed


def convert_descending_index_loops(function):
    """Replace a bounded decrement-to-zero index with affine address cursors."""
    cfg = build_cfg(function)
    tree = build_dominator_tree(cfg)
    definitions = {}
    uses = {}
    for block in cfg.blocks:
        for item in block.instructions:
            if item.dst is not None:
                definitions[item.dst] = block.label, item
            operands = (value for _, value in item.extra) if item.op == "phi" else item.args
            for value in operands:
                uses.setdefault(value, []).append(item)

    def defining(value):
        return definitions.get(value, (None, None))[1]

    def constant(value):
        item = defining(value)
        return item.extra if item is not None and item.op == "const" else None

    for loop in find_natural_loops(tree):
        header = cfg.by_label[loop.header]
        test = header.terminator()
        entries = [p for p in header.predecessors if p not in loop.blocks]
        if (
            len(entries) != 1 or test is None or test.op != "cbranch_if"
            or test.extra[0] != "==" or test.type.size != 4
            or cfg.label_blocks.get(test.extra[1], test.extra[1]) in loop.blocks
        ):
            continue
        index, zero = test.args
        if constant(zero) != 0:
            index, zero = zero, index
        phi = defining(index)
        if (
            constant(zero) != 0 or phi is None or phi.op != "phi"
            or not phi.type.integer or phi.type.size != 4
            or definitions[index][0] != header.label
        ):
            continue
        entry = entries[0]
        incoming = dict(phi.extra)
        count = constant(incoming.get(entry))
        updates = {incoming.get(latch) for latch, _ in loop.back_edges}
        if count is None or count <= 0 or len(updates) != 1:
            continue
        update = defining(next(iter(updates)))
        if (
            update is None or update.op != "binary" or update.extra != "-"
            or update.args[0] != index or constant(update.args[1]) != 1
            or definitions[update.dst][0] == header.label
            or any(item is not update and item is not test for item in uses[index])
        ):
            continue

        addresses = {}
        scales = set()
        valid = True
        for consumer in uses.get(update.dst, ()):
            if consumer is phi:
                continue
            index_value = update.dst
            scale_uses = [consumer]
            if (
                consumer.op == "cast" and consumer.type.integer
                and consumer.type.size == 4
            ):
                index_value = consumer.dst
                scale_uses = uses.get(index_value, ())
            for scale in scale_uses:
                if (
                    scale.op != "binary" or scale.extra != "<<"
                    or scale.type.size != 4 or scale.args[0] != index_value
                ):
                    valid = False
                    break
                shift = constant(scale.args[1])
                if shift is None or not 1 <= shift < 32 or count << shift > 0xffffffff:
                    valid = False
                    break
                scales.add(shift)
                for address in uses.get(scale.dst, ()):
                    if address.op != "binary" or address.extra != "+" or address.type.size != 4:
                        valid = False
                        break
                    base = address.args[1] if address.args[0] == scale.dst else address.args[0]
                    if (
                        base == scale.dst or base not in definitions
                        or not tree.dominates(definitions[base][0], entry)
                    ):
                        valid = False
                        break
                    addresses.setdefault(base, []).append(address)
        if not valid or len(scales) != 1 or sum(map(len, addresses.values())) < 2:
            continue

        stride = 1 << scales.pop()
        offset, step = range(function.values, function.values + 2)
        function.values += 2
        setup = [
            Instruction("const", offset, (), phi.type, count * stride),
            Instruction("const", step, (), phi.type, stride),
        ]
        other_phis = []
        other_updates = []
        for position, (base, consumers) in enumerate(addresses.items()):
            initial = function.values
            function.values += 1
            setup.append(Instruction("binary", initial, (base, offset), phi.type, "+"))
            if position == 0:
                phi.extra = tuple((label, initial if label == entry else value)
                                  for label, value in phi.extra)
                update.args = index, step
                test.args = index, base
                next_cursor = update.dst
            else:
                cursor, next_cursor = range(function.values, function.values + 2)
                function.values += 2
                other_phis.append(Instruction(
                    "phi", cursor, (), phi.type,
                    tuple((label, initial if label == entry else next_cursor)
                          for label, _ in phi.extra),
                ))
                other_updates.append(Instruction(
                    "binary", next_cursor, (cursor, step), phi.type, "-",
                ))
            for address in consumers:
                address.op = "copy"
                address.args = (next_cursor,)
                address.extra = None

        _insert_before_terminator(cfg.by_label[entry], setup)
        header.instructions[header.instructions.index(phi):header.instructions.index(phi)] = other_phis
        update_block = cfg.by_label[definitions[update.dst][0]]
        update_position = update_block.instructions.index(update)
        update_block.instructions[update_position:update_position] = other_updates
        return True
    return False


def scale_bounded_inductions(function, *, header_label=None):
    """Use a scaled loop index directly when all data uses need that scale."""
    cfg = build_cfg(function)
    tree = build_dominator_tree(cfg)
    definitions, uses = {}, {}
    for block in cfg.blocks:
        for item in block.instructions:
            if item.dst is not None:
                definitions[item.dst] = item
            operands = (v for _, v in item.extra) if item.op == "phi" else item.args
            for value in operands:
                uses.setdefault(value, []).append(item)

    def const(value):
        item = definitions.get(value)
        return item.extra if item is not None and item.op == "const" else None

    for loop in find_natural_loops(tree):
        if header_label is not None and loop.header != header_label:
            continue
        header = cfg.by_label[loop.header]
        test = header.terminator()
        entries = [p for p in header.predecessors if p not in loop.blocks]
        if (
            len(entries) != 1 or test is None or test.op != "cbranch_if"
            or test.extra[0] not in (">", ">=") or test.type.size != 4
            or not test.type.integer or test.type.signed
            or cfg.label_blocks.get(test.extra[1], test.extra[1]) in loop.blocks
        ):
            continue
        index, bound = test.args
        phi = definitions.get(index)
        limit = const(bound)
        if (
            limit is None or limit < 0 or phi is None or phi.op != "phi"
            or not any(item is phi for item in header.instructions)
            or phi.type != test.type
        ):
            continue
        entry = entries[0]
        incoming = dict(phi.extra)
        initial = const(incoming.get(entry))
        updates = [definitions.get(incoming.get(latch)) for latch, _ in sorted(loop.back_edges)]
        if initial is None or initial < 0 or not updates:
            continue
        steps = [
            const(item.args[1])
            if item is not None and item.op == "binary" and item.extra == "+"
            and item.args[0] == index and uses.get(item.dst) == [phi]
            else None
            for item in updates
        ]
        if any(step is None or step <= 0 for step in steps):
            continue

        shifted = []
        valid = True
        for consumer in uses.get(index, ()):
            if consumer is test or any(consumer is update for update in updates):
                continue
            value = index
            sites = (consumer,)
            if consumer.op == "cast" and consumer.type.integer and consumer.type.size == 4:
                value = consumer.dst
                sites = uses.get(value, ())
            for item in sites:
                if (
                    item.op != "binary" or item.extra != "<<" or item.type.size != 4
                    or item.args[0] != value or const(item.args[1]) is None
                ):
                    valid = False
                    break
                shifted.append(item)
        if not valid or len(shifted) < 2:
            continue
        shifts = {const(item.args[1]) for item in shifted}
        if len(shifts) != 1:
            continue
        shift = shifts.pop()
        # The exit comparison must have the same ordering before and after
        # scaling. Include the last update, which may overshoot the bound.
        proof = counted_range(cfg, loop, definitions)
        if proof is not None:
            ceiling = max(limit, max(steps), proof[1].start, proof[1].exit_value)
        else:
            ceiling = max(initial, limit + max(steps) - (test.extra[0] == ">="))
        if not 1 <= shift < 32 or ceiling << shift > 0xffffffff:
            continue

        scaled = {}
        setup = []
        for number in (initial, limit, *steps):
            if number in scaled:
                continue
            scaled[number] = function.values
            function.values += 1
            setup.append(Instruction("const", scaled[number], (), phi.type, number << shift))
        _insert_before_terminator(cfg.by_label[entry], setup)
        phi.extra = tuple((label, scaled[initial] if label == entry else value)
                          for label, value in phi.extra)
        test.args = index, scaled[limit]
        for update, step in zip(updates, steps):
            update.args = index, scaled[step]
        for item in shifted:
            item.op = "copy"
            item.args = (index,)
            item.extra = None
        return True
    return False
