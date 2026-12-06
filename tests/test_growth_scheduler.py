import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from symphony import Target, compile_source
from symphony.compiler import Compiler
from symphony.emulator import Machine
from symphony.middle.analysis.growth import disjoint_inline_choices, pack_growth
from symphony.middle.ssa.inline import InlineSites
from symphony.middle.ssa.optimizations import optimization_settings


def compilation(size):
    return SimpleNamespace(image=SimpleNamespace(binary=bytes(size)))


class GrowthSchedulerTests(unittest.TestCase):
    def test_large_affine_loops_use_the_linked_budget(self):
        target = Target(isa="comphony-ext", bss_mode="assume-zeroed")
        for loop, expected in (
            ("for (unsigned i = 0; i < 2048; ++i) result[i] = i * 3;", range(0, 6144, 3)),
            ("for (unsigned *p = result + 2048; p != result;) { --p; *p = 7; }", [7] * 2048),
        ):
            with self.subTest(loop=loop):
                source = f"unsigned result[2048]; int main(void) {{ {loop} return 0; }}"
                observations = []
                for budget in (0, 100, -1):
                    image = compile_source(source, target=target, optimizations={
                        "max_growth_bytes": budget, "max_growth_percent": -1,
                        "affine_partial_unrolling": True,
                    }).image
                    machine = Machine(image.binary)
                    self.assertEqual(machine.run(image.symbols["_halt"]), 0)
                    address = image.symbols["result"]
                    output = bytes(machine.memory[address:address + 8192])
                    self.assertEqual(output, b"".join(word.to_bytes(4, "big") for word in expected))
                    observations.append((len(image.binary), machine.steps))

                baseline, bounded, unlimited = observations
                self.assertLessEqual(bounded[0], baseline[0] + 100)
                self.assertLessEqual(unlimited[1], bounded[1])
                self.assertLess(bounded[1], baseline[1])

    def test_inlining_reuses_the_loop_only_snapshot(self):
        path = Path(__file__).resolve().parents[1] / "examples" / "unbounded" / "pong.c"
        target = Target(isa="comphony-ext", bss_mode="assume-zeroed")
        with patch.object(Compiler, "_lower", autospec=True, side_effect=Compiler._lower) as lower:
            compile_source(path.read_text(), filename=str(path), target=target)
        # One baseline and one loop-only trial. The combined candidate is
        # linked from the loop-only specialization after the helper wins.
        self.assertEqual(lower.call_count, 2)

    def test_affine_pricing_preserves_lowered_zero_fill(self):
        path = Path(__file__).resolve().parents[1] / "examples" / "primes.c"
        target = Target(isa="comphony-ext", bss_mode="assume-zeroed")
        def compile_with(**options):
            return compile_source(path.read_text(), filename=str(path), target=target,
                                  optimizations=options).image.binary

        rolled = compile_with(affine_partial_unrolling=False)
        self.assertEqual(compile_with(affine_partial_unrolling=True), rolled)
        self.assertNotEqual(compile_with(affine_partial_unrolling=True, affine_factor_pricing=False), rolled)

    def test_partial_unroll_peels_remainder_and_preserves_carried_values(self):
        target = Target(isa="comphony-ext", bss_mode="assume-zeroed")
        for count in (2050, 2053):
            with self.subTest(count=count):
                source = f"""
                    unsigned result[{count}];
                    int main(void) {{
                        unsigned sum = 3;
                        for (unsigned i = 0; i < {count}; ++i) {{
                            if (i & 1) sum += i;
                            else sum += 2;
                            result[i] = sum;
                        }}
                        return sum;
                    }}
                """
                expected = bytearray()
                value = 3
                for index in range(count):
                    value += index if index & 1 else 2
                    expected.extend(value.to_bytes(4, "big"))

                baseline_size = None
                baseline_steps = None
                for budget in (0, 100, -1):
                    image = compile_source(source, target=target, optimizations={
                        "affine_partial_unrolling": True, "max_growth_bytes": budget,
                        "max_growth_percent": -1,
                    }).image
                    machine = Machine(image.binary)
                    self.assertEqual(machine.run(image.symbols["_halt"]), value)
                    address = image.symbols["result"]
                    self.assertEqual(machine.memory[address:address + len(expected)], expected)
                    if budget == 0:
                        baseline_size, baseline_steps = len(image.binary), machine.steps
                    elif budget > 0:
                        self.assertLessEqual(len(image.binary), baseline_size + budget)
                    else:
                        self.assertLess(machine.steps, baseline_steps)

    def test_growth_search_with_only_inlining_offers(self):
        for bounded in (True, False):
            with self.subTest(bounded=bounded):
                self.check_inline_offers(bounded)

    def check_inline_offers(self, bounded):
        compiler = Compiler.__new__(Compiler)
        baseline = compilation(100)
        first = compilation(110)
        denser = compilation(104)

        def inline(trial, names):
            trial.extend(names)

        def lower(frontend, trial):
            return {("first",): first, ("denser",): denser,
                    ("denser", "first"): compilation(115),
                    ("first", "denser"): compilation(115)}[tuple(trial)], None

        with (
            optimization_settings({"growth_order": "benefit-per-byte", "bounded_growth_search": bounded,
                                   "growth_batch_trials": False, "growth_local_pricing": False}),
            patch("symphony.compiler.inline_growth_choices", side_effect=inline),
            patch("symphony.compiler.inline_single_call_functions"),
            patch("symphony.compiler._exposed_loop_plans", return_value=[]),
            patch.object(compiler, "_lower_after_inlining", side_effect=lower),
        ):
            actual = compiler._schedule_growth(
                None, None, [], baseline, None,
                ([], [("first", 12), ("denser", 9)]), 100, 14,
            )

        self.assertIs(actual, first if bounded else denser)

    def test_batch_cannot_hide_an_unprofitable_member_in_strict_mode(self):
        compiler = Compiler.__new__(Compiler)
        baseline = compilation(100)
        cheap = compilation(80)
        costly = compilation(112)
        joint = compilation(99)

        def lower(frontend, trial):
            return {("cheap",): cheap, ("costly",): costly, ("cheap", "costly"): joint}[tuple(trial)], None

        for override, expected in (({}, joint), ({"growth_group_tradeoff": False}, cheap)):
            with (
                self.subTest(override=override),
                optimization_settings({**override, "growth_local_pricing": False,
                                       "growth_batch_trials": True, "min_savings_per_byte": 1}),
                patch("symphony.compiler.inline_growth_choices", side_effect=lambda trial, names: trial.extend(names)),
                patch("symphony.compiler.inline_single_call_functions"),
                patch("symphony.compiler._exposed_loop_plans", return_value=[]),
                patch.object(compiler, "_lower_after_inlining", side_effect=lower),
            ):
                actual = compiler._schedule_growth(
                    None, None, [], baseline, None, ([], [("cheap", 30), ("costly", 1)]), 100, 15)
                self.assertIs(actual, expected)

    def test_competing_packages_and_freeing_space(self):
        self.assertEqual(pack_growth([6, 5, 5], [8, 6, 6], 10), [1, 2])
        self.assertEqual(pack_growth([8, -3, 9], [12, 1, 11], 5), [0, 1])

    def test_overlapping_inline_offers_use_the_linked_scheduler(self):
        first = InlineSites("f", (("main", "entry", 2),))
        second = InlineSites("f", (("main", "later", 7),))
        self.assertTrue(disjoint_inline_choices([first, second]))
        for duplicate in ("f", "@guard.f", first):
            self.assertFalse(disjoint_inline_choices([first, duplicate]))

    def test_cfg_can_prefer_the_loop_after_a_conditional(self):
        source = """
            #include <symphony.h>
            int main(void) {
                if (input()) for (unsigned i = 0; i < 4; ++i) {
                    output(input() + i); output(input() - i);
                }
                for (unsigned i = 0; i < 4; ++i) {
                    output(input() + i); output(input() - i);
                }
                return 0;
            }
        """
        def run(model):
            opts = {"growth_frequency_model": model, "max_growth_bytes": 48, "max_growth_percent": -1}
            image = compile_source(source, target=Target(isa="symphony"), optimizations=opts).image
            machine = Machine(image.binary, symphony=True, inputs=(0, *range(8)))
            self.assertEqual(machine.run(image.symbols["_halt"]), 0)
            self.assertEqual(machine.outputs, [0, 1, 3, 2, 6, 3, 9, 4])
            return machine.steps
        self.assertLess(run("cfg"), run("call-depth"))
        with self.assertRaisesRegex(ValueError, "growth_frequency_model"):
            run("invalid")

    def test_optimistic_fragment_prices_cannot_exceed_linked_cap(self):
        compiler = Compiler.__new__(Compiler)
        baseline = compilation(100)
        with (
            optimization_settings({"growth_local_pricing": True, "growth_batch_trials": False,
                                   "growth_group_tradeoff": True}),
            patch.object(compiler, "_local_growth_price", return_value=1),
            patch("symphony.compiler.inline_growth_choices", side_effect=lambda trial, names: trial.extend(names)),
            patch("symphony.compiler.inline_single_call_functions"),
            patch("symphony.compiler._exposed_loop_plans", return_value=[]),
            patch.object(compiler, "_lower_after_inlining", return_value=(compilation(115), None)),
        ):
            result = compiler._schedule_growth(
                None, None, [], baseline, None, ([], [("a", 100), ("b", 100)]), 100, 10)
            self.assertIs(result, baseline)
