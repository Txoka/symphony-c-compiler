import unittest

from symphony.middle.ir import BasicBlock, FunctionIR, Instruction, ModuleIR
from symphony.middle.ssa import verify
from symphony.middle.ssa.inline import InlineSites, forwarding_inline_candidates, inline_call_sites
from symphony.middle.ssa.optimizations import optimization_settings


def calling_function(name, callees):
    body = [Instruction("direct_call", extra=callee) for callee in callees]
    return FunctionIR(name, [], [], [BasicBlock("entry", [*body, Instruction("return")])])


class InlineSiteTests(unittest.TestCase):
    def test_nested_plan_preserves_unselected_calls_in_same_block(self):
        caller = calling_function("outer", ["middle", "middle"])
        middle = calling_function("middle", ["inner", "inner"])
        inner = calling_function("inner", ["write"])
        module = ModuleIR([], [caller, middle, inner])
        inline_call_sites(module, [
            InlineSites("middle", (("outer", "entry", 0),)),
            InlineSites("inner", (("middle", "entry", 1),)),
        ])
        for fn in module.functions:
            verify(fn)
        self.assertEqual(
            [i.extra for i in caller.instructions if i.op == "direct_call"],
            ["inner", "write", "middle"],
        )

    def test_trial_limit_and_recursive_wrappers(self):
        wrapper = calling_function("pair", ["write", "write"])
        recursive = calling_function("cycle", ["cycle", "write"])
        main = calling_function("main", ["pair", "pair", "cycle", "cycle"])
        module = ModuleIR([], [main, wrapper, recursive])
        with optimization_settings({"forwarding_inline_trial_limit": 1}):
            offers = forwarding_inline_candidates(module)
        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0][0], InlineSites("pair", (("main", "entry", 0), ("main", "entry", 1))))
        with optimization_settings({"forwarding_inline_trial_limit": 0}):
            self.assertEqual(forwarding_inline_candidates(module), [])
