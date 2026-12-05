"""Regression tests for target selection and instruction encodings."""

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from itertools import product
from unittest.mock import patch

from symphony.compiler import compile_source
from symphony.emulator import Machine, native_available, native_run
from symphony.middle.ir import ModuleIR
from symphony.middle.model import CompileError
from symphony.middle.ssa.optimizations import OPTIMIZATIONS
from symphony.targets.symphony import Target
from symphony.targets.symphony.assembler import Assembler
from symphony.targets.symphony.backend import Backend
from symphony.targets.symphony.strict import decode_text


ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "gcc-backend/symphony-gcc/tools"
BRANCH = """
unsigned int input(void);
void output(unsigned int x);
int main(void) {
    unsigned x = input();
    if (x == 7) output(11); else output(22);
    return x;
}
"""


class TargetTests(unittest.TestCase):
    def test_strict_controls_at_fixed_addresses(self):
        for isa in ("symphony", "dynphony"):
            with self.subTest(isa=isa):
                result = compile_source(BRANCH, target=Target(isa=isa))
                normal = compile_source(BRANCH, target=Target(isa=isa + "-ext"))
                halt = normal.image.symbols["_halt"]
                self.assertEqual(normal.image.binary[halt], 0x08)
                self.assertEqual(result.image.binary[result.image.symbols["_halt"]], 0x58)
                extended = Machine(normal.image.binary, inputs=[7], symphony=isa == "symphony")
                self.assertEqual(extended.run(), 7)
                self.assertEqual(extended.pc, halt)
                for value, expected in ((7, 11), (8, 22)):
                    machine = Machine(result.image.binary, inputs=[value],
                                      symphony=isa == "symphony")
                    self.assertEqual(machine.run(result.image.symbols["_halt"]), value)
                    self.assertEqual(machine.outputs, [expected])

                with self.assertRaisesRegex(CompileError, "exceeds the strict U16 range"):
                    compile_source(BRANCH, target=Target(isa=isa,
                                                         load_address=0x10000))
                for lowering in ("bin", "asm"):
                    with self.assertRaisesRegex(CompileError, "--pic is unsupported"):
                        compile_source(BRANCH, target=Target(isa=isa, lowering=lowering, pic=True))

                high = compile_source("int main(void) { return 7; }",
                                      target=Target(isa=isa, lowering="asm",
                                                    load_address=0x10000))
                self.assertIn("jmp r7  // target: _halt", high.image.assembly)

    def test_extended_pic_round_trip_through_assembly(self):
        for isa in ("symphony-ext", "comphony-ext"):
            with self.subTest(isa=isa), tempfile.TemporaryDirectory() as directory:
                paths = Path(directory)
                source = paths / "test.asm"
                obj = paths / "test.o"
                binary = paths / "test.bin"
                target = Target(isa=isa, lowering="asm", pic=True, load_address=0x200)
                image = compile_source(BRANCH, target=target).image
                self.assertIn("    halt\n", image.assembly)
                self.assertRegex(image.assembly, r"(?m)^    j(?:e|ne) r[0-9]+  // target: [A-Za-z_]\w*$")
                source.write_text(image.assembly)
                flags = ["-mdynphony"] if isa == "comphony-ext" else []
                subprocess.run([sys.executable, str(TOOLS / "symphony_as.py"), *flags,
                                "-o", str(obj), str(source)], check=True, capture_output=True)
                subprocess.run([sys.executable, str(TOOLS / "symphony_ld.py"),
                                "-o", str(binary), str(obj)], check=True, capture_output=True)
                self.assertEqual(binary.read_bytes(), image.binary)
                machine = Machine(image.binary, load_address=0x12345, inputs=[8],
                                  symphony=isa == "symphony-ext")
                self.assertEqual(machine.run(), 8)
                self.assertEqual(machine.outputs, [22])
                if native_available(machine.symphony):
                    native = Machine(image.binary, load_address=0x12345, inputs=[8],
                                     symphony=machine.symphony)
                    self.assertEqual(native_run(native), 8)
                    self.assertEqual((native.pc, native.steps), (machine.pc, machine.steps))

    def test_fixed_return_address_relaxation(self):
        for isa, width in (("symphony", 4), ("comphony", 3)):
            for indirect in (False, True):
                short_size = 4 + (width if indirect else 4)
                for resume in (0xFFFF, 0x10000):
                    for optimize in (False, True):
                        with (
                            self.subTest(isa=isa, indirect=indirect, resume=resume, optimize=optimize),
                            patch.dict(OPTIMIZATIONS, fixed_return_addresses=optimize),
                        ):
                            origin = resume - short_size - (4 if width == 4 else 1)
                            target = Target(isa=isa, load_address=origin)
                            asm = Assembler(target)
                            asm.label("callee")
                            asm.emit(bytes([0]))
                            start = len(asm.code)
                            if indirect:
                                asm.call_register(1)
                            else:
                                asm.call("callee")
                            asm.label("resume")
                            asm.finish()
                            short = optimize and resume == 0xFFFF
                            self.assertEqual(asm.code[start], 0x31 if short else 0x07)
                            machine = Machine(asm.code, load_address=origin, symphony=width == 4)
                            machine.pc += start
                            machine.regs[1] = origin
                            for _ in range(2 if short else 3):
                                machine.step()
                            self.assertEqual(machine.pc, origin)
                            self.assertEqual(machine.regs[13], origin + asm.labels["resume"])

    def test_unsigned_narrow_load_uses_implicit_zero_extension(self):
        for kind, expected in (("unsigned", 0xFFFF), ("signed", 0xFFFFFFFF)):
            for optimize in (False, True):
                with self.subTest(kind=kind, optimize=optimize), patch.dict(
                    OPTIMIZATIONS, unsigned_load_zero_extension=optimize,
                ):
                    source = f"""
                        unsigned input(void);
                        {kind} short table[2] = {{1, 0xFFFF}};
                        int main(void) {{ return table[input() & 1]; }}
                    """
                    image = compile_source(source, target=Target(lowering="asm")).image
                    shift = "asr" if kind == "signed" else "lsr"
                    has_extension = any(
                        line.strip().startswith(shift + " ") and line.endswith(", 0x10")
                        for line in image.assembly.splitlines()
                    )
                    self.assertEqual(has_extension, kind == "signed" or not optimize)
                    machine = Machine(image.binary, inputs=[1], symphony=True)
                    self.assertEqual(machine.run(), expected)

    def test_relaxed_symbolic_add_and_literal_load_at_u16_boundary(self):
        for isa in ("symphony", "comphony"):
            for address in (0xFFFF, 0x10000):
                for pooled in (False, True):
                    with self.subTest(isa=isa, address=address, pooled=pooled), patch.dict(
                        OPTIMIZATIONS, low_literal_pool=pooled,
                    ):
                        asm = Assembler(Target(isa=isa))
                        asm.add_symbol(1, 2, "data", 3)
                        asm.load_constant(4, 0x12345678, "data")
                        asm.label("done")
                        asm.finish(lambda _: {"data": address})
                        machine = Machine(asm.code, ram_size=1 << 17, symphony=isa == "symphony")
                        machine.regs[2] = 17
                        machine.write(address, 0x12345678, 4)
                        self.assertEqual(machine.run(asm.labels["done"]), address + 17)
                        self.assertEqual(machine.regs[4], 0x12345678)
                        far_steps = 4 if pooled else 7
                        self.assertEqual(machine.steps, 2 if address == 0xFFFF else far_steps)

    def test_late_branch_cleanup_preserves_external_entries(self):
        for local in (False, True):
            with self.subTest(local=local):
                a = Assembler(Target(isa="symphony"))
                a.branch("jmp", "body")
                a.label("bridge", local=local)
                a.branch("jmp", "end")
                a.label("body")
                a.emit(bytes.fromhex("31 10 00 09"))
                a.label("end")
                a.finish()
                machine = Machine(a.code, symphony=True)
                self.assertEqual(machine.run(halt_address=a.labels["end"]), 9)
                self.assertEqual(machine.steps, 1 if local else 2)
                if not local:
                    machine.pc = a.labels["bridge"]
                    machine.step()
                    self.assertEqual(machine.pc, a.labels["end"])

    def test_exact_u16_boundary_and_fixed_bits(self):
        a = Assembler(Target(isa="dynphony", load_address=0xFFFA))
        a.branch("je", "limit")
        a.emit(bytes(1))
        a.label("limit")
        a.finish()
        self.assertEqual(a.code, bytes.fromhex("51 0f ff ff 00"))

        target = Target()
        for raw in ("49 0f 07 00", "51 01 00 04", "2a 12 00 00",
                    "68 10 02 00", "01 10 00 ff"):
            with self.subTest(raw=raw), self.assertRaises(CompileError):
                list(decode_text(bytes.fromhex(raw), target))

    def test_address_relaxation_uses_aligned_final_layout(self):
        for isa in ("symphony", "dynphony"):
            for addend, size, address in ((7, 4, 0xFFFF), (8, 12, 0x10008)):
                with self.subTest(isa=isa, addend=addend):
                    target = Target(isa=isa, load_address=0xFFF0)
                    a = Assembler(target)
                    a.address(1, "static", addend)
                    a.label("end")
                    a.finish(lambda text_size: {"static": (text_size + 7) & ~7})
                    self.assertEqual(len(a.code), size)
                    self.assertEqual(a.labels["end"], size)
                    machine = Machine(
                        a.code, load_address=0xFFF0, symphony=isa == "symphony"
                    )
                    self.assertEqual(machine.run(0xFFF0 + size), address)

    def test_symbolic_load_uses_absolute_operand_only_when_in_range(self):
        for isa in ("symphony", "dynphony"):
            for address in (0xFFFF, 0x10000):
                with self.subTest(isa=isa, address=address):
                    target = Target(isa=isa)
                    a = Assembler(target)
                    a.load_symbol(1, 1, "static")
                    a.label("end")
                    a.finish(lambda _: {"static": address})
                    expected_opcode = 0x70 if address <= 0xFFFF else 0x31
                    self.assertEqual(a.code[0], expected_opcode)
                    machine = Machine(a.code, ram_size=1 << 17, symphony=isa == "symphony")
                    machine.write(address, 42, 1)
                    self.assertEqual(machine.run(a.labels["end"]), 42)

    def test_symbolic_store_uses_absolute_operand_only_when_in_range(self):
        for isa in ("symphony", "dynphony"):
            for address in (0xFFFF, 0x10000):
                with self.subTest(isa=isa, address=address):
                    a = Assembler(Target(isa=isa))
                    a.store_symbol(1, 2, "static", scratch=1)
                    a.label("end")
                    a.finish(lambda _: {"static": address})
                    self.assertEqual(a.code[0], 0x74 if address <= 0xFFFF else 0x31)
                    machine = Machine(a.code, ram_size=1 << 17, symphony=isa == "symphony")
                    machine.regs[2] = 42
                    machine.run(a.labels["end"])
                    self.assertEqual(machine.read(address, 1), 42)

    def test_mixed_call_arguments_preserve_cycles_and_indirect_target(self):
        for indirect_target, parallel in product((None, 3), (False, True)):
            with (
                self.subTest(indirect_target=indirect_target, parallel=parallel),
                patch.dict(OPTIMIZATIONS, parallel_call_arguments=parallel),
            ):
                backend = Backend(ModuleIR([], []), Target(isa="dynphony"))
                backend.register_values = {1: 1, 2: 2, 3: 3, 7: 7}
                backend.rematerialized = {}
                backend.temp_offsets = {8: 16}
                count = backend.place_call_arguments(
                    (2, 1, 8, 7, 2, 1, 7, 2, 8), indirect_target
                )
                machine = Machine(backend.a.code, ram_size=4096)
                machine.regs[1] = 11
                machine.regs[2] = 22
                machine.regs[3] = 0x1234
                machine.regs[7] = 77
                machine.regs[11] = 1024
                machine.regs[14] = 2048
                machine.write(1008, 88, 4)
                machine.run(len(backend.a.code))

                self.assertEqual(list(machine.regs[1:8]), [22, 11, 88, 77, 22, 11, 77])
                self.assertEqual(count, 2)
                self.assertEqual(machine.regs[14], 2040)
                self.assertEqual(machine.read(2040, 4), 22)
                self.assertEqual(machine.read(2044, 4), 88)
                if indirect_target is not None:
                    self.assertEqual(machine.regs[15], 0x1234)

    def test_labeled_assembly_round_trips_with_initialized_data_and_virtual_bss(self):
        source = """
            unsigned int input(void);
            void output(unsigned int x);
            unsigned int persistent_load(unsigned int address);
            void persistent_store(unsigned int address, unsigned int value);
            unsigned initialized[2] = {9, 17};
            unsigned *pointer = &initialized[1];
            unsigned zeroed[64];
            int main(void) {
                unsigned x = input();
                if (x == 7) output(*pointer); else output(22);
                persistent_store(8, x);
                return initialized[x & 1] + zeroed[x & 63] + persistent_load(8);
            }
        """
        for isa in ("symphony", "dynphony"):
            with self.subTest(isa=isa), tempfile.TemporaryDirectory() as directory:
                paths = Path(directory)
                c_path = paths / "test.c"
                asm = paths / "test.asm"
                obj = paths / "test.o"
                binary = paths / "test.bin"
                c_path.write_text(source)
                address = 0x200
                options = ("-t", isa, "--load-address", hex(address))
                subprocess.run([sys.executable, "-m", "symphony", str(c_path), *options,
                                "-l", "asm", "-o", str(asm)],
                               cwd=ROOT, check=True, capture_output=True)
                output = asm.read_text()
                self.assertRegex(output, r"(?m)^    j(?:e|ne) [A-Za-z_]\w*$")
                self.assertIn("// BSS [", output)
                self.assertIn("// .text\n// .globl _start\n_start:", output)
                self.assertRegex(output, r"(?m)^    U64 0x[0-9a-f]{16}$")
                self.assertNotRegex(output, r"(?m)^\s*\.(?:text|globl|byte)\b")
                flags = ["-mdynphony"] if isa == "dynphony" else []
                subprocess.run([sys.executable, str(TOOLS / "symphony_as.py"), *flags,
                                "-o", str(obj), str(asm)], check=True, capture_output=True)
                subprocess.run([sys.executable, str(TOOLS / "symphony_ld.py"),
                                "--load-address", hex(address), "-o", str(binary),
                                str(obj)], check=True, capture_output=True)
                target = Target(isa=isa, load_address=address,
                                bss_mode="assume-zeroed")
                result = compile_source(source, target=target)
                data = binary.read_bytes()
                self.assertEqual(data, result.image.binary)

                symbols = result.image.symbols
                self.assertGreaterEqual(symbols["zeroed"], address + len(data))
                for initial, expected in ((0, 24), (100, 124)):
                    machine = Machine(data, load_address=address, inputs=[7],
                                      persistent_size=256, symphony=isa == "symphony")
                    machine.write(symbols["zeroed"] + 7 * 4, initial, 4)
                    self.assertEqual(machine.run(symbols["_halt"]), expected)
                    self.assertEqual(machine.outputs, [17])
