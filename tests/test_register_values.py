import unittest

from symphony import Target
from symphony.targets.symphony import isa
from symphony.targets.symphony.assembler import Assembler


class RegisterValueTests(unittest.TestCase):
    def test_store_preserves_value_and_load_invalidates_it(self):
        for name in ("comphony-ext", "symphony"):
            a = Assembler(Target(isa=name))
            a.literal(2, 69)
            a.emit(isa.store(4, 3, 2))
            before = len(a.code)
            a.literal(2, 69)
            self.assertEqual(len(a.code), before)
            a.emit(isa.load(4, 2, 3))
            before = len(a.code)
            a.literal(2, 69)
            self.assertEqual(len(a.code), before + 4)

    def test_copy_facts_end_at_control_flow_boundaries(self):
        a = Assembler(Target(isa="symphony-ext"))
        copy = isa.mov(4, 3)
        a.emit(copy)
        a.emit(copy)
        self.assertEqual(len(a.code), 4)
        a.label("join")
        a.emit(copy)
        self.assertEqual(len(a.code), 8)
        a.call("other")
        before = len(a.code)
        a.emit(copy)
        self.assertEqual(len(a.code), before + 4)

    def test_relocation_clobbers_its_wide_form_scratch(self):
        a = Assembler(Target(isa="comphony-ext"))
        a.literal(5, 0x1234)
        a.store_symbol(4, 3, "object", 5)
        before = len(a.code)
        a.literal(5, 0x1234)
        self.assertEqual(len(a.code), before + 4)

    def test_equal_relocated_addresses_and_distinct_addends(self):
        a = Assembler(Target(isa="comphony-ext"))
        a.literal(3, 8)
        a.add_symbol(4, 3, "data", 4)
        before = len(a.code)
        a.address(4, "data", 8)
        self.assertEqual(len(a.code), before)
        a.address(4, "data", 12)
        self.assertGreater(len(a.code), before)
