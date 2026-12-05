"""CFG liveness and interference analysis for SSA register allocation."""

from collections import defaultdict, deque
from contextlib import contextmanager
from contextvars import ContextVar

from ..analysis.cfg import build_cfg
from .optimizations import enabled


def _word_address_casts(instructions):
    """Return pointer/integer casts that preserve all bits of a word register."""
    word_kinds = {
        item.dst: item.type.kind for item in instructions
        if item.dst is not None and item.type.kind in ("int", "pointer") and item.type.size == 4
    }
    return {
        (item.dst, item.args[0]) for item in instructions
        if item.op == "cast"
        and item.dst in word_kinds
        and item.args[0] in word_kinds
        and word_kinds[item.dst] != word_kinds[item.args[0]]
    }


def integer_register_casts(instructions):
    """Prove integer casts that preserve the existing 32-bit representation."""
    if not enabled("representation_preserving_integer_casts"):
        return set()

    definitions = {}
    for item in instructions:
        if item.dst is not None:
            definitions.setdefault(item.dst, []).append(item)

    extended = set()
    while True:
        known = {
            value for value, items in definitions.items()
            if value not in extended
            and all(
                item.type.kind == "int" and item.type.size in (1, 2)
                and (
                    item.op in ("load", "cast")
                    or (
                        item.op == "copy" and item.args[0] in extended
                        and all(source.type == item.type for source in definitions[item.args[0]])
                    )
                )
                for item in items
            )
        }
        if not known:
            break
        extended.update(known)

    casts = set()
    for item in instructions:
        if item.op != "cast" or item.type.kind != "int":
            continue
        source = item.args[0]
        if source not in definitions:
            continue
        source_type = definitions[source][0].type
        if source_type.kind != "int" or any(
            definition.type != source_type for definition in definitions[source]
        ):
            continue
        if item.type.size == 4 and (source_type.size == 4 or source in extended):
            casts.add((item.dst, source))
        elif source in extended and (
            (source_type.signed == item.type.signed and source_type.size <= item.type.size)
            or (not source_type.signed and source_type.size < item.type.size)
        ):
            casts.add((item.dst, source))
    return casts


_interference_cache = ContextVar("interference_cache", default=None)


@contextmanager
def reuse_interference_graphs():
    token = _interference_cache.set({} if enabled("reuse_interference_graphs") else None)
    try:
        yield
    finally:
        _interference_cache.reset(token)


def interference_graph(function, *, live_through=None):
    """Return ``(graph, live_across_call)`` for values in *function*.

    Control-flow edges do not clobber ordinary registers: branch selection
    owns the dedicated backend scratch register.  Only calls and the runtime
    arithmetic operations lowered as calls require a callee-saved home.
    """
    cfg = build_cfg(function)
    cache = _interference_cache.get()
    if cache is None:
        return _build_interference_graph(function, cfg, live_through)

    # Graphs are independent of ABI register choices. Effects of instruction
    # identity are confined to the caller's live-through lookup.
    key = (
        live_through is not None, enabled("accurate_call_result_liveness"),
        enabled("representation_preserving_integer_casts"),
        tuple((block.label, tuple(block.successors), tuple(
            (item.op, item.dst, item.args, item.type,
             item.extra if item.op == "binary" else None)
            for item in block.instructions
        )) for block in cfg.blocks),
    )
    cached = cache.get(key)
    if cached is not None:
        graph, across, through = cached
        if live_through is not None:
            items = (item for block in cfg.blocks for item in block.instructions)
            live_through.update((id(item), values) for item, values in zip(items, through, strict=True))
        return graph, across

    graph, across = _build_interference_graph(function, cfg, live_through)
    if len(cache) < 1024:
        through = None if live_through is None else tuple(
            live_through[id(item)] for block in cfg.blocks for item in block.instructions
        )
        cache[key] = graph, across, through
    return graph, across


def _build_interference_graph(function, cfg, live_through):
    # Entry parameters are initialized by the prologue.  Their textual block
    # may also be a loop header, but revisiting that label does not redefine
    # them, so they must not kill their own live range on a back-edge.
    parameters = {
        item.dst
        for block in cfg.blocks
        for item in block.instructions
        if item.op == "param" and item.dst is not None
    }
    use, define = {}, {}
    for block in cfg.blocks:
        used, defined = set(), set()
        for item in block.instructions:
            for value in item.args:
                if isinstance(value, int) and value not in defined:
                    used.add(value)
            if item.dst is not None and item.dst not in parameters:
                defined.add(item.dst)
        use[block.label], define[block.label] = used, defined

    live_in = {block.label: set() for block in cfg.blocks}
    live_out = {block.label: set() for block in cfg.blocks}
    pending = deque(block.label for block in reversed(cfg.blocks))
    queued = set(pending)
    while pending:
        label = pending.popleft()
        queued.remove(label)
        out = set()
        for successor in cfg.by_label[label].successors:
            out.update(live_in[successor])
        live_out[label] = out
        incoming = use[label] | (out - define[label])
        if incoming != live_in[label]:
            live_in[label] = incoming
            for predecessor in cfg.by_label[label].predecessors:
                if predecessor not in queued:
                    pending.append(predecessor)
                    queued.add(predecessor)
    word_casts = _word_address_casts(function.instructions) | integer_register_casts(function.instructions)
    graph, across = defaultdict(set), set()
    accurate = enabled("accurate_call_result_liveness")
    for block in cfg.blocks:
        live = live_out[block.label].copy()
        for item in reversed(block.instructions):
            dst = item.dst
            through = live.difference((dst,)) if live_through is not None else None
            if through is not None:
                live_through[id(item)] = through
            if item.op in ("call", "direct_call") or (item.op == "binary" and item.extra in ("*", "/", "%")):
                # A call's result is defined after the clobber.
                across.update((through if through is not None else live.difference((dst,)))
                              if accurate else live)
            if dst is not None:
                neighbours = graph[dst]
                if item.op == "cast" and (dst, item.args[0]) in word_casts:
                    # At the cast, both values contain the same bits.
                    interfering = (through if through is not None else live).difference((dst, item.args[0]))
                else:
                    interfering = through if through is not None else live
                for other in interfering:
                    if other != dst:
                        neighbours.add(other)
                        graph[other].add(dst)
                if dst not in parameters:
                    live.discard(dst)
            for value in item.args:
                if isinstance(value, int):
                    live.add(value)
    return dict(graph), across


def register_clobber_conflicts(live_through, clobbers):
    """Map each value to hard registers clobbered during its live range."""
    conflicts = {}
    for instruction, registers in clobbers.items():
        for value in live_through[instruction]:
            conflicts.setdefault(value, set()).update(registers)
    return conflicts


def copy_coalescing_groups(function, values, graph, pinned=None):
    """Return conservative, non-interfering webs of copy-related values.

    SSA destruction spells phi assignments as ordinary copies.  Keeping their
    source and destination in separate allocation decisions needlessly emits a
    move on every traversed edge.  Merge the two webs when none of their
    members interfere.  This deliberately uses the complete group-to-group
    interference test rather than a local instruction heuristic, so later
    additions to the allocator cannot make an accepted merge unsound.

    ``pinned`` maps values with ABI-mandated homes to their register.  Two
    differently pinned webs must remain distinct even when they do not overlap.
    """
    values = set(values)
    pinned = pinned or {}
    parent = {value: value for value in values}
    members = {value: {value} for value in values}

    def find(value):
        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value

    def pinned_register(group):
        homes = {pinned[value] for value in members[group] if value in pinned}
        return next(iter(homes)) if homes else None

    # Repeated copies are more profitable and are considered first.  Stable
    # value ordering makes generated code reproducible across Python versions.
    weights = {}
    instructions = function.instructions
    word_casts = (
        _word_address_casts(instructions) if enabled("word_address_cast_coalescing") else set()
    )
    word_casts |= integer_register_casts(instructions)
    for instruction in instructions:
        if (
            instruction.dst in values
            and len(instruction.args) == 1
            and instruction.args[0] in values
            and (
                instruction.op == "copy"
                or (
                    instruction.op == "cast"
                    and (instruction.dst, instruction.args[0]) in word_casts
                )
            )
        ):
            pair = tuple(sorted((instruction.dst, instruction.args[0])))
            if pair[0] != pair[1]:
                weights[pair] = weights.get(pair, 0) + 1

    for (left, right), _ in sorted(
        weights.items(), key=lambda item: (-item[1], item[0])
    ):
        left, right = find(left), find(right)
        if left == right:
            continue
        left_pin, right_pin = pinned_register(left), pinned_register(right)
        if left_pin is not None and right_pin is not None and left_pin != right_pin:
            continue
        if any(
            other in graph.get(value, ())
            for value in members[left]
            for other in members[right]
        ):
            continue
        # Prefer the pinned root, then the larger web, to limit parent depth.
        if right_pin is not None or (
            left_pin is None and len(members[right]) > len(members[left])
        ):
            left, right = right, left
        parent[right] = left
        members[left].update(members.pop(right))

    return [members[root] for root in sorted(members)]
