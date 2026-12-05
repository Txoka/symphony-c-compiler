"""Build bounded portfolios using estimated marginal image sizes."""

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
