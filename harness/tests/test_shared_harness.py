"""Tests for harness behaviour every experiment shares. No Lean server or API needed.

    python harness/tests/test_shared_harness.py
"""
import sys
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from harness.lean_agent import LeanAgentHarness

failed = 0


def check(label, ok, got=""):
    global failed
    failed += not ok
    print("  %s  %s  %s" % ("PASS" if ok else "FAIL", label, "" if ok else got))


def answers(**fields):
    reply = NS(**{"messages": [], "proof_status": "Completed", "proof_state": 1, "goals": [], "sorries": [], **fields})
    return NS(run=lambda cmd, timeout=None: reply)


h = LeanAgentHarness.__new__(LeanAgentHarness)

print("Case 1: a goal closed with an error is not proved")
h._server = answers(messages=[NS(severity="error", data="Unknown constant `Nat.fake`")])
check("scored as an error, with Lean's message", h._apply_tactic("simp [h, Nat.fake]", 0)[:2] == ("error", ["Unknown constant `Nat.fake`"]))
h._server = answers(messages=[NS(severity="warning", data="unused variable")])
check("a warning does not matter", h._apply_tactic("simp", 0)[0] == "proved")

print("Case 2: options that are off unless an experiment turns them on")
check("library search is allowed by default", h._apply_tactic("exact?", 0)[0] == "proved")
h.allow_library_search = False
check("and refused when turned off", h._apply_tactic("exact?", 0)[0] == "rejected")
check("hidden names are not looked up by default", h.report_hidden_names is False)
h._server = answers(messages=[NS(severity="error", data="Unknown constant `Nat.fake`")])
check("a hidden name is found when asked for",
      h._hidden_unknown_names("rw [Nat.fake]", 0, ["internal exception abortTactic"]) == ["Unknown constant `Nat.fake`"])

print("\n%s" % ("ALL PASS" if not failed else f"{failed} FAILED"))
sys.exit(1 if failed else 0)
