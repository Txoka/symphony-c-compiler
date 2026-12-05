"""Static execution frequencies for growth decisions, in units per program entry."""

from collections import Counter, defaultdict
from copy import copy

from .cfg import build_cfg
from .dominance import build_dominator_tree, find_natural_loops
from .scalar_evolution import affine_recurrence, continuation_condition, monotone_trip_count
from ..ssa.fuse_branches import fuse_comparison_branches
from ..ssa.parameters import promote_readonly_parameters


# Bound both analysis work and arithmetic on programs with unknown termination.
_UNKNOWN_TRIPS = (4, 8, 16)
_MAX_CONTEXTS = 8
_MAX_COUNT = 1e15


def _call_order(entry, edges):
    """Reverse postorder. Removing backwards edges bounds recursive estimates."""
    if entry not in edges:
        return []
    seen = {entry}
    stack = [(entry, iter(sorted(edges[entry])))]
    finished = []
    while stack:
        name, children = stack[-1]
        child = next(children, None)
        if child is None:
            finished.append(name)
            stack.pop()
        elif child not in seen and child in edges:
            seen.add(child)
            stack.append((child, iter(sorted(edges[child]))))
    return finished[::-1]


def _call_graph(module):
    functions = {fn.name: fn for fn in module.functions if fn.blocks}
    edges = {name: {i.extra for i in fn.instructions if i.op in ("direct_call", "direct_tailcall")}
             for name, fn in functions.items()}
    order = _call_order("_start", edges)
    return functions, order, {name: index for index, name in enumerate(order)}


def _propagate_depth(name, depths, calls, position, counts, depth_weight):
    for label, call in calls:
        if position.get(call.extra, -1) > position[name]:
            weight = depth_weight ** min(20, depths[label])
            counts[call.extra] = min(_MAX_COUNT, counts[call.extra] + counts[name] * weight)


def call_depth_counts(module, depth_weight):
    """The cheap transitive loop-depth prior used by the first local-pricing policy."""
    functions, order, position = _call_graph(module)
    counts = Counter({"_start": 1})
    for name in order:
        function = functions[name]
        loops = find_natural_loops(build_dominator_tree(build_cfg(function)))
        depths = Counter(label for loop in loops for label in loop.blocks)
        calls = ((b.label, i) for b in function.blocks for i in b.instructions
                 if i.op in ("direct_call", "direct_tailcall"))
        _propagate_depth(name, depths, calls, position, counts, depth_weight)
    return counts


class _FunctionFlow:
    def __init__(self, function):
        # Normalize comparisons and readonly arguments in a private analysis
        # view. The lowering pipeline retains its original SSA and site indices.
        view = copy(function)
        promote_readonly_parameters(view)
        fuse_comparison_branches(view)
        self.cfg = build_cfg(view)
        tree = build_dominator_tree(self.cfg)
        self.order = tree.order
        position = {label: index for index, label in enumerate(self.order)}
        self.loops = sorted(find_natural_loops(tree), key=lambda loop: len(loop.blocks))
        self.defs = {i.dst: i for i in view.instructions if i.dst is not None}
        self.successors = {label: self.cfg.by_label[label].successors for label in self.order}
        self.forward = {label: [s for s in dest if position[s] > position[label]]
                        for label, dest in self.successors.items()}
        self.loop_order = {loop.header: sorted(loop.blocks & position.keys(), key=position.get)
                           for loop in self.loops}
        self.exits = {}
        for loop in self.loops:
            for label in self.loop_order[loop.header]:
                dest = self.successors[label]
                inside = [s for s in dest if s in loop.blocks]
                if len(dest) == 2 and len(inside) == 1:
                    self.exits.setdefault(label, (loop.header, inside[0]))
        self.calls = [(b.label, i) for b in view.blocks for i in b.instructions
                      if i.op in ("direct_call", "direct_tailcall")]
        # Validation paths often branch repeatedly to the same early return.
        # Give that outcome a single share of probability across its guards.
        constant_returns = {b.label for b in view.blocks
                            if (term := b.terminator()) and term.op == "return"
                            and term.args and self.argument(term.args[0], ()) is not None}
        returns = {label: label for label in constant_returns}
        for label in reversed(self.order):
            dest = self.forward[label]
            if len(dest) == len(self.successors[label]) == 1 and dest[0] in returns:
                returns[label] = returns[dest[0]]
        self.guards = {}
        for label, dest in self.successors.items():
            exits = returns.keys() & set(dest)
            if len(dest) == 2 and len(exits) == 1 and label not in self.exits:
                edge = exits.pop()
                self.guards[label] = (edge, returns[edge])
        self.guards_per_exit = Counter(exit_block for _, exit_block in self.guards.values())
        self.trips = {loop.header: self._trip_expression(loop) for loop in self.loops}

    def argument(self, value, context):
        item = self.defs.get(value)
        while item and item.op == "copy":
            item = self.defs.get(item.args[0])
        if item and item.op == "const" and item.type.integer:
            return item.extra
        if item and item.op == "param" and item.type.integer:
            index = item.extra[0] - 1
            if index < len(context):
                return context[index]
        return None

    def _trip_expression(self, loop):
        condition = continuation_condition(self.cfg, loop, self.defs)
        if condition:
            op, index, bound = condition
            phi = self.defs[index]
            rec = affine_recurrence(phi, loop, self.defs)
            if rec:
                def affine(context):
                    start = self.argument(rec.initial, context)
                    stop = self.argument(bound, context)
                    if start is not None and stop is not None:
                        result = monotone_trip_count(start, rec.step, op, stop, phi.type)
                        if result:
                            return result[1]
                return affine

        # Unsigned x >>= k, continuing while x != 0. The zero input makes
        # zero trips. Signed shifts and tests on the opposite edge differ.
        term = self.cfg.by_label[loop.header].terminator()
        if not term or loop.header not in self.exits:
            return None
        _, inside = self.exits[loop.header]
        target = self.cfg.label_blocks.get(term.extra[1]) if term.op in ("branch_if", "cbranch_if") else None
        if term.op == "branch_if" and bool(term.extra[0]) == (target == inside):
            index = term.args[0]
        elif term.op == "cbranch_if" and term.extra[0] == ("!=" if target == inside else "=="):
            index, zero = term.args
            if self.argument(index, ()) == 0:
                index, zero = zero, index
            if self.argument(zero, ()) != 0:
                return None
        else:
            return None
        phi = self.defs.get(index)
        if not phi or phi.op != "phi" or not phi.type.integer or phi.type.signed:
            return None
        initial = [v for label, v in phi.extra if label not in loop.blocks]
        shifts = []
        for label, v in phi.extra:
            if label in loop.blocks:
                update = self.defs.get(v)
                if (not update or update.op != "binary" or update.extra != ">>"
                        or update.args[0] != index or update.type != phi.type):
                    return None
                shifts.append(self.argument(update.args[1], ()))
        if len(initial) != 1 or not shifts or len(set(shifts)) != 1:
            return None
        shift = shifts[0]
        bits = 8 * phi.type.size
        if shift is None or not 0 < shift < bits:
            return None

        def shifted(context):
            start = self.argument(initial[0], context)
            if start is not None:
                length = (start % (1 << bits)).bit_length()
                return (length + shift - 1) // shift
        return shifted

    def visits(self, context, unknown, known):
        """Collapse innermost feedback first, accounting for breaks on each pass."""
        probs = {label: dict.fromkeys(dest, 1 / len(dest)) if dest else {}
                 for label, dest in self.successors.items()}
        for label, (early_return, exit_block) in self.guards.items():
            probability = 1 / ((1 + unknown) * self.guards_per_exit[exit_block])
            for dst in probs[label]:
                probs[label][dst] = probability if dst == early_return else 1 - probability
        for label, (header, inside) in self.exits.items():
            count = known.get(header) if label == header else None
            expr = self.trips[header]
            if count is None and label == header and expr:
                count = expr(context)
            trips = unknown if count is None else min(count, 1e9)
            for dst in probs[label]:
                probs[label][dst] = (trips if dst == inside else 1) / (1 + trips)

        multiplier = {}
        def propagate(order, entry, latches=()):
            incoming = Counter({entry: 1.0})
            visits = {}
            feedback = 0.0
            for label in order:
                weight = incoming[label] * multiplier.get(label, 1)
                visits[label] = min(weight, _MAX_COUNT)
                if label in latches:
                    feedback += weight * probs[label][entry]
                for dst in self.forward[label]:
                    incoming[dst] += visits[label] * probs[label][dst]
            return incoming, visits, feedback

        for loop in self.loops:
            latches = {label for label, _ in loop.back_edges}
            _, _, feedback = propagate(self.loop_order[loop.header], loop.header, latches)
            multiplier[loop.header] = (1 / (1 - feedback) if feedback < 1 - 1e-12
                                        else unknown + 1)
        incoming, visits, _ = propagate(self.order, self.order[0])
        return {loop.header: incoming[loop.header] for loop in self.loops}, visits


class ExecutionFrequency:
    """Count loop entries and visits to call-site blocks at three unknown trip priors."""

    def __init__(self, module, plans=(), *, depth_weight=4):
        self.blocks = defaultdict(lambda: [0.0] * len(_UNKNOWN_TRIPS))
        self.entries = defaultdict(lambda: [0.0] * len(_UNKNOWN_TRIPS))
        known = defaultdict(dict)
        for plan in plans:
            known[plan.function][plan.header] = plan.trips
        functions, order, position = _call_graph(module)
        self.local_prior = {}
        self.entry_prior = {}
        incoming = [defaultdict(Counter) for _ in _UNKNOWN_TRIPS]
        for scenario in incoming:
            scenario["_start"][()] = 1
        structural = Counter({"_start": 1})
        for name in order:
            flow = _FunctionFlow(functions[name])
            # Retain a structural estimate for uncertain transitive counts.
            # Each unknown loop contributes one depth weight. Conditional
            # entries within the current function still use its CFG edges.
            depths = Counter(label for loop in flow.loops for label in loop.blocks)
            _propagate_depth(name, depths, flow.calls, position, structural, depth_weight)
            local_entries, local_blocks = flow.visits((), _UNKNOWN_TRIPS[1], known[name])
            for label, count in local_blocks.items():
                self.local_prior[name, label] = count * structural[name]
            for label, count in local_entries.items():
                self.entry_prior[name, label] = count * structural[name]
            for n, unknown in enumerate(_UNKNOWN_TRIPS):
                contexts = incoming[n].pop(name, {})
                for context, count in contexts.items():
                    entries, visits = flow.visits(context, unknown, known[name])
                    for key, value in entries.items():
                        self.entries[name, key][n] += min(_MAX_COUNT, count * value)
                    for label, value in visits.items():
                        self.blocks[name, label][n] += min(_MAX_COUNT, count * value)
                    for label, call in flow.calls:
                        if position.get(call.extra, -1) <= position[name]:
                            continue
                        weight = min(_MAX_COUNT, count * visits.get(label, 0))
                        if not weight:
                            continue
                        args = tuple(flow.argument(arg, context) for arg in call.args)
                        dest = incoming[n][call.extra]
                        if all(arg is None for arg in args) or (args not in dest and len(dest) >= _MAX_CONTEXTS):
                            args = ()
                        dest[args] += weight

    @staticmethod
    def _score(scenarios, structural):
        low, center, high = sorted(scenarios)
        # Changing a trip assumption fourfold in two nested loops can move a
        # count sixteenfold. Beyond that range anchor the rank in call depth.
        estimate = max(low, min(high, structural)) if high > 16 * low else center
        # Equal flow can arrive through a loop or through a straight edge.
        # Residual floating-point error must not decide a size tie.
        return float(f"{estimate:.12g}")

    def block(self, function, label):
        key = function, label
        return self._score(self.blocks.get(key, (0, 0, 0)), self.local_prior.get(key, 0))

    def loop_entries(self, function, header):
        key = function, header
        return self._score(self.entries.get(key, (0, 0, 0)), self.entry_prior.get(key, 0))
