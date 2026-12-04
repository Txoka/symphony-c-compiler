"""Render a target image with symbolic branches."""

import re
from collections import defaultdict

from . import isa
from .strict import decode_text


def _assembly_names(symbols):
    names = {}
    used = {"_start", "_halt"}
    for symbol in symbols:
        if symbol in ("_start", "_halt"):
            names[symbol] = symbol
            continue
        base = re.sub(r"[^a-zA-Z0-9_]", "_", symbol)
        name = base
        suffix = 1
        while name in used or name.lower() in isa.REGISTERS_BY_NAME:
            name = f"{base}_{suffix}"
            suffix += 1
        used.add(name)
        names[symbol] = name
    return names


def render_assembly(image, text_size, control_targets, link_targets, text_start=0):
    target = image.target
    origin = 0 if target.pic else target.load_address
    names = _assembly_names(image.symbols)
    labels = defaultdict(list)
    for symbol, address in image.symbols.items():
        labels[address - origin].append(names[symbol])

    lines = [
        f"// {target.isa.capitalize()} ({'position-independent' if target.pic else f'at {origin:#x}'})",
        "// BSS requires zeroed RAM.",
        "// .text",
        "// .globl _start",
    ]
    if text_start:
        lines.append(f"    jmp {origin + text_start:#x}")
        width = target.asm_data_bits // 8
        for offset in range(4, text_start, width):
            chunk = image.binary[offset:min(text_start, offset + width)]
            lines.append(f"    U{8 * len(chunk)} 0x{chunk.hex()}")
    for offset, mnemonic, operands in decode_text(image.binary[text_start:text_size], target):
        offset += text_start
        lines.extend(f"{label}:" for label in labels.get(offset, ()))
        symbol = control_targets.get(offset)
        comment = ""
        if symbol is not None:
            label = names[symbol]
            if operands[0] in isa.REGISTERS_BY_NAME:
                comment = f"  // target: {label}"
            else:
                operands[0] = label
        if offset in link_targets:
            operands[-1] = names[link_targets[offset]]
        arguments = f" {', '.join(operands)}" if operands else ""
        lines.append(f"    {mnemonic}{arguments}{comment}")

    # Keep bytes in the same section so their existing alignment and offsets
    # survive reassembly. BSS addresses are fixed and occupy no image bytes.
    max_bytes = target.asm_data_bits // 8
    cursor = text_size
    image_size = len(image.binary)
    if cursor < image_size:
        lines.extend(("", "// Static data"))
    for offset in sorted(set(labels) | {image_size}):
        if not text_size <= offset <= image_size:
            continue
        for start in range(cursor, offset, max_bytes):
            chunk = image.binary[start:min(start + max_bytes, offset)]
            lines.append(f"    U{len(chunk) * 8} 0x{chunk.hex()}")
        cursor = offset
        lines.extend(f"{label}:" for label in labels.get(offset, ()))
    if "@bss.start" in image.symbols:
        start, end = (image.symbols[key] for key in ("@bss.start", "@bss.end"))
        lines.append(f"// BSS [{start:#x}, {end:#x})")
    for offset in sorted(labels):
        if offset > image_size:
            address = origin + offset
            lines.extend(f"// {label} = {address:#x}" for label in labels[offset])
    return "\n".join(lines) + "\n"
