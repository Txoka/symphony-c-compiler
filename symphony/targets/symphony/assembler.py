"""Symbolic Symphony-family assembly, relocation, and layout relaxation."""

from bisect import bisect_left
from collections import Counter, OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass, replace

from ...middle.model import CompileError
from ...middle.ssa.optimizations import enabled
from . import isa
from .abi import ABI
from .strict import EXTENDED_FORMS


_link_layout_cache = ContextVar("link_layout_cache", default=None)


@contextmanager
def reuse_link_layouts():
    """Keep recent exact linker results within one compilation."""
    token = _link_layout_cache.set(OrderedDict() if enabled("reuse_link_layout") else None)
    try:
        yield
    finally:
        _link_layout_cache.reset(token)


class ConditionalBranchRangeError(CompileError):
    """A strict conditional branch cannot reach its absolute target."""


class BranchScratchConflict(CompileError):
    """A long conditional branch needs a destination separate from flags."""


@dataclass(frozen=True)
class Fixup:
    offset: int
    kind: str
    label: str | None
    register: int
    size: int
    op: str | None = None
    addend: int = 0
    width: int = 0
    scratch: int = 0
    source: int = 0
    literal: int = 0
    literal_symbol: str | None = None


    def materialized_word(self):
        """Canonical (symbol, addend) or (None, value) for the long operand."""
        if self.kind == "constant_load":
            return (self.literal_symbol, 0) if self.literal_symbol is not None else (None, self.literal)
        return self.label, self.addend


class Assembler:
    def __init__(self, target):
        self.target = target
        self.code = bytearray()
        self.labels = {}
        self.local_labels = set()
        self.fixups = []
        self.control_targets = {}
        self.link_targets = {}
        self.measurement_offsets = []
        self.text_start = 0
        self.literal_candidates = []
        self.compare_literals = (not target.pic and target.load_address <= 0xffff
                                 and enabled("wide_constant_pool") and enabled("compare_literal_costs"))
        self.known_values = {}
        self.reuse_register_values = enabled("reuse_register_values")

    def emit(self, data):
        if self.reuse_register_values and self._redundant_register_write(data):
            return
        self.code.extend(self._padded(data))

    def _redundant_register_write(self, data):
        """Track constants and register copies on a single straight-line path."""
        form = EXTENDED_FORMS.get(data[0]) if data else None
        if (form is None or len(data) != form.size
                or form.mnemonic in isa.JUMP or form.mnemonic == "halt"):
            self.known_values.clear()
            return False
        if form.mnemonic == "cmp":
            self.known_values.pop(data[1] >> 4, None)
        elif form.operands and form.operands[0] == "d":
            dst, left = divmod(data[1], 16)
            if dst and form.mnemonic == "or" and left == 0:
                if form.operands[-1] == "u16":
                    value = int.from_bytes(data[2:], "big")
                elif data[2] == 0:
                    value = 0
                else:
                    src = data[2]
                    if src == dst:
                        return False
                    if src not in self.known_values:
                        self.known_values[src] = object()
                    value = self.known_values[src]
                if self.known_values.get(dst) == value:
                    return True
                self.known_values[dst] = value
            else:
                self.known_values.pop(dst, None)
        return False

    def literal(self, register, value, label=None):
        value &= 0xffffffff
        if self.known_values.get(register) == value:
            return
        if label is None:
            code = isa.cheap_constant(register, value)
            if self.compare_literals and len(code) > 4:
                self.literal_candidates.append(Fixup(
                    len(self.code), "constant_load", f"@constant.{value:08x}",
                    register, len(code), literal=value,
                ))
            self.emit(code)
        else:
            self.load_constant(register, value, label)
        if register and self.reuse_register_values:
            self.known_values[register] = value

    def with_literal_slots(self, sites, *, inline_words=False):
        """Try other relocations on the same text without repeating allocation."""
        trial = copy(self)
        existing = self.fixups
        if inline_words:
            # Numeric placeholders already contain the inline instructions.
            # Symbolic fixups must still be resolved at their final addresses.
            existing = [f for f in existing if f.kind != "constant_load" or f.literal_symbol is not None]
        trial.fixups = sorted([*existing, *sites], key=lambda f: f.offset)
        trial.link_targets = self.link_targets.copy()
        return trial

    def emit_data(self, data):
        self.known_values.clear()
        self.code.extend(data)

    def _emit_relocation(self, encoded, *clobbers):
        # Placeholders may expand into several instructions. Preserve other
        # registers for every encoding the layout pass can select.
        for register in clobbers:
            self.known_values.pop(register, None)
        self.code.extend(encoded)

    def _call_bytes(self, target, immediate=False):
        return isa.link_call(
            target,
            immediate,
            return_offset=12 if self.target.fixed_instruction_width else None,
        )

    def call_register(self, register):
        code = self._padded(self._call_bytes(register))
        if not self.target.pic and enabled("fixed_return_addresses"):
            self.fixups.append(Fixup(len(self.code), "call_register", None, register, len(code)))
        self.emit_data(code)

    def label(self, name, *, local=False):
        self.known_values.clear()
        if name in self.labels:
            raise CompileError(f"duplicate backend symbol {name}")
        self.labels[name] = len(self.code)
        if local:
            self.local_labels.add(name)

    def address(self, register, label, addend=0):
        word = (label, addend & 0xffffffff)
        if not self.target.pic and self.known_values.get(register) == word:
            return
        self.fixups.append(Fixup(len(self.code), "address", label, register, 12, addend=addend))
        self._emit_relocation(isa.constant(register, 0), register)
        if self.target.pic:
            self.emit(isa.alu("add", register, ABI.pic_base_register, register))
        elif register and self.reuse_register_values:
            self.known_values[register] = word

    def load_constant(self, register, value, label, *, literal_symbol=None):
        word = (literal_symbol, 0) if literal_symbol is not None else value & 0xffffffff
        if self.known_values.get(register) == word:
            return
        placeholder = isa.constant(register, value)
        self.fixups.append(Fixup(
            len(self.code), "constant_load", label, register, len(placeholder),
            literal=value, literal_symbol=literal_symbol,
        ))
        self._emit_relocation(placeholder, register)
        if register and self.reuse_register_values:
            self.known_values[register] = word

    def add_symbol(self, destination, source, label, scratch):
        """Add a fixed symbol address using a U16 operand when it fits."""
        assert not self.target.pic
        offset = 0 if not source else self.known_values.get(source)
        word = (label, offset) if isinstance(offset, int) else None
        if word is not None and self.known_values.get(destination) == word:
            return
        placeholder = self._padded(
            isa.constant(scratch, 0) + isa.alu("add", destination, source, scratch)
        )
        self.fixups.append(Fixup(
            len(self.code), "add_symbol", label, destination, len(placeholder),
            scratch=scratch, source=source,
        ))
        self._emit_relocation(placeholder, destination, scratch)
        if destination and self.reuse_register_values and word is not None:
            self.known_values[destination] = word

    def load_symbol(self, width, register, label):
        """Load a fixed-address object with a relaxable absolute operand."""
        assert not self.target.pic
        placeholder = self._padded(isa.constant(register, 0) + isa.load(width, register, register))
        self.fixups.append(Fixup(
            len(self.code), "load", label, register, len(placeholder), width=width,
        ))
        self._emit_relocation(placeholder, register)

    def store_symbol(self, width, register, label, scratch):
        """Store to a fixed-address object with a relaxable absolute operand."""
        assert not self.target.pic
        placeholder = self._padded(isa.constant(scratch, 0) + isa.store(width, scratch, register))
        self.fixups.append(Fixup(
            len(self.code), "store", label, register, len(placeholder),
            width=width, scratch=scratch,
        ))
        self._emit_relocation(placeholder, scratch)

    def branch(self, op, label, scratch=None):
        scratch = ABI.scratch_register if scratch is None else scratch
        if not self.target.pic:
            if self.target.strict_isa and op != "jmp":
                placeholder = isa.jump(op, 0, True)
                old_size = 4
            else:
                placeholder = isa.constant(scratch, 0) + isa.jump("jmp", scratch)
                old_size = 16 if self.target.fixed_instruction_width else len(placeholder)
            self.fixups.append(Fixup(len(self.code), "branch", label, scratch, old_size, op))
            self.emit(placeholder)
            return
        self.address(scratch, label)
        if self.target.lowering == "asm":
            self.control_targets[len(self.code)] = label
        self.emit(isa.jump(op, scratch))

    def call(self, label):
        if not self.target.pic:
            old_size = 24 if self.target.fixed_instruction_width else 21
            self.fixups.append(
                Fixup(len(self.code), "call", label, ABI.call_target_register, old_size)
            )
            self.emit(
                isa.constant(ABI.call_target_register, 0)
                + self._call_bytes(ABI.call_target_register)
            )
            return
        self.address(ABI.call_target_register, label)
        self.call_register(ABI.call_target_register)

    def _thread_branches(self, removed):
        """Bypass targets whose first instruction is an unconditional jump."""
        jumps = {
            fixup.offset: fixup for fixup in self.fixups
            if fixup.kind == "branch" and fixup.op == "jmp" and fixup.offset not in removed
        }
        for index, fixup in enumerate(self.fixups):
            if fixup.kind != "branch" or fixup.offset in removed:
                continue
            label = fixup.label
            target = self.labels.get(label)
            visited = {fixup.offset}
            while target in jumps and target not in visited:
                visited.add(target)
                label = jumps[target].label
                target = self.labels.get(label)
            # Keep cycles intact. Only retarget when the branch is guaranteed
            # to fit in the short form, even before layout shrinks the image.
            if (
                target is not None and target not in visited and target not in removed
                and self.target.load_address + target <= 0xFFFF
                and label != fixup.label
            ):
                self.fixups[index] = replace(fixup, label=label)

    def _clean_threaded_branches(self, removed, backedge_entries):
        """Remove dead jump bridges and branches to the new fallthrough."""
        entries = {
            offset for label, offset in self.labels.items() if label not in self.local_labels
        }
        while True:
            targets = entries | {
                self.labels[fixup.label] for fixup in self.fixups
                if fixup.offset not in removed and fixup.label in self.labels
            }
            next_offset = {
                fixup.offset: fixup.offset + fixup.size
                for fixup in self.fixups if fixup.offset in removed
            }
            # Retargeting can introduce a backedge whose original landing
            # instruction was already removed. Protect its surviving entry.
            protected = set(backedge_entries)
            for fixup in self.fixups:
                if fixup.kind != "branch" or fixup.offset in removed:
                    continue
                target = self.labels.get(fixup.label)
                while target in next_offset:
                    target = next_offset[target]
                if target is not None and target < fixup.offset:
                    protected.add(target)
            added = set()
            unreachable_from = None
            for fixup in self.fixups:
                offset = fixup.offset
                end = offset + fixup.size
                if offset in targets:
                    unreachable_from = None
                if offset in removed:
                    if unreachable_from == offset:
                        unreachable_from = end
                    continue
                if fixup.kind != "branch":
                    unreachable_from = None
                    continue
                if unreachable_from == offset and offset not in targets:
                    added.add(offset)
                    unreachable_from = end
                    continue
                target = self.labels.get(fixup.label)
                successor = end
                while successor in next_offset:
                    successor = next_offset[successor]
                while target in next_offset:
                    target = next_offset[target]
                if offset not in protected and target == successor:
                    added.add(offset)
                    unreachable_from = None
                else:
                    unreachable_from = end if fixup.op == "jmp" else None
            if not added:
                return
            removed.update(added)

    def _fold_branch_pairs(self):
        """Invert a conditional skip over an otherwise unreachable jump."""
        inverse = {
            "je": "jne", "jne": "je", "jb": "jae", "jae": "jb",
            "jbe": "ja", "ja": "jbe", "jl": "jge", "jge": "jl",
            "jle": "jg", "jg": "jle",
        }
        entries = set(self.labels.values())
        removed = set()
        for index in range(len(self.fixups) - 1):
            branch, jump = self.fixups[index:index + 2]
            if (
                branch.kind != "branch" or branch.op not in inverse
                or jump.kind != "branch" or jump.op != "jmp"
                or branch.offset + branch.size != jump.offset
                or jump.offset in entries
                or self.labels.get(branch.label) != jump.offset + jump.size
            ):
                continue
            target = self.labels.get(jump.label)
            if target is None or target == branch.offset or self.target.load_address + target > 0xFFFF:
                continue
            self.fixups[index] = replace(branch, op=inverse[branch.op], label=jump.label)
            removed.add(jump.offset)
        return removed

    def text_size_bounds(self):
        """Conservative interval before relaxation, including any fixed prefix."""
        # Relaxation can remove branches and replace symbolic operands, but
        # keeps plain instructions and an existing literal-table header.
        minimum = len(self.code) - sum(
            fixup.size if fixup.kind == "branch" else max(0, fixup.size - 4)
            for fixup in self.fixups
        )
        # finish accepts a new low pool only when it reduces total text.
        return minimum, len(self.code)

    def finish(self, data_symbols=None, *, static_key=None):
        """Reuse only when text, relocations and the static layout agree."""
        cache = _link_layout_cache.get()
        if cache is None or static_key is None:
            self._finish(data_symbols)
            return
        key = (self.target, static_key, bytes(self.code), tuple(self.fixups), tuple(self.labels.items()),
               frozenset(self.local_labels), tuple(self.control_targets.items()),
               tuple(self.link_targets.items()), tuple(self.measurement_offsets))
        result = cache.get(key)
        if result is None:
            self._finish(data_symbols)
            cache[key] = (bytes(self.code), self.labels.copy(), self.control_targets.copy(),
                          self.link_targets.copy(), tuple(self.measurement_offsets), self.text_start)
            if len(cache) > 16:
                cache.popitem(last=False)
            return

        cache.move_to_end(key)
        code, labels, targets, links, offsets, self.text_start = result
        self.code = bytearray(code)
        self.labels = labels.copy()
        self.control_targets = targets.copy()
        self.link_targets = links.copy()
        self.measurement_offsets = list(offsets)
        self.fixups.clear()

    def _finish(self, data_symbols=None):
        """Resolve code and static addresses together with the final text size."""
        load_address = 0 if self.target.pic else self.target.load_address
        short_sizes = {
            "address": 4,
            "add_symbol": 4,
            "constant_load": 4,
            "load": 4,
            "store": 4,
            "branch": 4,
            "call": 12 if self.target.fixed_instruction_width else 10,
        }
        offsets = [fixup.offset for fixup in self.fixups]
        link_saving = 4 if self.target.fixed_instruction_width else 2
        call_indices = {
            index for index, fixup in enumerate(self.fixups)
            if fixup.kind in ("call", "call_register")
        }
        short_links = (
            call_indices.copy()
            if not self.target.pic and enabled("fixed_return_addresses") else set()
        )
        # Keep a back-edge landing pad distinct from its successor. The
        # emulator treats a branch to its own address as a halt.
        backedge_entries = {
            self.labels[fixup.label] for fixup in self.fixups
            if fixup.kind == "branch" and fixup.label in self.labels
            and self.labels[fixup.label] < fixup.offset
        }
        fallthrough = set()
        if enabled("branch_fallthrough"):
            fallthrough = self._fold_branch_pairs() | {
                fixup.offset for fixup in self.fixups
                if fixup.kind == "branch" and fixup.offset not in backedge_entries
                and self.labels.get(fixup.label) == fixup.offset + fixup.size
            }
        if enabled("branch_threading"):
            self._thread_branches(fallthrough)
        if enabled("late_branch_cleanup") and enabled("branch_fallthrough"):
            self._clean_threaded_branches(fallthrough, backedge_entries)
        sizes = [
            0 if fixup.offset in fallthrough else
            fixup.size if self.target.pic or (
                fixup.kind == "address" and not enabled("symbolic_address_relaxation")
            ) or fixup.kind == "call_register" else short_sizes[fixup.kind]
            for fixup in self.fixups
        ]

        for index in short_links:
            sizes[index] -= link_saving

        def word_key(fixup):
            if fixup.kind == "address" and not enabled("symbolic_address_relaxation"):
                return None
            return fixup.materialized_word()

        def relax(prefix, pool):
            sizes = initial_sizes.copy()
            short_links = initial_links.copy()
            while True:
                shrink = [0]
                for fixup, size in zip(self.fixups, sizes):
                    shrink.append(shrink[-1] + fixup.size - size)
                labels = {
                    name: prefix + offset - shrink[bisect_left(offsets, offset)]
                    for name, offset in self.labels.items()
                }
                if data_symbols is not None:
                    labels.update(data_symbols(prefix + len(self.code) - shrink[-1]))

                changed = False
                for index, fixup in enumerate(self.fixups):
                    if index in short_links:
                        resume = load_address + prefix + fixup.offset - shrink[index] + sizes[index]
                        if not 0 <= resume <= 0xFFFF:
                            short_links.remove(index)
                            sizes[index] += link_saving
                            changed = True
                    if fixup.label is None:
                        continue
                    if fixup.label not in labels:
                        raise CompileError(f"undefined symbol: {fixup.label}")
                    target = load_address + labels[fixup.label] + fixup.addend
                    long_size = fixup.size - (link_saving if index in short_links else 0)
                    if pool and word_key(fixup) in pool:
                        long_size -= fixup.size - 4 if fixup.kind == "constant_load" else 8
                    if sizes[index] and not 0 <= target <= 0xFFFF and sizes[index] != long_size:
                        sizes[index] = long_size
                        changed = True
                if not changed:
                    break

            return sizes, short_links, labels, shrink

        initial_sizes, initial_links = sizes, short_links
        pool = {}
        prefix = 0
        sizes, short_links, labels, shrink = relax(0, pool)
        text_size = len(self.code) - shrink[-1]
        if (enabled("low_literal_pool") and enabled("wide_constant_pool") and not self.target.pic
                and 0 <= load_address < 0x10000):
            uses = Counter(
                word_key(fixup) for fixup, size in zip(self.fixups, sizes)
                if size and fixup.label is not None
                and not 0 <= load_address + labels[fixup.label] + fixup.addend <= 0xffff
                and not (self.target.strict_isa and fixup.kind == "branch" and fixup.op != "jmp")
            )
            uses.pop(None, None)
            first = (load_address + 7) & ~3
            # Leave room for the entry jump to reach the first instruction.
            capacity = max(0, (0xffff - first) // 4)
            slots = {word: first + 4 * i for i, (word, _) in enumerate(uses.most_common(capacity))}
            if slots:
                header = first - load_address + 4 * len(slots)
                trial = relax(header, slots)
                candidate_size = header + len(self.code) - trial[3][-1]
                legal = all(not (self.target.strict_isa and f.kind == "branch" and f.op != "jmp"
                                 and size and load_address + trial[2][f.label] > 0xffff)
                            for f, size in zip(self.fixups, trial[0]))
                if legal and candidate_size < text_size:
                    prefix, pool = header, slots
                    sizes, short_links, labels, shrink = trial

        self.measurement_offsets = [
            prefix + offset - shrink[bisect_left(offsets, offset)]
            for offset in self.measurement_offsets
        ]
        self.control_targets = {
            prefix + offset - shrink[bisect_left(offsets, offset)]: label
            for offset, label in self.control_targets.items()
        }
        rebuilt = bytearray(prefix)
        self.text_start = prefix
        if prefix:
            rebuilt[:4] = isa.jump("jmp", load_address + prefix, True)
            for (symbol, addend), address in pool.items():
                value = addend if symbol is None else load_address + labels[symbol] + addend
                slot = address - load_address
                rebuilt[slot:slot + 4] = (value & 0xffffffff).to_bytes(4, "big")

        cursor = 0
        for index, (fixup, size) in enumerate(zip(self.fixups, sizes)):
            rebuilt.extend(self.code[cursor:fixup.offset])
            target = (
                load_address + labels[fixup.label] + fixup.addend
                if fixup.label is not None else None
            )
            link_size = link_saving if index in short_links else 0
            immediate = (
                target is not None and 0 <= target <= 0xFFFF
                and size + link_size == short_sizes.get(fixup.kind)
            )
            slot = pool.get(word_key(fixup)) if pool and target is not None and not 0 <= target <= 0xffff else None
            if size == 0:
                encoded = b""
            elif fixup.kind == "address":
                encoded = (
                    isa.mov(fixup.register, target, True) if immediate
                    else self._word(fixup.register, target, slot)
                )
            elif fixup.kind == "constant_load":
                if immediate:
                    encoded = isa.load(4, fixup.register, target, immediate=True)
                else:
                    value = fixup.literal
                    if fixup.literal_symbol is not None:
                        value = load_address + labels[fixup.literal_symbol]
                    if slot is None and fixup.size == 8:
                        encoded = isa.cheap_constant(fixup.register, value)
                    else:
                        encoded = self._word(fixup.register, value, slot)
            elif fixup.kind == "add_symbol":
                if immediate:
                    encoded = isa.alu("add", fixup.register, fixup.source, target, True)
                else:
                    encoded = self._padded(
                        self._word(fixup.scratch, target, slot)
                        + isa.alu("add", fixup.register, fixup.source, fixup.scratch)
                    )
            elif fixup.kind == "load":
                register = fixup.register
                if immediate:
                    encoded = isa.load(fixup.width, register, target, immediate=True)
                else:
                    encoded = self._padded(
                        self._word(register, target, slot) + isa.load(fixup.width, register, register)
                    )
            elif fixup.kind == "store":
                if immediate:
                    encoded = isa.store(fixup.width, target, fixup.register, immediate=True)
                else:
                    encoded = self._padded(
                        self._word(fixup.scratch, target, slot)
                        + isa.store(fixup.width, fixup.scratch, fixup.register)
                    )
            else:
                resume = load_address + len(rebuilt) + size if link_size else None
                encoded = self._encode_control(fixup, target, immediate, resume, slot)
                if self.target.lowering == "asm" and fixup.label is not None:
                    jump_width = 4 if immediate or self.target.fixed_instruction_width else 3
                    self.control_targets[len(rebuilt) + len(encoded) - jump_width] = fixup.label
                if self.target.lowering == "asm" and resume is not None:
                    label = f"@return.{index}"
                    labels[label] = resume - load_address
                    jump_width = 4 if immediate or self.target.fixed_instruction_width else 3
                    self.link_targets[len(rebuilt) + size - jump_width - 4] = label
            assert len(encoded) == size
            rebuilt.extend(encoded)
            cursor = fixup.offset + fixup.size
        rebuilt.extend(self.code[cursor:])
        self.code = rebuilt
        self.labels = labels
        self.fixups.clear()

    @staticmethod
    def _word(register, value, slot):
        if slot is not None:
            return isa.load(4, register, slot, immediate=True)
        return isa.constant(register, value)

    def _encode_control(self, fixup, target, immediate, resume, slot):
        operand = target if immediate else fixup.register
        if fixup.kind == "branch":
            if self.target.strict_isa and not immediate and fixup.op != "jmp":
                raise ConditionalBranchRangeError(
                    f"{fixup.op} target {fixup.label} at {target:#x} exceeds the strict U16 range"
                )
            if not immediate and fixup.op != "jmp" and fixup.register == ABI.status_register:
                raise BranchScratchConflict(f"long conditional branch to {fixup.label} would clobber flags")
            encoded = isa.jump(fixup.op, operand, immediate)
        elif resume is not None:
            encoded = isa.mov(ABI.link_register, resume, True) + isa.jump("jmp", operand, immediate)
        else:
            encoded = self._call_bytes(operand, immediate)
        if not immediate and target is not None:
            encoded = self._word(fixup.register, target, slot) + encoded
        return self._padded(encoded)

    def _padded(self, data):
        if not self.target.fixed_instruction_width:
            return data
        padded = bytearray()
        position = 0
        while position < len(data):
            opcode = data[position]
            form = EXTENDED_FORMS.get(opcode)
            if form is None:
                raise CompileError(f"cannot pad unknown Symphony opcode {opcode:#x}")
            size = form.size
            instruction = data[position:position + size]
            if len(instruction) != size:
                raise CompileError("truncated instruction while emitting Symphony")
            padded.extend(instruction)
            padded.extend(bytes(4 - size))
            position += size

        return bytes(padded)

__all__ = ["Assembler"]
