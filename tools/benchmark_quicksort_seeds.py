"""Rank setting-62 Fisher–Yates seeds by full-animation instruction count."""

import argparse
import heapq
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from symphony.compiler import compile_source
from symphony.emulator import Machine, native_available, native_run
from symphony.targets.symphony import Target

BAR_COUNT = 252
CLOCK_HZ = 20_000
U32_MASK = 0xFFFFFFFF


def permutation(seed):
    values = bytearray(range(1, BAR_COUNT + 1))
    state = seed
    for last in range(BAR_COUNT - 1, 0, -1):
        state ^= (state << 13) & U32_MASK
        state ^= state >> 17
        state ^= (state << 5) & U32_MASK
        index = state % (last + 1)
        values[last], values[index] = values[index], values[last]
    return values


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=lambda value: int(value, 0), default=1)
    parser.add_argument("--count", type=int, default=2_000)
    parser.add_argument("--top", type=int, default=10)
    parser.add_argument("--clock-hz", type=int, default=CLOCK_HZ)
    args = parser.parse_args()
    if args.start < 1 or args.count < 1 or args.start + args.count - 1 > U32_MASK:
        parser.error("seed range must fit in 1..0xffffffff and contain at least one seed")
    if args.top < 1 or args.clock_hz < 1:
        parser.error("--top and --clock-hz must be positive")
    if not native_available():
        parser.error("the native emulator is required (build it with make native)")

    source = ROOT / "examples" / "quicksort_62.c"
    target = Target(isa="comphony-ext", bss_mode="assume-zeroed")
    image = compile_source(source.read_text(), filename=str(source), target=target).image
    address = next(value for name, value in image.symbols.items() if name.endswith("_values"))
    end = address + BAR_COUNT
    sorted_values = bytes(range(1, BAR_COUNT + 1))
    if bytes(sorted(image.binary[address:end])) != sorted_values:
        raise RuntimeError("expected an initialized 252-byte quicksort array")
    halt = image.symbols["_halt"]
    best = []
    for index, seed in enumerate(range(args.start, args.start + args.count), 1):
        machine = Machine(image.binary, time_value=0)
        machine.memory[address:end] = permutation(seed)
        native_run(machine, halt_address=halt, max_steps=100_000_000)
        if machine.pc != halt or machine.memory[address:end] != sorted_values:
            raise RuntimeError(f"seed {seed} did not finish with a sorted array")
        # Include the final halt without requiring native opcode support.
        heapq.heappush(best, (-(machine.steps + 1), -seed))
        if len(best) > args.top:
            heapq.heappop(best)
        if index % 250 == 0:
            print(f"Tested {index:,}/{args.count:,} seeds", file=sys.stderr, flush=True)

    print("seed\tinstructions\tseconds")
    for steps, seed in sorted((-steps, -seed) for steps, seed in best):
        print(f"{seed}\t{steps}\t{steps / args.clock_hz:.2f}")


if __name__ == "__main__":
    main()
