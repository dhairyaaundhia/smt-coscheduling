#!/usr/bin/env python3
"""Minimal perf/SMT measurement backend for HPCA Assignment 2.
All counters are collected from real perf events, not simulated.
"""
import json, math, os, re, select, shlex, shutil, signal, statistics, subprocess, tempfile, time
from pathlib import Path
ROOT = Path(__file__).resolve().parent
RESULTS = Path.cwd() / "results"
N=10
MEASURE_MS=600
WARM_MS=200
MEM_SAMPLE_MS=1200
START_LEAD_NS=120_000_000
MIN_RUNNING=95.0
SOLO_TRIES_PER_TRIAL=3
NOISY_SIBLING_LIMIT=0.15
IPC_EVENTS="{instructions:u,cycles:u}"
CACHE_EVENTS="{instructions:u,cache-references:u,cache-misses:u}"
L1_EVENTS="{instructions:u,L1-dcache-loads:u,L1-dcache-load-misses:u}"
EVENT_NAMES=("instructions","cycles","cache-references","cache-misses","L1-dcache-loads","L1-dcache-load-misses")
def record(name, payload):
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / name).write_text(json.dumps(payload, indent=2, allow_nan=False) + "\n")

def note(message):
    RESULTS.mkdir(parents=True, exist_ok=True)
    with (RESULTS / "progress.log").open("a") as handle:
        handle.write(time.strftime("%H:%M:%S ") + str(message) + "\n")

def command_log(args, tag=""):
    with (RESULTS / "commands.txt").open("a") as handle:
        handle.write(f"{tag}: {shlex.join([str(a) for a in args])}\n")

def cpu_set(text):
    result = set()
    for field in text.strip().split(","):
        if "-" in field:
            a, b = field.split("-", 1)
            result.update(range(int(a), int(b) + 1))
        else:
            result.add(int(field))
    return result

def configuration():
    serial_text = os.environ["SERIAL_NO"].strip()
    if not serial_text.isdecimal() or not 0 <= int(serial_text) <= 0xFFFFFFFF:
        raise ValueError("SERIAL_NO must be a nonnegative 32-bit integer")
    fields = os.environ["SIBLING_CORES"].split(",")
    if len(fields) != 2:
        raise ValueError("SIBLING_CORES should be x,y")
    cpus = tuple(int(s.strip()) for s in fields)
    if cpus[0] == cpus[1] or not set(cpus) <= os.sched_getaffinity(0):
        raise ValueError("Requested logical CPUs unavailable or identical")
    for cpu in cpus:
        sibling_path = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list")
        if not sibling_path.is_file() or not set(cpus) <= cpu_set(sibling_path.read_text()):
            raise ValueError(f"CPUs {cpus} are not hardware SMT siblings")
    return int(serial_text), cpus

def build():
    source = ROOT / "main.c"
    executable = ROOT / "main"
    library = ROOT / "libjobs.a"
    header = ROOT / "jobs.h"
    for path in (source, library, header):
        if not path.is_file():
            raise FileNotFoundError(f"Required faculty/source file missing: {path}")
    if not executable.exists() or executable.stat().st_mtime < max(
            p.stat().st_mtime for p in (source, library, header)):
        args = ["gcc", "-O2", "-std=c11", "-Wall", "-Wextra", "-Werror",
                str(source), str(library), "-o", str(executable), "-pthread"]
        command_log(args, "compile")
        proc = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, timeout=60)
        if proc.returncode:
            raise RuntimeError(f"Compiler failure: {proc.stderr[-3000:]}")

class Worker:
    def __init__(self, serial, job, cpu):
        self.job, self.cpu = job, cpu
        self.proc = subprocess.Popen([str(ROOT / "main"), str(serial), str(job), str(cpu)],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, bufsize=1)
        answer = self.read().split()
        if len(answer) != 4 or answer[0] != "READY" or int(answer[2]) != job or int(answer[3]) != cpu:
            self.close()
            raise RuntimeError(f"Unexpected worker greeting: {answer}")
        self.pid = int(answer[1])

    def send(self, text):
        if self.proc.poll() is not None:
            raise RuntimeError(f"Worker {self.job} exited unexpectedly")
        self.proc.stdin.write(text + "\n")
        self.proc.stdin.flush()

    def read(self):
        answer = self.proc.stdout.readline().strip()
        if not answer or answer.startswith("ERR"):
            raise RuntimeError(f"Worker {self.job} failure: {answer!r}")
        return answer

    def close(self):
        if self.proc.poll() is None:
            try:
                self.send("QUIT")
                self.proc.wait(timeout=1.5)
            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                if self.proc.poll() is None:
                    self.proc.kill()
                    self.proc.wait(timeout=3)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream is not None:
                stream.close()

def cpu_ticks(cpu):
    with Path("/proc/stat").open() as handle:
        for line in handle:
            if line.startswith(f"cpu{cpu} "):
                numbers = [int(x) for x in line.split()[1:9]]
                return sum(numbers), numbers[3] + numbers[4]
    return None

def idle_cpu_busy(before, after):
    if not before or not after or after[0] <= before[0]:
        return None
    total = after[0] - before[0]
    idle = after[1] - before[1]
    return max(0.0, min(1.0, 1.0 - idle / total))

class PerfStat:
    def __init__(self, worker, events):
        self.tmp = tempfile.TemporaryDirectory(prefix="hpca-final-perf-")
        folder = Path(self.tmp.name)
        self.ctl, self.ack, self.output = (folder / "ctl.fifo", folder / "ack.fifo", folder / "counts.csv")
        os.mkfifo(self.ctl)
        os.mkfifo(self.ack)
        self.ctl_fd = os.open(self.ctl, os.O_RDWR | os.O_NONBLOCK)
        self.ack_fd = os.open(self.ack, os.O_RDWR | os.O_NONBLOCK)
        args = ["perf", "stat", "--no-big-num", "--no-scale", "-x", ";",
                "-D", "-1", "-e", events, "--pid", str(worker.pid),
                "--control", f"fifo:{self.ctl},{self.ack}", "-o", str(self.output)]
        command_log(args, "perf stat")
        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE, text=True)
        self.finished = False

    def control(self, instruction):
        if self.proc.poll() is not None:
            error = self.proc.stderr.read()
            raise RuntimeError(f"perf exited before {instruction}: {error[-1000:]}")
        os.write(self.ctl_fd, (instruction + "\n").encode())
        if not select.select([self.ack_fd], [], [], 5)[0]:
            raise RuntimeError(f"perf control {instruction}: no acknowledgement")
        response = os.read(self.ack_fd, 256).strip(b"\x00\r\n\t ")
        if response != b"ack":
            raise RuntimeError(f"Unexpected perf ACK: {response!r}")

    def result(self):
        self.proc.send_signal(signal.SIGINT)
        _, error = self.proc.communicate(timeout=8)
        self.finished = True
        if not self.output.exists():
            raise RuntimeError(f"Missing perf stat output: {error[-800:]}")
        data = parse_stat(self.output.read_text())
        if not data["counts"]:
            raise RuntimeError(f"No valid perf counters: {self.output.read_text()[-1000:]} {error[-500:]}")
        return data

    def close(self):
        if not self.finished and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)
            try:
                self.proc.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.communicate()
        if self.proc.stderr and not self.proc.stderr.closed:
            self.proc.stderr.close()
        os.close(self.ctl_fd)
        os.close(self.ack_fd)
        self.tmp.cleanup()

def parse_stat(data):
    counts, running = {}, {}
    for line in data.splitlines():
        cols = line.split(";")
        if len(cols) < 5:
            continue
        event = cols[2].strip().split(":")[0]
        if event not in EVENT_NAMES:
            # Support perf's alternate cpu_core/event/ formatting.
            match = re.search(r"(?:^|/)(" + "|".join(re.escape(n) for n in EVENT_NAMES) + r")(?:/|$)", cols[2])
            if not match:
                continue
            event = match.group(1)
        try:
            count = float(cols[0].strip().replace(",", ""))
            percentage = float(cols[4].strip().replace("%", ""))
        except ValueError:
            continue
        if math.isfinite(count) and count >= 0:
            counts[event] = counts.get(event, 0) + count
            running[event] = min(running.get(event, 100.0), percentage)
    if counts and min(running.values(), default=0) < MIN_RUNNING:
        raise RuntimeError(f"Low perf counter running percentage: {running}")
    return {"counts": counts, "running_percent": running,
            "ipc": (counts["instructions"] / counts["cycles"]
                    if counts.get("cycles", 0) > 0 and counts.get("instructions", 0) > 0 else None)}

def measure(serial, cpus, specs, events=IPC_EVENTS, duration=MEASURE_MS, warm=WARM_MS, warm_calls=None):
    """Execute one or two jobs, with warmup excluded from controlled perf counters."""
    workers, profilers = [], []
    try:
        for job, cpu in specs:
            workers.append(Worker(serial, job, cpu))
        # Concurrent warm-up for paired jobs: send both before waiting.
        for w in workers:
            w.send(f"WARM_CALLS {warm_calls}" if warm_calls is not None else f"WARM {warm}")
        for w in workers:
            if not w.read().startswith("WARMED "):
                raise RuntimeError("Warm-up failed")
        for w in workers:
            profilers.append(PerfStat(w, events))
        # Allow PMU processes to initialize; do not include this in timing.
        time.sleep(0.10)
        for p in profilers:
            p.control("enable")
        target = time.monotonic_ns() + START_LEAD_NS
        idle_cpu = next((cpu for cpu in cpus if cpu not in [x[1] for x in specs]), None)
        idle_before = cpu_ticks(idle_cpu) if idle_cpu is not None else None
        for w in workers:
            w.send(f"RUN_AT {target} {duration}")
        responses = [w.read().split() for w in workers]
        idle_after = cpu_ticks(idle_cpu) if idle_cpu is not None else None
        for p in profilers:
            p.control("disable")
        counters = [p.result() for p in profilers]
        work = []
        for response in responses:
            if len(response) != 4 or response[0] != "DONE":
                raise RuntimeError(f"Invalid worker timing response: {response}")
            calls, elapsed, late = map(int, response[1:])
            if calls <= 0 or elapsed < duration * 950_000 or late > 25_000_000:
                raise RuntimeError(f"Suspicious timing: {response}")
            work.append({"calls": calls, "elapsed_ns": elapsed, "late_ns": late,
                         "start_ns": target + late, "end_ns": target + late + elapsed})
        overlap = 1.0
        if len(work) == 2:
            overlap_ns = max(0, min(work[0]["end_ns"], work[1]["end_ns"]) -
                             max(work[0]["start_ns"], work[1]["start_ns"]))
            overlap = overlap_ns / min(work[0]["elapsed_ns"], work[1]["elapsed_ns"])
            if overlap < 0.95:
                raise RuntimeError(f"Insufficient SMT overlap: {overlap:.4f}")
        result = {"slots": list(map(list, specs)), "events": events,
                  "duration_ms": duration, "overlap": overlap,
                  "idle_sibling_busy": idle_cpu_busy(idle_before, idle_after),
                  "jobs": {str(w.job): {**data, **elapsed}
                           for w, data, elapsed in zip(workers, counters, work)}}
        for w in workers:
            if result["jobs"][str(w.job)]["ipc"] is None and events == IPC_EVENTS:
                raise RuntimeError("Hardware instructions/cycles counters unavailable")
        return result
    finally:
        for p in profilers:
            p.close()
        for w in workers:
            w.close()

def median_positive(values, label):
    values = list(values)
    if not values or any(x is None or not math.isfinite(x) or x <= 0 for x in values):
        raise RuntimeError(f"Invalid {label} measurement series: {values}")
    return statistics.median(values)

def median_counters(rows, slot):
    keys = set.intersection(*(set(r["jobs"][str(slot)]["counts"]) for r in rows))
    return {k: statistics.median(r["jobs"][str(slot)]["counts"][k] for r in rows)
            for k in sorted(keys)}

def measurement_series(serial, cpus, specs, repeats, events=IPC_EVENTS,
                       duration=MEASURE_MS, warm=WARM_MS, warm_calls=None):
    """Acquire trials; never accept an obviously contaminated standalone run.

    Previous V8.1 had `attempt < 2` in the busy-sibling condition.  That
    incorrectly admitted a >15%-busy trial on the third/last attempt.
    """
    rows, warnings = [], []
    solo = len(specs) == 1
    max_attempts = SOLO_TRIES_PER_TRIAL if solo else 3
    for k in range(repeats):
        row, rejection = None, None
        for attempt in range(max_attempts):
            try:
                candidate = measure(serial, cpus, specs, events, duration, warm, warm_calls=warm_calls)
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                rejection = f"measurement error: {exc}"
                note(f"Retry {specs} {events} trial {k+1}/{repeats}: {rejection}")
                continue
            busy = candidate.get("idle_sibling_busy")
            if solo and (busy is None or busy > NOISY_SIBLING_LIMIT):
                rejection = ("idle sibling activity unavailable" if busy is None
                             else f"idle sibling busy {busy:.1%}")
                note(f"REJECT solo {specs} trial {k+1}/{repeats}, "
                     f"attempt {attempt+1}/{max_attempts}: {rejection}")
                continue  # Crucial: reject also on the LAST attempt.
            row = candidate
            if busy is not None and busy > 0.05:
                warnings.append(f"Idle sibling busy {busy:.1%} during {specs} trial {k+1}")
            break
        if row is None:
            raise RuntimeError(
                f"No uncontaminated measurement for {specs} trial {k+1}/{repeats} "
                f"after {max_attempts} attempts ({rejection}). "
                "SMT sibling may be occupied; rerun when the lab machine is idle."
            )
        rows.append(row)
    return rows, warnings

def relative_spread(values):
    """Conservative max-min relative to median, for transparent diagnostics."""
    return (max(values) - min(values)) / statistics.median(values)

def sample_memory(serial, cpus, job):
    """Use actual load-address sampling if perf mem supports it. Save errors/evidence.

    `perf mem -p` means 'physical addresses' on some perf versions; use --pid.
    """
    evidence = RESULTS / "memory"
    evidence.mkdir(parents=True, exist_ok=True)
    failures = []
    variants = [
        ["perf", "mem", "-t", "load", "record", "-U"],
        ["perf", "mem", "record", "-t", "load", "-U"],
    ]
    for attempt, prefix in enumerate(variants, 1):
        worker = Worker(serial, job, cpus[0])
        recorder = None
        data = evidence / f"job_{job}_try{attempt}.data"
        try:
            worker.send(f"WARM {WARM_MS}")
            if not worker.read().startswith("WARMED "):
                raise RuntimeError("Memory warm-up failed")
            args = prefix + ["-o", str(data), "--pid", str(worker.pid)]
            command_log(args, f"perf mem job {job}")
            recorder = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.PIPE, text=True)
            time.sleep(0.20)
            if recorder.poll() is not None:
                _, error = recorder.communicate(timeout=3)
                raise RuntimeError(f"perf mem exited before capture: {error[-1200:]}")
            target = time.monotonic_ns() + START_LEAD_NS
            worker.send(f"RUN_AT {target} {MEM_SAMPLE_MS}")
            response = worker.read()
            if not response.startswith("DONE "):
                raise RuntimeError(f"Invalid memory workload result: {response}")
            recorder.send_signal(signal.SIGINT)
            _, error = recorder.communicate(timeout=12)
            (evidence / f"job_{job}_perf_mem_stderr.txt").write_text(error)
            if recorder.returncode not in (0, 130, -signal.SIGINT):
                raise RuntimeError(f"perf mem returned {recorder.returncode}: {error[-900:]}")
            if not data.exists() or data.stat().st_size < 100:
                raise RuntimeError("perf mem produced no usable data file")
            cmd = ["perf", "script", "-i", str(data)]
            command_log(cmd, f"decode memory samples job {job}")
            decoded = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
            if decoded.returncode != 0:
                raise RuntimeError(f"perf script failed: {decoded.stderr[-900:]}")
            samples = [line for line in decoded.stdout.splitlines() if line.strip() and not line.startswith("#")]
            (evidence / f"job_{job}_sample_excerpt.txt").write_text("\n".join(samples[:80]) + "\n")
            # perf script already decoded real memory samples; the optional
            # per-job "perf mem report" is not required by the assignment.
            mem_levels = None
            return {"method": "perf mem load-address sampling", "command": shlex.join(args),
                    "samples": len(samples), "data_file": str(data.relative_to(RESULTS)),
                    "memory_level_report": mem_levels,
                    "error": None, "warnings": [] if samples else ["No decoded load samples"]}
        except (RuntimeError, subprocess.TimeoutExpired, OSError) as exc:
            failures.append(str(exc))
        finally:
            if recorder is not None and recorder.poll() is None:
                recorder.send_signal(signal.SIGINT)
                try:
                    recorder.communicate(timeout=3)
                except subprocess.TimeoutExpired:
                    recorder.kill()
                    recorder.communicate()
            worker.close()
    # An event-driven sample of generic cache misses is less informative than
    # a true sampled load address. Be explicit; never mislabel it as perf mem.
    worker = Worker(serial, job, cpus[0])
    recorder = None
    data = evidence / f"job_{job}_cache_samples.data"
    try:
        worker.send(f"WARM {WARM_MS}")
        worker.read()
        args = ["perf", "record", "-e", "cache-misses:u", "-c", "1000",
                "-o", str(data), "--pid", str(worker.pid)]
        command_log(args, f"perf record fallback job {job}")
        recorder = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, text=True)
        time.sleep(0.18)
        if recorder.poll() is not None:
            _, error = recorder.communicate(timeout=3)
            raise RuntimeError(f"generic sampling failed: {error[-900:]}")
        target = time.monotonic_ns() + START_LEAD_NS
        worker.send(f"RUN_AT {target} {MEM_SAMPLE_MS}")
        response = worker.read()
        if not response.startswith("DONE "):
            raise RuntimeError("Generic sampling worker failed")
        recorder.send_signal(signal.SIGINT)
        _, error = recorder.communicate(timeout=12)
        if not data.exists() or data.stat().st_size < 100:
            raise RuntimeError(f"No generic sampled data: {error[-700:]}")
        cmd = ["perf", "script", "-i", str(data)]
        command_log(cmd, f"decode generic samples job {job}")
        decoded = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
        if decoded.returncode != 0:
            raise RuntimeError(f"Generic sample decoding failed: {decoded.stderr[-700:]}")
        samples = [line for line in decoded.stdout.splitlines() if line.strip() and not line.startswith("#")]
        (evidence / f"job_{job}_sample_excerpt.txt").write_text("\n".join(samples[:80]) + "\n")
        return {"method": "generic cache-miss event sampling (NOT sampled load addresses)",
                "command": shlex.join(args), "samples": len(samples),
                "data_file": str(data.relative_to(RESULTS)),
                "warnings": failures + ["Hardware load-address sampling unavailable; cache-miss samples are a fallback"]}
    except (RuntimeError, subprocess.TimeoutExpired, OSError) as exc:
        return {"method": "unavailable", "samples": 0, "data_file": None,
                "warnings": failures + ["Generic fallback failed: " + str(exc)]}
    finally:
        if recorder is not None and recorder.poll() is None:
            recorder.send_signal(signal.SIGINT)
            try:
                recorder.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                recorder.kill()
                recorder.communicate()
        worker.close()
