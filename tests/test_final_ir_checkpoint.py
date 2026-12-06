import unittest
from unittest.mock import patch

from symphony import compiler
from symphony.middle.analysis.memory import Effects, Region
from symphony.middle.ir import BasicBlock, FunctionIR, Instruction, ModuleIR


class FinalIRCheckpointTests(unittest.TestCase):
    def test_reuses_body_until_a_referenced_callee_changes(self):
        def module():
            return ModuleIR([], [FunctionIR("f", [], [], [BasicBlock("entry", [
                Instruction("direct_call", extra="callee"),
                Instruction("return"),
            ])])])

        def lower(function):
            function.values += 1

        clean = Effects(frozenset(), frozenset())
        read = Effects(frozenset({Region("global", "x", 0, 4)}), frozenset())
        write = Effects(frozenset(), frozenset({Region("global", "x", 0, 4)}))
        checkpoint = {}
        with (patch.object(compiler, "_finish_function_ir", side_effect=lower),
              patch.object(compiler, "forward_loop_scalars", return_value=False) as forward):
            for effect in (clean, read, write):
                candidate = module()
                compiler._finalize_changed_functions(candidate, {"callee": effect}, checkpoint)
                self.assertEqual(candidate.functions[0].values, 1)
            self.assertEqual(forward.call_count, 2)

    def test_block_checkpoint_does_not_drop_new_locals(self):
        def allocate_slot(function):
            function.locals.append("slot")
            function.blocks[0].instructions.append(Instruction("local_addr", dst=0, extra="slot"))
            function.values += 1

        with compiler._reuse_function_stages():
            for _ in range(2):
                function = FunctionIR("f", [], [], [BasicBlock("entry", [])])
                compiler._run_function_stage(allocate_slot, function)
                self.assertEqual(function.locals, ["slot"])
                self.assertEqual(function.blocks[0].instructions[0].extra, "slot")

    def test_fork_reuses_plan_without_mutating_the_input(self):
        def module():
            return ModuleIR([], [FunctionIR("f", [], [], [BasicBlock("entry", [
                Instruction("const", dst=0, extra=5),
            ])], values=1)])

        def plan(function):
            function.blocks[0].instructions[0].extra += 1
            return True

        original = module()
        with compiler._reuse_function_stages():
            first = compiler._fork_function_variant(original, plan)
            first.functions[0].blocks[0].instructions[0].extra = 10
            second = compiler._fork_function_variant(original, plan)
        self.assertEqual(original.functions[0].blocks[0].instructions[0].extra, 5)
        self.assertEqual(second.functions[0].blocks[0].instructions[0].extra, 6)
