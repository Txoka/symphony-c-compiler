"""Delay an ordinary read and its dependent copies until the arm using it."""

from collections import defaultdict

from ..analysis.cfg import build_cfg
from ..analysis.dominance import build_dominator_tree
from ..analysis.memory import SCALAR


def _guard_trace(cfg, guard):
    """Straight-line path to a test, including fallthrough-only blocks."""
    trace = [guard]
    seen = {guard.label}
    while len(trace[-1].predecessors) == 1:
        pred = cfg.by_label[trace[-1].predecessors[0]]
        if len(pred.successors) != 1 or pred.label in seen:
            break
        trace.append(pred)
        seen.add(pred.label)
    return list(reversed(trace))


def sink_conditional_loads(function):
    cfg = build_cfg(function)
    tree = build_dominator_tree(cfg)
    locations = {}
    uses = defaultdict(list)
    for block in cfg.blocks:
        for item in block.instructions:
            locations[id(item)] = block.label
            if item.op == "phi":
                for label, value in item.extra:
                    uses[value].append((label, None))
            else:
                for value in item.args:
                    uses[value].append((None, item))

    changed = False
    for label in tree.order:
        guard = cfg.by_label[label]
        if len(guard.successors) != 2:
            continue
        arms = [cfg.by_label[s] for s in guard.successors if cfg.by_label[s].predecessors == [label]]
        if not arms:
            continue
        trace = _guard_trace(cfg, guard)
        arms = [arm for arm in arms if arm not in trace and arm is not cfg.blocks[0]]
        if not arms:
            continue
        reads = set()
        for block in trace:
            for item in block.instructions:
                if (item.op == "load" and "volatile" not in item.type.qualifiers
                        or item.op in ("copy", "cast") and item.args[0] in reads):
                    reads.add(item.dst)

        moves = defaultdict(list)
        moved = set()
        address_values = set()
        blocked = False
        for block in reversed(trace):
            for item in reversed(block.instructions):
                load = item.op == "load" and item.dst in reads
                if not load and item.op not in SCALAR:
                    blocked = True
                from_read = item.dst in reads and (not load or not blocked)
                address = item.dst in address_values and (
                    item.op in ("local_addr", "global_addr", "const", "copy", "cast")
                    or item.op == "binary" and item.extra in ("+", "-", "*", "<<"))
                if not (from_read or address):
                    continue
                consumers = {edge or locations[id(user)] for edge, user in uses[item.dst]}
                if not consumers:
                    continue
                for arm in arms:
                    if all(tree.dominates(arm.label, consumer) for consumer in consumers):
                        moves[arm.label].append(item)
                        moved.add(id(item))
                        locations[id(item)] = arm.label
                        address_values.update(item.args)
                        break
        if moved:
            for block in trace:
                block.instructions = [i for i in block.instructions if id(i) not in moved]
            for target, items in moves.items():
                dest = cfg.by_label[target]
                start = next((i for i, op in enumerate(dest.instructions)
                              if op.op not in ("phi", "label")), len(dest.instructions))
                dest.instructions[start:start] = reversed(items)
            changed = True
    return changed
