import unittest

from symphony import Target, compile_source


class FunctionFragmentTests(unittest.TestCase):
    def test_fragment_reuse_preserves_image_and_assembly(self):
        source = """
            #include <symphony.h>
            unsigned data[8];
            unsigned first(unsigned x) {
                if (x != 0) output(0x12345678);
                return data[x & 7] + x;
            }
            unsigned second(unsigned x) {
                if (x == 0) output(0x76543210);
                return first(x) + first(x + 1);
            }
            int main(void) {
                unsigned x = input();
                for (unsigned i = 0; i < 4; ++i) output(second(x + i));
                return 0;
            }
        """
        for isa in ("symphony", "comphony-ext"):
            for pic in (False, True):
                with self.subTest(isa=isa, pic=pic):
                    target = Target(isa="symphony-ext" if pic and isa == "symphony" else isa, pic=pic, lowering="asm")
                    opts = {"max_growth_percent": 100}
                    old = compile_source(source, target=target, optimizations={
                        **opts, "reuse_function_fragments": False, "link_size_bounds": False,
                        "reuse_link_layout": False,
                    }).image
                    new = compile_source(source, target=target, optimizations=opts).image
                    self.assertEqual(new.binary, old.binary)
                    self.assertEqual(new.symbols, old.symbols)
                    self.assertEqual(new.assembly, old.assembly)

    def test_link_cache_distinguishes_static_layouts_and_copies_results(self):
        from unittest.mock import patch

        from symphony.targets.symphony.assembler import Assembler, reuse_link_layouts

        target = Target(isa="comphony-ext")
        original = Assembler._finish
        misses = []

        def finish(assembler, symbols):
            misses.append(assembler)
            original(assembler, symbols)

        def link(static_address):
            assembler = Assembler(target)
            assembler.address(1, "data")
            assembler.finish(lambda _: {"data": static_address}, static_key=static_address)
            return assembler

        with reuse_link_layouts(), patch.object(Assembler, "_finish", finish):
            first = link(32)
            near_bytes = bytes(first.code)
            first.code.clear()
            first.labels.clear()
            second = link(32)
            far = link(0x10000)
        self.assertEqual(len(misses), 2)
        self.assertEqual(bytes(second.code), near_bytes)
        self.assertEqual(second.labels["data"], 32)
        self.assertGreater(len(far.code), len(second.code))

    def test_function_ir_cache_reuses_only_matching_inputs(self):
        from symphony.compiler import _reuse_function_stages, _run_function_stage
        from symphony.middle.ir import BasicBlock, FunctionIR, Instruction

        calls = []

        def fold(function):
            calls.append(function.name)
            function.blocks[0].instructions[0].extra *= 2

        def run(value):
            function = FunctionIR("f", [], [], [BasicBlock("entry", [Instruction("const", 0, extra=value)])])
            _run_function_stage(fold, function)
            return function.blocks[0].instructions[0]

        with _reuse_function_stages():
            run(2).extra = 99
            self.assertEqual(run(2).extra, 4)
            self.assertEqual(run(3).extra, 6)
        self.assertEqual(calls, ["f", "f"])

    def test_ir_snapshot_preserves_types_but_isolates_instructions(self):
        from symphony.compiler import _copy_module_ir, _reuse_function_stages
        from symphony.middle.ir import BasicBlock, FunctionIR, Instruction, ModuleIR
        from symphony.middle.model import Record, Type, pointer

        type_ = pointer(Type("struct", record=Record("node")))
        instruction = Instruction("const", 0, type=type_, extra=0)
        module = ModuleIR([], [FunctionIR("f", [], [], [BasicBlock("entry", [instruction])])])
        with _reuse_function_stages():
            variant = _copy_module_ir(module)
        clone = variant.functions[0].blocks[0].instructions[0]
        self.assertIs(clone.type, type_)
        clone.extra = 1
        self.assertEqual(instruction.extra, 0)
