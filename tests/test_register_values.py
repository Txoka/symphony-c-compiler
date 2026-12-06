import unittest

from symphony import Target, compile_source
from symphony.emulator import Machine
from symphony.targets.symphony import isa
from symphony.targets.symphony.assembler import Assembler


class RegisterValueTests(unittest.TestCase):
    def test_hot_wide_literals_can_stay_in_registers(self):
        target = Target(isa="comphony-ext", bss_mode="assume-zeroed")
        source = """
            unsigned a[256], b[256], result[256];
            int main(void) {
                unsigned *left = a, *right = b, *out = result;
                while (out != result + 256) {
                    unsigned x = *left++, y = *right++;
                    *out++ = ((x & 0x7f7f7f7fu) + (y & 0x7f7f7f7fu))
                             ^ ((x ^ y) & 0x80808080u);
                }
                return 0;
            }
        """
        left = bytes((i * 13 + 250) & 255 for i in range(1024))
        right = bytes((i * 29 + 19) & 255 for i in range(1024))
        expected = bytes((x + y) & 255 for x, y in zip(left, right))
        observations = []
        for enabled in (False, True):
            image = compile_source(source, target=target, optimizations={
                "hot_constant_register_residency": enabled,
                "affine_partial_unrolling": True, "max_growth_percent": -1,
            }).image
            machine = Machine(image.binary)
            for name, data in (("a", left), ("b", right)):
                address = image.symbols[name]
                machine.memory[address:address + len(data)] = data
            self.assertEqual(machine.run(image.symbols["_halt"]), 0)
            address = image.symbols["result"]
            self.assertEqual(machine.memory[address:address + len(expected)], expected)
            observations.append((len(image.binary), machine.steps))

        baseline, resident = observations
        self.assertLessEqual(resident[0], baseline[0])
        self.assertLess(resident[1], baseline[1])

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
