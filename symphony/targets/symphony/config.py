"""Symphony-family target options and generated image metadata."""

from dataclasses import asdict, dataclass

from ...middle.model import CompileError

PRESETS = ("normal", "strict", "assembly")


@dataclass(frozen=True)
class Target:
    ram_size: int = 16 * 1024 * 1024
    persistent_size: int = 0
    load_address: int = 0
    pic: bool = False
    bss_mode: str | None = None
    isa: str = "symphony"
    preset: str = "normal"

    def __post_init__(self):
        if self.bss_mode is None:
            mode = "assume-zeroed" if self.preset == "assembly" else "auto"
            object.__setattr__(self, "bss_mode", mode)

    @property
    def strict_isa(self):
        return self.preset in ("strict", "assembly")

    def validate(self):
        if self.preset not in PRESETS:
            raise CompileError(f"unknown preset: {self.preset}")
        if self.strict_isa and self.pic:
            raise CompileError(
                f"--preset {self.preset} requires a fixed address; --pic is unsupported"
            )
        if self.preset == "assembly" and self.bss_mode != "assume-zeroed":
            raise CompileError("--preset assembly requires --bss=assume-zeroed")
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
        if self.isa not in ("dynphony", "symphony"):
            raise CompileError("ISA must be 'dynphony' or 'symphony'")
        if self.bss_mode not in ("auto", "never", "assume-zeroed"):
            raise CompileError(
                "BSS mode must be 'auto', 'never', or 'assume-zeroed'"
            )

    @property
    def fixed_instruction_width(self):
        return 4 if self.isa == "symphony" else 0


@dataclass
class Image:
    binary: bytes
    symbols: dict
    target: Target
    frames: dict
    assembly: str | None = None

    def metadata(self):
        target = asdict(self.target)
        if self.target.preset == "normal":
            del target["preset"]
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
