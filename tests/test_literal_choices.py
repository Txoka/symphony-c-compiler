import unittest

from symphony import Target, compile_source
from symphony.targets.symphony.strict import decode_text
from symphony.emulator import Machine


class LiteralChoiceTests(unittest.TestCase):
    def constant_image(self, target, enabled):
        return compile_source(
            "int main(void) { return 0x12340000; }", target=target,
            optimizations={"compare_literal_costs": enabled},
        ).image

    def test_compare_two_immediates_with_aligned_pool_word(self):
        for name, expected in (("symphony", "load_32"), ("comphony-ext", "or")):
            target = Target(isa=name)
            baseline = self.constant_image(target, False)
            selected = self.constant_image(target, True)
            self.assertLessEqual(len(selected.binary), len(baseline.binary))
            self.assertEqual(next(decode_text(selected.binary, target))[1], expected)

    def test_unreachable_pool_keeps_two_instruction_fallback(self):
        target = Target(isa="comphony-ext", load_address=0x10000)
        selected = self.constant_image(target, True)
        baseline = self.constant_image(target, False)
        self.assertEqual(selected.binary, baseline.binary)
        self.assertEqual([op for _, op, _ in decode_text(selected.binary[:8], target)], ["or", "lsl"])

    def test_multiple_sites_share_a_single_reachable_word(self):
        source = """
            unsigned input(void);
            void output(unsigned);
            int main(void) {
                unsigned x = input();
                if (x) output(x + 0x12340000u);
                else output(x - 0x12340000u);
                return x + 0x12340000u;
            }
        """
        for name in ("symphony", "comphony-ext"):
            target = Target(isa=name)
            image = compile_source(source, target=target).image
            original = compile_source(source, target=target, optimizations={"compare_literal_costs": False}).image
            self.assertLess(len(image.binary), len(original.binary))
            slot = image.symbols["@constant.12340000"]
            loads = [args[1] for _, op, args in decode_text(image.binary[:image.symbols["_halt"]], target)
                     if op == "load_32"]
            self.assertGreaterEqual(len(loads), 2)
            self.assertEqual(set(loads), {f"[{slot:#x}]"})
            self.assertEqual(int.from_bytes(image.binary[slot:slot + 4], "big"), 0x12340000)

        # At this origin the tail word is outside the immediate address range.
        # The low layout still wins after paying for its entry jump.
        target = Target(isa="comphony-ext", load_address=0xffd8)
        images = [compile_source(source, target=target, optimizations={"compare_literal_costs": mode}).image
                  for mode in (False, True)]
        costs = []
        for image in images:
            machine = Machine(image.binary, load_address=target.load_address, inputs=[4])
            self.assertEqual(machine.run(image.symbols["_halt"]), 0x12340004)
            costs.append((len(image.binary), machine.steps))
        self.assertLess(costs[1][0], costs[0][0])
        self.assertLess(costs[1][1], costs[0][1])
