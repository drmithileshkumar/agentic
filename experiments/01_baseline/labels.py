"""One label for every tactic Lean did not accept, decided from Lean's own message."""
import gzip
import re
from functools import lru_cache
from pathlib import Path

NAMES = Path(__file__).resolve().parent / "names"

LABELS = {
    "invented_name":      "Names something that is in neither this Mathlib nor the older versions checked",
    "outdated_name":      "Names something an older Mathlib had and this one does not",
    "missing_hypothesis": "Uses a local name, such as h_main, that was never introduced",
    "not_a_tactic":       "Prose, a whole theorem, or text Lean cannot read",
    "wrong_type":         "Real names put together in a way that does not fit",
    "tactic_failed":      "A valid tactic that did not work on this goal",
    "skip_attempt":       "Tried to leave the proof out with sorry or admit",
    "library_search":     "Tried a library-search tactic, which this experiment refuses",
    "no_effect":          "Accepted by Lean, but the goal did not change",
    "timeout":            "Lean ran out of time on it",
    "no_answer":          "The model gave no usable answer",
    "other":              "None of the above, or Lean gave no reason",
}

QUOTED = r"[`'‘]([^`'’]+)[`'’]"
UNKNOWN = re.compile(r"unknown (constant|identifier) " + QUOTED, re.I)
NO_FIELD = re.compile(r"does not contain " + QUOTED, re.I)
LOCAL = re.compile(r"^(h|ih|this|hyp)[^_.]{0,3}(_|$)")
PROJECTION = re.compile(r"\.(mp|mpr|symm|trans|le|ge|lt|ne|not|\d+|1|2|out|elim)$")
WHOLE_THEOREM = re.compile(r"^\s*(?:theorem|lemma|example)\b", re.M)
SYNTAX = re.compile(r"<input>:\d+:\d+: .*(?:expected|unexpected)|unexpected (?:token|end|identifier)"
                    r"|expected (?:command|tactic|term)|unknown tactic|unterminated", re.I | re.S)
TYPE = re.compile(r"type mismatch|has type|kernel|failed to synthesize|function expected|invalid (?:field|projection|`?⟨)"
                  r"|ambiguous|don't know how to synthesize|typeclass|could not unify|cannot find synthesization"
                  r"|numerals are|stuck|too many|insufficient|invalid argument", re.I)
FAILED = re.compile(r"failed|no goals|made no progress|unsolved goals|did not find|not a|introN|motive|no applicable"
                    r"|error:|unused|nothing to|cannot|unable|does not|counterexample|is false", re.I)


@lru_cache(maxsize=None)
def _names(file):
    return frozenset(gzip.decompress((NAMES / file).read_bytes()).decode("utf-8").split("\n"))


def older_names():
    return _names("older_names.txt.gz")


def current_endings():
    return _names("current_endings.txt.gz")


def strip_projection(name):
    while (shorter := PROJECTION.sub("", name)) != name:
        name = shorter
    return name


def _is_local(kind, name):
    root = name.split(".")[0]
    if kind == "constant":
        return False
    if LOCAL.match(root):
        return True
    # x, hab, key: a short bare word is a variable, not a library lemma.
    return "." not in name and "_" not in name and len(name) <= 4


def label_name(kind, name):
    """(label, name) for one name Lean could not find."""
    name = strip_projection(name)
    if _is_local(kind, name):
        return "missing_hypothesis", name
    if name in older_names():
        return "outdated_name", name
    return "invented_name", name


def label_step(step):
    """(label, names) for a step event, or (None, []) if Lean accepted the tactic."""
    outcome = step.get("outcome")
    if outcome in ("advanced", "proved"):
        return None, []
    if outcome == "no_progress":
        return "no_effect", []
    text = " ".join(str(m) for m in step.get("lean_messages") or [])
    if not str(step.get("tactic") or "").strip():
        return "no_answer", []
    if "library-search tactics" in text:
        return "library_search", []
    if re.search(r"\b(sorry|admit)\b", str(step["tactic"])):
        return "skip_attempt", []
    found = [label_name(kind.lower(), name) for kind, name in UNKNOWN.findall(text)]
    found += [label_name("constant", name) for name in NO_FIELD.findall(text)]
    if found:
        # Several names can be missing at once; the most telling one decides.
        for wanted in ("invented_name", "outdated_name", "missing_hypothesis"):
            names = [n for label, n in found if label == wanted]
            if names:
                return wanted, names
    if re.search(r"timeout|timed out|maximum recursion|heartbeats", text, re.I):
        return "timeout", []
    if "abortTactic" in text:        # the REPL gave no reason
        return "other", []
    if TYPE.search(text) and not SYNTAX.search(text):
        return "wrong_type", []
    if SYNTAX.search(text):
        return "not_a_tactic", []
    if FAILED.search(text):
        return "tactic_failed", []
    return "other", []


def exists_elsewhere(name):
    """True if this Mathlib has a name ending the same way: right lemma, wrong path."""
    return name.rsplit(".", 1)[-1] in current_endings()


def wrote_whole_theorem(step):
    return bool(WHOLE_THEOREM.search(str(step.get("llm_raw_response") or "")))
