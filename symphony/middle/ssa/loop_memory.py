"""Conservative redundant-memory elimination within straight-line blocks.

SSA makes values immutable, but ordinary loads and stores still describe
mutable memory.  Until the compiler grows MemorySSA or alias analysis, this
pass only forwards facts through one straight-line block and only for addresses
whose identity is proven from their SSA definition (a local/global address or
a copy thereof).  An unproven store or call is a full memory barrier.
"""

from ..analysis.cfg import build_cfg
from ..analysis.dominance import build_dominator_tree, find_natural_loops
from ..ir import Instruction


MEMORY_BARRIERS = {
    "call", "direct_call", "tailcall", "direct_tailcall", "intrinsic",
    "stack_alloc", "zero_bss", "zero",
}


def eliminate_redundant_loop_memory(function):
    """Forward exact-address loads and remove overwritten stores in loops."""
    cfg = build_cfg(function)
    loops = find_natural_loops(build_dominator_tree(cfg))
    labels = {label for loop in loops for label in loop.blocks}
    return _eliminate_redundant_memory(function, cfg, labels)


def eliminate_redundant_straight_line_memory(function):
    """Forward exact-address memory facts in blocks outside natural loops.

    Loop blocks remain owned by ``eliminate_redundant_loop_memory`` so the two
    scopes can be benchmarked and disabled independently.
    """
    cfg = build_cfg(function)
    loops = find_natural_loops(build_dominator_tree(cfg))
    loop_labels = {label for loop in loops for label in loop.blocks}
    labels = {block.label for block in cfg.blocks if block.label not in loop_labels}
    return _eliminate_redundant_memory(function, cfg, labels)


def _eliminate_redundant_memory(function, cfg, labels):
    definitions = {
        instruction.dst: instruction
        for block in cfg.blocks
        for instruction in block.instructions
        if instruction.dst is not None
    }

    def address_key(value, seen=None):
        seen = set() if seen is None else seen
        if value in seen:
            return None
        seen.add(value)
        instruction = definitions.get(value)
        if instruction is None:
            return None
        if instruction.op in ("local_addr", "global_addr"):
            return instruction.op, instruction.extra
        if instruction.op == "copy":
            return address_key(instruction.args[0], seen)
        return None

    def type_key(type_):
        return (
            type_.kind,
            type_.size,
            type_.signed,
            id(type_.base),
            id(type_.record),
            type_.qualifiers,
        )

    changed = False
    for label in sorted(labels):
        block = cfg.by_label[label]
        values = {}       # exact address -> most recently known value
        stores = {}       # exact address -> removable store instruction
        observed = set()  # base address read from memory since that store
        replacement = {}
        dead_stores = set()
        for instruction in block.instructions:
            if instruction.op in MEMORY_BARRIERS:
                values.clear()
                stores.clear()
                observed.clear()
                continue
            if instruction.op == "store":
                address = address_key(instruction.args[0])
                if address is None:
                    values.clear()
                    stores.clear()
                    observed.clear()
                    continue
                key = address, type_key(instruction.type)
                # Equal base addresses accessed through a different type may
                # overlap only partially (notably unions).  Forget those
                # facts rather than manufacturing an invalid typed copy or
                # treating a narrow store as a complete overwrite.
                for known in tuple(values):
                    if known[0] == address and known != key:
                        values.pop(known)
                for known in tuple(stores):
                    if known[0] == address and known != key:
                        stores.pop(known)
                previous = stores.get(key)
                if previous is not None and address not in observed:
                    dead_stores.add(id(previous))
                values[key] = instruction.args[1]
                stores[key] = instruction
                observed.discard(address)
                continue
            if instruction.op != "load":
                continue
            address = address_key(instruction.args[0])
            if address is None:
                continue
            key = address, type_key(instruction.type)
            if key in values:
                replacement[id(instruction)] = values[key]
            else:
                values[key] = instruction.dst
                observed.add(address)

        if not replacement and not dead_stores:
            continue
        block.instructions = [
            (
                Instruction("copy", instruction.dst, (replacement[id(instruction)],), instruction.type)
                if id(instruction) in replacement
                else instruction
            )
            for instruction in block.instructions
            if id(instruction) not in dead_stores
        ]
        changed = True
    return changed


def forward_available_loads(function):
    """Reuse an available nonvolatile load across control-flow edges."""
    cfg = build_cfg(function)
    definitions = {
        item.dst: item for block in cfg.blocks for item in block.instructions
        if item.dst is not None
    }
    keys = {}

    def address_key(value):
        if value in keys:
            return keys[value]
        item = definitions.get(value)
        result = ("ssa", value)
        if item is not None:
            if item.op in ("local_addr", "global_addr", "const"):
                result = (item.op, item.extra, item.type.size)
            elif item.op == "copy":
                result = address_key(item.args[0])
            elif item.op == "binary" and item.extra in ("+", "-", "*", "<<"):
                result = (
                    item.extra, item.type.kind, item.type.size, item.type.signed,
                    tuple(address_key(arg) for arg in item.args),
                )
        keys[value] = result
        return result

    outgoing = {}
    changed = False
    for label in build_dominator_tree(cfg).order:
        block = cfg.by_label[label]
        available = {}
        # An unvisited backedge may contain a store, so its header gets no
        # incoming facts. At a join the same load must reach from every edge.
        if block.predecessors and all(p in outgoing for p in block.predecessors):
            first, *others = (outgoing[p] for p in block.predecessors)
            available = {
                key: value for key, value in first.items()
                if all(facts.get(key) == value for facts in others)
            }
        for index, item in enumerate(block.instructions):
            if item.op in MEMORY_BARRIERS or item.op in ("store", "stack_restore"):
                available.clear()
            # A narrow reload also carries an extension cost on some paths.
            # Leave wide loads to a pass with a register-pressure cost model.
            if item.op != "load" or item.type.size >= 4 or "volatile" in item.type.qualifiers:
                continue
            key = address_key(item.args[0]), item.type
            previous = available.get(key)
            if previous is not None and previous[0] != label:
                block.instructions[index] = Instruction(
                    "copy", item.dst, (previous[1],), item.type,
                )
                changed = True
            else:
                available[key] = label, item.dst
        outgoing[label] = available
    return changed


def promote_single_store_locals(function):
    """Replace a private scalar slot initialized by one dominating store."""
    cfg = build_cfg(function)
    dominators = build_dominator_tree(cfg)
    local_types = {
        symbol.key: symbol.type for symbol in function.locals
        if symbol.type.kind in ("int", "bool", "pointer")
        and "volatile" not in symbol.type.qualifiers
    }
    addresses, uses, definitions = {}, {}, {}
    for block in cfg.blocks:
        for index, item in enumerate(block.instructions):
            if item.dst is not None:
                definitions[item.dst] = item
            if item.op == "local_addr" and item.extra in local_types:
                addresses.setdefault(item.extra, []).append(item.dst)
            operands = (
                ((None, value) for _, value in item.extra) if item.op == "phi"
                else enumerate(item.args)
            )
            for position, value in operands:
                uses.setdefault(value, []).append((block.label, index, item, position))

    edits = {}
    for symbol, values in addresses.items():
        accesses = [use for value in values for use in uses.get(value, ())]
        if any(position != 0 or item.op not in ("store", "load")
               or item.type != local_types[symbol] or block not in dominators.idom
               for block, _, item, position in accesses):
            continue
        stores = [(block, index, item) for block, index, item, _ in accesses if item.op == "store"]
        if len(stores) != 1:
            continue
        store_block, store_index, store = stores[0]
        source = store.args[1]
        if definitions.get(source) is None or definitions[source].type != store.type:
            continue
        loads = [(block, index, item) for block, index, item, _ in accesses if item.op == "load"]
        if not all(dominators.dominates(store_block, block) and
                   (block != store_block or index > store_index)
                   for block, index, _ in loads):
            continue
        edits[id(store)] = None
        for _, _, item in loads:
            edits[id(item)] = Instruction("copy", item.dst, (source,), item.type)
    if edits:
        for block in cfg.blocks:
            block.instructions = [
                replacement for item in block.instructions
                if (replacement := edits.get(id(item), item)) is not None
            ]
    return bool(edits)


__all__ = [
    "eliminate_redundant_loop_memory",
    "eliminate_redundant_straight_line_memory",
]
