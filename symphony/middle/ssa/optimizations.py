"""User-adjustable compiler optimization settings and their complete reference.

Boolean entries are independent optimization toggles unless their comment
states a dependency. Numeric entries are sliders consumed by the named pass.
Tests and experiments may temporarily change entries in ``OPTIMIZATIONS``;
the values below are the compiler defaults.

Required correctness work is intentionally absent: SSA construction,
verification and destruction, intrinsic lowering, and target legalization
cannot be disabled through this registry.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from math import isfinite


OPTIMIZATIONS = {
    # Delay conditional reads and their address calculations to first use.
    "conditional_load_sinking": True,
    # Reuse proven reaching memory values through loop iterations.
    "loop_scalar_forwarding": True,
    # Redirect known incoming phi values directly to the consuming branch arm.
    "thread_predicate_edges": True,
    # Maximum site groups offered to the shared growth scheduler for small
    # non-leaf wrappers. Set to zero to disable these trials.
    "forwarding_inline_trial_limit": 3,
    # Prefer hot functions below the absolute 16-bit branch-address boundary.
    "short_address_function_layout": True,
    # Optional loop and allocation alternatives share one linked-image budget.
    "early_trip_unrolling": True,

    # Pair iterations of small loops with a proven even trip count.
    "partial_trip_unrolling": True,
    # Offer larger partial-unroll factors for algebraically counted loops.
    "affine_partial_unrolling": True,
    # Shortlist long-loop factors using the already linked rolled loop body.
    "affine_factor_pricing": True,
    "loop_induction_planning": True,
    # Carry repeated arbitrary-width strides before lowering constant products.
    "constant_stride_recurrences": True,

    # Move one invariant affine offset choice into the loop preheader.
    "invariant_affine_choices": True,
    "regional_spill_placement": True,

    # Try alternative homes for hot spills and price the linked instructions.
    "emitted_cost_register_allocation": True,
    # Compare hot wide literals in registers with per-use rematerialization.
    "hot_constant_register_residency": False,

    # Use an allocated input register directly for negation and bitwise NOT.
    "direct_unary_operands": True,
    # -1 disables that limit. When both limits apply, use the smaller one.
    "max_growth_bytes": -1,
    "max_growth_percent": 10.0,
    # Priority for transformations sharing the linked growth budget.
    "growth_order": "benefit-per-byte",
    # When a single growth family is viable, cap additional trials.
    # Disable to rank all viable candidates on every step.
    "bounded_growth_search": True,
    # Common call-site and loop-entry weights, including exhaustive search.
    "growth_frequency_model": "call-depth",
    "growth_batch_trials": True,
    "reuse_function_fragments": True,
    "reuse_interference_graphs": True,
    "reuse_function_ir": True,
    "incremental_final_lowering": True,
    "share_ir_snapshot_types": True,
    "link_size_bounds": True,
    "reuse_link_layout": True,
    "growth_local_pricing": True,
    # Evaluate the estimated savings per byte of a portfolio as a group.
    "growth_group_tradeoff": True,
    # Price partial inlining of cheap parameter guards in the shared budget.
    "guard_partial_inlining": True,
    # Minimum estimated instructions saved per extra linked byte.
    "min_savings_per_byte": 0.1,

    # Keep a call result eligible for volatile registers at its definition.
    "accurate_call_result_liveness": True,

    # Model hard-register conflicts from per-instruction call clobbers.
    "explicit_call_register_constraints": True,

    # Prefer the ABI return register for a result immediately tested or returned.
    "short_lived_return_registers": True,

    # Fold constants through reachable CFG paths, simplify constant branches,
    # and discard infeasible edges using sparse conditional constant propagation.
    "sccp": True,

    # Replace SSA copies/casts with their dominating source across blocks.
    "global_copy_propagation": True,

    # Turn indirect calls through a known function address into direct calls.
    "direct_call_identification": True,

    # Apply no-growth integer identities such as x+0, x*1, and self-comparisons.
    "algebraic_simplification": True,

    # Let byte and halfword stores discard high bits of integer operands.
    "narrow_store_truncation": True,

    # Replace multiply/divide/remainder by powers of two with shifts or masks.
    "strength_reduction": True,

    # Replace multiplication by two signed powers of two with shifts and an add/sub.
    "two_term_constant_multiplication": True,

    # Expand short signed-digit products, including constants exposed by inlining.
    "sparse_constant_multiplication": True,

    # Move computations proven invariant and safe from loop bodies to preheaders.
    "loop_invariant_hoisting": True,

    # Apply a per-loop register-pressure guard to LICM. A proposed hoist is
    # rolled back when it raises peak liveness beyond loop_register_budget.
    "pressure_aware_licm": True,

    # Replace affine expressions of a basic induction variable with derived phis.
    "induction_strength_reduction": True,

    # Extend induction reduction to scaled/indexed address expressions.
    "scaled_induction_strength_reduction": True,

    # Share a scaled cursor when identical address sites are the base’s only uses.
    "shared_scaled_address_recurrences": True,

    # Share equal induction values across all loop entry and latch edges.
    "equivalent_induction_merging": True,

    # Replace bounded decrement-to-zero indices with descending address cursors.
    "descending_pointer_recurrences": True,

    # Reuse equivalent addresses and scaled indices within a block.
    "affine_address_value_numbering": True,

    # Carry the scaled form of bounded integer inductions used in addresses.
    "scale_bounded_inductions": True,

    # Derive nearby scaled addresses from an already computed base cursor.
    "affine_address_base_sharing": True,

    # Let scaled-induction matching look through integer casts that preserve
    # all bits (same width, signedness-only change).
    "representation_preserving_induction_casts": True,

    # Apply the shared setup/steady-state/pressure profitability model to
    # constant-bounded scaled induction instead of rejecting every such loop.
    "loop_profitability": True,

    # Numeric slider: assumed trip count when canonical analysis cannot derive
    # an exact count. Must be a non-negative integer.
    "loop_unknown_trip_count": 8,

    # Numeric slider: multiplicative execution-frequency weight per nesting
    # level beyond the first. Must be at least one.
    "loop_depth_weight": 4,

    # Numeric slider: maximum iterations used to prove an exact trip count by
    # target-width recurrence simulation. Larger/uncertain loops use the
    # unknown-trip estimate. Must be a non-negative integer.
    "loop_trip_count_analysis_limit": 65536,

    # Numeric slider: volatile/callee-saved register homes available to a leaf
    # loop in the current backend. A proposed recurrence exceeding this budget
    # receives a per-iteration spill penalty. Must be a positive integer.
    "loop_register_budget": 8,

    # Change eligible scaled index exit tests into advancing-pointer limit tests.
    "pointer_limit_loops": True,

    # Forward exact-address loads and remove overwritten stores inside loops.
    "redundant_loop_memory_elimination": True,

    # Repeat scalar cleanup and the preceding loop transformations until none
    # changes the function. Individual pass toggles above still apply inside it.
    "loop_optimization_fixed_point": True,

    # Numeric safety bound for the loop optimization fixed point. Exhausting
    # it is a compiler error rather than silently emitting partially optimized
    # code. Must be a positive integer.
    "loop_fixed_point_iteration_limit": 64,

    # Perform the same conservative exact-address memory forwarding outside loops.
    "straight_line_memory_forwarding": True,

    # Consult object and call effects before invalidating an available load.
    "alias_aware_loop_memory": True,
    "memory_variant_shadow": False,
    "memory_variant_estimated_selection": False,

    # Prove disjoint accesses across bounded affine loop iterations.
    "affine_loop_dependence": True,

    # Reuse a load proven available on every incoming edge.
    "cross_block_load_forwarding": True,

    # Forward indexed word loads across a join if all incoming paths agree.
    "forward_indexed_word_loads": True,

    # Forward repeated word loads within a straight-line block.
    "forward_local_word_loads": True,

    # Promote nonescaping scalar slots initialized once after calls are inlined.
    "post_inline_private_slot_promotion": True,

    # Propagate bytes in small, nonescaping aggregate locals after inlining.
    "private_aggregate_field_folding": True,

    # Merge known private-object bytes across CFG edges and revisit folded fields.
    "private_aggregate_cfg_folding": True,

    # Revisit private byte and pointer facts once counted loops are expanded.
    "post_unroll_private_memory_folding": True,

    # Eliminate matching byte encodes and decodes on unobserved local buffers.
    "private_endian_buffers": True,

    # Feed a comparison directly to its sole conditional branch, removing its
    # materialized 0/1 result when safe.
    "comparison_branch_fusion": True,

    # Collapse (comparison == 0) / (comparison != 0) branches back to the
    # original comparison predicate.
    "comparison_zero_test_fusion": True,

    # Materialize 0/1 directly when both arms only choose a boolean value.
    "materialize_boolean_diamonds": True,

    # Use signed branches to test the high bit of a machine word.
    "sign_bit_branch_fusion": True,

    # Combine matching unsigned remainder and quotient operations into one
    # __dyn_udivmod_pair call. The alias-aware policy below only affects how
    # far this enabled matcher may search.
    "paired_divmod": True,

    # Use the divisor sign-bit guard to bound both parallel shift recurrences.
    "unsigned_divisor_shift_guard": True,

    # For remainder-only calls, use the divisor itself to track the shifts.
    "unsigned_remainder_only_runtime": True,

    # Peel memset up to alignment, then use full-word stores for the middle.
    "aligned_word_memset": True,

    # Allow paired_divmod to cross stores proven to target distinct local
    # objects. False makes every intervening store stop the matcher.
    "alias_aware_divmod_pairing": True,

    # Reuse dominated repeated multiply/divide/remainder expressions.
    "expensive_expression_cse": True,

    # Delete unused pure SSA definitions.
    "dead_value_elimination": True,

    # Prune unreachable blocks, fold redundant branches/jumps, merge eligible
    # blocks, repair phis, and remove unused labels.
    "cfg_simplification": True,

    # Represent read-only scalar parameters as incoming SSA values rather than
    # repeated stack/local loads.
    "readonly_parameter_promotion": True,

    # Promote non-escaping writable scalar parameters during SSA construction.
    "writable_parameter_promotion": True,

    # Lower branch-only logical operators directly as short-circuit branches.
    "short_circuit_branch_lowering": True,

    # Coalesce pointer/integer casts that preserve every bit of a word.
    "word_address_cast_coalescing": True,

    # Coalesce integer casts proven to preserve the full register representation.
    "representation_preserving_integer_casts": True,

    # Share a spill slot among compatible values in a copy-related group.
    "spill_slot_coalescing": True,

    # Reuse the producer for a reload directly following a spill.
    "adjacent_spill_forwarding": True,
    "repeated_spill_load_forwarding": True,

    # Exchange a hot spill with an interfering register web used outside loops.
    "hot_spill_exchange": True,

    # Compare degree-first coloring with coloring ordered by loop-weighted uses.
    "loop_weighted_register_allocation": True,

    # Use the saved (or unneeded) link register for spills between calls.
    "link_register_hot_spills": True,

    # Let device operations use allocated register operands directly.
    "direct_device_operands": True,

    # Use allocated registers for comparisons whose Boolean result is consumed.
    "allocated_comparison_operands": True,

    # Materialize a nonzero test using integer ALU operations instead of branches.
    "branchless_nonzero_materialization": True,

    # Extract the nonzero flag when input and output share a register.
    "overlap_safe_nonzero": True,

    # Combine a rematerialized frame address with its constant field offset.
    "folded_frame_addresses": True,

    # Use direct wide stores for small, suitably aligned local zero fills.
    "small_aligned_zeroing": True,

    # Recognize counted local zero fills and use the widest aligned stores.
    "local_zero_fill_idioms": True,

    # Reuse free argument registers for leaf values clear of lowering scratch.
    "leaf_argument_register_reuse": True,

    # Use r7 in spill-free leaves and move their lowering scratch to flags.
    "leaf_scratch_register_reuse": True,

    # Rotate eligible loop backedges after register allocation.
    "loop_backedge_layout": True,

    # Move a loop test to the latch when its initial outcome is known.
    "known_entry_loop_rotation": True,

    # Prove entry comparisons between affine expressions of the same base.
    "affine_loop_entry_tests": True,

    # Share a bottom test between entry and backedges for shift-to-zero loops.
    "shift_countdown_loop_rotation": True,

    # Share the entry and backedge comparison of unsigned memory stride loops.
    "unsigned_stride_loop_rotation": True,

    # Skip a rotated shift loop’s initial test for a bounded positive outer IV.
    "positive_shift_countdown_entry": True,

    # Use SP-relative fixed frames and make the frame-pointer register available.
    "stack_pointer_frames": True,

    # Group small BSS objects ahead of large reservations.
    "small_bss_first": True,

    # Feed ALU comparisons and memory operations from allocated registers.
    "direct_register_operands": True,

    # Use the zero extension already provided by unsigned narrow loads.
    "unsigned_load_zero_extension": True,

    # Fold biased signed-byte and signed-halfword loads to an XOR.
    "signed_load_bias_folding": True,

    # Materialize Boolean results using single-instruction constants.
    "compact_boolean_materialization": True,

    # Extract Boolean comparison results directly from the status word.
    "compare_flag_extraction": True,

    # Resolve word constants with a zero low half using two instructions.
    "short_high_half_constants": True,

    # Elide writes of proven identical values in physical registers.
    "reuse_register_values": True,

    # Load wide constants from a literal pool when an absolute load reaches them.
    "wide_constant_pool": True,

    # Compare inline materializations and shared words after final layout.
    "compare_literal_costs": True,
    # Keep wide immediates and relocated operands in reachable low memory.
    "low_literal_pool": True,

    # Load provably far BSS addresses through the reachable literal pool.
    "wide_bss_address_pool": True,

    # Reuse a frame address in the same register across straight-line code.
    "reuse_frame_address_registers": True,

    # Set up outgoing register arguments as parallel moves where possible.
    "parallel_call_arguments": True,

    # Use a single U16 immediate for a fixed symbolic address where it fits.
    "symbolic_address_relaxation": True,

    # Fold fixed symbol addresses into indexed-address additions.
    "symbolic_add_immediates": True,

    # Load a fixed U16 return address directly into the link register.
    "fixed_return_addresses": True,

    # Use an absolute U16 memory operand for eligible fixed symbols.
    "absolute_symbolic_loads": True,
    "absolute_symbolic_stores": True,

    # Remove jumps to fallthrough and invert eligible conditional jump pairs.
    "branch_fallthrough": True,

    # Bypass unconditional branches when the destination remains reachable.
    "branch_threading": True,

    # Remove dead jump bridges and newly exposed fallthrough after threading.
    "late_branch_cleanup": True,

    # Replace safe call-immediately-followed-by-return forms with tail calls.
    "tail_call_elimination": True,

    # Convert supported single-parameter associative self-recursive reductions
    # (for example factorial) into accumulator loops.
    "self_reduction_loop_lowering": True,

    # Replace eligible unsigned affine sums with word arithmetic.
    "closed_form_affine_reductions": True,

    # Interpret pure direct calls whose arguments are compile-time constants.
    # Nested call towers are supported; recursion and observable effects reject
    # evaluation. The numeric setting immediately below bounds each attempt.
    "bounded_constant_call_evaluation": True,

    # Revisit calls whose arguments became constant during inlining.
    "post_inline_constant_call_evaluation": True,

    # Numeric slider: maximum total SSA instructions interpreted by one constant
    # call attempt, shared by the entire nested call tower. Zero disables every
    # attempt without disabling the pass itself. Must be a non-negative integer.
    "bounded_constant_call_instruction_limit": 1024,

    # Interpret side-effect-free natural loops whose inputs and executed control
    # path are compile-time known. Current fixed limits: 8 iterations and 1,024
    # interpreted SSA instructions; these are not yet configurable sliders.
    "constant_loop_evaluation": True,

    # Fully clone loops with a statically known trip count of at most 4. That
    # current fixed trip limit is not yet a configurable slider.
    "size_aware_repeated_inlining": True,

    # Let tiny straight-line leaf clones use the shared linked-size budget.
    "growth_aware_repeated_leaf_inlining": True,

    # Try inlining a hot helper called with distinct known argument values.
    "hot_constant_argument_inlining": True,

    # Trial small leaves called from loops within the shared linked-size budget.
    "hot_predicate_inlining": True,
    "hot_memory_leaf_inlining": True,
    "unsigned_carry_combining": True,
    "known_trip_full_unrolling": True,

    # Profitability policy for known-trip unrolling: True retains the unrolled
    # module only when its final image is no larger; False permits code growth.
    # This has no effect when known_trip_full_unrolling is False.
    "unroll_no_code_growth": True,

    # Convert direct self-tail calls into parameter phis and a loop backedge.
    "self_tail_loop_lowering": True,

    # Remove functions/globals not transitively reachable from _start.
    "unreachable_symbol_elimination": True,

    # Fold typed loads from closed-world globals proven never to be written.
    "immutable_global_folding": True,

    # Remove startup stack initialization when the final entry path is stack-free.
    "unused_stack_initialization_removal": True,

    # Inline non-recursive functions with one surviving direct call site, plus
    # eligible trivial runtime forwarding wrappers.
    "single_call_inlining": True,

    # Clone small acyclic leaves called twice in one caller.
    "same_caller_leaf_inlining": True,

    # Guard single-call inlining of a loop callee inside a caller loop using
    # caller-live-at-call plus callee peak-live pressure. False disables only
    # this guard, not inlining.
    "loop_pressure_aware_inlining": False,

    # Account for loop bodies that will be inlined through a straight-line helper.
    "transitive_loop_pressure_aware_inlining": True,

    # Numeric slider: maximum combined caller-live-at-call and callee peak-live
    # values accepted by loop_pressure_aware_inlining. Must be positive.
    "inlining_register_budget": 7,
}


_overrides = ContextVar("optimization_overrides", default={})


def enabled(name):
    overrides = _overrides.get()
    return overrides[name] if name in overrides else OPTIMIZATIONS[name]


def checked_setting(name, value):
    if name not in OPTIMIZATIONS:
        raise ValueError(f"unknown optimization {name!r}")
    if name == "growth_frequency_model":
        if value not in ("legacy", "call-depth", "cfg"):
            raise ValueError("growth_frequency_model requires legacy, call-depth or cfg")
        return value
    if name == "growth_order":
        if value not in ("benefit-per-byte", "unroll-first", "inline-first"):
            raise ValueError("growth_order requires benefit-per-byte, unroll-first or inline-first")
        return value
    kind = type(OPTIMIZATIONS[name])
    if kind is bool:
        if isinstance(value, str) and value.lower() in ("true", "false"):
            return value.lower() == "true"
        if type(value) is bool:
            return value
        raise ValueError(f"{name} requires true or false")
    if isinstance(value, str):
        value = kind(value)
    if type(value) not in ((int, float) if kind is float else (int,)):
        raise ValueError(f"{name} requires a {kind.__name__}")
    if name in ("max_growth_bytes", "max_growth_percent") and value == -1:
        return value
    minimum = int(name in ("inlining_register_budget", "loop_depth_weight",
                           "loop_fixed_point_iteration_limit"))
    if value < minimum or (kind is float and not isfinite(value)):
        raise ValueError(f"{name} must be finite and at least {minimum}")
    return value


@contextmanager
def optimization_settings(settings):
    """Nest overrides without changing defaults or other compilations."""
    values = {name: checked_setting(name, value) for name, value in settings.items()}
    token = _overrides.set({**_overrides.get(), **values})
    try:
        yield
    finally:
        _overrides.reset(token)
