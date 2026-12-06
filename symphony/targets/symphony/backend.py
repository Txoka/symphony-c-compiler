"""Symphony and Dynphony instruction selection, ABI lowering, and frame construction."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from pickle import dumps

from . import isa
from .abi import ABI
from .assembler import Assembler, BranchScratchConflict, ConditionalBranchRangeError
from .assembly import render_assembly
from .strict import EXTENDED_FORMS, decode_text, preserves_registers
from .layout import layout_backedges
from .regional import split_spill_ranges
from .config import Image, ImageCapacityError, Target
from .constant_residency import hot_literal_operands, materialize_literals
from ...middle.analysis.cfg import build_cfg
from ...middle.analysis.dominance import build_dominator_tree, find_natural_loops
from ...middle.model import CompileError, align_up
from ...middle.ssa.allocate import (
    copy_coalescing_groups,
    integer_register_casts,
    interference_graph,
    register_clobber_conflicts,
)
from ...middle.ssa.optimizations import enabled, optimization_settings


STACK_GUARD_SCRATCH = isa.Register.R10


_fragment_cache = ContextVar("fragment_cache", default=None)


@contextmanager
def reuse_function_fragments():
    """Scope emitted fragments to one compiler invocation and its trials."""
    token = _fragment_cache.set({} if enabled("reuse_function_fragments") else None)
    try:
        yield
    finally:
        _fragment_cache.reset(token)


class Backend:
    """r1/r2 operands, r7 scratch, r11 frame pointer, r12 PIC base.

    Straight-line leaf values use incoming/caller-saved registers. Across control
    flow, frequently used values can live in r8-r11; a function saves only the
    callee-saved registers it actually receives. Remaining live values have frame
    slots. Calls place their continuation in r13; PIC startup owns r12.
    """

    def __init__(self, module, target, *, allow_scratch_reuse=True, alternate_allocations=()):
        self.module = module
        self.target = target
        self.a = Assembler(target)
        self.allow_scratch_reuse = allow_scratch_reuse
        self.frames = {}
        self.regional_saving = 0
        self.alternate_allocations = alternate_allocations
        self.allocation_choices = set()
        self.allocation_ranges = {}
        self.allocation_mandatory = {}
        self.allocation_costs = {}
        self.private_id = 0
        self.needs_stack_overflow = False
        self.constant_pool = {}
        self.heap_end_symbol = next(
            (g.symbol.key for g in module.globals if g.symbol.name == "__dyn_heap_end"),
            None,
        )
        self.bss_clear_unroll = None
        self.sp_frame = None
        self.last_spill = None
        self.spill_loads = {}
        self.frame_addresses = {}
        self.select_bss_sections()
        self.symbol_literals = {}
        self.far_bss_symbols = set()
        if (
            enabled("wide_bss_address_pool") and not target.pic
            and target.load_address <= 0xFFFF
        ):
            offset = 0
            for global_ in self.bss_globals():
                offset = align_up(offset, global_.symbol.type.align)
                if target.load_address + offset > 0xFFFF:
                    self.far_bss_symbols.add(global_.symbol.key)
                offset += global_.symbol.type.size

    def unique(self):
        self.private_id += 1
        return f"@backend.{self.private_id}"

    def _order_bss(self, globals_):
        if self.target.pic or not enabled("small_bss_first"):
            return globals_
        # A large reservation can consume the whole immediate address range.
        # Keep small objects ahead of it while preserving each group's order.
        return sorted(globals_, key=lambda global_: len(global_.data) > 0xFFFF)

    def bss_globals(self):
        return self._order_bss([
            global_ for global_ in self.module.globals if global_.section == "bss"
        ])

    def bss_size(self, globals_=None):
        size = 0
        for global_ in self.bss_globals() if globals_ is None else globals_:
            size = align_up(size, global_.symbol.type.align)
            size += len(global_.data)
        # The heap begins after BSS, so final alignment padding is available
        # to the clear routine. This permits word-only clearing.
        return align_up(size, 4)

    def instruction_size(self, data):
        if not self.target.fixed_instruction_width:
            return len(data)
        # Every instruction emitted here occupies one Symphony slot; the
        # encodings passed to this helper never contain multiple instructions.
        return 4

    def clear_plan_size(self, words, unroll):
        """Serialized size for a word-clear plan, including its address load."""
        if not words:
            return 0
        address = 12 + (4 if self.target.pic else 0)
        store = self.instruction_size(isa.store(4, 1, 0))
        add = self.instruction_size(isa.alu("add", 1, 1, 4, True))
        if unroll is None:
            return address + words * store + (words - 1) * add
        groups, tail = divmod(words, unroll)
        if groups < 2:
            return None
        counter = len(isa.cheap_constant(2, groups))
        body = unroll * (store + add)
        branch = (
            address + self.instruction_size(isa.jump("jne", 7))
            if self.target.pic
            else (4 if self.target.load_address <= 0xFF00 else
                  (16 if self.target.fixed_instruction_width else 15))
        )
        control = (
            self.instruction_size(isa.alu("sub", 2, 2, 1, True))
            + self.instruction_size(isa.alu("cmp", 15, 2, 0))
            + branch
        )
        tail_code = tail * store + max(tail - 1, 0) * add
        return address + counter + body + control + tail_code

    def clear_plans(self, size):
        words = size // 4
        return [
            (unroll, cost)
            for unroll in (None, 1, 2, 4, 8)
            if (cost := self.clear_plan_size(words, unroll)) is not None
        ]

    def select_bss_sections(self):
        candidates = [g for g in self.module.globals if g.section == "zero"]
        if not candidates:
            return
        if self.target.bss_mode == "assume-zeroed":
            section = "bss"
        elif self.target.bss_mode == "never":
            section = "data"
        else:
            bss_size = self.bss_size(self._order_bss(candidates))
            data_size = sum(len(global_.data) for global_ in candidates)
            eligible = [
                unroll for unroll, cost in self.clear_plans(bss_size)
                if cost < data_size
            ]
            section = "bss" if eligible else "data"
            if eligible:
                # More unrolling executes fewer loop-control instructions;
                # choose the fastest plan that still beats DATA on size.
                self.bss_clear_unroll = max(
                    (unroll for unroll in eligible if unroll is not None),
                    default=None,
                )
        for global_ in candidates:
            global_.section = section

    def needs_heap_start(self):
        return self.needs_stack_overflow or any(
            instruction.op == "global_addr" and instruction.extra == "__dyn_heap_start"
            for function in self.module.functions
            for instruction in function.instructions
        )

    def needs_text_screen(self):
        """Whether the retained program uses the text-screen runtime."""
        return any(
            global_.symbol.key == "__dyn_printf_framebuffer"
            for global_ in self.module.globals
        )

    def emit_zero_bss(self):
        """Clear the virtual BSS range with wide stores and exact-size tails."""
        globals_ = self.bss_globals()
        if not globals_ or self.target.bss_mode == "assume-zeroed":
            return
        size = self.bss_size(globals_)
        a = self.a
        # Clear backward from the end of the virtual BSS range.
        a.address(1, "@bss.end")
        words = size // 4
        unroll = self.bss_clear_unroll
        if unroll:
            groups, words = divmod(words, unroll)
            a.literal(2, groups)
            loop = self.unique()
            a.label(loop)
            for _ in range(unroll):
                a.emit(isa.alu("sub", 1, 1, 4, True))
                a.emit(isa.store(4, 1, 0))
            a.emit(isa.alu("sub", 2, 2, 1, True))
            a.emit(isa.alu("cmp", 15, 2, 0))
            a.branch("jne", loop)
        for _ in range(words):
            a.emit(isa.alu("sub", 1, 1, 4, True))
            a.emit(isa.store(4, 1, 0))

    def emit_text_screen_setup(self):
        """Bind the retained runtime framebuffer to the text-screen device."""
        a = self.a
        a.emit(isa.screen(0, 0, True))
        a.literal(2, 1)
        a.address(1, "__dyn_printf_framebuffer")
        a.emit(isa.screen(2, 1))

    def emit_relocations(self):
        """Lower the startup IR operation that rebases static pointers."""
        if not self.target.pic:
            return
        for global_ in self.module.globals:
            for offset, symbol, addend in global_.relocations:
                self.a.address(1, global_.symbol.key, offset)
                self.a.address(2, symbol, addend)
                self.a.emit(isa.store(4, 1, 2))

    @staticmethod
    def straight_leaf_eligible(f):
        if len(f.params) > len(ABI.argument_registers):
            return False
        allowed = {
            "param",
            "const",
            "copy",
            "cast",
            "unary",
            "binary",
            "intrinsic",
            "return",
        }
        machine_binary = {"+", "-", "&", "|", "^", "<<", ">>"}
        instructions = f.instructions
        for instruction in instructions:
            if instruction.op not in allowed:
                return False
            if instruction.op == "binary" and instruction.extra not in machine_binary:
                return False
        return True

    def emit_straight_leaf(self, f):
        """Local register allocation for one straight-line, call-free block."""
        if not self.straight_leaf_eligible(f):
            return False

        a = self.a
        instructions = f.instructions
        register_casts = integer_register_casts(instructions)
        remaining_uses = {}
        definitions = {}
        for instruction in instructions:
            if instruction.dst is not None:
                definitions[instruction.dst] = instruction
            for value in instruction.args:
                remaining_uses[value] = remaining_uses.get(value, 0) + 1

        locations = {}
        register_values = {}
        for instruction in instructions:
            if instruction.op == "param":
                register = instruction.extra[0]
                locations[instruction.dst] = register
                register_values[register] = instruction.dst

        def release(value):
            remaining_uses[value] -= 1
            if remaining_uses[value] == 0 and value in locations:
                register_values.pop(locations[value], None)

        def free_register(avoid=()):
            for register in range(1, 8):
                if register not in register_values and register not in avoid:
                    return register
            return None

        def materialize(value, avoid=()):
            if value in locations:
                return locations[value]
            definition = definitions[value]
            if definition.op != "const":
                return None
            register = free_register(avoid)
            if register is None:
                return None
            a.literal(register, definition.extra)
            return register

        def destination(operands):
            for value, register in operands:
                if remaining_uses[value] == 1:
                    return register
            return free_register()

        for instruction in instructions:
            op = instruction.op
            if op in ("param", "const"):
                continue
            if op == "return":
                if instruction.args:
                    value = instruction.args[0]
                    register = materialize(value)
                    if register is None:
                        return False
                    if register != 1:
                        a.emit(isa.mov(1, register))
                    release(value)
                a.emit(isa.link_return())
                return True

            if op == "intrinsic":
                name = instruction.extra
                argument_registers = []
                immediate = None
                if name in ("output", "persistent_load"):
                    definition = definitions.get(instruction.args[0])
                    if definition is not None and definition.op == "const":
                        value = definition.extra & 0xFFFFFFFF
                        if value <= 0xFFFF:
                            immediate = value
                elif name == "screen":
                    definition = definitions.get(instruction.args[1])
                    if definition is not None and definition.op == "const":
                        value = definition.extra & 0xFFFFFFFF
                        if value <= 0xFFFF:
                            immediate = value

                for index, value in enumerate(instruction.args):
                    if immediate is not None and (
                        (name in ("output", "persistent_load") and index == 0)
                        or (name == "screen" and index == 1)
                    ):
                        argument_registers.append(None)
                        continue
                    register = materialize(
                        value, [r for r in argument_registers if r is not None]
                    )
                    if register is None:
                        return False
                    argument_registers.append(register)

                target = None
                if name in ("input", "keyboard", "time", "time_low", "time_high", "persistent_load"):
                    target = free_register(
                        [r for r in argument_registers if r is not None]
                    )
                    if target is None:
                        return False
                if name == "input":
                    a.emit(isa.input_(target))
                elif name == "output":
                    a.emit(
                        isa.output(
                            immediate if immediate is not None else argument_registers[0],
                            immediate is not None,
                        )
                    )
                elif name == "keyboard":
                    a.emit(isa.keyboard(target))
                elif name == "screen":
                    a.emit(
                        isa.screen(
                            argument_registers[0],
                            immediate if immediate is not None else argument_registers[1],
                            immediate is not None,
                        )
                    )
                elif name in ("time", "time_low", "time_high"):
                    a.emit(isa.time(name == "time_high", target))
                elif name == "persistent_load":
                    a.emit(
                        isa.persistent_load(
                            target,
                            immediate if immediate is not None else argument_registers[0],
                            immediate is not None,
                        )
                    )
                elif name == "persistent_store":
                    a.emit(
                        isa.persistent_store(
                            argument_registers[0], argument_registers[1]
                        )
                    )
                elif name == "jump":
                    a.emit(isa.jump("jmp", argument_registers[0]))
                elif name == "__dyn_heap_remaining":
                    return False
                else:
                    return False
                for value in instruction.args:
                    release(value)
                if target is not None and instruction.type.kind != "void":
                    locations[instruction.dst] = target
                    register_values[target] = instruction.dst
                continue

            operands = []
            for value in instruction.args:
                register = materialize(value, [item[1] for item in operands])
                if register is None:
                    return False
                operands.append((value, register))
            target = destination(operands)
            if target is None:
                return False

            if op in ("copy", "cast"):
                source = operands[0][1]
                if target != source:
                    a.emit(isa.mov(target, source))
                if op == "cast" and (instruction.dst, instruction.args[0]) not in register_casts:
                    self.normalize(target, instruction.type)
            elif op == "unary":
                source = operands[0][1]
                a.emit(
                    isa.alu(
                        "sub" if instruction.extra == "-" else "nor",
                        target,
                        0,
                        source,
                    )
                )
            elif op == "binary":
                left, right = operands
                name = {
                    "+": "add",
                    "-": "sub",
                    "&": "and",
                    "|": "or",
                    "^": "xor",
                    "<<": "lsl",
                    ">>": "asr" if instruction.type.signed else "lsr",
                }[instruction.extra]
                a.emit(isa.alu(name, target, left[1], right[1]))
            else:
                return False

            for value, _ in operands:
                release(value)
            locations[instruction.dst] = target
            register_values[target] = instruction.dst

        return False

    def _frame_address_is_live(self, prior, base, register):
        """Check that the straight-line code since setup preserves both registers."""
        position, label_count, fixup_count = prior
        a = self.a
        if (
            not 0 <= len(a.code) - position <= 64 or label_count != len(a.labels)
            or fixup_count != len(a.fixups)
        ):
            return False
        protected = {isa.register_name(base), isa.register_name(register)}
        for _, name, operands in decode_text(a.code[position:], self.target):
            if name in ("cmp", "store_8", "store_16", "store_32"):
                continue
            if name not in isa.ALU and name not in ("load_8", "load_16", "load_32"):
                return False
            if operands[0] in protected:
                return False
        return True

    def slot_address(self, offset, r=7):
        a = self.a
        base = ABI.frame_pointer if self.sp_frame is None else isa.Register.SP
        key = base, offset, self.sp_frame
        reuse = enabled("reuse_frame_address_registers") and r not in (
            base, ABI.status_register,
        )
        if reuse:
            saved = self.frame_addresses.get(r)
            if saved is not None and saved[0] == key and self._frame_address_is_live(
                saved[1], base, r
            ):
                return
        if self.sp_frame is not None:
            a.emit(isa.alu("add", r, base, self.sp_frame - offset, True))
        elif offset <= 0xFFFF:
            a.emit(isa.alu("sub", r, base, offset, True))
        else:
            a.literal(r, offset)
            a.emit(isa.alu("sub", r, base, r))
        if reuse:
            self.frame_addresses[r] = key, (len(a.code), len(a.labels), len(a.fixups))

    def folded_frame_address(self, operator, left, right, destination):
        """Emit a frame address plus a constant with one immediate operation."""
        if operator not in ("+", "-"):
            return False
        definition = self.rematerialized.get(left)
        if operator == "+" and (definition is None or definition.op != "local_addr"):
            left, right = right, left
            definition = self.rematerialized.get(left)
        constant = self.rematerialized.get(right)
        if definition is None or definition.op != "local_addr" or constant is None or constant.op != "const":
            return False
        adjustment = constant.extra if operator == "+" else -constant.extra
        displacement = adjustment - self.locals[definition.extra]
        base = ABI.frame_pointer
        if self.sp_frame is not None:
            base = isa.Register.SP
            displacement += self.sp_frame
        if abs(displacement) > 0xFFFF:
            return False
        self.a.emit(isa.alu(
            "add" if displacement >= 0 else "sub", destination, base,
            abs(displacement), True,
        ))
        return True

    def emit_value_constant(self, register, value):
        code = isa.cheap_constant(register, value)
        if (
            len(code) == 12 and not self.target.pic
            and self.target.load_address <= 0xFFFF
            and enabled("wide_constant_pool")
        ):
            value &= 0xFFFFFFFF
            label = self.constant_pool.setdefault(value, f"@constant.{value:08x}")
            self.a.literal(register, value, label)
        else:
            self.a.literal(register, value)

    def emit_symbol_address(self, register, symbol):
        if symbol in self.far_bss_symbols:
            label = self.symbol_literals.setdefault(symbol, f"@address.{symbol}")
            self.a.load_constant(register, 0, label, literal_symbol=symbol)
        else:
            self.a.address(register, symbol)

    def get(self, v, r, *, use_destination_for_address=False):
        if v in self.register_values:
            source = self.register_values[v]
            if source != r:
                self.a.emit(isa.mov(r, source))
            return
        definition = self.rematerialized.get(v)
        if definition:
            if definition.op == "const":
                self.emit_value_constant(r, definition.extra)
            elif definition.op == "global_addr":
                self.emit_symbol_address(r, definition.extra)
            elif definition.op == "local_addr":
                self.slot_address(self.locals[definition.extra], r)
            return
        # A label or emitted instruction can invalidate the incoming register.
        if self.last_spill is not None:
            slot, source, position, label_count = self.last_spill
            if (self.temp_offsets[v], len(self.a.code), len(self.a.labels)) == (
                slot, position, label_count
            ):
                if r != source:
                    self.a.emit(isa.mov(r, source))
                return
        slot = self.temp_offsets[v]
        reuse = enabled("repeated_spill_load_forwarding") and r not in (
            isa.Register.SP, ABI.frame_pointer, ABI.status_register,
        )
        if reuse and self.available_spill_load(slot, r):
            return
        address = r if use_destination_for_address else ABI.scratch_register
        self.slot_address(slot, address)
        self.a.emit(isa.load(4, r, address))
        if reuse:
            self.remember_spill_load(slot, r)

    def remember_spill_load(self, slot, register):
        self.spill_loads[register] = (
            slot, len(self.a.code), len(self.a.labels), len(self.a.fixups),
        )

    def available_spill_load(self, slot, register):
        previous = self.spill_loads.get(register)
        if previous is None:
            return False
        previous_slot, start, labels, fixups = previous
        a = self.a
        if (previous_slot, labels, fixups) != (slot, len(a.labels), len(a.fixups)):
            return False
        frame_base = ABI.frame_pointer if self.sp_frame is None else isa.Register.SP
        if not preserves_registers(a.code[start:], self.target, {register, frame_base}):
            return False
        self.remember_spill_load(slot, register)
        return True

    def direct_operand_home(self, value):
        definition = self.rematerialized.get(value)
        if definition is not None and definition.op == "const" and definition.extra == 0:
            return 0
        return self.register_values.get(value)

    def operand_register(self, value, scratch):
        if not enabled("direct_register_operands"):
            self.get(value, scratch)
            return scratch
        register = self.direct_operand_home(value)
        if register is None:
            self.get(value, scratch)
            return scratch
        return register

    def operand_registers(self, left, right):
        if not enabled("direct_register_operands"):
            if self.register_values.get(right) == 1:
                if self.register_values.get(left) == 2:
                    self.a.emit(isa.mov(ABI.scratch_register, 2))
                    self.a.emit(isa.mov(2, 1))
                    self.a.emit(isa.mov(1, ABI.scratch_register))
                else:
                    self.get(right, 2)
                    self.get(left, 1)
            else:
                self.get(left, 1)
                self.get(right, 2)
            return 1, 2
        if self.reuse_leaf_operands:
            left_home = self.direct_operand_home(left)
            right_home = self.direct_operand_home(right)
            if left_home is not None:
                return left_home, self.operand_register(right, self.leaf_scratch)
            if right_home is not None:
                return self.operand_register(left, self.leaf_scratch), right_home
        left_scratch = 2 if self.register_values.get(right) == 1 else 1
        left_register = self.operand_register(left, left_scratch)
        right_register = self.operand_register(right, 1 if left_register == 2 else 2)
        return left_register, right_register

    def put(self, v, r=1):
        if v in self.register_values:
            destination = self.register_values[v]
            if destination != r:
                self.a.emit(isa.mov(destination, r))
            return
        if v in self.temp_offsets:
            slot = self.temp_offsets[v]
            # Only put writes compiler-owned spill slots. A coalesced slot
            # can hold a different SSA value after this store.
            for register, entry in tuple(self.spill_loads.items()):
                if entry[0] == slot:
                    del self.spill_loads[register]
            self.slot_address(slot)
            self.a.emit(isa.store(4, 7, r))
            if enabled("adjacent_spill_forwarding") and r != ABI.scratch_register:
                self.last_spill = slot, r, len(self.a.code), len(self.a.labels)

    def u16_constant(self, value):
        seen = set()
        while value not in seen:
            seen.add(value)
            definition = self.value_definitions.get(value)
            if definition is None:
                return None
            if definition.op == "const":
                constant = definition.extra & 0xFFFFFFFF
                return constant if constant <= 0xFFFF else None
            if definition.op not in ("copy", "cast"):
                return None
            value = definition.args[0]
        return None

    def intrinsic(self, instruction, result=1):
        """Emit a device operation with its selected operand registers."""
        a = self.a
        name = instruction.extra
        args = instruction.args
        direct = enabled("direct_device_operands") and enabled("direct_register_operands")
        if name == "input":
            a.emit(isa.input_(result))
        elif name == "output":
            immediate = self.u16_constant(args[0])
            if immediate is None:
                source = self.operand_register(args[0], 1) if direct else 1
                if not direct:
                    self.get(args[0], 1)
                a.emit(isa.output(source))
            else:
                a.emit(isa.output(immediate, True))
        elif name == "keyboard":
            a.emit(isa.keyboard(result))
        elif name == "screen":
            immediate = self.u16_constant(args[1])
            if immediate is None and direct:
                setting, value = self.operand_registers(*args)
                a.emit(isa.screen(setting, value))
            else:
                setting = self.operand_register(args[0], 1) if direct else 1
                if not direct:
                    self.get(args[0], 1)
                if immediate is None:
                    self.get(args[1], 2)
                    a.emit(isa.screen(setting, 2))
                else:
                    a.emit(isa.screen(setting, immediate, True))
        elif name in ("time", "time_low", "time_high"):
            a.emit(isa.time(name == "time_high", result))
        elif name == "persistent_load":
            immediate = self.u16_constant(args[0])
            if immediate is None:
                address = self.operand_register(args[0], result) if direct else 1
                if not direct:
                    self.get(args[0], 1)
                a.emit(isa.persistent_load(result, address))
            else:
                a.emit(isa.persistent_load(result, immediate, True))
        elif name == "persistent_store":
            immediate = self.u16_constant(args[0])
            self.get(args[1], 1)
            if immediate is None:
                self.get(args[0], 2)
                a.emit(isa.persistent_store(2, 1))
            else:
                a.emit(isa.persistent_store(immediate, 1, True))
        elif name == "jump":
            self.get(args[0], 1)
            a.emit(isa.jump("jmp", 1))
        elif name == "__dyn_heap_remaining":
            self.get(args[0], 1)
            if self.target.checks_fixed_stack_growth:
                self.mask_ram_address(1)
                unavailable, done = self.unique(), self.unique()
                if self.target.ram_size == 2**32:
                    compare = self.unique()
                    a.emit(isa.alu("cmp", 15, 14, 0))
                    a.branch("jne", compare)
                    a.emit(isa.alu("sub", 1, 0, 1))
                    a.branch("jmp", done)
                    a.label(compare)
                a.emit(isa.alu("cmp", 15, 14, 1))
                a.branch("jbe", unavailable)
                a.emit(isa.alu("sub", 1, 14, 1))
                a.branch("jmp", done)
                a.label(unavailable)
                a.emit(isa.mov(1, 0))
                a.label(done)
                # Leave one byte so the aligned heap frontier cannot wrap at RAM end.
                a.emit(isa.alu("cmp", 15, 1, 0))
                empty = self.unique()
                a.branch("je", empty)
                a.emit(isa.alu("sub", 1, 1, 1, True))
                a.label(empty)
            else:
                self.mask_wrapped_addresses((1, 1), (2, 14))
                unavailable, done = self.unique(), self.unique()
                a.emit(isa.alu("cmp", 15, 2, 1))
                a.branch("jb", unavailable)
                a.emit(isa.alu("sub", 1, 2, 1))
                a.branch("jmp", done)
                a.label(unavailable)
                a.emit(isa.mov(1, 0))
                a.label(done)
        else:
            raise AssertionError(f"unknown intrinsic {name}")

    def mask_ram_address(self, register):
        shift = 32 - (self.target.ram_size.bit_length() - 1)
        if shift:
            self.a.emit(isa.alu("lsl", register, register, shift, True))
            self.a.emit(isa.alu("lsr", register, register, shift, True))

    def mask_wrapped_addresses(self, *addresses):
        mask = self.target.ram_size - 1
        immediate = mask <= 0xFFFF
        if not immediate:
            self.a.literal(7, mask)
        for destination, source in addresses:
            self.a.emit(isa.alu("and", destination, source, mask if immediate else 7, immediate))

    def guard_vla_wrapped_stack(self):
        a = self.a
        self.needs_stack_overflow = True
        a.emit(isa.alu("cmp", 15, 1, 0))
        a.branch("je", "_stack_overflow")
        if self.target.ram_size < 2**32:
            a.literal(7, self.target.ram_size)
            a.emit(isa.alu("cmp", 15, 1, 7))
            a.branch("jae", "_stack_overflow")
        a.emit(isa.alu("sub", 2, 14, 1))
        self.mask_wrapped_addresses((2, 2))
        if self.heap_end_symbol is not None:
            a.address(7, self.heap_end_symbol)
            a.emit(isa.load(4, 1, 7))
            have_heap = self.unique()
            a.emit(isa.alu("cmp", 15, 1, 0))
            a.branch("jne", have_heap)
        a.address(1, "__dyn_heap_start")
        a.emit(isa.alu("add", 1, 1, 3, True))
        a.literal(7, -4)
        a.emit(isa.alu("and", 1, 1, 7))
        if self.heap_end_symbol is not None:
            a.label(have_heap)
        a.emit(isa.alu("cmp", 15, 2, 1))
        a.branch("jb", "_stack_overflow")

    def guard_stack_subtraction(self, amount, *, immediate=False):
        a = self.a
        self.needs_stack_overflow = True
        a.emit(isa.alu("cmp", ABI.status_register, 14, amount, immediate))
        if self.target.ram_size == 2**32:
            enough = self.unique()
            a.branch("jae", enough, scratch=STACK_GUARD_SCRATCH)
            a.emit(isa.alu("cmp", ABI.status_register, 14, 0))
            a.branch("jne", "_stack_overflow", scratch=STACK_GUARD_SCRATCH)
            a.label(enough)
        else:
            a.branch("jb", "_stack_overflow", scratch=STACK_GUARD_SCRATCH)

    def guard_stack_floor(self, proposed):
        a = self.a
        scratch = ABI.status_register
        if self.heap_end_symbol is not None:
            present = self.unique()
            a.address(scratch, self.heap_end_symbol)
            a.emit(isa.load(4, scratch, scratch))
            a.emit(isa.alu("cmp", scratch, scratch, 0))
            # Comparing overwrites flags, so reload the heap end on this path.
            missing = self.unique()
            a.branch("je", missing, scratch=STACK_GUARD_SCRATCH)
            a.address(scratch, self.heap_end_symbol)
            a.emit(isa.load(4, scratch, scratch))
            a.branch("jmp", present, scratch=STACK_GUARD_SCRATCH)
            a.label(missing)
        a.address(scratch, "__dyn_heap_start", 3)
        a.emit(isa.alu("lsr", scratch, scratch, 2, True))
        a.emit(isa.alu("lsl", scratch, scratch, 2, True))
        if self.heap_end_symbol is not None:
            a.label(present)
        self.mask_ram_address(scratch)
        a.emit(isa.alu("cmp", scratch, proposed, scratch))
        a.branch("jb", "_stack_overflow", scratch=STACK_GUARD_SCRATCH)

    def guard_fixed_stack_growth(self, amount):
        if not self.target.checks_fixed_stack_growth or amount == 0:
            return
        a = self.a
        scratch = ABI.status_register
        immediate = amount <= 0xFFFF
        operand = amount if immediate else scratch
        if not immediate:
            a.literal(scratch, amount)
        self.guard_stack_subtraction(operand, immediate=immediate)
        if not immediate:
            a.literal(scratch, amount)
        a.emit(isa.alu("sub", 14, 14, operand, immediate))
        self.guard_stack_floor(14)
        if not immediate:
            a.literal(scratch, amount)
        a.emit(isa.alu("add", 14, 14, operand, immediate))

    def place_call_arguments(self, arguments, indirect_target=None):
        """Set up outgoing arguments and the indirect target as parallel moves."""
        register_count = len(ABI.argument_registers)
        stack_arguments = arguments[register_count:]
        if self.target.checks_fixed_stack_growth:
            if enabled("parallel_call_arguments"):
                # Indirect call argument cycles can need one temporary word.
                staging = int(indirect_target is not None and bool(arguments))
            else:
                staging = min(register_count, len(arguments))
            self.guard_fixed_stack_growth(4 * (len(stack_arguments) + staging))
        for value in reversed(stack_arguments):
            source = self.register_values.get(value)
            if source is None:
                # The indirect target has not been installed in flags yet.
                source = ABI.status_register
                self.get(value, source, use_destination_for_address=True)
            self.a.emit(isa.push(source))

        if not enabled("parallel_call_arguments"):
            registers = ABI.argument_registers[:len(arguments)]
            for value in arguments[:register_count]:
                self.get(value, ABI.status_register, use_destination_for_address=True)
                self.a.emit(isa.push(ABI.status_register))
            if indirect_target is not None:
                self.get(indirect_target, ABI.call_target_register, use_destination_for_address=True)
            for register in reversed(registers):
                self.a.emit(isa.pop(register))
            return len(stack_arguments)

        pending = {}
        for destination, value in zip(ABI.argument_registers, arguments):
            source = self.register_values.get(value)
            if source != destination:
                pending[destination] = (value, source)
        if indirect_target is not None:
            pending[ABI.call_target_register] = (
                indirect_target, self.register_values.get(indirect_target)
            )

        while pending:
            sources = {source for _, source in pending.values()}
            destination = next((reg for reg in pending if reg not in sources), None)
            if destination is None:
                destination, (value, source) = next(iter(pending.items()))
                if indirect_target is None:
                    self.a.emit(isa.mov(ABI.status_register, source))
                    pending[destination] = (value, ABI.status_register)
                else:
                    # An indirect call owns flags. Use one temporary stack
                    # word to break the cycle instead.
                    self.a.emit(isa.push(source))
                    pending[destination] = (None, None)
                continue
            value, source = pending.pop(destination)
            if value is None:
                self.a.emit(isa.pop(destination))
            elif source is None:
                self.get(value, destination, use_destination_for_address=True)
            else:
                self.a.emit(isa.mov(destination, source))
        return len(stack_arguments)

    def discard_stack_arguments(self, count):
        if not count:
            return
        size = count * 4
        if size <= 0xFFFF:
            self.a.emit(isa.alu("add", 14, 14, size, True))
        else:
            self.a.literal(7, size)
            self.a.emit(isa.alu("add", 14, 14, 7))

    def load_stack_parameter(
        self, position, type_, saved_register_count, link_saved, destination=1
    ):
        # The frame pointer follows its saved predecessor, any saved value
        # registers, and an optional saved r13. Argument eight is at the entry SP.
        # The caller always pushes a full word regardless of the parameter's
        # width; on this big-endian target the value occupies that word's
        # low-order bytes, so a narrower load must start further into it.
        offset = 4 * (position - 7 + saved_register_count + int(link_saved)) + (
            4 - type_.size
        )
        if offset <= 0xFFFF:
            self.a.emit(isa.alu("add", 7, ABI.frame_pointer, offset, True))
        else:
            self.a.literal(7, offset)
            self.a.emit(isa.alu("add", 7, ABI.frame_pointer, 7))
        self.a.emit(isa.load(type_.size, destination, 7))
        self.normalize(destination, type_, zero_extended=True)

    def normalize(self, r, t, *, zero_extended=False):
        if t.kind == "int" and t.size < 4:
            if zero_extended and not t.signed and enabled("unsigned_load_zero_extension"):
                return
            shift = 32 - t.size * 8
            self.a.emit(isa.alu("lsl", r, r, shift, True))
            self.a.emit(isa.alu("asr" if t.signed else "lsr", r, r, shift, True))

    def comparison(self, op, signed, left=1, right=2, *, immediate=False, result=1):
        flags = ABI.status_register
        if enabled("compare_flag_extraction"):
            # Equality is flag bit 0, unsigned less-than bit 1, and
            # signed less-than bit 2. A register comparison can swap
            # operands to extract greater-than using the same flag.
            # Leave comparisons against zero to the independently
            # switchable nonzero materialization path.
            if op == "==" or (op == "!=" and not (immediate and right == 0)):
                self.a.emit(isa.alu("cmp", flags, left, right, immediate))
                self.a.emit(isa.alu("and", result, flags, 1, True))
                if op == "!=":
                    self.a.emit(isa.alu("xor", result, result, 1, True))
                return
            if op == "<" or (op == ">" and not immediate):
                if op == ">":
                    left, right = right, left
                self.a.emit(isa.alu("cmp", flags, left, right, immediate))
                self.a.emit(isa.alu("lsr", result, flags, 2 if signed else 1, True))
                if not signed:
                    self.a.emit(isa.alu("and", result, result, 1, True))
                return
        yes, end = self.unique(), self.unique()
        self.a.emit(isa.alu("cmp", flags, left, right, immediate))
        self.a.branch(self.condition_jump(op, signed), yes)
        compact = enabled("compact_boolean_materialization")
        self.a.emit(isa.mov(result, 0) if compact else isa.constant(result, 0))
        self.a.branch("jmp", end)
        self.a.label(yes)
        self.a.emit(isa.mov(result, 1, True) if compact else isa.constant(result, 1))
        self.a.label(end)

    @staticmethod
    def condition_jump(op, signed):
        return {
            "==": "je",
            "!=": "jne",
            "<": "jl" if signed else "jb",
            "<=": "jle" if signed else "jbe",
            ">": "jg" if signed else "ja",
            ">=": "jge" if signed else "jae",
        }[op]

    def reuse_leaf_argument_registers(self, instructions, ordered_groups, graph, live_through):
        """Try to eliminate a callee-save register from a leaf's allocation."""
        blocked = set()
        scratch_blocked = set()
        registers = self.register_values
        for item in instructions:
            op = item.op
            if op in ("label", "jump", "param", "branch_if", "return") or item.dst in self.rematerialized:
                continue
            if op in ("copy", "cast", "load", "const", "global_addr", "local_addr") and item.dst in registers:
                continue
            if op == "unary" and item.extra != "!" and item.dst in registers:
                continue
            if op in ("store", "cbranch_if", "binary"):
                direct_result = item.dst is None or item.dst in registers
                has_home = any(self.direct_operand_home(value) is not None for value in item.args)
                forced_scratch = op == "binary" and item.extra in (
                    "*", "/", "%", "==", "!=", "<", "<=", ">", ">=",
                )
                if has_home and direct_result and not forced_scratch:
                    continue
            affected = live_through[id(item)] | set(item.args) | {item.dst}
            blocked.update(affected)
            if op not in ("store", "cbranch_if") and not (
                op == "binary" and not forced_scratch
            ):
                scratch_blocked.update(affected)

        # With every SSA value in a register or rematerializable, the
        # body can use flags for materialization and long branches. This
        # leaves r7 available after incoming arguments have been placed.
        candidates_registers = [1, 2]
        if (
            self.allow_scratch_reuse and enabled("leaf_scratch_register_reuse")
            and all(group <= registers.keys() for group in ordered_groups)
        ):
            candidates_registers.append(ABI.scratch_register)
        # Evacuate whole saved registers, including disjoint webs.
        for saved in sorted({reg for reg in registers.values() if reg >= 8}, reverse=True):
            candidates = [
                group for group in ordered_groups
                if registers.get(min(group)) == saved
            ]
            for group in candidates:
                unavailable = {
                    registers.get(other) for value in group for other in graph.get(value, ())
                    if other not in group
                }
                register = next((
                    reg for reg in candidates_registers
                    if reg not in unavailable
                    and not group.intersection(scratch_blocked if reg == ABI.scratch_register else blocked)
                ), None)
                if register is None:
                    registers.update((value, saved) for group in candidates for value in group)
                    break
                registers.update((value, register) for value in group)
            else:
                self.reuse_leaf_operands = True

    def exchange_hot_spill(self, function, groups, group_graph, across_calls, pinned):
        """Exchange a hot spill with a cold register web when one blocks it."""
        cfg = build_cfg(function)
        loops = find_natural_loops(build_dominator_tree(cfg))
        if not loops:
            return

        depth_by_block = {
            block.label: sum(block.label in loop.blocks for loop in loops)
            for block in cfg.blocks
        }
        depths, references = {}, {}
        for block in cfg.blocks:
            depth = depth_by_block[block.label]
            for item in block.instructions:
                for value in (*item.args, item.dst):
                    if value is not None:
                        depths[value] = max(depths.get(value, 0), depth)
                        references[value] = references.get(value, 0) + 1
        homes = [self.register_values.get(min(group)) for group in groups]
        hotness = [max(depths.get(value, 0) for value in group) for group in groups]
        costs = [sum(references.get(value, 0) for value in group) for group in groups]
        for index in sorted(range(len(groups)), key=lambda i: (-hotness[i], -costs[i], i)):
            if homes[index] is not None or not hotness[index] or groups[index] & across_calls:
                continue
            conflicts = {}
            for neighbour in group_graph[index]:
                home = homes[neighbour]
                if home in (3, 4, 5, 6):
                    conflicts.setdefault(home, []).append(neighbour)
            for home, occupants in sorted(conflicts.items()):
                if len(occupants) != 1:
                    continue
                cold = occupants[0]
                if hotness[cold] != 0 or costs[cold] >= costs[index] or groups[cold] & pinned.keys():
                    continue
                for value in groups[cold]:
                    del self.register_values[value]
                self.register_values.update((value, home) for value in groups[index])
                homes[cold], homes[index] = None, home
                break

    def prepare_frame(self, f, resident_literals=()):
        """Lay out addressable objects and spill slots for live values."""
        offset = 0
        self.locals = {}
        instructions = f.instructions
        promoted = {
            instruction.extra[1]
            for instruction in instructions
            if instruction.op == "param"
        }
        addressed = {
            instruction.extra
            for instruction in instructions
            if instruction.op == "local_addr"
        }
        # An unused parameter has no local_addr (the lowerer only emits one on
        # actual use), but the prologue below still stores its incoming
        # argument register somewhere before anything has proven it unused.
        addressed |= {symbol.key for symbol in f.params}
        for symbol in f.params + f.locals:
            if symbol.key in promoted or symbol.key not in addressed:
                continue
            offset = align_up(offset + symbol.type.size, symbol.type.align)
            self.locals[symbol.key] = offset
        self.temp_base = align_up(offset, 4)

        definitions = {}
        writes = {}
        uses = {}
        for index, instruction in enumerate(instructions):
            if instruction.dst is not None:
                definitions.setdefault(instruction.dst, []).append(instruction)
                writes.setdefault(instruction.dst, []).append(index)
            for value in instruction.args:
                uses[value] = max(uses.get(value, -1), index)

        self.value_definitions = {
            value: items[0]
            for value, items in definitions.items()
            if len(items) == 1
        }
        self.rematerialized = {
            value: instruction
            for value, instruction in self.value_definitions.items()
            if instruction.op in ("const", "global_addr", "local_addr") and value not in resident_literals
        }

        # Give each materialized live value its own slot. Reusing intervals needs
        # control-flow liveness: a textual interval is unsound across loop edges.
        live_values = sorted(
            value
            for value in uses
            if value not in self.rematerialized and value in writes
        )
        # A small global allocation across the complete CFG. Values live over a
        # real call use callee-saved homes; ordinary branches preserve r3-r6.
        # Saving only selected registers keeps low-pressure functions inexpensive.
        definition_indexes = {}
        use_indexes = {}
        call_indexes = []
        for index, instruction in enumerate(instructions):
            if instruction.dst is not None:
                definition_indexes.setdefault(instruction.dst, []).append(index)
            for value in instruction.args:
                use_indexes.setdefault(value, []).append(index)
            if instruction.op in (
                "call",
                "direct_call",
                "tailcall",
                "direct_tailcall",
            ) or (
                instruction.op == "binary"
                and instruction.extra in ("*", "/", "%")
            ):
                call_indexes.append(index)

        # The use index contains one entry per operand, including repeated
        # operands of the same instruction. Reuse it to price each value.
        scores = {
            value: sum(len(item.args) for item in definitions[value]) + len(use_indexes[value])
            for value in live_values
        }

        pinned = {}
        for index, instruction in enumerate(instructions):
            if instruction.op != "halt" or not instruction.args:
                continue
            value = instruction.args[0]
            if (
                index > 0
                and instructions[index - 1].op in ("call", "direct_call")
                and instructions[index - 1].dst == value
            ):
                # The ABI already leaves this immediately consumed result in r1.
                pinned[value] = 1

        reuse_arguments = (
            enabled("leaf_argument_register_reuse") and enabled("direct_register_operands")
            and not self.target.pic and not call_indexes
            and len(f.params) <= len(ABI.argument_registers)
        )
        explicit_clobbers = (
            enabled("explicit_call_register_constraints")
            and enabled("accurate_call_result_liveness")
        )
        live_through = {} if reuse_arguments or explicit_clobbers else None
        graph, across_calls = interference_graph(f, live_through=live_through)
        hard_conflicts = {}
        if explicit_clobbers:
            call_registers = ABI.caller_saved | {ABI.link_register}
            # Tail calls leave the function, so there is no live-through edge.
            clobbers = {
                id(instructions[index]): call_registers for index in call_indexes
                if instructions[index].op not in ("tailcall", "direct_tailcall")
            }
            hard_conflicts = register_clobber_conflicts(live_through, clobbers)
        groups = copy_coalescing_groups(f, live_values, graph, pinned)
        group_for = {
            value: index for index, group in enumerate(groups) for value in group
        }
        group_graph = {index: set() for index in range(len(groups))}
        for value, neighbours in graph.items():
            if value not in group_for:
                continue
            group = group_for[value]
            group_graph[group].update(
                group_for[other]
                for other in neighbours
                if other in group_for and group_for[other] != group
            )
        group_scores = {
            index: sum(scores[value] for value in group)
            for index, group in enumerate(groups)
        }
        ordered = sorted(
            range(len(groups)),
            key=lambda group: (
                -len(group_graph[group]), -group_scores[group], min(groups[group])
            ),
        )
        callee_registers = [8, 9]
        # Guard branches may need scratch before any registers can be saved.
        if not self.target.checks_fixed_stack_growth:
            callee_registers.append(STACK_GUARD_SCRATCH)
        if not self.target.pic:
            callee_registers.append(12)
        # A fixed frame can use sp throughout the function when every call
        # passes its arguments in registers. Indirect call setup can push a
        # temporary, and stack parameters and dynamic locals need a stable fp.
        sp_frame_eligible = (
            enabled("stack_pointer_frames")
            and self.temp_base + 4 * len(live_values) <= 0xFFFF
            and len(f.params) <= len(ABI.argument_registers)
            and all(
                item.op not in ("stack_mark", "stack_alloc", "stack_restore", "call", "tailcall")
                and (item.op not in ("direct_call", "direct_tailcall")
                     or (len(item.args) <= len(ABI.argument_registers)
                         and (not item.args or enabled("parallel_call_arguments"))))
                for item in instructions
            )
        )
        if sp_frame_eligible:
            callee_registers.append(ABI.frame_pointer)

        def color(order):
            registers = dict(pinned)
            for group in order:
                values = groups[group]
                assigned = {
                    registers[value]
                    for value in values
                    if value in registers
                }
                if assigned:
                    register = next(iter(assigned))
                    registers.update((value, register) for value in values)
                    continue
                forbidden = {
                    registers.get(other)
                    for neighbour in group_graph[group]
                    for other in groups[neighbour]
                }
                if explicit_clobbers:
                    for value in values:
                        forbidden.update(hard_conflicts.get(value, ()))
                choices = [3, 4, 5, 6, *callee_registers]
                if not explicit_clobbers and any(value in across_calls for value in values):
                    choices = callee_registers
                register = next((item for item in choices if item not in forbidden), None)
                if register is not None:
                    registers.update((value, register) for value in values)
            return registers

        self.register_values = color(ordered)
        if enabled("loop_weighted_register_allocation") and not self.target.pic:
            cfg = build_cfg(f)
            loops = find_natural_loops(build_dominator_tree(cfg))
            if loops:
                references = [0] * len(groups)
                heat = [0] * len(groups)
                for block in cfg.blocks:
                    depth = sum(block.label in loop.blocks for loop in loops)
                    for item in block.instructions:
                        for value in (*item.args, item.dst):
                            group = group_for.get(value)
                            if group is not None:
                                references[group] += 1
                                heat[group] += 10 ** depth
                if any(
                    heat[i] > references[i] and min(group) not in self.register_values
                    for i, group in enumerate(groups)
                ):
                    weighted_order = sorted(
                        ordered, key=lambda group: (
                            -heat[group], -len(group_graph[group]), min(groups[group]),
                        ),
                    )
                    candidate = color(weighted_order)

                    def spill_cost(registers):
                        spilled = [
                            i for i, group in enumerate(groups) if min(group) not in registers
                        ]
                        return sum(heat[i] for i in spilled), sum(references[i] for i in spilled)

                    old_hot, old_references = spill_cost(self.register_values)
                    new_hot, new_references = spill_cost(candidate)
                    # Spill references are a proxy for generated code. Require
                    # a substantial reduction in both costs because register
                    # moves and callee saves can offset small gains.
                    if new_hot * 2 <= old_hot and new_references * 2 <= old_references:
                        ordered = weighted_order
                        self.register_values = candidate
                    if enabled("emitted_cost_register_allocation"):
                        alternatives = [
                            sorted(ordered, key=lambda group: (
                                -heat[group] / (len(group_graph[group]) + 1), min(groups[group]),
                            )),
                            _optimistic_order(ordered, group_graph, heat, len(callee_registers) + 4),
                        ]
                        alt_order, alt = min(
                            ((order, color(order)) for order in alternatives),
                            key=lambda pair: spill_cost(pair[1]),
                        )
                        hot, total = spill_cost(alt)
                        if (spill_cost(alt) < spill_cost(self.register_values)
                                and hot * 2 <= old_hot and total * 2 <= old_references):
                            self.allocation_choices.add(f.name)
                            if self.alternate_allocations is None or f.name in self.alternate_allocations:
                                ordered, self.register_values = alt_order, alt
        if enabled("hot_spill_exchange"):
            self.exchange_hot_spill(f, groups, group_graph, across_calls, pinned)
        if enabled("link_register_hot_spills") and not self.target.pic:
            has_call = any(
                item.op in ("call", "direct_call")
                or (item.op == "binary" and item.extra in ("*", "/", "%"))
                for item in instructions
            )
            never_returns = f.name == "_start" and all(
                item.op not in ("return", "tailcall", "direct_tailcall") for item in instructions
            )
            if (has_call or never_returns) and not any(
                item.op == "intrinsic" and item.extra == "jump" for item in instructions
            ):
                cfg = build_cfg(f)
                loops = find_natural_loops(build_dominator_tree(cfg))
                heat = {}
                for block in cfg.blocks:
                    depth = sum(block.label in loop.blocks for loop in loops)
                    if depth:
                        for item in block.instructions:
                            for value in (*item.args, item.dst):
                                if value in group_for:
                                    group = group_for[value]
                                    heat[group] = heat.get(group, 0) + 4 ** depth
                assigned = set()
                for index in sorted(heat, key=lambda group: (-heat[group], group)):
                    group = groups[index]
                    if (
                        group & self.register_values.keys() or group & across_calls
                        or assigned & group_graph[index]
                    ):
                        continue
                    self.register_values.update((value, ABI.link_register) for value in group)
                    assigned.add(index)

        if reuse_arguments:
            self.reuse_leaf_argument_registers(
                instructions, [groups[index] for index in ordered], graph, live_through
            )

        if enabled("short_lived_return_registers"):
            for block in f.blocks:
                for call, consumer in zip(block.instructions, block.instructions[1:]):
                    value = call.dst
                    group = group_for.get(value)
                    if (
                        call.op in ("call", "direct_call")
                        and group is not None and len(groups[group]) == 1
                        and value not in pinned and (
                            ABI.return_register not in hard_conflicts.get(value, ())
                            if explicit_clobbers else value not in across_calls
                        )
                        and consumer.op in ("branch_if", "cbranch_if", "halt", "return")
                        and value in consumer.args and len(use_indexes[value]) == 1
                        and all(
                            self.register_values.get(other) != ABI.return_register
                            for other in graph.get(value, ())
                        )
                    ):
                        self.register_values[value] = ABI.return_register

        # The same interference checks that made a web safe to coalesce
        # in a register also let an entirely spilled web share one word.
        spilled = [group for group in groups if not (group & self.register_values.keys())]
        if not enabled("spill_slot_coalescing"):
            spilled = [(value,) for group in spilled for value in sorted(group)]
        self.temp_offsets = {
            value: self.temp_base + 4 * (slot + 1)
            for slot, group in enumerate(spilled)
            for value in group
        }
        return self.temp_base + 4 * len(spilled)

    def release_frame(self, frame):
        if self.sp_frame is not None:
            self.a.emit(isa.alu("add", 14, 14, frame, True))
        else:
            self.a.emit(isa.mov(14, ABI.frame_pointer))
            self.a.emit(isa.pop(ABI.frame_pointer))

    def function(self, f):
        a = self.a
        a.label(f.name)
        self.sp_frame = None
        self.reuse_leaf_operands = False
        self.last_spill = None
        self.spill_loads.clear()
        self.frame_addresses.clear()
        instructions = f.instructions
        for instruction in instructions:
            if instruction.op == "init_pic":
                if self.target.pic:
                    a.emit(isa.counter(ABI.pic_base_register))
            elif instruction.op == "init_stack":
                if self.target.pic and not self.target.checks_fixed_stack_growth:
                    a.emit(isa.mov(14, 0))
            elif instruction.op == "zero_bss":
                self.emit_zero_bss()
            elif instruction.op == "relocate_globals":
                self.emit_relocations()
            else:
                break
        if f.name == "_start" and self.target.checks_fixed_stack_growth:
            a.literal(14, self.target.ram_size)
        if f.name == "_start" and self.needs_text_screen():
            self.emit_text_screen_setup()
        leaf_start = len(a.code)
        literal_start = len(a.literal_candidates)
        if self.emit_straight_leaf(f):
            self.frames[f.name] = 0
            return
        # The allocator is allowed to decline when local pressure exceeds its
        # register set. It emits no lasting partial fast path in that case.
        del a.code[leaf_start:]
        del a.literal_candidates[literal_start:]
        a.known_values.clear()
        resident_literals = ()
        if enabled("hot_constant_register_residency"):
            literals, selected = hot_literal_operands(f)
            if selected:
                self.allocation_choices.add(f.name)
                if self.alternate_allocations is None or f.name in self.alternate_allocations:
                    f, resident_literals = materialize_literals(f, literals, selected)
        frame = self.prepare_frame(f, resident_literals)
        if self.temp_offsets and enabled("regional_spill_placement"):
            f, frame, saving = split_spill_ranges(f, self.register_values, self.temp_offsets, frame)
            self.regional_saving += saving
        self.leaf_scratch = (
            ABI.status_register if ABI.scratch_register in self.register_values.values()
            else ABI.scratch_register
        )
        operand_scratch = self.leaf_scratch if self.reuse_leaf_operands else 1
        if ABI.frame_pointer in self.register_values.values():
            self.sp_frame = frame
        layout = layout_backedges(f, self.register_values) if enabled("loop_backedge_layout") else f
        instructions = layout.instructions
        measuring = f.name in self.allocation_choices
        if measuring:
            cfg = build_cfg(layout)
            tree = build_dominator_tree(cfg)
            loops = find_natural_loops(tree)
            mandatory = set()
            for loop in loops:
                for label in loop.blocks:
                    if all(tree.dominates(label, latch) for latch, _ in loop.back_edges):
                        mandatory.add(label)
            self.allocation_mandatory[f.name] = mandatory
            regions = {
                id(item): (block.label, sum(block.label in loop.blocks for loop in loops))
                for block in cfg.blocks
                for item in block.instructions
            }
            marks = a.measurement_offsets
            segments = [(len(marks), (None, 0))]
            marks.append(a.labels[f.name])
            last_region = (None, 0)
        register_casts = integer_register_casts(f.instructions)
        uses_frame = frame > 0 or len(f.params) > len(ABI.argument_registers)
        returns_to_caller = any(
            instruction.op in ("return", "tailcall", "direct_tailcall")
            for instruction in instructions
        )
        saves_link = returns_to_caller and any(
            instruction.op in ("call", "direct_call")
            or (
                instruction.op == "binary"
                and instruction.extra in ("*", "/", "%")
            )
            for instruction in instructions
        )
        saved_registers = sorted({
            register for register in self.register_values.values() if register in ABI.callee_saved
        })
        staged_seventh = len(f.params) >= len(ABI.argument_registers)
        self.frames[f.name] = (
            frame + 4 * len(saved_registers)
            + (4 if uses_frame and self.sp_frame is None else 0) + (4 if saves_link else 0)
        )
        if self.frames[f.name] >= self.target.ram_size:
            raise ImageCapacityError(f"{f.name}: stack frame exceeds RAM")
        self.guard_fixed_stack_growth(self.frames[f.name])
        if staged_seventh:
            # Frame setup uses r7 for stack addresses. Keep its incoming value
            # in caller-clobbered flags until those addresses are established.
            a.emit(isa.mov(ABI.status_register, ABI.argument_registers[-1]))
        if saves_link:
            a.emit(isa.push(ABI.link_register))
        for register in saved_registers:
            a.emit(isa.push(register))
        if uses_frame:
            if self.sp_frame is None:
                a.emit(isa.push(ABI.frame_pointer))
                a.emit(isa.mov(ABI.frame_pointer, 14))
            if frame <= 0xFFFF:
                a.emit(isa.alu("sub", 14, 14, frame, True))
            else:
                a.literal(7, frame)
                a.emit(isa.alu("sub", 14, 14, 7))
        promoted = {
            instruction.extra[1]: instruction
            for instruction in instructions
            if instruction.op == "param"
        }
        # Store every register parameter that needs a frame slot before moving
        # any promoted parameter into its allocated home.  A move such as
        # r1 -> r4 must not destroy the still-unhandled fourth argument.
        register_moves = []
        for r, sym in enumerate(f.params[:len(ABI.argument_registers) - 1], 1):
            if sym.key in promoted:
                instruction = promoted[sym.key]
                destination = self.register_values.get(instruction.dst)
                if destination is None:
                    self.put(instruction.dst, r)
                elif destination != r:
                    register_moves.append([destination, r])
            else:
                self.slot_address(self.locals[sym.key])
                a.emit(isa.store(sym.type.size, 7, r))

        # Both scratch registers are caller-clobbered. Use the one that is
        # not holding the staged seventh argument to break register cycles.
        move_scratch = ABI.scratch_register if staged_seventh else ABI.status_register
        while register_moves:
            selected = next(
                (
                    index
                    for index, (target, _) in enumerate(register_moves)
                    if target
                    not in {
                        source
                        for other, source in register_moves
                        if other != target
                    }
                ),
                None,
            )
            if selected is None:
                a.emit(isa.mov(move_scratch, register_moves[0][1]))
                register_moves[0][1] = move_scratch
                continue
            target, source = register_moves.pop(selected)
            a.emit(isa.mov(target, source))

        if staged_seventh:
            sym = f.params[len(ABI.argument_registers) - 1]
            if sym.key in promoted:
                self.put(promoted[sym.key].dst, ABI.status_register)
            else:
                self.slot_address(self.locals[sym.key])
                a.emit(isa.store(sym.type.size, 7, ABI.status_register))

        for r, sym in enumerate(
            f.params[len(ABI.argument_registers):], len(ABI.argument_registers) + 1
        ):
            self.load_stack_parameter(
                r, sym.type, len(saved_registers), saves_link
            )
            if sym.key in promoted:
                self.put(promoted[sym.key].dst, 1)
            else:
                self.slot_address(self.locals[sym.key])
                a.emit(isa.store(sym.type.size, 7, 1))
        epilogue = self.unique()
        terminated = False
        for instruction_index, i in enumerate(instructions):
            if measuring and i.op != "label":
                region = regions[id(i)]
                if region != last_region:
                    segments.append((len(marks), region))
                    marks.append(len(a.code))
                    last_region = region
            op = i.op
            result_register = 1
            if op in ("param", "init_pic", "init_stack", "zero_bss", "relocate_globals"):
                continue
            if op == "label":
                a.label(i.extra, local=True)
                continue
            if op == "jump":
                a.branch("jmp", i.extra, self.leaf_scratch)
                continue
            if op == "const":
                if i.dst in self.rematerialized:
                    continue
                result_register = self.register_values.get(i.dst, 1)
                self.emit_value_constant(result_register, i.extra)
            elif op == "global_addr":
                if i.dst in self.rematerialized:
                    continue
                result_register = self.register_values.get(i.dst, 1)
                a.address(result_register, i.extra)
            elif op == "local_addr":
                if i.dst in self.rematerialized:
                    continue
                result_register = self.register_values.get(i.dst, 1)
                self.slot_address(self.locals[i.extra], result_register)
            elif op == "stack_mark":
                a.emit(isa.mov(1, 14))
            elif op == "stack_alloc":
                self.get(i.args[0], 1)
                if self.target.checks_fixed_stack_growth:
                    a.emit(isa.alu("cmp", 15, 1, 0))
                    a.branch("je", "_stack_overflow", scratch=STACK_GUARD_SCRATCH)
                    self.guard_stack_subtraction(1)
                    a.emit(isa.alu("sub", 2, 14, 1))
                    self.guard_stack_floor(2)
                elif self.target.checks_heap_growth:
                    self.guard_vla_wrapped_stack()
                else:
                    a.emit(isa.alu("sub", 2, 14, 1))
                    self.mask_ram_address(2)
                a.emit(isa.mov(14, 2))
                a.emit(isa.mov(1, 2))
            elif op == "stack_restore":
                self.get(i.args[0], 14)
                continue
            elif op == "zero_bss":
                self.emit_zero_bss()
                continue
            elif op in ("cast", "copy"):
                preserves_bits = (i.dst, i.args[0]) in register_casts
                slot = self.temp_offsets.get(i.dst)
                if (
                    slot is not None and slot == self.temp_offsets.get(i.args[0])
                    and (op == "copy" or i.type.size == 4 or preserves_bits)
                ):
                    # Only bit-preserving casts can join a copy web.
                    continue
                result_register = self.register_values.get(i.dst, 1)
                self.get(i.args[0], result_register)
                if op == "cast" and not preserves_bits:
                    self.normalize(result_register, i.type)
            elif op == "load":
                result_register = self.register_values.get(i.dst, 1)
                address = self.rematerialized.get(i.args[0])
                if (enabled("absolute_symbolic_loads") and not self.target.pic
                        and address is not None and address.op == "global_addr"):
                    a.load_symbol(i.type.size, result_register, address.extra)
                else:
                    address_register = self.operand_register(i.args[0], result_register)
                    a.emit(isa.load(i.type.size, result_register, address_register))
                self.normalize(result_register, i.type, zero_extended=True)
            elif op == "store":
                address, value = i.args
                definition = self.rematerialized.get(address)
                if (enabled("absolute_symbolic_stores") and not self.target.pic
                        and definition is not None and definition.op == "global_addr"):
                    value_register = self.operand_register(value, 2)
                    scratch = 2 if operand_scratch == value_register == 1 else operand_scratch
                    a.store_symbol(i.type.size, value_register, definition.extra, scratch)
                else:
                    address_register, value_register = self.operand_registers(address, value)
                    a.emit(isa.store(i.type.size, address_register, value_register))
                continue
            elif op == "zero":
                self.get(i.args[0], 1)
                if enabled("small_aligned_zeroing") and i.extra <= 12:
                    definition = self.rematerialized.get(i.args[0])
                    alignment = (
                        min(4, definition.type.base.align)
                        if definition is not None and definition.op == "local_addr"
                        else 1
                    )
                    widths = []
                    remaining = i.extra
                    for width in (4, 2, 1):
                        if width <= alignment:
                            count, remaining = divmod(remaining, width)
                            widths.extend([width] * count)
                    if len(widths) <= 3:
                        for index, width in enumerate(widths):
                            a.emit(isa.store(width, 1, 0))
                            if index + 1 < len(widths):
                                a.emit(isa.alu("add", 1, 1, width, True))
                        continue
                if enabled("local_zero_fill_idioms") and i.extra > 0:
                    definition = self.rematerialized.get(i.args[0])
                    width = 1
                    if definition is not None and definition.op == "local_addr":
                        offset = self.locals[definition.extra]
                        width = next(size for size in (4, 2, 1) if offset % size == i.extra % size == 0)
                    a.literal(2, i.extra // width)
                    loop = self.unique()
                    a.label(loop)
                    a.emit(isa.store(width, 1, 0))
                    a.emit(isa.alu("add", 1, 1, width, True))
                    a.emit(isa.alu("sub", 2, 2, 1, True))
                    a.emit(isa.alu("cmp", 15, 2, 0))
                    a.branch("jne", loop)
                    continue
                a.literal(2, i.extra)
                loop, end = self.unique(), self.unique()
                a.label(loop)
                a.emit(isa.alu("cmp", 15, 2, 0))
                a.branch("je", end)
                a.emit(isa.store(1, 1, 0))
                a.emit(isa.alu("add", 1, 1, 1, True))
                a.emit(isa.alu("sub", 2, 2, 1, True))
                a.branch("jmp", loop)
                a.label(end)
                continue
            elif op == "unary":
                result_register = self.register_values.get(i.dst, 1)
                if i.extra == "!":
                    self.get(i.args[0], result_register)
                    # comparison() currently materializes its Boolean in r1.
                    if result_register != 1:
                        a.emit(isa.mov(1, result_register))
                    a.emit(isa.mov(2, 0))
                    self.comparison("==", False)
                    result_register = 1
                else:
                    if enabled("direct_unary_operands"):
                        source = self.operand_register(i.args[0], result_register)
                    else:
                        source = result_register
                        self.get(i.args[0], source)
                    a.emit(isa.alu(
                        "sub" if i.extra == "-" else "nor",
                        result_register,
                        0,
                        source,
                    ))
            elif op == "binary":
                left, right = i.args
                if enabled("folded_frame_addresses"):
                    destination = self.register_values.get(i.dst, 1)
                    if self.folded_frame_address(i.extra, left, right, destination):
                        self.put(i.dst, destination)
                        continue
                if i.extra == "+" and not self.target.pic and enabled("symbolic_add_immediates"):
                    # An indexed address can add its base without a separate
                    # materialization when the final symbol fits in U16.
                    for address, offset in ((right, left), (left, right)):
                        definition = self.rematerialized.get(address)
                        if definition is not None and definition.op == "global_addr":
                            destination = self.register_values.get(i.dst, 1)
                            source = self.operand_register(offset, 1)
                            scratch = 2 if operand_scratch == source == 1 else operand_scratch
                            # A wide address can use the result register as its
                            # temporary when the addition reads a different source.
                            if a.reuse_register_values and destination and destination != source:
                                scratch = destination
                            symbol = definition.extra
                            if symbol in self.far_bss_symbols:
                                self.emit_symbol_address(scratch, symbol)
                                a.emit(isa.alu("add", destination, source, scratch))
                            else:
                                a.add_symbol(destination, source, symbol, scratch)
                            self.put(i.dst, destination)
                            break
                    else:
                        definition = None
                    if definition is not None:
                        continue
                immediate = None
                if i.extra not in ("*", "/", "%"):
                    definition = self.rematerialized.get(right)
                    if definition and definition.op == "const":
                        value = definition.extra & 0xFFFFFFFF
                        if value <= 0xFFFF:
                            immediate = value
                    if (
                        i.extra in ("+", "&", "|", "^", "==", "!=")
                        and immediate is None
                    ):
                        definition = self.rematerialized.get(left)
                        if definition and definition.op == "const":
                            value = definition.extra & 0xFFFFFFFF
                            if value <= 0xFFFF:
                                left, right = right, left
                                immediate = value
                if i.extra in ("==", "!=", "<", "<=", ">", ">="):
                    if enabled("allocated_comparison_operands") and enabled("direct_register_operands"):
                        result_register = self.register_values.get(i.dst, 1)
                        if immediate is None:
                            lhs, rhs = self.operand_registers(left, right)
                        else:
                            lhs = self.operand_register(left, operand_scratch)
                            rhs = immediate
                    else:
                        self.get(left, 1)
                        lhs, rhs = 1, 2
                        if immediate is None:
                            self.get(right, 2)
                        else:
                            rhs = immediate
                    if (
                        enabled("branchless_nonzero_materialization")
                        and i.extra == "!=" and immediate == 0 and lhs != result_register
                    ):
                        # Either x or -x has its high bit set for every nonzero x.
                        a.emit(isa.alu("sub", result_register, 0, lhs))
                        a.emit(isa.alu("or", result_register, result_register, lhs))
                        a.emit(isa.alu("lsr", result_register, result_register, 31, True))
                    elif (
                        enabled("overlap_safe_nonzero")
                        and enabled("branchless_nonzero_materialization")
                        and i.extra == "!=" and immediate == 0
                    ):
                        # When the input and result share a register, the
                        # negate-and-OR form would overwrite the input.
                        flags = ABI.status_register
                        a.emit(isa.alu("cmp", flags, lhs, 0, True))
                        a.emit(isa.alu("and", result_register, flags, 1, True))
                        a.emit(isa.alu("xor", result_register, result_register, 1, True))
                    else:
                        self.comparison(
                            i.extra, i.type.signed, lhs, rhs,
                            immediate=immediate is not None, result=result_register,
                        )
                elif i.extra in ("*", "/", "%"):
                    self.get(left, 1)
                    self.get(right, 2)
                    helper = (
                        "__dyn_mul"
                        if i.extra == "*"
                        else "__dyn_"
                        + ("s" if i.type.signed else "u")
                        + ("div" if i.extra == "/" else "mod")
                    )
                    a.call(helper)
                else:
                    result_register = self.register_values.get(i.dst, 1)
                    if immediate is None:
                        left_register, right_operand = self.operand_registers(left, right)
                    else:
                        left_register = self.operand_register(left, operand_scratch)
                        right_operand = immediate
                    name = {
                        "+": "add",
                        "-": "sub",
                        "&": "and",
                        "|": "or",
                        "^": "xor",
                        "<<": "lsl",
                        ">>": "asr" if i.type.signed else "lsr",
                    }[i.extra]
                    a.emit(
                        isa.alu(
                            name,
                            result_register,
                            left_register,
                            right_operand,
                            immediate is not None,
                        )
                    )
            elif op == "call":
                arguments = i.args[1:]
                target = self.rematerialized.get(i.args[0])
                symbolic = (
                    target is not None
                    and target.op == "global_addr"
                    and not self.target.pic
                )
                stack_arguments = self.place_call_arguments(
                    arguments, None if symbolic else i.args[0]
                )
                if symbolic:
                    a.call(target.extra)
                else:
                    a.call_register(ABI.call_target_register)
                self.discard_stack_arguments(stack_arguments)
                self.normalize(1, i.type)
            elif op == "direct_call":
                stack_arguments = self.place_call_arguments(i.args)
                a.call(i.extra)
                self.discard_stack_arguments(stack_arguments)
                self.normalize(1, i.type)
            elif op == "tailcall":
                target = self.rematerialized.get(i.args[0])
                symbolic = (
                    target is not None
                    and target.op == "global_addr"
                    and not self.target.pic
                )
                self.place_call_arguments(i.args[1:], None if symbolic else i.args[0])
                if uses_frame:
                    self.release_frame(frame)
                for register in reversed(saved_registers):
                    a.emit(isa.pop(register))
                if saves_link:
                    a.emit(isa.pop(ABI.link_register))
                if symbolic:
                    a.branch("jmp", target.extra, ABI.call_target_register)
                else:
                    a.emit(isa.jump("jmp", ABI.call_target_register))
                continue
            elif op == "direct_tailcall":
                self.place_call_arguments(i.args)
                if uses_frame:
                    self.release_frame(frame)
                for register in reversed(saved_registers):
                    a.emit(isa.pop(register))
                if saves_link:
                    a.emit(isa.pop(ABI.link_register))
                a.branch("jmp", i.extra, ABI.call_target_register)
                continue
            elif op == "cbranch_if":
                operator, target_label = i.extra
                left, right = i.args
                immediate = self.u16_constant(right)
                if immediate is None and operator in ("==", "!="):
                    left_immediate = self.u16_constant(left)
                    if left_immediate is not None:
                        left, right = right, left
                        immediate = left_immediate
                if immediate is None:
                    left_register, right_operand = self.operand_registers(left, right)
                else:
                    left_register = self.operand_register(left, operand_scratch)
                    right_operand = immediate
                a.emit(
                    isa.alu(
                        "cmp",
                        15,
                        left_register,
                        right_operand,
                        immediate is not None,
                    )
                )
                a.branch(
                    self.condition_jump(operator, i.type.signed), target_label, self.leaf_scratch
                )
                continue
            elif op == "intrinsic":
                if enabled("direct_device_operands") and enabled("direct_register_operands") and i.extra in (
                    "input", "keyboard", "time", "time_low", "time_high", "persistent_load",
                ):
                    result_register = self.register_values.get(i.dst, 1)
                self.intrinsic(i, result_register)
                self.normalize(result_register, i.type)
            elif op == "branch_if":
                truthy, target_label = i.extra
                register = self.operand_register(i.args[0], operand_scratch)
                a.emit(isa.alu("cmp", 15, register, 0))
                a.branch("jne" if truthy else "je", target_label, self.leaf_scratch)
                continue
            elif op == "return":
                if i.args:
                    self.get(i.args[0], 1)
                if instruction_index + 1 != len(instructions):
                    a.branch("jmp", epilogue, self.leaf_scratch)
                continue
            elif op == "halt":
                if i.args:
                    self.get(i.args[0], 1)
                if uses_frame:
                    self.release_frame(frame)
                for register in reversed(saved_registers):
                    a.emit(isa.pop(register))
                if saves_link:
                    a.emit(isa.pop(ABI.link_register))
                a.label("_halt")
                if self.target.strict_isa:
                    a.branch("jmp", "_halt")
                else:
                    a.emit(isa.halt())
                terminated = True
                # A graph rewrite may serialize another reachable block after
                # a halt block (notably an explicit critical-edge trampoline
                # appended by SSA destruction). Halt has no fallthrough, but
                # those later labels still have to be emitted for incoming
                # branches. `terminated` suppresses only the final epilogue.
                continue
            else:
                raise AssertionError(f"unhandled IR opcode {op}")
            self.put(i.dst, result_register)
        if measuring and not terminated:
            segments.append((len(marks), (None, 0)))
            marks.append(len(a.code))
        if not terminated:
            a.label(epilogue)
            if uses_frame:
                self.release_frame(frame)
            for register in reversed(saved_registers):
                a.emit(isa.pop(register))
            if saves_link:
                a.emit(isa.pop(ABI.link_register))
            a.emit(isa.link_return())
        if measuring:
            segments.append((len(marks), (None, 0)))
            marks.append(len(a.code))
            self.allocation_ranges[f.name] = segments

    def select_literal_layout(self, assembler, layout, static_key):
        original = self.constant_pool
        sites = assembler.literal_candidates
        baseline = assembler, original
        if not assembler.compare_literals or not (sites or original):
            assembler.finish(lambda size: layout(size, original)[0],
                             static_key=(static_key, tuple(original.values())))
            return baseline

        def with_slots(selected):
            pool = dict(original)
            for site in selected:
                pool[site.literal] = site.label
            return assembler.with_literal_slots(selected), pool

        # Include the original policy as a size/performance floor. Compare the
        # emitted images, so data alignment, branch relaxation and the low
        # table's entry jump are charged to the plan that needs them.
        plans = [baseline]
        if sites:
            plans.append(with_slots(sites))
            savings = {}
            for site in sites:
                if site.literal not in savings:
                    savings[site.literal] = 0 if site.literal in original else -4
                savings[site.literal] += site.size - 4
            saving_sites = [site for site in sites if savings[site.literal] > 0]
            if 0 < len(saving_sites) < len(sites):
                plans.append(with_slots(saving_sites))
        if original:
            plans.append((assembler.with_literal_slots([], inline_words=True), {}))

        capacity = (self.target.ram_size - self.target.load_address % self.target.ram_size
                    - max(self.frames.values(), default=0))
        best = None
        baseline_size = None
        failure = None
        for plan in plans:
            asm, pool = plan
            if best is not None and enabled("link_size_bounds"):
                minimum, _ = asm.text_size_bounds()
                _, min_extent, min_size = layout(minimum, pool)
                if baseline_size is not None and min_size > baseline_size:
                    continue
                if min_extent > capacity:
                    continue
            try:
                asm.finish(lambda size: layout(size, pool)[0],
                           static_key=(static_key, tuple(pool.values())))
            except (ConditionalBranchRangeError, BranchScratchConflict) as exc:
                failure = exc
                continue
            _, extent, size = layout(len(asm.code), pool)
            if extent > capacity:
                failure = ImageCapacityError("literal layout exceeds available RAM or stack space")
                continue
            if plan is baseline:
                baseline_size = size
            if baseline_size is not None and size > baseline_size:
                continue
            count = self.text_instruction_count(asm)
            score = count, size
            if best is None or score < best[0]:
                best = score, plan
        if best is None:
            raise failure
        return best[1]

    def text_instruction_count(self, asm):
        pc = asm.text_start
        count = int(bool(pc))  # Execute the jump, skip the table words.
        if self.target.fixed_instruction_width:
            return count + (len(asm.code) - pc) // 4
        while pc < len(asm.code):
            pc += EXTENDED_FORMS[asm.code[pc]].size
            count += 1
        return count

    def append_functions(self):
        cache = _fragment_cache.get()
        for function in self.module.functions:
            if cache is None or function.name == "_start":
                self.function(function)
                continue
            key = (
                dumps(function), self.allow_scratch_reuse,
                self.alternate_allocations is None or function.name in self.alternate_allocations,
                enabled("regional_spill_placement"), self.heap_end_symbol,
                self.far_bss_symbols_key,
            )
            fragment = cache.get(key)
            if fragment is None:
                fragment = self.emit_fragment(function)
                # Bound retained alternatives within a compilation.
                if len(cache) < 4096:
                    cache[key] = fragment
            self.append_fragment(function.name, fragment)

    def emit_fragment(self, function):
        assembler, self.a = self.a, Assembler(self.target)
        constants, self.constant_pool = self.constant_pool, {}
        symbols, self.symbol_literals = self.symbol_literals, {}
        saving, self.regional_saving = self.regional_saving, 0
        overflow, self.needs_stack_overflow = self.needs_stack_overflow, False
        private_id, self.private_id = self.private_id, 0
        try:
            self.function(function)
            name = function.name
            return (
                self.a, self.constant_pool, self.symbol_literals, self.regional_saving,
                self.needs_stack_overflow, self.private_id, self.frames[name],
                name in self.allocation_choices, self.allocation_ranges.get(name),
                self.allocation_mandatory.get(name),
            )
        finally:
            self.a, self.constant_pool, self.symbol_literals = assembler, constants, symbols
            self.regional_saving, self.needs_stack_overflow = saving, overflow
            self.private_id = private_id

    def append_fragment(self, name, fragment):
        (code, constants, symbols, saving, overflow, private_labels, frame,
         alternative, ranges, mandatory) = fragment
        names = {f"@backend.{i}": f"@backend.{self.private_id + i}"
                 for i in range(1, private_labels + 1)}
        self.private_id += private_labels
        a = self.a
        start = len(a.code)
        mark = len(a.measurement_offsets)
        a.code.extend(code.code)
        for label, offset in code.labels.items():
            label = names.get(label, label)
            if label in a.labels:
                raise CompileError(f"duplicate backend symbol {label}")
            a.labels[label] = start + offset
        a.local_labels.update(names.get(label, label) for label in code.local_labels)
        for dest, fixups in ((a.fixups, code.fixups), (a.literal_candidates, code.literal_candidates)):
            dest.extend(replace(f, offset=start + f.offset, label=names.get(f.label, f.label),
                                literal_symbol=names.get(f.literal_symbol, f.literal_symbol))
                        for f in fixups)
        a.control_targets.update((start + offset, names.get(label, label))
                                 for offset, label in code.control_targets.items())
        a.measurement_offsets.extend(start + offset for offset in code.measurement_offsets)
        a.known_values.clear()
        self.constant_pool.update(constants)
        self.symbol_literals.update(symbols)
        self.regional_saving += saving
        self.needs_stack_overflow |= overflow
        self.frames[name] = frame
        if alternative:
            self.allocation_choices.add(name)
        if ranges is not None:
            self.allocation_ranges[name] = [(mark + index, region) for index, region in ranges]
            self.allocation_mandatory[name] = mandatory

    def build(self):
        self.target.validate()
        a = self.a
        self.far_bss_symbols_key = frozenset(self.far_bss_symbols)
        self.append_functions()
        if self.needs_stack_overflow:
            a.label("_stack_overflow")
            if self.target.strict_isa:
                a.branch("jmp", "_stack_overflow")
            else:
                a.emit(isa.halt())
        data = [
            g for section in ("rodata", "data") for g in self.module.globals
            if g.section == section
        ]
        bss = self.bss_globals()
        bss_alignment = max((g.symbol.type.align for g in bss), default=4)
        needs_heap = self.needs_heap_start()

        def static_layout(text_size, pool):
            labels = {}
            end = text_size
            for g in data:
                end = align_up(end, g.symbol.type.align)
                labels[g.symbol.key] = end
                end += len(g.data)
            for label in (*pool.values(), *self.symbol_literals.values()):
                address = align_up(end, 4)
                labels[label] = address
                if self.target.load_address + address <= 0xFFFF:
                    end = address + 4
            file_size = end
            if bss:
                end = align_up(end, max(4, bss_alignment))
                labels["@bss.start"] = end
                for g in bss:
                    end = align_up(end, g.symbol.type.align)
                    labels[g.symbol.key] = end
                    end += len(g.data)
                end = align_up(end, 4)
                labels["@bss.end"] = end
            if needs_heap:
                labels["__dyn_heap_start"] = end
                # Allow up to three bytes for runtime heap alignment.
                end += 3
            return labels, end, file_size

        static_key = (
            tuple((g.symbol.key, g.symbol.type.align, len(g.data)) for g in data),
            tuple((g.symbol.key, g.symbol.type.align, len(g.data)) for g in bss),
            bss_alignment, needs_heap, tuple(self.symbol_literals.values()),
        )
        a, self.constant_pool = self.select_literal_layout(a, static_layout, static_key)
        self.a = a
        for name, segments in self.allocation_ranges.items():
            costs = {}
            for (begin, region), (end, _) in zip(segments, segments[1:]):
                code = a.code[a.measurement_offsets[begin]:a.measurement_offsets[end]]
                count = (len(code) // 4 if self.target.fixed_instruction_width
                         else sum(1 for _ in decode_text(code, self.target)))
                costs[region] = costs.get(region, 0) + count
            self.allocation_costs[name] = costs
        text_size = len(a.code)
        _, virtual_end, _ = static_layout(text_size, self.constant_pool)
        for g in data:
            a.emit_data(bytes(a.labels[g.symbol.key] - len(a.code)))
            a.emit_data(g.data)
        literals = list(self.constant_pool.items())
        literals.extend(
            (self.target.load_address + a.labels[symbol], label)
            for symbol, label in self.symbol_literals.items()
        )
        for value, label in literals:
            address = a.labels[label]
            if self.target.load_address + address > 0xFFFF:
                del a.labels[label]
                continue
            a.emit_data(bytes(address - len(a.code)))
            a.emit_data(value.to_bytes(4, "big"))
        for g in self.module.globals:
            for offset, symbol, addend in g.relocations:
                if symbol not in a.labels:
                    raise CompileError(f"undefined symbol: {symbol}")
                value = (
                    0
                    if self.target.pic
                    else (self.target.load_address + a.labels[symbol] + addend)
                    & 0xFFFFFFFF
                )
                start = a.labels[g.symbol.key] + offset
                a.code[start : start + 4] = value.to_bytes(4, "big")
        size = len(a.code)
        start = self.target.load_address % self.target.ram_size
        if virtual_end > self.target.ram_size or start + virtual_end > self.target.ram_size:
            raise ImageCapacityError(
                "image does not fit contiguously in configured RAM at load address"
            )
        if virtual_end + max(self.frames.values(), default=0) > self.target.ram_size - start:
            raise ImageCapacityError(
                "image leaves insufficient RAM for the largest single stack frame"
            )
        symbols = {
            k: v + (0 if self.target.pic else self.target.load_address)
            for k, v in a.labels.items()
        }
        image = Image(bytes(a.code), symbols, self.target, self.frames)
        if self.target.lowering == "asm":
            image.assembly = render_assembly(image, text_size, a.control_targets, a.link_targets, a.text_start)
        elif self.target.strict_isa:
            for _ in decode_text(image.binary[a.text_start:text_size], self.target):
                pass
        return image


def _optimistic_order(ordered, graph, heat, register_count):
    """Peel easy groups first, then color in reverse removal order."""
    remaining = set(ordered)
    degree = {group: len(graph[group]) for group in ordered}
    peeled = []
    while remaining:
        easy = [group for group in remaining if degree[group] < register_count]
        if easy:
            group = min(easy, key=lambda item: (degree[item], item))
        else:
            group = min(remaining, key=lambda item: (heat[item] / (degree[item] + 1), item))
        remaining.remove(group)
        peeled.append(group)
        for neighbor in graph[group]:
            degree[neighbor] -= 1
    return list(reversed(peeled))


def _build(module, target, alternate_allocations=()):
    backend = Backend(module, target, alternate_allocations=alternate_allocations)
    try:
        image = backend.build()
    except BranchScratchConflict:
        # Only the final relaxed layout knows whether a conditional branch
        # needs to materialize its address while preserving flags.
        backend = Backend(module, target, allow_scratch_reuse=False,
                          alternate_allocations=alternate_allocations)
        image = backend.build()
    return image, backend


def _generate_with_regional_spills(module, target, alternate_allocations=()):
    try:
        image, backend = _build(module, target, alternate_allocations)
    except (ConditionalBranchRangeError, ImageCapacityError):
        if not enabled("regional_spill_placement"):
            raise
        with optimization_settings({"regional_spill_placement": False}):
            return _build(module, target, alternate_allocations)
    if not backend.regional_saving:
        return image, backend
    with optimization_settings({"regional_spill_placement": False}):
        try:
            baseline, ordinary = _build(module, target, alternate_allocations)
        except (ConditionalBranchRangeError, ImageCapacityError):
            return image, backend
    return min(((image, backend), (baseline, ordinary)), key=lambda pair: len(pair[0].binary))


def _cheaper_allocation(baseline, candidate, mandatory):
    # Charge all added hot instructions. Credit removals inside loops only
    # when a block is on every path to the backedge. Otherwise a cold arm
    # can appear to pay for extra work on the ordinary path.
    saving = 0
    for region in baseline.keys() | candidate.keys():
        label, depth = region
        difference = baseline.get(region, 0) - candidate.get(region, 0)
        if difference <= 0 or depth == 0 or label in mandatory:
            saving += difference * 10 ** depth
    return saving > 0


def generate(module, target=None):
    target = target or Target()
    baseline, ordinary = _generate_with_regional_spills(module, target)
    if not ordinary.allocation_choices:
        return baseline
    try:
        alternative, alternate = _generate_with_regional_spills(
            module, target, ordinary.allocation_choices,
        )
        chosen = {
            name for name, cost in ordinary.allocation_costs.items()
            if _cheaper_allocation(
                cost, alternate.allocation_costs.get(name, cost),
                ordinary.allocation_mandatory[name] & alternate.allocation_mandatory.get(name, set()),
            )
        }
        if not chosen:
            return baseline
        if chosen != ordinary.allocation_choices:
            alternative, _ = _generate_with_regional_spills(module, target, chosen)
    except (ConditionalBranchRangeError, ImageCapacityError):
        return baseline
    return min((alternative, baseline), key=lambda image: len(image.binary))
