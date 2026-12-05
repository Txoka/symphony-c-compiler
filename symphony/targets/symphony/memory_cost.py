"""Estimate the cost of memory rewrites before choosing or allocating registers."""

from collections import Counter
from dataclasses import replace

from . import isa
from .abi import ABI
from .strict import EXTENDED_FORMS
from ...middle.analysis.dominance import build_dominator_tree, find_natural_loops
from ...middle.analysis.profitability import _live_before, _liveness
from ...middle.ir import BasicBlock
from ...middle.model import align_up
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


def _frame_cost(function, target, definitions, positions, call_positions, references, hot_references):
    """Approximate homes for live values using ABI classes and spill costs.

    Account for the references of each spilled value once, rather than charging
    every point at which the same live range exceeds a pressure threshold.
    """
    promoted = {i.extra[1] for i in definitions.values() if i.op == "param"}
    addressed = {i.extra for i in definitions.values() if i.op == "local_addr"}
    addressed.update(symbol.key for symbol in function.params)
    local_bytes = 0
    for symbol in function.params + function.locals:
        if symbol.key in addressed and symbol.key not in promoted:
            local_bytes = align_up(local_bytes + symbol.type.size, symbol.type.align)
    local_bytes = align_up(local_bytes, 4)

    call_live = set().union(*call_positions)
    callee_budget = len(ABI.callee_saved) - target.pic - target.checks_fixed_stack_growth
    register_budget = enabled("loop_register_budget")
    spilled = set()

    def fit(groups, capacity):
        for live in groups:
            remaining = live - spilled
            overflow = len(remaining) - capacity
            if overflow > 0:
                spilled.update(sorted(remaining, key=lambda v: (hot_references[v], references[v], v))[:overflow])

    # Call-crossing values compete for preserved registers even between calls.
    fit((live & call_live for live in positions), callee_budget)
    fit(positions, register_budget)
    saved = max((len((live & call_live) - spilled) for live in positions), default=0)
    spill_refs = sum(references[v] for v in spilled)
    spill_hot = sum(hot_references[v] for v in spilled)
    frame_bytes = local_bytes + 4 * (len(spilled) + saved)
    transfer_bytes = 4 if target.fixed_instruction_width else len(isa.load(4, 1, 2))
    setup = 2 if frame_bytes else 0
    return {
        "frame_bytes": frame_bytes,
        "spill_slots": len(spilled),
        "spill_references": spill_refs,
        "hot_spill_references": spill_hot,
        "call_crossing_values": len(call_live),
        "saved_registers": saved,
        "frame_code_bytes": (spill_refs + 2 * saved + setup) * transfer_bytes,
        "frame_steps": spill_hot + 2 * saved + setup,
    }


def function_memory_cost(function, target):
    """Approximate size and dynamic work. These are scores, not byte bounds."""
    # CFG construction rewires block edges. Keep the shadow analysis isolated.
    view = replace(function, blocks=[BasicBlock(b.label, b.instructions) for b in function.blocks])
    cfg, rematerialized, outgoing = _liveness(view)
    loops = find_natural_loops(build_dominator_tree(cfg))
    depth = Counter(label for loop in loops for label in loop.blocks)
    definitions = {i.dst: i for block in cfg.blocks for i in block.instructions if i.dst is not None}
    result = Counter()
    positions, call_positions = {}, {}
    references, hot_references = Counter(), Counter()
    weight_base = enabled("loop_depth_weight")
    for block in cfg.blocks:
        weight = weight_base ** depth[block.label]
        live = outgoing[block.label].copy()
        for item in reversed(block.instructions):
            incoming = _live_before(item, live, rematerialized)
            positions[frozenset(live)] = None
            positions[frozenset(incoming)] = None
            operands = [v for v in item.args if isinstance(v, int) and v not in rematerialized]
            if item.op == "phi":
                operands.extend(v for _, v in item.extra if v is not None and v not in rematerialized)
            if item.dst is not None and item.dst not in rematerialized and item.op != "param":
                operands.append(item.dst)
            references.update(operands)
            hot_references.update({v: n * weight for v, n in Counter(operands).items()})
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
                call_positions[frozenset(live - {item.dst})] = None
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
            live = incoming

    result.update(_frame_cost(function, target, definitions, positions, call_positions,
                              references, hot_references))
    result["size_score"] = result["bytes"] + result["frame_code_bytes"]
    result["time_score"] = result["hot_steps"] + result["frame_steps"]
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
