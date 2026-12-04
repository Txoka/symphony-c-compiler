"""Thread a known incoming SSA value through a merge whose only effect is a test."""

from collections import defaultdict

from ..analysis.cfg import build_cfg, prune_unreachable_blocks
from ..ir import Instruction
from .sccp import _fold_binary, _fold_unary, _normalize


def _predicate_region(cfg, merge):
    """Follow private continuations from a phi to the branch that tests it."""
    block = merge
    blocks = set()
    body = []
    while block.label not in blocks:
        blocks.add(block.label)
        edge = block.terminator()
        items = block.instructions[:-1] if edge is not None else block.instructions
        body.extend(item for item in items if item.op != "label")
        if edge and edge.op in ("branch_if", "cbranch_if"):
            return block, blocks, body
        if len(block.successors) != 1 or (edge and edge.op != "jump"):
            break
        successor = cfg.by_label[block.successors[0]]
        if successor.predecessors != [block.label] or any(
            item.op == "phi" for item in successor.instructions
        ):
            break
        block = successor
    return None


def thread_predicate_edges(function):
    cfg = build_cfg(function)
    uses = defaultdict(set)
    constants = {}
    for block in cfg.blocks:
        for item in block.instructions:
            if item.op == "const":
                constants[item.dst] = item.extra
            operands = (v for _, v in item.extra) if item.op == "phi" else item.args
            for value in operands:
                uses[value].add(block.label)

    for merge in cfg.blocks:
        if len(merge.predecessors) < 2 or not any(i.op == "phi" for i in merge.instructions):
            continue
        region = _predicate_region(cfg, merge)
        if region is None:
            continue
        exit_block, labels, body = region
        if len(exit_block.successors) != 2:
            continue
        branch = exit_block.terminator()
        if any(i.op not in ("phi", "copy", "cast", "const", "unary", "binary")
               or uses[i.dst] - labels for i in body):
            continue
        taken = cfg.label_blocks.get(branch.extra[1], branch.extra[1])
        fallthrough = next(label for label in exit_block.successors if label != taken)
        changed = False
        for label in merge.predecessors:
            pred = cfg.by_label[label]
            edge = pred.terminator()
            if edge is not None and (edge.op != "jump" or len(pred.successors) != 1):
                continue
            # Unknown incoming data leaves the original merge intact. Evaluate
            # only this predecessor's operands; never speculate a load or call.
            values = {}
            def value(v):
                return values.get(v, constants.get(v))
            for item in body:
                args = [value(v) for v in item.args]
                if item.op == "phi":
                    result = constants.get(dict(item.extra).get(label))
                elif item.op == "const":
                    result = item.extra
                elif None in args:
                    result = None
                elif item.op in ("copy", "cast"):
                    result = _normalize(args[0], item.type)
                elif item.op == "unary":
                    result = _fold_unary(item.extra, args[0], item.type)
                else:
                    result = _fold_binary(item.extra, *args, item.type)
                values[item.dst] = result
            args = [value(v) for v in branch.args]
            if None in args:
                continue
            condition = (bool(args[0]) == branch.extra[0] if branch.op == "branch_if"
                         else _fold_binary(branch.extra[0], *args, branch.type))
            if condition is None:
                continue
            target = taken if condition else fallthrough
            if target == label or target in labels:
                continue
            if edge is None:
                pred.instructions.append(Instruction("jump", extra=target))
            else:
                edge.extra = target
            for item in body:
                if item.op == "phi":
                    item.extra = tuple(pair for pair in item.extra if pair[0] != label)
            for item in cfg.by_label[target].instructions:
                if item.op == "phi":
                    item.extra += ((label, dict(item.extra)[exit_block.label]),)
            changed = True
        if changed:
            prune_unreachable_blocks(function)
            return True
    return False
