/* The target GCC runtime has one entry point per supported printf arity.
   Pass substitutions as ABI words when compiling the benchmark sources. */
#ifndef SYMPHONY_BENCHMARK_PRINTF_H
#define SYMPHONY_BENCHMARK_PRINTF_H
#include <stdio.h>

int printf1(const char *, unsigned int);
int printf2(const char *, unsigned int, unsigned int);
int printf3(const char *, unsigned int, unsigned int, unsigned int);

#define BENCH_PRINTF_1(f, a) printf1((f), (unsigned int)(a))
#define BENCH_PRINTF_2(f, a, b) printf2((f), (unsigned int)(a), (unsigned int)(b))
#define BENCH_PRINTF_3(f, a, b, c) printf3((f), (unsigned int)(a), (unsigned int)(b), (unsigned int)(c))
#define BENCH_PRINTF_SELECT(f, a, b, c, fn, ...) fn
#define printf(...) BENCH_PRINTF_SELECT(__VA_ARGS__, BENCH_PRINTF_3, BENCH_PRINTF_2, BENCH_PRINTF_1, printf)(__VA_ARGS__)
#endif
