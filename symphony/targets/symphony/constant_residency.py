"""Offer hot wide literals to register allocation as ordinary live ranges."""

from collections import Counter
from dataclasses import replace

from . import isa
from ...middle.analysis.cfg import build_cfg
from ...middle.analysis.dominance import build_dominator_tree, find_natural_loops
from ...middle.ir import Instruction
from ...middle.model import UINT


_LITERAL_ALU_OPS = {"+", "-", "&", "|", "^"}


def hot_literal_operands(function):
    definitions = {}
    repeated = set()
    for block in function.blocks:
        for item in block.instructions:
            if item.dst is not None:
                if item.dst in definitions:
                    repeated.add(item.dst)
                definitions[item.dst] = item
    literals = {
        value: item.extra & 0xFFFFFFFF
        for value, item in definitions.items()
        if value not in repeated and item.op == "const" and item.type.size == 4
        and len(isa.cheap_constant(isa.Register.R1, item.extra)) == 12
    }
    if not literals:
        return {}, ()

    uses = {
        block.label: [item for item in block.instructions
                      if item.op == "binary" and item.extra in _LITERAL_ALU_OPS
                      and any(value in literals for value in item.args)]
        for block in function.blocks
    }
    if not any(uses.values()):
        return {}, ()

    cfg = build_cfg(function)
    loops = find_natural_loops(build_dominator_tree(cfg))
    heat = Counter()
    for label, items in uses.items():
        depth = sum(label in loop.blocks for loop in loops)
        if not depth:
            continue
        for item in items:
            for literal in {literals[value] for value in item.args if value in literals}:
                heat[literal] += 10 ** depth
    # Offer one bounded allocation trial. Keeping a pair in registers can
    # eliminate alternating reloads that a one-literal trial cannot see.
    selected = tuple(sorted(heat, key=lambda literal: (-heat[literal], literal))[:2])
    return literals, selected


def materialize_literals(function, literals, selected):
    """Build a private allocation trial with one dominating definition per literal."""
    homes = {literal: function.values + i for i, literal in enumerate(selected)}
    blocks = []
    for block in function.blocks:
        instructions = [
            replace(item, args=tuple(homes.get(literals.get(value), value) for value in item.args))
            if item.op == "binary" and item.extra in _LITERAL_ALU_OPS else item
            for item in block.instructions
        ]
        blocks.append(replace(block, instructions=instructions))
    entry = blocks[0].instructions
    position = next((i for i, item in enumerate(entry) if item.op not in (
        "label", "phi", "param", "init_pic", "init_stack", "zero_bss", "relocate_globals",
    )), len(entry))
    entry[position:position] = [Instruction("const", home, (), UINT, literal)
                                for literal, home in homes.items()]
    return replace(function, blocks=blocks, values=function.values + len(homes)), set(homes.values())
