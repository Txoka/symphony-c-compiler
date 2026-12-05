"""Side-effect-free algebraic simplification over persistent SSA."""

from ..ir import BasicBlock, Instruction
from ..model import Type, UINT


def simplify_algebra(function):
    """Replace integer identities with copies or constants.

    SSA values denote already-evaluated expressions, so each rewrite is safe:
    unlike an AST-level simplifier, replacing ``x * 0`` (were it supported)
    could not accidentally remove evaluation of ``x``.  We deliberately keep
    this pass to identities which preserve the target's integer semantics.
    Constant-only expressions are SCCP's responsibility.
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
            replacement = None
            if instruction.op == "binary":
                left, right = instruction.args
                left_constant = constants.get(left)
                right_constant = constants.get(right)
                operator = instruction.extra

                if right_constant == 0 and operator in ("+", "-", "|", "^", "<<", ">>"):
                    replacement = Instruction("copy", instruction.dst, (left,), instruction.type)
                elif left_constant == 0 and operator in ("+", "|", "^"):
                    replacement = Instruction("copy", instruction.dst, (right,), instruction.type)
                elif (left_constant == 0 or right_constant == 0) and operator == "&":
                    replacement = Instruction("const", instruction.dst, (), instruction.type, 0)
                elif left == right and operator in ("-", "^"):
                    replacement = Instruction("const", instruction.dst, (), instruction.type, 0)
                elif left == right and operator in ("&", "|"):
                    replacement = Instruction("copy", instruction.dst, (left,), instruction.type)
                elif left == right and operator in ("==", "<=", ">="):
                    replacement = Instruction("const", instruction.dst, (), instruction.type, 1)
                elif left == right and operator in ("!=", "<", ">"):
                    replacement = Instruction("const", instruction.dst, (), instruction.type, 0)
                elif right_constant == 1 and operator == "/":
                    replacement = Instruction("copy", instruction.dst, (left,), instruction.type)
                elif right_constant == 1 and operator == "%":
                    replacement = Instruction("const", instruction.dst, (), instruction.type, 0)
                elif operator == "|" and right_constant is not None:
                    mask = (1 << (instruction.type.size * 8)) - 1
                    if right_constant & mask == mask:
                        replacement = Instruction(
                            "const", instruction.dst, (), instruction.type, right_constant & mask
                        )
                elif operator == "&" and right_constant is not None:
                    mask = (1 << (instruction.type.size * 8)) - 1
                    if right_constant & mask == mask:
                        replacement = Instruction("copy", instruction.dst, (left,), instruction.type)
            rewritten.append(replacement or instruction)
            changed |= replacement is not None
        blocks.append(BasicBlock(block.label, rewritten))
    function.blocks = blocks
    return changed

def simplify_narrow_store_operands(function):
    """Let byte and halfword stores truncate integer SSA operands."""
    definitions = {
        item.dst: item for block in function.blocks for item in block.instructions
        if item.dst is not None
    }
    changed = False
    for block in function.blocks:
        for index, item in enumerate(block.instructions):
            if item.op != "store" or item.type.kind != "int" or item.type.size not in (1, 2):
                continue
            address, value = item.args
            source = value
            while True:
                cast = definitions.get(source)
                if cast is None or cast.op != "cast" or cast.type.kind != "int":
                    break
                original = definitions.get(cast.args[0])
                if (
                    original is None or original.type.kind != "int"
                    or min(cast.type.size, original.type.size) < item.type.size
                ):
                    break
                source = cast.args[0]
            if source != value:
                block.instructions[index] = Instruction(
                    "store", None, (address, source), item.type,
                )
                changed = True
    return changed



def fold_signed_load_bias(function):
    """Fold sign extension plus the sign-bit bias into a raw-bit XOR."""
    definitions = {}
    uses = {}
    for block in function.blocks:
        for item in block.instructions:
            if item.dst is not None:
                definitions[item.dst] = item
            operands = (value for _, value in item.extra) if item.op == "phi" else item.args
            for value in operands:
                uses.setdefault(value, []).append(item)

    changed = False
    for block in function.blocks:
        for add in block.instructions:
            if add.op != "binary" or add.extra != "+" or not add.type.integer or add.type.size != 4:
                continue
            cast, bias = (definitions.get(arg) for arg in add.args)
            if cast is not None and cast.op == "const":
                cast, bias = bias, cast
            if (
                cast is None or cast.op != "cast" or not cast.type.integer
                or cast.type.size != 4 or bias is None or bias.op != "const"
                or uses.get(cast.dst) != [add]
            ):
                continue
            load = definitions.get(cast.args[0])
            if (
                load is None or load.op != "load" or load.type.kind != "int"
                or not load.type.signed or load.type.size not in (1, 2)
                or bias.extra != 1 << (8 * load.type.size - 1)
                or uses.get(load.dst) != [cast]
            ):
                continue
            load.type = Type(size=load.type.size, signed=False, qualifiers=load.type.qualifiers)
            add.extra = "^"
            changed = True
    return changed


def combine_unsigned_carries(function):
    """Combine the two overflow tests of a three-operand word add or subtract."""
    definitions = {}
    use_counts = {}
    for block in function.blocks:
        for item in block.instructions:
            if item.dst is not None:
                definitions[item.dst] = item
            operands = (v for _, v in item.extra) if item.op == "phi" else item.args
            for value in operands:
                use_counts[value] = use_counts.get(value, 0) + 1

    def binary(value, operator):
        item = definitions.get(value)
        if item is not None and item.op == "binary" and item.extra == operator and item.type == UINT:
            return item
        return None

    def is_bit(value):
        # A loop phi can feed itself through an OR of comparisons. Check
        # every input in the recurrence, including the values entering it.
        pending, visited = [value], set()
        while pending:
            value = pending.pop()
            if value in visited:
                continue
            visited.add(value)
            item = definitions.get(value)
            if item is None:
                return False
            if item.op == "const" and item.extra in (0, 1):
                continue
            if item.op == "binary" and item.extra in ("==", "!=", "<", "<=", ">", ">="):
                continue
            if item.op == "phi":
                pending.extend(v for _, v in item.extra)
            elif item.op in ("copy", "cast") or item.op == "binary" and item.extra in ("&", "|", "^"):
                pending.extend(item.args)
            else:
                return False
        return True

    def match(first, second, earlier):
        if first is None or second is None:
            return None
        result, partial = second.args
        add = binary(partial, "+")
        add_with_bit = binary(result, "+")
        if add is not None and add_with_bit is not None and partial in add_with_bit.args:
            bit = add_with_bit.args[1] if add_with_bit.args[0] == partial else add_with_bit.args[0]
            if first.args[0] == partial and first.args[1] in add.args and is_bit(bit):
                return "+", *add.args, result

        partial, bit = second.args
        subtract = binary(partial, "-")
        result = earlier.get((partial, bit))
        if subtract is not None and result is not None and first.args == subtract.args and is_bit(bit):
            return "-", *subtract.args, result
        return None

    changed = False
    for block in function.blocks:
        earlier_subtractions = {}
        rewritten = []
        for item in block.instructions:
            if binary(item.dst, "-") is item:
                earlier_subtractions[item.args] = item.dst
            combine = None
            if item.op == "binary" and item.extra == "|" and item.type == UINT:
                left, right = item.args
                if use_counts[left] == use_counts[right] == 1:
                    a, b = binary(left, "<"), binary(right, "<")
                    combine = match(a, b, earlier_subtractions) or match(b, a, earlier_subtractions)
            if combine is None:
                rewritten.append(item)
                continue

            operator, a, b, result = combine

            def emit(op, args=(), extra=None):
                value = function.values
                function.values += 1
                rewritten.append(Instruction(op, value, args, UINT, extra))
                return value

            if operator == "+":
                # Carry out of the sign bit: generate, or propagate if the
                # result bit cleared. The extra input is exactly one bit.
                generate = emit("binary", (a, b), "&")
                propagate = emit("binary", (a, b), "|")
                complement = emit("unary", (result,), "~")
                propagated = emit("binary", (propagate, complement), "&")
            else:
                generate = emit("binary", (emit("unary", (a,), "~"), b), "&")
                unequal = emit("binary", (a, b), "^")
                propagate = emit("unary", (unequal,), "~")
                propagated = emit("binary", (propagate, result), "&")
            bits = emit("binary", (generate, propagated), "|")
            shift = emit("const", extra=UINT.size * 8 - 1)
            rewritten.append(Instruction("binary", item.dst, (bits, shift), UINT, ">>"))
            changed = True
        block.instructions = rewritten
    return changed
