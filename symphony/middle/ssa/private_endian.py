"""Use native words for a private buffer with consistently little-endian accesses."""

from collections import defaultdict
from copy import deepcopy

from ..analysis.cfg import build_cfg
from ..analysis.dominance import build_dominator_tree, find_natural_loops
from ..ir import Instruction
from ..model import UINT
from .value_numbering import affine_word_values


def _definitions(fn):
    return {i.dst: i for i in fn.instructions if i.dst is not None}


def _const(defs, value):
    item = defs.get(value)
    return item.extra if item is not None and item.op == "const" else None


def _word_source(value, defs):
    while value in defs:
        item = defs[value]
        if (item.op not in ("copy", "cast") or item.type.size != 4
                or item.args[0] not in defs or defs[item.args[0]].type.size != 4):
            break
        value = item.args[0]
    return value


def _little_endian_store(fn):
    if len(fn.params) != 2 or len(fn.blocks) != 1:
        return False
    defs = _definitions(fn)
    params = {item.extra[0]: item.dst for item in fn.instructions if item.op == "param"}
    if set(params) != {1, 2}:
        return False
    address, word = params[1], params[2]
    if defs[address].type.kind != "pointer" or defs[word].type.size != 4 or not defs[word].type.integer:
        return False
    affine, _, _ = affine_word_values(defs.get)
    offsets = set()
    for item in fn.instructions:
        if item.op in ("label", "param", "const", "copy", "cast"):
            continue
        if item.op == "binary" and item.extra in ("+", "-", ">>"):
            continue
        if item.op == "return" and not item.args:
            continue
        if item.op != "store" or item.type.size != 1 or "volatile" in item.type.qualifiers:
            return False
        offset, terms = affine(item.args[0])
        if terms != ((address, 1),) or offset in offsets or offset >= 4:
            return False
        value = item.args[1]
        stored = defs.get(value)
        if stored is not None and stored.op == "cast" and stored.type.size == 1:
            value = stored.args[0]
        value = _word_source(value, defs)
        if offset == 0:
            if value != word:
                return False
        else:
            shift = defs.get(value)
            if (shift is None or shift.op != "binary" or shift.extra != ">>"
                    or shift.type.size != 4 or _word_source(shift.args[0], defs) != word
                    or _const(defs, shift.args[1]) != 8 * offset):
                return False
        offsets.add(offset)
    return offsets == {0, 1, 2, 3}


def _counted_ranges(cfg, defs):
    """Prove unsigned induction ranges on the body side of a header test."""
    ranges = {}
    for loop in find_natural_loops(build_dominator_tree(cfg)):
        header = cfg.by_label[loop.header]
        test = header.terminator()
        if (test is None or test.op != "cbranch_if" or test.extra[0] != ">="
                or test.type.signed or test.type.size != 4
                or cfg.label_blocks.get(test.extra[1], test.extra[1]) in loop.blocks):
            continue
        index, bound = test.args
        phi = defs.get(index)
        limit = _const(defs, bound)
        if (phi is None or phi.op != "phi" or phi not in header.instructions
                or limit is None or not 0 < limit <= 0xffffffff):
            continue
        entries = [v for name, v in phi.extra if name not in loop.blocks]
        if len(entries) != 1:
            continue
        start = _const(defs, entries[0])
        if start is None or not 0 <= start < limit:
            continue
        steps = set()
        for name, value in phi.extra:
            if name not in loop.blocks:
                continue
            update = defs.get(value)
            if (update is None or update.op != "binary" or update.extra != "+"
                    or update.type.size != 4 or update.args[0] != index):
                break
            steps.add(_const(defs, update.args[1]))
        else:
            if len(steps) != 1:
                continue
            step = steps.pop()
            if step is None or step <= 0:
                continue
            last = start + (limit - start - 1) // step * step
            if last + step <= 0xffffffff:
                ranges[index] = loop.blocks - {header.label}, start, last, step
    return ranges


def _read_word(root, defs, users, locations, address):
    """Match an exclusive tree of four zero-extended byte loads."""
    leaves, members = {}, set()

    def collect(value, shift=0):
        item = defs.get(value)
        if (item is None or value in members or locations[value] != locations[root]
                or item.type.size != 4 and item.op != "load"):
            return False
        members.add(value)
        if item.op == "binary" and item.extra == "|" and shift == 0:
            return all(collect(arg) for arg in item.args)
        if item.op == "binary" and item.extra == "<<" and shift == 0:
            count = _const(defs, item.args[1])
            return count in (8, 16, 24) and collect(item.args[0], count)
        if item.op in ("cast", "copy"):
            return collect(item.args[0], shift)
        if (item.op == "load" and item.type.size == 1 and not item.type.signed
                and "volatile" not in item.type.qualifiers and shift not in leaves):
            leaves[shift] = item
            return True
        return False

    if not collect(root) or set(leaves) != {0, 8, 16, 24}:
        return None
    if any(not users[value] <= members for value in members - {root}):
        return None
    first = leaves[0].args[0]
    base, terms = address(first)
    if any(address(load.args[0]) != ((base + bits // 8) & 0xffffffff, terms)
           for bits, load in leaves.items()):
        return None
    return first, {load.dst for load in leaves.values()}


def _native_buffers(fn, writers):
    sizes = {s.key: s.type.size for s in fn.locals
             if s.type.align >= 4 and s.type.size >= 4 and "volatile" not in s.type.qualifiers}
    if not sizes:
        return False
    defs = _definitions(fn)
    roots = {v: item.extra for v, item in defs.items()
             if item.op == "local_addr" and item.extra in sizes}
    if not roots:
        return False
    affine, _, _ = affine_word_values(defs.get)
    representatives = {name: v for v, name in roots.items()}
    cfg = build_cfg(fn)
    ranges = _counted_ranges(cfg, defs)
    locations, positions, users = {}, {}, defaultdict(set)
    for block in fn.blocks:
        for index, item in enumerate(block.instructions):
            if item.dst is not None:
                locations[item.dst], positions[item.dst] = block.label, index
            args = (v for _, v in item.extra) if item.op == "phi" else item.args
            for value in args:
                users[value].add(item.dst)

    def owner(value):
        return {roots[v] for v, _ in affine(value)[1] if v in roots}

    def address(value):
        offset, terms = affine(value)
        return offset, tuple(sorted((representatives[roots[v]] if v in roots else v, c)
                                    for v, c in terms))

    def span(value, block, width):
        low, terms = affine(value)
        base = [(roots[v], c) for v, c in terms if v in roots]
        if len(base) != 1 or base[0][1] != 1:
            return None
        name = base[0][0]
        scalars = [(v, c) for v, c in terms if v not in roots]
        high, stride = low, 0
        if scalars:
            if len(scalars) != 1:
                return None
            index, scale = scalars[0]
            range_ = ranges.get(index)
            if range_ is None or block not in range_[0]:
                return None
            _, start, last, step = range_
            low += scale * start
            high += scale * last
            stride = scale * step
        if high + width > sizes[name]:
            return None
        return name, low, high + width, stride

    writes = defaultdict(dict)
    reads = defaultdict(dict)
    allowed_loads = defaultdict(set)
    for block in fn.blocks:
        for item in block.instructions:
            if (item.op == "direct_call" and item.extra in writers
                    and item.type.kind == "void" and len(item.args) == 2 and not users[item.dst]):
                window = span(item.args[0], block.label, 4)
                if window and window[2] == window[1] + 4 and window[1] % 4 == 0:
                    writes[window[0]][id(item)] = window[1]
            elif item.op == "binary" and item.extra == "|":
                matched = _read_word(item.dst, defs, users, locations, address)
                if matched is None:
                    continue
                addr, loads = matched
                first = min(positions[value] for value in loads)
                if any(step.op == "direct_call" and step.extra in writers
                       for step in block.instructions[first:positions[item.dst]]):
                    continue
                window = span(addr, block.label, 4)
                if window and window[1] % 4 == window[3] % 4 == 0:
                    reads[window[0]][item.dst] = (addr, window)
                    allowed_loads[window[0]].update(loads)
    promoted = set()
    for name in writes.keys() & reads.keys():
        offsets = set(writes[name].values())
        start, stop = min(offsets), max(offsets) + 4
        if offsets != set(range(start, stop, 4)) or any(
            low < start or high > stop for _, (_, low, high, _) in reads[name].values()
        ):
            continue
        valid = True
        for block in fn.blocks:
            if not valid:
                break
            for item in block.instructions:
                args = tuple(v for _, v in item.extra) if item.op == "phi" else item.args
                for pos, value in enumerate(args):
                    if name not in owner(value):
                        continue
                    if (item.op in ("copy", "cast") or item.op == "binary"
                            and item.extra in ("+", "-", "<<")) and item.dst is not None and owner(item.dst) == {name}:
                        continue
                    if pos == 0 and (id(item) in writes[name] or item.dst in allowed_loads[name]):
                        continue
                    if pos == 0 and item.op in ("load", "store", "zero"):
                        width = item.extra if item.op == "zero" else item.type.size
                        window = span(value, block.label, width)
                        if window and (window[2] <= start or window[1] >= stop):
                            continue
                    valid = False
        if valid:
            promoted.add(name)
    if not promoted:
        return False
    rewritten_writes = {item_id for name in promoted for item_id in writes[name]}
    rewritten_reads = {value: addr for name in promoted
                       for value, (addr, _) in reads[name].items()}
    for block in fn.blocks:
        block.instructions = [
            Instruction("store", args=item.args, type=UINT) if id(item) in rewritten_writes
            else Instruction("load", item.dst, (rewritten_reads[item.dst],), item.type)
            if item.dst in rewritten_reads else item
            for item in block.instructions
        ]
    return True


def normalize_private_endian_buffers(module):
    writers = {fn.name for fn in module.functions if _little_endian_store(fn)}
    if not writers:
        return None, []
    candidate = deepcopy(module)
    changed = [fn for fn in candidate.functions if _native_buffers(fn, writers)]
    return candidate, changed
