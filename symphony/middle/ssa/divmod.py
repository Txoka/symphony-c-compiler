"""Combine a matching unsigned remainder and quotient calculation.

The Symphony ISA has no divide instruction.  Both ``/`` and ``%`` therefore
call the same software routine, but calling it twice repeats the entire
shift/subtract algorithm.  When a remainder is immediately stored and the
same operands are subsequently divided, pass that store as an out-parameter
and perform the operation once.
"""

from ..analysis.memory import MemoryLocations, instruction_writes
from ..ir import Instruction
from ..model import Symbol, UINT, pointer
from .optimizations import enabled


def pair_unsigned_divmod(function):
    """Replace ``r = a % b; q = a / b`` with one runtime call when safe.

    The paired call writes the remainder to a private stack word. Distinct
    loads count as equal operands only when they read the same unchanged bytes.
    """
    changed = False
    locations = MemoryLocations(function, ())
    local_reads = {}
    for value, item in locations.definitions.items():
        if item.op == "load" and "volatile" not in item.type.qualifiers:
            region = locations.access(item.args[0], item.type.size)
            if region is not None and region.kind == "local":
                local_reads[value] = (region, item.type)
    all_constants = {
        instruction.dst: instruction.extra
        for block in function.blocks
        for instruction in block.instructions
        if instruction.op == "const"
    }
    all_uses = {}
    for candidate_block in function.blocks:
        for instruction in candidate_block.instructions:
            for position, value in enumerate(instruction.args):
                if isinstance(value, int):
                    all_uses.setdefault(value, []).append((instruction, position))
            if instruction.op == "phi":
                for predecessor, value in instruction.extra:
                    if isinstance(value, int):
                        all_uses.setdefault(value, []).append((instruction, predecessor))
    for block in function.blocks:
        constants = all_constants
        instructions = block.instructions
        positions = {item.dst: i for i, item in enumerate(instructions) if item.dst is not None}
        removed = set()
        inserted = {}
        block_changed = False
        for index, modulo in enumerate(instructions):
            if (
                modulo.op != "binary"
                or modulo.extra != "%"
                or modulo.type.signed
            ):
                continue
            modulo_uses = all_uses.get(modulo.dst, ())
            following = {id(item) for item in instructions[index + 1:]}
            if not modulo_uses or any(id(user) not in following for user, _ in modulo_uses):
                continue
            for later in instructions[index + 1:]:
                if later.op in ("call", "direct_call", "intrinsic"):
                    break
                if later.op in ("store", "zero") and (
                    not enabled("alias_aware_divmod_pairing") or "volatile" in later.type.qualifiers
                ):
                    break
                if (
                    later.op == "binary"
                    and later.extra == "/"
                    and not later.type.signed
                    and all(_same_operand(a, b, constants, local_reads, positions, instructions, locations)
                            for a, b in zip(later.args, modulo.args))
                ):
                    slot_key = f"{function.name}.__divmod_remainder.{function.values}"
                    function.locals.append(Symbol("__divmod_remainder", UINT, "local", slot_key))
                    address = function.values
                    function.values += 1
                    inserted[id(modulo)] = [
                        Instruction("local_addr", address, (), pointer(UINT), slot_key),
                        Instruction(
                        "direct_call",
                        later.dst,
                        (*modulo.args, address),
                        later.type,
                        "__dyn_udivmod_pair",
                        ),
                        Instruction("load", modulo.dst, (address,), modulo.type),
                    ]
                    removed.add(id(later))
                    changed = True
                    block_changed = True
                    break
        if block_changed:
            rewritten = []
            for instruction in instructions:
                if id(instruction) in removed:
                    continue
                if id(instruction) in inserted:
                    rewritten.extend(inserted[id(instruction)])
                else:
                    rewritten.append(instruction)
            block.instructions = rewritten
    return changed


__all__ = ["pair_unsigned_divmod"]


def _same_operand(a, b, constants, reads, positions, instructions, locations):
    if a == b or (a in constants and b in constants and constants[a] == constants[b]):
        return True
    if a not in reads or reads[a] != reads.get(b) or a not in positions or b not in positions:
        return False
    region, _ = reads[a]
    first, last = sorted((positions[a], positions[b]))
    return not any(
        write is None or region.overlaps(write)
        for item in instructions[first + 1:last]
        for write in instruction_writes(item, locations, {})
    )
