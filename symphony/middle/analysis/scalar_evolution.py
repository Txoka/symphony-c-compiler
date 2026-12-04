"""Recognize affine SSA recurrences and prove non-wrapping loop bounds."""

from dataclasses import dataclass


@dataclass(frozen=True)
class AffineRecurrence:
    initial: int
    step: int


@dataclass(frozen=True)
class CountedRange:
    recurrence: AffineRecurrence
    start: int
    max_iterations: int
    exit_value: int
    body_blocks: frozenset
    exact: bool


def affine_recurrence(phi, loop, definitions):
    """Recognize a common constant step on every backedge of a header phi."""
    if phi is None or phi.op != "phi" or not phi.type.integer:
        return None
    entries = [value for label, value in phi.extra if label not in loop.blocks]
    updates = {label: value for label, value in phi.extra if label in loop.blocks}
    if len(entries) != 1 or updates.keys() != {label for label, _ in loop.back_edges}:
        return None
    steps = set()
    for value in updates.values():
        update = definitions.get(value)
        if update is None or update.op != "binary" or update.type.size != phi.type.size:
            return None
        left, right = update.args
        if update.extra == "+" and right == phi.dst:
            left, right = right, left
        step = definitions.get(right)
        if (left != phi.dst or update.extra not in ("+", "-")
                or step is None or step.op != "const"):
            return None
        # The signed representative supports both subtraction and an
        # unsigned addition of a negative constant in the same word width.
        bits = 8 * phi.type.size
        delta = (step.extra + (1 << (bits - 1))) % (1 << bits) - (1 << (bits - 1))
        steps.add(delta if update.extra == "+" else -delta)
    if len(steps) != 1:
        return None
    return AffineRecurrence(entries[0], steps.pop())


_INVERT = {"<": ">=", "<=": ">", ">": "<=", ">=": "<"}
_SWAP = {"<": ">", "<=": ">=", ">": "<", ">=": "<="}


def continuation_condition(cfg, loop, definitions):
    """Normalize a header test as index OP bound on the continuation edge."""
    header = cfg.by_label[loop.header]
    test = header.terminator()
    if test is None or test.op != "cbranch_if" or test.extra[0] not in _INVERT:
        return None
    op, target = test.extra
    target = cfg.label_blocks.get(target, target)
    if len(header.successors) != 2 or sum(s in loop.blocks for s in header.successors) != 1:
        return None
    if target not in loop.blocks:
        op = _INVERT[op]
    index, bound = test.args
    phi, limit = definitions.get(index), definitions.get(bound)
    if limit in header.instructions and limit.op == "phi":
        index, bound = bound, index
        phi = limit
        op = _SWAP[op]
    if (phi not in header.instructions or phi.op != "phi" or not test.type.integer
            or phi.type.size != test.type.size or phi.type.signed != test.type.signed):
        return None
    return op, index, bound


def counted_range(cfg, loop, definitions):
    """Return the index and its body range for a monotone constant-bound loop."""
    condition = continuation_condition(cfg, loop, definitions)
    if condition is None:
        return None
    op, index, bound = condition
    header = cfg.by_label[loop.header]
    phi, limit = definitions[index], definitions.get(bound)
    if limit is None or limit.op != "const":
        return None
    recurrence = affine_recurrence(phi, loop, definitions)
    if recurrence is None:
        return None
    initial = definitions.get(recurrence.initial)
    if initial is None or initial.op != "const":
        return None
    trips = monotone_trip_count(initial.extra, recurrence.step, op, limit.extra, phi.type)
    if trips is None:
        return None
    start, count, end = trips
    body = frozenset(loop.blocks - {header.label})
    exact = all(cfg.by_label[label].successors
                and all(s in loop.blocks for s in cfg.by_label[label].successors)
                for label in body)
    return index, CountedRange(recurrence, start, count, end, body, exact)


def monotone_trip_count(start, step, op, stop, type_):
    """Return normalized start, count, and exit value when no update wraps."""
    modulus = 1 << (8 * type_.size)
    lower = -(modulus // 2) if type_.signed else 0
    upper = lower + modulus - 1
    start = (start - lower) % modulus + lower
    stop = (stop - lower) % modulus + lower
    if step > 0 and op in ("<", "<="):
        distance = stop - start + (op == "<=")
    elif step < 0 and op in (">", ">="):
        distance = start - stop + (op == ">=")
    else:
        return None
    count = max(0, (distance + abs(step) - 1) // abs(step))
    end = start + count * step
    if lower <= end <= upper:
        return start, count, end
    return None
