"""Versioned, deterministic benchmark result artifacts and comparisons."""

import hashlib
import json
import subprocess
from pathlib import Path


SCHEMA_VERSION = 1


def digest_bytes(value):
    """Return the stable SHA-256 digest used for observable binary output."""
    return hashlib.sha256(value).hexdigest()


def digest_values(values):
    """Digest emulator output words without relying on their text formatting."""
    return digest_bytes(b"".join((value & 0xffffffff).to_bytes(4, "big") for value in values))


def deterministic_json(value):
    """Serialize an artifact byte-for-byte reproducibly."""
    return json.dumps(value, indent=2, sort_keys=True, separators=(",", ": ")) + "\n"


def write_artifact(path, artifact):
    """Validate and write a deterministic artifact, returning its path."""
    if artifact.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"unsupported benchmark schema version: {artifact.get('schema_version')}")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(deterministic_json(artifact))
    return path


def read_artifact(path):
    artifact = json.loads(Path(path).read_text())
    if artifact.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(
            f"unsupported benchmark schema version: {artifact.get('schema_version')}"
        )
    return artifact


def git_provenance(root, ignored_paths=()):
    """Return repository identity without embedding paths, dates, or usernames."""
    def git(*args):
        try:
            return subprocess.run(
                ["git", *args], cwd=root, text=True, capture_output=True,
                check=False,
            )
        except OSError:
            return None

    ignored = {Path(path).as_posix() for path in ignored_paths}
    def generated_history(path):
        parts = Path(path).parts
        return (
            len(parts) == 3
            and parts[:2] == ("benchmarks", "history")
            and parts[2].endswith(".json")
        )

    status = git("status", "--porcelain=v1", "-z", "--untracked-files=all")
    revision = git("rev-parse", "HEAD")
    if status is None or status.returncode != 0:
        dirty = None
    else:
        dirty = any(
            change and change[3:] not in ignored
            and not generated_history(change[3:])
            for change in status.stdout.split("\0")
        )
    return {
        "commit": revision.stdout.strip() if revision is not None and revision.returncode == 0 else None,
        "dirty": dirty,
    }


def _measurements(artifact):
    configurations = {cfg["id"]: cfg for cfg in artifact.get("compiler_configurations", [])}
    for example in artifact.get("examples", []):
        for measurement in example.get("measurements", []):
            window = measurement.get("frame_measurement", {})
            workload = {"inputs": example["inputs"], "continuous": example["continuous"],
                        "source_sha256": example.get("source_sha256")}
            configuration = configurations.get(measurement["configuration"], {})
            if "example_printf_abi" in configuration:
                workload["printf_abi"] = configuration["example_printf_abi"]
            if example["continuous"]:
                workload.update({key: window.get(key) for key in ("warmup_frames", "sample_frames")})
            yield ("example", example["name"], measurement["configuration"]), (measurement, workload)
    selfhost = artifact.get("selfhost", {})
    for measurement in selfhost.get("measurements", []):
        workload = {"source_sha256": selfhost.get("project_sha256")}
        yield ("selfhost", measurement["configuration"]), (measurement, workload)


def compare_artifacts(before, after):
    """Compare numeric measurements and changes in status or observable output.

    Deltas are ``after - before``; percentages are omitted when the baseline
    is zero. Failed measurements have no numeric delta, but their status and
    stable error changes remain visible.
    """
    left, right = dict(_measurements(before)), dict(_measurements(after))
    rows, changes = [], []
    for key in sorted(left.keys() | right.keys()):
        old_measurement, old_workload = left.get(key, ({}, None))
        new_measurement, new_workload = right.get(key, ({}, None))
        comparable = old_workload == new_workload and bool(old_workload and old_workload["source_sha256"])
        if key in left and key in right and not comparable:
            changes.append({"subject": list(key), "metric": "workload",
                            "before": old_workload, "after": new_workload})
        for metric in (
            "status", "error", "return_value", "observable_output_sha256",
            "text_screen_sha256", "output_sha256",
        ):
            if old_measurement.get(metric) != new_measurement.get(metric):
                changes.append({
                    "subject": list(key), "metric": metric,
                    "before": old_measurement.get(metric),
                    "after": new_measurement.get(metric),
                })
        if old_measurement.get("status") != "ok" or new_measurement.get("status") != "ok":
            continue
        for metric in ("image_bytes", "instructions", "compiler_bytes", "output_bytes", "compile_ns"):
            if metric in ("instructions", "compile_ns") and not comparable:
                continue
            if metric not in old_measurement or metric not in new_measurement:
                continue
            old, new = old_measurement[metric], new_measurement[metric]
            delta = new - old
            rows.append({
                "subject": list(key), "metric": metric, "before": old,
                "after": new, "absolute_delta": delta,
                "percent_delta": None if old == 0 else delta * 100.0 / old,
            })
    return {"schema_version": SCHEMA_VERSION, "deltas": rows, "changes": changes}
