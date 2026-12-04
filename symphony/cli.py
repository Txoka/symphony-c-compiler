"""Command-line interface; writes machine code or assembly and optional IR/symbol map."""

import argparse
import json
import sys
import time
from pathlib import Path
from .compiler import compile_sources
from .targets.symphony import Target
from .targets.symphony.config import MAX_ASM_DATA_BITS, ISAS, ISA_ALIASES, LOWERINGS, MEMORY_SAFETY_MODES
from .middle.model import CompileError
from .emulator import Machine, native_available, native_run, signed


def number(s):
    return int(s, 0)


def main(argv=None, *, default_target="symphony", prog="scc"):
    p = argparse.ArgumentParser(
        prog=prog,
        description="Compile a C subset to a Symphony or Dynphony machine code or assembly",
    )
    p.add_argument("source", type=Path, nargs="+", help="one or more C source files")
    p.add_argument("-o", "--output", type=Path, help="output path (default: a.bin or a.asm)")
    p.add_argument(
        "-l", "--lowering", choices=LOWERINGS, default="bin",
        help="emit assembly or a flat binary",
    )
    p.add_argument(
        "-I", dest="include_dirs", action="append", type=Path, default=[],
        help="add a header search directory",
    )
    p.add_argument(
        "-D", dest="defines", action="append", default=[], metavar="NAME[=VALUE]",
        help="define a preprocessor macro",
    )
    p.add_argument(
        "--asm-data-bits", type=number, default=MAX_ASM_DATA_BITS,
        help=f"maximum width of packed assembly data directives in bits (default: {MAX_ASM_DATA_BITS})",
    )
    p.add_argument("--pic", action="store_true")
    p.add_argument(
        "--memory-safety", choices=MEMORY_SAFETY_MODES, default="off",
        help="collision checks: off (default), partial, or full (alias: on)",
    )
    p.add_argument(
        "--bss",
        choices=("auto", "never", "assume-zeroed"),
        help="place zero static storage in BSS automatically, never, or assume RAM is zeroed",
    )
    p.add_argument(
        "-t", "--target", choices=(*ISAS, *ISA_ALIASES), default=default_target
    )
    p.add_argument("--load-address", type=number, default=0)
    p.add_argument("--ram-size", type=number, default=16 * 1024 * 1024)
    p.add_argument("--persistent-size", type=number, default=0)
    p.add_argument(
        "--persistent-load", type=Path,
        help="initialize persistent memory from this raw image",
    )
    p.add_argument(
        "--persistent-save", type=Path,
        help="save persistent memory after emulation",
    )
    p.add_argument("--emit-ir", type=Path)
    p.add_argument("--map", type=Path)
    p.add_argument(
        "--run", action="store_true", help="run the binary in the reference emulator"
    )
    p.add_argument(
        "--run-address", type=number, help="relocate a PIC image for emulator execution"
    )
    p.add_argument(
        "--max-steps",
        type=int,
        default=1_000_000_000,
        help="maximum emulator instructions before reporting a limit (default: 1,000,000,000)",
    )
    p.add_argument(
        "--hz-meter",
        action="store_true",
        help="show live emulator throughput in instructions per second",
    )
    p.add_argument(
        "--engine",
        choices=("auto", "native", "python"),
        default="auto",
        help="emulator engine (default: native when installed, otherwise python)",
    )
    p.add_argument("--opt", action="append", default=[], metavar="NAME=VALUE",
                   help="override a boolean or numeric optimization registry setting (repeatable)")
    args = p.parse_args(argv)
    try:
        settings = {}
        for argument in args.opt:
            name, separator, value = argument.partition("=")
            if not separator:
                raise ValueError("--opt requires NAME=VALUE")
            settings[name] = value
        target = Target(
            ram_size=args.ram_size,
            persistent_size=args.persistent_size,
            load_address=args.load_address,
            pic=args.pic,
            bss_mode=args.bss,
            isa=args.target,
            lowering=args.lowering,
            asm_data_bits=args.asm_data_bits,
            memory_safety="partial" if args.memory_safety == "partial" else args.memory_safety != "off",
        )
        target.validate()
        sources = [(str(path), path.read_text()) for path in args.source]
        result = compile_sources(
            sources,
            target,
            include_dirs=args.include_dirs,
            defines=args.defines,
            optimizations=settings,
        )
        if (
            args.run_address is not None
            and not args.pic
            and args.run_address != args.load_address
        ):
            raise CompileError(
                "--run-address may differ from --load-address only with --pic"
            )
        assembly = result.image.assembly
        if assembly is not None:
            output = args.output or Path("a.asm")
            output.write_text(assembly, encoding="utf-8")
            message = f"Wrote assembly to {output}"
        else:
            output = args.output or Path("a.bin")
            output.write_bytes(result.image.binary)
            message = f"Wrote {len(result.image.binary)} bytes to {output}"
        if args.emit_ir:
            args.emit_ir.write_text(result.ir.dump())
        if args.map:
            args.map.write_text(json.dumps(result.image.metadata(), indent=2) + "\n")
        print(message)
        if args.run:
            address = (
                args.run_address if args.run_address is not None else args.load_address
            )
            m = Machine(
                result.image.binary,
                args.ram_size,
                address,
                persistent_size=args.persistent_size,
                symphony=bool(target.fixed_instruction_width),
            )
            if args.persistent_load:
                persistent = args.persistent_load.read_bytes()
                if len(persistent) != args.persistent_size:
                    raise CompileError(
                        "persistent input size must equal --persistent-size"
                    )
                m.persistent[:] = persistent
            halt_offset = result.image.symbols.get("_halt")
            halt = (
                halt_offset + (address if args.pic else 0)
                if halt_offset is not None
                else None
            )
            native_is_available = native_available(bool(target.fixed_instruction_width))
            if args.engine == "native" and not native_is_available:
                raise CompileError(
                    "native emulator is unavailable; run 'make native' or use "
                    "--engine python"
                )
            engine = (
                "native"
                if args.engine == "native"
                or (args.engine == "auto" and native_is_available)
                else "python"
            )
            started = time.perf_counter()
            meter_width = 0
            meter_steps = -1
            meter_last_steps = 0
            meter_last_time = started
            meter_hz = None

            def show_meter(machine):
                nonlocal meter_steps, meter_width, meter_last_steps, meter_last_time, meter_hz
                if machine.steps == meter_steps:
                    return
                meter_steps = machine.steps
                now = time.perf_counter()
                elapsed = now - meter_last_time
                instantaneous_hz = (
                    (machine.steps - meter_last_steps) / elapsed if elapsed else 0
                )
                # Smooth per-interval throughput rather than reporting a
                # lifetime average, which hides a change in emulator speed.
                meter_hz = (
                    instantaneous_hz
                    if meter_hz is None
                    else meter_hz * 0.99 + instantaneous_hz * 0.01
                )
                meter_last_steps = machine.steps
                meter_last_time = now
                message = (
                    f"Emulating: {machine.steps:,} instructions; "
                    f"{meter_hz:,.0f} Hz; PC={machine.pc:#x}"
                )
                print(
                    "\r" + message.ljust(meter_width),
                    end="",
                    flush=True,
                )
                meter_width = max(meter_width, len(message))

            try:
                runner = native_run if engine == "native" else m.run
                if engine == "native":
                    value = runner(
                        m,
                        halt,
                        args.max_steps,
                        progress=show_meter if args.hz_meter else None,
                    )
                else:
                    value = runner(
                        halt,
                        args.max_steps,
                        progress=show_meter if args.hz_meter else None,
                    )
            finally:
                if args.hz_meter:
                    show_meter(m)
                    print(flush=True)
                if args.persistent_save:
                    args.persistent_save.write_bytes(m.persistent)
            stack_trap = result.image.symbols.get("_stack_overflow")
            if stack_trap is not None and m.pc == stack_trap + (address if args.pic else 0):
                raise RuntimeError(f"stack overflow at {m.pc:#x}")
            outcome = "main returned" if m.pc == halt else "execution stopped"
            print(
                f"{outcome} {signed(value)} (r1=0x{value:08x}); "
                f"{m.steps} instructions; {engine} engine"
            )
        elif args.persistent_load or args.persistent_save:
            raise CompileError("persistent load/save options require --run")
        return 0
    except (CompileError, OSError, RuntimeError, ValueError) as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 1


def scc(argv=None):
    return main(argv, default_target="symphony", prog="scc")


def dcc(argv=None):
    return main(argv, default_target="comphony-ext", prog="dcc")


if __name__ == "__main__":
    raise SystemExit(scc())
