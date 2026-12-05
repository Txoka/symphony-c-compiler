"""Symbolic Symphony-family assembly, relocation, and final control relaxation."""

from ...middle.model import CompileError
from . import isa
from .abi import ABI


class ConditionalBranchRangeError(CompileError):
    """A strict conditional branch cannot reach its absolute target."""


class Assembler:
    def __init__(self, target):
        self.target = target
        self.code = bytearray()
        self.labels = {}
        self.fixups = []
        self.control_fixups = []
        self.control_targets = {}

    def emit(self, data):
        data = bytes(data)
        if not self.target.fixed_instruction_width:
            self.code.extend(data)
            return
        position = 0
        while position < len(data):
            opcode = data[position]
            if opcode in (0, 8):
                size = 1
            elif opcode in (1, 3, 5, 6, 7):
                size = 2
            elif opcode in (2, 4) or 0x20 <= opcode <= 0x77:
                size = 4 if opcode & 0x10 else 3
            elif opcode == 0x12 or opcode == 0x14:
                size = 4
            else:
                raise CompileError(f"cannot pad unknown Symphony opcode {opcode:#x}")
            instruction = data[position:position + size]
            if len(instruction) != size:
                raise CompileError("truncated instruction while emitting Symphony")
            self.code.extend(instruction)
            self.code.extend(bytes(4 - size))
            position += size

    def emit_data(self, data):
        self.code.extend(data)

    def _call_bytes(self, target, immediate=False):
        return isa.link_call(
            target,
            immediate,
            return_offset=12 if self.target.fixed_instruction_width else None,
        )

    def call_register(self, register):
        self.emit(self._call_bytes(register))

    def label(self, name):
        if name in self.labels:
            raise CompileError(f"duplicate backend symbol {name}")
        self.labels[name] = len(self.code)

    def address(self, register, label, addend=0):
        self.fixups.append((len(self.code), register, label, addend))
        self.emit(isa.constant(register, 0))
        if self.target.pic:
            self.emit(isa.alu("add", register, ABI.pic_base_register, register))

    def branch(self, op, label, scratch=None):
        scratch = ABI.scratch_register if scratch is None else scratch
        if not self.target.pic:
            if self.target.strict_isa and op != "jmp":
                placeholder = isa.jump(op, 0, True)
                old_size = 4
            else:
                placeholder = isa.constant(scratch, 0) + isa.jump("jmp", scratch)
                old_size = 16 if self.target.fixed_instruction_width else len(placeholder)
            self.control_fixups.append(
                (len(self.code), "branch", op, label, old_size, scratch)
            )
            self.emit(placeholder)
            return
        self.address(scratch, label)
        self.emit(isa.jump(op, scratch))

    def call(self, label):
        if not self.target.pic:
            old_size = 24 if self.target.fixed_instruction_width else 21
            self.control_fixups.append(
                (len(self.code), "call", None, label, old_size,
                 ABI.call_target_register)
            )
            self.emit(
                isa.constant(ABI.call_target_register, 0)
                + self._call_bytes(ABI.call_target_register)
            )
            return
        self.address(ABI.call_target_register, label)
        self.call_register(ABI.call_target_register)

    def relax_controls(self):
        """Shrink symbolic fixed-address branches/calls after final layout."""
        if not self.control_fixups:
            return
        short_sizes = {"branch": 4, "call": 12 if self.target.fixed_instruction_width else 10}
        # In strict mode, start with the smallest possible layout so a label
        # only fails the U16 check if it remains out of range after layout.
        choices = {
            offset: short_sizes[kind] if self.target.strict_isa else old_size
            for offset, kind, _, _, old_size, _ in self.control_fixups
        }

        def translated(position):
            return position - sum(
                old_size - choices[offset]
                for offset, _, _, _, old_size, _ in self.control_fixups
                if offset < position
            )

        while True:
            changed = False
            for offset, kind, _, label, old_size, _ in self.control_fixups:
                if label not in self.labels:
                    raise CompileError(f"undefined symbol: {label}")
                target = self.target.load_address + translated(self.labels[label])
                size = short_sizes[kind] if target <= 0xFFFF else old_size
                if choices[offset] != size:
                    choices[offset] = size
                    changed = True
            if not changed:
                break

        original = bytes(self.code)
        rebuilt = bytearray()
        cursor = 0
        for offset, kind, op, label, old_size, scratch in sorted(self.control_fixups):
            rebuilt.extend(original[cursor:offset])
            target = self.target.load_address + translated(self.labels[label])
            immediate = target <= 0xFFFF
            if kind == "branch":
                if self.target.strict_isa and not immediate and op != "jmp":
                    raise ConditionalBranchRangeError(
                        f"{op} target {label} at {target:#x} exceeds the strict U16 range"
                    )
                selected = isa.jump(op, target if immediate else scratch, immediate)
            else:
                selected = self._call_bytes(target if immediate else scratch, immediate)
            if not immediate:
                selected = isa.constant(scratch, target) + selected
            encoded = self._padded(selected)
            if self.target.preset == "assembly":
                jump_width = 4 if immediate or self.target.fixed_instruction_width else 3
                self.control_targets[len(rebuilt) + len(encoded) - jump_width] = label
            rebuilt.extend(encoded)
            cursor = offset + old_size
        rebuilt.extend(original[cursor:])
        self.code = rebuilt
        self.labels = {
            label: translated(offset) for label, offset in self.labels.items()
        }
        self.fixups = [
            (translated(offset), register, label, addend)
            for offset, register, label, addend in self.fixups
        ]
        self.control_fixups.clear()

    def _padded(self, data):
        if not self.target.fixed_instruction_width:
            return data
        saved = self.code
        self.code = bytearray()
        self.emit(data)
        result = bytes(self.code)
        self.code = saved
        return result

    def finish(self):
        self.relax_controls()
        for offset, register, label, addend in self.fixups:
            if label not in self.labels:
                raise CompileError(f"undefined symbol: {label}")
            value = (
                self.labels[label]
                + addend
                + (0 if self.target.pic else self.target.load_address)
            )
            self.code[offset : offset + 12] = isa.constant(register, value)


__all__ = ["Assembler"]
