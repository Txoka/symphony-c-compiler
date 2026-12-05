"""Offer cheap early returns at direct call sites inside loops."""

from dataclasses import replace

from ..analysis.cfg import build_cfg
from ..analysis.dominance import build_dominator_tree, find_natural_loops
from ..ir import FunctionIR, Instruction, VOID
from .inline import InlineSites, inline_call_sites, _call_sites, _reaches, inline_selected_functions
from .optimizations import enabled


def _guard_wrapper(fn):
    if len(fn.blocks) < 3:
        return None
    head = fn.blocks[0]
    branch = head.terminator()
    if branch is None or branch.op != "cbranch_if" or any(
        i.op not in ("param", "const", "label") for i in head.instructions[:-1]
    ):
        return None
    params = sorted((i for i in head.instructions if i.op == "param"), key=lambda i: i.extra[0])
    if [i.extra[0] for i in params] != list(range(1, len(fn.params) + 1)):
        return None
    # Two variable operands often reject mismatches before the actual search.
    if not set(branch.args) <= {i.dst for i in params} or len(set(branch.args)) != 2:
        return None
    for block in fn.blocks:
        if block.label not in head.successors:
            continue
        body = [i for i in block.instructions if i.op != "label"]
        if (len(body) != 2 or body[0].op != "const" or body[1].op != "return"
                or body[1].args != (body[0].dst,)):
            continue
        name = "@guard." + fn.name
        slow = name + ".call"
        fast = name + ".return"
        takes_fast = block.label == branch.extra[1] or any(
            i.op == "label" and i.extra == branch.extra[1] for i in block.instructions
        )
        guarded = replace(branch, extra=(branch.extra[0], fast if takes_fast else slow))
        type_ = body[0].type
        call = Instruction("direct_call", fn.values, tuple(i.dst for i in params), type_, fn.name)
        fallback = [call, Instruction("return", None, (fn.values,), type_)]
        label = Instruction("label", None, (), VOID, fast if takes_fast else slow)
        fast_body = [replace(i) for i in body]
        wrapper = FunctionIR(name, fn.params, [], values=fn.values + 1)
        wrapper.instructions = [*(replace(i) for i in params), guarded,
                                *(fallback if takes_fast else fast_body), label,
                                *(fast_body if takes_fast else fallback)]
        return wrapper
    return None


def guard_inline_candidates(module, *, frequency=None):
    sites, edges = _call_sites(module)
    depths = {}
    offers = []
    for fn in module.functions:
        if not sites[fn.name] or _guard_wrapper(fn) is None or _reaches(edges, fn.name, fn.name):
            continue
        benefit = 0
        for caller, label, _ in sites[fn.name]:
            if caller.name not in depths:
                loops = find_natural_loops(build_dominator_tree(build_cfg(caller)))
                depths[caller.name] = {b.label: sum(b.label in loop.blocks for loop in loops)
                                       for b in caller.blocks}
            depth = depths[caller.name][label]
            if depth:
                benefit += (1 + len(fn.params)) * (frequency(caller, label) if frequency else enabled("loop_depth_weight") ** depth)
        if benefit:
            offers.append(("@guard." + fn.name, benefit))
    return sorted(offers, key=lambda offer: -offer[1])


def inline_growth_choices(module, names):
    inline_call_sites(module, [plan for plan in names if isinstance(plan, InlineSites)])
    candidates = {name for name in names if isinstance(name, str)}
    if not any(name.startswith("@guard.") for name in candidates):
        return inline_selected_functions(module, candidates)
    sites, _ = _call_sites(module)
    wrappers = []
    for fn in list(module.functions):
        if "@guard." + fn.name not in candidates:
            continue
        wrapper = _guard_wrapper(fn)
        if wrapper is None:
            continue
        for _, _, call in sites[fn.name]:
            call.extra = wrapper.name
        wrappers.append(wrapper)
    module.functions.extend(wrappers)
    inline_selected_functions(module, candidates)
    if wrappers:
        del module.functions[-len(wrappers):]
