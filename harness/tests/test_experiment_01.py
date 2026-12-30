"""Tests for experiment 1 (experiments/01_baseline). No Lean server or API needed.

    python harness/tests/test_experiment_01.py
"""
import json
import os
import random
import sys
import tempfile
from collections import Counter
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "experiments" / "01_baseline")]
os.environ.setdefault("NVIDIA_API_KEY", "test-key")

import analyze_baseline as analyze
import run
from draw_problems import MISGRADED, draw
from harness.lean_agent import (INFRASTRUCTURE_RESULTS, LIBRARY_SEARCH_RE, LeanAgentHarness, LeanError,
                                ProofResult, _library_names)
from harness.paths import CANDIDATES
from harness.problems import Problem, load_manifest
from labels import LABELS, label_step
from settings import PROBLEMS_FILE

failed = 0


def check(label, ok, got=""):
    global failed
    failed += not ok
    print("  %s  %s  %s" % ("PASS" if ok else "FAIL", label, "" if ok else got))


def step(message, tactic="exact x", outcome="error"):
    return {"event": "step", "outcome": outcome, "tactic": tactic, "lean_messages": [message]}


print("Case 1: the frozen theorem list")
problems = run.load_problems()
check("300 different theorems", len({p.id for p in problems}) == 300)
check("50 in each tier and source", set(Counter((p.tier, p.source) for p in problems).values()) == {50})
check("the trial covers every tier and source", len({(p.tier, p.source) for p in problems[:6]}) == 6)
check("no misgraded theorem", not MISGRADED & {p.name for p in problems})
check("the list can be drawn again", draw(load_manifest(CANDIDATES)) == PROBLEMS_FILE.read_text().split())

print("Case 2: labels, on messages Lean 4.33.0-rc1 really gives")
for message, tactic, want in [
    ("Unknown constant `Nat.no_such`", "exact Nat.no_such h", "invented_name"),
    ("Unknown identifier `continuous_iff_isOpen.mpr`", "exact continuous_iff_isOpen.mpr h", "invented_name"),
    ("Unknown identifier `mul_right_inv`", "rw [mul_right_inv]", "outdated_name"),
    ("Unknown identifier `h_main`", "exact h_main", "missing_hypothesis"),
    ("Invalid field `foo`: The environment does not contain `Nat.foo`, so", "exact a.foo", "invented_name"),
    ("Lean error:\n<input>:1:1: unknown tactic", "Thus we are done", "not_a_tactic"),
    ("Lean error:\n<input>:1:0: expected tactic", "theorem foo : True := trivial", "not_a_tactic"),
    ("Lean error:\nType mismatch\n  h\nhas type\n  a = b\nbut is expected to have type\n  b = a", "exact h", "wrong_type"),
    ("Lean error:\nTactic `rewrite` failed: Did not find an occurrence of the pattern", "rw [h]", "tactic_failed"),
    ("Lean error:\n`simp` made no progress", "simp", "tactic_failed"),
    ("Lean error:\ninternal exception abortTactic", "rw [h]", "other"),
    ("rejected before Lean: the tactic contains `sorry`/`admit`, which", "have h : p := by sorry", "skip_attempt"),
    ("LLM returned an empty tactic after retries", "", "no_answer"),
    ("The Lean server did not respond in time (timeout=120s) and is now killed.", "decide", "timeout"),
    ("(deterministic) timeout at `whnf`, maximum number of heartbeats", "simp", "timeout"),
]:
    got = label_step(step(message, tactic))[0]
    check(f"{want}: {message[:45]!r}", got == want, got)
check("an accepted tactic has no label", label_step(step("", outcome="advanced")) == (None, []))
check("no effect", label_step(step("", outcome="no_progress"))[0] == "no_effect")

print("Case 3: library search")
for t, hit in [("exact?", 1), ("apply? using h", 1), ("rw?", 1), ("have := by exact?", 1), ("hint", 1),
               ("exact h", 0), ("simp? [h]", 0), ("exact hint_lemma", 0), ("exact Foo.hint", 0)]:
    check(f"{t!r} is {'refused' if hit else 'allowed'}", bool(LIBRARY_SEARCH_RE.search(t)) == bool(hit))
h = LeanAgentHarness.__new__(LeanAgentHarness)
h.allow_library_search = False
check("refused before Lean, with a reason", h._apply_tactic("exact?", 0)[0] == "rejected")

print("Case 4: names Lean's interface hides")
check("dotted and underscored names", _library_names("rw [Nat.foo, ← bar_baz, h]") == ["Nat.foo", "bar_baz"])
check("names the tactic introduces are skipped",
      _library_names("have h_a : p := by\n  intro x_1\n  exact h_a.trans x_1") == [])
check("comments are skipped", _library_names("simp -- by foo_bar") == [])


class Lean:
    def run(self, cmd, timeout=None):
        name = cmd.tactic.split("@")[1]
        if name == "Nat.real":
            return LeanError(message="Lean error:\nType mismatch")
        return NS(messages=[NS(data=f"Unknown constant `{name}`")])


h._server = Lean()
hidden = ["Lean error:\ninternal exception abortTactic"]
check("only the unknown one is reported",
      h._hidden_unknown_names("rw [Nat.real, Nat.fake]", 0, hidden) == ["Unknown constant `Nat.fake`"])
check("nothing is asked when Lean already said it",
      h._hidden_unknown_names("rw [Nat.fake]", 0, ["Unknown constant `Nat.fake`"]) == [])

print("Case 4b: a goal closed with an error is not proved")
closed = NS(messages=[NS(severity="error", data="Unknown constant `Nat.fake`")], proof_status="Completed",
            proof_state=1, goals=[], sorries=[])
h._server = NS(run=lambda cmd, timeout=None: closed)
check("the model is told, and can go on", h._apply_tactic("simp [h, Nat.fake]", 0)[:2] == ("error", ["Unknown constant `Nat.fake`"]))
closed.messages = [NS(severity="warning", data="unused variable")]
check("a warning does not matter", h._apply_tactic("simp", 0)[0] == "proved")

print("Case 5: rate limit")
now = [0.0]
limit = run.RateLimiter(3, clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))
times = []
for _ in range(7):
    limit()
    times.append(now[0])
check("three a minute", times == [0, 0, 0, 60, 60, 60, 120], times)

print("Case 6: workers, outages and continuing")
toy = [Problem(f"p{i}", f"n{i}", "EMH"[i % 3], "", "toy", f"theorem n{i} : True") for i in range(10)]


class Fake:
    def __init__(self, result="PROVED"):
        self.result, self._server, self._env = result, NS(kill=lambda: None, restart=lambda: None), NS(forget=lambda: None)

    def prove(self, theorem, log_path, meta):
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        done = {"event": "done", "proof_id": "x", "theorem": theorem, "result": self.result, "total_steps": 1,
                "total_llm_calls": 1, "total_lean_calls": 1, "tactic_outcomes": {}, "tactics_used": []}
        Path(log_path).write_text(json.dumps({**meta, **done}) + "\n", encoding="utf-8")
        return ProofResult("x", theorem, self.result, 1, 1, 1, {}, [])


quiet = lambda *a: None
with tempfile.TemporaryDirectory() as tmp:
    todo = run.pending(tmp, toy, 3)
    out, why = run.run_attempts(tmp, todo, 4, lambda: Fake("FAILED_CONNECTIVITY_OUTAGE"), 30, quiet)
    check("an outage stops the run", why is not None and sum(out.values()) < 10, (why, out))
    check("and nothing is lost", len(run.pending(tmp, toy, 3)) == 30)
    out, why = run.run_attempts(tmp, run.pending(tmp, toy, 3), 4, Fake, 30, quiet)
    check("every attempt is made once", out["PROVED"] == 30 and why is None)
    check("nothing is left", run.pending(tmp, toy, 3) == [])
    attempts = analyze.load(tmp, {})
    check("set-aside attempts are not analysed", len(attempts) == 30, len(attempts))
    a = {"settings": {"x": 1}, "problem_ids": [], "model": "m", "manifest": {"sha256": ""}, "created": "", "git": {},
         "lean": {"toolchain": "", "mathlib_rev": ""}, "harness_version": "1"}
    check("a new run is recorded", run.record_run(tmp, a) is None)
    check("the same run continues", run.record_run(tmp, a) is None)
    check("a changed setting is refused", "settings" in (run.record_run(tmp, {**a, "settings": {"x": 2}}) or ""))

    old = Path(tmp) / "old" / "proof_0001.jsonl"
    old.parent.mkdir()
    old.write_text("\n".join(json.dumps(e) for e in (
        {"event": "step", "step": 1, "theorem": "t", **step("Unknown identifier `foo_bar`", "exact foo_bar", "advanced")},
        {"event": "done", "theorem": "t", "result": "PROVED"})), encoding="utf-8")
    result = analyze.analyse(analyze.load(old.parent, {}))
    check("a name Lean could not find, logged as accepted, is noticed", result["misscored"] == [1, 1], result["misscored"])
    check("and the report says so", "Do not quote" in analyze.report({"old": result}, None))
    check("a sound run carries no warning", analyze.misscored(attempts) == [0, 0])

print("Case 7: the main comparison")
check("infrastructure results agree with the harness", analyze.INFRASTRUCTURE == set(INFRASTRUCTURE_RESULTS))


def attempts(sticky, n=120, seed=1):
    rng, out = random.Random(seed), []
    for i in range(n):
        base, labels = rng.choice([0.05, 0.3, 0.6]), []
        for _ in range(12):
            p = min(base + (sticky if labels and labels[-1] == "invented_name" else 0), 1)
            labels.append("invented_name" if rng.random() < p else "tactic_failed")
        out.append(NS(theorem=str(i // 3), steps=[{"label": l} for l in labels]))
    return out


analyze.RESAMPLES = 300
none, some = (analyze.persistence(attempts(s), {"invented_name"}) for s in (0, 0.3))
check("theorems that differ do not fake an effect", abs(none["effect"]) < 0.06 and none["difference"] > 0.1, none)
check("a real effect is found", some["p"] < 0.01 and some["interval"][0] > 0, some)
share = sum(analyze.persistence(attempts(0, 30, s), {"invented_name"})["p"] < 0.05 for s in range(40)) / 40
check("false alarms stay near 5%", share <= 0.15, share)
check("kappa", analyze.kappa(list("aabb"), list("aabb"))[1] == 1 and abs(analyze.kappa(list("aabb"), list("abab"))[1]) < 1e-9)
check("every label is described", set(LABELS) >= {"invented_name", "other"})

print("\n%s" % ("ALL PASS" if not failed else f"{failed} FAILED"))
sys.exit(1 if failed else 0)
