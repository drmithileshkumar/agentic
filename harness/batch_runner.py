"""
BatchRunner -- run many theorems through LeanAgentHarness and collect stats.

Usage
-----
    from harness import BatchRunner

    runner = BatchRunner(
        project_dir = "benchmark",
        log_dir     = "logs/batch_001/",
        model       = "qwen2.5-72b-instruct",
        max_steps   = 10,
    )
    results = runner.run(theorems)   # list[str]
    runner.print_summary(results)
    runner.save_summary(results)     # writes logs/batch_001/summary.json
"""

from __future__ import annotations

import json
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from .lean_agent import DEFAULT_MODEL, DEFAULT_RETRY_DELAY, LeanAgentHarness, ProofResult
from .problems import TIER_ORDER, Problem


# Abort the whole batch after this many consecutive proofs end FAILED_LLM_ERROR.
#
# This is a second, coarser layer above the per-proof circuit breaker in
# lean_agent.py. That one protects a single theorem; nothing protected the
# batch. In the 20260909_002719 run the NIM endpoint died at 16:59 and the
# runner cheerfully burned the remaining 23 theorems in 61 seconds, each failing
# in ~1s -- theorems that were never attempted in any meaningful sense and are
# now unusable without a full re-run. Stopping early leaves them intact.
MAX_CONSECUTIVE_PROOF_LLM_FAILURES = 5


class BatchRunner:
    """
    Runs a list of theorem strings through the harness one at a time,
    collecting per-proof and aggregate stats.

    Each proof gets its own JSONL log inside *log_dir*:
        logs/batch_001/proof_0001.jsonl
        logs/batch_001/proof_0002.jsonl
        ...
        logs/batch_001/summary.json

    Parameters
    ----------
    project_dir : str
    log_dir     : str   Directory for all output files.
    model       : str   Qwen model name.
    max_steps   : int   Per-proof tactic budget.
    echo        : bool  Print each step to stdout.
    """

    def __init__(
        self,
        project_dir: str,
        log_dir:     str  = "logs/batch/",
        model:       str  = DEFAULT_MODEL,
        max_steps:   int  = 10,
        echo:        bool = True,
        max_tokens:  int | None = None,
        retry_delay: float = DEFAULT_RETRY_DELAY,
        sorry_policy: str = "reject",
        temperature: float | None = None,
    ):
        self.sorry_policy = sorry_policy
        self.temperature  = temperature
        # Problem metadata per attempted theorem, aligned with the results
        # of the last run(); None for a bare theorem string.
        self._metas: list[dict | None] = []
        self.project_dir = project_dir
        self.log_dir     = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.model       = model
        self.max_steps   = max_steps
        self.echo        = echo
        # None means let the harness pick from the provider's base URL.
        self.max_tokens  = max_tokens
        # First connectivity-retry wait; see LeanAgentHarness.
        self.retry_delay = retry_delay

    # ------------------------------------------------------------------

    def run(self, theorems: list[str | Problem]) -> list[ProofResult]:
        """
        Attempt each theorem in *theorems* in order.

        An item is either a Problem from the manifest, whose id, name, tier
        and domain then go into every log event and into summary.json, or a
        bare theorem string ending in `by sorry`.

        A single LeanServer is built up front and reused across all proofs, so
        the multi-minute `import Mathlib` is paid once per batch rather than
        once per theorem. Each proof still gets its own JSONL file.

        Returns a list of ProofResult objects in the same order.
        """
        total = len(theorems)
        print(f"\n{'='*60}")
        print(f"BatchRunner: {total} theorems, model={self.model}, max_steps={self.max_steps}")
        print(f"Logs: {self.log_dir}")
        print(f"{'='*60}\n")

        results: list[ProofResult] = []
        self._metas = []

        # Build the harness -- and with it the LeanServer -- exactly once. The
        # server's first command pays for `import Mathlib`, which takes minutes;
        # constructing one per theorem would re-pay that on every proof.
        print("Starting Lean server (first `import Mathlib` takes several minutes)...")
        t_boot  = time.perf_counter()
        harness = LeanAgentHarness(
            project_dir = self.project_dir,
            log_path    = str(self.log_dir / "proof_0001.jsonl"),
            model       = self.model,
            max_steps   = self.max_steps,
            echo        = self.echo,
            max_tokens  = self.max_tokens,
            retry_delay = self.retry_delay,
            sorry_policy = self.sorry_policy,
            temperature  = self.temperature,
        )
        print(f"Lean server ready in {time.perf_counter() - t_boot:.1f}s\n")

        # Consecutive proofs whose result was FAILED_LLM_ERROR. Any other
        # outcome -- proved, budget exhausted, elaboration failure -- means the
        # endpoint answered, so the streak resets.
        consecutive_llm_failures = 0

        for idx, item in enumerate(theorems, start=1):
            if isinstance(item, Problem):
                theorem, meta = item.theorem, item.meta()
            else:
                theorem, meta = item, None
            log_path = self.log_dir / f"proof_{idx:04d}.jsonl"
            print(f"\n[{idx}/{total}] Starting proof {idx:04d}")
            print(f"  theorem: {theorem[:80]}{'...' if len(theorem) > 80 else ''}")

            t0     = time.perf_counter()
            if meta is None:
                result = harness.prove(theorem, log_path=str(log_path))
            else:
                result = harness.prove(theorem, log_path=str(log_path), meta=meta)
            self._metas.append(meta)
            elapsed = time.perf_counter() - t0

            results.append(result)
            status = "[PROVED]" if result.proved else f"[FAILED: {result.outcome}]"
            print(f"  [{status}] steps={result.total_steps}  "
                  f"llm={result.llm_calls}  lean={result.lean_calls}  "
                  f"time={elapsed:.1f}s")

            if result.outcome == "FAILED_LLM_ERROR":
                consecutive_llm_failures += 1
            else:
                consecutive_llm_failures = 0

            if consecutive_llm_failures >= MAX_CONSECUTIVE_PROOF_LLM_FAILURES:
                skipped = total - idx
                print(f"\n{'='*60}")
                print(f"Batch aborted: {consecutive_llm_failures} consecutive LLM "
                      f"failures -- endpoint likely down")
                print(f"  Stopped after proof {idx:04d} of {total}. "
                      f"{skipped} theorem(s) not attempted.")
                print(f"  Re-run once the endpoint recovers; the untouched "
                      f"theorems are still usable.")
                print(f"{'='*60}")
                break

        self.print_summary(results)
        self.save_summary(results)
        return results

    # ------------------------------------------------------------------

    def print_summary(self, results: list[ProofResult]) -> None:
        total   = len(results)
        proved  = sum(1 for r in results if r.proved)
        failed  = total - proved

        # aggregate tactic outcome counts across all proofs
        all_outcomes: dict[str, int] = defaultdict(int)
        for r in results:
            for outcome, count in r.tactic_outcomes.items():
                all_outcomes[outcome] += count

        avg_steps      = sum(r.total_steps for r in results) / total if total else 0
        avg_lean_norm  = sum(r.lean_calls_per_step for r in results) / total if total else 0
        avg_llm_norm   = sum(r.llm_calls_per_step  for r in results) / total if total else 0

        print(f"\n{'='*60}")
        print(f"BATCH SUMMARY -- {total} theorems")
        print(f"{'='*60}")
        print(f"  Proved:                {proved}/{total} ({100*proved//total if total else 0}%)")
        print(f"  Failed:                {failed}")
        print(f"  Avg steps/proof:       {avg_steps:.1f}")
        print(f"  Avg lean calls/step:   {avg_lean_norm:.2f}")
        print(f"  Avg llm  calls/step:   {avg_llm_norm:.2f}")
        print(f"\n  Tactic outcomes (all proofs):")
        for outcome, count in sorted(all_outcomes.items(), key=lambda x: -x[1]):
            print(f"    {outcome:<20} {count}")
        print(f"{'='*60}\n")

    def _meta_for(self, index: int) -> dict | None:
        return self._metas[index] if index < len(self._metas) else None

    def _by_tier(self, results: list[ProofResult]) -> dict:
        """Attempted, proved and pass rate per tier, for manifest problems."""
        out: dict[str, dict] = {}
        for tier in TIER_ORDER:
            outcomes = [r for i, r in enumerate(results)
                        if (self._meta_for(i) or {}).get("tier") == tier]
            if outcomes:
                proved = sum(1 for r in outcomes if r.proved)
                out[tier] = {"attempted": len(outcomes), "proved": proved,
                             "pass_rate": proved / len(outcomes)}
        return out

    def save_summary(self, results: list[ProofResult]) -> Path:
        """Write a machine-readable summary.json to log_dir."""
        total  = len(results)
        proved = sum(1 for r in results if r.proved)

        all_outcomes: dict[str, int] = defaultdict(int)
        for r in results:
            for outcome, count in r.tactic_outcomes.items():
                all_outcomes[outcome] += count

        summary = {
            "timestamp":          datetime.now(timezone.utc).isoformat(),
            "model":              self.model,
            "max_steps":          self.max_steps,
            "total_theorems":     total,
            "proved":             proved,
            "failed":             total - proved,
            "pass_rate":          proved / total if total else 0,
            "avg_steps":          sum(r.total_steps for r in results) / total if total else 0,
            "avg_lean_per_step":  sum(r.lean_calls_per_step for r in results) / total if total else 0,
            "avg_llm_per_step":   sum(r.llm_calls_per_step  for r in results) / total if total else 0,
            "tactic_outcomes":    dict(all_outcomes),
            "by_tier":            self._by_tier(results),
            "per_proof": [
                {
                    **(self._meta_for(i) or {}),
                    "proof_id":        r.proof_id,
                    "theorem":         r.theorem[:120],
                    "outcome":         r.outcome,
                    "total_steps":     r.total_steps,
                    "llm_calls":       r.llm_calls,
                    "lean_calls":      r.lean_calls,
                    "lean_per_step":   r.lean_calls_per_step,
                    "llm_per_step":    r.llm_calls_per_step,
                    "tactic_outcomes": r.tactic_outcomes,
                }
                for i, r in enumerate(results)
            ],
        }

        out = self.log_dir / "summary.json"
        out.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(f"Summary written to {out}")
        return out
