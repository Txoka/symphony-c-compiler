import unittest

from symphony import compiler
from symphony.frontends.c import CFrontend
from symphony.middle.analysis.frequency import ExecutionFrequency


def frequency(source):
    ir = CFrontend().lower(source, "frequency.c").ir
    for fn in ir.functions:
        compiler.construct(fn)
        compiler.sparse_conditional_constant_propagation(fn)
        compiler.propagate_global_copies(fn)
        compiler.identify_direct_calls(fn)
    before = ir.dump()
    model = ExecutionFrequency(ir)
    assert ir.dump() == before
    return model, {f.name: f for f in ir.functions}


class FrequencyTests(unittest.TestCase):
    def test_loop_entries_are_distinct_from_body_visits_and_transitive_calls(self):
        model, functions = frequency("""
            unsigned total;
            void tick(void) { total++; }
            void counted(unsigned n) { for(unsigned i=0;i<n;i++) tick(); }
            void wrapper(unsigned n) { counted(n); }
            void bits(unsigned x) { while(x) { tick(); x >>= 2; } }
            int main(void) { wrapper(3); wrapper(5); bits(0); bits(64); return 0; }
        """)
        for name in ("counted", "bits"):
            header, = [label for fn, label in model.entries if fn == name]
            self.assertEqual(model.loop_entries(name, header), 2)
        self.assertEqual(model.block("tick", functions["tick"].blocks[0].label), 12)

    def test_call_on_only_one_arm_and_early_return_before_loop(self):
        model, functions = frequency("""
            #include <symphony.h>
            void work(unsigned n) {
                if(n==9) return;
                for(unsigned k=0;k<3;k++) output(k);
            }
            int main(void) { if(input()) work(input()); return 0; }
        """)
        header, = [label for fn, label in model.entries if fn == "work"]
        invocations = model.block("work", functions["work"].blocks[0].label)
        self.assertGreater(invocations, 0)
        self.assertLess(invocations, 1)
        self.assertLess(model.loop_entries("work", header), invocations)

    def test_unknown_loops_expose_three_scenarios_and_recursion_is_finite(self):
        model, functions = frequency("""
            #include <symphony.h>
            void tick(void) { output(1); }
            void again(unsigned n) { if(n) again(n-1); }
            int main(void) { while(input()) tick(); again(input()); return 0; }
        """)
        key = "tick", functions["tick"].blocks[0].label
        for estimated, prior in zip(model.blocks[key], (4, 8, 16), strict=True):
            self.assertAlmostEqual(estimated, prior)
        self.assertEqual(model.block(*key), 8)
        self.assertGreater(model.block("again", functions["again"].blocks[0].label), 0)
