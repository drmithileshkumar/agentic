"""Tests for what decides whether a logged result can be used in the paper.

Needs no Lean server and no API. Run from anywhere:
    python harness/tests/test_validity.py

Contract under test:
  a Lean restart in mid-proof rebuilds the proof state, replaying accepted tactics
  PROVED needs the assembled proof to compile, without extra axioms
  a warning that mentions "error" is not a failed tactic; an error is
  match arms and wrapped lines written at the tactic's own column reach Lean
  an API outage stops the batch, stays out of the pass rate, and is re-run by resume
  resume keeps finished proofs and sets unusable attempts aside
  an NVIDIA key goes to NVIDIA when nothing else is configured
  Mathlib is imported once per server, and again after a restart
  invented library lemmas are recognised from Lean's own message
"""
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
for var in ("QWEN_BASE_URL", "QWEN_MODEL", "QWEN_API_KEY"):
    os.environ.pop(var, None)
os.environ["NVIDIA_API_KEY"] = "test-key"

from lean_interact import Command
from lean_interact.interface import LeanError

import classify_failures
import harness.batch_runner as batch_runner
import harness.lean_agent as lean_agent
import run_proofs
from harness.lean_env import MathlibEnv
from harness.logger import ProofLogger

failed = 0


def check(label, ok, got=""):
    global failed
    failed += not ok
    print("  %s  %s  %s" % ("PASS" if ok else "FAIL", label, "" if ok else got))


THEOREM = "theorem t (p : Prop) (hp : p) : p := by sorry"


class Server:
    """Proof states die with the server, as they do in the real REPL."""

    def __init__(self, axioms="'t' depends on axioms: [propext]", final_error=None):
        self.states, self.alive, self.log = {}, True, []
        self.axioms, self.final_error = axioms, final_error

    def is_alive(self):
        return self.alive

    def restart(self):
        self.alive, self.states = True, {}

    def _state(self, value):
        self.states[len(self.states)] = value
        return len(self.states) - 1

    def run(self, cmd, timeout=None):
        if isinstance(cmd, Command):
            self.log.append(cmd.cmd)
            if "sorry" in cmd.cmd:
                return NS(sorries=[NS(proof_state=self._state(()), goal="⊢ p")], messages=[], env=0)
            messages = [NS(severity="info", data=self.axioms)]
            if self.final_error:
                messages = [NS(severity="error", data=self.final_error)]
            return NS(sorries=[], messages=messages, env=0)
        self.log.append(cmd.tactic)
        if cmd.proof_state not in self.states:
            return LeanError(message="Unknown proof state.")
        if cmd.tactic == "hang":
            self.alive = False
            raise TimeoutError("killed")
        done = self.states[cmd.proof_state] + (cmd.tactic,)
        new = self._state(done)
        if "have" in done and "exact h" in done:
            return NS(proof_status="Completed", proof_state=new, goals=[], messages=[], sorries=[])
        return NS(proof_status="Incomplete: open goals remain", proof_state=new, goals=["⊢ p"],
                  messages=[NS(severity="warning", data="unused variable `h_error`")], sorries=[])


def agent(server, tactics, tmp):
    a = lean_agent.LeanAgentHarness.__new__(lean_agent.LeanAgentHarness)
    a._server, a._env, a.recheck, a._echo = server, None, True, False
    a.max_steps, a._last_exchange = len(tactics), {}
    a.logger = ProofLogger(str(Path(tmp) / "p.jsonl"), echo=False)
    script = iter(tactics)
    a._get_tactic = lambda goal, history: (next(script), 1)
    return a


with tempfile.TemporaryDirectory() as tmp:
    print("Case 1: a tactic timeout in mid-proof")
    server = Server()
    result = agent(server, ["have", "hang", "exact h"], tmp).prove(THEOREM)
    check("the next correct tactic still proves it", result.outcome == "PROVED", result)
    check("the accepted tactic was replayed", server.log.count("have") == 2, server.log)
    check("a warning naming `h_error` is progress", result.tactic_outcomes.get("advanced") == 1, result)

    print("Case 2: the final check")
    for server, want in (
        (Server(), "PROVED"),
        (Server(axioms="'t' does not depend on any axioms"), "PROVED"),
        (Server(axioms="'t' depends on axioms: [propext,\n t._native.native_decide.ax_1_1]"),
         "FAILED_NONSTANDARD_AXIOM"),
        (Server(final_error="type mismatch"), "FAILED_RECHECK"),
    ):
        got = agent(server, ["have", "exact h"], tmp).prove(THEOREM).outcome
        check("final check -> %s" % want, got == want, got)

print("Case 3: extraction")
for text in ("induction n with\n| zero => simp\n| succ n ih => simp [ih]",
             "cases h with\n| inl h => exact Or.inr h\n| inr h => exact Or.inl h",
             "calc a = b := by simp\n_ = c := by ring",
             "nlinarith [sq_nonneg (a - b),\nsq_nonneg (b - c)]"):
    got = lean_agent._extract_tactic(text)
    check("kept whole: %r" % text.splitlines()[0], got == text, repr(got))
got = lean_agent._extract_tactic("by_cases h : x = 0\n· simp [h]\n· field_simp")
check("first of several tactics", got == "by_cases h : x = 0", repr(got))


class Batch:
    """Stands in for the harness; writes the done event a real one would."""
    script: list = []
    attempted: list = []

    def __init__(self, **kwargs):
        pass

    def prove(self, theorem, log_path=None, meta=None):
        outcome = Batch.script.pop(0)
        Batch.attempted.append(theorem)
        log = ProofLogger(log_path, echo=False)
        log.done("id-" + theorem, theorem, result=outcome, total_steps=1)
        return lean_agent.ProofResult("id-" + theorem, theorem, outcome, 1, 1, 1, {}, [])


print("Case 4: outage, pass rate, resume")
original, batch_runner.LeanAgentHarness = batch_runner.LeanAgentHarness, Batch
try:
    with tempfile.TemporaryDirectory() as tmp:
        names = ["t%d" % i for i in range(10)]
        Batch.script = ["PROVED", "FAILED_BUDGET_EXHAUSTED"] + ["FAILED_CONNECTIVITY_OUTAGE"] * 8
        batch_runner.BatchRunner("x", tmp, echo=False).run(names)
        summary = json.loads((Path(tmp) / "summary.json").read_text(encoding="utf-8"))
        check("the batch stopped after five lost theorems", len(Batch.attempted) == 7, Batch.attempted)
        check("pass rate is over usable theorems", summary["pass_rate"] == 0.5, summary["pass_rate"])
        check("the five are reported", summary["infrastructure_failures"] == 5)

        (Path(tmp) / "proof_0002.jsonl").write_text('{"event": "start"}\n{"event": "st', encoding="utf-8")
        Batch.attempted, Batch.script = [], ["PROVED"] * 9
        batch_runner.BatchRunner("x", tmp, echo=False).run(names, resume=True)
        summary = json.loads((Path(tmp) / "summary.json").read_text(encoding="utf-8"))
        check("only the finished proof is kept", Batch.attempted == names[1:], Batch.attempted)
        check("the summary covers all ten in order",
              [r["theorem"] for r in summary["per_proof"]] == names, summary["per_proof"])
        check("one readable log per theorem", len(list(Path(tmp).glob("proof_*.jsonl"))) == 10)
        check("replaced attempts are kept aside", len(list(Path(tmp).glob("superseded_*.jsonl"))) == 6)
finally:
    batch_runner.LeanAgentHarness = original

print("Case 5: the key goes to the right provider")
model, label = run_proofs.resolve_provider(run_proofs.DEFAULT_MODEL)
check("default is Nemotron on NVIDIA",
      model.startswith("nvidia/nemotron") and label == "NVIDIA NIM"
      and os.environ["QWEN_BASE_URL"] == run_proofs.NVIDIA_BASE_URL, (model, label))

print("Case 6: one import per server")


class Repl:
    def __init__(self):
        self.imports, self.live = 0, False

    def run(self, cmd, timeout=None):
        if cmd.env is None:
            self.imports, self.live = self.imports + 1, True
            return NS(env=0, messages=[])
        return NS(env=1, messages=[], sorries=[]) if self.live else LeanError(message="Unknown environment.")


repl = Repl()
env = MathlibEnv(repl)
for _ in range(3):
    env.run("import Mathlib\n\n" + THEOREM, timeout=1)
check("three theorems, one import", repl.imports == 1, repl.imports)
repl.live = False
env.run("import Mathlib\n\n" + THEOREM, timeout=1)
check("imported again after a restart", repl.imports == 2, repl.imports)

print("Case 7: invented lemmas")
for message, want in (("Unknown constant `Nat.fake_lemma`", True), ("Unknown identifier `mul_fake`", True),
                      ("Unknown identifier `h_pos`", False), ("Unknown identifier `x`", False)):
    got = bool(classify_failures.invented_names({"lean_messages": [message]}))
    check("%s -> %s" % (message, want), got == want)

print("ALL PASS" if not failed else "FAILED: %d" % failed)
sys.exit(bool(failed))
