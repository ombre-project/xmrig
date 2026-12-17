#!/usr/bin/env python3.15
# /// script
# requires-python = ">=3.15"
# dependencies = []
# ///
# Test runner of ombre-xmrig, version 1. Standard library only.
# Its runner, start lines, logs and hang detection are those of Ombre's own tests/ombre/run-tests.py.
#
# Runs ombre-xmrig's checks from its source folder. Before every test it prints one start line,
#     === HH:MM:SS <relative path> ===        (at most 100 characters)
# and after it one result line with the time it took and its peak memory. Every line a test prints goes, with
# the time it arrived, straight into build/logs/<mode>.txt. A test that prints nothing for --stall minutes, or
# runs longer than --limit minutes, is stopped together with every process it started.
#
# The checks mine on copies of a private Ombre testnet that tests/ombre/ombre_testnet.py builds once in
# build/testnet-chain, with Ombre's programs: --ombre names an Ombre source folder whose programs are built in
# build/release/bin.
#
# Modes:
#   selftest  proves on this machine that start lines, logging and hang detection work (about 10 s)
#   chain     builds the test chain, unless build/testnet-chain/chain.json says it is there: block 1, the testnet
#             claims block, mined through ombred's calc_pow RPC (about a minute on 2 cores)
#   checks    the regression checks in tests/ombre/, against build/ombre-xmrig and the test chain
#
# Results: build/logs/<mode>-summary.txt (one line per test, with its time and peak memory) and
# build/logs/<mode>-failures.txt (the output of every test that did not pass).
# Exit code: 0 when every test passed, 1 when any did not, 130 after Ctrl+C.
#
# Run from ombre-xmrig's source folder:
#   python3.15 tests/ombre/run-tests.py --ombre <Ombre source folder> <mode>   (or: uv run --python 3.15 ...)
import sys

if sys.version_info < (3, 15):
    sys.exit(f"run-tests.py needs Python 3.15 or newer; this is Python {sys.version.split()[0]}.")

import argparse, fnmatch, os, queue, re, shutil, signal, subprocess, threading, time
from dataclasses import dataclass, field
from pathlib import Path

LOGS = Path("build/logs")
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")             # colour codes in the programs' log lines
WIDTH = 100                                         # longest start line
CHECKS_FOLDER = "tests/ombre"                       # the checks, beside this runner
CHECKS = ("commit-4.3-check.py",)                   # newest first
CHAIN_BUILDER = f"{CHECKS_FOLDER}/ombre_testnet.py"
PASSED = ("PASS", "SKIP")


@dataclass(slots=True)
class Test:
    name: str                       # what selects the test: Suite.test, a core test, a CTest name, a script
    path: str                       # relative path of the file or folder that holds it
    status: str = ""                # PASS FAIL SKIP STALLED LIMIT CRASHED STOPPED NOT-RUN
    seconds: float = 0.0
    peak_mb: float | None = None
    output: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return self.path if self.name == self.path else f"{self.path} {self.name}"


def start_line(label: str) -> str:
    stamp = time.strftime("%H:%M:%S")
    room = WIDTH - len(f"=== {stamp}  ===")
    if len(label) > room:
        label = "..." + label[len(label) - room + 3:]
    return f"=== {stamp} {label} ==="


def signal_group(pgid: int, sig: int) -> bool:
    try:
        os.killpg(pgid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def exit_status(rc: int) -> str:
    if rc < 0:
        try:
            return f"CRASHED({signal.Signals(-rc).name})"
        except ValueError:
            return f"CRASHED(signal {-rc})"
    return f"CRASHED(exit {rc})"


def scratch_home(mode: str) -> dict:
    """An environment whose HOME is a fresh, empty folder in build/, so the tests write nothing to ~."""
    home = Path("build/test-home") / mode
    shutil.rmtree(home, ignore_errors=True)
    home.mkdir(parents=True)
    return dict(os.environ, HOME=str(home.resolve()))


def globs_match(name: str, only: str, skip: str) -> bool:
    keep = not only or any(fnmatch.fnmatchcase(name, g) for g in only.split(":") if g)
    return keep and not any(fnmatch.fnmatchcase(name, g) for g in skip.split(":") if g)


class Runner:
    def __init__(self, mode: str, stall_min: float, limit_min: float, echo: bool, grace: float = 30.0):
        LOGS.mkdir(parents=True, exist_ok=True)
        self.mode, self.echo, self.grace = mode, echo, grace
        self.stall, self.limit = stall_min * 60, limit_min * 60
        self.log = open(LOGS / f"{mode}.txt", "w", encoding="utf-8", errors="replace")
        self.tests: list[Test] = []
        self.notes: list[str] = []
        self.begun = time.monotonic()
        self.test_started = self.last_output = self.begun
        self.pgid = 0                                   # process group of the running child
        self.peak = self.max_peak = 0.0                 # peak memory of the last child and of all, in MB

    # --- output -------------------------------------------------------------------------------
    def say(self, text: str, *, stamp: bool = True, show: bool = True) -> None:
        self.log.write(f"[{time.strftime('%H:%M:%S')}] {text}\n" if stamp else text + "\n")
        self.log.flush()
        if show:
            print(text, flush=True)

    def begin(self, test: Test) -> None:
        test.seconds = 0.0
        self.test_started = time.monotonic()
        self.say(start_line(test.label), stamp=False)

    def end(self, test: Test, status: str, seconds: float | None = None) -> None:
        test.status = status
        test.seconds = time.monotonic() - self.test_started if seconds is None else seconds
        peak = "" if test.peak_mb is None else f"  {test.peak_mb:,.0f} MB"
        self.say(f"    {status} {test.seconds:.2f} s{peak}")

    # --- one child process --------------------------------------------------------------------
    def child(self, cmd: list[str], on_line, env: dict | None = None) -> tuple[int, str, float]:
        """Runs cmd in its own session. Every output line is logged, then given to on_line.
        Returns (exit code, why it was killed: "" or STALLED or LIMIT, peak memory in MB)."""
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                env=env, start_new_session=True)
        self.pgid = proc.pid
        lines: queue.SimpleQueue = queue.SimpleQueue()

        def read() -> None:
            for raw in iter(proc.stdout.readline, b""):
                lines.put(raw)
            lines.put(None)

        threading.Thread(target=read, daemon=True).start()
        self.last_output = self.test_started = time.monotonic()
        why, killed_at, exited_at = "", 0.0, 0.0
        while True:
            try:
                raw = lines.get(timeout=1)
            except queue.Empty:
                now = time.monotonic()
                if not why:
                    if now - self.last_output > self.stall:
                        why = "STALLED"
                    elif now - self.test_started > self.limit:
                        why = "LIMIT"
                    if why:
                        killed_at = now
                        self.say(f"    no output for {now - self.last_output:.0f} s" if why == "STALLED"
                                 else f"    running for {now - self.test_started:.0f} s", show=False)
                        signal_group(proc.pid, signal.SIGTERM)
                elif now - killed_at > self.grace:
                    signal_group(proc.pid, signal.SIGKILL)
                    if now - killed_at > self.grace + 10:
                        break                       # a process outside the group still holds the pipe
                if self.reap(proc):                 # exited, yet something it started keeps the pipe open
                    exited_at = exited_at or now
                    if now - exited_at > 5:
                        signal_group(proc.pid, signal.SIGKILL)
                        if now - exited_at > 10:
                            break
                continue
            if raw is None:
                break
            self.last_output = time.monotonic()
            text = ANSI.sub("", raw.decode("utf-8", "replace")).rstrip("\r\n")
            self.say(text, show=self.echo)
            on_line(text)
        deadline = time.monotonic() + self.grace
        while not self.reap(proc):
            if time.monotonic() > deadline:
                signal_group(proc.pid, signal.SIGKILL)
            time.sleep(0.1)
        peak = self.peak
        if signal_group(proc.pid, 0):              # the child is gone, but something it started is not
            self.notes.append(f"{' '.join(map(str, cmd))[:80]}: left processes running; they were stopped")
            self.say("    left processes running; stopping them", show=True)
            signal_group(proc.pid, signal.SIGTERM)
            time.sleep(2)
            signal_group(proc.pid, signal.SIGKILL)
        self.pgid = 0
        return proc.returncode, why, peak

    def reap(self, proc: subprocess.Popen) -> bool:
        """Collects the exit code and peak memory of proc once it has ended; True when it has."""
        if proc.returncode is not None:
            return True
        pid, status, usage = os.wait4(proc.pid, os.WNOHANG)
        if not pid:
            return False
        proc.returncode = os.waitstatus_to_exitcode(status)
        self.peak = usage.ru_maxrss / 1024             # kB -> MB; includes the processes it waited for
        self.max_peak = max(self.max_peak, self.peak)
        return True

    def stop_child(self) -> None:
        if self.pgid:
            signal_group(self.pgid, signal.SIGTERM)
            time.sleep(2)
            signal_group(self.pgid, signal.SIGKILL)

    # --- results -------------------------------------------------------------------------------
    def report(self) -> int:
        for t in self.tests:
            if not t.status:
                t.status = "NOT-RUN"
        bad = [t for t in self.tests if t.status not in PASSED]
        counts: dict[str, int] = {}
        for t in self.tests:
            key = t.status.split("(")[0]
            counts[key] = counts.get(key, 0) + 1
        took = time.monotonic() - self.begun
        total = (f"TOTAL {len(self.tests)} tests: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
                 + f"; {int(took // 60)} min {int(took % 60)} s; peak memory {self.max_peak:,.0f} MB")
        with open(LOGS / f"{self.mode}-summary.txt", "w", encoding="utf-8") as f:
            for t in self.tests:
                peak = "" if t.peak_mb is None else f"{t.peak_mb:7,.0f} MB"
                f.write(f"{t.status:<18} {t.seconds:9.2f} s {peak:>10}  {t.label}\n")
            for note in self.notes:
                f.write(f"NOTE {note}\n")
            f.write(total + "\n")
        with open(LOGS / f"{self.mode}-failures.txt", "w", encoding="utf-8") as f:
            for t in bad:
                f.write(f"=== {t.status} {t.label} ===\n")
                f.write("\n".join(t.output[-200:]) + "\n\n")   # the last 200 lines of each
        self.say("")
        for note in self.notes:
            self.say(f"NOTE {note}")
        for t in bad:
            self.say(f"{t.status:<18} {t.label}")
        self.say(total)
        self.say(f"Logs: {LOGS}/{self.mode}.txt, {LOGS}/{self.mode}-summary.txt, {LOGS}/{self.mode}-failures.txt")
        self.log.close()
        return 0 if not bad else 1


# --- unit_tests (GoogleTest) ---------------------------------------------------------------------


def run_each(r: Runner, tests: list[Test], command, judge, env: dict | None = None, before=None, finish=None) -> int:
    r.tests = tests
    current: Test | None = None
    try:
        for t in tests:
            current = t
            if before is not None and not before(t):
                continue
            r.begin(t)
            rc, why, peak = r.child(command(t), t.output.append, env)
            t.peak_mb = peak
            r.end(t, why or judge(rc, t))
            current = None
    except KeyboardInterrupt:
        r.stop_child()
        if current is not None and not current.status:
            r.end(current, "STOPPED")
        r.notes.append("stopped with Ctrl+C")
        r.report()
        return 130
    if finish is not None:
        finish()
    return r.report()


def ombre_args(args) -> list[str]:
    return ["--ombre", str(args.ombre), "--ombre-bin", str(args.ombre_bin), "--chain", args.chain]


def run_chain(args) -> int:
    r = Runner("chain", args.stall, args.limit, True)
    if (Path(args.chain) / "chain.json").is_file():
        r.say(f"The test chain is in {args.chain}; delete that folder to build it again.", stamp=False)
    test = Test(CHAIN_BUILDER, CHAIN_BUILDER)
    env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1")
    return run_each(r, [test], lambda t: [sys.executable, CHAIN_BUILDER, *ombre_args(args)],
                    lambda rc, t: "PASS" if rc == 0 and any(s.startswith("CHAIN READY") for s in t.output)
                    else "FAIL", env)


def run_checks(args) -> int:
    if not (Path(args.chain) / "chain.json").is_file():
        sys.exit(f"The test chain is not built in {args.chain}: run this runner's chain mode first.")
    if not Path(args.miner).is_file():
        sys.exit(f"{args.miner} not found: build ombre-xmrig first.")
    scripts = [f"{CHECKS_FOLDER}/{c}" for c in CHECKS if globs_match(c, args.only or "", args.skip or "")]
    tests = [Test(s, s) for s in scripts]
    r = Runner("checks", args.stall, args.limit, True)
    r.say(f"{len(tests)} check scripts against {args.miner} and the chain in {args.chain}; "
          f"stall {args.stall:g} min, limit {args.limit:g} min each", stamp=False)

    def present(t: Test) -> bool:
        if Path(t.name).is_file():
            return True
        r.begin(t)
        r.end(t, "MISSING", 0.0)
        return False

    env = dict(scratch_home("checks"), PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1")
    home = Path(env["HOME"])

    def leftovers() -> None:                # a check should write only into its own temporary folder
        if left := sorted(p.name for p in home.iterdir()):
            r.notes.append(f"the checks wrote into their home folder {home}: {', '.join(left)}")

    return run_each(r, tests, lambda t: [sys.executable, t.name, *ombre_args(args), "--miner", args.miner],
                    lambda rc, t: "PASS" if rc == 0 else "FAIL", env, before=present, finish=leftovers)


def run_selftest(args) -> int:
    py = sys.executable
    cases = [
        ("selftest/pass.py", "print('one'); print('two')", "PASS"),
        ("selftest/fail.py", "print('about to fail'); raise SystemExit(1)", "FAIL"),
        ("selftest/hang.py", "import time; print('before the hang', flush=True); time.sleep(120)", "STALLED"),
        ("selftest/ignores-sigterm.py",
         "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('stubborn', flush=True); "
         "time.sleep(120)", "STALLED"),
        ("selftest/leaves-a-process.py",
         "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], "
         "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); print('started a process')", "PASS"),
        ("selftest/no-newline.py", "import sys, time; sys.stdout.write('half a line'); sys.stdout.flush(); "
         "time.sleep(120)", "STALLED"),
    ]
    r = Runner("selftest", 2 / 60, 1, False, grace=2.0)
    r.say("Six small programs; they are meant to end PASS, FAIL, STALLED, STALLED, PASS, STALLED.", stamp=False)
    tests = [Test(name, name) for name, _, _ in cases]
    code = {name: src for name, src, _ in cases}
    run_each(r, tests, lambda t: [py, "-c", code[t.name]], lambda rc, t: "PASS" if rc == 0 else "FAIL")
    problems = [f"{t.name}: {t.status}, expected {want}" for t, (_, _, want) in zip(tests, cases) if t.status != want]
    log = (LOGS / "selftest.txt").read_text()
    for text in ("before the hang", "stubborn", "half a line"):
        if text not in log:
            problems.append(f"the line {text!r} is missing from {LOGS}/selftest.txt")
    if not any("left processes running" in n for n in r.notes):
        problems.append("the process left behind by leaves-a-process.py was not noticed")
    if subprocess.run(["pgrep", "-f", r"time\.sleep\(120\)"], capture_output=True).returncode == 0:
        problems.append("a selftest process is still running")
    lengths = [len(line) for line in log.splitlines() if line.startswith("=== ")]
    if not lengths or max(lengths) > WIDTH:
        problems.append(f"a start line is longer than {WIDTH} characters")
    long_label = "tests/unit_tests/" + "x" * 150 + ".cpp Suite.test"
    if len(start_line(long_label)) != WIDTH or not start_line(long_label).endswith("Suite.test ==="):
        problems.append("long start lines are not cut to 100 characters")
    print()
    print("\n".join(problems) if problems else "SELFTEST PASSED: start lines, logging, hang detection and cleanup work")
    return 1 if problems else 0



def main() -> int:
    p = argparse.ArgumentParser(description="Runs ombre-xmrig's checks with a start line per test and hang "
                                "detection.")
    p.add_argument("mode", choices=["selftest", "chain", "checks"])
    p.add_argument("--ombre", help="Ombre's source folder, with its programs built in build/release/bin "
                   "(chain and checks)")
    p.add_argument("--ombre-bin", help="Ombre's programs (default <Ombre source>/build/release/bin)")
    p.add_argument("--chain", default="build/testnet-chain", help="the test chain (default build/testnet-chain)")
    p.add_argument("--miner", default="build/ombre-xmrig", help="the miner (default build/ombre-xmrig)")
    p.add_argument("--only", help="run only checks matching these globs, separated by ':'")
    p.add_argument("--skip", help="leave out checks matching these globs, separated by ':'")
    p.add_argument("--stall", type=float, default=10, help="minutes without output before a test is stopped (10)")
    p.add_argument("--limit", type=float, default=120, help="minutes one test may run (120)")
    args = p.parse_args()
    if not Path("src/donate.h").is_file() or not Path(CHAIN_BUILDER).is_file():
        sys.exit("Run this from ombre-xmrig's source folder.")
    if args.mode != "selftest":
        if not args.ombre:
            sys.exit("--ombre is needed: Ombre's source folder, with its programs built in build/release/bin.")
        args.ombre = Path(args.ombre).expanduser().resolve()
        args.ombre_bin = (Path(args.ombre_bin).expanduser() if args.ombre_bin
                          else args.ombre / "build" / "release" / "bin").resolve()
        if not (args.ombre_bin / "ombred").is_file() or not (args.ombre / "utils/ombre/block1.py").is_file():
            sys.exit(f"{args.ombre} is not an Ombre source folder with its programs built in {args.ombre_bin}.")
    return {"selftest": run_selftest, "chain": run_chain, "checks": run_checks}[args.mode](args)


if __name__ == "__main__":
    sys.exit(main())
