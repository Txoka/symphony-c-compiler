"""Side-effect-free algebraic simplification over persistent SSA."""

from ..ir import BasicBlock, Instruction
from ..model import Type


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
