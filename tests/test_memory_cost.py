import unittest

from symphony import Target
from symphony.middle.ir import BasicBlock, FunctionIR, Instruction
from symphony.middle.model import UINT
from symphony.targets.symphony.memory_cost import compare_memory_costs


class MemoryCostTests(unittest.TestCase):
    def test_removed_load_reduces_estimate_without_mutating_cfg(self):
        def function(load):
            body = [Instruction("param", 0, type=UINT)]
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
