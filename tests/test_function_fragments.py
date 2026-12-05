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
                    }).image
                    new = compile_source(source, target=target, optimizations=opts).image
                    self.assertEqual(new.binary, old.binary)
                    self.assertEqual(new.symbols, old.symbols)
                    self.assertEqual(new.assembly, old.assembly)
