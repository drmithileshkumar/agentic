"""
The problem manifest: loading, fingerprinting and sampling.

Every experiment draws its theorems through `select`, so that two runs with
the same manifest, tiers, size and seed attempt exactly the same theorems in
the same order, whatever the model. That is what makes pass rates comparable
across models and across experiment branches.

Sampling modes
--------------
    stratified  equal share per tier, drawn at random with the seed (default
                when more than one tier is requested)
    random      uniform over the requested tiers, drawn with the seed
    first       the first N in file order; kept only to reproduce old runs,
                because file order is grouped by source and is not a sample
"""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import dataclass, field
from pathlib import Path

TIER_CODES = {"Easy": "E", "Medium": "M", "Hard": "H"}
TIER_NAMES = {code: name for name, code in TIER_CODES.items()}
TIER_ORDER = ("E", "M", "H")
SAMPLING_MODES = ("stratified", "random", "first")


@dataclass(frozen=True)
class Problem:
    """One manifest entry, plus the string the harness sends to Lean."""
    id:        str
    name:      str
    tier:      str            # "E" | "M" | "H"
    domain:    str
    source:    str
    statement: str
    extra:     dict = field(default_factory=dict, compare=False, repr=False)

    @property
    def theorem(self) -> str:
        """Statement with the header and `sorry` body the REPL needs."""
        return f"import Mathlib\n\n{self.statement} := by sorry"

    def meta(self) -> dict:
        """What every log event for this problem carries."""
        return {
            "problem_id": self.id,
            "name":       self.name,
            "tier":       self.tier,
            "domain":     self.domain,
            "source":     self.source,
        }


def load_manifest(path: Path | str) -> list[Problem]:
    """Every entry of the manifest that has an id and a statement, in file order."""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"problem manifest not found at {path}")
    problems: list[Problem] = []
    seen: set[str] = set()
    with path.open(encoding="utf-8") as f:
        for lineno, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            entry = json.loads(line)
            statement = (entry.get("statement") or "").strip()
            pid = entry.get("id")
            if not statement or not pid:
                continue
            if pid in seen:
                raise ValueError(f"{path}:{lineno} duplicate problem id {pid}")
            seen.add(pid)
            problems.append(Problem(
                id        = pid,
                name      = entry.get("name") or "",
                tier      = entry.get("tier") or "",
                domain    = entry.get("domain") or "",
                source    = entry.get("source_dataset") or "",
                statement = statement,
                extra     = entry,
            ))
    return problems


def manifest_sha256(path: Path | str) -> str:
    """Fingerprint of the manifest, the same on Windows and Linux checkouts.

    Line endings are normalised first: git may check the file out with CRLF,
    and a fingerprint that changes with the platform would make identical
    problem sets look different in the run records.
    """
    digest = hashlib.sha256()
    with Path(path).open("rb") as f:
        for line in f:
            digest.update(line.rstrip(b"\r\n") + b"\n")
    return digest.hexdigest()


def _tier_codes(tiers) -> list[str]:
    """Normalise ["Easy", "M", ...] to codes in E, M, H order; None means all."""
    if not tiers:
        return list(TIER_ORDER)
    codes = set()
    for tier in tiers:
        code = TIER_CODES.get(tier, tier)
        if code not in TIER_ORDER:
            raise ValueError(f"unknown tier {tier!r}; use Easy, Medium or Hard")
        codes.add(code)
    return [c for c in TIER_ORDER if c in codes]


def select(
    problems: list[Problem],
    tiers=None,
    limit: int | None = None,
    seed: int = 0,
    mode: str | None = None,
    ids: list[str] | None = None,
) -> list[Problem]:
    """Choose the problems for a run.

    *ids* wins over everything else and keeps the given order; it is how a run
    is repeated exactly from the `problem_ids` of an earlier run record.
    Otherwise *limit* problems are drawn from *tiers* according to *mode*.
    With no limit, every problem in the tiers is returned in file order.
    """
    if ids is not None:
        by_id = {p.id: p for p in problems}
        by_name = {p.name: p for p in problems if p.name}
        chosen = []
        for key in ids:
            problem = by_id.get(key) or by_name.get(key)
            if problem is None:
                raise KeyError(f"problem {key!r} is not in the manifest")
            chosen.append(problem)
        return chosen

    codes = _tier_codes(tiers)
    pool = [p for p in problems if p.tier in codes]
    if limit is None or limit >= len(pool):
        return pool
    if limit <= 0:
        raise ValueError("limit must be positive")

    if mode is None:
        mode = "stratified" if len(codes) > 1 else "random"
    if mode not in SAMPLING_MODES:
        raise ValueError(f"unknown sampling mode {mode!r}")

    if mode == "first":
        return pool[:limit]

    rng = random.Random(seed)
    if mode == "random":
        return rng.sample(pool, limit)

    # Stratified: split the limit evenly, hand the remainder to the earlier
    # tiers, and pass on any share a small tier cannot fill.
    by_tier = {c: [p for p in pool if p.tier == c] for c in codes}
    share, remainder = divmod(limit, len(codes))
    quota = {c: share + (1 if i < remainder else 0) for i, c in enumerate(codes)}
    shortfall = 0
    for c in codes:
        if quota[c] > len(by_tier[c]):
            shortfall += quota[c] - len(by_tier[c])
            quota[c] = len(by_tier[c])
    while shortfall:
        for c in codes:
            if shortfall and quota[c] < len(by_tier[c]):
                quota[c] += 1
                shortfall -= 1
    chosen = []
    for c in codes:
        chosen.extend(rng.sample(by_tier[c], quota[c]))
    return chosen


def tier_counts(problems: list[Problem]) -> dict[str, int]:
    return {c: sum(1 for p in problems if p.tier == c) for c in TIER_ORDER}
