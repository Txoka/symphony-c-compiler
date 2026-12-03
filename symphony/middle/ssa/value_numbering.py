"""Conservative value numbering for expensive SSA expressions."""

from copy import deepcopy

from ..analysis.cfg import build_cfg
from ..analysis.dominance import build_dominator_tree
from ..analysis.profitability import live_pressure_by_block
from ..ir import BasicBlock, Instruction
from .copies import propagate_global_copies
from .dce import remove_dead_values


EXPENSIVE_BINARY = {"*", "/", "%"}


def eliminate_common_expressions(function):
    """Replace dominated duplicate pure expressions with SSA copies.

    Memory reads are deliberately excluded until they can be keyed by a
    conservative memory version.  Walking the dominator tree means an
    available expression is reused only where its definition is guaranteed
    to execute first.
    """
    cfg = build_cfg(function)
    dominators = build_dominator_tree(cfg)
    if not dominators.order:
        return False

    replacements = {}

    def visit(label, available):
        available = dict(available)
        block = cfg.by_label[label]
        for instruction in block.instructions:
            key = _expression_key(instruction)
            if key is None:
                continue
            previous = available.get(key)
            if previous is None:
                available[key] = instruction.dst
            else:
                replacements[id(instruction)] = previous
        for child in dominators.children[label]:
            visit(child, available)

    visit(dominators.order[0], {})
    if not replacements:
        return False

    function.blocks = [
        BasicBlock(
            block.label,
            [
                Instruction("copy", item.dst, (replacements[id(item)],), item.type)
                if id(item) in replacements
                else item
                for item in block.instructions
            ],
        )
        for block in function.blocks
    ]
    return True


def _expression_key(instruction):
    if (
        instruction.dst is None
        or instruction.op != "binary"
        or instruction.extra not in EXPENSIVE_BINARY
    ):
        return None
    args = instruction.args
    if instruction.extra == "*":
        args = tuple(sorted(args))
    return instruction.op, args, _type_key(instruction.type), instruction.extra


def _type_key(type_):
    return (
        type_.kind,
        type_.size,
        type_.signed,
        id(type_.base),
        id(type_.record),
        type_.qualifiers,
    )


def share_affine_address_bases(function):
    """Reuse a nearby address base for scaled indices at constant distances."""
    definitions = {
        item.dst: item for block in function.blocks for item in block.instructions
        if item.dst is not None
    }
    phi_blocks = {
        item.dst: block.label for block in function.blocks for item in block.instructions
        if item.op == "phi"
    }
    memory_addresses = {
        item.args[0] for block in function.blocks for item in block.instructions
        if item.op in ("load", "store")
    }

    def strip_cast(value):
        item = definitions.get(value)
        while item is not None and item.op in ("copy", "cast") and item.type.size == 4:
            source = definitions.get(item.args[0])
            if source is None or source.type.size != 4:
                break
            value, item = item.args[0], source
        return value

    def constant(value):
        item = definitions.get(value)
        return item.extra if item is not None and item.op == "const" else None

    def affine(value):
        index = strip_cast(value)
        item = definitions.get(index)
        if item is not None and item.op == "binary" and item.extra in ("+", "-") and item.type.size == 4:
            left, right = item.args
            if item.extra == "+" and constant(left) is not None:
                left, right = right, left
            delta = constant(right)
            if delta is not None:
                return strip_cast(left), delta if item.extra == "+" else -delta
        return index, 0

    def scaled_index(value):
        item = definitions.get(strip_cast(value))
        if item is None or item.op != "binary" or item.extra != "<<" or item.type.size != 4:
            return None
        shift = constant(item.args[1])
        if shift is None or not 1 <= shift < 32:
            return None
        index, adjustment = affine(item.args[0])
        return index, shift, adjustment

    def phi_distance(left, right):
        """Prove a constant distance by checking entry and recurrence edges."""
        if left == right:
            return 0
        a, b = definitions.get(left), definitions.get(right)
        if (
            left not in phi_blocks or phi_blocks[left] != phi_blocks.get(right)
            or a.type.size != 4 or b.type.size != 4
        ):
            return None
        rhs = dict(b.extra)
        if rhs.keys() != {label for label, _ in a.extra}:
            return None
        distances = set()
        for label, incoming in a.extra:
            other = rhs[label]
            if incoming is None or other is None:
                return None
            left_base, left_delta = affine(incoming)
            right_base, right_delta = affine(other)
            if left_base == right_base and left_base not in (left, right):
                distances.add(left_delta - right_delta)
            elif (left_base, right_base) != (left, right) or left_delta != right_delta:
                return None
        return next(iter(distances)) if len(distances) == 1 else None

    changed = False
    for block in function.blocks:
        anchors = {}
        rewritten = []
        for item in block.instructions:
            if item.op in ("call", "direct_call", "intrinsic"):
                anchors.clear()
            replacement = None
            if item.dst in memory_addresses and item.op == "binary" and item.extra == "+" and item.type.size == 4:
                for base, offset in (item.args, item.args[::-1]):
                    scale = scaled_index(offset)
                    if scale is None:
                        continue
                    index, shift, adjustment = scale
                    key = strip_cast(base), shift
                    candidates = anchors.setdefault(key, [])
                    for address, previous_index, previous_adjustment in candidates:
                        distance = phi_distance(index, previous_index)
                        if distance is None:
                            continue
                        delta = (distance + adjustment - previous_adjustment) << shift
                        if delta == 0:
                            replacement = Instruction("copy", item.dst, (address,), item.type)
                        elif abs(delta) <= 0xFFFF:
                            value = function.values
                            function.values += 1
                            rewritten.append(Instruction("const", value, (), item.type, abs(delta)))
                            replacement = Instruction(
                                "binary", item.dst, (address, value), item.type,
                                "+" if delta > 0 else "-",
                            )
                        if replacement is not None:
                            break
                    if replacement is None:
                        candidates.append((item.dst, index, adjustment))
                    break
            rewritten.append(replacement or item)
            changed |= replacement is not None
        block.instructions = rewritten
    return changed


__all__ = ["eliminate_common_expressions"]


def affine_word_values(definition):
    """Provide memoized modular affine forms and the arithmetic that produced them."""
    word_mask = (1 << 32) - 1
    expressions = {}
    address_arithmetic = set()

    def affine(value):
        if value in expressions:
            return expressions[value]
        item = definition(value)
        result = (0, ((value, 1),))
        if item is not None and item.type.size == 4:
            if item.op == "const":
                result = (item.extra & word_mask, ())
            elif item.op in ("copy", "cast"):
                source = definition(item.args[0])
                if source is not None and source.type.size == 4:
                    result = affine(item.args[0])
            elif item.op == "binary" and item.extra in ("+", "-", "<<"):
                left, right = map(affine, item.args)
                if item.extra != "<<" or (not right[1] and right[0] < 32):
                    weights = {}
                    if item.extra == "<<":
                        factor = 1 << right[0]
                        offset = left[0] * factor
                        pairs = ((var, coefficient * factor) for var, coefficient in left[1])
                    else:
                        sign = -1 if item.extra == "-" else 1
                        offset = left[0] + sign * right[0]
                        pairs = (*left[1], *((var, sign * coefficient)
                                     for var, coefficient in right[1]))
                    for var, coefficient in pairs:
                        weights[var] = (weights.get(var, 0) + coefficient) & word_mask
                    result = (offset & word_mask, tuple(sorted(
                        (var, coefficient) for var, coefficient in weights.items() if coefficient
                    )))
                    address_arithmetic.add(value)
        expressions[value] = result
        return result

    return affine, address_arithmetic, expressions


def share_affine_address_expressions(function, *, register_budget):
    """Reuse equivalent word-sized address expressions within each block."""
    definitions = {
        item.dst: item for block in function.blocks for item in block.instructions
        if item.dst is not None
    }
    affine, address_arithmetic, expressions = affine_word_values(definitions.get)
    for block in function.blocks:
        for item in block.instructions:
            if item.op in ("load", "store"):
                affine(item.args[0])
    replacements = {}
    for block in function.blocks:
        existing = {}
        for item in block.instructions:
            if item.dst not in address_arithmetic:
                continue
            key = _type_key(item.type), expressions[item.dst]
            source = existing.setdefault(key, item.dst)
            if source != item.dst:
                replacements[item.dst] = source
    if not replacements:
        return False

    original_pressure = live_pressure_by_block(function)
    candidate = deepcopy(function)
    for block in candidate.blocks:
        block.instructions = [
            Instruction("copy", item.dst, (replacements[item.dst],), item.type)
            if item.dst in replacements else item
            for item in block.instructions
        ]
    propagate_global_copies(candidate)
    remove_dead_values(candidate)
    if any(
        peak > max(register_budget, original_pressure[label])
        for label, peak in live_pressure_by_block(candidate).items()
    ):
        return False
    function.blocks = candidate.blocks
    return True
