"""Inline non-recursive functions directly on persistent SSA.

A true SSA-preserving clone: the callee's blocks (each already valid SSA) are
copied into the caller with every value id and block label remapped through
fresh maps, so the clone is itself valid SSA without any destruct/construct
round trip. A promoted callee parameter maps to its matching call argument.
For parameters still represented by a memory slot, the caller gets a fresh
copy of the callee's parameter local initialized with a store of the matching
call argument. The rest of the clone is spliced in unchanged, so there is no
need to run SSA construction after the splice.

Each cloned ``return`` becomes a ``jump`` to a fresh continuation block, and
a ``copy`` of the returned value into the original call's ``dst`` (when
used). Since a function can return from several blocks, the continuation
needs a phi merging each return's value -- keyed by the real, already-stable
label of whichever cloned return block jumps to it, exactly like any other
phi (see ``construct.py``'s docstring on why phi operands are label-keyed).
A void callee, or a call whose result is unused, needs no such phi.
"""

from collections import defaultdict, deque
from dataclasses import dataclass, replace

from ..ir import BasicBlock, Instruction
from ..analysis.cfg import prune_unreachable_blocks
from ..analysis.cfg import build_cfg
from ..analysis.dominance import build_dominator_tree, find_natural_loops
from ..analysis.profitability import live_values_before, peak_live_values
from ..model import pointer
from .optimizations import enabled


def _observable_addresses(module):
    """Function names whose address is taken anywhere (as a value, not just
    the callee of a direct call) -- these can be called indirectly, so their
    body must stay a real, standalone function."""
    names = {function.name for function in module.functions}
    observable = {
        symbol
        for global_ in module.globals
        for _, symbol, _ in global_.relocations
        if symbol in names
    }
    for function in module.functions:
        for block in function.blocks:
            for instruction in block.instructions:
                if instruction.op == "global_addr" and instruction.extra in names:
                    observable.add(instruction.extra)
    return observable


def _call_sites(module):
    """name -> [(caller, block_label, call_instruction), ...] for every
    direct_call in the module."""
    names = {function.name for function in module.functions}
    sites = {name: [] for name in names}
    edges = {name: set() for name in names}
    for caller in module.functions:
        for block in caller.blocks:
            for instruction in block.instructions:
                if (
                    instruction.op in ("direct_call", "direct_tailcall")
                    and instruction.extra in names
                ):
                    edges[caller.name].add(instruction.extra)
                    if instruction.op == "direct_call":
                        sites[instruction.extra].append((caller, block.label, instruction))
    return sites, edges


def _reaches(edges, start, target):
    pending = list(edges.get(start, ()))
    seen = set()
    while pending:
        name = pending.pop()
        if name == target:
            return True
        if name in seen:
            continue
        seen.add(name)
        pending.extend(edges.get(name, ()))
    return False


def _select_candidates(module):
    sites, edges = _call_sites(module)
    incoming_edges = {function.name: 0 for function in module.functions}
    for caller in module.functions:
        for block in caller.blocks:
            for instruction in block.instructions:
                if (
                    instruction.op in ("direct_call", "direct_tailcall")
                    and instruction.extra in incoming_edges
                ):
                    incoming_edges[instruction.extra] += 1
    observable = _observable_addresses(module)
    inlineable_children = {
        name: calls[0][0].name for name, calls in sites.items()
        if len(calls) == 1 and incoming_edges[name] == 1 and name not in observable
    }
    loop_pressures = {}
    functions = {function.name: function for function in module.functions}

    def nested_loop_pressure(name):
        if name not in loop_pressures:
            function = functions[name]
            if find_natural_loops(build_dominator_tree(build_cfg(function))):
                loop_pressures[name] = peak_live_values(function)
            else:
                loop_pressures[name] = 0
                loop_pressures[name] = max((
                    nested_loop_pressure(child) for child in edges[name]
                    if inlineable_children.get(child) == name and not _reaches(edges, child, name)
                ), default=0)
        return loop_pressures[name]
    candidates = {}
    for function in module.functions:
        call_list = sites[function.name]
        # Runtime forwarding wrappers (for example ``__dyn_udiv`` forwarding
        # to ``__dyn_udivmod`` with a fixed remainder flag) are deliberately
        # tiny and side-effect-free.  Unlike ordinary functions, cloning them
        # at each caller removes an otherwise exported helper and exposes the
        # real implementation to subsequent module cleanup.
        body = [
            item
            for block in function.blocks
            for item in block.instructions
            if item.op != "label"
        ]
        calls = [item for item in body if item.op in ("direct_call", "direct_tailcall")]
        trivial_runtime_wrapper = (
            function.name.startswith("__dyn_")
            and len(calls) == 1
            and all(item.op in ("param", "const", "copy", "cast", "direct_call", "direct_tailcall", "return") for item in body)
        )
        caller = call_list[0][0] if call_list else None
        call_block = call_list[0][1] if call_list else None
        same_caller_pair = (
            enabled("same_caller_leaf_inlining")
            and len(call_list) == incoming_edges[function.name] == 2
            and all(site[0] is caller for site in call_list)
            and not calls
            and len(body) <= 32
            and not find_natural_loops(build_dominator_tree(build_cfg(function)))
        )
        if (
            function.name != "_start"
            and function.name not in observable
            and caller is not None
            and (
                same_caller_pair
                or ((len(call_list) == 1 or trivial_runtime_wrapper)
                    and incoming_edges[function.name] == 1)
            )
            and caller is not function
            and not _reaches(edges, function.name, caller.name)
            and not any(
                instruction.op in ("startup", "halt")
                for block in function.blocks
                for instruction in block.instructions
            )
            and not _loop_pressure_risk(caller, call_block, function, nested_loop_pressure)
        ):
            candidates[function.name] = function
    return candidates


def _loop_pressure_risk(caller, call_block, callee, nested_loop_pressure):
    """Keep a loop helper out of an already-live caller loop.

    The allocator has only seven volatile registers.  Cloning an inner loop
    into an outer loop merges both live working sets and can create more spills
    than the call it removes.  This is deliberately conservative until the
    allocator exposes a numeric pressure estimate.
    """
    if enabled("loop_pressure_aware_inlining") and find_natural_loops(
        build_dominator_tree(build_cfg(callee))
    ):
        pressure = peak_live_values(callee)
    elif enabled("transitive_loop_pressure_aware_inlining") and len(callee.blocks) == 1:
        pressure = nested_loop_pressure(callee.name)
    else:
        return False
    if not pressure:
        return False
    caller_loops = find_natural_loops(build_dominator_tree(build_cfg(caller)))
    if not any(call_block in loop.blocks for loop in caller_loops):
        return False
    call = next(
        item
        for item in build_cfg(caller).by_label[call_block].instructions
        if item.op in ("direct_call", "direct_tailcall")
        and item.extra == callee.name
    )
    caller_live = live_values_before(caller, call_block, call)
    return (
        len(caller_live) + pressure
        > enabled("inlining_register_budget")
    )


def _clone_callee(callee, caller, call_instruction, inline_id):
    """Clone every block of ``callee`` into fresh blocks with remapped value
    ids and labels, binding parameters via fresh caller locals. Returns
    ``(cloned_blocks, continuation_label)``; ``caller`` is mutated in place
    (``values``, ``locals`` extended) but its own ``blocks`` are untouched --
    splicing them in is the caller's job. ``callee`` is pruned to only its
    reachable blocks first: dead code after a ``return`` (the
    lowerer's own trailing ``const 0; return 0;`` idiom for a function whose
    real return already covers every path) would otherwise still count as a
    predecessor of the continuation block's phi despite never running,
    corrupting SSA."""
    prune_unreachable_blocks(callee)
    base = caller.values
    value_map = {value: base + value for value in range(callee.values)}
    caller.values += callee.values
    promoted_parameters = {
        instruction.extra[1]: instruction.dst
        for block in callee.blocks
        for instruction in block.instructions
        if instruction.op == "param"
    }
    for index, parameter in enumerate(callee.params):
        value = promoted_parameters.get(parameter.key)
        if value is not None:
            value_map[value] = call_instruction.args[index]

    label_map = {
        block.label: f"{caller.name}.inline{inline_id}.{block.label}"
        for block in callee.blocks
    }
    continuation = f"{caller.name}.inline{inline_id}.return"

    locals_to_clone = [
        parameter for parameter in callee.params
        if parameter.key not in promoted_parameters
    ] + callee.locals
    occupied_keys = {symbol.key for symbol in caller.params + caller.locals}
    local_keys = {
        symbol.key: f"{symbol.key}.inline{inline_id}"
        for symbol in locals_to_clone if symbol.key in occupied_keys
    }
    caller.locals.extend(
        replace(symbol, key=local_keys[symbol.key]) if symbol.key in local_keys else symbol
        for symbol in locals_to_clone
    )

    param_addresses = {}
    binding = []
    for index, parameter in enumerate(callee.params):
        if parameter.key in promoted_parameters:
            continue
        address = caller.values
        caller.values += 1
        param_addresses[parameter.key] = address
        key = local_keys.get(parameter.key, parameter.key)
        binding.append(
            Instruction("local_addr", address, (), pointer(parameter.type), key)
        )
        binding.append(
            Instruction("store", args=(address, call_instruction.args[index]), type=parameter.type)
        )

    def remap_value(value):
        return value_map[value] if isinstance(value, int) else value

    def remap_extra(instruction):
        if instruction.op == "local_addr":
            return local_keys.get(instruction.extra, instruction.extra)
        if instruction.op == "phi":
            return tuple((label_map[label], remap_value(value)) for label, value in instruction.extra)
        if instruction.op in ("label", "jump"):
            return label_map[instruction.extra]
        if instruction.op in ("branch_if", "cbranch_if"):
            return (instruction.extra[0], label_map[instruction.extra[1]])
        return instruction.extra

    return_values = []  # (predecessor_label, value_or_None)
    cloned_blocks = []
    for block in callee.blocks:
        items = []
        for instruction in block.instructions:
            if instruction.op in ("return", "tailcall", "direct_tailcall"):
                break
            if instruction.op == "param":
                continue
            items.append(
                Instruction(
                    instruction.op,
                    remap_value(instruction.dst),
                    tuple(remap_value(v) for v in instruction.args),
                    instruction.type,
                    remap_extra(instruction),
                )
            )
        terminator = block.terminator()
        new_label = label_map[block.label]
        if terminator is not None and terminator.op == "return":
            value = remap_value(terminator.args[0]) if terminator.args else None
            return_values.append((new_label, value))
            items.append(Instruction("jump", extra=continuation))
        elif terminator is not None and terminator.op in ("tailcall", "direct_tailcall"):
            result = caller.values
            caller.values += 1
            items.append(
                Instruction(
                    "call" if terminator.op == "tailcall" else "direct_call",
                    result if terminator.type.kind != "void" else None,
                    tuple(remap_value(v) for v in terminator.args),
                    terminator.type,
                    terminator.extra,
                )
            )
            return_values.append((new_label, result if terminator.type.kind != "void" else None))
            items.append(Instruction("jump", extra=continuation))
        cloned_blocks.append(BasicBlock(new_label, items))

    # The cloned entry may itself be a loop header. Parameter stores must run
    # once on entry to the clone, not every time a back edge reaches that
    # header, so give them a distinct one-shot block. Putting them after the
    # entry label reinitializes modified parameters on every iteration;
    # putting them before an existing copy of that label lets the assembler's
    # label target skip them (and can create a duplicate symbol).
    entry_body = cloned_blocks[0].instructions
    split = next((i for i, item in enumerate(entry_body) if item.op != "label"), len(entry_body))
    leading_labels = entry_body[:split]
    if not any(item.extra == cloned_blocks[0].label for item in leading_labels):
        cloned_blocks[0].instructions.insert(
            0, Instruction("label", extra=cloned_blocks[0].label)
        )
    if binding:
        binding_label = f"{caller.name}.inline{inline_id}.entry"
        cloned_blocks.insert(
            0,
            BasicBlock(
                binding_label,
                [
                    Instruction("label", extra=binding_label),
                    *binding,
                    Instruction("jump", extra=label_map[callee.blocks[0].label]),
                ],
            ),
        )

    continuation_items = [Instruction("label", extra=continuation)]
    if call_instruction.dst is not None and any(v is not None for _, v in return_values):
        phi = Instruction("phi", call_instruction.dst, (), call_instruction.type, tuple(return_values))
        continuation_items.append(phi)
    continuation_block = BasicBlock(continuation, continuation_items)

    return cloned_blocks + [continuation_block], continuation


def _retarget_predecessor(function, old_label, new_label, phi_users=None):
    """Every phi anywhere in ``function`` that names ``old_label`` as a
    predecessor now reaches its block via ``new_label`` instead: splitting
    the call site's block moved its terminator (and thus its identity as a
    CFG predecessor of whatever it originally jumped/fell through to) onto
    the new continuation block, while ``old_label`` keeps only the leading
    half, which now always jumps straight into the clone."""
    if phi_users is None:
        instructions = (
            instruction
            for block in function.blocks
            for instruction in block.instructions
            if instruction.op == "phi"
        )
    else:
        instructions = phi_users.pop(old_label, ())
    for instruction in instructions:
        instruction.extra = tuple(
            (new_label if label == old_label else label, value)
            for label, value in instruction.extra
        )
        if phi_users is not None:
            phi_users[new_label].append(instruction)


class _BlockNode:
    """A temporary O(1)-splice view of a function's serialized blocks."""

    __slots__ = ("block", "previous", "next")

    def __init__(self, block):
        self.block = block
        self.previous = None
        self.next = None


def _inline_one_call(
    caller, call_node, call_instruction, callee, inline_id, phi_users=None,
):
    cloned_blocks, continuation = _clone_callee(callee, caller, call_instruction, inline_id)
    continuation_block = cloned_blocks[-1]
    assert continuation_block.label == continuation

    call_block = call_node.block
    call_block_label = call_block.label
    before = []
    after = []
    seen_call = False
    for instruction in call_block.instructions:
        if instruction is call_instruction:
            seen_call = True
            continue
        (after if seen_call else before).append(instruction)
    before.append(Instruction("jump", extra=cloned_blocks[0].label))
    # Splice into the temporary linked sequence.  Materializing
    # ``caller.blocks`` after every clone made selfhost quadratic in its
    # growing block count.
    call_node.block = BasicBlock(call_block.label, before)
    inserted = [_BlockNode(block) for block in cloned_blocks[:-1]]
    continuation_node = _BlockNode(
        BasicBlock(continuation, continuation_block.instructions + after)
    )
    inserted.append(continuation_node)
    previous, following = call_node, call_node.next
    for node in inserted:
        previous.next = node
        node.previous = previous
        previous = node
    previous.next = following
    if following is not None:
        following.previous = previous
    if phi_users is not None:
        for block in cloned_blocks:
            for instruction in block.instructions:
                if instruction.op == "phi":
                    for label, _ in instruction.extra:
                        phi_users[label].append(instruction)
    _retarget_predecessor(caller, call_block_label, continuation, phi_users)
    return cloned_blocks, continuation_node


def _settle(function, candidates, edges, inline_id, *, selected=None):
    """Inline every candidate call inside ``function`` until none remain,
    returning the next unused ``inline_id``. A lexical worklist and temporary
    linked block sequence make call selection and splicing independent of the
    caller's growing size while preserving the prior rescan order."""
    phi_users = defaultdict(list)
    for block in function.blocks:
        for instruction in block.instructions:
            if instruction.op == "phi":
                for label, _ in instruction.extra:
                    phi_users[label].append(instruction)
    nodes = []
    previous = None
    for block in function.blocks:
        node = _BlockNode(block)
        node.previous = previous
        if previous is not None:
            previous.next = node
        nodes.append(node)
        previous = node
    head = nodes[0] if nodes else None
    active_candidates = dict(candidates)
    worklist = deque()
    for node in nodes:
        reference = [node]
        for instruction in node.block.instructions:
            if (
                instruction.op == "direct_call"
                and instruction.extra in active_candidates
                and active_candidates[instruction.extra] is not function
                and (selected is None or id(instruction) in selected)
            ):
                worklist.append((instruction, reference))
    while worklist:
        call_instruction, reference = worklist.popleft()
        callee = active_candidates.get(call_instruction.extra)
        if callee is None or callee is function:
            continue
        # A candidate can be reached from more than one syntactic form: a
        # tail edge is not itself inlined here, but it still closes a recursive
        # SCC. Never clone such a callee into a member of that SCC.
        if _reaches(edges, callee.name, function.name):
            active_candidates.pop(callee.name)
            continue
        inline_id += 1
        cloned_blocks, continuation_node = _inline_one_call(
            function, reference[0], call_instruction, callee, inline_id, phi_users
        )
        # Queued calls from the split source block follow the call and now
        # reside in the continuation.  A cloned callee precedes them.
        reference[0] = continuation_node
        if selected is not None:
            continue
        cloned_calls = []
        for index, block in enumerate(cloned_blocks):
            block_reference = reference if index == len(cloned_blocks) - 1 else [_BlockNode(block)]
            # The node must be the one spliced above, not a detached wrapper.
            if index < len(cloned_blocks) - 1:
                block_reference[0] = reference[0].previous
                for _ in range(len(cloned_blocks) - 2 - index):
                    block_reference[0] = block_reference[0].previous
            for instruction in block.instructions:
                if (
                    instruction.op == "direct_call"
                    and instruction.extra in active_candidates
                    and active_candidates[instruction.extra] is not function
                ):
                    cloned_calls.append((instruction, block_reference))
        worklist.extendleft(reversed(cloned_calls))
    function.blocks = []
    while head is not None:
        function.blocks.append(head.block)
        head = head.next
    return inline_id


@dataclass(frozen=True)
class InlineSites:
    # Coordinates are in the frozen IR used for each linked growth trial.
    callee: str
    sites: tuple[tuple[str, str, int], ...]


def inline_call_sites(module, plans):
    if not plans:
        return
    functions = {fn.name: fn for fn in module.functions}
    _, edges = _call_sites(module)
    selected = defaultdict(set)
    children = defaultdict(dict)
    for plan in plans:
        for caller, label, position in plan.sites:
            fn = functions[caller]
            block = next(b for b in fn.blocks if b.label == label)
            item = block.instructions[position]
            assert item.op == "direct_call" and item.extra == plan.callee
            selected[caller].add(id(item))
            children[caller][plan.callee] = functions[plan.callee]

    # Apply inner sites before copying their caller into an outer site.
    settled = set()

    def visit(name):
        if name in settled or name not in children:
            return
        settled.add(name)
        for child in children[name]:
            visit(child)
        module._inline_serial = _settle(
            functions[name], children[name], edges, getattr(module, "_inline_serial", 0),
            selected=selected[name],
        )

    for name in children:
        visit(name)


def forwarding_inline_candidates(module, *, frequency=None):
    """Rank small straight-line wrappers by the call boundaries they create."""
    sites, edges = _call_sites(module)
    weight = enabled("loop_depth_weight")
    depth = {}

    def site_weight(caller, label):
        if caller.name not in depth:
            loops = find_natural_loops(build_dominator_tree(build_cfg(caller)))
            depth[caller.name] = {b.label: weight ** sum(b.label in loop.blocks for loop in loops)
                                  for b in caller.blocks}
        return depth[caller.name][label]

    def incoming_weight(caller):
        return max(1, sum(site_weight(parent, block)
                          for parent, block, _ in sites[caller.name] if parent is not caller))

    observable = _observable_addresses(module)
    tail_targets = {i.extra for f in module.functions for i in f.instructions
                    if i.op == "direct_tailcall"}
    ranked = []
    runtime_savings = {}
    for fn in module.functions:
        calls = sites[fn.name]
        if len(calls) < 2 or len(fn.blocks) != 1:
            continue
        body = [i for i in fn.instructions if i.op not in ("label", "param", "const", "return")]
        nested = [i for i in body if i.op == "direct_call"]
        if len(nested) < 2 or len(body) > 12 or any(
            i.op not in ("direct_call", "binary", "unary", "copy", "cast") for i in body
        ) or _reaches(edges, fn.name, fn.name):
            continue
        # Values shared across calls would otherwise need a preserved register
        # or spill across the ABI boundary inside this wrapper.
        carried = sum(len(set(call.args) & set(later.args))
                      for call, later in zip(nested, nested[1:]))
        overhead = 2 + len(fn.params) + 2 * carried
        candidates = []
        for caller, label, item in calls:
            if _reaches(edges, fn.name, caller.name):
                continue
            block = next(b for b in caller.blocks if b.label == label)
            position = next(i for i, ins in enumerate(block.instructions) if ins is item)
            benefit = overhead * site_weight(caller, label) * incoming_weight(caller)
            site = (caller.name, label, position)
            candidates.append((benefit, site))
            if frequency:
                runtime_savings[site] = overhead * frequency(caller, label)
        if not candidates:
            continue
        # A private body can disappear when all its incoming calls are
        # selected. Compare its operation count to the argument moves, link
        # and transfer at each call. The scheduler prices the emitted image.
        if (fn.name != "_start" and fn.name not in observable and fn.name not in tail_targets
                and len(candidates) == len(calls) and len(body) <= 2 + len(fn.params)):
            benefit = sum(cost for cost, _ in candidates)
            duplication = len(body) * (len(candidates) - 1)
            plan = InlineSites(fn.name, tuple(site for _, site in candidates))
            ranked.append((benefit / duplication, benefit, plan))
            continue
        # Keep sites with comparable estimated frequency together. A second
        # tier can still be selected if linked growth and the budget permit.
        peak = max(cost for cost, _ in candidates)
        for hot in (True, False):
            tier = [(cost, site) for cost, site in candidates if (cost * weight >= peak) == hot]
            if tier:
                benefit = sum(cost for cost, _ in tier)
                plan = InlineSites(fn.name, tuple(site for _, site in tier))
                rank = benefit / (len(body) * len(tier))
                ranked.append((rank, benefit, plan))
    # Bound the number of full back-end trials. Distinct plans may compose
    # across a chain and share the scheduler's linked-image growth budget.
    ranked.sort(key=lambda r: (-r[0], -r[1], r[2].callee))
    return [(plan, sum(runtime_savings[s] for s in plan.sites) if frequency else benefit)
            for _, benefit, plan in ranked[:enabled("forwarding_inline_trial_limit")]]


def select_repeated_inline_candidates(module):
    """Find small private callees whose removed body can offset duplication."""
    sites, edges = _call_sites(module)
    observable = _observable_addresses(module)
    tail_targets = {
        item.extra for function in module.functions for block in function.blocks
        for item in block.instructions if item.op == "direct_tailcall"
    }
    result = set()
    for function in module.functions:
        name = function.name
        call_list = sites[name]
        if len(call_list) < 2 or name in observable or name in tail_targets or name == "_start":
            continue
        if any(_reaches(edges, name, caller.name) or name == caller.name
               for caller, _, _ in call_list):
            continue
        body = [
            item for block in function.blocks for item in block.instructions
            if item.op not in ("label", "param", "return")
        ]
        if any(item.op in ("startup", "halt", "direct_call", "direct_tailcall", "call", "tailcall")
               for item in body):
            continue
        # Each clone pays for its body but loses the call and its argument
        # transfers. Exact linked size, including unrolling, is checked later.
        call_cost = 2 + len(function.params)
        if (len(call_list) - 1) * len(body) > len(call_list) * call_cost:
            continue
        result.add(name)
    return result


def select_hot_constant_argument_helper(module, *, frequency=None):
    """Find a helper whose loop call sites expose distinct scalar constants."""
    sites, edges = _call_sites(module)
    observable = _observable_addresses(module)
    tail_targets = {
        item.extra for function in module.functions for item in function.instructions
        if item.op == "direct_tailcall"
    }
    callers = {}
    choices = []
    for function in module.functions:
        name = function.name
        calls = sites[name]
        if (not 2 <= len(calls) <= 8 or name in observable or name in tail_targets
                or name == "_start" or len(function.instructions) > 160):
            continue
        caller = calls[0][0]
        if (any(site[0] is not caller for site in calls)
                or name == caller.name or _reaches(edges, name, caller.name)
                or _reaches(edges, name, name)):
            continue
        if caller.name not in callers:
            cfg = build_cfg(caller)
            loops = find_natural_loops(build_dominator_tree(cfg))
            depths = {block.label: sum(block.label in loop.blocks for loop in loops)
                      for block in cfg.blocks}
            constants = {item.dst: item.extra for item in caller.instructions if item.op == "const"}
            callers[caller.name] = depths, constants
        depths, constants = callers[caller.name]
        signatures = {
            tuple((index, constants[arg]) for index, arg in enumerate(item.args) if arg in constants)
            for _, _, item in calls
        }
        if () in signatures or len(signatures) < 2:
            continue
        if any(depths[label] == 0 for _, label, _ in calls):
            continue
        saving = sum(2 * (frequency(c, label) if frequency else enabled("loop_depth_weight") ** depths[label])
                     for c, label, _ in calls)
        choices.append((-saving, len(function.instructions), name))
    if choices:
        saving, _, name = min(choices)
        return name, -saving
    return None


def hot_leaf_inline_candidates(module, *, frequency=None):
    """Offer one small predicate and one small memory helper for trial."""
    sites, _ = _call_sites(module)
    observable = _observable_addresses(module)
    tails = {item.extra for fn in module.functions for item in fn.instructions
             if item.op == "direct_tailcall"}
    depths = {}

    def site_depth(caller, label):
        if caller.name not in depths:
            cfg = build_cfg(caller)
            loops = find_natural_loops(build_dominator_tree(cfg))
            depths[caller.name] = {
                block.label: sum(block.label in loop.blocks for loop in loops)
                for block in cfg.blocks
            }
        return depths[caller.name][label]

    choices = {}
    for fn in module.functions:
        calls = sites[fn.name]
        if (not 2 <= len(calls) <= 8 or fn.name in observable or fn.name in tails
                or fn.name == "_start"):
            continue
        body = [item for item in fn.instructions
                if item.op not in ("label", "param", "return", "const", "local_addr", "global_addr")]
        if not body or len(body) > 24 or any(
            item.op not in ("copy", "cast", "unary", "binary", "load", "store",
                            "phi", "branch_if", "cbranch_if", "jump")
            or item.op == "binary" and item.extra in ("*", "/", "%")
            for item in body
        ):
            continue
        if find_natural_loops(build_dominator_tree(build_cfg(fn))):
            continue
        memory = any(item.op == "store" for item in body)
        if memory:
            if not enabled("hot_memory_leaf_inlining"):
                continue
        elif (not enabled("hot_predicate_inlining")
              or any(item.op == "load" for item in body)
              or not any(item.op in ("branch_if", "cbranch_if") for item in body)):
            continue
        heat = [site_depth(caller, label) for caller, label, _ in calls]
        # Preserve the local-loop ranking when all sites share one caller.
        # Otherwise infer heat through one direct edge. The bounded lookback
        # also prevents recursive paths from compounding the estimate.
        local = max(heat) > 0 and (memory or len({c.name for c, _, _ in calls}) == 1)
        if not memory and not local:
            for index, (caller, _, _) in enumerate(calls):
                heat[index] += max((site_depth(parent, block)
                                    for parent, block, _ in sites[caller.name]
                                    if parent is not caller), default=0)
        if max(heat) == 0:
            continue
        # The call/return pair and argument moves disappear at each site.
        # The linked growth test accounts for the code duplication.
        saving = sum((2 + len(fn.params)) * enabled("loop_depth_weight") ** depth
                     for depth in heat)
        rank = (-saving / (len(body) * (len(calls) - 1)), -saving, fn.name)
        # A known loop call takes precedence over a frequency inferred
        # through a caller, which may take a cold branch to reach the leaf.
        choice = (not local, rank)
        if memory not in choices or choice < choices[memory]:
            choices[memory] = choice
    ranks = sorted(rank for _, rank in choices.values())
    estimates = {fn.name: (2 + len(fn.params)) for fn in module.functions}
    return [(name, estimates[name] * sum(frequency(c, label) for c, label, _ in sites[name])
             if frequency else -saving) for _, saving, name in ranks]


def repeated_leaf_inline_saving(module, names, *, frequency=None):
    """Estimate call overhead removed by duplicating tiny straight-line leaves."""
    for function in module.functions:
        if function.name not in names:
            continue
        if len(function.blocks) != 1:
            return 0
        body = [
            item for item in function.blocks[0].instructions
            if item.op not in ("label", "param", "return")
        ]
        if len(body) > 4 or any(
            item.op not in ("const", "copy", "cast", "unary", "binary")
            or (item.op == "binary" and item.extra in ("*", "/", "%"))
            for item in body
        ):
            return 0
    saving = 0
    for function in module.functions:
        calls = {
            block.label: sum(item.op == "direct_call" and item.extra in names
                             for item in block.instructions)
            for block in function.blocks
        }
        if frequency:
            saving += sum(2 * count * frequency(function, label) for label, count in calls.items() if count)
        elif any(calls.values()):
            cfg = build_cfg(function)
            loops = find_natural_loops(build_dominator_tree(cfg))
            for label, count in calls.items():
                depth = sum(label in loop.blocks for loop in loops)
                # The call transfers control in, and the return transfers it out.
                saving += 2 * count * enabled("loop_depth_weight") ** depth
    return saving


def inline_single_call_functions(module):
    """Inline each candidate into its caller, splicing a true SSA clone
    of the callee's blocks directly into the caller's block list.

    Candidates are settled bottom-up: a candidate that itself calls another
    candidate must have that inner call resolved first, so its own clone
    already reflects its final block shape by the time it gets spliced into
    its own caller. Processing top-down instead would clone a callee, then
    later inline something *into* that already-spliced clone, changing which
    of the clone's blocks actually reaches its continuation -- the phi built
    for the outer splice would then cite a predecessor label that no longer
    reaches it, exactly the bug that motivated this ordering.
    """
    candidates = _select_candidates(module)
    return inline_selected_functions(module, candidates)


def inline_selected_functions(module, names):
    if not names:
        return False
    candidates = {f.name: f for f in module.functions if f.name in names}

    _, edges = _call_sites(module)
    settled = set()

    def settle_transitively(name):
        if name in settled or name not in candidates:
            return
        settled.add(name)  # mark first: candidates are non-recursive, no cycle to worry about
        for callee_name in edges.get(name, ()):
            settle_transitively(callee_name)
        nonlocal inline_id
        inline_id = _settle(candidates[name], candidates, edges, inline_id)

    inline_id = getattr(module, "_inline_serial", 0)
    for function in module.functions:
        settle_transitively(function.name)
    for function in module.functions:
        inline_id = _settle(function, candidates, edges, inline_id)
    module._inline_serial = inline_id

    return True
