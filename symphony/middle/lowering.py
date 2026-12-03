"""Mandatory target-independent lowering before SSA construction."""

from .ir import Instruction
from ..runtime.intrinsics import NAMES as INTRINSIC_NAMES


def lower_intrinsics(function, *, memory_safety=False):
    """Replace direct calls to built-in device functions with target IR ops."""
    rewritten = []
    for instruction in function.instructions:
        if instruction.op == "direct_call" and instruction.extra in INTRINSIC_NAMES:
            if instruction.extra == "__dyn_heap_remaining" and not memory_safety:
                rewritten.append(Instruction(
                    "const", instruction.dst, (), instruction.type, 0xFFFFFFFF,
                ))
                continue
            instruction = Instruction(
                "intrinsic",
                instruction.dst,
                instruction.args,
                instruction.type,
                instruction.extra,
            )
        rewritten.append(instruction)
    function.instructions = rewritten
