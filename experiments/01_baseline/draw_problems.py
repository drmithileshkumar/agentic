"""Draw the 300 theorems of experiment 1. Already done; problems.txt is the frozen list.

100 per tier, half from miniF2F and half from ProofNet, seed 0. The list goes
round the six tier-and-source groups in turn, so a run that stops early is
still balanced.
"""
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from harness.paths import CANDIDATES
from harness.problems import load_manifest

PER_GROUP = 50
# Marked Hard, but one-line facts since their statements were corrected on 29 December.
MISGRADED = {"exercise_13_4b1", "exercise_13_4b2"}
GROUPS = [(tier, source) for tier in "EMH" for source in ("miniF2F", "ProofNetSharp")]


def draw(problems, per_group=PER_GROUP, seed=0):
    rng = random.Random(seed)
    columns = [rng.sample([p.id for p in problems if (p.tier, p.source) == g and p.name not in MISGRADED], per_group) for g in GROUPS]
    return [pid for row in zip(*columns) for pid in row]


if __name__ == "__main__":
    out = Path(__file__).resolve().parent / "problems.txt"
    out.write_text("\n".join(draw(load_manifest(CANDIDATES))) + "\n", encoding="utf-8", newline="\n")
    print(out)
