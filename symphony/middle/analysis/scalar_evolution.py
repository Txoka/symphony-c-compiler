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


def affine_recurrence(phi, loop, definitions, *, pointers=False):
    """Recognize a common constant step on every backedge of a header phi."""
    if (phi is None or phi.op != "phi"
            or not (phi.type.integer or (pointers and phi.type.kind == "pointer"))):
        return None
    entries = [value for label, value in phi.extra if label not in loop.blocks]
    updates = {label: value for label, value in phi.extra if label in loop.blocks}
    if len(entries) != 1 or updates.keys() != {label for label, _ in loop.back_edges}:
        return None
    steps = set()
    for value in updates.values():
        update = definitions.get(value)
        if pointers and phi.type.kind == "pointer":
            update = definitions.get(_strip_word_conversions(value, definitions, phi.type.size))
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


def continuation_condition(cfg, loop, definitions, *, expanded=False):
    """Normalize a header test as index OP bound on the continuation edge."""
    header = cfg.by_label[loop.header]
    test = header.terminator()
    if test is None:
        return None
    if test.op == "cbranch_if":
        op, target = test.extra
        args, type_ = test.args, test.type
    elif expanded and test.op == "branch_if":
        taken_on_true, target = test.extra
        comparison = definitions.get(test.args[0])
        if comparison is None or comparison.op != "binary":
            return None
        op = comparison.extra
        args, type_ = comparison.args, comparison.type
        if not taken_on_true:
            op = _invert_comparison(op, expanded)
    else:
        return None
    if _invert_comparison(op, expanded) is None:
        return None
    target = cfg.label_blocks.get(target, target)
    if len(header.successors) != 2 or sum(s in loop.blocks for s in header.successors) != 1:
        return None
    if target not in loop.blocks:
        op = _invert_comparison(op, expanded)
    index, bound = args
    phi, limit = definitions.get(index), definitions.get(bound)
    if limit in header.instructions and limit.op == "phi":
        index, bound = bound, index
        phi = limit
        op = _SWAP.get(op, op)
    if (phi not in header.instructions or phi.op != "phi"
            or not (type_.integer or (expanded and type_.kind == "pointer"))
            or (expanded and phi.type.kind != type_.kind)
            or phi.type.size != type_.size or phi.type.signed != type_.signed):
        return None
    return op, index, bound



def _invert_comparison(op, expanded):
    if expanded and op in ("==", "!="):
        return "!=" if op == "==" else "=="
    return _INVERT.get(op)


def _strip_word_conversions(value, definitions, width):
    while value in definitions:
        item = definitions[value]
        if item.op not in ("copy", "cast") or item.type.size != width:
            break
        source = definitions.get(item.args[0])
        if source is None or source.type.size != width:
            break
        value = source.dst
    return value


def _object_offset(value, definitions, width):
    """Recognize a fixed-size object address plus a constant byte offset."""
    offset = 0
    modulus = 1 << (8 * width)
    while True:
        value = _strip_word_conversions(value, definitions, width)
        item = definitions.get(value)
        if item is None or item.type.size != width:
            return None
        if item.op in ("local_addr", "global_addr"):
            size = item.type.base.size
            if 0 <= offset <= size:
                return (item.op, item.extra), size, offset
            return None
        if item.op != "binary" or item.extra not in ("+", "-"):
            return None
        base, delta = item.args
        if item.extra == "+" and definitions.get(base) is not None and definitions[base].op == "const":
            base, delta = delta, base
        delta = definitions.get(delta)
        if delta is None or delta.op != "const":
            return None
        displacement = (delta.extra + modulus // 2) % modulus - modulus // 2
        offset += displacement if item.extra == "+" else -displacement
        value = base


def exact_affine_trip_count(cfg, loop, definitions):
    """Prove a header-controlled trip count without simulating iterations."""
    condition = continuation_condition(cfg, loop, definitions, expanded=True)
    if condition is None:
        return None
    op, index, stop = condition
    phi = definitions[index]
    recurrence = affine_recurrence(phi, loop, definitions, pointers=True)
    if recurrence is None:
        return None
    if phi.type.kind == "pointer":
        initial = _object_offset(recurrence.initial, definitions, phi.type.size)
        limit = _object_offset(stop, definitions, phi.type.size)
        if initial is None or limit is None or initial[:2] != limit[:2]:
            return None
        trip = monotone_trip_count(initial[2], recurrence.step, op, limit[2], phi.type)
        if trip is None or trip[2] > initial[1]:
            return None
    else:
        start, limit = definitions.get(recurrence.initial), definitions.get(stop)
        if start is None or limit is None or start.op != "const" or limit.op != "const":
            return None
        trip = monotone_trip_count(start.extra, recurrence.step, op, limit.extra, phi.type)
        if trip is None:
            return None
    header = cfg.by_label[loop.header]
    if any(not cfg.by_label[label].successors
           or any(s not in loop.blocks for s in cfg.by_label[label].successors)
           for label in loop.blocks if label != header.label):
        return None
    return trip[1]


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
    if op == "!=":
        if start == stop:
            return start, 0, start
        if step and (stop - start) % step == 0 and (stop - start) // step > 0:
            return start, (stop - start) // step, stop
        return None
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
