#!/usr/bin/env python3
"""Build the stage-0 self-hosted compiler and compile one C program with it."""

import argparse
from pathlib import Path

from symphony import Target, compile_sources
from symphony.emulator import Machine, native_available, native_run
from symphony.project import (
    Project,
    ProjectFile,
    decode_control,
    make_persistent_image,
)


ROOT = Path(__file__).resolve().parents[2]
SELFHOST = ROOT / "selfhost"
STAGE0_SOURCES = (
    "src/main.c",
    "src/compiler.c",
    "src/frontend/lexer.c",
    "src/frontend/preprocessor.c",
    "src/frontend/parser.c",
    "src/frontend/sema.c",
    "src/middle/lower.c",
    "src/middle/optimize.c",
    "src/target/symphony/backend.c",
)


def build_stage0(target=None):
    sources = [
        (str(SELFHOST / name), (SELFHOST / name).read_text())
        for name in STAGE0_SOURCES
    ]
    return compile_sources(
        sources, target=target, include_dirs=[str(SELFHOST / "include")]
    )


def run_machine(machine, halt, max_steps):
    if native_available(machine.symphony):
        return native_run(machine, halt, max_steps=max_steps)
    return machine.run(halt, max_steps=max_steps)


def run_stage0(
    compiler, source, load_address=8192, persistent_size=1 << 16, symphony=None
):
    if symphony is None:
        symphony = bool(compiler.image.target.fixed_instruction_width)
    project = Project((ProjectFile("main.c", bytes(source)),))
    persistent = make_persistent_image(
        project,
        persistent_size=persistent_size,
        program_load_address=load_address,
        symphony=symphony,
    )
    machine = Machine(
        compiler.image.binary,
        persistent_size=persistent_size,
        symphony=bool(compiler.image.target.fixed_instruction_width),
    )
    machine.persistent[:] = persistent
    status = run_machine(machine, compiler.image.symbols["_halt"], 50_000_000)
    control = decode_control(machine.persistent)
    record = machine.persistent[
        control.output_address:
        control.output_address + control.output_byte_length
    ]
    if status or control.status:
        return status, machine, b"", control
    image_length = int.from_bytes(record[:4], "big")
    return status, machine, bytes(record[4:4 + image_length]), control


def main():
    parser = argparse.ArgumentParser(
        description="build the C stage-0 compiler and compile one tiny C program"
    )
    parser.add_argument("source", nargs="?", default=SELFHOST / "examples/answer.c", type=Path)
    parser.add_argument("-o", "--output", default=SELFHOST / "build/answer.bin", type=Path)
    parser.add_argument(
        "--compiler-output",
        default=SELFHOST / "build/scc-stage0.bin",
        type=Path,
    )
    parser.add_argument("--max-steps", type=int, default=50_000_000)
    parser.add_argument("--no-run", action="store_true")
    parser.add_argument(
        "--target", choices=("dynphony", "symphony"), default="symphony"
    )
    args = parser.parse_args()

    compiler = build_stage0(Target(isa=args.target + "-ext"))
    args.compiler_output.parent.mkdir(parents=True, exist_ok=True)
    args.compiler_output.write_bytes(compiler.image.binary)

    source = args.source.read_bytes()
    status, machine, binary, control = run_stage0(compiler, source)
    if status:
        raise SystemExit(f"stage-0 compiler failed with status {status}")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(binary)
    print(
        f"built {args.compiler_output} ({len(compiler.image.binary)} bytes); "
        f"wrote {args.output} ({len(binary)} bytes)"
    )

    if not args.no_run:
        program = Machine(
            binary,
            load_address=control.program_load_address,
            symphony=args.target == "symphony",
        )
        halt_offset = 12 if len(binary) == 16 else 24
        result = program.run(control.program_load_address + halt_offset)
        print(f"generated program returned {result} ({program.steps} instructions)")


if __name__ == "__main__":
    main()
