"""Loop-invariant code motion directly on persistent SSA.

A value is invariant when its defining instruction is a pure op sitting
inside the loop and every one of its operands is either defined outside the
loop (dominates the loop preheader) or already proven invariant -- a direct
dominance query. On the old mutable IR this required first checking that a
value had exactly one definition at all (ruling out mem2reg-promoted slots
reassigned on multiple paths); on real SSA every value already has exactly
one definition, so that check disappears entirely. A ``phi`` is never
treated as invariant: it represents a merge of values from different paths,
not a computation, so it always stays put (correctly -- one of its operands
is, by construction, reached via a back edge from inside the loop).

An optional late memory analysis proves whether particular writes can
invalidate a load. Moving a late load also requires a safe execution point.
"""

from ..analysis.cfg import build_cfg, TERMINATORS
from ..analysis.dominance import build_dominator_tree, find_natural_loops
from ..analysis.profitability import peak_live_values
from ..analysis.memory import instruction_writes
from ..analysis.scalar_evolution import counted_range
from ..analysis.dependence import LoopAccess, indexed_loop_access
from .optimizations import enabled
from .value_numbering import affine_word_values

PURE = {
    "const",
    "global_addr",
    "local_addr",
    "cast",
    "copy",
    "load",
    "unary",
    "binary",
}

MEMORY_EFFECTS = {
    "store",
    "call",
    "direct_call",
    "tailcall",
    "direct_tailcall",
    "intrinsic",
    "stack_alloc",
}


def hoist_loop_invariants(function, pressure_budget=None, *, memory=None):
    """Move loop-invariant computations to loop preheaders.

    When ``pressure_budget`` is provided, each loop rewrite is transactional:
    retain it unless it both raises peak liveness and leaves that peak above
    the target register budget. This prevents an invariant saved once per
    iteration from creating still more spill work around the loop.
    """
    changed = False
    # Loop headers already tried and found unhoistable this call, identified by
    # the header block's first instruction (stable across block-shape-shifting
    # rewrites elsewhere in the function).
    skip_headers = set()
    # Process one loop per CFG snapshot: rewriting instructions can shift block
    # shape, so the CFG, dominators and loop set are rebuilt after each move.
    # Innermost-first (smallest block set) lets a nested loop's invariants
    # become hoistable to its parent once freed of the inner loop's values.
    while True:
        cfg = build_cfg(function)
        if not cfg.blocks:
            break
        dominators = build_dominator_tree(cfg)
        loops = [
            loop
            for loop in find_natural_loops(dominators)
            if id(cfg.by_label[loop.header].instructions[0]) not in skip_headers
        ]
        if not loops:
            break

        definitions = {}
        block_of = {}
        for block in cfg.blocks:
            for instruction in block.instructions:
                if instruction.dst is not None:
                    definitions[instruction.dst] = instruction
                block_of[id(instruction)] = block.label

        loop = min(loops, key=lambda l: len(l.blocks))
        header_key = id(cfg.by_label[loop.header].instructions[0])
        has_memory_effects = any(
            instruction.op in MEMORY_EFFECTS
            for label in loop.blocks
            for instruction in cfg.by_label[label].instructions
        )
        preheader_predecessors = [
            p for p in cfg.by_label[loop.header].predecessors if p not in loop.blocks
        ]
        if len(preheader_predecessors) != 1:
            skip_headers.add(header_key)
            continue  # no single edge to insert a preheader jump/label pair on
        preheader = preheader_predecessors[0]
        if memory is not None:
            if len(cfg.by_label[preheader].successors) != 1:
                skip_headers.add(header_key)
                continue
            locations, summaries = memory
            proof = counted_range(cfg, loop, definitions)
            indexed = enabled("affine_loop_dependence") and proof is not None
            affine = affine_word_values(definitions.get)[0] if indexed else None
            guaranteed = {loop.header}
            if proof is not None and proof[1].max_iterations:
                guaranteed.update(set(cfg.by_label[loop.header].successors) & loop.blocks)
            writes = []
            for label in loop.blocks:
                for item in cfg.by_label[label].instructions:
                    for region in instruction_writes(item, locations, summaries):
                        if region is not None:
                            writes.append(LoopAccess(region, 0, 1))
                        elif (indexed and item.op == "store"
                              and "volatile" not in item.type.qualifiers):
                            writes.append(indexed_loop_access(
                                item.args[0], item.type.size, label, *proof, locations, affine
                            ))
                        else:
                            writes.append(None)
            if None in writes:
                skip_headers.add(header_key)
                continue
        invariant = set()

        def is_invariant(value):
            if value in invariant:
                return True
            instruction = definitions.get(value)
            if instruction is None:
                return False
            if block_of.get(id(instruction)) not in loop.blocks:
                return True
            if instruction.op not in PURE:
                return False
            if instruction.op == "load":
                if "volatile" in instruction.type.qualifiers:
                    return False
                if memory is None:
                    if has_memory_effects:
                        return False
                else:
                    region = locations.access(instruction.args[0], instruction.type.size)
                    if (region is None or region.offset is None
                            or block_of[id(instruction)] not in guaranteed
                            or any(LoopAccess(region, 0, 1).may_overlap(write) for write in writes)):
                        return False
            if not all(is_invariant(arg) for arg in instruction.args):
                return False
            invariant.add(value)
            return True

        hoisted_ids = set()
        dependency_order = []

        def schedule(instruction):
            key = id(instruction)
            if block_of[key] not in loop.blocks or key in hoisted_ids:
                return
            hoisted_ids.add(key)
            for value in instruction.args:
                schedule(definitions[value])
            dependency_order.append(instruction)

        for label in sorted(loop.blocks):
            for instruction in cfg.by_label[label].instructions:
                if instruction.dst is None or not is_invariant(instruction.dst):
                    continue
                if memory is None:
                    hoisted_ids.add(id(instruction))
                elif instruction.op == "load":
                    schedule(instruction)

        if not hoisted_ids:
            skip_headers.add(header_key)
            continue

        pressure_before = (
            peak_live_values(function) if pressure_budget is not None else None
        )
        original_instructions = (
            [(block, list(block.instructions)) for block in function.blocks]
            if pressure_budget is not None else None
        )
        # Keep the block graph intact.  Flattening through
        # FunctionIR.instructions re-splits every block and turns a local
        # LICM rewrite into an unnecessary representation round trip.
        preamble = dependency_order if memory is not None else [
            instruction
            for block in function.blocks
            for instruction in block.instructions
            if id(instruction) in hoisted_ids
        ]
        for label in loop.blocks:
            block = cfg.by_label[label]
            block.instructions = [
                instruction
                for instruction in block.instructions
                if id(instruction) not in hoisted_ids
            ]
        # Insert before the preheader's terminator (if any) so the preamble
        # stays reachable, rather than after it where it would be dead code.
        preheader_block = cfg.by_label[preheader]
        last = preheader_block.terminator()
        insert_at = len(preheader_block.instructions)
        if last is not None and last.op in TERMINATORS:
            insert_at -= 1
        preheader_block.instructions[insert_at:insert_at] = preamble
        if (
            pressure_budget is not None
            and peak_live_values(function) > max(pressure_before, pressure_budget)
        ):
            for block, instructions in original_instructions:
                block.instructions = instructions
            skip_headers.add(header_key)
            continue
        changed = True
        # Loop back to the top of the while: cfg/dominators/loops are rebuilt
        # fresh against the rewritten instructions before the next pick.

    return changed
