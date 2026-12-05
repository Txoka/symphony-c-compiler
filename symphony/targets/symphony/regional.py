"""Promote stack homes in call-free regions after global register allocation."""

from collections import Counter
from copy import copy
from dataclasses import replace
from itertools import groupby

from .abi import ABI
from ...middle.ir import Instruction
from ...middle.ssa.allocate import interference_graph


def _ordinary(item):
    # These selections can only clobber their destination or the backend
    # operand, status and address scratch registers.
    return item.op in ("copy", "cast", "load", "store", "const", "local_addr", "global_addr") or (
        item.op == "binary" and item.extra in ("+", "-", "&", "|", "^", "<<", ">>")
    ) or (item.op == "unary" and item.extra in ("-", "~"))


def _intervals(region, live, slots):
    references = {}
    for position, item in enumerate(region):
        for value in (set(item.args) | {item.dst}) & slots:
            references.setdefault(value, []).append(position)
    candidates = []
    for value, positions in references.items():
        first, last = positions[0], positions[-1]
        reads = sum(value in region[p].args for p in positions)
        writes = [p for p in positions if region[p].dst == value]
        load = not writes or writes[0] != first or value in region[first].args
        store = bool(writes) and (region[last].dst == value or value in live[id(region[last])])
        # Each memory access ordinarily needs an address plus a load/store.
        # Discount immediate store-to-load forwarding and charge all copies
        # at the boundaries, even when instruction selection can fold them.
        adjacent = sum(p > 0 and value in region[p].args and region[p - 1].dst == value
                       for p in positions)
        saving = 2 * (reads + len(writes) - adjacent - load - store)
        if saving >= 3:
            candidates.append((-saving, first, last, value, load, store))
    return sorted(candidates)


def split_spill_ranges(function, registers, offsets, frame):
    """Return a machine-only function with cheaper regional register homes."""
    counts = Counter(offsets.values())
    private = {value for value, slot in offsets.items() if counts[slot] == 1}
    if not private:
        return function, frame, 0
    # The backend reserves r1/r2 for operands and r7 for scratch. Reusing an
    # already saved callee register is free. Stack and PIC bases stay fixed.
    available = set(ABI.argument_registers[2:-1]) | (
        (set(registers.values()) & ABI.callee_saved)
        - {ABI.frame_pointer, ABI.pic_base_register}
    )
    live = {}
    interference_graph(function, live_through=live)
    lowered = copy(function)
    lowered.blocks = []
    parked_slot = None
    saving = 0

    def fresh(mapping, home):
        value = lowered.values
        lowered.values += 1
        mapping[value] = home
        return value

    for block in function.blocks:
        items = []
        for eligible, run in groupby(block.instructions, key=_ordinary):
            region = list(run)
            if not eligible or len(region) < 3:
                items.extend(region)
                continue
            intervals = _intervals(region, live, private)
            if not intervals:
                items.extend(region)
                continue
            touched = set().union(*(set(item.args) | {item.dst} for item in region))
            occupied = [
                {registers[value] for value in live[id(item)] | set(item.args) | {item.dst}
                 if value in registers}
                for item in region
            ]
            placements = []
            remaining = []
            for interval in intervals:
                _, first, last, _, _, _ = interval
                choices = available.difference(*occupied[first:last + 1])
                if choices:
                    register = min(choices)
                    placements.append((interval, register))
                    for homes in occupied[first:last + 1]:
                        homes.add(register)
                else:
                    remaining.append(interval)
            # If pressure leaves no free home, park one live-through register
            # whose value is unused anywhere in this region. A single stack
            # slot can serve all such regions because each restores on exit.
            parked = None
            if remaining:
                touched_homes = {registers[value] for value in touched if value in registers}
                unused = sorted((registers[value], value)
                                for value in live[id(region[0])]
                                if registers.get(value) in available - touched_homes)
                best_benefit = 6
                for register, value in unused:
                    busy = set()
                    selected = []
                    benefit = 0
                    for interval in remaining:
                        gain, first, last, _, _, _ = interval
                        if busy.isdisjoint(range(first, last + 1)):
                            busy.update(range(first, last + 1))
                            selected.append((interval, register))
                            benefit -= gain
                    if benefit > best_benefit:
                        best_benefit = benefit
                        parked = register, value, selected
            before, after = {}, {}
            replacements = {}
            if parked is not None:
                _, parked_value, selected = parked
                placements.extend(selected)
                if parked_slot is None:
                    frame += 4
                    parked_slot = fresh(offsets, frame)
                items.append(Instruction("copy", parked_slot, (parked_value,)))
                saving -= 4
            for interval, register in placements:
                gain, first, last, value, load, store = interval
                promoted = fresh(registers, register)
                replacements[value] = promoted
                if load:
                    before.setdefault(first, []).append(Instruction("copy", promoted, (value,)))
                if store:
                    after.setdefault(last, []).append(Instruction("copy", value, (promoted,)))
                saving -= gain
            for position, item in enumerate(region):
                items.extend(before.get(position, ()))
                if replacements:
                    item = replace(item, dst=replacements.get(item.dst, item.dst),
                                   args=tuple(replacements.get(v, v) for v in item.args))
                items.append(item)
                items.extend(after.get(position, ()))
            if parked is not None:
                items.append(Instruction("copy", parked_value, (parked_slot,)))
        lowered.blocks.append(replace(block, instructions=items))
    return (lowered if saving else function), frame, saving
