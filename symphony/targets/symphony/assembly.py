"""Render a fixed-address image using stock instructions and symbolic branches."""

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


def render_assembly(image, text_size, control_targets):
    target = image.target
    names = _assembly_names(image.symbols)
    labels = defaultdict(list)
    for symbol, address in image.symbols.items():
        labels[address - target.load_address].append(names[symbol])

    lines = [
        f"// {target.isa.capitalize()} at {target.load_address:#x}",
        "// Assemble and link at this address. BSS requires zeroed RAM.",
        ".text",
        ".globl _start",
    ]
    for offset, mnemonic, operands in decode_text(image.binary[:text_size], target):
        lines.extend(f"{label}:" for label in labels.get(offset, ()))
        symbol = control_targets.get(offset)
        comment = ""
        if symbol is not None:
            label = names[symbol]
            if operands[0] in isa.REGISTERS_BY_NAME:
                comment = f"  // target: {label}"
            else:
                operands[0] = label
        arguments = f" {', '.join(operands)}" if operands else ""
        lines.append(f"    {mnemonic}{arguments}{comment}")

    # Keep bytes in the same section so their existing alignment and offsets
    # survive reassembly. BSS addresses are fixed and occupy no image bytes.
    cursor = text_size
    image_size = len(image.binary)
    if cursor < image_size:
        lines.extend(("", "// Static data"))
    for offset in sorted(set(labels) | {image_size}):
        if not text_size <= offset <= image_size:
            continue
        while cursor < offset:
            chunk = image.binary[cursor:min(cursor + 16, offset)]
            lines.append("    .byte " + ", ".join(f"{byte:#04x}" for byte in chunk))
            cursor += len(chunk)
        lines.extend(f"{label}:" for label in labels.get(offset, ()))
    if "@bss.start" in image.symbols:
        start, end = (image.symbols[key] for key in ("@bss.start", "@bss.end"))
        lines.append(f"// BSS [{start:#x}, {end:#x})")
    for offset in sorted(labels):
        if offset > image_size:
            address = target.load_address + offset
            lines.extend(f"// {label} = {address:#x}" for label in labels[offset])
    return "\n".join(lines) + "\n"
