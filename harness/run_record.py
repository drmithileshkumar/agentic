"""
run_config.json: the record that makes a run reproducible and comparable.

Written into the run directory before the first theorem is attempted, so a
run that dies halfway still says what it was. It answers, for any directory
of logs: which code, which problems, which model, which settings.
"""

from __future__ import annotations

import json
import platform
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .paths import BENCHMARK_DIR, ROOT, read_toolchain
from .problems import Problem, manifest_sha256, tier_counts

RUN_CONFIG_NAME = "run_config.json"
ALLOW_MISMATCH_FLAG = "--allow-lean-mismatch"


class LeanMismatchError(RuntimeError):
    """The Lean project to run against is not the environment benchmark/ pins."""


def _git(*args: str) -> str | None:
    try:
        out = subprocess.run(["git", *args], cwd=ROOT, capture_output=True,
                             text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def git_state() -> dict:
    """Commit, branch and whether the working tree differs from the commit."""
    status = _git("status", "--porcelain")
    return {
        "commit": _git("rev-parse", "HEAD"),
        "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
        "dirty":  bool(status) if status is not None else None,
    }


def mathlib_rev(project_dir: Path | str) -> str | None:
    """The Mathlib commit the Lean project is locked to."""
    try:
        manifest = json.loads((Path(project_dir) / "lake-manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    for package in manifest.get("packages", []):
        if package.get("name") == "mathlib":
            return package.get("rev")
    return None


def lean_environment(project_dir: Path | str) -> dict:
    """Toolchain and Mathlib revision of *project_dir*, checked against benchmark/.

    `matches_benchmark` is False when the REPL would run against a different
    Lean or Mathlib than the one the manifest was validated with; statements
    can then fail to elaborate, or lemma names can differ, for reasons that
    have nothing to do with the model.
    """
    env = {
        "project_dir": str(project_dir),
        "toolchain":   read_toolchain(project_dir),
        "mathlib_rev": mathlib_rev(project_dir),
    }
    expected = (read_toolchain(BENCHMARK_DIR), mathlib_rev(BENCHMARK_DIR))
    env["matches_benchmark"] = (env["toolchain"], env["mathlib_rev"]) == expected
    return env


def enforce_lean_match(config: dict, allow: bool = False) -> None:
    """Refuse to run against a Lean or Mathlib other than the one benchmark/ pins.

    The manifest is validated against one toolchain and one Mathlib revision.
    Against any other, statements can fail to elaborate and lemma names can
    differ, and those failures would be counted as the model's. So a mismatch
    stops the run unless *allow* is set, and the override is written into the
    run record, where it marks the run as not comparable with the others.
    """
    lean = config["lean"]
    lean["mismatch_allowed"] = bool(allow) and not lean["matches_benchmark"]
    if lean["matches_benchmark"] or allow:
        return
    expected = lean_environment(BENCHMARK_DIR)
    raise LeanMismatchError(
        "The Lean project at %s does not match the benchmark.\n"
        "    toolchain: %s (benchmark pins %s)\n"
        "    Mathlib:   %s (benchmark pins %s)\n"
        "Point LEAN_PROJECT_DIR at a project built with the pinned versions, or build "
        "benchmark/ itself.\nTo run anyway, pass %s; the run record will then mark "
        "the run as not comparable."
        % (lean["project_dir"], lean["toolchain"], expected["toolchain"],
           lean["mathlib_rev"], expected["mathlib_rev"], ALLOW_MISMATCH_FLAG))


def build_run_config(
    *,
    experiment: str,
    model: str,
    provider: str,
    settings: dict,
    project_dir: Path | str,
    candidates_path: Path | str | None,
    problems: list[Problem],
    sampling: dict,
    argv: list[str] | None = None,
) -> dict:
    return {
        "schema":          1,
        "experiment":      experiment,
        "created":         datetime.now(timezone.utc).isoformat(),
        "harness_version": __version__,
        "git":             git_state(),
        "command":         list(sys.argv if argv is None else argv),
        "host":            {"name": platform.node(), "platform": platform.platform(),
                            "python": platform.python_version()},
        "model":           model,
        "provider":        provider,
        "settings":        settings,
        "lean":            lean_environment(project_dir),
        "manifest":        {
            "path":   str(candidates_path) if candidates_path else None,
            "sha256": manifest_sha256(candidates_path) if candidates_path else None,
        },
        "sampling":        sampling,
        "tier_counts":     tier_counts(problems),
        "problem_ids":     [p.id for p in problems],
    }


def write_run_config(run_dir: Path | str, config: dict) -> Path:
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    out = run_dir / RUN_CONFIG_NAME
    out.write_text(json.dumps(config, indent=2), encoding="utf-8")
    return out
