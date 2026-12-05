"""Estimate the cost of memory rewrites before choosing or allocating registers."""

from collections import Counter
from dataclasses import replace

from . import isa
from .strict import EXTENDED_FORMS
from ...middle.analysis.dominance import build_dominator_tree, find_natural_loops
from ...middle.analysis.profitability import _live_before, _liveness
from ...middle.ir import BasicBlock
from ...middle.ssa.optimizations import enabled


_CALLS = {"call", "direct_call", "tailcall", "direct_tailcall"}
_REMATERIALIZED = {"const", "local_addr", "global_addr"}


def _immediate_operand(item, position, value):
    if not 0 <= value <= 0xffff:
        return False
    if item.op in ("binary", "cbranch_if"):
        return position == 1 and item.extra not in ("*", "/", "%")
    return False


def _constant_steps(value):
    code = isa.cheap_constant(1, value)
    offset = count = 0
    while offset < len(code):
        offset += EXTENDED_FORMS[code[offset]].size
        count += 1
    return count, len(code)


def function_memory_cost(function, target):
    """Approximate size and dynamic work. These are scores, not byte bounds."""
    # CFG construction rewires block edges. Keep the shadow analysis isolated.
    view = replace(function, blocks=[BasicBlock(b.label, b.instructions) for b in function.blocks])
    cfg, rematerialized, outgoing = _liveness(view)
    loops = find_natural_loops(build_dominator_tree(cfg))
    depth = Counter(label for loop in loops for label in loop.blocks)
    definitions = {i.dst: i for block in cfg.blocks for i in block.instructions if i.dst is not None}
    result = Counter()
    budget = enabled("loop_register_budget")
    weight_base = enabled("loop_depth_weight")
    for block in cfg.blocks:
        weight = weight_base ** depth[block.label]
        live = outgoing[block.label].copy()
        for item in reversed(block.instructions):
            incoming = _live_before(item, live, rematerialized)
            op = item.op
            if op in _REMATERIALIZED or op == "label":
                live = incoming
                continue
            call = op in _CALLS or (op == "binary" and item.extra in ("*", "/", "%"))
            steps = 1
            byte_count = 3
            if call:
                steps = 2 + len(item.args)
                byte_count = steps * 4
                result["hot_call_live"] += weight * len(live - {item.dst})
            elif op == "cbranch_if":
                steps, byte_count = 2, 7
            elif op == "branch_if":
                steps, byte_count = 2, 7
            elif op == "jump":
                byte_count = 4
            elif op == "phi":
                # One incoming move executes. Copies on all incoming edges
                # occupy space until coalescing removes them.
                byte_count = len(item.extra) * 3

            for position, arg in enumerate(item.args):
                definition = definitions.get(arg)
                if definition is None:
                    continue
                if definition.op == "const":
                    if definition.extra == 0:
                        continue
                    if _immediate_operand(item, position, definition.extra):
                        byte_count += 1
                    else:
                        material_steps, material_bytes = _constant_steps(definition.extra)
                        steps += material_steps
                        byte_count += material_bytes
                elif definition.op == "global_addr":
                    steps += 1
                    byte_count += 4
                elif definition.op == "local_addr" and op not in ("load", "store"):
                    steps += 1
                    byte_count += 4

            result["bytes"] += steps * 4 if target.fixed_instruction_width else byte_count
            result["hot_steps"] += steps * weight
            result["hot_memory"] += (op in ("load", "store")) * weight
            excess = max(0, max(len(live), len(incoming)) - budget)
            result["pressure"] += excess
            result["hot_pressure"] += excess * weight
            live = incoming

    # Charge one load/store pair per excess live-value point in the
    # pressure score. This proxy does not predict actual spill placement.
    result["size_score"] = result["bytes"] + result["pressure"] * (8 if target.fixed_instruction_width else 6)
    result["time_score"] = result["hot_steps"] + 2 * result["hot_pressure"] + result["hot_call_live"]
    return result


def compare_memory_costs(pairs, target):
    """Score only changed functions and keep the individual deltas for diagnosis."""
    totals = Counter()
    functions = {}
    for original, alternative in pairs:
        old = function_memory_cost(original, target)
        new = function_memory_cost(alternative, target)
        delta = {key: new[key] - old[key] for key in sorted(old.keys() | new.keys())}
        totals.update(delta)
        functions[original.name] = delta
    return {
        "predicted_size": "alias" if totals["size_score"] <= 0 else "ordinary",
        "predicted_time": "alias" if totals["time_score"] <= 0 else "ordinary",
        "alias_minus_ordinary": dict(totals),
        "functions": functions,
    }
