# Example compiler benchmarks

Generated from `benchmarks/history/db0e92a.json` by `tools/benchmark_examples.py`. Sizes are serialized Symphony load-image bytes; GCC sizes include extracted libgcc members and linker-generated trampolines. Static zero storage is treated as loader-zeroed BSS (`--bss=assume-zeroed` for SCC), so startup clearing is excluded from both size and runtime. GCC uses the real same-ISA Symphony GCC toolchain at `SYMPHONY_GCC_PREFIX`.

## Bounded examples

These programs terminate. Their instruction columns count execution from entry through termination using the documented deterministic inputs.

| Example | Inputs | SCC bytes | SCC instructions | GCC -Os bytes | GCC -Os instructions | GCC -O2 bytes | GCC -O2 instructions |
|---|---|---:|---:|---:|---:|---:|---:|
| `anonymous_aggregate_members.c` | `[]` | 8 | 1 | 5,748 | 91 | 8,916 | 91 |
| `arena_allocator.c` | `[]` | 8 | 1 | 6,172 | 252 | 9,084 | 91 |
| `bigprime.c` | `[]` | 3,828 | 179,292,423 | 9,806 | 259,279,027 | 14,234 | 185,734,730 |
| `branch_merge.c` | `[1]` | 12 | 2 | 5,656 | 101 | 8,824 | 101 |
| `c_aggregate_compat.c` | `[]` | 684 | 904 | 5,736 | 3,261 | 8,904 | 2,934 |
| `common_subexpression.c` | `[123456789]` | 60 | 213 | 5,672 | 331 | 8,840 | 331 |
| `comparison_zero_test.c` | `[7, 3]` | 36 | 6 | 5,732 | 125 | 8,900 | 125 |
| `constant_folding.c` | `[]` | 8 | 1 | 5,644 | 91 | 8,812 | 91 |
| `demo.c` | `[]` | 275 | 292 | 5,939 | 1,971 | 9,095 | 1,602 |
| `divmod_pair.c` | `[123456789]` | 96 | 354 | 5,764 | 983 | 8,932 | 983 |
| `dynamic_sensor_report.c` | `[8, 4, -2, 4, 9, 0, -2, 7, 1]` | 3,600 | 3,937 | 8,940 | 5,436 | 12,368 | 4,330 |
| `insertion_sort.c` | `[15, 3, 9, 0, 14, 2, 8, 1, 13, 4, 12, 5, 11, 6, 10, 7]` | 224 | 1,187 | 5,908 | 1,500 | 9,112 | 1,462 |
| `interprocedural_constant_folding.c` | `[]` | 8 | 1 | 5,672 | 91 | 8,840 | 91 |
| `julia.c` | `[]` | 1,136 | 4,625,759,739 | 6,988 | 5,275,870,589 | 10,228 | 5,271,415,991 |
| `loop_helper_inlining.c` | `[]` | 60 | 3,462 | 5,800 | 5,328 | 8,920 | 3,551 |
| `mandelbrot.c` | `[]` | 1,392 | 1,323,166,174 | 7,332 | 1,536,322,215 | 10,612 | 1,519,246,633 |
| `pi.c` | `[]` | 1,754 | 962,947,577 | 8,048 | 1,054,528,544 | 11,816 | 1,050,620,051 |
| `primes.c` | `[]` | 692 | 638,190 | 5,924 | 1,560,463 | 9,152 | 1,465,098 |
| `quicksort.c` | `[]` | 4,508 | 62,895,286 | 11,096 | 90,924,163 | 15,192 | 91,115,755 |
| `quicksort_16.c` | `[]` | 2,172 | 348,906 | 8,624 | 453,004 | 12,472 | 431,654 |
| `towers_of_hanoi.c` | `[2, 0, 2, 1]` | 228 | 203 | 6,212 | 888 | 12,848 | 579 |

## Unbounded frame benchmarks

These programs do not terminate, so their instruction columns use completed frames rather than entry-to-exit execution. The first `screen(1, framebuffer_address)` selection establishes the display baseline. Every later `screen(1, ...)` selection or explicit re-submission publishes a completed frame, independently of when or whether `screen(0, 3)` configures graphics mode. The first 3 completed frames are warm-up; measurement starts with frame 4, stops exactly at frame 63, and records the integer instruction total across those 60 frame intervals. Each FPS column is derived from that unrounded total using the documented 1 GHz clock.

For reproducibility, frame runs use the fixed Unix timestamp `2024-01-01T00:00:00Z` (`1,704,067,200,000,000,000` nanoseconds since `1970-01-01T00:00:00Z`) for every compiler run. Elapsed time then advances at 1 GHz under a one-instruction-per-cycle model. The native emulator is required so multi-billion-instruction samples remain practical.

New unbounded examples must expose one measurable framebuffer presentation per completed frame. Double buffering should publish the newly completed back buffer, naturally alternating the framebuffer address. A different frame system is also valid, including a single-buffer renderer, but it must explicitly re-submit or change the framebuffer selection once—and only once—after every completed frame. The first framebuffer selection is setup; cursor/configuration updates and all screen settings other than `1` are not frame boundaries. A workload that does not reach frame 63 within the frame instruction budget is reported as a failed measurement.

| Example | Inputs | SCC bytes | SCC instructions / 60 frames | SCC FPS @ 1 GHz | GCC -Os bytes | GCC -Os instructions / 60 frames | GCC -Os FPS @ 1 GHz | GCC -O2 bytes | GCC -O2 instructions / 60 frames | GCC -O2 FPS @ 1 GHz |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `unbounded/game_of_life.c` | `[]` | 2,392 | 38,333,992 | 1,565.190 | 7,488 | 43,129,611 | 1,391.156 | 10,928 | 71,313,551 | 841.355 |
| `unbounded/hypercube.c` | `[]` | 4,736 | 16,787,768 | 3,574.031 | 11,002 | 21,400,349 | 2,803.693 | 15,402 | 16,828,400 | 3,565.401 |
| `unbounded/pong.c` | `[]` | 2,176 | 44,580 | 1,345,895.020 | 8,508 | 73,500 | 816,326.531 | 12,544 | 57,180 | 1,049,317.943 |
| `unbounded/sphere.c` | `[]` | 2,740 | 33,133,560 | 1,810.853 | 9,012 | 46,767,872 | 1,282.932 | 12,372 | 35,782,232 | 1,676.810 |

## Self-host compiler benchmark

Each row builds the complete self-hosted C compiler with that compiler, then runs it on the same packed compiler project to produce stage 1. Runtime is native-emulator target instruction steps, not host wall-clock time or a hardware cycle estimate. GCC sizes exclude zero-filled BSS, as in the example table.

| Compiler build | Compiler bytes | Compiled output bytes | Compilation instructions |
|---|---:|---:|---:|
| SCC | 100,916 | 496,591 | 128,127,339 |
| GCC -O0 | 203,553 | 496,591 | 461,422,981 |
| GCC -Os | 106,647 | 496,591 | 203,225,375 |
| GCC -O2 | 158,119 | 496,591 | 129,064,240 |
