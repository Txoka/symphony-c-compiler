"""Replace side-effect-free unsigned affine sums with closed forms."""

from ..analysis.cfg import build_cfg
from ..analysis.dominance import build_dominator_tree, find_natural_loops
from ..analysis.scalar_evolution import affine_recurrence, continuation_condition, counted_range
from ..ir import Instruction
from ..model import UINT
from .value_numbering import affine_word_values


_SCALAR = {"label", "const", "copy", "cast", "binary", "phi", "jump", "cbranch_if"}
_WORD_MASK = (1 << 32) - 1


def _linear_loop(cfg, loop, header, entry, latch):
    """Require one path per iteration with no side exit or loop-internal cycle."""
    visited = {header.label}
    previous, current = header.label, entry
    while current != header.label:
        if current in visited or current not in loop.blocks:
            return False
        block = cfg.by_label[current]
        if block.predecessors != [previous] or len(block.successors) != 1:
            return False
        visited.add(current)
        previous, current = current, block.successors[0]
    return previous == latch and visited == loop.blocks


def _rewrite(function, cfg, loop, definitions):
    header = cfg.by_label[loop.header]
    condition = continuation_condition(cfg, loop, definitions)
    if condition is None or len(loop.back_edges) != 1:
        return False
    op, index, bound = condition
    index_phi = definitions[index]
    if index_phi.type != UINT:
        return False
    entrance = [p for p in header.predecessors if p not in loop.blocks]
    if len(entrance) != 1:
        return False
    latch, _ = next(iter(loop.back_edges))
    body, = (label for label in header.successors if label in loop.blocks)
    exit_label, = (label for label in header.successors if label not in loop.blocks)
    if not _linear_loop(cfg, loop, header, body, latch):
        return False

    items = [item for label in loop.blocks for item in cfg.by_label[label].instructions]
    if any(item.op not in _SCALAR for item in items):
        return False
    phis = [item for item in items if item.op == "phi" and item.dst != index]
    if len(phis) != 1 or phis[0] not in header.instructions or phis[0].type != UINT:
        return False
    accumulator = phis[0]
    inputs = dict(accumulator.extra)
    if inputs.keys() != {entrance[0], latch}:
        return False
    seed = inputs[entrance[0]]
    update = definitions.get(inputs[latch])
    if update is None or update.type != UINT or update.op != "binary" or update.extra not in ("+", "-"):
        return False
    left, right = update.args
    if update.extra == "+" and right == accumulator.dst:
        left, right = right, left
    if left != accumulator.dst:
        return False

    affine, _, _ = affine_word_values(definitions.get)
    offset, terms = affine(right)
    if any(value != index for value, _ in terms):
        return False
    coefficient = dict(terms).get(index, 0)
    if update.extra == "-":
        coefficient, offset = -coefficient, -offset
    coefficient &= _WORD_MASK
    offset &= _WORD_MASK

    removed = {item.dst for item in items if item.dst is not None} - {index, accumulator.dst}
    if bound in removed or seed in removed or bound in (index, accumulator.dst):
        return False
    for block in function.blocks:
        if block.label not in loop.blocks:
            for item in block.instructions:
                args = (value for _, value in item.extra) if item.op == "phi" else item.args
                if any(value in removed for value in args):
                    return False

    proof = counted_range(cfg, loop, definitions)
    recurrence = affine_recurrence(index_phi, loop, definitions)
    initial = definitions.get(recurrence.initial) if recurrence is not None else None
    if proof is None and (op != "<" or recurrence is None or recurrence.step != 1
                          or initial is None or initial.op != "const" or initial.extra != 0):
        return False

    replacement = [item for item in header.instructions if item.op == "label"]

    def emit(operation, args=(), extra=None, dst=None):
        if dst is None:
            dst = function.values
            function.values += 1
        replacement.append(Instruction(operation, dst, args, UINT, extra))
        return dst

    def constant(value):
        return emit("const", extra=value & _WORD_MASK)

    def binary(operation, left, right):
        return emit("binary", (left, right), operation)

    if proof is not None:
        _, limits = proof
        count = limits.max_iterations
        index_sum = count * (2 * limits.start + (count - 1) * recurrence.step) // 2
        value = constant(coefficient * index_sum + offset * count)
        emit("const", extra=limits.exit_value, dst=index)
    else:
        # Computing n*(n-1) first loses its high bit before division. Halve
        # the even factor up front using (n >> 1) * ((n - 1) | 1).
        value = None
        if coefficient:
            one = constant(1)
            half = binary(">>", bound, one)
            odd = binary("|", binary("-", bound, one), one)
            value = binary("*", odd, half)
            if coefficient != 1:
                value = binary("*", value, constant(coefficient))
        if offset:
            linear = bound if offset == 1 else binary("*", bound, constant(offset))
            value = linear if value is None else binary("+", value, linear)
        if value is None:
            value = constant(0)
        emit("copy", (bound,), dst=index)
    emit("binary", (seed, value), "+", accumulator.dst)
    replacement.append(Instruction("jump", extra=exit_label))
    header.instructions = replacement
    function.blocks = [block for block in function.blocks
                       if block.label == header.label or block.label not in loop.blocks]
    return True


def fold_affine_reductions(function):
    changed = False
    while True:
        cfg = build_cfg(function)
        definitions = {item.dst: item for item in function.instructions if item.dst is not None}
        loops = find_natural_loops(build_dominator_tree(cfg))
        if not any(_rewrite(function, cfg, loop, definitions) for loop in loops):
            return changed
        changed = True
