"""Internal invariants of the persistent SSA layer (construct/destruct/verify),
independent of end-to-end compilation output. These exercise machinery that
no single C-source test would otherwise reach, such as repeated
destruct/construct round trips (what inlining will need to splice a callee's
body into a caller and rebuild SSA once).
"""

import unittest
from unittest.mock import patch

from symphony.frontends.c import CFrontend
from symphony.middle.lowering import lower_intrinsics
from symphony.middle.analysis.cfg import prune_unreachable_blocks
from symphony.middle.analysis.scalar_evolution import monotone_trip_count
from symphony.middle.analysis.memory import MemoryLocations, Region, summarize_effects
from symphony.middle.analysis.dependence import LoopAccess
from symphony.middle.ssa.loop_memory import forward_available_loads
from symphony.middle.ir import BasicBlock, FunctionIR, Instruction, ModuleIR
from symphony.middle.model import CHAR, INT, UINT, Type, pointer
from symphony.middle.analysis.profitability import (
    LoopTransformationCost,
    exact_trip_count,
    peak_live_values,
    profitable,
)
from symphony.middle.ssa import (
    construct,
    verify,
    destruct,
    remove_dead_values,
    inline_single_call_functions,
    simplify_control_flow,
    reduce_induction_strength,
    reduce_scaled_induction_strength,
    convert_pointer_limit_loops,
    sparse_conditional_constant_propagation,
    hoist_loop_invariants,
    eliminate_redundant_loop_memory,
    propagate_global_copies,
    simplify_algebra,
    fuse_comparison_branches,
    fuse_comparison_zero_tests,
    eliminate_common_expressions,
    reduce_strength,
    promote_readonly_parameters,
    eliminate_tail_calls,
    lower_self_tail_calls_to_loops,
    pair_unsigned_divmod,
)
from symphony.middle.ssa.induction_planner import carry_constant_products
from symphony.middle.ssa.induction import scale_bounded_inductions
from symphony.middle.ssa.optimizations import OPTIMIZATIONS
from symphony.middle.ssa.destruct import _sequentialize
from symphony.middle.ssa.allocate import (
    copy_coalescing_groups,
    interference_graph,
    register_clobber_conflicts,
)
from symphony.middle.ssa.verify import SSAVerificationError
from symphony.emulator import Machine, native_available, native_run
from symphony.targets.symphony import generate, Target
from symphony.targets.symphony.legalize import legalize_runtime_arithmetic
from symphony.targets.symphony.layout import backedge_layout


def _build(source):
    frontend = CFrontend()
    lowered = frontend.lower(source, "<input>")
    ir = lowered.ir
    for function in ir.functions:
        lower_intrinsics(function)
        construct(function)
        verify(function)
    return ir


class RoundTripTests(unittest.TestCase):
    def test_exact_loop_trip_count_obeys_target_integer_semantics(self):
        self.assertEqual(exact_trip_count(0, 1, "<", 402, UINT), 402)
        self.assertEqual(exact_trip_count(5, -1, ">", 2, INT), 3)
        self.assertEqual(exact_trip_count(0, 2, "!=", 1, UINT), None)
        self.assertEqual(
            exact_trip_count(0, 1, "<", 402, UINT, simulation_limit=32),
            None,
        )

    def test_monotone_trip_count_requires_a_non_wrapping_exit(self):
        self.assertEqual(monotone_trip_count(2, 3, "<=", 8, UINT), (2, 3, 11))
        self.assertEqual(monotone_trip_count(5, -2, ">", -1, INT), (5, 3, -1))
        self.assertEqual(monotone_trip_count(5, 1, "<", 3, UINT), (5, 0, 5))
        self.assertIsNone(monotone_trip_count(0xfffffffe, 2, "<", 0xffffffff, UINT))
        self.assertIsNone(monotone_trip_count(1, -2, ">=", 0, UINT))
        self.assertEqual(monotone_trip_count(0, 4, "!=", 8_192, UINT), (0, 2048, 8_192))
        self.assertEqual(monotone_trip_count(8_192, -4, "!=", 0, UINT), (8_192, 2048, 0))
        self.assertIsNone(monotone_trip_count(0, 3, "!=", 8_192, UINT))
        self.assertIsNone(monotone_trip_count(8_192, 4, "!=", 0, UINT))

    def test_memory_effects_are_projected_through_recursive_direct_calls(self):
        leaf = FunctionIR("leaf", [], [], [BasicBlock("entry", [
            Instruction("param", 0, (), pointer(UINT), (1, "p")),
            Instruction("const", 1, (), UINT, 7),
            Instruction("store", args=(0, 1), type=UINT),
            Instruction("direct_call", args=(0,), extra="leaf"),
            Instruction("return"),
        ])], 2)
        caller = FunctionIR("caller", [], [], [BasicBlock("entry", [
            Instruction("param", 0, (), pointer(UINT), (1, "a")),
            Instruction("param", 1, (), pointer(UINT), (2, "b")),
            Instruction("direct_call", args=(1,), extra="leaf"),
            Instruction("return"),
        ])], 2)
        unknown = FunctionIR("unknown", [], [], [BasicBlock("entry", [
            Instruction("direct_call", extra="foreign"),
            Instruction("return"),
        ])])
        effects = summarize_effects(ModuleIR([], [caller, leaf, unknown]))
        self.assertEqual(effects["leaf"].writes, {Region("param", 0, None, None)})
        self.assertEqual(effects["caller"].writes, {Region("param", 1, None, None)})
        self.assertEqual(effects["caller"].reads, set())
        self.assertEqual(effects["unknown"].writes, {None})
        self.assertFalse(effects["unknown"].pure)

    def test_load_motion_and_forwarding_preserve_overlapping_writes(self):
        for store in ("a", "b"):
            source = f"""
                int a, b;
                int main(void) {{
                    int sum = 0;
                    for (int i = 0; i < 10; ++i) {{
                        sum += a;
                        {store} = i;
                        sum += a;
                    }}
                    return sum;
                }}
            """
            module = _build(source)
            function = next(fn for fn in module.functions if fn.name == "main")
            sparse_conditional_constant_propagation(function)
            propagate_global_copies(function)
            fuse_comparison_branches(function)
            memory = MemoryLocations(function, module.globals), summarize_effects(module)
            self.assertEqual(forward_available_loads(function, memory=memory), store == "b")
            self.assertEqual(hoist_loop_invariants(function, memory=memory), store == "b")
            verify(function)

    def test_loop_dependence_uses_stride_byte_width_and_iteration_distance(self):
        even = LoopAccess(Region("local", "buf", 0, 1), 2, 8)
        odd = LoopAccess(Region("local", "buf", 1, 1), 2, 8)
        shifted = LoopAccess(Region("local", "buf", 2, 1), 2, 8)
        narrow_word = LoopAccess(Region("local", "buf", 0, 2), 2, 8)
        self.assertFalse(even.may_overlap(odd))
        self.assertTrue(narrow_word.may_overlap(odd))
        self.assertTrue(even.may_overlap(shifted))
        self.assertFalse(even.may_overlap(shifted, distance=0))
        self.assertTrue(even.may_overlap(shifted, distance=-1))
        self.assertFalse(even.may_overlap(shifted, distance=1))

    def test_affine_loop_dependence_hoists_past_disjoint_indexed_stores(self):
        for offset in (0, 1):
            module = _build(f"""
                int main(void) {{
                    unsigned char buffer[9];
                    unsigned int sum = 0;
                    buffer[0] = 3;
                    for (unsigned int i = 0; i < 8; ++i) {{
                        sum += buffer[0];
                        buffer[i + {offset}] = i;
                    }}
                    return sum;
                }}
            """)
            function = next(fn for fn in module.functions if fn.name == "main")
            sparse_conditional_constant_propagation(function)
            propagate_global_copies(function)
            fuse_comparison_branches(function)
            memory = MemoryLocations(function, module.globals), summarize_effects(module)
            self.assertEqual(hoist_loop_invariants(function, memory=memory), offset == 1)
            verify(function)

    def test_forward_load_past_disjoint_bounded_index_store(self):
        for offset in (0, 1):
            module = _build(f"""
                int main(void) {{
                    unsigned char buffer[9];
                    unsigned int sum = 0;
                    buffer[0] = 3;
                    for (unsigned int i = 0; i < 8; ++i) {{
                        sum += buffer[0];
                        buffer[i + {offset}] = i;
                        sum += buffer[0];
                    }}
                    return sum;
                }}
            """)
            function = next(fn for fn in module.functions if fn.name == "main")
            sparse_conditional_constant_propagation(function)
            propagate_global_copies(function)
            fuse_comparison_branches(function)
            memory = MemoryLocations(function, module.globals), summarize_effects(module)
            self.assertEqual(forward_available_loads(function, memory=memory), offset == 1)
            verify(function)

    def test_loop_profitability_accounts_for_depth_and_register_pressure(self):
        shallow = LoopTransformationCost(4, 1, 2, 2, 1)
        nested = LoopTransformationCost(4, 2, 2, 2, 1)
        pressured = LoopTransformationCost(402, 1, 2, 2, 1, pressure_each=1)
        self.assertTrue(profitable(shallow, depth_weight=4))
        self.assertGreater(nested.estimated_saving(8, 4),
                           shallow.estimated_saving(8, 4))
        self.assertFalse(profitable(pressured, depth_weight=4))

    def test_peak_liveness_counts_phi_edge_operands(self):
        function = FunctionIR(
            "phi_pressure", [], [], [
                BasicBlock("entry", [
                    Instruction("param", 0, (), INT, "left"),
                    Instruction("param", 1, (), INT, "right"),
                    Instruction("param", 2, (), INT, "condition"),
                    Instruction("branch_if", None, (2,), INT, (True, "join")),
                ]),
                BasicBlock("other", [Instruction("jump", extra="join")]),
                BasicBlock("join", [
                    Instruction("phi", 3, (), INT, (("entry", 0), ("other", 1))),
                    Instruction("return", None, (3,), INT),
                ]),
            ], 4,
        )
        verify(function)
        self.assertGreaterEqual(peak_live_values(function), 2)

    def test_hoisting_preserves_existing_block_objects(self):
        ir = _build(
            """
            int loop(int count) {
                int total = 0;
                while (count) { total += 4 + 5; count--; }
                return total;
            }
            int main(void) { return loop(3); }
            """
        )
        function = next(item for item in ir.functions if item.name == "loop")
        blocks = {block.label: block for block in function.blocks}
        self.assertTrue(hoist_loop_invariants(function))
        verify(function)
        self.assertEqual(
            {block.label: block for block in function.blocks}, blocks
        )

    def test_hoisting_rolls_back_pressure_increase_above_budget(self):
        ir = _build(
            """
            int loop(int count) {
                int total = 0;
                while (count) { total += 4 + 5; count--; }
                return total;
            }
            int main(void) { return loop(3); }
            """
        )
        function = next(item for item in ir.functions if item.name == "loop")
        before = [list(block.instructions) for block in function.blocks]
        with patch(
            "symphony.middle.ssa.hoist.peak_live_values",
            side_effect=(8, 9),
        ):
            self.assertFalse(hoist_loop_invariants(function, pressure_budget=8))
        self.assertEqual(
            [block.instructions for block in function.blocks], before
        )
        verify(function)

    def test_global_copy_propagation_resolves_cross_block_phi_operand(self):
        function = FunctionIR(
            "copies",
            [],
            [],
            [
                BasicBlock(
                    "entry",
                    [
                        Instruction("const", 0, (), INT, 0),
                        Instruction("copy", 1, (0,), INT),
                        Instruction("jump", extra="header"),
                    ],
                ),
                BasicBlock(
                    "header",
                    [
                        Instruction("phi", 2, (), INT, (("entry", 1), ("latch", 4))),
                        Instruction("copy", 3, (2,), INT),
                        Instruction("branch_if", None, (2,), INT, (False, "exit")),
                    ],
                ),
                BasicBlock(
                    "latch",
                    [
                        Instruction("const", 5, (), INT, 1),
                        Instruction("binary", 4, (3, 5), INT, "+"),
                        Instruction("jump", extra="header"),
                    ],
                ),
                BasicBlock("exit", [Instruction("return", None, (2,), INT)]),
            ],
            6,
        )
        verify(function)
        self.assertTrue(propagate_global_copies(function))
        verify(function)
        phi = function.blocks[1].instructions[0]
        self.assertEqual(dict(phi.extra)["entry"], 0)
        update = function.blocks[2].instructions[1]
        self.assertEqual(update.args[0], 2)

    def test_loop_memory_forwards_exact_loads_and_removes_overwritten_store(self):
        function = FunctionIR(
            "memory",
            [],
            [],
            [
                BasicBlock(
                    "entry",
                    [
                        Instruction("const", 0, (), INT, 1),
                        Instruction("jump", extra="header"),
                    ],
                ),
                BasicBlock(
                    "header",
                    [
                        Instruction("branch_if", None, (0,), INT, (False, "exit")),
                    ],
                ),
                BasicBlock(
                    "body",
                    [
                        Instruction("local_addr", 1, (), INT, "slot"),
                        Instruction("const", 2, (), INT, 7),
                        Instruction("store", None, (1, 2), INT),
                        Instruction("load", 3, (1,), INT),
                        Instruction("load", 4, (1,), INT),
                        Instruction("const", 5, (), INT, 9),
                        Instruction("store", None, (1, 5), INT),
                        Instruction("jump", extra="header"),
                    ],
                ),
                BasicBlock("exit", [Instruction("return", None, (0,), INT)]),
            ],
            6,
        )
        verify(function)
        self.assertTrue(eliminate_redundant_loop_memory(function))
        verify(function)
        body = function.blocks[2].instructions
        self.assertEqual(sum(item.op == "store" for item in body), 1)
        self.assertEqual(
            [(item.op, item.args) for item in body if item.dst in (3, 4)],
            [("copy", (2,)), ("copy", (2,))],
        )

    def test_induction_strength_reduction_builds_derived_phi(self):
        function = FunctionIR(
            "induction",
            [],
            [],
            [
                BasicBlock(
                    "entry",
                    [
                        Instruction("const", 0, (), INT, 0),
                        Instruction("const", 1, (), INT, 1),
                        Instruction("const", 2, (), INT, 100),
                        Instruction("jump", extra="header"),
                    ],
                ),
                BasicBlock(
                    "header",
                    [
                        Instruction("phi", 3, (), INT, (("entry", 0), ("latch", 5))),
                        Instruction("binary", 4, (2, 3), INT, "+"),
                        Instruction("branch_if", None, (3,), INT, (False, "exit")),
                    ],
                ),
                BasicBlock(
                    "latch",
                    [
                        Instruction("binary", 5, (3, 1), INT, "+"),
                        Instruction("jump", extra="header"),
                    ],
                ),
                BasicBlock("exit", [Instruction("return", None, (4,), INT)]),
            ],
            6,
        )
        verify(function)
        self.assertTrue(reduce_induction_strength(function))
        verify(function)
        header = function.blocks[1]
        phis = [item for item in header.instructions if item.op == "phi"]
        self.assertEqual(len(phis), 2)
        self.assertEqual(next(item for item in header.instructions if item.dst == 4).op, "copy")
        derived_phi = next(item for item in phis if item.dst != 3)
        self.assertEqual({label for label, _ in derived_phi.extra}, {"entry", "latch"})

    def test_shared_stride_crosses_word_reinterpretations_only(self):
        for cast_type in (UINT, CHAR):
            with self.subTest(cast_type=cast_type):
                first = Instruction("binary", 5, (4, 1), UINT, "*")
                second = Instruction("binary", 6, (1, 4), UINT, "*")
                function = FunctionIR("stride", [], [], [
                    BasicBlock("entry", [Instruction("const", 0, (), INT, 7),
                                         Instruction("const", 1, (), UINT, 13),
                                         Instruction("const", 2, (), INT, 3),
                                         Instruction("jump", extra="header")]),
                    BasicBlock("header", [
                        Instruction("phi", 3, (), INT, (("entry", 0), ("latch", 7))),
                        Instruction("cast", 4, (3,), cast_type), first, second,
                        Instruction("branch_if", None, (3,), INT, (False, "exit")),
                    ]),
                    BasicBlock("latch", [Instruction("binary", 7, (3, 2), INT, "-"),
                                         Instruction("jump", extra="header")]),
                    BasicBlock("exit", [Instruction("return", None, (6,), UINT)]),
                ], 8)
                carry_constant_products(function)
                verify(function)
                if cast_type == CHAR:
                    self.assertEqual([first.extra, second.extra], ["*", "*"])
                else:
                    self.assertEqual((first.op, second.op), ("copy", "copy"))
                    self.assertEqual(first.args, second.args)
                    latch = function.blocks[2].instructions
                    self.assertTrue(any(i.op == "const" and i.extra == 39 for i in latch))
                    self.assertTrue(any(i.op == "binary" and i.extra == "-"
                                        and i.args[0] == first.args[0] for i in latch))

    def test_induction_recurrence_preserves_addition_of_negative_step(self):
        function = FunctionIR(
            "descending",
            [],
            [],
            [
                BasicBlock(
                    "entry",
                    [
                        Instruction("const", 0, (), INT, 4),
                        Instruction("const", 1, (), INT, -1),
                        Instruction("const", 2, (), INT, 100),
                        Instruction("jump", extra="header"),
                    ],
                ),
                BasicBlock(
                    "header",
                    [
                        Instruction("phi", 3, (), INT, (("entry", 0), ("latch", 5))),
                        Instruction("binary", 4, (2, 3), INT, "+"),
                        Instruction("branch_if", None, (3,), INT, (False, "exit")),
                    ],
                ),
                BasicBlock(
                    "latch",
                    [
                        Instruction("binary", 5, (3, 1), INT, "+"),
                        Instruction("jump", extra="header"),
                    ],
                ),
                BasicBlock("exit", [Instruction("return", None, (4,), INT)]),
            ],
            6,
        )
        self.assertTrue(reduce_induction_strength(function))
        verify(function)
        latch_updates = [
            item
            for item in function.blocks[2].instructions
            if item.op == "binary" and item.dst != 5
        ]
        self.assertEqual(len(latch_updates), 1)
        self.assertEqual(latch_updates[0].extra, "+")
        self.assertEqual(latch_updates[0].args[1], 1)

    def test_backend_emits_reachable_edge_block_after_halt_layout(self):
        start = FunctionIR(
            "_start",
            [],
            [],
            [
                BasicBlock(
                    "_start.entry",
                    [
                        Instruction("const", 0, (), INT, 0),
                        Instruction(
                            "branch_if", None, (0,), INT, (True, "_start.ssa_edge1")
                        ),
                    ],
                ),
                BasicBlock(
                    "_start.halt",
                    [
                        Instruction("label", extra="_start.halt"),
                        Instruction("const", 1, (), INT, 0),
                        Instruction("halt", None, (1,), INT),
                    ],
                ),
                BasicBlock(
                    "_start.ssa_edge1",
                    [
                        Instruction("label", extra="_start.ssa_edge1"),
                        Instruction("jump", extra="_start.halt"),
                    ],
                ),
            ],
            2,
        )
        image = generate(ModuleIR([], [start]), Target())
        self.assertIn("_start.ssa_edge1", image.symbols)

    def test_jump_threading_removes_stale_phi_predecessor(self):
        function = FunctionIR(
            "thread",
            [],
            [],
            [
                BasicBlock(
                    "entry",
                    [
                        Instruction("const", 0, (), INT, 0),
                        Instruction("const", 1, (), INT, 10),
                        Instruction("branch_if", None, (0,), INT, (True, "trampoline")),
                    ],
                ),
                BasicBlock(
                    "other",
                    [
                        Instruction("const", 2, (), INT, 20),
                        Instruction("jump", extra="join"),
                    ],
                ),
                BasicBlock("trampoline", [Instruction("jump", extra="join")]),
                BasicBlock(
                    "join",
                    [
                        Instruction(
                            "phi", 3, (), INT, (("other", 2), ("trampoline", 1))
                        ),
                        Instruction("return", None, (3,), INT),
                    ],
                ),
            ],
            4,
        )
        verify(function)
        self.assertTrue(simplify_control_flow(function))
        verify(function)
        self.assertEqual([block.label for block in function.blocks], ["entry", "other", "join"])
        phi = function.blocks[-1].instructions[0]
        self.assertEqual(phi.extra, (("entry", 1), ("other", 2)))

    def test_parallel_copy_sequentialization_preserves_old_values(self):
        def execute(pairs, sequence):
            values = {1: "old1", 2: "old2", 3: "old3"}
            expected = dict(values)
            for destination, source in pairs:
                expected[destination] = values[source]
            for destination, source in sequence:
                values[destination] = values[source]
            return values, expected

        fresh = iter(range(10, 20))
        for pairs in (((1, 2), (2, 3)), ((1, 2), (2, 1))):
            with self.subTest(pairs=pairs):
                sequence = _sequentialize(pairs, lambda _source: next(fresh))
                actual, expected = execute(pairs, sequence)
                self.assertEqual(actual[1], expected[1])
                self.assertEqual(actual[2], expected[2])

    def test_verifier_rejects_same_block_use_before_definition(self):
        function = FunctionIR(
            "invalid",
            [],
            [],
            [
                BasicBlock(
                    "invalid.entry",
                    [
                        Instruction("copy", 1, (2,), INT),
                        Instruction("const", 2, (), INT, 7),
                        Instruction("return", None, (1,), INT),
                    ],
                )
            ],
            3,
        )
        with self.assertRaisesRegex(SSAVerificationError, "used before"):
            verify(function)

    def test_destruct_construct_round_trip_on_nested_loop_with_dead_join(self):
        """A dead &&/||/?: join-value phi with a None operand on one edge
        (nothing ever reaches it with a defined value on that path, since
        nothing reads the phi's result there either) must not survive
        destruct() and confuse a second construct() call -- regression test
        for the bug that triggered the stable-block-identity refactor."""
        ir = _build(
            """
            int f(int n) {
                int i = n;
                int j = 0;
                while (j < n) {
                    while (i > 0 && j > 0) {
                        i = i - 1;
                    }
                    j = j + 1;
                }
                return i + j;
            }
            int main(void) { return f(3); }
            """
        )
        f = next(fn for fn in ir.functions if fn.name == "f")
        destruct(f)
        prune_unreachable_blocks(f)
        remove_dead_values(f)
        construct(f)
        verify(f)  # must not raise

    def test_repeated_round_trip_is_stable(self):
        """Two consecutive destruct/construct cycles on the same function
        (closer to what a fixed-point optimizer loop would do) stay valid."""
        ir = _build(
            """
            int f(int n) {
                int total = 0;
                for (int i = 0; i < n; i++) {
                    if (i % 2 == 0 && i > 0) {
                        total += i;
                    }
                }
                return total;
            }
            int main(void) { return f(10); }
            """
        )
        f = next(fn for fn in ir.functions if fn.name == "f")
        for _ in range(2):
            destruct(f)
            prune_unreachable_blocks(f)
            remove_dead_values(f)
            construct(f)
            verify(f)  # must not raise on either pass


def _run(source, ram=1 << 16):
    """Compile via the real pipeline (construct/opts/inline/destruct) and run
    on the native-preferring emulator, returning the halt return value."""
    frontend = CFrontend()
    lowered = frontend.lower(source, "<input>")
    ir = lowered.ir
    for function in ir.functions:
        lower_intrinsics(function)
        construct(function)
        verify(function)
        sparse_conditional_constant_propagation(function)
        verify(function)
        propagate_global_copies(function)
        verify(function)
        simplify_algebra(function)
        verify(function)
        propagate_global_copies(function)
        verify(function)
        hoist_loop_invariants(function)
        verify(function)
        reduce_induction_strength(function)
        verify(function)
        fuse_comparison_branches(function)
        verify(function)
        reduce_strength(function)
        verify(function)
    inline_single_call_functions(ir)
    for function in ir.functions:
        verify(function)
        promote_readonly_parameters(function)
        verify(function)
        eliminate_tail_calls(function)
        verify(function)
        lower_self_tail_calls_to_loops(function)
        verify(function)
        remove_dead_values(function)
        verify(function)
        destruct(function)
    legalize_runtime_arithmetic(ir)
    image = generate(ir, Target())
    machine = Machine(image.binary, ram)
    halt = image.symbols["_halt"]
    if native_available():
        return native_run(machine, halt)
    return machine.run(halt)


class InlineTests(unittest.TestCase):
    def test_single_call_site_function_is_inlined_and_runs_correctly(self):
        self.assertEqual(
            _run(
                """
                int add(int a, int b) { return a + b; }
                int main(void) { return add(3, 4); }
                """
            ),
            7,
        )


class OptimizationTests(unittest.TestCase):
    def test_backedge_layout_only_bypasses_coalesced_edge_copies(self):
        function = FunctionIR("loop", [], [], [
            BasicBlock("entry", [Instruction("jump", extra="body")]),
            BasicBlock("test", [
                Instruction("cbranch_if", args=(1, 0), type=UINT, extra=("==", "exit")),
            ]),
            BasicBlock("continue", [
                Instruction("copy", 2, (1,), UINT),
                Instruction("jump", extra="body"),
            ]),
            BasicBlock("body", [
                Instruction("store", args=(2, 0), type=UINT),
                Instruction("jump", extra="test"),
            ]),
            BasicBlock("exit", [Instruction("return")]),
        ], 3)

        original = function.instructions
        self.assertEqual(backedge_layout(function, {1: 3, 2: 4}), original)
        optimized = backedge_layout(function, {1: 3, 2: 3})
        self.assertEqual([item.op for item in optimized],
                         ["label", "store", "cbranch_if", "return"])
        self.assertEqual(optimized[2].extra, ("!=", "body"))
        self.assertEqual(function.instructions, original)

    def test_scaled_induction_preserves_unsigned_exit_order(self):
        for limit, transforms in ((10, True), (0x80000000, False)):
            with self.subTest(limit=limit):
                function = FunctionIR("scale", [], [], [
                    BasicBlock("entry", [
                        Instruction("const", 0, (), UINT, 0),
                        Instruction("const", 1, (), UINT, limit),
                        Instruction("const", 2, (), UINT, 1),
                        Instruction("jump", extra="head"),
                    ]),
                    BasicBlock("head", [
                        Instruction("phi", 3, (), UINT, (("entry", 0), ("body", 6))),
                        Instruction("cbranch_if", args=(3, 1), type=UINT, extra=(">=", "exit")),
                    ]),
                    BasicBlock("body", [
                        Instruction("binary", 4, (3, 2), UINT, "<<"),
                        Instruction("binary", 5, (3, 2), UINT, "<<"),
                        Instruction("binary", 6, (3, 2), UINT, "+"),
                        Instruction("jump", extra="head"),
                    ]),
                    BasicBlock("exit", [Instruction("return")]),
                ], 7)
                self.assertEqual(scale_bounded_inductions(function), transforms)
                verify(function)
                body = function.blocks[2]
                self.assertEqual(body.instructions[0].op, "copy" if transforms else "binary")

    def test_allocator_marks_call_crossing_values_and_interference(self):
        function = FunctionIR("alloc", [], [], [BasicBlock("entry", [
            Instruction("const", 0, (), INT, 1),
            Instruction("const", 1, (), INT, 2),
            Instruction("direct_call", 2, (), INT, "callee"),
            Instruction("binary", 3, (0, 1), INT, "+"),
            Instruction("return", None, (3,), INT),
        ])], 4)
        graph, across = interference_graph(function)
        self.assertIn(0, across)
        self.assertIn(1, across)
        self.assertIn(1, graph[0])

    def test_call_result_only_conflicts_with_later_call_clobbers(self):
        first = Instruction("direct_call", 0, (), INT, "first")
        second = Instruction("direct_call", 1, (), INT, "second")
        function = FunctionIR("two_calls", [], [], [BasicBlock("entry", [
            first,
            second,
            Instruction("binary", 2, (0, 1), INT, "+"),
            Instruction("return", args=(2,), type=INT),
        ])], 3)
        live_through = {}
        _, across = interference_graph(function, live_through=live_through)
        self.assertEqual(across, {0})
        conflicts = register_clobber_conflicts(live_through, {
            id(first): {1},
            id(second): {2},
        })
        self.assertEqual(conflicts, {0: {2}})

    def test_interference_cache_remaps_live_sets_and_invalidates_changed_operands(self):
        from copy import deepcopy
        from symphony.middle.ssa import allocate

        function = FunctionIR("alloc", [], [], [BasicBlock("entry", [
            Instruction("param", 0, type=INT),
            Instruction("direct_call", 1, type=INT, extra="callee"),
            Instruction("return", args=(0,), type=INT),
        ])], 2)
        clone = deepcopy(function)
        with (allocate.reuse_interference_graphs(),
              patch.object(allocate, "_build_interference_graph",
                           wraps=allocate._build_interference_graph) as build):
            graph, across = interference_graph(function, live_through={})
            through = {}
            self.assertEqual(interference_graph(clone, live_through=through), (graph, across))
            self.assertEqual(through[id(clone.blocks[0].instructions[1])], {0})
            self.assertEqual(build.call_count, 1)
            clone.blocks[0].instructions[-1].args = (1,)
            self.assertEqual(interference_graph(clone, live_through={})[1], set())
            self.assertEqual(build.call_count, 2)

    def test_allocator_does_not_treat_cfg_edge_as_call_clobber(self):
        function = FunctionIR("edge", [], [], [
            BasicBlock("entry", [
                Instruction("const", 0, (), INT, 1),
                Instruction("jump", extra="exit"),
            ]),
            BasicBlock("exit", [Instruction("return", None, (0,), INT)]),
        ], 1)
        _graph, across = interference_graph(function)
        self.assertNotIn(0, across)

    def test_allocator_coalesces_only_noninterfering_copies(self):
        function = FunctionIR("copies", [], [], [BasicBlock("entry", [
            Instruction("copy", 1, (0,), INT),
            Instruction("copy", 2, (1,), INT),
            Instruction("copy", 3, (0,), INT),
        ])], 4)
        graph = {0: {3}, 3: {0}}
        groups = copy_coalescing_groups(function, range(4), graph)
        self.assertIn({0, 1, 2}, groups)
        self.assertIn({3}, groups)

    def test_allocator_coalesces_word_cast_without_clobbering_live_source(self):
        function = FunctionIR("word_cast", [], [], [BasicBlock("entry", [
            Instruction("param", 0, (), UINT, (1, "address")),
            Instruction("cast", 1, (0,), pointer(UINT)),
            Instruction("cast", 2, (0,), CHAR),
            Instruction("store", args=(1, 2), type=CHAR),
            Instruction("return", args=(0,), type=UINT),
        ])], 3)
        graph, _ = interference_graph(function)
        self.assertIn({0, 1}, copy_coalescing_groups(function, range(3), graph))

        # In lowered IR the cursor can be redefined while the old address
        # is still needed. That definition must keep the two values apart.
        function.blocks[0].instructions.insert(3, Instruction("const", 0, (), UINT, 4))
        graph, _ = interference_graph(function)
        self.assertIn(1, graph[0])
        self.assertNotIn({0, 1}, copy_coalescing_groups(function, range(3), graph))

    def test_allocator_only_coalesces_integer_casts_with_proven_representation(self):
        u8 = Type(size=1, signed=False)
        i16 = Type(size=2, signed=True)
        u16 = Type(size=2, signed=False)
        for source, dest, op, coalesces in (
            (u16, INT, "load", True),
            (i16, UINT, "load", True),
            (u8, i16, "load", True),
            (i16, u16, "load", False),
            (u16, i16, "load", False),
            (UINT, u16, "load", False),
            (u16, INT, "param", False),
            (UINT, INT, "param", True),
        ):
            with self.subTest(source=source, dest=dest, op=op):
                args = (2,) if op == "load" else ()
                function = FunctionIR("integer_cast", [], [], [BasicBlock("entry", [
                    Instruction(op, 0, args, source),
                    Instruction("cast", 1, (0,), dest),
                    Instruction("return", args=(1,), type=dest),
                ])], 3)
                graph, _ = interference_graph(function)
                groups = copy_coalescing_groups(function, (0, 1), graph)
                self.assertEqual({0, 1} in groups, coalesces)

    def test_allocator_does_not_coalesce_distinct_pinned_homes(self):
        function = FunctionIR("pins", [], [], [BasicBlock("entry", [
            Instruction("copy", 1, (0,), INT),
        ])], 2)
        groups = copy_coalescing_groups(
            function, range(2), {}, pinned={0: 1, 1: 2}
        )
        self.assertEqual([{0}, {1}], groups)

    def test_self_tail_recursion_becomes_ssa_loop(self):
        source = """
            int sum(int n, int total) {
                if (n == 0) return total;
                return sum(n - 1, total + n);
            }
            int main(void) { return sum(4, 0); }
        """
        self.assertEqual(_run(source), 10)
        ir = _build(source)
        function = next(item for item in ir.functions if item.name == "sum")
        promote_readonly_parameters(function)
        eliminate_tail_calls(function)
        self.assertTrue(lower_self_tail_calls_to_loops(function))
        verify(function)
        self.assertFalse(any(
            item.op == "direct_tailcall"
            for block in function.blocks for item in block.instructions
        ))
        self.assertTrue(any(item.op == "phi" for item in function.blocks[1].instructions))

    def test_adjacent_direct_call_and_return_becomes_tailcall(self):
        function = FunctionIR("tail", [], [], [BasicBlock("entry", [
            Instruction("const", 0, (), INT, 4),
            Instruction("direct_call", 1, (0,), INT, "next"),
            Instruction("return", None, (1,), INT),
        ])], 2)
        verify(function)
        self.assertTrue(eliminate_tail_calls(function))
        verify(function)
        self.assertEqual(function.blocks[0].instructions[-1].op, "direct_tailcall")

    def test_readonly_parameter_is_promoted_to_dominating_ssa_value(self):
        ir = _build("int f(int x) { return x + 1; } int main(void) { return f(4); }")
        function = next(item for item in ir.functions if item.name == "f")
        self.assertTrue(promote_readonly_parameters(function))
        verify(function)
        instructions = [item for block in function.blocks for item in block.instructions]
        self.assertTrue(any(item.op == "param" for item in instructions))
        self.assertFalse(any(item.op == "load" for item in instructions))

    def test_strength_reduction_rewrites_multiply_and_unsigned_divide(self):
        from symphony.middle.model import UINT
        function = FunctionIR(
            "strength",
            [], [],
            [BasicBlock("entry", [
                Instruction("param", 0, (), UINT, "x"),
                Instruction("const", 1, (), UINT, 8),
                Instruction("const", 2, (), UINT, 4),
                Instruction("binary", 3, (0, 1), UINT, "*"),
                Instruction("binary", 4, (3, 2), UINT, "/"),
                Instruction("return", None, (4,), UINT),
            ])], 5,
        )
        verify(function)
        self.assertTrue(reduce_strength(function))
        verify(function)
        operations = [item.extra for item in function.blocks[0].instructions if item.op == "binary"]
        self.assertEqual(operations, ["<<", ">>"])

    def test_value_numbering_reuses_dominating_commutative_expression(self):
        function = FunctionIR(
            "value_numbering",
            [],
            [],
            [
                BasicBlock("entry", [
                    Instruction("param", 0, (), INT, "left"),
                    Instruction("param", 1, (), INT, "right"),
                    Instruction("binary", 2, (0, 1), INT, "*"),
                    Instruction("branch_if", None, (0,), INT, (True, "yes")),
                ]),
                BasicBlock("no", [
                    Instruction("binary", 3, (1, 0), INT, "*"),
                    Instruction("return", None, (3,), INT),
                ]),
                BasicBlock("yes", [Instruction("return", None, (2,), INT)]),
            ],
            4,
        )
        verify(function)
        self.assertTrue(eliminate_common_expressions(function))
        verify(function)
        self.assertEqual(
            function.blocks[1].instructions[0],
            Instruction("copy", 3, (2,), INT),
        )

    def test_comparison_branch_fusion_preserves_ssa_and_removes_temporary(self):
        function = FunctionIR(
            "fuse",
            [],
            [],
            [
                BasicBlock("entry", [
                    Instruction("param", 0, (), INT, "left"),
                    Instruction("param", 1, (), INT, "right"),
                    Instruction("binary", 2, (0, 1), INT, "<"),
                    Instruction("branch_if", None, (2,), INT, (True, "yes")),
                ]),
                BasicBlock("no", [Instruction("return", None, (0,), INT)]),
                BasicBlock("yes", [Instruction("return", None, (1,), INT)]),
            ],
            3,
        )
        verify(function)
        self.assertTrue(fuse_comparison_branches(function))
        verify(function)
        entry = function.blocks[0].instructions
        self.assertEqual(entry[-1], Instruction("cbranch_if", args=(0, 1), type=INT, extra=("<", "yes")))
        self.assertFalse(any(item.op == "binary" for item in entry))

    def test_comparison_zero_test_branch_fuses_to_original_predicate(self):
        function = FunctionIR(
            "fuse_zero_test",
            [],
            [],
            [
                BasicBlock("entry", [
                    Instruction("param", 0, (), INT, "left"),
                    Instruction("param", 1, (), INT, "right"),
                    Instruction("binary", 2, (0, 1), INT, ">"),
                    Instruction("const", 3, (), INT, 0),
                    Instruction("binary", 4, (2, 3), INT, "!="),
                    Instruction("branch_if", None, (4,), INT, (True, "yes")),
                ]),
                BasicBlock("no", [Instruction("return", None, (0,), INT)]),
                BasicBlock("yes", [Instruction("return", None, (1,), INT)]),
            ],
            5,
        )
        verify(function)
        self.assertTrue(fuse_comparison_zero_tests(function))
        verify(function)
        entry = function.blocks[0].instructions
        self.assertEqual(entry[-1], Instruction("cbranch_if", args=(0, 1), type=INT, extra=(">", "yes")))
        self.assertFalse(any(item.dst in (2, 4) for item in entry))

    def test_comparison_zero_test_keeps_comparison_used_by_phi(self):
        function = FunctionIR(
            "shared_zero_test", [], [], [
                BasicBlock("entry", [
                    Instruction("param", 0, (), INT, "left"),
                    Instruction("param", 1, (), INT, "right"),
                    Instruction("binary", 2, (0, 1), INT, ">"),
                    Instruction("const", 3, (), INT, 0),
                    Instruction("binary", 4, (2, 3), INT, "!="),
                    Instruction("branch_if", None, (4,), INT, (True, "yes")),
                ]),
                BasicBlock("no", [Instruction("return", None, (0,), INT)]),
                BasicBlock("yes", [
                    Instruction("phi", 5, (), INT, (("entry", 2),)),
                    Instruction("return", None, (5,), INT),
                ]),
            ], 6,
        )
        verify(function)
        self.assertFalse(fuse_comparison_zero_tests(function))
        verify(function)
        self.assertTrue(any(
            item.dst == 2
            for block in function.blocks for item in block.instructions
        ))

    def test_pointer_limit_does_not_retype_a_shared_comparison(self):
        ir = _build("""
            #include <symphony.h>
            int values[4] = {2, 4, 6, 8};
            int main(void) {
                int n = input(), total = 0;
                for (int i = 0; i < n; i++) {
                    total += values[i];
                    output(total);
                }
                return total;
            }
        """)
        function = next(item for item in ir.functions if item.name == "main")
        sparse_conditional_constant_propagation(function)
        propagate_global_copies(function)
        simplify_algebra(function)
        hoist_loop_invariants(function)
        reduce_induction_strength(function)
        self.assertTrue(reduce_scaled_induction_strength(function))
        header = next(
            block for block in function.blocks
            if block.terminator() is not None and block.terminator().op == "branch_if"
        )
        comparison = next(
            item for item in header.instructions
            if item.dst == header.terminator().args[0]
        )
        copy = Instruction("copy", function.values, (comparison.dst,), INT)
        function.values += 1
        header.instructions.insert(-1, copy)
        verify(function)
        self.assertFalse(convert_pointer_limit_loops(function))
        self.assertEqual(comparison.type, INT)
        verify(function)

    def test_scaled_induction_computes_pressure_once_per_ir_revision(self):
        ir = _build("""
            #include <symphony.h>
            int left[100], right[100];
            int sum(void) {
                int total = 0;
                for (int i = 0; i < 100; i++) {
                    total += left[i] + right[i];
                    output(total);
                }
                return total;
            }
            int main(void) { return sum(); }
        """)
        function = next(item for item in ir.functions if item.name == "sum")
        sparse_conditional_constant_propagation(function)
        propagate_global_copies(function)
        simplify_algebra(function)
        hoist_loop_invariants(function)
        old = OPTIMIZATIONS["loop_register_budget"]
        try:
            OPTIMIZATIONS["loop_register_budget"] = 0
            with patch(
                "symphony.middle.ssa.induction.peak_live_values",
                wraps=peak_live_values,
            ) as pressure:
                self.assertFalse(reduce_scaled_induction_strength(function))
                self.assertEqual(pressure.call_count, 1)
        finally:
            OPTIMIZATIONS["loop_register_budget"] = old

    def test_divmod_distinguishes_different_or_overwritten_local_bytes(self):
        for other, write, expected in ((0, "", True), (1, "", False),
                                       (0, "data[0] = 81;", False)):
            module = _build(f"""
                int main(void) {{
                    unsigned int data[2];
                    unsigned int divisor = 7;
                    data[0] = 20;
                    data[1] = 34;
                    unsigned int r = data[0] % divisor;
                    {write}
                    return r + data[{other}] / divisor;
                }}
            """)
            function = next(fn for fn in module.functions if fn.name == "main")
            sparse_conditional_constant_propagation(function)
            propagate_global_copies(function)
            self.assertEqual(pair_unsigned_divmod(function), expected)
            verify(function)

    def test_divmod_rewrite_does_not_rebuild_unchanged_later_blocks(self):
        later = [Instruction("return", None, (0,), UINT)]
        function = FunctionIR(
            "divmod_blocks", [], [], [
                BasicBlock("entry", [
                    Instruction("param", 0, (), UINT, "value"),
                    Instruction("param", 1, (), UINT, "divisor"),
                    Instruction("binary", 2, (0, 1), UINT, "%"),
                    Instruction("binary", 3, (0, 1), UINT, "/"),
                    Instruction("binary", 4, (2, 3), UINT, "+"),
                    Instruction("return", None, (4,), UINT),
                ]),
                BasicBlock("later", later),
            ], 5,
        )
        self.assertTrue(pair_unsigned_divmod(function))
        self.assertIs(function.blocks[1].instructions, later)

    def test_algebra_simplifies_unknown_ssa_values_without_losing_validity(self):
        function = FunctionIR(
            "algebra",
            [],
            [],
            [BasicBlock("entry", [
                Instruction("param", 0, (), INT, "x"),
                Instruction("const", 1, (), INT, 0),
                Instruction("const", 2, (), INT, -1),
                Instruction("binary", 3, (0, 1), INT, "+"),
                Instruction("binary", 4, (3, 2), INT, "&"),
                Instruction("binary", 5, (4, 4), INT, "=="),
                Instruction("return", None, (5,), INT),
            ])],
            6,
        )
        verify(function)
        self.assertTrue(simplify_algebra(function))
        verify(function)
        instructions = function.blocks[0].instructions
        self.assertEqual(instructions[3].op, "copy")
        self.assertEqual(instructions[4].op, "copy")
        self.assertEqual((instructions[5].op, instructions[5].extra), ("const", 1))

    def test_source_loop_uses_derived_induction_recurrence_and_runs(self):
        source = """
            int sum_offsets(int count) {
                int total = 0;
                for (int i = 0; i < count; i++) total += 100 + i;
                return total;
            }
            int main(void) { return sum_offsets(4); }
        """
        ir = _build(source)
        function = next(item for item in ir.functions if item.name == "sum_offsets")
        sparse_conditional_constant_propagation(function)
        hoist_loop_invariants(function)
        before = sum(
            instruction.op == "phi"
            for block in function.blocks
            for instruction in block.instructions
        )
        self.assertTrue(reduce_induction_strength(function))
        verify(function)
        after = sum(
            instruction.op == "phi"
            for block in function.blocks
            for instruction in block.instructions
        )
        self.assertEqual(after, before + 1)
        self.assertEqual(_run(source), 406)


class InlineTestsContinued(unittest.TestCase):

    def test_chain_of_single_call_site_functions_inlines_bottom_up(self):
        """`inner` is only called by `middle`, which is only called by
        `main` -- both are candidates, and `inner` must be fully settled
        inside `middle`'s clone before `middle` itself gets cloned into
        `main`, or the continuation phi built for the outer splice ends up
        citing a predecessor label that no longer reaches it (the bug this
        pass's bottom-up ordering exists to avoid; see inline.py)."""
        self.assertEqual(
            _run(
                """
                int inner(int x) { if (x > 0) return x; return -x; }
                int middle(int x) { return inner(x) + 1; }
                int main(void) { return middle(-6); }
                """
            ),
            7,
        )

    def test_recursive_function_is_not_inlined(self):
        """A function that (transitively) calls back into itself must never
        be selected as a candidate, even with exactly one direct call site
        -- inlining it would recurse forever while cloning."""
        self.assertEqual(
            _run(
                """
                int fact(int n) { if (n <= 1) return 1; return n * fact(n - 1); }
                int main(void) { return fact(5); }
                """
            ),
            120,
        )

    def test_external_call_before_self_call_does_not_inline_recursion(self):
        # The external call appears before the definition's self-call in
        # module order. Candidate selection must reject recursion based on the
        # graph, not on whichever call site happens to appear first.
        self.assertEqual(
            _run(
                """
                int count_down(int n);
                int main(void) { return count_down(4); }
                int count_down(int n) {
                    return n ? count_down(n - 1) : 7;
                }
                """
            ),
            7,
        )

    def test_size_aware_inlining_removes_a_repeated_small_callee(self):
        from symphony.compiler import compile_source

        source = """
            #include <symphony.h>
            int increment(int x) { return x + 1; }
            int main(void) {
                int x = input();
                int y = input();
                return increment(x) + increment(y) + increment(x ^ y);
            }
        """
        target = Target(isa="symphony")
        with patch.dict(OPTIMIZATIONS, size_aware_repeated_inlining=False):
            baseline = compile_source(source, target=target)
        optimized = compile_source(source, target=target)
        self.assertIn("increment", baseline.image.symbols)
        self.assertNotIn("increment", optimized.image.symbols)
        self.assertLess(len(optimized.image.binary), len(baseline.image.binary))
        machine = Machine(optimized.image.binary, symphony=True, inputs=(3, 5))
        machine.run(optimized.image.symbols["_halt"])
        self.assertEqual(machine.regs[1], 17)

    def test_multiple_call_sites_are_not_inlined(self):
        self.assertEqual(
            _run(
                """
                int square(int x) { return x * x; }
                int main(void) { return square(3) + square(4); }
                """
            ),
            25,
        )

    def test_parameter_binding_precedes_loop_header_and_runs_once(self):
        """A callee whose entry block is also a loop header needs a distinct
        one-shot parameter-binding block. The loop back edge must neither
        skip the initial binding nor repeat it and reset the loop variable."""
        self.assertEqual(
            _run(
                """
                int count_down(int n) {
                    while (n) n = n - 1;
                    return n;
                }
                int main(void) { return count_down(3); }
                """
            ),
            0,
        )


if __name__ == "__main__":
    unittest.main()
