"""Conservative object, byte-range, and interprocedural memory facts."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Region:
    kind: str
    object: str | int
    offset: int | None
    size: int | None

    def overlaps(self, other):
        if self.kind == "param" or other.kind == "param":
            if (self.kind, self.object) != (other.kind, other.object):
                return True
        elif (self.kind, self.object) != (other.kind, other.object):
            return False
        if None in (self.offset, self.size, other.offset, other.size):
            return True
        return (self.offset < other.offset + other.size
                and other.offset < self.offset + self.size)

    def whole_object(self):
        return Region(self.kind, self.object, None, None)


class MemoryLocations:
    """Resolve addresses through representation-preserving copies and offsets."""

    def __init__(self, function, globals_, *, parameter_fields=False):
        self.definitions = {item.dst: item for item in function.instructions if item.dst is not None}
        self.sizes = {("global", g.symbol.key): g.symbol.type.size for g in globals_}
        self.sizes.update({("local", s.key): s.type.size for s in function.locals})
        self.parameter_sizes = {
            index: symbol.type.base.size for index, symbol in enumerate(function.params)
            if parameter_fields and symbol.type.kind == "pointer" and symbol.type.base.size
        }
        self.cache = {}

    def constant(self, value):
        item = self.definitions.get(value)
        return item.extra if item is not None and item.op == "const" else None

    def _base(self, value):
        if value in self.cache:
            return self.cache[value]
        self.cache[value] = None
        item = self.definitions.get(value)
        if item is None or item.type.size != 4:
            return None
        result = None
        if item.op in ("local_addr", "global_addr"):
            kind = item.op.removesuffix("_addr")
            if (kind, item.extra) in self.sizes:
                result = Region(kind, item.extra, 0, None)
        elif item.op == "param" and item.type.kind == "pointer":
            result = Region("param", item.extra[0] - 1, 0, None)
        elif item.op in ("copy", "cast"):
            source = self.definitions.get(item.args[0])
            if source is not None and (item.op == "copy"
                    or (source.type.kind == "pointer") == (item.type.kind == "pointer")):
                result = self._base(item.args[0])
        elif item.op == "binary" and item.extra in ("+", "-"):
            left, right = item.args
            if item.extra == "+" and self.constant(left) is not None:
                left, right = right, left
            delta = self.constant(right)
            if delta is not None:
                base = self._base(left)
                if base is not None:
                    delta = (delta + (1 << 31)) % (1 << 32) - (1 << 31)
                    offset = base.offset + (delta if item.extra == "+" else -delta)
                    result = Region(base.kind, base.object, offset, None)
        self.cache[value] = result
        return result

    def access(self, value, width):
        region = self._base(value)
        if region is None or not width:
            return None
        extent = self.sizes.get((region.kind, region.object))
        if extent is not None and not 0 <= region.offset <= extent - width:
            return None
        # A parameter's origin alone does not establish a non-wrapping offset.
        if region.kind == "param":
            extent = self.parameter_sizes.get(region.object, 0)
            if not 0 <= region.offset <= extent - width:
                return region.whole_object()
        return Region(region.kind, region.object, region.offset, width)

    def argument(self, value):
        """Return the object a callee is allowed to access through this pointer."""
        region = self._base(value)
        if region is None:
            return None
        extent = self.sizes.get((region.kind, region.object))
        if extent is not None and not 0 <= region.offset <= extent:
            return None
        return region.whole_object()


@dataclass(frozen=True)
class Effects:
    reads: frozenset
    writes: frozenset
    observable: bool = False

    @property
    def pure(self):
        """No externally observable memory, device, or other effects."""
        return not (self.reads or self.writes or self.observable)


UNKNOWN = Effects(frozenset({None}), frozenset({None}), True)
CALLS = {"call", "direct_call", "tailcall", "direct_tailcall"}
DIRECT = {"direct_call", "direct_tailcall"}
SCALAR = {
    "label", "param", "const", "global_addr", "local_addr", "cast", "copy", "phi",
    "binary", "unary", "jump", "branch_if", "cbranch_if", "return",
}


def project_regions(regions, call, locations):
    """Translate a callee's parameter effects to objects in the caller."""
    for region in regions:
        if region is not None and region.kind == "param":
            index = region.object
            yield locations.argument(call.args[index]) if 0 <= index < len(call.args) else None
        else:
            yield region



def instruction_writes(item, locations, summaries):
    if item.op in ("store", "zero"):
        if "volatile" in item.type.qualifiers:
            return (None,)
        width = item.extra if item.op == "zero" else item.type.size
        return (locations.access(item.args[0], width),)
    if item.op in DIRECT:
        effect = summaries.get(item.extra, UNKNOWN)
        if effect.observable:
            return (None,)
        return tuple(project_regions(effect.writes, item, locations))
    if item.op in SCALAR or item.op == "load" and "volatile" not in item.type.qualifiers:
        return ()
    return (None,)

def summarize_effects(module):
    """Solve read and write effects over direct calls, including recursion."""
    local = {}
    calls = {}
    for function in module.functions:
        locations = MemoryLocations(function, module.globals)
        reads, writes, direct_calls = set(), set(), []
        observable = False
        for item in function.instructions:
            if item.op in DIRECT:
                direct_calls.append((item, locations))
            elif item.op in ("load", "store", "zero"):
                width = item.extra if item.op == "zero" else item.type.size
                region = locations.access(item.args[0], width)
                if region is None or region.kind != "local":
                    (reads if item.op == "load" else writes).add(
                        None if region is None else region.whole_object()
                    )
                observable |= "volatile" in item.type.qualifiers
            elif item.op not in SCALAR:
                reads.add(None)
                writes.add(None)
                observable = True
        local[function.name] = Effects(frozenset(reads), frozenset(writes), observable)
        calls[function.name] = direct_calls

    summaries = local.copy()
    changed = True
    while changed:
        changed = False
        for name, effect in local.items():
            reads, writes, observable = set(effect.reads), set(effect.writes), effect.observable
            for call, locations in calls[name]:
                callee = summaries.get(call.extra, UNKNOWN)
                reads.update(region for region in project_regions(callee.reads, call, locations)
                             if region is None or region.kind != "local")
                writes.update(region for region in project_regions(callee.writes, call, locations)
                              if region is None or region.kind != "local")
                observable |= callee.observable
            updated = Effects(frozenset(reads), frozenset(writes), observable)
            if updated != summaries[name]:
                summaries[name] = updated
                changed = True
    return summaries
