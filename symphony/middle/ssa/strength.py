"""Power-of-two arithmetic reduction over persistent SSA."""

from ..ir import BasicBlock, Instruction
from .optimizations import enabled


def _multiply_plan(constant):
    """Choose a sparse binary or signed-digit expansion in word arithmetic."""
    word = constant & 0xffffffff
    if word & 0x80000000:
        word -= 1 << 32
    sign = -1 if word < 0 else 1
    magnitude = abs(word)
    binary = [(shift, sign) for shift in range(magnitude.bit_length())
              if magnitude & (1 << shift)]
    signed = []
    remaining = magnitude
    shift = 0
    while remaining:
        if remaining & 1:
            digit = 2 - (remaining & 3)
            signed.append((shift, sign * digit))
            remaining -= digit
        remaining >>= 1
        shift += 1

    def cost(terms):
        return (sum(shift != 0 for shift, _ in terms) + max(0, len(terms) - 1)
                + bool(terms and all(sign < 0 for _, sign in terms)))

    return min((binary, signed), key=cost)


def expand_sparse_constant_products(function):
    """Replace short constant products, including calls exposed by inlining."""
    constants = {item.dst: item.extra for item in function.instructions if item.op == "const"}
    changed = False
    for block in function.blocks:
        items = []
        for item in block.instructions:
            if ((item.op, item.extra) not in (("binary", "*"), ("direct_call", "__dyn_mul"))
                    or not item.type.integer or item.type.size != 4):
                items.append(item)
                continue
            left, right = item.args
            if left in constants and right not in constants:
                left, right = right, left
            if left in constants or right not in constants:
                items.append(item)
                continue
            terms = _multiply_plan(constants[right])
            # Bound the inline sequence to four sparse terms. Let the existing
            # strength reducer own simple powers and two-term products in SSA.
            if not terms or len(terms) > 4 or (item.op == "binary" and len(terms) < 3):
                items.append(item)
                continue
            if len(terms) == 1 and terms[0] == (0, 1):
                items.append(Instruction("copy", item.dst, (left,), item.type))
                changed = True
                continue

            symbolic = []
            for shift, sign in terms:
                value = left
                if shift:
                    count, value = function.values, function.values + 1
                    function.values += 2
                    items.extend((
                        Instruction("const", count, (), item.type, shift),
                        Instruction("binary", value, (left, count), item.type, "<<"),
                    ))
                symbolic.append((value, sign))
            symbolic.sort(key=lambda term: -term[1])
            value, first_sign = symbolic[0]
            negate = first_sign < 0
            for operand, sign in symbolic[1:]:
                result = function.values
                function.values += 1
                items.append(Instruction("binary", result, (value, operand), item.type,
                                         "+" if sign == first_sign else "-"))
                value = result
            if negate:
                items.append(Instruction("unary", item.dst, (value,), item.type, "-"))
            else:
                items.append(Instruction("copy", item.dst, (value,), item.type))
            changed = True
        block.instructions = items
    return changed


def reduce_strength(function):
    """Replace exact power-of-two arithmetic with shifts and masks.

    Multiplication by a positive power of two has the same target-width
    result as a left shift.  Division and remainder reductions are limited to
    unsigned values, where truncation and bit operations agree exactly.
    """
    constants = {
        instruction.dst: instruction.extra
        for block in function.blocks
        for instruction in block.instructions
        if instruction.op == "const" and instruction.dst is not None
    }
    changed = False
    blocks = []
    for block in function.blocks:
        rewritten = []
        for instruction in block.instructions:
            if instruction.op != "binary":
                rewritten.append(instruction)
                continue
            left, right = instruction.args
            left_constant = constants.get(left)
            right_constant = constants.get(right)
            operator = instruction.extra
            if operator == "*" and left_constant is not None and right_constant is None:
                left, right = right, left
                left_constant, right_constant = right_constant, left_constant
            replacement = None
            operand = None
            if operator == "*" and isinstance(right_constant, int):
                if right_constant == 0:
                    replacement = Instruction("const", instruction.dst, (), instruction.type, 0)
                elif right_constant == 1:
                    replacement = Instruction("copy", instruction.dst, (left,), instruction.type)
                elif right_constant > 0 and right_constant & (right_constant - 1) == 0:
                    operand = right_constant.bit_length() - 1
                    operator = "<<"
            elif (
                operator in ("/", "%")
                and not instruction.type.signed
                and isinstance(right_constant, int)
                and right_constant > 0
                and right_constant & (right_constant - 1) == 0
            ):
                operand = right_constant.bit_length() - 1 if operator == "/" else right_constant - 1
                operator = ">>" if instruction.extra == "/" else "&"
            if (
                enabled("two_term_constant_multiplication") and operator == "*"
                and replacement is None and instruction.type.size == 4
                and right_constant is not None and 1 < right_constant < (1 << 31)
                and left_constant is None
            ):
                constant = right_constant
                low = constant & -constant
                high = constant - low
                if high and high & (high - 1) == 0:
                    combine = "+"
                else:
                    high = constant + low
                    combine = "-" if high & (high - 1) == 0 else None
                if combine is not None:
                    terms = []
                    for bit in (high, low):
                        if bit == 1:
                            terms.append(left)
                            continue
                        count, term = function.values, function.values + 1
                        function.values += 2
                        rewritten.extend((
                            Instruction("const", count, (), instruction.type, bit.bit_length() - 1),
                            Instruction("binary", term, (left, count), instruction.type, "<<"),
                        ))
                        terms.append(term)
                    replacement = Instruction(
                        "binary", instruction.dst, tuple(terms), instruction.type, combine,
                    )

            if replacement is not None:
                rewritten.append(replacement)
                if replacement.op == "const":
                    constants[instruction.dst] = replacement.extra
                changed = True
            elif operand is not None:
                value = function.values
                function.values += 1
                constant = Instruction("const", value, (), instruction.type, operand)
                rewritten.extend((constant, Instruction("binary", instruction.dst, (left, value), instruction.type, operator)))
                constants[value] = operand
                changed = True
            else:
                rewritten.append(instruction)
        blocks.append(BasicBlock(block.label, rewritten))
    function.blocks = blocks
    return changed
