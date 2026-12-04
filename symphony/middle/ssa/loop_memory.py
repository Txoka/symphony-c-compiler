"""Forward available loads and eliminate redundant memory operations."""

from ..analysis.cfg import build_cfg
from ..analysis.memory import instruction_writes
from ..analysis.dependence import LoopAccess, indexed_loop_access
from ..analysis.scalar_evolution import counted_range
from ..analysis.dominance import build_dominator_tree, find_natural_loops
from ..ir import Instruction
from .optimizations import enabled
from .value_numbering import affine_word_values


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


def forward_available_loads(function, *, memory=None):
    """Reuse an available nonvolatile load across control-flow edges."""
    cfg = build_cfg(function)
    definitions = {
        item.dst: item for block in cfg.blocks for item in block.instructions
        if item.dst is not None
    }
    keys = {}
    wide_indexed_loads = enabled("forward_indexed_word_loads")
    local_word_loads = enabled("forward_local_word_loads")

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
            elif wide_indexed_loads and item.op == "cast":
                result = ("cast", item.type, address_key(item.args[0]))
            elif item.op == "binary" and item.extra in ("+", "-", "*", "<<"):
                result = (
                    item.extra, item.type.kind, item.type.size, item.type.signed,
                    tuple(address_key(arg) for arg in item.args),
                )
        keys[value] = result
        return result

    tree = build_dominator_tree(cfg)
    locations, summaries = memory if memory is not None else (None, None)
    proofs = None
    affine = None

    def indexed_access(value, width, label):
        nonlocal proofs, affine
        if not enabled("affine_loop_dependence"):
            return None
        if proofs is None:
            proofs = [proof for loop in find_natural_loops(tree)
                      if (proof := counted_range(cfg, loop, definitions)) is not None]
            affine = affine_word_values(definitions.get)[0]
        for index, proof in proofs:
            region = indexed_loop_access(value, width, label, index, proof, locations, affine)
            if region is not None:
                return region
        return None

    outgoing = {}
    changed = False
    for label in tree.order:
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
            if memory is not None and available:
                writes = instruction_writes(item, locations, summaries)
                written = [LoopAccess(region, 0, 1) if region is not None else None
                           for region in writes]
                if (written == [None] and item.op in ("store", "zero")
                        and "volatile" not in item.type.qualifiers):
                    width = item.extra if item.op == "zero" else item.type.size
                    written[0] = indexed_access(item.args[0], width, label)
                if None in written:
                    available.clear()
                elif written:
                    available = {
                        key: fact for key, fact in available.items()
                        if fact[2] is not None
                        and all(not fact[2].may_overlap(write) for write in written)
                    }
            elif item.op in MEMORY_BARRIERS or item.op in ("store", "stack_restore"):
                available.clear()
            if item.op != "load":
                continue
            if "volatile" in item.type.qualifiers:
                if local_word_loads:
                    available.clear()
                continue
            address = address_key(item.args[0])
            indexed = (
                wide_indexed_loads and address[0] == "+"
                and any(operand[0] in ("<<", "*") for operand in address[-1])
            )
            word = item.type.size == 4
            if item.type.size >= 4 and not (indexed or (word and local_word_loads)):
                continue
            key = address, item.type
            previous = available.get(key)
            if previous is None:
                forward = False
            elif previous[0] == label:
                forward = ((word and local_word_loads)
                           or (memory is not None and item.type.size < 4 and previous[2] is not None))
            else:
                forward = item.type.size < 4 or (indexed and len(block.predecessors) > 1)
            if forward:
                block.instructions[index] = Instruction(
                    "copy", item.dst, (previous[1],), item.type,
                )
                changed = True
            else:
                footprint = None
                if memory is not None:
                    region = memory[0].access(item.args[0], item.type.size)
                    footprint = (LoopAccess(region, 0, 1) if region is not None else
                                 indexed_access(item.args[0], item.type.size, label))
                available[key] = label, item.dst, footprint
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


def fold_private_aggregate_fields(function, *, across_edges=False):
    """Propagate known bytes of small, nonescaping aggregate locals."""
    sizes = {
        symbol.key: symbol.type.size for symbol in function.locals
        if symbol.type.kind in ("array", "struct", "union")
        and 0 < symbol.type.size <= 64 and "volatile" not in symbol.type.qualifiers
    }
    if not sizes:
        return False
    definitions = {
        item.dst: item for block in function.blocks for item in block.instructions
        if item.dst is not None
    }
    constants = {value: item.extra for value, item in definitions.items() if item.op == "const"}
    addresses = {}
    derived = {}
    while True:
        before = len(addresses)
        for value, item in definitions.items():
            if value in addresses:
                continue
            if item.op == "local_addr" and item.extra in sizes:
                addresses[value] = item.extra, 0
            elif (
                item.op == "copy" or (item.op == "cast" and item.type.size == 4
                                      and item.type.kind in ("int", "pointer"))
            ) and item.args[0] in addresses:
                addresses[value] = addresses[item.args[0]]
                derived[value] = item.args[0]
            elif item.op == "binary" and item.extra in ("+", "-") and item.type.size == 4:
                left, right = item.args
                if item.extra == "+" and right in addresses:
                    left, right = right, left
                if left in addresses and right in constants:
                    symbol, offset = addresses[left]
                    delta = constants[right]
                    addresses[value] = symbol, offset + (delta if item.extra == "+" else -delta)
                    derived[value] = left
        if len(addresses) == before:
            break

    unsafe = set()
    for block in function.blocks:
        for item in block.instructions:
            operands = (
                ((None, value) for _, value in item.extra) if item.op == "phi"
                else enumerate(item.args)
            )
            for position, value in operands:
                if value not in addresses or derived.get(item.dst) == value:
                    continue
                symbol, offset = addresses[value]
                if position == 0 and item.op in ("load", "store", "zero"):
                    width = item.extra if item.op == "zero" else item.type.size
                    if 0 <= offset <= sizes[symbol] - width and (
                        item.op == "zero" or "volatile" not in item.type.qualifiers
                    ):
                        continue
                unsafe.add(symbol)

    changed = False
    read = set()
    outgoing = {}
    pointer_outgoing = {}
    if across_edges:
        cfg = build_cfg(function)
        order = build_dominator_tree(cfg).order
        visited = set(order)
        blocks = [cfg.by_label[label] for label in order]
        blocks.extend(block for block in function.blocks if block.label not in visited)
    else:
        blocks = function.blocks
    for block in blocks:
        known = {}
        pointers = {}
        if across_edges and block.predecessors and all(p in outgoing for p in block.predecessors):
            for state, result in ((outgoing, known), (pointer_outgoing, pointers)):
                first, *others = (state[p] for p in block.predecessors)
                for symbol, data in first.items():
                    result[symbol] = {
                        offset: value for offset, value in data.items()
                        if all(other.get(symbol, {}).get(offset) == value for other in others)
                    }
        for index, item in enumerate(block.instructions):
            if item.op not in ("load", "store", "zero") or item.args[0] not in addresses:
                continue
            symbol, offset = addresses[item.args[0]]
            if symbol in unsafe:
                continue
            width = item.extra if item.op == "zero" else item.type.size
            data = known.setdefault(symbol, {})
            span = range(offset, offset + width)
            fields = pointers.setdefault(symbol, {})
            if item.op in ("store", "zero"):
                for start in list(fields):
                    if start < offset + width and offset < start + fields[start][0].size:
                        del fields[start]
            if item.op == "zero":
                data.update(dict.fromkeys(span, 0))
            elif item.op == "store":
                if item.type.kind == "pointer":
                    fields[offset] = item.type, item.args[1]
                value = constants.get(item.args[1])
                if value is None or item.type.kind != "int":
                    for byte in span:
                        data.pop(byte, None)
                else:
                    value &= (1 << (width * 8)) - 1
                    data.update(zip(span, value.to_bytes(width, "big")))
            elif offset in fields and fields[offset][0] == item.type:
                block.instructions[index] = Instruction(
                    "copy", item.dst, (fields[offset][1],), item.type,
                )
                changed = True
            elif item.type.kind == "int" and all(byte in data for byte in span):
                value = int.from_bytes(bytes(data[byte] for byte in span), "big", signed=item.type.signed)
                block.instructions[index] = Instruction("const", item.dst, (), item.type, value)
                constants[item.dst] = value
                changed = True
            else:
                read.add(symbol)
        if across_edges:
            outgoing[block.label] = known
            pointer_outgoing[block.label] = pointers

    removable = sizes.keys() - unsafe - read
    if removable:
        for block in function.blocks:
            remaining = [
                item for item in block.instructions
                if not (
                    item.op in ("store", "zero") and item.args[0] in addresses
                    and addresses[item.args[0]][0] in removable
                )
            ]
            changed |= len(remaining) != len(block.instructions)
            block.instructions = remaining
    return changed


__all__ = [
    "eliminate_redundant_loop_memory",
    "eliminate_redundant_straight_line_memory",
]
