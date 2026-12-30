"""Tests for the shared foundation: problem sampling, the run record, problem
metadata in the logs, and the switchable sorry policy.

Needs no Lean server and no API. Run from anywhere:
    python harness/tests/test_foundation.py

Contract under test:
  the tracked manifest loads, with unique ids and the documented tier sizes
  the same tiers, limit and seed always give the same problems in the same order
  a different seed gives a different draw; stratified draws are balanced
  the manifest fingerprint does not depend on line endings
  run_config.json records code, settings, Lean environment and problem ids
  a Lean or Mathlib mismatch stops the run unless explicitly allowed
  every log event of a manifest problem carries its id, name, tier and domain
  summary.json reports pass rates per tier
  sorry_policy="reject" refuses sorry before Lean; "allow" sends it to Lean
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from harness import __version__, batch_runner
from harness.batch_runner import BatchRunner
from harness.lean_agent import LeanAgentHarness, ProofResult
from harness.logger import ProofLogger
from harness.paths import BENCHMARK_DIR, CANDIDATES
from harness.problems import Problem, load_manifest, manifest_sha256, select, tier_counts
from harness.run_record import (LeanMismatchError, build_run_config, enforce_lean_match,
                                lean_environment, write_run_config)

passed = failed = 0


def check(label, condition):
    global passed, failed
    if condition:
        passed += 1
        print("  PASS  " + label)
    else:
        failed += 1
        print("  FAIL  " + label)


def raises(exc_type, fn):
    try:
        fn()
    except exc_type:
        return True
    return False


def toy_manifest(tmp, crlf=False):
    rows = []
    for tier, n in (("E", 10), ("M", 6), ("H", 2)):
        for i in range(n):
            rows.append({"id": f"{tier.lower()}{i}", "name": f"thm_{tier}_{i}", "tier": tier,
                         "domain": "ALG", "source_dataset": "toy",
                         "statement": f"theorem thm_{tier}_{i} : True"})
    rows.append({"id": "blank", "name": "no_statement", "tier": "E", "statement": ""})
    path = Path(tmp) / ("crlf.jsonl" if crlf else "lf.jsonl")
    newline = "\r\n" if crlf else "\n"
    path.write_bytes(newline.join(json.dumps(r) for r in rows).encode("utf-8") + newline.encode())
    return path


def main():
    tmp = tempfile.mkdtemp()

    print("Case 1: the tracked manifest")
    real = load_manifest(CANDIDATES)
    check("837 problems", len(real) == 837)
    check("tier sizes 310/378/149", tier_counts(real) == {"E": 310, "M": 378, "H": 149})
    check("ids unique", len({p.id for p in real}) == len(real))
    check("theorem wraps the statement for the REPL",
          real[0].theorem == "import Mathlib\n\n%s := by sorry" % real[0].statement)
    check("fingerprint is 64 hex chars", len(manifest_sha256(CANDIDATES)) == 64)

    print("Case 2: loading")
    lf = toy_manifest(tmp)
    toy = load_manifest(lf)
    check("entries without a statement are dropped", len(toy) == 18)
    check("file order kept", [p.id for p in toy[:3]] == ["e0", "e1", "e2"])
    check("missing manifest raises", raises(FileNotFoundError, lambda: load_manifest(Path(tmp) / "nope.jsonl")))
    dup = Path(tmp) / "dup.jsonl"
    dup.write_text('{"id":"a","statement":"theorem a : True"}\n{"id":"a","statement":"theorem b : True"}\n',
                   encoding="utf-8")
    check("duplicate id raises", raises(ValueError, lambda: load_manifest(dup)))

    print("Case 3: fingerprint ignores line endings")
    check("LF and CRLF checkouts agree", manifest_sha256(lf) == manifest_sha256(toy_manifest(tmp, crlf=True)))
    other = Path(tmp) / "other.jsonl"
    other.write_text(lf.read_text(encoding="utf-8").replace("thm_E_0 : True", "thm_E_0 : False"), encoding="utf-8")
    check("a changed statement changes it", manifest_sha256(lf) != manifest_sha256(other))

    print("Case 4: seeded sampling")
    a = select(toy, tiers=["Easy"], limit=5, seed=0)
    b = select(toy, tiers=["Easy"], limit=5, seed=0)
    c = select(toy, tiers=["Easy"], limit=5, seed=1)
    check("same seed, same problems, same order", [p.id for p in a] == [p.id for p in b])
    check("different seed, different draw", [p.id for p in a] != [p.id for p in c])
    check("only the requested tier", all(p.tier == "E" for p in a))
    check("no repeats", len({p.id for p in a}) == 5)
    check("one tier defaults to random, not file order",
          [p.id for p in select(real, tiers=["Easy"], limit=50, seed=0)] != [p.id for p in real if p.tier == "E"][:50])
    check("mode first is file order", [p.id for p in select(toy, tiers=["Easy"], limit=3, mode="first")] == ["e0", "e1", "e2"])
    check("no limit returns the whole tier in file order", [p.id for p in select(toy, tiers=["Medium"])] == ["m%d" % i for i in range(6)])
    check("limit above the pool returns the pool", len(select(toy, tiers=["Hard"], limit=99)) == 2)
    check("unknown tier raises", raises(ValueError, lambda: select(toy, tiers=["Trivial"], limit=1)))
    check("unknown mode raises", raises(ValueError, lambda: select(toy, limit=3, mode="best")))

    print("Case 5: stratified sampling")
    s = select(toy, limit=6, seed=0)
    check("all tiers defaults to stratified, equal shares", tier_counts(s) == {"E": 2, "M": 2, "H": 2})
    check("remainder goes to the earlier tiers", tier_counts(select(toy, limit=5, seed=0)) == {"E": 2, "M": 2, "H": 1})
    check("a small tier's shortfall is redistributed", tier_counts(select(toy, limit=12, seed=0)) == {"E": 5, "M": 5, "H": 2})
    check("grouped Easy, Medium, Hard", [p.tier for p in s] == ["E", "E", "M", "M", "H", "H"])
    big = select(real, limit=150, seed=0)
    check("150 from the real manifest is 50 per tier", tier_counts(big) == {"E": 50, "M": 50, "H": 50})
    check("and is reproducible", [p.id for p in big] == [p.id for p in select(real, limit=150, seed=0)])

    print("Case 6: selecting by id")
    by_id = select(toy, ids=["h1", "e3", "thm_M_2"])
    check("ids keep the given order; names are accepted", [p.id for p in by_id] == ["h1", "e3", "m2"])
    check("unknown id raises", raises(KeyError, lambda: select(toy, ids=["zzz"])))
    check("a run can be repeated from its recorded ids", [p.id for p in select(toy, ids=[p.id for p in a])] == [p.id for p in a])

    print("Case 7: run record")
    config = build_run_config(
        experiment="test", model="some/model", provider="Nowhere",
        settings={"max_steps": 15, "sorry_policy": "reject"},
        project_dir=BENCHMARK_DIR, candidates_path=lf, problems=a,
        sampling={"mode": "random", "seed": 0, "limit": 5}, argv=["run_proofs.py", "--limit", "5"])
    out = write_run_config(Path(tmp) / "run", config)
    loaded = json.loads(out.read_text(encoding="utf-8"))
    check("written as run_config.json", out.name == "run_config.json")
    check("problem ids recorded in order", loaded["problem_ids"] == [p.id for p in a])
    check("manifest fingerprint recorded", loaded["manifest"]["sha256"] == manifest_sha256(lf))
    check("harness version recorded", loaded["harness_version"] == __version__)
    check("settings and sampling recorded", loaded["settings"]["max_steps"] == 15 and loaded["sampling"]["seed"] == 0)
    check("git state has commit, branch, dirty", set(loaded["git"]) == {"commit", "branch", "dirty"})
    check("tier counts recorded", loaded["tier_counts"] == {"E": 5, "M": 0, "H": 0})
    env = lean_environment(BENCHMARK_DIR)
    check("benchmark pins a toolchain and a Mathlib revision", bool(env["toolchain"]) and bool(env["mathlib_rev"]))
    check("benchmark matches itself", env["matches_benchmark"] is True)
    check("a project with no pins does not match", lean_environment(tmp)["matches_benchmark"] is False)

    print("Case 7b: a Lean or Mathlib mismatch stops the run")

    def config_for(project_dir):
        return build_run_config(experiment="test", model="m", provider="p", settings={},
                                project_dir=project_dir, candidates_path=lf, problems=a,
                                sampling={"mode": "random"}, argv=[])

    good = config_for(BENCHMARK_DIR)
    enforce_lean_match(good)
    check("matching project passes, override not recorded", good["lean"]["mismatch_allowed"] is False)
    enforce_lean_match(good, allow=True)
    check("the flag on a matching project records nothing", good["lean"]["mismatch_allowed"] is False)

    wrong_toolchain = Path(tmp) / "wrong_toolchain"
    wrong_toolchain.mkdir()
    (wrong_toolchain / "lean-toolchain").write_text("leanprover/lean4:v4.99.0\n", encoding="utf-8")
    (wrong_toolchain / "lake-manifest.json").write_text(
        (BENCHMARK_DIR / "lake-manifest.json").read_text(encoding="utf-8"), encoding="utf-8")
    wrong_mathlib = Path(tmp) / "wrong_mathlib"
    wrong_mathlib.mkdir()
    (wrong_mathlib / "lean-toolchain").write_text(
        (BENCHMARK_DIR / "lean-toolchain").read_text(encoding="utf-8"), encoding="utf-8")
    (wrong_mathlib / "lake-manifest.json").write_text(
        json.dumps({"packages": [{"name": "mathlib", "rev": "0" * 40}]}), encoding="utf-8")
    unbuilt = Path(tmp) / "no_pins"
    unbuilt.mkdir()

    for label, project in (("different toolchain", wrong_toolchain),
                           ("different Mathlib revision", wrong_mathlib),
                           ("project with no pin files", unbuilt)):
        check(label + " stops the run", raises(LeanMismatchError, lambda: enforce_lean_match(config_for(project))))
    try:
        enforce_lean_match(config_for(wrong_toolchain))
        message = ""
    except LeanMismatchError as exc:
        message = str(exc)
    check("the error names both versions and the override flag",
          "v4.99.0" in message and "v4.33.0-rc1" in message and "--allow-lean-mismatch" in message)
    overridden = config_for(wrong_mathlib)
    enforce_lean_match(overridden, allow=True)
    check("the override lets it through", overridden["lean"]["matches_benchmark"] is False)
    check("and is written into the run record", overridden["lean"]["mismatch_allowed"] is True)

    print("Case 8: problem metadata in every log event")
    log = Path(tmp) / "proof.jsonl"
    logger = ProofLogger(str(log), echo=False)
    logger.context = a[0].meta()
    logger.error("pid", "thm", detail="boom")
    logger.done("pid", "thm", result="FAILED_ELABORATION", total_steps=0)
    events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    check("error and done events both carry the tier", all(e["tier"] == "E" for e in events))
    check("and the problem id and name", all(e["problem_id"] == a[0].id and e["name"] == a[0].name for e in events))
    bare = Path(tmp) / "bare.jsonl"
    ProofLogger(str(bare), echo=False).error("pid", "thm", detail="boom")
    check("no context, no extra fields", "tier" not in json.loads(bare.read_text(encoding="utf-8")))

    print("Case 9: BatchRunner passes metadata and reports per tier")
    seen = []

    class FakeHarness:
        def __call__(self, **kwargs):
            self.kwargs = kwargs
            return self

        def prove(self, theorem, log_path=None, meta=None):
            seen.append((theorem, meta))
            outcome = "PROVED" if meta and meta["tier"] == "E" else "FAILED_BUDGET_EXHAUSTED"
            return ProofResult(proof_id="p", theorem=theorem, outcome=outcome, total_steps=1,
                               llm_calls=1, lean_calls=1, tactic_outcomes={}, tactics_used=[])

    fake = FakeHarness()
    original = batch_runner.LeanAgentHarness
    batch_runner.LeanAgentHarness = fake
    try:
        run_dir = Path(tmp) / "batch"
        runner = BatchRunner(project_dir="unused", log_dir=str(run_dir), echo=False,
                             sorry_policy="allow", temperature=0.0)
        problems = select(toy, limit=6, seed=0)
        runner.run(problems)
    finally:
        batch_runner.LeanAgentHarness = original
    check("harness receives the policy and temperature", fake.kwargs["sorry_policy"] == "allow" and fake.kwargs["temperature"] == 0.0)
    check("each proof gets its problem's theorem and metadata",
          [(t, m["problem_id"]) for t, m in seen] == [(p.theorem, p.id) for p in problems])
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    check("summary has per-tier pass rates",
          summary["by_tier"] == {"E": {"attempted": 2, "proved": 2, "infrastructure_failures": 0, "pass_rate": 1.0},
                                 "M": {"attempted": 2, "proved": 0, "infrastructure_failures": 0, "pass_rate": 0.0},
                                 "H": {"attempted": 2, "proved": 0, "infrastructure_failures": 0, "pass_rate": 0.0}})
    check("per-proof rows carry tier and problem id",
          [(r["tier"], r["problem_id"]) for r in summary["per_proof"]] == [(p.tier, p.id) for p in problems])

    print("Case 10: sorry policy")

    class Recorder:
        def __init__(self):
            self.sent = []

    def bare_agent(policy):
        agent = object.__new__(LeanAgentHarness)
        agent.sorry_policy = policy
        rec = Recorder()

        def lean_run(step, timeout=None):
            rec.sent.append(step.tactic)
            raise RuntimeError("stub REPL")
        agent._lean_run = lean_run
        agent._ensure_server_alive = lambda: True
        return agent, rec

    agent, rec = bare_agent("reject")
    outcome, _, _, _, lean_calls = agent._apply_tactic("have h : P := by sorry", 0)
    check("reject: refused before Lean, no Lean call", outcome == "rejected" and lean_calls == 0 and rec.sent == [])
    agent, rec = bare_agent("allow")
    outcome, _, _, _, lean_calls = agent._apply_tactic("have h : P := by sorry", 0)
    check("allow: the tactic reaches Lean", rec.sent == ["have h : P := by sorry"] and lean_calls == 1)
    check("default policy is reject", LeanAgentHarness.sorry_policy == "reject")
    check("Problem.meta has the five identifying fields",
          set(Problem(id="x", name="n", tier="E", domain="d", source="s", statement="t").meta())
          == {"problem_id", "name", "tier", "domain", "source"})

    print("\n%d passed, %d failed" % (passed, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
