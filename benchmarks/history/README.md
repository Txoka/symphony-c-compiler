# Benchmark history artifacts

`tools/benchmark_examples.py` writes schema-versioned, deterministic JSON
results here by default. CI archives one artifact named for its commit; retain
those downloads here (or in another durable store) when a permanent benchmark
history is wanted.

JSON files kept in this directory are generated results and do not make the
recorded source checkout dirty. Other uncommitted files still do.

Use `python tools/benchmark_examples.py --compare before.json after.json` to
produce machine-readable absolute and percentage deltas plus status and output
changes.

Changing the inputs, termination mode or frame window is reported as a workload change. Instruction deltas require matching workloads.

The maintained suite uses the example inventory. In a Git checkout, extra local C files enter the coverage check when staged.

Formatted output uses the target GCC runtime entry point for each argument count. Results include a digest of populated text-screen memory so changes to printed output are visible in comparisons.

Instruction deltas also require matching source fingerprints. The example
fingerprint covers its source and repository-local literal includes. Self-host
runs fingerprint the packed project. Legacy artifacts remain readable and
report byte deltas, with a workload notice in place of instruction deltas.
