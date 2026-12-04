import unittest

from symphony.middle.ir import BasicBlock, FunctionIR, Instruction, INT, pointer
from symphony.middle.ssa import verify
from symphony.middle.ssa.sink import sink_conditional_loads


class ConditionalLoadTests(unittest.TestCase):
    def test_delay_read_and_address_only_when_memory_is_stable(self):
        for clobber in (False, True):
            address = Instruction("global_addr", 1, (), pointer(INT), "g")
            read = Instruction("load", 2, (1,), INT)
            barrier = [Instruction("store", None, (1, 0), INT)] if clobber else []
            fn = FunctionIR("choose", [], [], [
                BasicBlock("entry", [Instruction("const", 0, (), INT, 1), address, read,
                                     *barrier, Instruction("branch_if", args=(0,), extra=(True, "yes"))]),
                BasicBlock("no", [Instruction("return", args=(0,))]),
                BasicBlock("yes", [Instruction("return", args=(2,))]),
            ], 3)
            self.assertEqual(sink_conditional_loads(fn), not clobber)
            verify(fn)
            if not clobber:
                self.assertEqual(fn.blocks[2].instructions[:2], [address, read])

    def test_sink_load_and_cast_across_a_separate_guard_block(self):
        address = Instruction("global_addr", 0, (), pointer(INT), "g")
        read = Instruction("load", 1, (0,), INT)
        cast = Instruction("cast", 2, (1,), INT)
        fn = FunctionIR("choose", [], [], [
            BasicBlock("prepare", [address, read, cast, Instruction("const", 3, (), INT, 1)]),
            BasicBlock("guard", [Instruction("branch_if", args=(3,), extra=(True, "yes"))]),
            BasicBlock("no", [Instruction("return", args=(3,))]),
            BasicBlock("yes", [Instruction("return", args=(2,))]),
        ], 4)
        self.assertTrue(sink_conditional_loads(fn))
        verify(fn)
        self.assertEqual(fn.blocks[3].instructions[:3], [address, read, cast])
