# Changelog

## 0.18.0

### Compiler and targets

- Add strict Comphony and Symphony base and extended presets, with separate
  selection of target ISA and binary or assembly output.
- Add optional stack and heap collision checks. Restore loop-local stack
  allocation correctly on `continue`.
- Improve register allocation with wider register use, spill-slot reuse,
  regional spill placement and direct use of allocated operands.
- Share loop bounds, induction, dependence and call-effect analysis across
  loop optimizations. Add alias-aware load hoisting, scalar forwarding,
  supported affine reductions and broader address recurrence selection.
- Evaluate bounded full and partial unrolling together with specialization and
  call-site inlining. The default linked-image growth limit is 10%. Score
  compatible changes as a batch and keep exhaustive search available.
- Reuse optimized function IR, interference graphs, assembly fragments and
  linked layouts across compiler trials. Keep the estimated memory variant
  selector opt-in.
- Optimize predicate branches, low-address function placement and symbolic
  addressing. Reuse known register values and choose between immediate
  operands and shared literal pool loads after layout.
- Improve private aggregate folding, bulk zero fills and software arithmetic,
  including safer matching of paired division and remainder operands.

### Examples and benchmarks

- Measure `quicksort.c` and `quicksort_16.c` to termination and retain both
  in the maintained example suite.
- Record host compilation time in regression benchmarks.
- Save versioned JSON benchmark history with toolchain provenance and
  compatibility checks for inputs and measurement windows. Compare formatted
  output using the target GCC runtime's supported calling conventions.
- In matched tests, both DCC and SCC generated smaller binaries and executed
  fewer instructions than GCC `-O2` for all 25 maintained examples and the C
  compiler self-build. Both self-builds produced identical stage-1 output to
  the corresponding GCC-built compiler.
