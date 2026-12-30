"""Run experiment 1.

    python experiments/01_baseline/run.py --check                 test the setup
    python experiments/01_baseline/run.py --model ultra --trial   6 theorems and a time estimate
    python experiments/01_baseline/run.py --model ultra           the full run
    python experiments/01_baseline/run.py --model lightning

The same command continues a run that was stopped: finished attempts are kept,
and attempts that were cut off or lost to an outage are made again.
"""
import argparse
import json
import queue
import sys
import threading
import time
from collections import Counter, deque
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(Path(__file__).resolve().parent)]

from filelock import FileLock, Timeout

import run_proofs                                   # loads .env and knows the providers
from harness.batch_runner import load_finished, set_aside
from harness.lean_agent import INFRASTRUCTURE_RESULTS, LeanAgentHarness
from harness.paths import CANDIDATES, LOG_DIR, PROJECT_DIR, pin_lean_toolchain
from harness.problems import load_manifest, select
from harness.run_record import (RUN_CONFIG_NAME, LeanMismatchError, build_run_config,
                                enforce_lean_match, write_run_config)
from settings import MODELS, PROBLEMS_FILE, REPEATS, SETTINGS, SYSTEM_PROMPT, TRIAL_SIZE

STOP_AFTER = 5            # infrastructure failures in a row, over all workers
RESTART_LEAN_EVERY = 25   # attempts; Lean keeps every proof state it has seen
TIERS = {"E": "Easy", "M": "Medium", "H": "Hard"}


class RateLimiter:
    """Allow at most *per_minute* calls in any 60 seconds, shared by all workers."""

    def __init__(self, per_minute, clock=time.monotonic, sleep=time.sleep):
        self.per_minute, self.clock, self.sleep = per_minute, clock, sleep
        self.sent, self.lock = deque(), threading.Lock()

    def __call__(self):
        while True:
            with self.lock:
                now = self.clock()
                while self.sent and now - self.sent[0] >= 60:
                    self.sent.popleft()
                if len(self.sent) < self.per_minute:
                    self.sent.append(now)
                    return
                wait = 60 - (now - self.sent[0])
            self.sleep(max(wait, 0.05))


def load_problems():
    ids = PROBLEMS_FILE.read_text(encoding="utf-8").split()
    return select(load_manifest(CANDIDATES), ids=ids)


def attempt_path(run_dir, repeat, index):
    return Path(run_dir) / f"repeat_{repeat}" / f"proof_{index:04d}.jsonl"


def pending(run_dir, problems, repeats):
    """Attempts still to make, repeat by repeat. Unusable ones are set aside."""
    todo = []
    for repeat in range(1, repeats + 1):
        for index, problem in enumerate(problems, start=1):
            path = attempt_path(run_dir, repeat, index)
            if path.exists():
                if load_finished(path) is not None:
                    continue
                set_aside(path)
            todo.append((repeat, index, problem))
    return todo


def make_harness(model, limiter):
    s = dict(SETTINGS)
    return LeanAgentHarness(
        project_dir=str(PROJECT_DIR), log_path=str(Path(LOG_DIR) / "01_baseline" / "unused.jsonl"),
        model=model, system_prompt=SYSTEM_PROMPT, echo=False, retry_delay=20.0,
        before_call=limiter, **s)


def close(harness):
    try:
        harness._server.kill()
    except Exception:
        pass


def run_attempts(run_dir, todo, workers, new_harness, total, report=print):
    """Work through *todo* with *workers* harnesses. Returns the outcomes and why it stopped."""
    jobs = queue.Queue()
    for job in todo:
        jobs.put(job)
    lock, stop = threading.Lock(), threading.Event()
    state = {"streak": 0, "done": total - len(todo), "reason": None}
    outcomes = Counter()

    def halt(reason):
        with lock:
            state["reason"] = state["reason"] or reason
        stop.set()

    def work(harness):
        try:
            made = 0
            while not stop.is_set():
                try:
                    repeat, index, problem = jobs.get_nowait()
                except queue.Empty:
                    return
                if harness is None:
                    harness = new_harness()
                elif made and made % RESTART_LEAN_EVERY == 0:
                    harness._server.restart()
                    harness._env.forget()
                path = attempt_path(run_dir, repeat, index)
                started = time.monotonic()
                result = harness.prove(problem.theorem, log_path=str(path),
                                       meta={**problem.meta(), "repeat": repeat})
                made += 1
                with lock:
                    outcomes[result.outcome] += 1
                    state["done"] += 1
                    lost = result.outcome in INFRASTRUCTURE_RESULTS - {"FAILED_ELABORATION"}
                    state["streak"] = state["streak"] + 1 if lost else 0
                    report(f"[{state['done']}/{total}] {TIERS[problem.tier]:<6} {problem.name[:40]:<40} "
                           f"repeat {repeat}  {result.outcome}  {result.total_steps} steps  "
                           f"{time.monotonic() - started:.0f}s")
                    down = state["streak"] >= STOP_AFTER
                if down:
                    halt(f"{STOP_AFTER} attempts in a row were lost to the API or Lean")
        except Exception as exc:
            halt(f"a worker crashed: {type(exc).__name__}: {exc}")
        finally:
            if harness is not None:
                close(harness)

    # The first harness is built alone: it may have to build Lean's REPL.
    first = new_harness() if todo else None
    threads = [threading.Thread(target=work, args=(first if k == 0 else None,), daemon=True)
               for k in range(min(workers, len(todo)))]
    for t in threads:
        t.start()
    try:
        while any(t.is_alive() for t in threads):
            for t in threads:
                t.join(0.2)
    except KeyboardInterrupt:
        halt("stopped by you")
        report("\nStopping. Attempts in progress will be made again next time.")
    return outcomes, state["reason"]


def comparable(config):
    return {
        "settings": config["settings"], "problems": config["problem_ids"], "model": config["model"],
        "problem manifest": config["manifest"]["sha256"], "Lean": config["lean"]["toolchain"],
        "Mathlib": config["lean"]["mathlib_rev"], "harness version": config["harness_version"],
    }


def record_run(run_dir, config):
    """Write the run record, or check that the run it continues is the same one."""
    path = Path(run_dir) / RUN_CONFIG_NAME
    if not path.exists():
        write_run_config(run_dir, config)
        return None
    old = json.loads(path.read_text(encoding="utf-8"))
    changed = [k for k, v in comparable(config).items() if comparable(old)[k] != v]
    if changed:
        return ("%s was started with a different %s, so it cannot be continued.\n"
                "Rename that folder to keep it, then start again." % (run_dir, " and ".join(changed)))
    old.setdefault("continued", []).append({"at": config["created"], "git": config["git"]})
    write_run_config(run_dir, old)
    return None


def attempt_seconds(run_dir):
    """{tier: [seconds]} for the finished attempts, from their own timestamps."""
    from datetime import datetime
    out = {}
    for path in Path(run_dir).glob("repeat_*/proof_*.jsonl"):
        events = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
        if len(events) > 1 and events[-1]["event"] == "done":
            a, b = (datetime.fromisoformat(events[i]["timestamp"]) for i in (0, -1))
            out.setdefault(events[-1].get("tier"), []).append((b - a).total_seconds())
    return out


def estimate(run_dir, problems, workers):
    seconds = attempt_seconds(run_dir)
    if set(seconds) != set("EMH"):
        return "No estimate: the trial has no finished attempt in some tier."
    counts = Counter(p.tier for p in problems)
    total = REPEATS * sum(counts[t] * sum(s) / len(s) for t, s in seconds.items())
    return (f"Estimate for the full run: {total / 3600 / workers:.0f} hours with {workers} workers. "
            f"It rests on {sum(map(len, seconds.values()))} attempts, so expect it to be off by a factor of two.")


def check():
    """Test every part of the setup and say plainly what is wrong."""
    import openai
    import os
    from lean_interact import LeanREPLConfig, LeanServer, LocalProject
    from harness.lean_env import MathlibEnv
    from harness.run_record import lean_environment
    ok = True

    def line(good, text):
        nonlocal ok
        ok = ok and good
        print(("  OK    " if good else "  FAIL  ") + text)

    print("Models")
    for model in MODELS.values():
        run_proofs.resolve_provider(model)
        client = openai.OpenAI(api_key=os.environ["QWEN_API_KEY"], base_url=os.environ["QWEN_BASE_URL"])
        started = time.monotonic()
        try:
            client.chat.completions.create(
                model=model, max_tokens=2000, timeout=300,
                messages=[{"role": "user", "content": "Reply with the word ready."}],
                temperature=SETTINGS["temperature"], top_p=SETTINGS["top_p"],
                extra_body={"chat_template_kwargs": {"enable_thinking": SETTINGS["thinking"]}})
            line(True, f"{model} answered in {time.monotonic() - started:.0f}s")
        except Exception as exc:
            line(False, f"{model}: {type(exc).__name__}: {str(exc)[:200]}")

    print("Lean")
    env = lean_environment(PROJECT_DIR)
    line(env["matches_benchmark"], f"{env['toolchain']}, Mathlib {str(env['mathlib_rev'])[:10]} at {PROJECT_DIR}"
         + ("" if env["matches_benchmark"] else " -- not the version this experiment needs, see the README"))
    if not env["matches_benchmark"]:
        return False
    server = LeanServer(LeanREPLConfig(project=LocalProject(directory=str(PROJECT_DIR)), verbose=False))
    lean = MathlibEnv(server)

    def errors(text):
        resp = lean.run(text, timeout=900)
        return [m.data for m in getattr(resp, "messages", []) if m.severity == "error"] or (
            [resp.message] if hasattr(resp, "message") else [])

    good = errors("import Mathlib\n\ntheorem t (a b : ℤ) : (a + b) * (a - b) = a^2 - b^2 := by ring")
    line(not good, "a correct proof is accepted" + "".join(good)[:200])
    bad = " ".join(errors("import Mathlib\n\ntheorem t : (1:ℕ) ≤ 2 := by exact Nat.no_such_lemma_here"))
    line("unknown" in bad.lower(), "an invented lemma is reported as unknown")
    problems = load_problems()
    print(f"  checking {len(problems)} statements, a few minutes")
    broken = [p.name for p in problems if errors(p.theorem)]
    line(not broken, f"{len(problems) - len(broken)} of {len(problems)} statements are read by Lean"
         + (": problems with " + ", ".join(broken) if broken else ""))
    server.kill()
    return ok


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="test the key, the models and Lean, then stop")
    ap.add_argument("--model", choices=sorted(MODELS))
    ap.add_argument("--trial", action="store_true", help=f"only {TRIAL_SIZE} theorems, once each")
    ap.add_argument("--workers", type=int, default=4, help="attempts running at the same time (default 4)")
    ap.add_argument("--calls-per-minute", type=int, default=30, help="limit over all workers (default 30)")
    args = ap.parse_args()
    if args.workers < 1 or args.calls_per_minute < 1:
        ap.error("--workers and --calls-per-minute must be at least 1")
    pin_lean_toolchain(PROJECT_DIR)
    if args.check:
        good = check()
        print("\nReady to run." if good else "\nNot ready. Fix the lines marked FAIL.")
        return 0 if good else 1
    if not args.model:
        ap.error("choose --model ultra or --model lightning, or --check")

    everything = load_problems()
    problems, repeats = (everything[:TRIAL_SIZE], 1) if args.trial else (everything, REPEATS)
    api_model, provider = run_proofs.resolve_provider(MODELS[args.model])
    config = build_run_config(
        experiment="01_baseline_trial" if args.trial else "01_baseline",
        model=MODELS[args.model], provider=provider,
        settings={**SETTINGS, "repeats": repeats, "system_prompt": SYSTEM_PROMPT},
        project_dir=PROJECT_DIR, candidates_path=CANDIDATES, problems=problems,
        sampling={"mode": "frozen list", "source": PROBLEMS_FILE.name})
    try:
        enforce_lean_match(config)
    except LeanMismatchError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    run_dir = Path(LOG_DIR) / "01_baseline" / (args.model + ("_trial" if args.trial else ""))
    run_dir.mkdir(parents=True, exist_ok=True)
    try:
        with FileLock(str(run_dir / "running.lock"), timeout=0):
            if problem := record_run(run_dir, config):
                print(f"ERROR: {problem}", file=sys.stderr)
                return 2
            if config["git"]["dirty"]:
                print("WARNING: the code has uncommitted changes, so this run cannot be tied to a commit.")
            total = repeats * len(problems)
            todo = pending(run_dir, problems, repeats)
            print(f"{MODELS[args.model]}: {len(todo)} of {total} attempts to make, {args.workers} workers\n"
                  f"Logs: {run_dir}\nStarting Lean. The first start can take several minutes.")
            limiter = RateLimiter(args.calls_per_minute)
            outcomes, reason = run_attempts(run_dir, todo, args.workers,
                                            lambda: make_harness(api_model, limiter), total)
            left = len(pending(run_dir, problems, repeats))
    except Timeout:
        print(f"ERROR: this run is already going in another terminal ({run_dir}).", file=sys.stderr)
        return 2
    print("\n" + ", ".join(f"{k} {v}" for k, v in outcomes.most_common()))
    if reason:
        print(f"Stopped early: {reason}.")
    if left:
        print(f"{left} attempts are still to be made. Run the same command again to continue.")
        return 1
    print("All attempts are finished.")
    print(estimate(run_dir, everything, args.workers) if args.trial else
          "Next: python experiments/01_baseline/analyze_baseline.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
