"""Build bounded portfolios using estimated marginal image sizes."""

from heapq import heappop, heappush
import re

from .cfg import build_cfg
from .dominance import build_dominator_tree, find_natural_loops
from ..ir import FunctionIR, Instruction, ModuleIR
from ..model import INT, pointer
from ..ssa.inline import InlineSites
from ..ssa.module import remove_unreachable_symbols


def pack_growth(costs, gains, budget):
    """Sparse knapsack with dominated states removed. Bound work for large suites."""
    states = [(0, 0, ())]
    for index in sorted(range(len(costs)), key=lambda i: costs[i]):
        cost, gain = costs[index], gains[index]
        new = [(used + cost, saved + gain, selected + (index,))
               for used, saved, selected in states if used + cost <= budget]
        frontier = []
        for state in sorted(states + new, key=lambda s: (s[0], -s[1])):
            if not frontier or state[1] > frontier[-1][1]:
                frontier.append(state)
        if len(frontier) > 256:
            # Retain both endpoints and representatives of intermediate budgets.
            frontier = [frontier[i * (len(frontier) - 1) // 255] for i in range(256)]
        states = frontier
    return sorted(states[-1][2])


def disjoint_inline_choices(choices):
    """A whole-helper/guard choice overlaps every site for the same callee."""
    taken = {}
    for choice in choices:
        if isinstance(choice, InlineSites):
            name = choice.callee
            sites = set(choice.sites)
        else:
            name = choice.removeprefix("@guard.")
            sites = None
        if name in taken and (taken[name] is None or sites is None or taken[name] & sites):
            return False
        if sites is None:
            taken[name] = None
        else:
            taken.setdefault(name, set()).update(sites)
    return True


def inline_pricing_roots(module, choice):
    """Keep changed callers alive, and preserve observable or unselected callees."""
    name = choice.callee if isinstance(choice, InlineSites) else choice.removeprefix("@guard.")
    sites = set(choice.sites) if isinstance(choice, InlineSites) else None
    roots = set()
    for fn in module.functions:
        for block in fn.blocks:
            for pos, ins in enumerate(block.instructions):
                if ins.extra != name:
                    continue
                if ins.op == "direct_call":
                    if sites is None or (fn.name, block.label, pos) in sites:
                        roots.add(fn.name)
                    else:
                        roots.add(name)
                elif ins.op in ("global_addr", "direct_tailcall"):
                    roots.add(name)
    if any(target == name for g in module.globals for _, target, _ in g.relocations):
        roots.add(name)
    return roots


def pricing_fragment(module, roots):
    """Create a shallow dependency closure. Lower only private copies of this view."""
    if not roots or "_start" in roots:
        return None
    code = []
    value = None
    for name in sorted(roots):
        address = len(code)
        code.append(Instruction("global_addr", address, (), pointer(INT), name))
        if value is None:
            value = address
        else:
            combined = len(code)
            code.append(Instruction("binary", combined, (value, address), INT, "^"))
            value = combined
    root = FunctionIR("_start", [], [], values=len(code))
    root.instructions = [*code, Instruction("halt", None, (value,), INT)]
    fragment = ModuleIR(module.globals, [root, *(f for f in module.functions if f.name != "_start")])
    remove_unreachable_symbols(fragment)
    if len(fragment.functions) >= len(module.functions):
        return None
    return fragment


_INLINE_QUALIFIER = re.compile(r"\.inline[0-9]+\.")


def _rolled_body_bytes(baseline, headers):
    """Sum the surviving body spans across inline copies of each header."""
    sizes = dict.fromkeys(headers, 0)
    symbols = baseline.image.symbols
    addresses = sorted(set(symbols.values()))
    spans = {a: b - a for a, b in zip(addresses, addresses[1:])}
    contains_calls = set()
    for fn in baseline.ir.functions:
        # Inlining qualifies each copied block label with its caller's name.
        origins = {}
        for block in fn.blocks:
            header = _INLINE_QUALIFIER.split(block.label)[-1]
            if header in headers:
                origins[block.label] = header
        if not origins:
            continue
        cfg = build_cfg(fn)
        for loop in find_natural_loops(build_dominator_tree(cfg)):
            if loop.header not in origins:
                continue
            if any(ins.op in ("call", "direct_call", "tailcall", "direct_tailcall")
                   for block in loop.blocks for ins in cfg.by_label[block].instructions):
                # Target legalization can introduce a helper call after the
                # early IR check. Its clobbers invalidate the branch-only model.
                contains_calls.add(origins[loop.header])
                continue
            # Co-located labels share the same emitted instructions. Exclude
            # the header test if it has its own address.
            body = {symbols[b] for b in loop.blocks - {loop.header} if b in symbols}
            if not body and loop.header in symbols:
                body.add(symbols[loop.header])
            sizes[origins[loop.header]] += sum(spans.get(a, 0) for a in body)

    return {header: size for header, size in sizes.items() if size and header not in contains_calls}


def shortlist_affine_factors(plans, baseline, limit):
    """Price extra copies from the rolled image before constructing any variant."""
    sizes = _rolled_body_bytes(baseline, {p.header for p in plans if p.factor > 2})
    # Buy marginal upgrades in savings/byte order. Each loop can contribute
    # only one factor and peeling consumes space just like a grouped copy.
    by_loop = {}
    for p in plans:
        if p.header in sizes:
            cost = sizes[p.header] * (p.factor - 1 + p.trips % p.factor)
            by_loop.setdefault(p.loop_key, []).append((p, cost))

    queue = []
    chosen = {}

    def offer(key, factor, paid, benefit):
        for plan, cost in by_loop[key]:
            if plan.factor > factor:
                delta = cost - paid
                gain = plan.benefit - benefit
                heappush(queue, (-gain / max(1, delta), -gain, key, plan.factor,
                                 factor, delta, cost, plan))

    for key in by_loop:
        offer(key, 1, 0, 0)
    spent = 0
    while queue:
        _, _, key, _, previous, delta, cost, plan = heappop(queue)
        current = chosen.get(key)
        if previous != (current.factor if current else 1):
            continue
        if limit is not None and spent + delta > limit:
            continue
        spent += delta
        chosen[key] = plan
        offer(key, plan.factor, cost, plan.benefit)
    batch = tuple(p for p in plans if chosen.get(p.loop_key) == p)
    groups = [batch] if batch else []
    # With just one competing loop, test the next larger factor first. The
    # body span includes pointer updates that later strength reduction can
    # share across the group. One exact probe recovers that headroom.
    if len(by_loop) == 1 and limit is not None and limit > 0:
        alternatives, = by_loop.values()
        factor = batch[0].factor if batch else 1
        larger = [p for p, _ in alternatives if p.factor > factor]
        if larger:
            groups.insert(0, (min(larger, key=lambda p: p.factor),))
    return groups
