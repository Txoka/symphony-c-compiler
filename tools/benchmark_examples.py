#!/usr/bin/env python3
"""Regenerate docs/example-benchmarks.md for this checkout and real GCC.

Requires SYMPHONY_GCC_PREFIX to name the stage-1 GCC build described in
gcc-backend/symphony-gcc/README.md.  Results are same-ISA emulator instruction
steps and host compilation wall time, measured separately.
"""

import argparse
from dataclasses import asdict
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from time import perf_counter_ns

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT)]

from symphony import Target, compile_source
from symphony.benchmark_cases import (
    CASES,
    CONTINUOUS_CASES,
    FRAME_SAMPLE_COUNT,
    FRAME_WARMUP_COUNT,
    validate_cases as validate_case_inventory,
)
from symphony.emulator import Machine, native_available, native_run
from symphony.emulator import native as native_module
from symphony.project import decode_control, make_persistent_image, project_from_directory
from selfhost.tools.bootstrap import STAGE0_SOURCES, build_stage0
from selfhost.tools.build_stages import compile_stage
from tools.benchmark_history import (
    SCHEMA_VERSION,
    compare_artifacts,
    deterministic_json,
    digest_bytes,
    digest_values,
    git_provenance,
    read_artifact,
    write_artifact,
)


# Use one fixed Unix-epoch timestamp so every compiler sees the same seed and
# repeated benchmark invocations remain reproducible. Elapsed target time then
# advances at an exact 1 GHz one-instruction-per-cycle clock.
FRAME_CLOCK_ORIGIN_NS = 1_704_067_200_000_000_000
FRAME_CLOCK_FREQUENCY_HZ = 1_000_000_000


def load_toolchain():
    """Load GCC-only benchmark support when the benchmark command needs it."""
    sys.path.insert(0, str(ROOT / "gcc-backend" / "symphony-gcc" / "tests"))
    from toolchain import Toolchain, ToolchainNotBuilt
    return Toolchain, ToolchainNotBuilt


def validate_cases():
    validate_case_inventory(ROOT / "examples")


def _run(machine, halt, max_steps):
    if native_available(True):
        return native_run(machine, halt, max_steps)
    return machine.run(halt, max_steps=max_steps)


class FrameSample:
    """Stop after an exact number of post-warm-up framebuffer presents."""

    def __init__(self, warmup=FRAME_WARMUP_COUNT, count=FRAME_SAMPLE_COUNT):
        if warmup < 0:
            raise ValueError("frame warmup must not be negative")
        if count <= 0:
            raise ValueError("frame sample count must be positive")
        self.warmup = warmup
        self.count = count
        self.framebuffer = None
        self.frames = 0
        self.start_step = None
        self.instructions = None

    def __call__(self, setting, value, step):
        if setting != 1:
            return False
        # The first framebuffer selection establishes the display baseline;
        # later selections/re-submissions publish completed frames. This is
        # deliberately independent of screen-mode configuration order.
        if self.framebuffer is None:
            self.framebuffer = value
            if self.warmup == 0:
                self.start_step = step
            return False
        self.framebuffer = value
        self.frames += 1
        if self.frames == self.warmup:
            self.start_step = step
        elif self.frames == self.warmup + self.count:
            self.instructions = step - self.start_step
            return True
        return False


def run_frame_sample(machine, halt, max_steps):
    if not native_available(True):
        raise RuntimeError("frame sampling requires the native emulator")
    sample = FrameSample()
    machine.screen_update_callback = sample
    try:
        native_run(machine, halt, max_steps)
    except RuntimeError as exc:
        if "execution limit exceeded" not in str(exc):
            raise
    finally:
        machine.screen_update_callback = None
    if sample.instructions is None:
        required = FRAME_WARMUP_COUNT + FRAME_SAMPLE_COUNT
        raise RuntimeError(
            f"frame sample incomplete: observed {sample.frames} of {required} "
            f"presentations within {max_steps:,} instructions"
        )
    return sample.instructions


def configure_frame_clock(machine):
    machine.live_time = False
    machine.time_value = FRAME_CLOCK_ORIGIN_NS
    machine.time_per_step_ns = 0
    machine.time_frequency_hz = FRAME_CLOCK_FREQUENCY_HZ


def run_current(source, inputs, max_steps, continuous=False, *, filename="<input>"):
    # Compare program execution, not dyncc's optional standalone BSS clearing
    # loop.  GCC's raw-image linker likewise leaves .bss zero-filled by the
    # loader/emulator, so assume-zeroed is the equivalent dyncc configuration.
    started = perf_counter_ns()
    result = compile_source(
        source,
        filename=str(filename),
        target=Target(
            isa="symphony", ram_size=1 << 24, bss_mode="assume-zeroed"
        ),
    )
    compile_ns = perf_counter_ns() - started
    machine = Machine(result.image.binary, ram_size=1 << 24, inputs=inputs, symphony=True)
    halt = result.image.symbols.get("_halt", 0xffffffff)
    if continuous:
        configure_frame_clock(machine)
        instructions = run_frame_sample(machine, halt, max_steps)
        return_value = None
    else:
        return_value = _run(machine, halt, max_steps)
        instructions = machine.steps
    return dict(example_measurement(machine, result.image.symbols, len(result.image.binary),
                                    instructions, return_value, continuous), compile_ns=compile_ns)


def run_gcc(toolchain, source, name, inputs, optimize, max_steps, tmp, continuous=False,
            *, include_dir=None):
    include_flags = (f"-I{include_dir}",) if include_dir is not None else ()
    started = perf_counter_ns()
    objects = [toolchain.compile_and_assemble(
        source, tmp, name=name, optimize=optimize,
        extra_flags=(*include_flags, "-include", str(ROOT / "tools" / "benchmark_printf.h")),
    )]
    objects += toolchain.full_runtime_objects(tmp, optimize=optimize)
    image, symbols, entry = toolchain.link(objects, entry_symbol="main")
    compile_ns = perf_counter_ns() - started
    load_size = toolchain.last_load_size
    # Toolchain.run_image intentionally has no input argument because its test
    # cases mostly use pure programs; benchmarks need the emulator protocol.
    machine = Machine(image, inputs=inputs, symphony=True)
    machine.pc = entry
    # Match the GCC toolchain's ABI test harness: its heap runtime assumes
    # the normal 16 MiB target RAM layout rather than dyncc's 1 MiB default.
    machine.regs[14] = 0x800000
    machine.regs[13] = 0xfffff0
    if continuous:
        configure_frame_clock(machine)
        instructions = run_frame_sample(machine, 0xfffff0, max_steps)
        return_value = None
    else:
        return_value = _run(machine, 0xfffff0, max_steps)
        instructions = machine.steps
    # The GCC linker materializes virtual .bss as trailing zero bytes so the
    # emulator reserves its addresses.  Those bytes are not part of a load
    # image and dyncc's assume-zeroed mode does not serialize them either.
    return dict(example_measurement(machine, symbols, load_size, instructions, return_value, continuous),
                compile_ns=compile_ns)


def example_measurement(machine, symbols, size, instructions, return_value, continuous):
    measurement = {
        "status": "ok",
        "image_bytes": size,
        "instructions": instructions,
        "return_value": return_value,
        "observable_output_sha256": digest_values(machine.outputs),
    }
    text_address = symbols.get("__dyn_printf_framebuffer")
    if text_address is not None:
        text = machine.memory[text_address:text_address + 96 * 40]
        if any(text):
            measurement["text_screen_sha256"] = digest_bytes(text)
    if continuous:
        measurement["frame_measurement"] = {
            "warmup_frames": FRAME_WARMUP_COUNT,
            "sample_frames": FRAME_SAMPLE_COUNT,
            "first_measured_frame": FRAME_WARMUP_COUNT + 1,
            "last_measured_frame": FRAME_WARMUP_COUNT + FRAME_SAMPLE_COUNT,
            "instructions_per_frame": {
                "numerator": instructions, "denominator": FRAME_SAMPLE_COUNT,
            },
        }
    return measurement


def cell(value):
    return "—" if value is None else f"{value:,}"


def compile_cell(measurement):
    elapsed = measurement.get("compile_ns")
    return "—" if elapsed is None else f"{elapsed / 1e9:.3f}"


def fps_cell(instructions):
    if instructions is None:
        return "—"
    return f"{FRAME_CLOCK_FREQUENCY_HZ * FRAME_SAMPLE_COUNT / instructions:,.3f}"


def concise_error(exc):
    """Keep generated benchmark reports stable and readable."""
    lines = [line.strip() for line in str(exc).splitlines() if line.strip()]
    for line in lines:
        for marker in ("internal compiler error:", "relocation to '"):
            if marker in line:
                message = line[line.index(marker):]
                break
        else:
            continue
        break
    else:
        message = lines[0] if lines else str(exc)
    # Match absolute paths at token boundaries and after path-valued GCC flags.
    # Relative expressions such as x/y and N/A are meaningful diagnostics.
    message = re.sub(
        r"(?:(?<![\w/:])|(?<=-B)|(?<=-I)|(?<=-L)|(?<=-isystem)|(?<=-iquote))/(?:[^\s,:']+)",
        "<path>", message,
    )
    return f"{type(exc).__name__}: {message}"


def example_source_digest(path):
    """Fingerprint the example and its repository-local literal includes."""
    root = (ROOT / "examples").resolve()
    pending = [path.resolve()]
    files = {}
    while pending:
        source = pending.pop()
        relative = source.relative_to(root).as_posix()
        if relative in files:
            continue
        data = source.read_bytes()
        files[relative] = digest_bytes(data)
        # Match local includes even in inactive branches so compiler-specific
        # preprocessing cannot hide a change to an example's sources.
        joined = data.replace(b"\\\r\n", b"").replace(b"\\\n", b"")
        for include in re.findall(rb'^\s*#\s*include\s*["<]([^">]+)[">]', joined, re.M):
            dependency = (source.parent / os.fsdecode(include)).resolve()
            if dependency.is_relative_to(root) and dependency.is_file():
                pending.append(dependency)
    return digest_bytes(deterministic_json(files).encode())


def selfhost_project_image():
    """Pack the one compiler project consumed by every stage-0 variant."""
    project = project_from_directory(
        ROOT / "selfhost", exclude=("build", "examples", "tests")
    )
    return make_persistent_image(
        project,
        persistent_size=1 << 24,
        program_load_address=0,
        symphony=True,
    )


def run_selfhost_benchmark(persistent, max_steps):
    """Measure Python-generated stage 0 compiling the complete C compiler."""
    target = Target(isa="symphony-ext", ram_size=1 << 24, bss_mode="assume-zeroed")
    started = perf_counter_ns()
    stage0 = build_stage0(target)
    compile_ns = perf_counter_ns() - started
    stage1, steps = compile_stage(
        stage0.image.binary, persistent, 0, max_steps, True
    )
    return {
        "status": "ok",
        "target": asdict(target),
        "compiler_bytes": len(stage0.image.binary),
        "compile_ns": compile_ns,
        "output_bytes": len(stage1),
        "output_sha256": digest_bytes(stage1),
        "instructions": steps,
    }


def run_gcc_selfhost(toolchain, persistent, optimize, max_steps, tmp):
    """Build the complete C compiler with GCC and run the same workload."""
    include_flag = f"-I{ROOT / 'selfhost' / 'include'}"
    started = perf_counter_ns()
    objects = []
    for index, relative in enumerate(STAGE0_SOURCES):
        path = ROOT / "selfhost" / relative
        objects.append(toolchain.compile_and_assemble(
            path.read_text(),
            tmp,
            name=f"selfhost_{optimize[1:]}_{index}_{path.stem}",
            optimize=optimize,
            extra_flags=(include_flag,),
        ))
    objects += toolchain.full_runtime_objects(
        tmp, optimize=optimize, include_jump=True
    )
    image, _symbols, entry = toolchain.link(objects, entry_symbol="main")
    compile_ns = perf_counter_ns() - started
    # The linker may prepend far-call trampolines. They are real load-image
    # text and must be counted; only the trailing virtual BSS is excluded.
    load_size = toolchain.last_load_size
    machine = Machine(
        image,
        persistent_size=len(persistent),
        symphony=True,
    )
    machine.persistent[:] = persistent
    machine.pc = entry
    # The compiler's AST/IR arenas need more than the lower half of the
    # 16 MiB RAM image. Grow the stack down from the top so the full gap
    # above the linked image is available to malloc.
    machine.regs[14] = 0xfffff0
    machine.regs[13] = 0xfffff0
    _run(machine, 0xfffff0, max_steps)
    control = decode_control(machine.persistent)
    if control.status:
        raise RuntimeError(f"compiler failed: status={control.status}")
    record = machine.persistent[control.output_address:]
    output_size = int.from_bytes(record[:4], "big")
    if output_size > control.output_byte_length - 4:
        raise RuntimeError("compiler produced a truncated executable record")
    return {
        "status": "ok",
        "compiler_bytes": load_size,
        "compile_ns": compile_ns,
        "output_bytes": output_size,
        "output_sha256": digest_bytes(record[4:4 + output_size]),
        "instructions": machine.steps,
    }


def failure_record(exc):
    """Use stable error text rather than temporary paths from raw exceptions."""
    return {"status": "failed", "error": concise_error(exc)}


def scc_configuration():
    target = Target(isa="symphony", ram_size=1 << 24, bss_mode="assume-zeroed")
    return {
        "id": "scc",
        "compiler": "scc",
        "target": asdict(target),
        "optimization_toggles": {},
    }


def gcc_configuration(optimize):
    return {
        "id": f"gcc-{optimize[1:].lower()}",
        "compiler": "gcc",
        "optimization_level": optimize,
        "example_printf_abi": "fixed-arity-0-3",
        "target": asdict(Target(isa="symphony", ram_size=1 << 24, bss_mode="assume-zeroed")),
        "bss_accounting": "loadable-text-and-data-only",
    }


def gcc_identity(toolchain):
    if toolchain is None:
        return {"status": "unavailable"}
    try:
        version = subprocess.run(
            [str(toolchain.xgcc), "--version"], text=True, capture_output=True,
            check=False,
        ).stdout.splitlines()
        cc1_name = subprocess.run(
            [str(toolchain.xgcc), "-print-prog-name=cc1"], text=True,
            capture_output=True, check=False,
        ).stdout.strip()
        cc1 = Path(cc1_name) if cc1_name else toolchain.gcc_dir / "cc1"
        if not cc1.is_absolute():
            cc1 = toolchain.gcc_dir / cc1
        xgcc_digest = digest_bytes(toolchain.xgcc.read_bytes())
        cc1_digest = digest_bytes(cc1.read_bytes())
        libgcc_digest = digest_bytes(toolchain.libgcc.read_bytes())
    except OSError:
        return {"status": "unavailable"}
    source = toolchain.prefix.parent / "gcc-src"
    commit = "unknown"
    source_diff_sha256 = None
    source_dirty = None
    # The build script puts a GCC checkout here.  Do not mistake an unrelated
    # parent repository for GCC provenance when callers use a custom prefix.
    if (source / "gcc" / "BASE-VER").is_file():
        try:
            probe = subprocess.run(
                ["git", "rev-parse", "--show-toplevel"], cwd=source, text=True,
                capture_output=True, check=False,
            )
            if probe.returncode == 0 and Path(probe.stdout.strip()).resolve() == source.resolve():
                revision = subprocess.run(
                    ["git", "rev-parse", "HEAD"], cwd=source, text=True,
                    capture_output=True, check=False,
                )
                if revision.returncode == 0:
                    commit = revision.stdout.strip()
                    source_diff = subprocess.run(
                        ["git", "diff", "--binary", "HEAD"], cwd=source,
                        capture_output=True, check=False,
                    )
                    if source_diff.returncode == 0:
                        source_diff_sha256 = digest_bytes(source_diff.stdout)
                        source_dirty = bool(source_diff.stdout)
        except OSError:
            pass
    return {
        "version": version[0] if version else "unavailable",
        "commit": commit,
        "source_dirty": source_dirty,
        "source_diff_sha256": source_diff_sha256,
        "xgcc_sha256": xgcc_digest,
        "cc1_sha256": cc1_digest,
        "libgcc_sha256": libgcc_digest,
        "toolchain_identity_sha256": digest_bytes(
            (xgcc_digest + cc1_digest + libgcc_digest).encode()
        ),
    }


def unavailable_toolchain(error):
    raise error


def native_identity():
    """Identify the native execution engine without recording its host path."""
    extension = getattr(native_module, "_native", None)
    filename = getattr(extension, "__file__", None)
    if not filename:
        return {"implementation": "symphony.emulator.native", "available": False}
    return {
        "implementation": "symphony.emulator.native",
        "available": True,
        "build_sha256": digest_bytes(Path(filename).read_bytes()),
    }


def root_relative(path):
    """Return a generated path relative to this checkout, if it is inside it."""
    try:
        return Path(path).resolve().relative_to(ROOT.resolve())
    except ValueError:
        return None


def artifact_display_path(path):
    """Show a stable artifact name in Markdown without leaking host paths."""
    relative = root_relative(path)
    return relative.as_posix() if relative is not None else Path(path).name


def frame_measurement_description():
    """One authoritative description for the report and persisted protocol."""
    first = FRAME_WARMUP_COUNT + 1
    last = FRAME_WARMUP_COUNT + FRAME_SAMPLE_COUNT
    return (
        f"The first {FRAME_WARMUP_COUNT} completed frames are warm-up; "
        f"measurement starts with frame {first}, stops exactly at frame {last}, "
        f"and records the integer instruction total across those "
        f"{FRAME_SAMPLE_COUNT} frame intervals."
    )


def gcc_build_command(prefix):
    """Build the cache layout that contains the selected toolchain prefix."""
    prefix = Path(prefix).resolve()
    if prefix.name != "build-stage1":
        raise ValueError(
            "--build-gcc requires a toolchain prefix ending in build-stage1; "
            "build a custom layout separately and pass its prefix without --build-gcc"
        )
    return [str(ROOT / "tools" / "build_symphony_gcc.sh"), "--cache", str(prefix.parent)]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "docs" / "example-benchmarks.md")
    parser.add_argument(
        "--artifact", type=Path, default=ROOT / "benchmarks" / "history" / "latest.json",
        help="versioned JSON result artifact (archive this file per commit in CI)",
    )
    parser.add_argument(
        "--compare", nargs=2, type=Path, metavar=("BEFORE", "AFTER"),
        help="compare two JSON artifacts and write the deterministic delta JSON to stdout",
    )
    parser.add_argument("--max-steps", type=int, default=20_000_000_000)
    parser.add_argument("--frame-max-steps", type=int, default=5_000_000_000)
    parser.add_argument("--prefix", default=os.environ.get("SYMPHONY_GCC_PREFIX"))
    parser.add_argument(
        "--build-gcc", action="store_true",
        help="build GCC in the selected cache (prefix must end in build-stage1)",
    )
    parser.add_argument(
        "--allow-unavailable-gcc", action="store_true",
        help="write failure records for missing GCC instead of stopping",
    )
    args = parser.parse_args()
    if args.compare:
        print(__import__("json").dumps(
            compare_artifacts(read_artifact(args.compare[0]), read_artifact(args.compare[1])),
            indent=2, sort_keys=True,
        ))
        return
    Toolchain, ToolchainNotBuilt = load_toolchain()
    validate_cases()
    default_prefix = ROOT / ".cache" / "symphony-gcc" / "build-stage1"
    args.prefix = args.prefix or default_prefix
    toolchain_error = None
    try:
        toolchain = Toolchain(args.prefix)
    except ToolchainNotBuilt as exc:
        if not args.build_gcc and not args.allow_unavailable_gcc:
            parser.error("GCC toolchain missing; rerun with --build-gcc or run tools/build_symphony_gcc.sh")
        if not args.build_gcc:
            # Continue so SCC results and every unavailable GCC configuration
            # are persisted as a comparable failure record.
            toolchain = None
            toolchain_error = exc
        else:
            try:
                command = gcc_build_command(args.prefix)
            except ValueError as build_error:
                parser.error(str(build_error))
            subprocess.run(command, check=True)
            try:
                toolchain = Toolchain(args.prefix)
            except ToolchainNotBuilt as build_error:
                parser.error(f"GCC toolchain is still missing after build: {build_error}")
    rows, notes = [], []
    with tempfile.TemporaryDirectory(prefix="symphony-example-bench-") as raw_tmp:
        tmp = Path(raw_tmp)
        for name, inputs in sorted(CASES.items()):
            path = ROOT / "examples" / name
            if not path.is_file():
                raise RuntimeError(f"benchmark source is missing: {path}")
            source = path.read_text()
            continuous = name in CONTINUOUS_CASES
            step_limit = args.frame_max_steps if continuous else args.max_steps
            measurements = []
            for label, configuration, runner in (
                ("SCC", "scc", lambda: run_current(source, inputs, step_limit, continuous, filename=path)),
                ("GCC -Os", "gcc-os", lambda: unavailable_toolchain(toolchain_error) if toolchain is None else run_gcc(toolchain, source, name.replace("/", "_")[:-2] + "_os", inputs, "-Os", step_limit, tmp, continuous, include_dir=path.parent)),
                ("GCC -O2", "gcc-o2", lambda: unavailable_toolchain(toolchain_error) if toolchain is None else run_gcc(toolchain, source, name.replace("/", "_")[:-2] + "_o2", inputs, "-O2", step_limit, tmp, continuous, include_dir=path.parent)),
            ):
                try:
                    measurement = runner()
                except Exception as exc:  # report, never silently compare a failed build
                    measurement = failure_record(exc)
                    notes.append(f"- `{path.name}` {label}: `{measurement['error']}`")
                measurement["configuration"] = configuration
                measurements.append(measurement)
            rows.append({"name": name, "inputs": list(inputs), "continuous": continuous,
                         "source_sha256": example_source_digest(path), "measurements": measurements})

        persistent = selfhost_project_image()
        selfhost_rows = []
        for label, configuration, runner in (
            ("SCC", "scc", lambda: run_selfhost_benchmark(persistent, args.max_steps)),
            ("GCC -O0", "gcc-o0", lambda: unavailable_toolchain(toolchain_error) if toolchain is None else run_gcc_selfhost(toolchain, persistent, "-O0", args.max_steps, tmp)),
            ("GCC -Os", "gcc-os", lambda: unavailable_toolchain(toolchain_error) if toolchain is None else run_gcc_selfhost(toolchain, persistent, "-Os", args.max_steps, tmp)),
            ("GCC -O2", "gcc-o2", lambda: unavailable_toolchain(toolchain_error) if toolchain is None else run_gcc_selfhost(toolchain, persistent, "-O2", args.max_steps, tmp)),
        ):
            try:
                measurement = runner()
            except Exception as exc:
                measurement = failure_record(exc)
                notes.append(f"- self-host compiler {label}: `{measurement['error']}`")
            measurement["configuration"] = configuration
            selfhost_rows.append(measurement)

    ignored_paths = []
    for generated in (args.artifact, args.output):
        relative = root_relative(generated)
        if relative is not None:
            ignored_paths.append(relative)
    artifact = {
        "schema_version": SCHEMA_VERSION,
        "repository": git_provenance(ROOT, ignored_paths),
        "compiler_configurations": [scc_configuration(), gcc_configuration("-O0"),
                                    gcc_configuration("-Os"), gcc_configuration("-O2")],
        "emulator": native_identity(),
        "gcc": gcc_identity(toolchain),
        "examples": rows,
        "selfhost": {"project_sha256": digest_bytes(persistent), "measurements": selfhost_rows},
    }
    write_artifact(args.artifact, artifact)
    # Markdown is intentionally rendered from the serialized artifact, not
    # from a parallel in-memory result representation.
    artifact = read_artifact(args.artifact)
    rows = artifact["examples"]
    selfhost_rows = artifact["selfhost"]["measurements"]
    artifact_display = artifact_display_path(args.artifact)
    bounded_rows = [row for row in rows if not row["continuous"]]
    frame_rows = [row for row in rows if row["continuous"]]
    lines = [
        "# Example compiler benchmarks",
        "",
        f"Generated from `{artifact_display}` by `tools/benchmark_examples.py`. Sizes are serialized Symphony load-image bytes; GCC sizes include extracted libgcc members and linker-generated trampolines. Static zero storage is treated as loader-zeroed BSS (`--bss=assume-zeroed` for SCC), so startup clearing is excluded from both size and runtime. GCC uses the real same-ISA Symphony GCC toolchain at `SYMPHONY_GCC_PREFIX`.",
        "",
        "## Bounded examples",
        "",
        "Compile seconds measure host wall time through linking. Compare timings on the same host under similar load.",
        "",
        "These programs terminate. Their instruction columns count execution from entry through termination using the documented deterministic inputs.",
        "",
        "| Example | Inputs | SCC bytes | SCC instructions | SCC compile s | GCC -Os bytes | GCC -Os instructions | GCC -Os compile s | GCC -O2 bytes | GCC -O2 instructions | GCC -O2 compile s |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in bounded_rows:
        scc, os_, o2 = row["measurements"]
        lines.append(f"| `{row['name']}` | `{row['inputs']}` | {cell(scc.get('image_bytes'))} | {cell(scc.get('instructions'))} | {compile_cell(scc)} | {cell(os_.get('image_bytes'))} | {cell(os_.get('instructions'))} | {compile_cell(os_)} | {cell(o2.get('image_bytes'))} | {cell(o2.get('instructions'))} | {compile_cell(o2)} |")
    lines += [
        "",
        "## Unbounded frame benchmarks",
        "",
        f"These programs do not terminate, so their instruction columns use completed frames rather than entry-to-exit execution. The first `screen(1, framebuffer_address)` selection establishes the display baseline. Every later `screen(1, ...)` selection or explicit re-submission publishes a completed frame, independently of when or whether `screen(0, 3)` configures graphics mode. {frame_measurement_description()} Each FPS column is derived from that unrounded total using the documented 1 GHz clock.",
        "",
        f"For reproducibility, frame runs use the fixed Unix timestamp `2024-01-01T00:00:00Z` (`{FRAME_CLOCK_ORIGIN_NS:,}` nanoseconds since `1970-01-01T00:00:00Z`) for every compiler run. Elapsed time then advances at 1 GHz under a one-instruction-per-cycle model. The native emulator is required so multi-billion-instruction samples remain practical.",
        "",
        f"New unbounded examples must expose one measurable framebuffer presentation per completed frame. Double buffering should publish the newly completed back buffer, naturally alternating the framebuffer address. A different frame system is also valid, including a single-buffer renderer, but it must explicitly re-submit or change the framebuffer selection once—and only once—after every completed frame. The first framebuffer selection is setup; cursor/configuration updates and all screen settings other than `1` are not frame boundaries. A workload that does not reach frame {FRAME_WARMUP_COUNT + FRAME_SAMPLE_COUNT} within the frame instruction budget is reported as a failed measurement.",
        "",
        f"| Example | Inputs | SCC bytes | SCC instructions / {FRAME_SAMPLE_COUNT} frames | SCC FPS @ 1 GHz | SCC compile s | GCC -Os bytes | GCC -Os instructions / {FRAME_SAMPLE_COUNT} frames | GCC -Os FPS @ 1 GHz | GCC -Os compile s | GCC -O2 bytes | GCC -O2 instructions / {FRAME_SAMPLE_COUNT} frames | GCC -O2 FPS @ 1 GHz | GCC -O2 compile s |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in frame_rows:
        scc, os_, o2 = row["measurements"]
        lines.append(f"| `{row['name']}` | `{row['inputs']}` | {cell(scc.get('image_bytes'))} | {cell(scc.get('instructions'))} | {fps_cell(scc.get('instructions'))} | {compile_cell(scc)} | {cell(os_.get('image_bytes'))} | {cell(os_.get('instructions'))} | {fps_cell(os_.get('instructions'))} | {compile_cell(os_)} | {cell(o2.get('image_bytes'))} | {cell(o2.get('instructions'))} | {fps_cell(o2.get('instructions'))} | {compile_cell(o2)} |")
    lines += [
        "",
        "## Self-host compiler benchmark",
        "",
        "Each row builds the complete self-hosted C compiler with that compiler, then runs it on the same packed compiler project to produce stage 1. Runtime is native-emulator target instruction steps, not host wall-clock time or a hardware cycle estimate. GCC sizes exclude zero-filled BSS, as in the example table.",
        "",
        "| Compiler build | Compiler bytes | Compiled output bytes | Compilation instructions | Stage 0 compile s |",
        "|---|---:|---:|---:|---:|",
    ]
    for label, measurement in zip(("SCC", "GCC -O0", "GCC -Os", "GCC -O2"), selfhost_rows):
        lines.append(
            f"| {label} | {cell(measurement.get('compiler_bytes'))} | {cell(measurement.get('output_bytes'))} | {cell(measurement.get('instructions'))} | {compile_cell(measurement)} |"
        )
    if notes:
        lines += ["", "## Failed measurements", "", *notes]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text("\n".join(lines) + "\n")
    print(args.output)


if __name__ == "__main__":
    main()
