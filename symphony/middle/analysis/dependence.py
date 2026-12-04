"""Conservative dependence tests for byte accesses affine in one loop index."""

from dataclasses import dataclass
from math import gcd

from .memory import Region


@dataclass(frozen=True)
class LoopAccess:
    region: Region
    stride: int
    count: int

    def may_overlap(self, other, *, distance=None):
        """Check any iterations, or an exact distance (other iteration minus self)."""
        if not self.count or not other.count:
            return False
        a, b = self.region, other.region
        if not a.whole_object().overlaps(b.whole_object()):
            return False
        if ((a.kind, a.object) != (b.kind, b.object)
                or None in (a.offset, a.size, b.offset, b.size)):
            return True

        base = a.offset - b.offset
        if distance is None:
            a_end = self.stride * (self.count - 1)
            b_end = -other.stride * (other.count - 1)
            low = base + min(0, a_end) + min(0, b_end)
            high = base + max(0, a_end) + max(0, b_end)
            period = gcd(self.stride, other.stride)
        else:
            start = max(0, -distance)
            stop = min(self.count - 1, other.count - 1 - distance)
            if start > stop:
                return False
            base -= distance * other.stride
            step = self.stride - other.stride
            first, last = base + start * step, base + stop * step
            low, high = min(first, last), max(first, last)
            period = abs(step)
        low, high = max(low, 1 - a.size), min(high, b.size - 1)
        if low > high:
            return False
        return not period or low + ((base - low) % period) <= high


def indexed_loop_access(value, width, block, index, proof, locations, affine):
    """Prove an in-bounds object range for every possible body iteration."""
    if not proof.max_iterations or block not in proof.body_blocks or not width:
        return None
    offset, terms = affine(value)
    weights = dict(terms)
    scale = weights.pop(index, None)
    if scale is None or len(weights) != 1:
        return None
    base, weight = next(iter(weights.items()))
    if weight != 1:
        return None
    root = locations.access(base, 1)
    if root is None or root.offset is None:
        return None
    offset = (offset + (1 << 31)) % (1 << 32) - (1 << 31)
    scale = (scale + (1 << 31)) % (1 << 32) - (1 << 31)
    start = root.offset + offset + scale * proof.start
    stride = scale * proof.recurrence.step
    last = start + stride * (proof.max_iterations - 1)
    extent = locations.sizes[(root.kind, root.object)]
    if not 0 <= min(start, last) or max(start, last) + width > extent:
        return None
    return LoopAccess(Region(root.kind, root.object, start, width), stride, proof.max_iterations)
