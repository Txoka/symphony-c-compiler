"""Move one invariant choice of affine offsets out of a natural loop."""

from dataclasses import replace

from ..analysis.cfg import build_cfg
from ..analysis.dominance import build_dominator_tree, find_natural_loops
from ..ir import BasicBlock, Instruction
from ..model import UINT


def _affine_word(value, definitions):
    """Return a base value, optional operator, and immediate offset."""
    def source(value):
        item = definitions.get(value)
        while item is not None and item.op in ("cast", "copy") and item.type.size == 4:
            original = definitions.get(item.args[0])
            if original is None or original.type.size != 4:
                break
            value, item = item.args[0], original
        return value

    value = source(value)
    item = definitions.get(value)
    if item is not None and item.op == "binary" and item.extra in ("+", "-") and item.type.size == 4:
        base, stride = map(source, item.args)
        offset = definitions.get(stride)
        if item.extra == "+" and (offset is None or offset.op != "const"):
            base, stride = stride, base
            offset = definitions.get(stride)
        if offset is not None and offset.op == "const":
            return base, item.extra, offset.extra & 0xFFFFFFFF
    return value, None, 0


def _hoist_one_choice(function):
    cfg = build_cfg(function)
    tree = build_dominator_tree(cfg)
    loops = sorted(find_natural_loops(tree), key=lambda loop: (len(loop.blocks), loop.header))
    if not loops:
        return False
    definitions, defining_blocks = {}, {}
    for block in cfg.blocks:
        for item in block.instructions:
            if item.dst is not None:
                definitions[item.dst], defining_blocks[item.dst] = item, block.label

    for loop in loops:
        header = cfg.by_label[loop.header]
        entries = [label for label in header.predecessors if label not in loop.blocks]
        if len(entries) != 1:
            continue
        entry = cfg.by_label[entries[0]]
        if entry.successors != [header.label]:
            continue
        entry_end = entry.terminator()
        if entry_end is not None and entry_end.op != "jump":
            continue
        for source in cfg.blocks:
            branch = source.terminator()
            if (source.label not in loop.blocks or branch is None
                    or branch.op not in ("branch_if", "cbranch_if")
                    or len(source.successors) != 2 or any(
                        defining_blocks.get(value) in loop.blocks
                        or not tree.dominates(defining_blocks.get(value), entry.label)
                        for value in branch.args
                    )):
                continue
            taken = cfg.label_blocks.get(branch.extra[1], branch.extra[1])
            other = next(label for label in source.successors if label != taken)
            arms = [cfg.by_label[label] for label in (taken, other)]
            if any(
                arm.label not in loop.blocks or arm.label in (header.label, source.label)
                or arm.predecessors != [source.label] or len(arm.successors) != 1
                or any(item.op not in ("label", "const", "copy", "cast", "jump")
                       and (item.op != "binary" or item.extra not in ("+", "-"))
                       for item in arm.instructions)
                for arm in arms
            ) or arms[0].successors != arms[1].successors:
                continue
            join = cfg.by_label[arms[0].successors[0]]
            if (join.label not in loop.blocks or join.label == header.label
                    or set(join.predecessors) != {taken, other}):
                continue
            phis = [item for item in join.instructions if item.op == "phi"]
            arm_values = {item.dst for arm in arms for item in arm.instructions if item.dst is not None}
            if any(
                value in arm_values
                for block in cfg.blocks if block.label not in (taken, other)
                for item in block.instructions if block is not join or item.op != "phi"
                for value in ((v for _, v in item.extra) if item.op == "phi" else item.args)
            ):
                continue
            offsets = set()
            matches = []
            for phi in phis:
                if phi.type.size != 4 or not phi.type.integer:
                    break
                incoming = dict(phi.extra)
                base, op, left = _affine_word(incoming[taken], definitions)
                other_base, other_op, right = _affine_word(incoming[other], definitions)
                if base != other_base or op != other_op or base in arm_values:
                    break
                if op:
                    offsets.add((left, right))
                matches.append((phi, base, op))
            # One selected offset replaces the invariant condition in the
            # loop. Multiple offsets can increase register pressure.
            if len(matches) != len(phis) or len(offsets) != 1:
                continue
            _rewrite(function, cfg, source, join, arms, header, entry, matches, offsets.pop())
            return True
    return False


def _rewrite(function, cfg, source, join, arms, header, entry, matches, offsets):
    prefix = source.label + ".offset"
    while any(prefix + ending in cfg.by_label or prefix + ending in cfg.label_blocks
              for ending in (".true", ".false", ".join")):
        prefix += "_"
    yes, no, merge = (prefix + ending for ending in (".true", ".false", ".join"))
    left, right, chosen = range(function.values, function.values + 3)
    function.values += 3
    branch = source.terminator()
    if entry.terminator() is not None:
        entry.instructions.pop()
    entry.instructions.append(replace(branch, extra=(branch.extra[0], yes)))
    new_blocks = [
        BasicBlock(no, [Instruction("const", right, (), UINT, offsets[1]),
                        Instruction("jump", extra=merge)]),
        BasicBlock(yes, [Instruction("const", left, (), UINT, offsets[0]),
                         Instruction("jump", extra=merge)]),
        BasicBlock(merge, [Instruction("phi", chosen, (), UINT, ((no, right), (yes, left))),
                           Instruction("jump", extra=header.label)]),
    ]
    for target in (*new_blocks, join, header):
        if not any(item.op == "label" and item.extra == target.label for item in target.instructions):
            target.instructions.insert(0, Instruction("label", extra=target.label))
    for item in header.instructions:
        if item.op == "phi":
            item.extra = tuple(
                (merge if label == entry.label else label, value) for label, value in item.extra
            )
    source.instructions[-1] = Instruction("jump", extra=join.label)
    rewritten = [
        Instruction("binary", phi.dst, (base, chosen), phi.type, op)
        if op else Instruction("copy", phi.dst, (base,), phi.type)
        for phi, base, op in matches
    ]
    join.instructions = [
        *(item for item in join.instructions if item.op == "label"),
        *rewritten,
        *(item for item in join.instructions if item.op not in ("phi", "label")),
    ]
    removed = {arm.label for arm in arms}
    function.blocks = []
    for block in cfg.blocks:
        if block.label in removed:
            continue
        function.blocks.append(block)
        if block is entry:
            function.blocks.extend(new_blocks)


def hoist_invariant_affine_choices(function):
    changed = False
    while _hoist_one_choice(function):
        changed = True
    return changed
