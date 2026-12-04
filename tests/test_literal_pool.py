import unittest

from symphony import Target
from symphony.targets.symphony.assembler import Assembler
from symphony.targets.symphony.strict import decode_text


class LiteralPoolTests(unittest.TestCase):
    def test_code_and_data_operands_share_a_relocated_word(self):
        for name in ("symphony-ext", "comphony-ext"):
            with self.subTest(isa=name):
                target = Target(isa=name, load_address=0x100)
                assembler = Assembler(target)
                assembler.label("entry")
                assembler.address(1, "destination")
                assembler.load_symbol(4, 2, "destination")
                assembler.branch("jne", "destination", scratch=3)
                assembler.emit_data(bytes(65536))
                assembler.label("destination")
                assembler.finish()
                self.assertEqual(assembler.text_start, 8)
                code = assembler.code
                word = int.from_bytes(code[4:8], "big")
                self.assertEqual(word, target.load_address + assembler.labels["destination"])
                instructions = decode_text(code[8:], target)
                first = [next(instructions)[1:] for _ in range(5)]
                self.assertEqual(first, [
                    ("load_32", ["r1", "[0x104]"]),
                    ("load_32", ["r2", "[0x104]"]),
                    ("load_32", ["r2", "[r2]"]),
                    ("load_32", ["r3", "[0x104]"]),
                    ("jne", ["r3"]),
                ])

    def test_wide_addend_on_a_low_symbol(self):
        assembler = Assembler(Target(isa="comphony-ext"))
        assembler.label("base")
        assembler.address(1, "base", 0x10000)
        assembler.address(2, "base", 0x10000)
        assembler.finish()
        self.assertEqual(assembler.text_start, 8)
        self.assertEqual(int.from_bytes(assembler.code[4:8], "big"), 0x10008)
        instructions = list(decode_text(assembler.code[8:], assembler.target))
        self.assertEqual([op for _, op, _ in instructions], ["load_32", "load_32"])
