import json
import io
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from symphony.benchmark_cases import validate_cases
from tools.benchmark_history import (
    SCHEMA_VERSION,
    compare_artifacts,
    deterministic_json,
    digest_bytes,
    git_provenance,
    read_artifact,
    write_artifact,
)
from tools.benchmark_examples import (
    ROOT,
    artifact_display_path,
    gcc_build_command,
    failure_record,
    example_source_digest,
    frame_measurement_description,
    gcc_identity,
    main as benchmark_main,
    root_relative,
    run_current,
    run_gcc,
    load_toolchain,
    scc_configuration,
)


def artifact(measurement):
    return {
        "schema_version": SCHEMA_VERSION,
        "repository": {"commit": "a" * 40, "dirty": False},
        "compiler_configurations": [scc_configuration()],
        "emulator": {"implementation": "test", "native_available": True},
        "gcc": {"version": "test"},
        "examples": [{
            "name": "example.c", "inputs": [7], "continuous": False, "source_sha256": "a" * 64,
            "measurements": [{"configuration": "scc", **measurement}],
        }],
        "selfhost": {"measurements": []},
    }


class BenchmarkHistoryTests(unittest.TestCase):
    def test_local_examples_enter_the_inventory_when_staged(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            examples = root / "examples"
            examples.mkdir()
            (examples / "scratch.c").touch()
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            with patch("symphony.benchmark_cases.CASES", {}):
                validate_cases(examples)
                subprocess.run(["git", "add", "examples/scratch.c"], cwd=root, check=True)
                with self.assertRaisesRegex(RuntimeError, r"missing: scratch\.c"):
                    validate_cases(examples)

    def test_serialization_is_byte_stable_and_sorted(self):
        value = artifact({"status": "ok", "instructions": 10, "image_bytes": 8})
        self.assertEqual(deterministic_json(value), deterministic_json(dict(reversed(value.items()))))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "result.json"
            write_artifact(path, value)
            first = path.read_bytes()
            write_artifact(path, value)
            self.assertEqual(path.read_bytes(), first)
            self.assertEqual(read_artifact(path), value)

    def test_failure_records_have_stable_machine_readable_shape(self):
        record = failure_record(RuntimeError("temporary path /tmp/run-123 failed"))
        self.assertEqual(record["status"], "failed")
        self.assertIn("RuntimeError:", record["error"])
        self.assertNotIn("/tmp", json.dumps(record))

    def test_failure_records_hide_paths_attached_to_gcc_flags(self):
        record = failure_record(RuntimeError(
            "xgcc failed: -B/opt/build/gcc/ -I/home/alice/include "
            "-o /tmp/bench-123/output.s"
        ))
        self.assertNotIn("/opt", record["error"])
        self.assertNotIn("/home", record["error"])
        self.assertNotIn("/tmp", record["error"])
        self.assertIn("-B<path>", record["error"])
        self.assertIn("-I<path>", record["error"])

    def test_failure_records_preserve_non_path_slashes(self):
        record = failure_record(RuntimeError(
            "x/y and N/A while reading /opt/build/input.c with -B/opt/gcc/"
        ))
        self.assertIn("x/y and N/A", record["error"])
        self.assertNotIn("/opt", record["error"])

    def test_compiler_configuration_records_all_target_options(self):
        configuration = scc_configuration()
        self.assertEqual(configuration["id"], "scc")
        self.assertEqual(
            set(configuration["target"]),
            {"isa", "ram_size", "persistent_size", "load_address", "pic", "bss_mode",
             "memory_safety", "lowering", "asm_data_bits"},
        )
        self.assertEqual(configuration["target"]["bss_mode"], "assume-zeroed")
        self.assertEqual(configuration["optimization_toggles"], {})

    def test_comparison_reports_absolute_and_percentage_deltas(self):
        before = artifact({"status": "ok", "instructions": 100, "image_bytes": 20})
        after = artifact({"status": "ok", "instructions": 125, "image_bytes": 18})
        rows = compare_artifacts(before, after)["deltas"]
        self.assertEqual(
            rows,
            [
                {"subject": ["example", "example.c", "scc"], "metric": "image_bytes",
                 "before": 20, "after": 18, "absolute_delta": -2, "percent_delta": -10.0},
                {"subject": ["example", "example.c", "scc"], "metric": "instructions",
                 "before": 100, "after": 125, "absolute_delta": 25, "percent_delta": 25.0},
            ],
        )

    def test_compile_time_delta_requires_present_and_matching_workloads(self):
        before = artifact({"status": "ok", "compile_ns": 10_000_000})
        after = artifact({"status": "ok", "compile_ns": 12_500_000})
        self.assertEqual(compare_artifacts(before, after)["deltas"], [
            {"subject": ["example", "example.c", "scc"], "metric": "compile_ns",
             "before": 10_000_000, "after": 12_500_000,
             "absolute_delta": 2_500_000, "percent_delta": 25.0},
        ])
        after["examples"][0]["source_sha256"] = "b" * 64
        self.assertEqual(compare_artifacts(before, after)["deltas"], [])
        legacy = artifact({"status": "ok"})
        self.assertEqual(compare_artifacts(legacy, before)["deltas"], [])

    def test_different_workloads_have_no_instruction_delta(self):
        for change in ("inputs", "mode", "window", "source", "legacy"):
            with self.subTest(change=change):
                before = artifact({"status": "ok", "instructions": 100, "image_bytes": 20})
                after = artifact({"status": "ok", "instructions": 125, "image_bytes": 18})
                old, new = before["examples"][0], after["examples"][0]
                if change == "inputs":
                    new["inputs"] = [8]
                elif change == "source":
                    new["source_sha256"] = "b" * 64
                elif change == "legacy":
                    del old["source_sha256"], new["source_sha256"]
                else:
                    old["continuous"] = True
                    old["measurements"][0]["frame_measurement"] = {"sample_frames": 60, "warmup_frames": 3}
                    if change == "window":
                        new["continuous"] = True
                        new["measurements"][0]["frame_measurement"] = {"sample_frames": 60, "warmup_frames": 16}
                result = compare_artifacts(before, after)
                self.assertEqual([row["metric"] for row in result["deltas"]], ["image_bytes"])
                self.assertEqual([row["metric"] for row in result["changes"]], ["workload"])

    def test_fingerprint_covers_local_include_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            examples = root / "examples"
            examples.mkdir()
            source = examples / "wrapper.c"
            source.write_text('#include "body.c"\n')
            body = examples / "body.c"
            body.write_text("int main(void) { return 1; }")
            with patch("tools.benchmark_examples.ROOT", root):
                before = example_source_digest(source)
                body.write_text("int main(void) { return 2; }")
                self.assertNotEqual(example_source_digest(source), before)

    def test_selfhost_project_change_suppresses_instruction_delta(self):
        measurement = {"configuration": "scc", "status": "ok", "instructions": 100}
        old = {"selfhost": {"project_sha256": "a" * 64, "measurements": [measurement]}}
        new = {"selfhost": {"project_sha256": "b" * 64, "measurements": [measurement]}}
        result = compare_artifacts(old, new)
        self.assertEqual(result["deltas"], [])
        self.assertEqual(result["changes"][0]["metric"], "workload")

    def test_gcc_example_abi_change_invalidates_runtime_comparison(self):
        old = artifact({"status": "ok", "instructions": 10})
        new = artifact({"status": "ok", "instructions": 20})
        for a in (old, new):
            a["compiler_configurations"] = [{"id": "gcc-o2"}]
            a["examples"][0]["measurements"][0]["configuration"] = "gcc-o2"
        new["compiler_configurations"][0]["example_printf_abi"] = "fixed-arity-0-3"
        result = compare_artifacts(old, new)
        self.assertEqual(result["deltas"], [])
        self.assertEqual(result["changes"][0]["metric"], "workload")

    def test_success_to_failure_is_visible_without_numeric_delta(self):
        before = artifact({"status": "ok", "instructions": 125, "image_bytes": 18})
        after = artifact({"status": "failed", "error": "RuntimeError: compiler failed"})
        comparison = compare_artifacts(before, after)
        self.assertEqual(comparison["deltas"], [])
        self.assertIn({
            "subject": ["example", "example.c", "scc"], "metric": "status",
            "before": "ok", "after": "failed",
        }, comparison["changes"])
        self.assertIn({
            "subject": ["example", "example.c", "scc"], "metric": "error",
            "before": None, "after": "RuntimeError: compiler failed",
        }, comparison["changes"])

    def test_same_cost_with_changed_return_and_output_is_visible(self):
        before = artifact({
            "status": "ok", "instructions": 100, "image_bytes": 20,
            "return_value": 1, "observable_output_sha256": "a" * 64,
        })
        after = artifact({
            "status": "ok", "instructions": 100, "image_bytes": 20,
            "return_value": 2, "observable_output_sha256": "b" * 64,
        })
        changes = compare_artifacts(before, after)["changes"]
        self.assertEqual([change["metric"] for change in changes], [
            "return_value", "observable_output_sha256",
        ])

    def test_bounded_measurement_records_the_program_return_value(self):
        measurement = run_current(
            "#include <symphony.h>\nint main(void) { output(3u); return 9; }",
            (), 10_000,
        )
        self.assertEqual(measurement["return_value"], 9)
        self.assertGreater(measurement["compile_ns"], 0)
        self.assertIsInstance(measurement["observable_output_sha256"], str)

    @unittest.skipUnless((ROOT / ".cache/symphony-gcc/build-stage1/gcc/xgcc").is_file(),
                         "target GCC is not installed")
    def test_formatted_output_matches_the_text_screen_on_both_compilers(self):
        source = """#include <stdio.h>
            int main(void) {
                printf("a"); printf("%d", 2);
                printf("%s%x", "b", 12); printf("%d%u%c", -3, 4u, 65);
                return 0;
            }"""
        expected = digest_bytes(b"a2bc-34A".ljust(96 * 40, b"\0"))
        toolchain = load_toolchain()[0](ROOT / ".cache/symphony-gcc/build-stage1")
        with tempfile.TemporaryDirectory() as tmp:
            results = [run_current(source, (), 1_000_000),
                       run_gcc(toolchain, source, "formats", (), "-O2", 1_000_000, Path(tmp))]
        for result in results:
            self.assertEqual(result["text_screen_sha256"], expected)

    def mock_gcc_driver(self, xgcc, cc1):
        run_git = subprocess.run
        responses = {"--version": "test-gcc\n", "-print-prog-name=cc1": str(cc1)}

        def run(command, **kwargs):
            if command[0] == str(xgcc):
                return subprocess.CompletedProcess(command, 0, responses[command[1]], "")
            return run_git(command, **kwargs)

        return patch("tools.benchmark_examples.subprocess.run", side_effect=run)

    def test_gcc_identity_allows_a_custom_prefix_without_gcc_source_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            xgcc = root / "xgcc"
            cc1 = root / "cc1"
            libgcc = root / "libgcc.a"
            xgcc.write_bytes(b"test driver")
            cc1.write_bytes(b"test compiler")
            libgcc.write_bytes(b"test archive")
            with self.mock_gcc_driver(xgcc, cc1):
                identity = gcc_identity(SimpleNamespace(
                    prefix=root / "custom-prefix", xgcc=xgcc, gcc_dir=root, libgcc=libgcc,
                ))
        self.assertEqual(identity["commit"], "unknown")
        self.assertIn("cc1_sha256", identity)
        self.assertIn("toolchain_identity_sha256", identity)

    def test_gcc_identity_records_uncommitted_source_patch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "gcc-src"
            (source / "gcc").mkdir(parents=True)
            version_file = source / "gcc" / "BASE-VER"
            version_file.write_text("14.0\n")
            for command in (
                ("git", "init", "-q"),
                ("git", "config", "user.email", "test@example.invalid"),
                ("git", "config", "user.name", "Benchmark test"),
                ("git", "add", "gcc/BASE-VER"),
                ("git", "commit", "-qm", "upstream"),
            ):
                subprocess.run(command, cwd=source, check=True)
            prefix = root / "build-stage1"
            gcc_dir = prefix / "gcc"
            gcc_dir.mkdir(parents=True)
            xgcc, cc1 = gcc_dir / "xgcc", gcc_dir / "cc1"
            xgcc.write_bytes(b"test driver")
            cc1.write_bytes(b"test compiler")
            libgcc = root / "libgcc.a"
            libgcc.write_bytes(b"test archive")
            toolchain = SimpleNamespace(
                prefix=prefix, xgcc=xgcc, gcc_dir=gcc_dir, libgcc=libgcc,
            )
            with self.mock_gcc_driver(xgcc, cc1):
                clean = gcc_identity(toolchain)
                version_file.write_text("14.0 plus backend patch\n")
                patched = gcc_identity(toolchain)
        self.assertEqual(clean["commit"], patched["commit"])
        self.assertFalse(clean["source_dirty"])
        self.assertTrue(patched["source_dirty"])
        self.assertNotEqual(clean["source_diff_sha256"], patched["source_diff_sha256"])

    def test_relative_generated_paths_are_ignored_from_dirty_provenance(self):
        self.assertEqual(
            root_relative(Path("benchmarks/history/example.json")).as_posix(),
            "benchmarks/history/example.json",
        )

    def test_external_artifact_uses_its_filename_in_markdown(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "run.json"
            self.assertEqual(artifact_display_path(path), "run.json")

    def test_generated_relative_artifact_does_not_make_a_clean_repo_dirty(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for command in (
                ("git", "init", "-q"),
                ("git", "config", "user.email", "test@example.invalid"),
                ("git", "config", "user.name", "Benchmark test"),
            ):
                subprocess.run(command, cwd=root, check=True)
            (root / "tracked.txt").write_text("tracked\n")
            subprocess.run(("git", "add", "tracked.txt"), cwd=root, check=True)
            subprocess.run(("git", "commit", "-qm", "initial"), cwd=root, check=True)
            (root / "bench.json").write_text("generated\n")
            self.assertTrue(git_provenance(root)["dirty"])
            self.assertFalse(git_provenance(root, (Path("bench.json"),))["dirty"])

    def test_retained_history_json_does_not_dirty_source_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for command in (
                ("git", "init", "-q"),
                ("git", "config", "user.email", "test@example.invalid"),
                ("git", "config", "user.name", "Benchmark test"),
            ):
                subprocess.run(command, cwd=root, check=True)
            (root / "source.c").write_text("int main(void) { return 0; }\n")
            subprocess.run(("git", "add", "source.c"), cwd=root, check=True)
            subprocess.run(("git", "commit", "-qm", "initial"), cwd=root, check=True)
            history = root / "benchmarks" / "history"
            history.mkdir(parents=True)
            (history / "old-commit.json").write_text("{}\n")
            (history / "latest.json").write_text("{}\n")
            self.assertFalse(git_provenance(root)["dirty"])
            (history / "notes.txt").write_text("changed\n")
            self.assertTrue(git_provenance(root)["dirty"])

    def test_build_gcc_uses_the_selected_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            prefix = Path(directory) / "gcc-cache" / "build-stage1"
            command = gcc_build_command(prefix)
            self.assertEqual(command[-2:], ["--cache", str(prefix.parent.resolve())])
            with self.assertRaisesRegex(ValueError, "ending in build-stage1"):
                gcc_build_command(Path(directory) / "custom-layout")

    def test_missing_toolchain_after_build_is_an_argument_error(self):
        class MissingToolchain(RuntimeError):
            pass

        def missing_toolchain(_prefix):
            raise MissingToolchain("not built")

        with tempfile.TemporaryDirectory() as directory:
            prefix = Path(directory) / "gcc-cache" / "build-stage1"
            stderr = io.StringIO()
            with patch("tools.benchmark_examples.load_toolchain", return_value=(missing_toolchain, MissingToolchain)), \
                 patch("tools.benchmark_examples.validate_cases"), \
                 patch("tools.benchmark_examples.subprocess.run") as build, \
                 patch("sys.argv", ["benchmark_examples.py", "--build-gcc", "--prefix", str(prefix)]), \
                 redirect_stderr(stderr), self.assertRaises(SystemExit) as exit_result:
                benchmark_main()
            self.assertEqual(exit_result.exception.code, 2)
            self.assertIn("still missing after build", stderr.getvalue())
            self.assertEqual(build.call_args.args[0][-2:], ["--cache", str(prefix.parent.resolve())])

    def test_frame_description_uses_the_first_post_warmup_frame(self):
        self.assertIn("starts with frame 4", frame_measurement_description())
        self.assertIn("frame 63", frame_measurement_description())

    def test_git_provenance_is_unknown_without_repository(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(
                git_provenance(Path(directory)),
                {"commit": None, "dirty": None},
            )

    def test_failed_git_status_does_not_claim_clean_tree(self):
        def git_result(command, **_kwargs):
            if command[1] == "status":
                return subprocess.CompletedProcess(command, 128, "", "fatal: unavailable")
            return subprocess.CompletedProcess(command, 0, "a" * 40 + "\n", "")

        with patch("tools.benchmark_history.subprocess.run", side_effect=git_result):
            self.assertEqual(
                git_provenance(Path(".")),
                {"commit": "a" * 40, "dirty": None},
            )


if __name__ == "__main__":
    unittest.main()
