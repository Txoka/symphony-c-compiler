import unittest

from symphony.middle.ir import BasicBlock, FunctionIR, Instruction, INT, pointer
from symphony.middle.model import CHAR, Symbol
from symphony.middle.ssa import verify
from symphony.middle.ssa.loop_scalars import forward_loop_scalars


class LoopScalarTests(unittest.TestCase):
    def test_keep_store_and_reject_an_aliasing_parameter_write(self):
        for clobber in (False, True):
            params = [Symbol(k, pointer(INT), "parameter", k) for k in ("a", "b")]
            read = Instruction("load", 3, (0,), INT)
            write = Instruction("store", None, (0, 4), INT)
            other = [Instruction("store", None, (1, 2), INT)] if clobber else []
            fn = FunctionIR("advance", params, [], [
                BasicBlock("entry", [Instruction("param", 0, (), pointer(INT), (1, "a")),
                                     Instruction("param", 1, (), pointer(INT), (2, "b")),
                                     Instruction("const", 2, (), INT, 1),
                                     Instruction("store", None, (0, 2), INT),
                                     Instruction("jump", extra="header")]),
                BasicBlock("header", [read, Instruction("branch_if", args=(3,), extra=(False, "exit"))]),
                BasicBlock("body", [Instruction("binary", 4, (3, 2), INT, "+"), write,
                                    *other, Instruction("jump", extra="header")]),
                BasicBlock("exit", [Instruction("return", args=(3,))]),
            ], 5)
            self.assertEqual(forward_loop_scalars(fn, [], {}), not clobber)
            verify(fn)
            self.assertEqual(read.op, "load" if clobber else "copy")
            self.assertIn(write, fn.blocks[2].instructions)

    def test_narrow_store_cannot_forward_an_untruncated_word(self):
        address = Symbol("p", pointer(CHAR), "parameter", "p")
        read = Instruction("load", 2, (0,), CHAR)
        fn = FunctionIR("bytes", [address], [], [
            BasicBlock("entry", [Instruction("param", 0, (), pointer(CHAR), (1, "p")),
                                 Instruction("const", 1, (), INT, 256),
                                 Instruction("store", None, (0, 1), CHAR),
                                 Instruction("jump", extra="header")]),
            BasicBlock("header", [read, Instruction("branch_if", args=(2,), extra=(True, "header"))]),
            BasicBlock("exit", [Instruction("return", args=(2,))]),
        ], 3)
        self.assertFalse(forward_loop_scalars(fn, [], {}))
        self.assertEqual(read.op, "load")
        verify(fn)
