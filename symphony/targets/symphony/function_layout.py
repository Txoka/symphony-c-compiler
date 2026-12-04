"""Place frequently executed control flow in the absolute short-address range."""

from collections import Counter, defaultdict

from ...middle.analysis.cfg import build_cfg
from ...middle.analysis.dominance import build_dominator_tree, find_natural_loops


def order_functions(functions):
    calls = defaultdict(Counter)
    incoming = Counter()
    density = {}
    for function in functions:
        cfg = build_cfg(function)
        loops = find_natural_loops(build_dominator_tree(cfg))
        branches = 0
        for block in cfg.blocks:
            depth = sum(block.label in loop.blocks for loop in loops)
            weight = 4 ** min(3, depth)
            for item in block.instructions:
                if item.op in ("jump", "branch_if", "cbranch_if", "direct_call",
                               "direct_tailcall", "return"):
                    branches += weight
                if item.op in ("direct_call", "direct_tailcall") and item.extra != function.name:
                    calls[function.name][item.extra] += weight
                    incoming[item.extra] += weight
        density[function.name] = branches / max(1, len(function.instructions))

    # Propagate through one additional caller without amplifying recursive cycles.
    indirect = Counter()
    for caller, edges in calls.items():
        for callee, weight in edges.items():
            indirect[callee] += incoming[caller] * weight

    def priority(function):
        name = function.name
        return name != "_start", -(1 + incoming[name] + indirect[name]) * density[name]

    return sorted(functions, key=priority)
