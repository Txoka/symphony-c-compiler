#!/usr/bin/env python3
"""Real assembler for GCC's Symphony `.s` output (gcc/config/symphony/symphony.md).

Unlike gcc-backend/tools/gcc_assembler.py (the older moxie-hijack single-file
assembler for a different, Dynphony-flavoured `.s` dialect with no object-file/
relocation concept at all), this assembler supports genuine separate
compilation: each translation unit becomes its own relocatable object (see
symphony_obj.py for the format), with undefined symbols left as relocations
for symphony_ld.py to resolve when linking multiple objects (a user program,
libgcc.a, and eventually runtime/libc.a) into one flat Symphony/Dynphony
binary. This is what stands in for `as` when GCC's own build (including
libgcc's stage1->libgcc->stage2 bootstrap) invokes `as -o out.o in.s`.

Encoding is delegated to symphony/targets/symphony/isa.py + registers.py --
the exact same byte-level encoder dyncc's own backend uses -- so GCC-emitted
code and dyncc-emitted code are byte-for-byte identical for the same
mnemonic/operand shape.
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from symphony.targets.symphony import isa
from symphony.targets.symphony.registers import parse_register, Register

from symphony_obj import ObjectFile, Reloc, Symbol

COMMENT_OR_STRING = re.compile(r'"(?:\\.|[^"\\])*"|(?P<comment>//|#)')

COND_JUMP = {
    "je": "je", "jne": "jne", "jb": "jb", "jae": "jae", "jbe": "jbe",
    "ja": "ja", "jl": "jl", "jge": "jge", "jle": "jle", "jg": "jg",
}


def pad_fixed_width(data):
    """Symphony pads every raw sub-instruction to 4 bytes; mirrors
    Assembler.emit in symphony/targets/symphony/assembler.py exactly, so
    GCC-driven and dyncc-driven code share identical instruction boundaries.
    """
    data = bytes(data)
    out = bytearray()
    position = 0
    while position < len(data):
        opcode = data[position]
        if opcode in (0, 8):
            size = 1
        elif opcode in (1, 3, 5, 6, 7):
            size = 2
        elif opcode in (2, 4) or 0x20 <= opcode <= 0x77:
            size = 4 if opcode & 0x10 else 3
        elif opcode in (0x12, 0x14):
            size = 4
        else:
            raise ValueError(f"cannot pad unknown Symphony opcode {opcode:#x}")
        instruction = data[position:position + size]
        if len(instruction) != size:
            raise ValueError("truncated instruction while padding Symphony")
        out.extend(instruction)
        out.extend(bytes(4 - size))
        position += size
    return bytes(out)


def encode_width(data, fixed_width):
    """Symphony (fixed_width=True): pad every raw sub-instruction to 4
    bytes via pad_fixed_width above. Dynphony (fixed_width=False): emit the
    raw variable-length bytes as-is -- no padding at all. This mirrors
    symphony/targets/symphony/assembler.py's Assembler.emit exactly (its
    `if not self.target.fixed_instruction_width: self.code.extend(data);
    return` early-out), which is the reference dyncc's own backend already
    uses for both encodings of this identical ISA -- ported here rather
    than re-derived so GCC-driven and dyncc-driven Dynphony code stay
    byte-for-byte identical too, exactly like the Symphony path already is.
    """
    return pad_fixed_width(data) if fixed_width else bytes(data)


INSN_SLOT = 4  # every Symphony sub-instruction occupies exactly 4 bytes
LINK_CALL_SLOTS = 3    # counter, add-immediate, jmp -> 12 bytes
LA_SLOTS = 3            # mov-hi16, lsl, or-lo16 -> 12 bytes (isa.constant)


def parse_register_operand(tok):
    return parse_register(tok.strip())


def parse_address_operand(tok, *, require_brackets=False):
    tok = tok.strip()
    if tok.startswith("[") and tok.endswith("]"):
        tok = tok[1:-1].strip()
    elif require_brackets:
        raise ValueError(f"expected a bracketed memory operand, got {tok!r}")
    try:
        return parse_register_operand(tok), False
    except ValueError:
        return int(tok, 0), True


def _parse_asm_string(rest):
    """Parse a GNU-as `.ascii "..."` operand (the only operand form GCC's
    own string-literal output ever emits for this target -- no multi-
    string comma lists) into raw bytes, honoring backslash escapes:
    octal \\NNN (1-3 digits, GCC's own escaping for non-printable bytes)
    and the common C ones (\\n \\t \\r \\\\ \\" \\0)."""
    s = rest.strip()
    if not (s.startswith('"') and s.endswith('"') and len(s) >= 2):
        raise ValueError(f"expected a quoted string operand, got {rest!r}")
    s = s[1:-1]
    out = bytearray()
    i = 0
    simple = {"n": 10, "t": 9, "r": 13, "\\": 92, '"': 34, "a": 7, "b": 8,
              "f": 12, "v": 11}
    while i < len(s):
        c = s[i]
        if c != "\\":
            out.append(ord(c))
            i += 1
            continue
        i += 1
        if i >= len(s):
            break
        esc = s[i]
        if esc in simple:
            out.append(simple[esc])
            i += 1
        elif esc.isdigit():
            j = i
            while j < len(s) and j < i + 3 and s[j].isdigit():
                j += 1
            out.append(int(s[i:j], 8) & 0xFF)
            i = j
        else:
            out.append(ord(esc))
            i += 1
    return bytes(out)


def parse_int_or_symbol(tok):
    """Returns an int for a pure numeric literal, or a bare symbol name
    (str) for a plain symbol. A GNU-as-style `symbol+N` / `symbol-N`
    expression (e.g. libgcc2.c's `__DTOR_LIST__ + 1`, which GCC emits
    into .s as `__DTOR_LIST__+4` after scaling by pointer size) is split
    into a `(symbol, addend)` tuple rather than treated as one opaque
    symbol name -- treating the whole expression as a symbol name silently
    produces an always-undefined symbol at link time (the linker's symbol
    table never contains a literal "__DTOR_LIST__+4" entry), so any
    program whose libgcc-provided startup path references such an
    expression (e.g. main()'s implicit call to __main, which walks
    __DTOR_LIST__) fails to link. Caught by direct end-to-end testing: a
    trivial `int main(void){...}` program failed to link against
    libgcc.a with "undefined symbol '__DTOR_LIST__+4'".
    """
    tok = tok.strip()
    try:
        return int(tok, 0)
    except ValueError:
        pass
    if tok.startswith("-"):
        try:
            return int(tok, 0)
        except ValueError:
            pass
    match = re.match(r"^([A-Za-z_.$][\w.$]*)\s*([+-]\s*\d+)\s*$", tok)
    if match:
        symbol = match.group(1)
        addend = int(match.group(2).replace(" ", ""), 0)
        return (symbol, addend)
    return tok  # symbol name


class Assembler:
    """Two-pass assembler: pass 1 lays out sizes/labels, pass 2 encodes and
    records relocations for anything referencing a symbol not yet known to
    be a fixed numeric value within this translation unit."""

    def __init__(self, unit_name, fixed_width=True):
        self.unit_name = unit_name
        # True: Symphony (pad every sub-instruction to 4 bytes). False:
        # Dynphony (emit the identical instruction encoding variable-length,
        # unpadded) -- see encode_width()/self._enc() above, mirroring
        # symphony/targets/symphony/assembler.py's Assembler.emit.
        self.fixed_width = fixed_width
        self.sections = {"text": bytearray(), "data": bytearray(), "bss_size": 0}
        self.cur_section = "text"
        self.labels = {}       # name -> (section, offset)
        self.globals = set()
        self.pending_bss = []  # (name, size, align) emitted while in .bss
        self.relocs = []       # (section, offset, symbol, addend, kind)
        self._local_counter = 0

    def _enc(self, data):
        return encode_width(data, self.fixed_width)

    # ---- directive/line parsing -------------------------------------

    @staticmethod
    def split_line(raw):
        for token in COMMENT_OR_STRING.finditer(raw):
            if token.lastgroup == "comment":
                return raw[:token.start()].strip()
        return raw.strip()

    def assemble(self, text):
        # Pass 1: compute instruction sizes and section layout, recording
        # label offsets as we go (labels must be known before pass 2 can
        # decide immediate-vs-materialized forms for backward refs, and
        # ARE needed for forward refs too -- since this is single-unit
        # layout, not whole-program layout, any symbol not defined in this
        # unit becomes a relocation in pass 2 regardless).
        parsed_lines = []
        self.cur_section = "text"
        offsets = {"text": 0, "data": 0}
        for raw in text.splitlines():
            line = self.split_line(raw)
            if not line:
                continue
            label_match = re.match(r"^([A-Za-z_.$][\w.$]*):\s*$", line)
            if label_match:
                name = label_match.group(1)
                if self.cur_section == "bss":
                    self._pending_bss_label = name
                else:
                    self.labels[name] = (self.cur_section, offsets[self.cur_section])
                parsed_lines.append(("label", name))
                continue
            if line.startswith(".") or re.match(r"^U[0-9]+(?:\s|$)", line):
                self._handle_directive(line, offsets, parsed_lines)
                continue
            # instruction
            mnem, operands = self._split_insn(line)
            size = self._insn_size(mnem, operands)
            parsed_lines.append(("insn", mnem, operands, size))
            offsets[self.cur_section] += size

        # Pass 2: write section bytes (instructions AND queued directive
        # data, in the same order pass 1 saw them) and emit relocations
        # for any symbol not defined in this translation unit (checked
        # against self.labels). `cursors` is the ONLY position tracker
        # here, deliberately -- every write to self.sections happens in
        # this loop so cursors always matches the true byte offset,
        # unlike the old design where pass 1 wrote directive bytes
        # directly into self.sections while pass 2 tracked a separate,
        # independently-zeroed cursor (see _handle_directive's comment).
        self.cur_section = "text"
        cursors = {"text": 0, "data": 0}
        for entry in parsed_lines:
            if entry[0] == "label":
                continue
            if entry[0] == "section":
                self.cur_section = entry[1]
                continue
            if entry[0] == "data":
                _, section, data = entry
                self.sections[section].extend(data)
                cursors[section] += len(data)
                continue
            _, mnem, operands, size = entry
            encoded = self._encode_insn(mnem, operands, cursors[self.cur_section])
            assert len(encoded) == size, (mnem, operands, len(encoded), size)
            self.sections[self.cur_section].extend(encoded)
            cursors[self.cur_section] += size

    def _split_insn(self, line):
        parts = line.split(None, 1)
        mnem = parts[0]
        rest = parts[1] if len(parts) > 1 else ""
        operands = [o.strip() for o in rest.split(",")] if rest else []
        mnem = {
            "in": "input",
            "out": "output",
            "pload": "persistent_load",
            "pstore": "persistent_store",
        }.get(mnem, mnem)
        return mnem, operands

    def _handle_directive(self, line, offsets, parsed_lines):
        # IMPORTANT: this only computes LAYOUT (section, size, and -- for
        # symbol-valued data directives -- a reloc whose *offset* is a
        # pass-1 `offsets[section]` coordinate) and queues a ("data",
        # section, bytes-or-None) entry for pass 2 to actually write.
        # Earlier versions of this method wrote bytes straight into
        # self.sections during pass 1 while pass 2 separately tracked its
        # own `cursors` dict starting at 0 for instruction encoding --
        # those two coordinate systems silently diverged the moment any
        # data directive preceded an instruction in the same section
        # (e.g. a GCC-emitted string literal ahead of the function that
        # references it), corrupting every later relocation site offset
        # in that section by the directive's byte length. Queuing data
        # writes as parsed_lines entries and having ONLY pass 2 write to
        # self.sections keeps both coordinate systems identical by
        # construction. (Caught by direct emulator-level testing: a
        # linked `link_call` to a real function jumped to the wrong
        # address whenever a string literal preceded it in the same
        # translation unit -- silent, not a build-time error.)
        parts = line.split(None, 1)
        name = parts[0]
        rest = parts[1] if len(parts) > 1 else ""

        if name in (".ascii", ".asciz", ".string"):
            # GNU-as string directives: a double-quoted string with
            # backslash escapes (octal \NNN, and the usual \n/\t/\\/\"
            # C-style ones), emitted byte-for-byte into the current
            # section. .asciz/.string add an implicit trailing NUL;
            # .ascii does not (GCC's own string-literal output always
            # supplies its own explicit "\0" for .ascii, per the
            # default_elf_asm_output_ascii-alike behavior symphony.h's
            # STRING_LIMIT-less path falls back to). Parsed here (not
            # via the generic comma-split below) because a string
            # literal can legitimately contain a comma.
            data = _parse_asm_string(rest)
            if name != ".ascii":
                data += b"\x00"
            parsed_lines.append(("data", self.cur_section, bytes(data)))
            offsets[self.cur_section] += len(data)
            return

        if name.startswith("U") and name[1:].isdigit():
            bits = int(name[1:])
            if bits < 8 or bits % 8:
                raise ValueError(f"{name}: width must be a positive multiple of 8")
            value = int(rest, 0)
            if value < 0 or value.bit_length() > bits:
                raise ValueError(f"value does not fit {name}")
            data = value.to_bytes(bits // 8, "big")
            parsed_lines.append(("data", self.cur_section, data))
            offsets[self.cur_section] += len(data)
            return

        args = [a.strip() for a in rest.split(",")] if rest else []

        if name == ".text":
            self.cur_section = "text"
            parsed_lines.append(("section", "text"))
            return
        if name == ".data":
            self.cur_section = "data"
            parsed_lines.append(("section", "data"))
            return
        if name == ".bss":
            self.cur_section = "bss"
            self._pending_bss_label = None
            return
        if name == ".section":
            # ELF-style `.section NAME,"flags",@type` -- only NAME matters
            # here (no real ELF section semantics for this target). Bucket
            # by conventional prefix.
            sect_name = args[0].strip('"') if args else ".text"
            if sect_name.startswith(".bss"):
                self.cur_section = "bss"
                self._pending_bss_label = None
            elif sect_name.startswith(".data"):
                self.cur_section = "data"
                parsed_lines.append(("section", "data"))
            else:
                # .rodata, .text.*, etc: fold into data/text respectively.
                if sect_name.startswith(".text"):
                    self.cur_section = "text"
                    parsed_lines.append(("section", "text"))
                else:
                    self.cur_section = "data"
                    parsed_lines.append(("section", "data"))
            return
        if name == ".global" or name == ".globl":
            self.globals.add(args[0])
            return
        if name in (".p2align", ".align", ".balign"):
            align = int(args[0], 0)
            if name == ".p2align":
                align = 1 << align
            if self.cur_section == "bss":
                return  # bss alignment handled by the linker via symbol align
            cur = offsets[self.cur_section]
            pad = (-cur) % align
            if pad:
                parsed_lines.append(("data", self.cur_section, bytes(pad)))
                offsets[self.cur_section] += pad
            return
        if name == ".zero" or name == ".skip":
            size = int(args[0], 0)
            if self.cur_section == "bss":
                label = getattr(self, "_pending_bss_label", None)
                if label:
                    self.pending_bss.append((label, size))
                    self._pending_bss_label = None
                else:
                    self.sections["bss_size"] += size
                return
            parsed_lines.append(("data", self.cur_section, bytes(size)))
            offsets[self.cur_section] += size
            return
        if name in (".byte", ".2byte", ".short", ".hword", ".4byte", ".long", ".word"):
            width = {".byte": 1, ".2byte": 2, ".short": 2, ".hword": 2,
                      ".4byte": 4, ".long": 4, ".word": 4}[name]
            for a in args:
                v = parse_int_or_symbol(a)
                if isinstance(v, int):
                    # Symphony is big-endian throughout (isa.py's u16()
                    # uses to_bytes(2, "big"), and Machine.read() in
                    # symphony/emulator/machine.py assembles multi-byte
                    # memory reads big-endian) -- data directives must
                    # match, or GCC-initialized globals silently read back
                    # byte-swapped.
                    parsed_lines.append(("data", self.cur_section,
                        (v & ((1 << (8 * width)) - 1)).to_bytes(width, "big")))
                else:
                    symbol, sym_addend = v if isinstance(v, tuple) else (v, 0)
                    off = offsets[self.cur_section]
                    self.relocs.append((self.cur_section, off, symbol, sym_addend, f"data{width}", 0))
                    parsed_lines.append(("data", self.cur_section, bytes(width)))
                offsets[self.cur_section] += width
            return
        # Unrecognized directive (e.g. .file, .ident, .size, .type,
        # .cfi_*): safe to ignore -- no debug info, no ELF metadata.

    # ---- instruction sizing -------------------------------------------

    def _insn_size(self, mnem, operands):
        if not self.fixed_width:
            return self._insn_size_dynphony(mnem, operands)
        if mnem == "link_call":
            return INSN_SLOT * LINK_CALL_SLOTS
        if mnem == "link_return":
            return INSN_SLOT
        if mnem == "la":
            return INSN_SLOT * LA_SLOTS
        if mnem in ("push", "pop"):
            return INSN_SLOT * 2  # sub/add sp,4 + store/load
        if mnem == "cmp":
            return INSN_SLOT
        if mnem in COND_JUMP or mnem == "jmp":
            return INSN_SLOT
        if mnem in ("store_32", "store_16", "store_8", "load_32", "load_16", "load_8"):
            return INSN_SLOT
        if mnem in ("nop", "halt"):
            return INSN_SLOT
        if mnem == "mov":
            return INSN_SLOT
        # ALU 3-operand forms: add/sub/and/or/xor/lsl/lsr/asr/nor/nand
        return INSN_SLOT

    def _is_register(self, tok):
        try:
            parse_register_operand(tok)
            return True
        except ValueError:
            return False

    def _insn_size_dynphony(self, mnem, operands):
        """Dynphony (variable-length) instruction sizes -- computed from
        the exact same opcode-to-size mapping pad_fixed_width/encode_width
        use (register form: 3 bytes for most ALU/load/store ops, 2 bytes
        for the single-operand I/O opcodes; immediate form: +1 byte for
        the U16 immediate), never a separate invented table. This mirrors
        _encode_insn's own branching (register-operand try/except
        ValueError pattern) exactly, purely to determine operand FORM
        (register vs. immediate) -- it never resolves a symbol or records
        a relocation, unlike _encode_insn, so it is safe to call during
        pass 1 before labels are known and before pass 2 does the real,
        reloc-recording encode.
        """
        if mnem == "mov":
            _, s = operands
            return len(isa.mov(Register.ZR, Register.ZR, not self._is_register(s)))
        alu_names = {"add", "sub", "and", "or", "xor", "lsl", "lsr", "asr", "nor", "nand"}
        if mnem in alu_names or mnem == "cmp":
            b = operands[-1]
            return len(isa.alu("add", Register.ZR, Register.ZR, Register.ZR, not self._is_register(b)))
        if mnem == "jmp" or mnem in COND_JUMP:
            (t,) = operands
            return len(isa.jump("jmp", Register.ZR, not self._is_register(t)))
        if mnem in ("store_32", "store_16", "store_8"):
            address, immediate = parse_address_operand(operands[0], require_brackets=True)
            return len(isa.store(4, address, Register.ZR, immediate))
        if mnem in ("load_32", "load_16", "load_8"):
            address, immediate = parse_address_operand(operands[1], require_brackets=True)
            return len(isa.load(4, Register.ZR, address, immediate))
        if mnem == "push":
            return len(isa.push(Register.SP))
        if mnem == "pop":
            return len(isa.pop(Register.SP))
        if mnem == "halt":
            return len(isa.halt())
        if mnem == "nop":
            return len(isa.mov(Register.ZR, Register.ZR))
        if mnem == "input" or mnem == "keyboard" or mnem in ("time_0", "time_1") or mnem == "counter":
            return 2
        if mnem == "output":
            (v,) = operands
            return len(isa.output(Register.ZR, False)) if self._is_register(v) else len(isa.output(0, True))
        if mnem == "screen":
            _, value = operands
            return len(isa.screen(0, Register.ZR, False)) if self._is_register(value) else len(isa.screen(0, 0, True))
        if mnem in ("persistent_load", "persistent_store"):
            address = operands[1] if mnem == "persistent_load" else operands[0]
            _, immediate = parse_address_operand(address)
            return len(isa.persistent_load(Register.ZR, 0, immediate))
        if mnem == "link_return":
            return len(isa.link_return())
        if mnem == "link_call":
            (t,) = operands
            if self._is_register(t):
                tr = parse_register_operand(t)
                return len(isa.link_call(tr, return_offset=9))
            # Symbol/label target: counter + add-immediate + jmp-immediate
            # (matches _encode_insn's own symbol-target branch exactly).
            return len(isa.counter(Register.R13)) + \
                   len(isa.alu("add", Register.R13, Register.R13, 12, True)) + \
                   len(isa.jump("jmp", 0, True))
        if mnem == "la":
            return len(isa.constant(Register.R1, 0))  # always 12 bytes unpadded too
        raise ValueError(f"unsupported Symphony GCC mnemonic for Dynphony sizing: {mnem} {operands}")

    # ---- instruction encoding -------------------------------------------

    def _resolve_or_reloc(self, tok, section, offset, kind, addend=0):
        """Return an int if resolvable now (numeric literal or defined-in-unit
        label whose value we already know from pass 1), else record a
        relocation with placeholder 0 and return 0."""
        v = parse_int_or_symbol(tok)
        if isinstance(v, int):
            return v
        symbol, sym_addend = v if isinstance(v, tuple) else (v, 0)
        # Whether v is a same-unit label or a genuinely external symbol,
        # always emit a relocation -- the linker resolves ALL symbols
        # (local labels included) uniformly once it has assigned final
        # section base addresses.
        self.relocs.append((section, offset, symbol, addend + sym_addend, kind, 0))
        return 0

    def _encode_insn(self, mnem, operands, offset):
        section = self.cur_section

        if mnem == "mov":
            d, s = operands
            dr = parse_register_operand(d)
            try:
                sr = parse_register_operand(s)
                return self._enc(isa.mov(dr, sr))
            except ValueError:
                imm = parse_int_or_symbol(s)
                if isinstance(imm, int):
                    if imm < 0:
                        imm &= 0xFFFF
                    return self._enc(isa.mov(dr, imm, True))
                raise ValueError(f"mov with unresolved symbol operand not supported: {s}")

        alu_names = {"add", "sub", "and", "or", "xor", "lsl", "lsr", "asr", "nor", "nand"}
        if mnem in alu_names:
            d, a, b = operands
            dr = parse_register_operand(d)
            ar = parse_register_operand(a)
            try:
                br = parse_register_operand(b)
                return self._enc(isa.alu(mnem, dr, ar, br, False))
            except ValueError:
                imm = parse_int_or_symbol(b)
                if not isinstance(imm, int):
                    imm = self._resolve_or_reloc(b, section, offset, "abs16")
                if imm < 0:
                    imm &= 0xFFFF
                return self._enc(isa.alu(mnem, dr, ar, imm, True))

        if mnem == "cmp":
            a, b = operands
            ar = parse_register_operand(a)
            try:
                br = parse_register_operand(b)
                return self._enc(isa.alu("cmp", Register.FLAGS, ar, br, False))
            except ValueError:
                imm = parse_int_or_symbol(b)
                if imm < 0:
                    imm &= 0xFFFF
                return self._enc(isa.alu("cmp", Register.FLAGS, ar, imm, True))

        if mnem == "jmp" or mnem in COND_JUMP:
            (t,) = operands
            name = "jmp" if mnem == "jmp" else COND_JUMP[mnem]
            try:
                tr = parse_register_operand(t)
                return self._enc(isa.jump(name, tr))
            except ValueError:
                val = self._resolve_or_reloc(t, section, offset, "jump_u16")
                return self._enc(isa.jump(name, val & 0xFFFF, True))

        if mnem in ("store_32", "store_16", "store_8"):
            size = {"store_32": 4, "store_16": 2, "store_8": 1}[mnem]
            mem, val = operands
            address, immediate = parse_address_operand(mem, require_brackets=True)
            val_reg = parse_register_operand(val)
            return self._enc(isa.store(size, address, val_reg, immediate))

        if mnem in ("load_32", "load_16", "load_8"):
            size = {"load_32": 4, "load_16": 2, "load_8": 1}[mnem]
            dst, mem = operands
            dst_reg = parse_register_operand(dst)
            address, immediate = parse_address_operand(mem, require_brackets=True)
            return self._enc(isa.load(size, dst_reg, address, immediate))

        if mnem == "push":
            (r,) = operands
            return self._enc(isa.push(parse_register_operand(r)))

        if mnem == "pop":
            (r,) = operands
            return self._enc(isa.pop(parse_register_operand(r)))

        if mnem == "halt":
            return self._enc(isa.halt())

        if mnem == "nop":
            return self._enc(isa.mov(Register.ZR, Register.ZR))

        # Raw I/O opcodes (docs/isa.txt): no .md pattern exists for these
        # (GCC has no generic notion of "read a keypress" or "write a
        # framebuffer setting"), so the runtime/libc sources reach them via
        # plain __asm__ text (GCC's generic inline-asm support works for
        # any well-formed target .s output, no dedicated builtins needed)
        # and this assembler recognizes the mnemonics directly.
        if mnem == "input":
            (d,) = operands
            return self._enc(isa.input_(parse_register_operand(d)))

        if mnem == "output":
            (v,) = operands
            try:
                vr = parse_register_operand(v)
                return self._enc(isa.output(vr, False))
            except ValueError:
                imm = parse_int_or_symbol(v)
                if not isinstance(imm, int):
                    raise ValueError(f"output immediate operand must be a literal: {v}")
                if imm < 0:
                    imm &= 0xFFFF
                return self._enc(isa.output(imm, True))

        if mnem == "keyboard":
            (d,) = operands
            return self._enc(isa.keyboard(parse_register_operand(d)))

        if mnem in ("time_0", "time_1"):
            (d,) = operands
            part = 0 if mnem == "time_0" else 1
            return self._enc(isa.time(part, parse_register_operand(d)))

        if mnem == "screen":
            setting, value = operands
            sr = parse_register_operand(setting)
            try:
                vr = parse_register_operand(value)
                return self._enc(isa.screen(sr, vr, False))
            except ValueError:
                imm = parse_int_or_symbol(value)
                if not isinstance(imm, int):
                    raise ValueError(f"screen immediate operand must be a literal: {value}")
                if imm < 0:
                    imm &= 0xFFFF
                return self._enc(isa.screen(sr, imm, True))

        if mnem == "persistent_load":
            d, address = operands
            value, immediate = parse_address_operand(address)
            return self._enc(isa.persistent_load(
                parse_register_operand(d), value, immediate
            ))

        if mnem == "persistent_store":
            address, value = operands
            target, immediate = parse_address_operand(address)
            return self._enc(isa.persistent_store(
                target, parse_register_operand(value), immediate
            ))

        if mnem == "counter":
            (d,) = operands
            return self._enc(isa.counter(parse_register_operand(d)))

        if mnem == "link_return":
            return self._enc(isa.link_return())

        if mnem == "link_call":
            (t,) = operands
            # return_offset must equal the ACTUAL remaining byte length of
            # this link_call sequence's own jmp sub-instruction (the last
            # sub-instruction, whose address r13 is set to point past) --
            # 12 for Symphony (every sub-instruction padded to a 4-byte
            # slot) but only 9/10 for Dynphony (real unpadded lengths:
            # counter=2 + add-immediate=4 + jmp-register=3, or
            # jmp-immediate=4), matching symphony/targets/symphony/
            # assembler.py's own Assembler._call_bytes
            # (`return_offset=12 if fixed_instruction_width else None`,
            # where isa.link_call's own default is 9/10 for the None case).
            # Hardcoding 12 unconditionally here (the pre-Dynphony-support
            # bug) computed a return address 2-3 bytes past the real next
            # instruction in Dynphony mode, corrupting control flow on
            # every non-leaf call as soon as link_return jumped back.
            try:
                tr = parse_register_operand(t)
                offset_val = 12 if self.fixed_width else None
                return self._enc(isa.link_call(tr, return_offset=offset_val))
            except ValueError:
                # Symbol/label target: counter + add-immediate + jmp-immediate.
                # The jmp's target is a relocation resolved at link time
                # (jump_u16 kind: the linker will need the symbol to land in
                # U16 range, or we'd need a materialized-address call form --
                # see note in symphony_ld.py about this known limitation).
                return_offset = 12 if self.fixed_width else 10
                counter_bytes = self._enc(isa.counter(Register.R13))
                add_bytes = self._enc(
                    isa.alu("add", Register.R13, Register.R13, return_offset, True))
                jmp_offset = offset + len(counter_bytes) + len(add_bytes)
                val = self._resolve_or_reloc(t, section, jmp_offset, "jump_u16")
                jmp_bytes = self._enc(isa.jump("jmp", val & 0xFFFF, True))
                return counter_bytes + add_bytes + jmp_bytes

        if mnem == "la":
            d, s = operands
            dr = parse_register_operand(d)
            # isa.constant() always emits exactly 3 sub-instructions
            # (mov-hi16, lsl, or-lo16), independent of the value -- so we
            # can encode a correctly-shaped placeholder now and record one
            # relocation covering the whole 12-byte sequence; the linker
            # rewrites it in place once the symbol's address is known
            # (see symphony_ld.py's "abs32_la" reloc handling).
            symbol, addend = parse_int_or_symbol(s), 0
            if isinstance(symbol, tuple):
                symbol, addend = symbol
            if not isinstance(symbol, str):
                raise ValueError(f"la requires a symbol operand, got {s!r}")
            self.relocs.append((section, offset, symbol, addend, "abs32_la", int(dr)))
            return self._enc(isa.constant(dr, 0))

        raise ValueError(f"unsupported Symphony GCC mnemonic: {mnem} {operands}")

    # ---- object emission -------------------------------------------

    def to_object(self):
        obj = ObjectFile(unit_name=self.unit_name, fixed_width=self.fixed_width)
        obj.text = bytes(self.sections["text"])
        obj.data = bytes(self.sections["data"])
        bss_total = self.sections["bss_size"]
        bss_offset = 0
        bss_symbol_offsets = {}
        for label, size in self.pending_bss:
            bss_symbol_offsets[label] = bss_offset
            bss_offset += size
        bss_total += bss_offset
        obj.bss_size = bss_total

        for name, (sect, off) in self.labels.items():
            obj.symbols.append(Symbol(name=name, section=sect, offset=off,
                                        global_=(name in self.globals)))
        for name, off in bss_symbol_offsets.items():
            obj.symbols.append(Symbol(name=name, section="bss", offset=off,
                                        global_=(name in self.globals)))

        defined = {s.name for s in obj.symbols}
        for section, off, sym, addend, kind, reg in self.relocs:
            obj.relocs.append(Reloc(section=section, offset=off, symbol=sym,
                                      addend=addend, kind=kind, reg=reg))
            if sym not in defined:
                obj.undefined.add(sym)
        return obj


def assemble_file(path, fixed_width=True):
    text = Path(path).read_text()
    unit_name = Path(path).stem
    asm = Assembler(unit_name, fixed_width=fixed_width)
    asm.assemble(text)
    return asm.to_object()


def main(argv):
    # GNU-as-compatible enough calling convention for GCC's own driver:
    # `as -o OUT.o IN.s` (possibly with other flags GCC passes that we
    # can safely ignore, e.g. --traditional-format). `-mdynphony` is the
    # one flag we DO act on: symphony.h's ASM_SPEC forwards GCC's own
    # -mdynphony straight through here, selecting the variable-length
    # Dynphony encoding instead of the default Symphony fixed-width one
    # (see encode_width()/_insn_size_dynphony above).
    out_path = None
    in_path = None
    fixed_width = True
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "-o":
            out_path = argv[i + 1]
            i += 2
            continue
        if a == "-mdynphony":
            fixed_width = False
            i += 1
            continue
        if a.startswith("-"):
            i += 1
            continue
        in_path = a
        i += 1
    if in_path is None or out_path is None:
        print("usage: symphony_as.py [-o OUT.o] IN.s", file=sys.stderr)
        return 1
    obj = assemble_file(in_path, fixed_width=fixed_width)
    obj.save(out_path)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
