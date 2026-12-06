"""Language/frontend-independent pipeline orchestration and public C shortcut."""

from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy, deepcopy
from dataclasses import dataclass, field, replace
from functools import cache
from itertools import chain
from json import dumps as json_dumps
import sys
from time import perf_counter_ns
from .frontends.c import CFrontend
from .frontends.protocol import SourceFrontend
from .middle.lowering import lower_intrinsics
from .middle.ir import BasicBlock, Instruction
from .middle.ssa import (
    construct,
    destruct,
    verify,
    sparse_conditional_constant_propagation,
    hoist_loop_invariants,
    remove_dead_values,
    inline_single_call_functions,
    simplify_control_flow,
    reduce_induction_strength,
    reduce_scaled_induction_strength,
    convert_pointer_limit_loops,
    eliminate_redundant_loop_memory,
    eliminate_redundant_straight_line_memory,
    propagate_global_copies,
    simplify_algebra,
    fuse_comparison_branches,
    fuse_comparison_zero_tests,
    pair_unsigned_divmod,
    eliminate_common_expressions,
    evaluate_constant_calls,
    evaluate_constant_loops,
    unroll_known_trip_loops,
    reduce_strength,
    identify_direct_calls,
    promote_readonly_parameters,
    eliminate_tail_calls,
    lower_self_reductions_to_loops,
    lower_self_tail_calls_to_loops,
    remove_unreachable_symbols,
    fold_immutable_global_loads,
    remove_unused_stack_initialization,
)
from .middle.ssa.allocate import reuse_interference_graphs
from .middle.ssa.loop_scalars import forward_loop_scalars
from .middle.ssa.sink import sink_conditional_loads
from .middle.ssa.predicate_edges import thread_predicate_edges
from .middle.ssa.optimizations import optimization_settings
from .middle.ssa.reductions import fold_affine_reductions
from .middle.ssa.private_endian import normalize_private_endian_buffers
from .middle.ssa.unroll import partially_unroll, unroll_one_loop
from .middle.ssa.strength import expand_sparse_constant_products
from .middle.ssa.induction_planner import carry_constant_products, plan_inductions
from .middle.ssa.invariant_choice import hoist_invariant_affine_choices
from .middle.analysis.profitability import live_pressure_by_block
from .middle.analysis.memory import DIRECT, UNKNOWN, MemoryLocations, summarize_effects
from .middle.analysis.frequency import ExecutionFrequency, call_depth_counts
from .middle.analysis.growth import (
    disjoint_inline_choices, inline_pricing_roots, pack_growth, pricing_fragment, shortlist_affine_factors,
)
from .middle.analysis.cfg import build_cfg
from .middle.analysis.dominance import build_dominator_tree, find_natural_loops
from .middle.ssa.partial_inline import guard_inline_candidates, inline_growth_choices
from .middle.ssa.inline import (
    InlineSites, forwarding_inline_candidates, hot_leaf_inline_candidates, inline_selected_functions, repeated_leaf_inline_saving,
    select_hot_constant_argument_helper,
    select_repeated_inline_candidates,
)
from .middle.ssa.fuse_branches import fuse_sign_bit_branches, materialize_boolean_diamonds
from .middle.ssa.induction import convert_descending_index_loops, merge_equal_inductions, scale_bounded_inductions
from .middle.ssa.algebra import combine_unsigned_carries, fold_signed_load_bias, simplify_narrow_store_operands
from .middle.ssa.loop_memory import (
    fold_private_aggregate_fields, forward_available_loads, promote_single_store_locals,
)
from .middle.ssa.loop_fill import recognize_local_zero_fills
from .middle.ssa.value_numbering import share_affine_address_bases, share_affine_address_expressions
from .targets.symphony.function_layout import order_functions
from .targets.symphony.memory_cost import compare_memory_costs
from .targets.symphony import generate, Target
from .targets.symphony.backend import reuse_function_fragments
from .targets.symphony.assembler import ConditionalBranchRangeError, reuse_link_layouts
from .targets.symphony.config import ImageCapacityError
from .targets.symphony.legalize import legalize_runtime_arithmetic
from .middle.ssa.optimizations import enabled as optimization_enabled


_function_stage_cache = ContextVar("function_stage_cache", default=None)


@contextmanager
def _reuse_function_stages():
    token = _function_stage_cache.set({} if optimization_enabled("reuse_function_ir") else None)
    try:
        yield
    finally:
        _function_stage_cache.reset(token)


def _copy_module_ir(module):
    if _function_stage_cache.get() is None or not optimization_enabled("share_ir_snapshot_types"):
        return deepcopy(module)
    # Frontend type construction has finished. Keeping these descriptors
    # shared preserves nominal record identity across speculative IR copies.
    # Blocks, instructions, symbols and global data still belong to each copy.
    types = {id(g.symbol.type): g.symbol.type for g in module.globals}
    for function in module.functions:
        for symbol in chain(function.params, function.locals):
            types[id(symbol.type)] = symbol.type
        for block in function.blocks:
            for instruction in block.instructions:
                types[id(instruction.type)] = instruction.type
    return deepcopy(module, types)


def _function_stage_state(function):
    # Instruction operands, types and existing symbol descriptors are read-only.
    return function.values, tuple(
        (block.label, tuple(block.successors), tuple(block.predecessors),
         tuple((item.op, item.dst, item.args, item.type, item.extra)
               for item in block.instructions))
        for block in function.blocks
    )


def _run_function_stage(stage, function, *, reuse=True):
    """Reuse function-local work. Module-dependent passes run outside this cache."""
    cache = _function_stage_cache.get() if reuse else None
    if cache is None:
        return stage(function)
    key = stage, function.name
    entries = cache.get(key, ())
    before = _function_stage_state(function)
    symbols = tuple(function.params), tuple(function.locals)
    for saved_symbols, saved_input, output, result in entries:
        if symbols == saved_symbols and before == saved_input:
            if output is not None:
                _restore_function_state(function, output)
            return result
    result = stage(function)
    # Block checkpoints cannot reproduce a new stack slot (e.g. divmod).
    # Re-run the stage for that input instead of caching incomplete state.
    if symbols != (tuple(function.params), tuple(function.locals)):
        return result
    if len(entries) < 4 and (entries or len(cache) < 4096):
        after = _function_stage_state(function)
        cache.setdefault(key, []).append((symbols, before, None if after == before else after, result))
    return result


def _restore_function_state(function, state):
    function.values, blocks = state
    function.blocks = [
        BasicBlock(label, [Instruction(*item) for item in instructions],
                   list(successors), list(predecessors))
        for label, successors, predecessors, instructions in blocks
    ]


def _memory_dependencies(function, sizes, effects):
    if effects is None:
        return None
    symbols = set()
    callees = set()
    for block in function.blocks:
        for item in block.instructions:
            if item.op == "global_addr":
                symbols.add(item.extra)
            elif item.op in DIRECT:
                callees.add(item.extra)
    # The memory forwarding pass queries writes and observable effects only.
    dependencies = []
    for name in sorted(callees):
        effect = effects.get(name, UNKNOWN)
        if effect.observable:
            dependencies.append((name, True, None))
        else:
            dependencies.append((name, False, effect.writes))
    return tuple((name, sizes.get(name)) for name in sorted(symbols)), tuple(dependencies)


def _fork_function_variant(module, stage):
    """Assemble a trial from optimized function checkpoints on demand."""
    cache = _function_stage_cache.get()
    saved = []
    changed = False
    for function in module.functions:
        before = _function_stage_state(function)
        symbols = tuple(function.params), tuple(function.locals)
        key = _fork_function_variant, stage, function.name
        entries = cache.get(key, ())
        for old_symbols, old_input, after, applied in entries:
            if old_symbols == symbols and old_input == before:
                break
        else:
            variant = copy(function)
            _restore_function_state(variant, before)
            applied = stage(variant)
            after = _function_stage_state(variant)
            if len(entries) < 4 and (entries or len(cache) < 4096):
                cache.setdefault(key, []).append((symbols, before, after, applied))
        saved.append((function, after))
        changed |= bool(applied)
    if not changed:
        return None

    # Clone module metadata and globals once, after finding a viable trial.
    # Function states already contain the result of that stage.
    wrapper = copy(module)
    wrapper.functions = []
    variant = _copy_module_ir(wrapper)
    for function, state in saved:
        lowered = copy(function)
        lowered.params = list(function.params)
        lowered.locals = list(function.locals)
        _restore_function_state(lowered, state)
        variant.functions.append(lowered)
    return variant


def _incremental_final_lowering():
    return (optimization_enabled("incremental_final_lowering")
            and optimization_enabled("share_ir_snapshot_types")
            and _function_stage_cache.get() is not None)


def _optional_optimization(name, function):
    """Gate one optional pass through the centralized default-on registry."""
    def run(*args, **kwargs):
        return function(*args, **kwargs) if optimization_enabled(name) else False
    return run


sparse_conditional_constant_propagation = _optional_optimization(
    "sccp", sparse_conditional_constant_propagation
)
propagate_global_copies = _optional_optimization(
    "global_copy_propagation", propagate_global_copies
)
identify_direct_calls = _optional_optimization(
    "direct_call_identification", identify_direct_calls
)
simplify_algebra = _optional_optimization(
    "algebraic_simplification", simplify_algebra
)
reduce_strength = _optional_optimization("strength_reduction", reduce_strength)
hoist_loop_invariants = _optional_optimization(
    "loop_invariant_hoisting", hoist_loop_invariants
)
reduce_induction_strength = _optional_optimization(
    "induction_strength_reduction", reduce_induction_strength
)
reduce_scaled_induction_strength = _optional_optimization(
    "scaled_induction_strength_reduction", reduce_scaled_induction_strength
)
convert_pointer_limit_loops = _optional_optimization(
    "pointer_limit_loops", convert_pointer_limit_loops
)
eliminate_redundant_loop_memory = _optional_optimization(
    "redundant_loop_memory_elimination", eliminate_redundant_loop_memory
)
eliminate_redundant_straight_line_memory = _optional_optimization(
    "straight_line_memory_forwarding", eliminate_redundant_straight_line_memory
)
fuse_comparison_branches = _optional_optimization(
    "comparison_branch_fusion", fuse_comparison_branches
)
fuse_comparison_zero_tests = _optional_optimization(
    "comparison_zero_test_fusion", fuse_comparison_zero_tests
)
pair_unsigned_divmod = _optional_optimization("paired_divmod", pair_unsigned_divmod)
eliminate_common_expressions = _optional_optimization(
    "expensive_expression_cse", eliminate_common_expressions
)
remove_dead_values = _optional_optimization("dead_value_elimination", remove_dead_values)
simplify_control_flow = _optional_optimization("cfg_simplification", simplify_control_flow)
promote_readonly_parameters = _optional_optimization(
    "readonly_parameter_promotion", promote_readonly_parameters
)
eliminate_tail_calls = _optional_optimization(
    "tail_call_elimination", eliminate_tail_calls
)
lower_self_reductions_to_loops = _optional_optimization(
    "self_reduction_loop_lowering", lower_self_reductions_to_loops
)
evaluate_constant_calls = _optional_optimization(
    "bounded_constant_call_evaluation", evaluate_constant_calls
)
evaluate_constant_loops = _optional_optimization(
    "constant_loop_evaluation", evaluate_constant_loops
)
unroll_known_trip_loops = _optional_optimization(
    "known_trip_full_unrolling", unroll_known_trip_loops
)
lower_self_tail_calls_to_loops = _optional_optimization(
    "self_tail_loop_lowering", lower_self_tail_calls_to_loops
)
remove_unreachable_symbols = _optional_optimization(
    "unreachable_symbol_elimination", remove_unreachable_symbols
)
fold_immutable_global_loads = _optional_optimization(
    "immutable_global_folding", fold_immutable_global_loads
)
remove_unused_stack_initialization = _optional_optimization(
    "unused_stack_initialization_removal", remove_unused_stack_initialization
)
inline_single_call_functions = _optional_optimization(
    "single_call_inlining", inline_single_call_functions
)


def _site_frequency(ir):
    if optimization_enabled("growth_frequency_model") != "cfg":
        return None

    @cache
    def model():
        return ExecutionFrequency(ir, depth_weight=optimization_enabled("loop_depth_weight"))

    return lambda caller, label: model().block(caller.name, label)


def _licm_pressure_budget():
    return (
        optimization_enabled("loop_register_budget")
        if optimization_enabled("pressure_aware_licm")
        else None
    )


def _optimize_loops_to_fixed_point(function):
    """Repeat mutually enabling scalar and loop simplifications."""
    if not optimization_enabled("loop_optimization_fixed_point"):
        return False
    changed_any = False
    iteration_limit = optimization_enabled("loop_fixed_point_iteration_limit")
    for _iteration in range(iteration_limit):
        changed = False
        # Scalar cleanup first exposes canonical loop bounds and recurrences.
        changed |= sparse_conditional_constant_propagation(function)
        changed |= propagate_global_copies(function)
        changed |= simplify_algebra(function)
        changed |= remove_dead_values(function)
        changed |= simplify_control_flow(function)
        # Loop transforms can in turn expose constants, dead phis, and CFG.
        changed |= hoist_loop_invariants(
            function,
            pressure_budget=_licm_pressure_budget(),
        )
        changed |= reduce_induction_strength(function)
        changed |= reduce_scaled_induction_strength(function)
        changed |= convert_pointer_limit_loops(function)
        changed |= eliminate_redundant_loop_memory(function)
        changed |= remove_dead_values(function)
        changed |= simplify_control_flow(function)
        verify(function)
        changed_any |= changed
        if not changed:
            return changed_any
    raise RuntimeError(
        "loop optimization fixed point did not converge within "
        f"{iteration_limit} iterations"
    )


@dataclass
class Compilation:
    parsed: object
    typed: object
    ir: object
    image: object


class Compiler:
    def __init__(self, frontend: SourceFrontend, target=None, *, optimizations=None):
        self.optimizations = dict(optimizations or {})
        self.frontend = frontend
        self.target = target or Target()

    def compile(self, source: str, filename: str = "<input>") -> Compilation:
        with optimization_settings(self.optimizations):
            return self.finish(self.frontend.lower(source, filename))

    def compile_project(self, sources) -> Compilation:
        if not hasattr(self.frontend, "lower_project"):
            raise TypeError("this frontend does not support multiple translation units")
        with optimization_settings(self.optimizations):
            return self.finish(self.frontend.lower_project(sources))

    def finish(self, frontend) -> Compilation:
        with (optimization_settings(self.optimizations), reuse_function_fragments(),
              reuse_link_layouts(), _reuse_function_stages(), reuse_interference_graphs()):
            result = self._optimize(frontend)
            if (optimization_enabled("short_address_function_layout") and not self.target.pic
                    and self.target.load_address < 0x10000
                    and any(result.image.symbols[fn.name] >= 0x10000 for fn in result.ir.functions)):
                trial = _copy_module_ir(result.ir)
                trial.functions = order_functions(trial.functions)
                try:
                    image = generate(trial, self.target)
                except (ConditionalBranchRangeError, ImageCapacityError):
                    return result
                if len(image.binary) < len(result.image.binary):
                    result.ir, result.image = trial, image
            return result

    def _optimize(self, frontend):
        ir = frontend.ir
        for function in ir.functions:
            # Required legalization, not optimization: these intrinsics have
            # no C body, only a target-instruction lowering.
            lower_intrinsics(function, memory_safety=self.target.checks_heap_growth)
            construct(function)
            verify(function)
            sparse_conditional_constant_propagation(function)
            verify(function)
            propagate_global_copies(function)
            verify(function)
            identify_direct_calls(function)
            verify(function)
            simplify_algebra(function)
            verify(function)
            propagate_global_copies(function)
            verify(function)
            eliminate_common_expressions(function)
            verify(function)
            propagate_global_copies(function)
            verify(function)
        plans = []
        if (optimization_enabled("partial_trip_unrolling")
                or optimization_enabled("early_trip_unrolling")
                and optimization_enabled("known_trip_full_unrolling")):
            plans = _early_loop_plans(ir)
        # The immutable reference is the normal pipeline, including its late
        # no-growth unroller. Never compound percentage allowances between trials.
        best, inline_trial, specialization = self._lower(
            frontend, _copy_module_ir(ir) if plans else ir, reuse_early=bool(plans)
        )
        baseline_size = len(best.image.binary)
        growth_limit = _growth_limit(baseline_size)
        return self._schedule_growth(frontend, ir, plans, best, inline_trial, specialization,
                                     baseline_size, growth_limit)

    def _try_growth_portfolio(self, frontend, ir, plans, best, repeated, specialization, baseline, limit):
        """Try compatible alternatives together. Mixed and exposed choices use the scheduler."""
        batching = optimization_enabled("growth_batch_trials")
        pricing = optimization_enabled("growth_local_pricing")
        if repeated or not (batching or pricing):
            return None
        offers = specialization[1] if specialization else ()
        if bool(plans) == bool(offers) or len(plans or offers) < 2:
            return None
        if len({p.loop_key for p in plans}) != len(plans):
            return None
        if offers and not disjoint_inline_choices(name for name, _ in offers):
            return None
        gains = [p.benefit for p in plans] if plans else [gain for _, gain in offers]

        def link(indices):
            if not indices:
                return best
            if plans:
                trial = _copy_module_ir(ir)
                if not _apply_loop_plans(trial, [plans[i] for i in sorted(indices)]):
                    return None
                result, alternate, new_offers = self._lower(frontend, trial)
                if alternate or new_offers:
                    return None
            else:
                original = specialization[0]
                names = [offers[i][0] for i in sorted(indices)]
                trial = _copy_module_ir(original)
                inline_growth_choices(trial, names)
                if any(_exposed_loop_plans(original, trial, name) for name in names):
                    return None
                inline_single_call_functions(trial)
                result, alternate = self._lower_after_inlining(frontend, trial)
                if alternate:
                    return None
            return result

        def emit(indices):
            candidate = link(indices)
            gain = sum(gains[i] for i in indices)
            if candidate is None or not _fits_growth_budget(best, candidate, baseline, limit, gain):
                return None
            if len(indices) == 1 or optimization_enabled("growth_group_tradeoff"):
                return candidate
            # Check steps of a feasible sequence. Even an empty preceding
            # image bounds the marginal cost of adding a certified member.
            rate = optimization_enabled("min_savings_per_byte")
            ceiling = baseline + limit if limit is not None else float("inf")
            certified = [i for i in indices if rate == 0 or gains[i] >= ceiling * rate]
            uncertain = [i for i in indices if i not in certified]
            if uncertain:
                previous = link(certified)
                if previous is None or (limit is not None and len(previous.image.binary) > ceiling):
                    return None
                prefix = certified.copy()
                for i in uncertain:
                    prefix.append(i)
                    trial = candidate if i == uncertain[-1] else link(prefix)
                    if trial is None or not _fits_growth_budget(previous, trial, baseline, limit, gains[i]):
                        return None
                    previous = trial
            return candidate

        indices = list(range(len(gains)))
        try:
            try_all = batching and (not plans or not pricing or limit is None or
                                    4 * sum(p.extra_ir for p in plans) <= limit)
            if try_all:
                result = emit(indices)
                if result is not None:
                    return result
            if not pricing or limit is None or len(indices) > 32:
                return None
            prices = []
            baselines = {}
            for i in indices:
                plan = plans[i] if plans else None
                helper = None if plans else offers[i][0]
                source = ir if plans else specialization[0]
                price = self._local_growth_price(frontend, source, plan, helper, baselines)
                if price is None:
                    return None
                prices.append(price)
            chosen = pack_growth(prices, gains, limit)
            if chosen and not (try_all and chosen == indices):
                return emit(chosen)
        except (ConditionalBranchRangeError, ImageCapacityError):
            pass
        return None

    def _local_growth_price(self, frontend, module, plan, helper, baselines):
        roots = {plan.function} if plan else inline_pricing_roots(module, helper)
        fragment = pricing_fragment(module, roots)
        if fragment is None:
            return None
        lower = self._lower if plan else self._lower_after_inlining
        key = frozenset(roots)
        if key not in baselines:
            before = _copy_module_ir(fragment)
            if not plan:
                inline_single_call_functions(before)
            baselines[key] = len(lower(frontend, before)[0].image.binary)
        after = _copy_module_ir(fragment)
        if plan:
            if not _apply_loop_plans(after, [plan]):
                return None
        else:
            inline_growth_choices(after, [helper])
            if _exposed_loop_plans(fragment, after, helper):
                return None
            inline_single_call_functions(after)
        return len(lower(frontend, after)[0].image.binary) - baselines[key]

    def _schedule_growth(self, frontend, ir, plans, best, repeated, specialization, baseline, limit):
        # Each family yields its next feasible alternative from the same linked
        # image. Rebuild the surviving alternative after a choice changes the IR.
        policy = optimization_enabled("growth_order")
        bounded = optimization_enabled("bounded_growth_search")
        affine_groups = []
        if policy == "benefit-per-byte" and bounded:
            if (optimization_enabled("affine_factor_pricing") and optimization_enabled("growth_batch_trials")
                    and optimization_enabled("growth_group_tradeoff") and any(p.factor > 2 for p in plans)):
                affine_groups = shortlist_affine_factors(plans, best, limit)
                large = {p.loop_key for p in plans if p.factor > 2}
                plans = [p for p in plans if p.loop_key not in large]
            if not affine_groups:
                portfolio = self._try_growth_portfolio(frontend, ir, plans, best, repeated,
                                                       specialization, baseline, limit)
                if portfolio is not None:
                    return portfolio
        groups = affine_groups + [(p,) for p in plans]
        selected_loops = []
        selected_helpers = []
        post_inline_loops = []
        exposed_plans = []
        use_repeated = False
        loop_start = inline_start = 0
        extra_trial_available = True
        probing = False

        def can_lower():
            nonlocal extra_trial_available
            if not probing:
                return True
            if not extra_trial_available:
                return False
            extra_trial_available = False
            return True

        def emit_helpers(snapshot, names, post_loops):
            trial = _copy_module_ir(snapshot)
            inline_growth_choices(trial, names)
            if not _apply_loop_plans(trial, post_loops):
                return None
            inline_single_call_functions(trial)
            return self._lower_after_inlining(frontend, trial)

        # Inlining can win the first round, then compete with the same early
        # loop plan again. Its pre-inlining snapshot depends only on the
        # ordered loop transforms from ir. emit_helpers always copies it.
        last_loop_plan = last_specialization = None

        def loop_choices():
            nonlocal last_loop_plan, last_specialization
            priced = set()
            for index in range(loop_start, len(groups)):
                group = groups[index]
                if any(p.loop_key in priced for p in group):
                    continue
                if any(p.loop_key == chosen.loop_key for p in group for chosen in selected_loops):
                    continue
                early = (*selected_loops, *group)
                try:
                    if selected_helpers and early == last_loop_plan:
                        if not can_lower():
                            return
                        offers = last_specialization
                    else:
                        trial = _copy_module_ir(ir)
                        if not _apply_loop_plans(trial, early):
                            continue
                        if not can_lower():
                            return
                        candidate, alternative, offers = self._lower(frontend, trial, reuse_early=True)
                        last_loop_plan, last_specialization = early, offers
                    if selected_helpers:
                        if not offers or not set(selected_helpers) <= {n for n, _ in offers[1]}:
                            continue
                        emitted = emit_helpers(offers[0], selected_helpers, post_inline_loops)
                        if emitted is None:
                            continue
                        candidate, alternative = emitted
                    if use_repeated:
                        if alternative is None:
                            continue
                        candidate = alternative[0]
                except (ConditionalBranchRangeError, ImageCapacityError):
                    continue
                gain = sum(p.benefit for p in group)
                if _fits_growth_budget(best, candidate, baseline, limit, gain):
                    if index < len(affine_groups):
                        priced.update(p.loop_key for p in group)
                    yield _GrowthChoice(candidate, gain, index, plan=group[0],
                                        repeated=alternative, specialization=offers)

            for plan in exposed_plans:
                if any(plan.loop_key == chosen.loop_key for chosen in post_inline_loops):
                    continue
                try:
                    if not can_lower():
                        return
                    emitted = emit_helpers(specialization[0], selected_helpers,
                                           [*post_inline_loops, plan])
                except (ConditionalBranchRangeError, ImageCapacityError):
                    continue
                if emitted is None:
                    continue
                candidate, alternative = emitted
                candidate = _select_inline_trial(candidate, alternative, baseline, limit)
                if _fits_growth_budget(best, candidate, baseline, limit, plan.benefit):
                    yield _GrowthChoice(candidate, plan.benefit, 0, post_plan=plan,
                                        use_repeated=bool(alternative and candidate is alternative[0]))

        def inline_choices():
            if not use_repeated and inline_start == 0 and repeated:
                candidate, benefit = repeated
                if _fits_growth_budget(best, candidate, baseline, limit, benefit):
                    yield _GrowthChoice(candidate, benefit, 0, use_repeated=True)
            if not specialization:
                return
            snapshot, offers = specialization
            for index, (name, benefit) in enumerate(offers, 1):
                if index < inline_start or name in selected_helpers:
                    continue
                names = [*selected_helpers, name]
                trial = _copy_module_ir(snapshot)
                inline_growth_choices(trial, names)
                if not _apply_loop_plans(trial, post_inline_loops):
                    continue
                # The original unroller excludes calls. A newly call-free loop
                # can be viable even if inlining by itself exceeds the cap.
                opportunities = _exposed_loop_plans(snapshot, trial, name)
                options = []
                standalone = None
                for plan, call_saving in [(None, 0), *opportunities]:
                    variant = _copy_module_ir(trial) if opportunities else trial
                    if plan and not _apply_loop_plans(variant, [plan]):
                        continue
                    inline_single_call_functions(variant)
                    try:
                        if not can_lower():
                            break
                        candidate, alternative = self._lower_after_inlining(frontend, variant)
                    except (ConditionalBranchRangeError, ImageCapacityError):
                        continue
                    candidate = _select_inline_trial(candidate, alternative, baseline, limit)
                    if plan is None:
                        standalone = candidate.image.binary
                    elif candidate.image.binary == standalone:
                        continue
                    saving = max(benefit, call_saving) + (plan.benefit if plan else 0)
                    if _fits_growth_budget(best, candidate, baseline, limit, saving):
                        options.append(_GrowthChoice(candidate, saving, index, helper=name,
                                                     post_plan=plan, exposed=tuple(p for p, _ in opportunities),
                                                     use_repeated=bool(alternative and candidate is alternative[0])))
                if options:
                    yield max(options, key=lambda c: c.priority(best))

        while True:
            probing = False
            competing = False
            if policy == "unroll-first":
                choice = next(loop_choices(), None) or next(inline_choices(), None)
            elif policy == "inline-first":
                choice = next(inline_choices(), None) or next(loop_choices(), None)
            else:
                loops, helpers = loop_choices(), inline_choices()
                loop, helper = next(loops, None), next(helpers, None)
                competing = bool(not bounded or (loop is not None and helper is not None))
                if competing:
                    remaining = None if limit is None else baseline + limit - len(best.image.binary)
                    choice = _choose_growth(chain((c for c in (loop, helper) if c is not None), loops, helpers),
                                            best, remaining)
                else:
                    choice = loop or helper
                    if choice is not None and extra_trial_available:
                        probing = True
                        extra = next(loops if loop is not None else helpers, None)
                        if (extra is not None and extra.benefit >= choice.benefit
                                and len(extra.candidate.image.binary) <= len(choice.candidate.image.binary)):
                            choice = extra
                            competing = True
                        probing = False
            if choice is None:
                return best
            best = choice.candidate
            if choice.plan is not None:
                selected_loops.extend(groups[choice.index])
                loop_start = 0 if competing else choice.index + 1
                repeated, specialization = choice.repeated, choice.specialization
                inline_start = 0
            elif choice.post_plan and not choice.helper:
                post_inline_loops.append(choice.post_plan)
                use_repeated = choice.use_repeated
            else:
                inline_start = 0 if competing else choice.index + 1
                use_repeated = choice.use_repeated
                if choice.helper:
                    repeated = None
                    selected_helpers.append(choice.helper)
                    exposed_plans.extend(p for p in choice.exposed if p not in exposed_plans)
                if choice.post_plan:
                    post_inline_loops.append(choice.post_plan)

    def _lower(self, frontend, ir, *, reuse_early=False):
        for function in ir.functions:
            _run_function_stage(_prepare_scalar_function, function, reuse=reuse_early)
        # Make immutable pointer initializers visible before region evaluation,
        # allowing constant loops over closed-world global arrays to collapse.
        fold_immutable_global_loads(ir)
        if evaluate_constant_loops(ir):
            for function in ir.functions:
                sparse_conditional_constant_propagation(function)
                verify(function)
                propagate_global_copies(function)
                verify(function)
                remove_dead_values(function)
                verify(function)
                simplify_control_flow(function)
                verify(function)
        # Evaluate small pure calls while arithmetic is still represented as
        # scalar SSA; legalization below would otherwise turn it into runtime
        # calls that deliberately stop the evaluator.
        if evaluate_constant_calls(
            ir,
            instruction_limit=optimization_enabled(
                "bounded_constant_call_instruction_limit"
            ),
        ):
            for function in ir.functions:
                sparse_conditional_constant_propagation(function)
                verify(function)
                remove_dead_values(function)
                verify(function)
                simplify_control_flow(function)
                verify(function)
        reduced = None
        if optimization_enabled("closed_form_affine_reductions"):
            candidate = _copy_module_ir(ir)
            changed = False
            for function in candidate.functions:
                if fold_affine_reductions(function):
                    _clean_loop_form(function)
                    reduce_strength(function)
                    verify(function)
                    changed = True
            if changed:
                reduced = candidate
        original = self._lower_scalar_tail(frontend, ir, reuse_early=reuse_early)
        if reduced is not None:
            try:
                trial = self._lower_scalar_tail(frontend, reduced, reuse_early=reuse_early)
            except (ConditionalBranchRangeError, ImageCapacityError):
                return original
            if len(trial[0].image.binary) <= len(original[0].image.binary):
                return trial
        return original

    def _lower_scalar_tail(self, frontend, ir, *, reuse_early=False):
        # Make surviving runtime arithmetic ordinary call edges after scalar
        # folding but before call-graph optimization, so wrapper helpers can
        # participate in inlining and reachability.
        legalize_runtime_arithmetic(ir)
        # Form and lower self tails before selecting inline candidates.  Once
        # a self call is a backedge it no longer disqualifies an otherwise
        # single-caller function from being inlined into that caller.
        for function in ir.functions:
            _run_function_stage(_prepare_call_graph_function, function, reuse=reuse_early)
        # Candidate selection must see the live call graph.  In particular,
        # arithmetic forwarding wrappers can have dead runtime-only callers;
        # counting those stale edges would incorrectly prevent their sole
        # reachable call site from being inlined.
        remove_unreachable_symbols(ir)
        frequency = _site_frequency(ir)
        helper = (
            select_hot_constant_argument_helper(ir, frequency=frequency)
            if optimization_enabled("hot_constant_argument_inlining") else None
        )
        offers = [helper] if helper else []
        if optimization_enabled("hot_predicate_inlining") or optimization_enabled("hot_memory_leaf_inlining"):
            offers.extend(offer for offer in hot_leaf_inline_candidates(ir, frequency=frequency) if offer not in offers)
        if optimization_enabled("guard_partial_inlining"):
            offers.extend(guard_inline_candidates(ir, frequency=frequency))
        if optimization_enabled("forwarding_inline_trial_limit"):
            offers.extend(forwarding_inline_candidates(ir, frequency=frequency))
        specialization = (_copy_module_ir(ir), offers) if offers else None
        inline_single_call_functions(ir)
        best, inline_trial = self._lower_after_inlining(frontend, ir)
        return best, inline_trial, specialization

    def _lower_after_inlining(self, frontend, ir):
        for function in ir.functions:
            _run_function_stage(_prepare_post_inline_function, function)
        while fold_immutable_global_loads(ir):
            for function in ir.functions:
                sparse_conditional_constant_propagation(function)
                verify(function)
                remove_dead_values(function)
                verify(function)
                simplify_control_flow(function)
                verify(function)
        for function in ir.functions:
            _run_function_stage(_clean_post_inline_function, function)
        if optimization_enabled("post_inline_constant_call_evaluation"):
            while evaluate_constant_calls(
                ir,
                instruction_limit=optimization_enabled(
                    "bounded_constant_call_instruction_limit"
                ),
            ):
                for function in ir.functions:
                    sparse_conditional_constant_propagation(function)
                    remove_dead_values(function)
                    simplify_control_flow(function)
                    verify(function)
        candidate = None
        if optimization_enabled("alias_aware_loop_memory"):
            trial = _copy_module_ir(ir)
            self._optimize_available_memory(trial, summarize_effects(trial))
        else:
            trial = None
        self._optimize_available_memory(ir)
        if trial is not None and any(
            old.instructions != new.instructions
            for old, new in zip(ir.functions, trial.functions)
        ):
            candidate = trial
        shadow = None
        if candidate is not None:
            observe = optimization_enabled("memory_variant_shadow")
            select = optimization_enabled("memory_variant_estimated_selection")
            if observe or select:
                start = perf_counter_ns()
                pairs = [(old, new) for old, new in zip(ir.functions, candidate.functions, strict=True)
                         if old.instructions != new.instructions]
                estimate = compare_memory_costs(pairs, self.target)
                if observe:
                    shadow = estimate
                    shadow["estimate_ns"] = perf_counter_ns() - start
                elif estimate["predicted_size"] == "ordinary":
                    candidate = None
                else:
                    try:
                        return self._finish_after_memory(frontend, candidate)
                    except (ConditionalBranchRangeError, ImageCapacityError):
                        candidate = None
        start = perf_counter_ns() if shadow is not None else None
        best, inline_trial = self._finish_after_memory(frontend, ir)
        if shadow is not None:
            shadow["ordinary_bytes"] = len(best.image.binary)
            shadow["ordinary_compile_ns"] = perf_counter_ns() - start
            start = perf_counter_ns()
        if candidate is not None:
            try:
                trial, inlined = self._finish_after_memory(frontend, candidate)
            except (ConditionalBranchRangeError, ImageCapacityError) as error:
                if shadow is not None:
                    shadow.update(exact="ordinary", alias_error=type(error).__name__,
                                  alias_compile_ns=perf_counter_ns() - start)
                    print(json_dumps({"memory_variant_shadow": shadow}), file=sys.stderr)
                return best, inline_trial
            choose_alias = len(trial.image.binary) <= len(best.image.binary)
            if shadow is not None:
                shadow.update(exact="alias" if choose_alias else "ordinary",
                              alias_bytes=len(trial.image.binary),
                              alias_compile_ns=perf_counter_ns() - start)
                print(json_dumps({"memory_variant_shadow": shadow}), file=sys.stderr)
            if choose_alias:
                return trial, inlined
        return best, inline_trial

    def _optimize_available_memory(self, ir, effects=None):
        for function in ir.functions:
            memory = (MemoryLocations(function, ir.globals), effects) if effects is not None else None
            if memory is not None and hoist_loop_invariants(
                function, pressure_budget=_licm_pressure_budget(), memory=memory
            ):
                verify(function)
            if not optimization_enabled("cross_block_load_forwarding"):
                continue
            if forward_available_loads(function):
                propagate_global_copies(function)
                remove_dead_values(function)
                verify(function)
            if memory is not None:
                # A forwarded value can stay live longer than either load
                # did separately. Prefer the original loads when that would
                # raise pressure anywhere in the function.
                snapshot = [list(block.instructions) for block in function.blocks]
                pressure = live_pressure_by_block(function)
                locations = MemoryLocations(function, ir.globals)
                if forward_available_loads(function, memory=(locations, effects)):
                    propagate_global_copies(function)
                    remove_dead_values(function)
                    if any(peak > pressure[label]
                           for label, peak in live_pressure_by_block(function).items()):
                        for block, items in zip(function.blocks, snapshot):
                            block.instructions = items
                    verify(function)

    def _finish_after_memory(self, frontend, ir):
        for function in ir.functions:
            _run_function_stage(_optimize_late_scalars, function)
        remove_unreachable_symbols(ir)

        normalized = None
        if optimization_enabled("private_endian_buffers"):
            candidate, changed = normalize_private_endian_buffers(ir)
            if changed:
                for function in changed:
                    _clean_loop_form(function)
                remove_unreachable_symbols(candidate)
                normalized = candidate

        names = (
            select_repeated_inline_candidates(ir)
            if optimization_enabled("size_aware_repeated_inlining") else ()
        )
        alternative = _copy_module_ir(ir) if names else None
        inline_saving = (
            repeated_leaf_inline_saving(ir, names, frequency=_site_frequency(ir))
            if names and optimization_enabled("growth_aware_repeated_leaf_inlining") else 0
        )
        inline_trial = None
        planned = None
        if optimization_enabled("loop_induction_planning"):
            if _incremental_final_lowering():
                planned = _fork_function_variant(ir, _plan_function_inductions)
            else:
                candidate = _copy_module_ir(ir)
                if sum(_run_function_stage(_plan_function_inductions, f) for f in candidate.functions):
                    planned = candidate
        ir, image = _finalize_with_unrolling(ir, self.target)
        if alternative is not None:
            inline_selected_functions(alternative, names)
            _cleanup_specialized_module(alternative)
            try:
                alternative, alternative_image = _finalize_with_unrolling(alternative, self.target)
            except (ConditionalBranchRangeError, ImageCapacityError):
                pass
            else:
                if len(alternative_image.binary) <= len(image.binary):
                    ir, image = alternative, alternative_image
                elif inline_saving:
                    inline_trial = (
                        Compilation(frontend.parsed, frontend.typed, alternative, alternative_image),
                        inline_saving,
                    )
        if planned is not None:
            try:
                trial, trial_image = _finalize_with_unrolling(planned, self.target)
            except (ConditionalBranchRangeError, ImageCapacityError):
                pass
            else:
                if len(trial_image.binary) <= len(image.binary):
                    ir, image = trial, trial_image
        if normalized is not None:
            try:
                trial, trial_image = _finalize_with_unrolling(normalized, self.target)
            except (ConditionalBranchRangeError, ImageCapacityError):
                pass
            else:
                if len(trial_image.binary) <= len(image.binary):
                    ir, image = trial, trial_image
        return Compilation(frontend.parsed, frontend.typed, ir, image), inline_trial


def compile_source(source, filename="<input>", target=None, *, optimizations=None):
    return Compiler(CFrontend(), target, optimizations=optimizations).compile(source, filename)


def compile_sources(sources, target=None, include_dirs=(), defines=(), *, optimizations=None):
    """Compile ``[(filename, source), ...]`` as one linked C program."""
    frontend = CFrontend(include_dirs=include_dirs, defines=defines)
    return Compiler(frontend, target, optimizations=optimizations).compile_project(sources)


def _prepare_scalar_function(function):
    if optimization_enabled("constant_stride_recurrences"):
        carry_constant_products(function)
    reduce_strength(function)
    verify(function)
    hoist_loop_invariants(
        function, pressure_budget=_licm_pressure_budget()
    )
    verify(function)
    reduce_induction_strength(function)
    verify(function)
    reduce_scaled_induction_strength(function)
    verify(function)
    convert_pointer_limit_loops(function)
    verify(function)
    eliminate_redundant_loop_memory(function)
    verify(function)
    eliminate_redundant_straight_line_memory(function)
    verify(function)
    fuse_comparison_zero_tests(function)
    verify(function)
    pair_unsigned_divmod(function)
    verify(function)
    fuse_comparison_branches(function)
    verify(function)
    remove_dead_values(function)
    verify(function)
    simplify_control_flow(function)
    verify(function)
    lower_self_reductions_to_loops(function)
    verify(function)
    propagate_global_copies(function)
    verify(function)
    remove_dead_values(function)
    verify(function)
    simplify_control_flow(function)
    verify(function)
    promote_readonly_parameters(function)
    verify(function)


def _prepare_call_graph_function(function):
    promote_readonly_parameters(function)
    verify(function)
    eliminate_tail_calls(function, self_only=True)
    verify(function)
    lower_self_tail_calls_to_loops(function)
    verify(function)
    _optimize_loops_to_fixed_point(function)
    verify(function)
    propagate_global_copies(function)
    verify(function)
    remove_dead_values(function)
    verify(function)
    simplify_control_flow(function)
    verify(function)


def _prepare_post_inline_function(function):
    verify(function)
    identify_direct_calls(function)
    verify(function)
    promote_readonly_parameters(function)
    verify(function)
    eliminate_tail_calls(function)
    verify(function)
    lower_self_tail_calls_to_loops(function)
    verify(function)


def _clean_post_inline_function(function):
    sparse_conditional_constant_propagation(function)
    verify(function)
    identify_direct_calls(function)
    verify(function)
    remove_dead_values(function)
    verify(function)
    simplify_control_flow(function)
    verify(function)


def _optimize_late_scalars(function):
    if optimization_enabled("narrow_store_truncation"):
        if simplify_narrow_store_operands(function):
            remove_dead_values(function)
            verify(function)
    if optimization_enabled("post_inline_private_slot_promotion"):
        if promote_single_store_locals(function):
            propagate_global_copies(function)
            remove_dead_values(function)
            verify(function)
    if optimization_enabled("private_aggregate_field_folding"):
        across_edges = optimization_enabled("private_aggregate_cfg_folding")
        while fold_private_aggregate_fields(function, across_edges=across_edges):
            sparse_conditional_constant_propagation(function)
            remove_dead_values(function)
            simplify_control_flow(function)
            verify(function)
            if not across_edges:
                break
    if optimization_enabled("local_zero_fill_idioms"):
        if recognize_local_zero_fills(function):
            remove_dead_values(function)
            simplify_control_flow(function)
            verify(function)
    if optimization_enabled("descending_pointer_recurrences"):
        while convert_descending_index_loops(function):
            propagate_global_copies(function)
            remove_dead_values(function)
            verify(function)
    if optimization_enabled("equivalent_induction_merging"):
        if merge_equal_inductions(function):
            propagate_global_copies(function)
            remove_dead_values(function)
            verify(function)
    if optimization_enabled("shared_scaled_address_recurrences"):
        if reduce_scaled_induction_strength(function):
            convert_pointer_limit_loops(function)
            sparse_conditional_constant_propagation(function)
            propagate_global_copies(function)
            remove_dead_values(function)
            simplify_control_flow(function)
            verify(function)
    if optimization_enabled("affine_address_base_sharing"):
        if share_affine_address_bases(function):
            propagate_global_copies(function)
            remove_dead_values(function)
            verify(function)
    if optimization_enabled("scale_bounded_inductions"):
        while scale_bounded_inductions(function):
            propagate_global_copies(function)
            remove_dead_values(function)
            verify(function)
    if optimization_enabled("affine_address_value_numbering"):
        if share_affine_address_expressions(
            function, register_budget=optimization_enabled("loop_register_budget"),
        ):
            verify(function)
    if optimization_enabled("sparse_constant_multiplication"):
        if expand_sparse_constant_products(function):
            _clean_loop_form(function)


def _plan_function_inductions(function):
    return plan_inductions(function, _clean_loop_form)


def _clean_loop_form(function):
    sparse_conditional_constant_propagation(function)
    propagate_global_copies(function)
    remove_dead_values(function)
    simplify_control_flow(function)
    verify(function)


def _select_inline_trial(current, inline_trial, baseline_size, limit):
    if inline_trial is not None:
        candidate, benefit = inline_trial
        if _fits_growth_budget(current, candidate, baseline_size, limit, benefit):
            return candidate
    return current


def _fits_growth_budget(current, candidate, baseline_size, limit, benefit):
    size = len(candidate.image.binary)
    growth = max(0, size - len(current.image.binary))
    return (
        (limit is None or size - baseline_size <= limit)
        and candidate.image.binary != current.image.binary
        and benefit >= growth * optimization_enabled("min_savings_per_byte")
    )


def _growth_limit(baseline_size):
    byte_limit = optimization_enabled("max_growth_bytes")
    percent = optimization_enabled("max_growth_percent")
    limits = []
    if byte_limit != -1:
        limits.append(byte_limit)
    if percent != -1:
        numerator, denominator = percent.as_integer_ratio()
        limits.append(baseline_size * numerator // (100 * denominator))
    return min(limits, default=None)


@dataclass(frozen=True)
class _LoopPlan:
    function: str
    header: str
    trips: int
    partial: bool
    extra_ir: int
    entries: float = field(default=1, compare=False)
    factor: int = 2

    @property
    def loop_key(self):
        return self.function, self.header

    @property
    def benefit(self):
        # Peeled iterations have no loop test. Each complete group keeps one.
        saved = 2 * (self.trips - self.trips // self.factor) if self.partial else 3 * self.trips
        return self.entries * saved


@dataclass
class _GrowthChoice:
    candidate: Compilation
    benefit: int
    index: int
    plan: _LoopPlan | None = None
    helper: str | InlineSites | None = None
    post_plan: _LoopPlan | None = None
    exposed: tuple[_LoopPlan, ...] = ()
    repeated: tuple | None = None
    specialization: tuple | None = None
    use_repeated: bool = False

    def priority(self, current):
        growth = len(self.candidate.image.binary) - len(current.image.binary)
        return (growth <= 0, self.benefit / max(1, growth), self.benefit, -growth)


def _choose_growth(choices, current, remaining):
    # Density alone can spend the last bytes on a cheap, low-impact change
    # and exclude a more valuable one. Compare its greedy packing with the
    # best single alternative. Only commit one choice, then relink.
    densest = largest = None
    costs = []
    for choice in choices:
        priority = choice.priority(current)
        if densest is None or priority > densest.priority(current):
            densest = choice
        if largest is None or (choice.benefit, priority) > (largest.benefit, largest.priority(current)):
            largest = choice
        loop = choice.plan or choice.post_plan
        costs.append((priority, len(choice.candidate.image.binary) - len(current.image.binary),
                      choice.benefit, loop.loop_key if loop and optimization_enabled("affine_partial_unrolling")
                      else None))
    if remaining is not None and largest is not densest:
        benefit = 0
        packed_loops = set()
        for _, growth, saving, loop in sorted(costs, key=lambda cost: cost[:3], reverse=True):
            if growth <= remaining and loop not in packed_loops:
                remaining -= growth
                benefit += saving
                if loop is not None:
                    packed_loops.add(loop)
        if largest.benefit > benefit:
            return largest
    return densest


def _apply_loop_plans(module, plans):
    if not plans:
        return True
    functions = {f.name: f for f in module.functions}
    for plan in plans:
        function = functions.get(plan.function)
        if function is None:
            return False
        trips = (partially_unroll(function, plan.header, plan.factor) if plan.partial
                 else unroll_one_loop(function, header=plan.header))
        if trips != plan.trips:
            return False
        _clean_loop_form(function)
    return True


def _exposed_loop_plans(before, after, helper):
    # Count only calls that dominate every backedge. Conditional calls
    # retain the inliner's ordinary estimate.
    sites = {}
    chosen = set(helper.sites) if isinstance(helper, InlineSites) else None
    for fn in before.functions:
        calls = {block.label: sum(2 + len(i.args) for pos, i in enumerate(block.instructions)
                                  if i.op == "direct_call" and (
                                      (fn.name, block.label, pos) in chosen if chosen is not None
                                      else i.extra == helper))
                 for block in fn.blocks}
        calls = {label: cost for label, cost in calls.items() if cost}
        if calls:
            tree = build_dominator_tree(build_cfg(fn))
            for loop in find_natural_loops(tree):
                labels = loop.blocks & calls.keys()
                if labels:
                    sites[fn.name, loop.header] = sum(calls[label] for label in labels
                        if all(tree.dominates(label, latch) for latch, _ in loop.back_edges))
    return [(plan, plan.entries * plan.trips * sites[plan.function, plan.header])
            for plan in _early_loop_plans(after, sites)] if sites else []


def _early_loop_plans(module, headers=None):
    plans = []
    for function in module.functions:
        if headers is not None and not any(name == function.name for name, _ in headers):
            continue
        cfg = build_cfg(function)
        loops = find_natural_loops(build_dominator_tree(cfg))
        for loop in loops:
            if headers is not None and (function.name, loop.header) not in headers:
                continue
            # Trial only original innermost loops, so nested expansion cannot
            # multiply the amount of IR constructed before the size check.
            if any(inner.blocks < loop.blocks for inner in loops):
                continue
            # Duplicating calls can change inlining, argument moves and the
            # set of values live across clobbers. The counted-loop estimate
            # does not price those changes.
            if any(
                item.op in ("call", "direct_call", "tailcall", "direct_tailcall")
                for label in loop.blocks for item in cfg.by_label[label].instructions
            ):
                continue
            trial = deepcopy(function)
            trips = None
            partial = False
            if optimization_enabled("early_trip_unrolling") and optimization_enabled("known_trip_full_unrolling"):
                trips = unroll_one_loop(trial, header=loop.header)
            if trips is None and optimization_enabled("partial_trip_unrolling"):
                trips = partially_unroll(trial, loop.header)
                partial = True
            if trips is None or trips < 2:
                continue
            _clean_loop_form(trial)
            # A paired iteration skips a comparison and a branch. Full
            # expansion can remove the induction update as well.
            extra = max(1, len(trial.instructions) - len(function.instructions))
            plan = _LoopPlan(function.name, loop.header, trips, partial, extra)
            plans.append(plan)
            if partial and trips > 64 and optimization_enabled("affine_partial_unrolling"):
                # Include peeled iterations in the cheap size estimate.
                # The scheduler still checks the exact linked size.
                pair_copies = 1 + trips % 2
                for factor in (4, 8):
                    copies = factor - 1 + trips % factor
                    estimate = (extra * copies + pair_copies - 1) // pair_copies
                    plans.append(replace(plan, factor=factor, extra_ir=estimate))
    model = optimization_enabled("growth_frequency_model")
    depth_weight = optimization_enabled("loop_depth_weight")
    if plans and model == "cfg":
        frequency = ExecutionFrequency(module, plans, depth_weight=depth_weight)
        plans = [replace(p, entries=frequency.loop_entries(p.function, p.header)) for p in plans]
    elif plans and model == "call-depth":
        counts = call_depth_counts(module, depth_weight)
        plans = [replace(p, entries=counts[p.function]) for p in plans]
    pair_prices = {p.loop_key: p.benefit / p.extra_ir for p in plans if p.factor == 2}
    return sorted(plans, key=lambda p: (-pair_prices[p.loop_key], *p.loop_key, -p.factor))


def _cleanup_specialized_module(module, *, unrolled=False):
    for function in module.functions:
        sparse_conditional_constant_propagation(function)
        verify(function)
        propagate_global_copies(function)
        verify(function)
        remove_dead_values(function)
        verify(function)
        simplify_control_flow(function)
        verify(function)
        if (unrolled and optimization_enabled("post_unroll_private_memory_folding")
                and optimization_enabled("private_aggregate_field_folding")):
            across_edges = optimization_enabled("private_aggregate_cfg_folding")
            while fold_private_aggregate_fields(function, across_edges=across_edges):
                _clean_loop_form(function)
    remove_unreachable_symbols(module)


def _finalize_with_unrolling(module, target):
    if _incremental_final_lowering():
        candidate = _fork_function_variant(module, unroll_known_trip_loops)
    else:
        candidate = _copy_module_ir(module)
        unrolled = False
        for function in candidate.functions:
            unrolled |= unroll_known_trip_loops(function)
        if not unrolled:
            candidate = None
    if candidate is not None:
        _cleanup_specialized_module(candidate, unrolled=True)
        return _select_unrolled_image(module, candidate, target)
    return module, _finalize_module(module, target)


def _select_unrolled_image(baseline, candidate, target):
    if not optimization_enabled("unroll_no_code_growth"):
        return candidate, _finalize_module(candidate, target)

    try:
        candidate_image = _finalize_module(candidate, target)
    except (ConditionalBranchRangeError, ImageCapacityError):
        # Optional unrolling can exceed conditional branch reach or RAM.
        return baseline, _finalize_module(baseline, target)
    try:
        baseline_image = _finalize_module(baseline, target)
    except (ConditionalBranchRangeError, ImageCapacityError):
        return candidate, candidate_image
    if len(candidate_image.binary) <= len(baseline_image.binary):
        return candidate, candidate_image
    return baseline, baseline_image


def _finalize_module(module, target):
    remove_unused_stack_initialization(module)
    effects = summarize_effects(module) if optimization_enabled("loop_scalar_forwarding") else None
    checkpoint = _function_stage_cache.get() if _incremental_final_lowering() else None
    if checkpoint is None:
        for function in module.functions:
            if effects is not None and forward_loop_scalars(function, module.globals, effects):
                _clean_loop_form(function)
            _run_function_stage(_finish_function_ir, function)
    else:
        _finalize_changed_functions(module, effects, checkpoint)
    return generate(module, target)


def _finalize_changed_functions(module, effects, checkpoint):
    """Assemble backend-ready IR from matching optimized bodies and dirty SSA."""
    sizes = {g.symbol.key: g.symbol.type.size for g in module.globals} if effects is not None else {}
    for function in module.functions:
        state = _function_stage_state(function)
        symbols = tuple(function.params), tuple(function.locals)
        dependencies = _memory_dependencies(function, sizes, effects)
        key = _finalize_changed_functions, function.name, dependencies
        entries = checkpoint.get(key, ())
        for old_symbols, old_state, lowered in entries:
            if old_symbols == symbols and old_state == state:
                _restore_function_state(function, lowered)
                break
        else:
            if effects is not None and forward_loop_scalars(function, module.globals, effects):
                _clean_loop_form(function)
            _run_function_stage(_finish_function_ir, function)
            if len(entries) < 4 and (entries or len(checkpoint) < 4096):
                checkpoint.setdefault(key, []).append((symbols, state, _function_stage_state(function)))


def _finish_function_ir(function):
    if optimization_enabled("invariant_affine_choices"):
        if hoist_invariant_affine_choices(function):
            _clean_loop_form(function)
    if optimization_enabled("unsigned_carry_combining"):
        combine_unsigned_carries(function)
    if optimization_enabled("thread_predicate_edges"):
        while thread_predicate_edges(function):
            _clean_loop_form(function)
    if optimization_enabled("conditional_load_sinking") and sink_conditional_loads(function):
        verify(function)
    if optimization_enabled("materialize_boolean_diamonds"):
        if materialize_boolean_diamonds(function):
            propagate_global_copies(function)
            verify(function)
    if optimization_enabled("signed_load_bias_folding") and optimization_enabled("unsigned_load_zero_extension"):
        fold_signed_load_bias(function)
    if optimization_enabled("sign_bit_branch_fusion"):
        fuse_sign_bit_branches(function)
    remove_dead_values(function)
    verify(function)
    simplify_control_flow(function)
    verify(function)
    destruct(function)
