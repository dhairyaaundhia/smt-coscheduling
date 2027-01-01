# SMT-Aware Workload Co-Scheduling

Measures how 10 unknown workloads interfere when they share one physical core through **simultaneous multithreading (SMT / Hyper-Threading)**, then pairs them so that the total throughput is as high as possible.

**Result:** the selected five-pair schedule reached a **mean weighted speedup of 1.53–1.56 across three validation runs** on an Intel Core i7-8700, versus 1.52 for the strongest alternative matching.

> Course project for **E0 243 High Performance Computer Architecture, IISc Bengaluru (2026)**.
> `libjobs.a` and `jobs.h` (the 10 workloads) were provided by the course staff.
> **My work:** `main.c` (pinned job runner), `hpca_perf.py` (perf measurement backend), `schedule.py` (screening + scheduling) and the analysis in [`docs/report.pdf`](docs/report.pdf).

---

## Problem
Two logical CPUs of one physical core share caches, execution units and memory bandwidth. Pairing two memory-hungry jobs can slow both down, while pairing a compute-bound job with a memory-bound one often works better. With 10 jobs there are 45 possible pairs and 945 ways to split them into five pairs.

**Weighted speedup of a pair** = IPC(A, paired) / IPC(A, alone) + IPC(B, paired) / IPC(B, alone).
1.0 means no benefit from sharing the core; 2.0 would mean no interference at all.

## Approach
1. **Profile each job alone** on both SMT siblings with Linux `perf stat` (IPC, cache MPKI, L1D MPKI) and `perf mem` load sampling. Jobs with IPC < 1 and high miss rates are labelled memory-bound (6 jobs); the rest are compute-bound (4 jobs).
2. **Screen pairs instead of testing all 45.** A resource-pressure model suggests 20 diverse pairs; five adaptive rounds add 10 more (weak-link swaps and matching completion), for **30 of 45 pairs measured**.
3. **Choose the schedule with bitmask dynamic programming** over the measured pair scores, finding the best perfect matching that covers all 10 jobs exactly once.
4. **Validate** the best schedule and its strongest rival with three 2-second solo/solo/paired trials per pair.

## Final schedule (Run 2)

| Pair | Jobs | Weighted speedup | Note |
|---|---|---|---|
| 1 | 0, 8 | 1.388 | memory + compute |
| 2 | 1, 5 | 1.759 | best pair: both keep ~84–92% of solo IPC |
| 3 | 7, 9 | 1.636 | memory + compute |
| 4 | 2, 3 | 1.618 | both memory-bound, yet each keeps ~81% of solo IPC |
| 5 | 4, 6 | 1.412 | memory + compute |
| **Mean** | | **1.5625** | three runs: 1.553, 1.563, 1.532 |

The rejected rival matching scored 1.518.

**Most surprising result:** jobs 2 and 3 are both strongly memory-bound (≈200 cache MPKI), but together they still kept about 81% of their solo throughput. A memory-bound label alone does not predict SMT interference.

## Files
| File | Purpose |
|---|---|
| `main.c` | Runs one job pinned to one CPU with timed warm-up and measurement windows |
| `hpca_perf.py` | Builds `main`, launches pinned workers, collects `perf` counters and samples |
| `schedule.py` | Profiling, adaptive pair screening, bitmask DP, validation; writes `schedule.txt` |
| `schedule.txt` | Final five pairs |
| `jobs.h`, `libjobs.a` | Workloads (course-provided) |

## Run
Requires Linux with `perf`, GCC and Python 3, on a CPU with SMT enabled.

```bash
export SERIAL_NO=<integer>          # selects the job set inside libjobs.a
export SIBLING_CORES=2,8            # two logical CPUs of the same physical core
python3 schedule.py                 # results/ and schedule.txt are written to the current folder
```
Find sibling CPUs with `cat /sys/devices/system/cpu/cpu2/topology/thread_siblings_list`.

## Limitations
- Only 30 of 45 pairs were measured, so the schedule is optimal only over those measured pairs.
- Some validated pairs varied by more than 15% across trials (maximum spread 27.8%), so workload phases and noise remain sources of uncertainty.

**Author:** Dhairya Aundhia — M.Tech CSA, IISc Bengaluru
