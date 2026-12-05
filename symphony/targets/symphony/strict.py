"""Stock Symphony instruction forms and their compact Dynphony equivalent."""

from dataclasses import dataclass

from ...middle.model import CompileError
from . import isa


# Positions are relative to a four-byte word, with compact encodings padded
# on the right before decoding. The stock ISA fixes every unused bit.
FIELD_BITS = {
    "d": (20, 0xF),
    "a": (16, 0xF),
    "b": (8, 0xF),
    "u16": (0, 0xFFFF),
}


@dataclass(frozen=True)
class Form:
    mnemonic: str
    size: int
    operands: tuple[str, ...] = ()
    fixed: int = 0

    def decode(self, word):
        values = []
        variable_bits = 0
        for operand in self.operands:
            field = operand.strip("[]")
            shift, mask = FIELD_BITS[field]
            variable_bits |= mask << shift
            value = (word >> shift) & mask
            value = f"{value:#x}" if field == "u16" else isa.register_name(value)
            values.append(f"[{value}]" if operand.startswith("[") else value)
        if (word & 0xFFFFFF & ~variable_bits) != self.fixed:
            return None
        return values


def _stock_forms():
    forms = {
        0x00: Form("nop", 1),
        0x02: Form("out", 3, ("b",)),
        0x12: Form("out", 4, ("u16",)),
        0x04: Form("screen", 3, ("a", "b")),
        0x14: Form("screen", 4, ("a", "u16")),
        isa.JUMP["jmp"]: Form("jmp", 3, ("b",), 0x0F0000),
    }
    for opcode, name in (
        (1, "in"), (3, "keyboard"), (5, "time_0"), (6, "time_1"), (7, "counter"),
    ):
        forms[opcode] = Form(name, 2, ("d",))
    for name, opcode in isa.ALU.items():
        operands = ("a",) if name == "cmp" else ("d", "a")
        fixed = 0xF00000 if name == "cmp" else 0
        forms[opcode] = Form(name, 3, (*operands, "b"), fixed)
        forms[opcode + 0x10] = Form(name, 4, (*operands, "u16"), fixed)
    for name, opcode in isa.JUMP.items():
        forms[opcode + 0x10] = Form(name, 4, ("u16",), 0x0F0000)
    for index, suffix in enumerate(("8", "16", "32", None)):
        load = f"load_{suffix}" if suffix else "pload"
        store = f"store_{suffix}" if suffix else "pstore"
        forms[0x60 + index] = Form(load, 3, ("d", "[b]"))
        forms[0x70 + index] = Form(load, 4, ("d", "[u16]"))
        forms[0x64 + index] = Form(store, 3, ("[b]", "a"))
        forms[0x74 + index] = Form(store, 4, ("[u16]", "a"))
    return forms


STOCK_FORMS = _stock_forms()
EXTENDED_FORMS = {
    **STOCK_FORMS,
    isa.HALT_OPCODE: Form("halt", 1),
    **{
        opcode: Form(name, 3, ("b",), 0x0F0000)
        for name, opcode in isa.JUMP.items()
    },
}


def decode_text(code, target):
    """Validate the executable bytes and yield offsets and assembly operands."""
    forms = STOCK_FORMS if target.strict_isa else EXTENDED_FORMS
    offset = 0
    while offset < len(code):
        opcode = code[offset]
        address = target.load_address + offset
        form = forms.get(opcode)
        if form is None:
            raise CompileError(f"opcode {opcode:#04x} at {address:#x} is outside the strict ISA")
        size = target.fixed_instruction_width or form.size
        encoded = code[offset:offset + size]
        if len(encoded) != size:
            raise CompileError(f"truncated strict instruction at {address:#x}")
        operands = form.decode(int.from_bytes(encoded.ljust(4, b"\0"), "big"))
        if operands is None:
            raise CompileError(f"invalid strict encoding at {address:#x}: {encoded.hex(' ')}")
        yield offset, form.mnemonic, operands
        offset += size


def preserves_registers(code, target, registers):
    """Check a straight-line run of encoded instructions for register writes."""
    forms = STOCK_FORMS if target.strict_isa else EXTENDED_FORMS
    offset = 0
    while offset < len(code):
        form = forms.get(code[offset])
        if form is None or form.mnemonic in isa.JUMP or form.mnemonic == "halt":
            return False
        size = target.fixed_instruction_width or form.size
        if offset + size > len(code):
            return False
        if form.operands and form.operands[0] == "d":
            destination = code[offset + 1] >> 4
            if destination in registers:
                return False
        if form.mnemonic == "cmp" and isa.Register.FLAGS in registers:
            return False
        offset += size
    return True
