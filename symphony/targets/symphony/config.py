"""Symphony-family target options and generated image metadata."""

from dataclasses import asdict, dataclass
from typing import Literal

from ...middle.model import CompileError

ISAS = ("symphony", "comphony", "symphony-ext", "comphony-ext")
ISA_ALIASES = {
    alias + suffix: "comphony" + suffix
    for alias in ("dynphony", "dymphony")
    for suffix in ("", "-ext")
}
LOWERINGS = ("asm", "bin")
MAX_ASM_DATA_BITS = 64
MEMORY_SAFETY_MODES = ("off", "partial", "full", "on")


class ImageCapacityError(CompileError):
    """The linked image and stack frames exceed available target RAM."""


@dataclass(frozen=True)
class Target:
    ram_size: int = 16 * 1024 * 1024
    persistent_size: int = 0
    load_address: int = 0
    pic: bool = False
    bss_mode: str | None = None
    isa: str = "symphony"
    lowering: str = "bin"
    memory_safety: bool | Literal["partial"] = False
    asm_data_bits: int = MAX_ASM_DATA_BITS

    def __post_init__(self):
        object.__setattr__(self, "isa", ISA_ALIASES.get(self.isa, self.isa))
        if self.bss_mode is None:
            mode = "assume-zeroed" if self.lowering == "asm" else "auto"
            object.__setattr__(self, "bss_mode", mode)

    @property
    def strict_isa(self):
        return not self.isa.endswith("-ext")

    @property
    def checks_heap_growth(self):
        return self.memory_safety is True or self.memory_safety == "partial"

    @property
    def checks_fixed_stack_growth(self):
        return self.memory_safety is True

    def validate(self):
        if not 8 <= self.asm_data_bits <= MAX_ASM_DATA_BITS or self.asm_data_bits % 8:
            raise CompileError(f"--asm-data-bits must be a multiple of 8 from 8 to {MAX_ASM_DATA_BITS}")
        if self.memory_safety is not False and not self.checks_heap_growth:
            raise CompileError("invalid memory safety mode")
        if self.isa not in ISAS:
            raise CompileError(f"unknown target: {self.isa}")
        if self.lowering not in LOWERINGS:
            raise CompileError(f"unknown lowering: {self.lowering}")
        if self.strict_isa and self.pic:
            raise CompileError("--pic is unsupported on base targets; select an -ext target")
        if self.lowering == "asm" and self.bss_mode != "assume-zeroed":
            raise CompileError("--lowering asm requires --bss=assume-zeroed")
        for name, size in (
            ("RAM", self.ram_size),
            ("persistent memory", self.persistent_size),
        ):
            if size == 0 and name != "RAM":
                continue
            if size < 4 or size > 2**32 or size & (size - 1):
                raise CompileError(
                    f"{name} size must be a power of two from 4 to 2^32"
                )
        if not 0 <= self.load_address < 2**32:
            raise CompileError("load address must fit 32 bits")
        if self.bss_mode not in ("auto", "never", "assume-zeroed"):
            raise CompileError(
                "BSS mode must be 'auto', 'never', or 'assume-zeroed'"
            )

    @property
    def fixed_instruction_width(self):
        return 4 if self.isa in ("symphony", "symphony-ext") else 0


@dataclass
class Image:
    binary: bytes
    symbols: dict
    target: Target
    frames: dict
    assembly: str | None = None

    def metadata(self):
        target = asdict(self.target)
        return {
            "target": target,
            "image_size": len(self.binary),
            "symbols": self.symbols,
            "frame_sizes": self.frames,
            "symbol_addressing": (
                "image-relative offsets" if self.target.pic else "absolute addresses"
            ),
        }


__all__ = ["Image", "Target"]
