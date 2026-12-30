"""Everything that defines experiment 1. Change nothing here once a run has started."""
from pathlib import Path

from harness.lean_agent import DEFAULT_SYSTEM_PROMPT

HERE = Path(__file__).resolve().parent
PROBLEMS_FILE = HERE / "problems.txt"

MODELS = {
    "ultra":     "nvidia/nemotron-3-ultra-550b-a55b",
    "lightning": "nvidia/nemotron-3.5-lightning-30b-a3b",
}
REPEATS = 3

SETTINGS = {
    "max_steps":            15,
    "max_tokens":           16384,
    "temperature":          1.0,
    "top_p":                0.95,
    "thinking":             True,
    "sorry_policy":         "reject",
    "allow_library_search": False,
    # Without this, an invented name inside `rw [...]` is never reported, neither
    # to the model nor in the log.
    "report_hidden_names":  True,
}

SYSTEM_PROMPT = DEFAULT_SYSTEM_PROMPT + """
Library-search tactics (exact?, apply?, rw? and similar) are not allowed. Name the lemma yourself."""

TRIAL_SIZE = 6      # the first six problems: one per tier and source
