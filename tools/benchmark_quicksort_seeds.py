"""Rank quicksort Fisher–Yates seeds by full-animation instruction count."""

import argparse
from functools import partial
import heapq
from multiprocessing import Pool
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from symphony.compiler import compile_source
from symphony.emulator import Machine, native_available, native_run
from symphony.targets.symphony import Target

SCREEN_SETTINGS = (16, 32, 62)
DEFAULT_SCREEN_SETTING = 62
CLOCK_HZ = 20_000
U32_MASK = 0xFFFFFFFF


def permutation(seed, bar_count=4 * (DEFAULT_SCREEN_SETTING + 1)):
    values = bytearray(range(1, bar_count + 1))
    state = seed
    for last in range(bar_count - 1, 0, -1):
        state ^= (state << 13) & U32_MASK
        state ^= state >> 17
        state ^= (state << 5) & U32_MASK
        index = state % (last + 1)
        values[last], values[index] = values[index], values[last]
    return values


def benchmark_seed(seed, *, binary, address, halt, sorted_values):
    machine = Machine(binary, time_value=0)
    bar_count = len(sorted_values)
    end = address + bar_count
    machine.memory[address:end] = permutation(seed, bar_count)
    native_run(machine, halt_address=halt, max_steps=100_000_000)
    if machine.pc != halt or machine.memory[address:end] != sorted_values:
        raise RuntimeError(f"seed {seed} did not finish with a sorted array")
    # Include the final halt without requiring native opcode support.
    return machine.steps + 1, seed


def rank(results, count, top):
    best = []
    for index, (steps, seed) in enumerate(results, 1):
        heapq.heappush(best, (-steps, -seed))
        if len(best) > top:
            heapq.heappop(best)
        if index % 250 == 0:
            print(f"Tested {index:,}/{count:,} seeds", file=sys.stderr, flush=True)
    return sorted((-steps, -seed) for steps, seed in best)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screen-setting", type=int, choices=SCREEN_SETTINGS, default=DEFAULT_SCREEN_SETTING)
    parser.add_argument("--start", type=lambda value: int(value, 0), default=1)
    parser.add_argument("--count", type=int, default=2_000)
    parser.add_argument("--top", type=int, default=10)
    cpu_count = getattr(os, "process_cpu_count", os.cpu_count)() or 1
    parser.add_argument("--jobs", "-j", type=int, default=cpu_count,
                        help="worker processes (default: available logical CPUs)")
    parser.add_argument("--clock-hz", type=int, default=CLOCK_HZ)
    args = parser.parse_args()
    if args.start < 1 or args.count < 1 or args.start + args.count - 1 > U32_MASK:
        parser.error("seed range must fit in 1..0xffffffff and contain at least one seed")
    if args.top < 1 or args.clock_hz < 1 or args.jobs < 1:
        parser.error("--top, --clock-hz, and --jobs must be positive")
    if not native_available():
        parser.error("the native emulator is required (build it with make native)")

    source = ROOT / "examples" / f"quicksort_{args.screen_setting}.c"
    target = Target(isa="comphony-ext", bss_mode="assume-zeroed")
    image = compile_source(source.read_text(), filename=str(source), target=target).image
    address = next(value for name, value in image.symbols.items() if name.endswith("_values"))
    bar_count = 4 * (args.screen_setting + 1)
    end = address + bar_count
    sorted_values = bytes(range(1, bar_count + 1))
    if bytes(sorted(image.binary[address:end])) != sorted_values:
        raise RuntimeError(f"expected an initialized {bar_count}-byte quicksort array")
    benchmark = partial(
        benchmark_seed, binary=image.binary, address=address,
        halt=image.symbols["_halt"], sorted_values=sorted_values,
    )
    seeds = range(args.start, args.start + args.count)
    jobs = min(args.jobs, args.count)
    if jobs == 1:
        best = rank(map(benchmark, seeds), args.count, args.top)
    else:
        chunk_size = max(1, min(8, args.count // jobs))
        with Pool(processes=jobs) as pool:
            best = rank(pool.imap_unordered(benchmark, seeds, chunk_size), args.count, args.top)

    print("seed\tinstructions\tseconds")
    for steps, seed in best:
        print(f"{seed}\t{steps}\t{steps / args.clock_hz:.2f}")


if __name__ == "__main__":
    main()
