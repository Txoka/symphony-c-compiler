"""Recognize counted zero fills on private frame storage."""

from ..analysis.cfg import build_cfg
from ..analysis.dominance import build_dominator_tree, find_natural_loops
from ..ir import Instruction


def recognize_local_zero_fills(function):
    changed = False
    while _recognize_one(function):
        changed = True
    return changed


def _recognize_one(function):
    cfg = build_cfg(function)
    definitions = {
        item.dst: item for block in cfg.blocks for item in block.instructions
        if item.dst is not None
    }

    def constant(value):
        item = definitions.get(value)
        return item.extra if item is not None and item.op == "const" else None

    for loop in find_natural_loops(build_dominator_tree(cfg)):
        header = cfg.by_label[loop.header]
        test = header.terminator()
        entries = [p for p in header.predecessors if p not in loop.blocks]
        if (
            test is None or test.op != "cbranch_if" or test.extra[0] != ">="
            or len(entries) != 1 or len(loop.back_edges) != 1
        ):
            continue
        index, bound = test.args
        count = constant(bound)
        exit_label = cfg.label_blocks.get(test.extra[1], test.extra[1])
        if count is None or count <= 0 or exit_label in loop.blocks:
            continue
        latch, _ = next(iter(loop.back_edges))
        # The compare must own the only exit. Stores on the continuing path
        # must execute once per iteration, with no branches that skip them.
        internal = [cfg.by_label[label] for label in loop.blocks if label != loop.header]
        if any(len(block.predecessors) != 1 or len(block.successors) != 1 for block in internal):
            continue
        items = [item for label in loop.blocks for item in cfg.by_label[label].instructions]
        stores = [item for item in items if item.op == "store"]
        if len(stores) != 1 or stores[0] in header.instructions:
            continue
        store = stores[0]
        address, stored = store.args
        width = store.type.size
        if "volatile" in store.type.qualifiers or width not in (1, 2, 4) or constant(stored) != 0:
            continue

        def recurrence(value, amount):
            phi = definitions.get(value)
            if phi is None or phi.op != "phi" or phi not in header.instructions:
                return None, None
            incoming = dict(phi.extra)
            update = definitions.get(incoming.get(latch))
            if (
                update is None or update.op != "binary" or update.extra != "+"
                or update.args[0] != value or constant(update.args[1]) != amount
                or update not in cfg.by_label[latch].instructions
            ):
                return None, None
            return incoming.get(entries[0]), update

        start, index_update = recurrence(index, 1)
        base, pointer_update = recurrence(address, width)
        local = definitions.get(base)
        length = count * width
        if (
            constant(start) != 0 or local is None or local.op != "local_addr"
            or local.type.base is None or length > local.type.base.size
            or count >= 1 << (test.type.size * 8 - int(test.type.signed))
        ):
            continue
        # Every operation removed by the rewrite is accounted for below.
        # In particular, no other memory effects or loop results can escape.
        kept = {id(test), id(store), id(index_update), id(pointer_update),
                id(definitions[index]), id(definitions[address])}
        if any(item.op not in ("label", "jump", "const") and id(item) not in kept for item in items):
            continue
        removed_values = {item.dst for item in items if item.dst is not None}
        if any(
            operand in removed_values
            for block in cfg.blocks if block.label not in loop.blocks
            for item in block.instructions
            for operand in ((v for _, v in item.extra) if item.op == "phi" else item.args)
        ):
            continue
        header.instructions = [
            *(item for item in header.instructions if item.op == "label"),
            Instruction("zero", None, (base,), extra=length),
            Instruction("jump", extra=exit_label),
        ]
        function.blocks = [
            block for block in cfg.blocks if block is header or block.label not in loop.blocks
        ]
        return True
    return False
