import unittest

from symphony.middle.ir import BasicBlock, FunctionIR, Instruction, INT
from symphony.middle.ssa.predicate_edges import thread_predicate_edges
from symphony.middle.ssa import verify, destruct


class PredicateEdgeTests(unittest.TestCase):
    def test_false_incoming_edge_bypasses_the_merge(self):
        fn = FunctionIR("choose", [], [], [
            BasicBlock("entry", [Instruction("const", 0, (), INT, 0),
                                 Instruction("const", 1, (), INT, 1),
                                 Instruction("branch_if", args=(1,), extra=(True, "accept"))]),
            BasicBlock("reject", [Instruction("jump", extra="merge")]),
            BasicBlock("accept", [Instruction("jump", extra="merge")]),
            BasicBlock("merge", [Instruction("phi", 2, (), INT, (("reject", 0), ("accept", 1))),
                                 Instruction("branch_if", args=(2,), extra=(True, "yes"))]),
            BasicBlock("no", [Instruction("return", args=(0,))]),
            BasicBlock("yes", [Instruction("return", args=(1,))]),
        ], 3)
        self.assertTrue(thread_predicate_edges(fn))
        verify(fn)
        self.assertEqual(fn.blocks[1].terminator().extra, "no")
        self.assertEqual(fn.blocks[2].terminator().extra, "yes")
        destruct(fn)

    def test_predicate_in_private_continuation_preserves_target_phi(self):
        def make_function(side_effects):
            blocks = [
                BasicBlock("entry", [Instruction("const", 0, (), INT, 0),
                                     Instruction("const", 1, (), INT, 1),
                                     Instruction("branch_if", args=(1,), extra=(True, "accept"))]),
                BasicBlock("reject", [Instruction("jump", extra="merge")]),
                BasicBlock("accept", [Instruction("jump", extra="merge")]),
                BasicBlock("merge", [Instruction("phi", 2, (), INT, (("reject", 0), ("accept", 1)))]),
                BasicBlock("test", [*side_effects, Instruction("branch_if", args=(2,), extra=(True, "yes"))]),
                BasicBlock("no", [Instruction("jump", extra="yes")]),
                BasicBlock("yes", [Instruction("phi", 3, (), INT, (("test", 1), ("no", 0))),
                                   Instruction("return", args=(3,))]),
            ]
            return FunctionIR("choose", [], [], blocks, 4)

        fn = make_function([])
        self.assertTrue(thread_predicate_edges(fn))
        verify(fn)
        self.assertEqual(fn.blocks[-1].instructions[0].extra, (("no", 0), ("accept", 1)))
        self.assertFalse(thread_predicate_edges(make_function([Instruction("direct_call", extra="effect")])))
