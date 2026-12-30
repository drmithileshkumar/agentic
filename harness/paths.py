"""
Where things live. Every script takes its paths from here, so one checkout
runs unchanged on a laptop and on the cluster.

Environment overrides
---------------------
    AGENTIC_CANDIDATES   problem manifest      (default benchmark/problems/candidates.jsonl)
    LEAN_PROJECT_DIR     built Lean project    (default: see default_project_dir)
    LEAN_LOG_DIR         run output root       (default logs/)

The problem manifest and the Lean project are separate on purpose. The
manifest is data and is versioned in this repository. The Lean project is
only an environment that provides `import Mathlib`; its multi-gigabyte
`.lake` build can live anywhere, as long as it pins the same toolchain and
Mathlib revision as benchmark/.
"""

from __future__ import annotations

import os
from pathlib import Path

ROOT          = Path(__file__).resolve().parents[1]
BENCHMARK_DIR = ROOT / "benchmark"
ENV_FILE      = ROOT / ".env"

# The Lean project the harness used before benchmark/ was tracked. It is a
# separate, untracked checkout on existing machines and may already be built.
LEGACY_PROJECT_DIR = ROOT / "MyMathlibProject"


def _from_env(var: str, default: Path) -> Path:
    value = os.environ.get(var, "").strip()
    return Path(value).expanduser() if value else default


def default_project_dir() -> Path:
    """The Lean project to start the REPL in.

    Order: LEAN_PROJECT_DIR, then benchmark/ if it has been built, then a
    legacy MyMathlibProject/ checkout, then benchmark/ (which will need
    `lake exe cache get` before its first use).
    """
    explicit = os.environ.get("LEAN_PROJECT_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    if (BENCHMARK_DIR / ".lake").exists():
        return BENCHMARK_DIR
    if (LEGACY_PROJECT_DIR / "lakefile.toml").exists():
        return LEGACY_PROJECT_DIR
    return BENCHMARK_DIR


CANDIDATES  = _from_env("AGENTIC_CANDIDATES", BENCHMARK_DIR / "problems" / "candidates.jsonl")
PROJECT_DIR = default_project_dir()
LOG_DIR     = _from_env("LEAN_LOG_DIR", ROOT / "logs")


def read_toolchain(project_dir: Path | str) -> str | None:
    """The Lean toolchain *project_dir* pins, or None if it has no pin file."""
    try:
        pin = (Path(project_dir) / "lean-toolchain").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return pin or None


def pin_lean_toolchain(project_dir: Path | str = PROJECT_DIR) -> str | None:
    """Make every `lake`/`lean` call in this process use the project's toolchain.

    lean_interact runs `lake --version` without a working directory, so elan
    resolves its *default* toolchain instead of the project's pin. The default
    moves with each Lean release; when it points at a version that is not
    installed, elan tries to download it and the run dies before its first LLM
    call. ELAN_TOOLCHAIN overrides that for the whole process. A value already
    in the environment is left alone.
    """
    current = os.environ.get("ELAN_TOOLCHAIN", "").strip()
    if current:
        return current
    pin = read_toolchain(project_dir)
    if pin:
        os.environ["ELAN_TOOLCHAIN"] = pin
        print(f"[lean] toolchain pinned to {pin}")
    return pin
