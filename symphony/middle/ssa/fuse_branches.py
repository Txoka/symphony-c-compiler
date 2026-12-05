"""Fuse single-use comparison values into conditional branches."""

from ..analysis.cfg import build_cfg
from ..ir import INVERT_COMPARISON, BasicBlock, Instruction
from ..model import INT


_COMPARISONS = {"==", "!=", "<", "<=", ">", ">="}


def fuse_comparison_zero_tests(function):
    """Fuse comparison result zero-tests into their original predicate."""
    definitions, uses, constants = {}, {}, {}
    for block in function.blocks:
        for instruction in block.instructions:
            if instruction.dst is not None:
                definitions[instruction.dst] = instruction
            if instruction.op == "const" and instruction.dst is not None:
                constants[instruction.dst] = instruction.extra
            operands = (
                (value for _, value in instruction.extra if value is not None)
                if instruction.op == "phi"
                else instruction.args
            )
            for value in operands:
                uses.setdefault(value, []).append(instruction)

    removed = set()
    blocks = []
    for block in function.blocks:
        rewritten = []
        for instruction in block.instructions:
            if instruction.op == "branch_if":
                outer = definitions.get(instruction.args[0])
                if outer is not None and outer.op == "binary" and outer.extra in ("==", "!="):
                    left, right = outer.args
                    inner_value = right if constants.get(left) == 0 else left
                    zero_value = left if constants.get(left) == 0 else right
                    inner = definitions.get(inner_value)
                    if (
                        constants.get(zero_value) == 0
                        and inner is not None
                        and inner.op == "binary"
                        and inner.extra in _COMPARISONS
                        and uses.get(outer.dst) == [instruction]
                        and uses.get(inner.dst) == [outer]
                    ):
                        operator = inner.extra
                        if outer.extra == "==":
                            operator = INVERT_COMPARISON[operator]
                        if not instruction.extra[0]:
                            operator = INVERT_COMPARISON[operator]
                        removed.update((outer.dst, inner.dst))
                        instruction = Instruction(
                            "cbranch_if", args=inner.args, type=inner.type,
                            extra=(operator, instruction.extra[1]),
                        )
            rewritten.append(instruction)
        blocks.append(BasicBlock(block.label, rewritten))

    if not removed:
        return False
    function.blocks = [
        BasicBlock(block.label, [item for item in block.instructions if item.dst not in removed])
        for block in blocks
    ]
    return True


def fuse_comparison_branches(function):
    """Turn a sole-use compare plus ``branch_if`` into ``cbranch_if``.

    The comparison result is an SSA value, so its use count is exact even
    across blocks.  We only remove it when its *only* use is the branch; a
    phi-edge use counts as a genuine use and prevents fusion.
    """
    definitions = {}
    uses = {}
    for block in function.blocks:
        for instruction in block.instructions:
            if instruction.dst is not None:
                definitions[instruction.dst] = instruction
            operands = (
                (value for _, value in instruction.extra if value is not None)
                if instruction.op == "phi"
                else instruction.args
            )
            for value in operands:
                uses.setdefault(value, []).append(instruction)

    fused_values = set()
    blocks = []
    for block in function.blocks:
        rewritten = []
        for instruction in block.instructions:
            if instruction.op == "branch_if":
                value = instruction.args[0]
                comparison = definitions.get(value)
                if (
                    comparison is not None
                    and comparison.op == "binary"
                    and comparison.extra in _COMPARISONS
                    and uses.get(value) == [instruction]
                ):
                    operator = comparison.extra
                    if not instruction.extra[0]:
                        operator = INVERT_COMPARISON[operator]
                    fused_values.add(value)
                    instruction = Instruction(
                        "cbranch_if",
                        args=comparison.args,
                        type=comparison.type,
                        extra=(operator, instruction.extra[1]),
                    )
            rewritten.append(instruction)
        blocks.append(BasicBlock(block.label, rewritten))

    if not fused_values:
        return False
    function.blocks = [
        BasicBlock(
            block.label,
            [
                instruction
                for instruction in block.instructions
                if instruction.dst not in fused_values
            ],
        )
        for block in blocks
    ]
    return True


def materialize_boolean_diamonds(function):
    """Replace side-effect-free branches assigning 0/1 with an SSA compare."""
    changed = False
    while _fold_boolean_diamond(function):
        changed = True
    return changed


def _fold_boolean_diamond(function):
    cfg = build_cfg(function)
    definitions = {
        item.dst: item for block in cfg.blocks for item in block.instructions
        if item.dst is not None
    }
    for source in cfg.blocks:
        branch = source.terminator()
        if branch is None or branch.op != "cbranch_if" or len(source.successors) != 2:
            continue
        operator, target = branch.extra
        taken = cfg.label_blocks.get(target, target)
        other = next(label for label in source.successors if label != taken)
        arms = [cfg.by_label[label] for label in (taken, other)]
        if any(
            arm.predecessors != [source.label] or len(arm.successors) != 1
            or any(item.op not in ("label", "const", "jump") for item in arm.instructions)
            for arm in arms
        ) or arms[0].successors != arms[1].successors:
            continue
        join = cfg.by_label[arms[0].successors[0]]
        if join.label == source.label or set(join.predecessors) != {taken, other}:
            continue
        phis = [item for item in join.instructions if item.op == "phi"]
        if len(phis) != 1 or not phis[0].type.integer:
            continue
        phi = phis[0]
        inputs = dict(phi.extra)
        truth, falsehood = (definitions.get(inputs.get(label)) for label in (taken, other))
        if (truth is None or falsehood is None or truth.op != "const"
                or falsehood.op != "const" or {truth.extra, falsehood.extra} != {0, 1}):
            continue
        arm_values = {item.dst for arm in arms for item in arm.instructions if item.dst is not None}
        if any(
            value in arm_values
            for block in cfg.blocks if block.label not in (taken, other)
            for item in block.instructions if item is not phi
            for value in ((v for _, v in item.extra) if item.op == "phi" else item.args)
        ):
            continue
        predicate = phi.dst
        if phi.type != branch.type:
            predicate = function.values
            function.values += 1
        source.instructions[-1:] = [Instruction(
            "binary", predicate, branch.args, branch.type,
            operator if truth.extra == 1 else INVERT_COMPARISON[operator],
        )]
        if predicate != phi.dst:
            source.instructions.append(Instruction("cast", phi.dst, (predicate,), phi.type))
        source.instructions.append(Instruction("jump", extra=join.label))
        join.instructions.remove(phi)
        function.blocks = [block for block in cfg.blocks if block.label not in (taken, other)]
        return True
    return False


def fuse_sign_bit_branches(function):
    """Use a signed comparison for a branch testing only the word sign bit."""
    definitions = {
        item.dst: item for block in function.blocks for item in block.instructions
        if item.dst is not None
    }

    def constant(value):
        item = definitions.get(value)
        return item.extra if item is not None and item.op == "const" else None

    changed = False
    for block in function.blocks:
        rewritten = []
        for item in block.instructions:
            if item.op == "branch_if":
                (value,) = item.args
                zero = None
                nonzero, target = item.extra
            elif item.op == "cbranch_if" and item.extra[0] in ("==", "!="):
                value, zero = item.args
                if constant(value) == 0:
                    value, zero = zero, value
                if constant(zero) != 0:
                    rewritten.append(item)
                    continue
                condition, target = item.extra
                nonzero = condition == "!="
            else:
                rewritten.append(item)
                continue

            mask = definitions.get(value)
            if (
                mask is None or mask.op != "binary" or mask.extra != "&"
                or not mask.type.integer or mask.type.size != 4
            ):
                rewritten.append(item)
                continue
            source, bit = mask.args
            if constant(source) in (0x80000000, -0x80000000):
                source, bit = bit, source
            if constant(bit) not in (0x80000000, -0x80000000):
                rewritten.append(item)
                continue
            if zero is None:
                zero = function.values
                function.values += 1
                rewritten.append(Instruction("const", zero, (), INT, 0))
            rewritten.append(Instruction(
                "cbranch_if", args=(source, zero), type=INT,
                extra=("<" if nonzero else ">=", target),
            ))
            changed = True
        block.instructions = rewritten
    return changed
