import unittest
from types import SimpleNamespace
from unittest.mock import patch

from symphony.compiler import Compiler
from symphony.middle.ssa.optimizations import optimization_settings


def compilation(size):
    return SimpleNamespace(image=SimpleNamespace(binary=bytes(size)))


class GrowthSchedulerTests(unittest.TestCase):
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
            optimization_settings({"growth_order": "benefit-per-byte", "bounded_growth_search": bounded}),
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
