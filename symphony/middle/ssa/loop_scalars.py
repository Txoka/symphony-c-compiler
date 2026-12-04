"""Forward a loop's last stored scalar across its backedges, keeping all stores."""

from collections import defaultdict

from ..analysis.cfg import build_cfg
from ..analysis.dominance import build_dominator_tree, find_natural_loops
from ..analysis.memory import MemoryLocations, instruction_writes
from ..ir import Instruction


def _stored_value(store, locations):
    # A narrow store truncates its operand. Forward only a value already
    # represented at the width and signedness a subsequent load would produce.
    value = store.args[1]
    definition = locations.definitions.get(value)
    if store.type.size == 4 or (definition is not None and definition.type == store.type):
        return value
    return None


def _previous_value(cfg, label, region, type_, locations, writes):
    """Find a reaching value without adding a speculative entry load."""
    seen = set()
    while label not in seen:
        seen.add(label)
        block = cfg.by_label[label]
        for item in reversed(block.instructions):
            if item.op in ("load", "store") and item.type == type_:
                access = locations.access(item.args[0], type_.size)
                if access == region and "volatile" not in type_.qualifiers:
                    return item.dst if item.op == "load" else _stored_value(item, locations)
            if any(w is None or w.overlaps(region) for w in writes(item)):
                return None
        if len(block.predecessors) != 1:
            break
        label = block.predecessors[0]
    return None


def forward_loop_scalars(function, globals_, summaries):
    cfg = build_cfg(function)
    tree = build_dominator_tree(cfg)
    locations = MemoryLocations(function, globals_, parameter_fields=True)
    def writes(item):
        return instruction_writes(item, locations, summaries)

    changed = False
    for loop in sorted(find_natural_loops(tree), key=lambda lp: (len(lp.blocks), lp.header)):
        header = cfg.by_label[loop.header]
        entries = set(header.predecessors) - loop.blocks
        if len(entries) != 1:
            continue
        entry, = entries
        latches = set(header.predecessors) - entries
        loads = defaultdict(list)
        modifications = []
        for label in sorted(loop.blocks, key=cfg.index_of):
            for item in cfg.by_label[label].instructions:
                if item.op == "load" and "volatile" not in item.type.qualifiers:
                    region = locations.access(item.args[0], item.type.size)
                    if region is not None and region.offset is not None:
                        loads[region, item.type].append((label, item))
                modifications.extend((r, label, item) for r in writes(item))
        for (region, type_), reads in loads.items():
            overlapping = [(r, label, item) for r, label, item in modifications
                           if r is None or r.overlaps(region)]
            seed = _previous_value(cfg, entry, region, type_, locations, writes)
            if seed is None:
                continue
            replacement = seed
            if overlapping:
                if len(overlapping) != 1:
                    continue
                written, update_block, store = overlapping[0]
                if (written != region or store.op != "store" or store.type != type_
                        or _stored_value(store, locations) is None
                        or update_block == loop.header or not latches
                        or not all(tree.dominates(update_block, latch) for latch in latches)):
                    continue
                # Restrict to reads which necessarily precede this iteration's
                # update. A conditional read after a store must see the new value.
                after = {update_block}
                pending = [update_block]
                while pending:
                    for succ in cfg.by_label[pending.pop()].successors:
                        if succ in loop.blocks and succ != loop.header and succ not in after:
                            after.add(succ)
                            pending.append(succ)
                block = cfg.by_label[update_block]
                before_store = {id(i) for i in block.instructions[:block.instructions.index(store)]}
                reads = [(label, i) for label, i in reads if label not in after
                         or (label == update_block and id(i) in before_store
                             and not any(pred in after for pred in block.predecessors))]
                if not reads:
                    continue
                replacement = function.values
                function.values += 1
                incoming = ((entry, seed), *((latch, store.args[1]) for latch in sorted(latches)))
                header.instructions.insert(0, Instruction("phi", replacement, (), type_, incoming))
            for _, item in reads:
                item.op, item.args, item.extra = "copy", (replacement,), None
                changed = True
    return changed
