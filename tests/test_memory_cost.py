import unittest

from symphony import Target
from symphony.middle.ir import BasicBlock, FunctionIR, Instruction
from symphony.middle.model import UINT
from symphony.targets.symphony.memory_cost import compare_memory_costs, function_memory_cost


class MemoryCostTests(unittest.TestCase):
    def test_removed_load_reduces_estimate_without_mutating_cfg(self):
        def function(load):
            body = [Instruction("param", 0, type=UINT, extra=(0, "x"))]
            if load:
                body.append(Instruction("load", 1, (0,), UINT))
            body.append(Instruction("return", args=(1 if load else 0,), type=UINT))
            return FunctionIR("f", [], [], [BasicBlock("entry", body, successors=["sentinel"])], 2)

        original, alternative = function(True), function(False)
        result = compare_memory_costs([(original, alternative)], Target(isa="comphony-ext"))
        self.assertEqual(result["predicted_size"], "alias")
        self.assertEqual(result["predicted_time"], "alias")
        self.assertEqual(result["alias_minus_ordinary"]["hot_memory"], -1)
        self.assertEqual(original.blocks[0].successors, ["sentinel"])
        self.assertEqual(alternative.blocks[0].successors, ["sentinel"])

    def test_frame_cost_accounts_for_values_live_across_calls(self):
        body = [
            Instruction("param", i, type=UINT, extra=(i, f"x{i}")) for i in range(6)
        ] + [
            Instruction("direct_call", extra="clobber"),
            Instruction("direct_call", args=tuple(range(6)), extra="consume"),
            Instruction("return"),
        ]
        function = FunctionIR("f", [], [], [BasicBlock("entry", body)], 6)
        estimate = function_memory_cost(function, Target(isa="comphony-ext"))
        self.assertEqual(estimate["call_crossing_values"], 6)
        self.assertEqual(estimate["saved_registers"], 5)
        self.assertEqual(estimate["spill_slots"], 1)
        self.assertEqual(estimate["frame_bytes"], 24)
