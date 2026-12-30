"""
LeanAgentHarness -- clean interface between an LLM agent and Lean 4.

This is the production harness. It owns the proof loop and cleanly separates:
  - the Lean side  (LeanServer via lean_interact)
  - the agent side (Qwen 2.5, via an OpenAI-compatible endpoint)
  - the logging    (ProofLogger)

Every message that crosses the agent <-> Lean boundary is logged with:
  - the tactic proposed
  - the raw Lean response (messages, goal state)
  - the classified outcome
  - call counts per step (normalised communication)

and, verbatim, both halves of the conversation that produced it:
  - the exact system and user prompts sent to the model each step
  - the model's raw completion, before tactic extraction
  - every retried completion and why it was discarded
  - the history the model was shown at that step
  - Lean's raw response to the theorem's elaboration

so a JSONL log is a complete transcript, not a summary of one.

Outcome taxonomy
----------------
  proved          tactic closed the goal
  advanced        goal state changed (progress made)
  no_progress     Lean accepted the tactic but goal state is identical
  error           Lean returned error messages (type error, parse error, etc.),
                  or the LLM call itself failed (404, rate limit, timeout)
  rejected        lean_interact raised an exception (protocol-level failure)
  connectivity_error  the endpoint stayed unreachable through every retry; the
                  last step of a FAILED_CONNECTIVITY_OUTAGE proof

A step whose LLM call fails is logged rather than crashing the run, so one bad
API response cannot take down a whole batch and lose summary.json. What happens
depends on why it failed:

  model failure       the endpoint answered with nothing usable (empty
                      completion after retries, 404, bad model name). Logged as
                      `error`; after MAX_CONSECUTIVE_LLM_FAILURES in a row the
                      proof aborts with FAILED_LLM_ERROR, so a persistent 404
                      does not burn the tactic budget and then misreport
                      FAILED_BUDGET_EXHAUSTED.
  connectivity failure  the endpoint was unreachable. The call is retried in
                      place, inside _get_tactic, after delays of 1x, 3x and 9x
                      the retry delay (5s, 15s, 45s by default), so a blip never
                      reaches the proof loop: no step is logged and the retries
                      are not counted as LLM calls. Only if all retries fail is
                      a `connectivity_error` step logged, and the proof aborts
                      with FAILED_CONNECTIVITY_OUTAGE.

Usage
-----
    from harness import LeanAgentHarness

    harness = LeanAgentHarness(
        project_dir="benchmark",
        log_path="logs/run.jsonl",
        model="qwen2.5-72b-instruct",
        max_steps=10,
    )
    result = harness.prove(
        "theorem toy (a b : Nat) : a + b = b + a := by sorry"
    )
    print(result.outcome, result.total_steps)
"""

from __future__ import annotations

import ast
import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Optional

import httpx
import openai
from lean_interact import Command, LeanREPLConfig, LeanServer, LocalProject, ProofStep
from lean_interact.interface import LeanError

from .lean_env import MathlibEnv
from .logger import ProofLogger


# ---------------------------------------------------------------------------
# Model configuration
#
# Qwen 2.5 is reached through an OpenAI-compatible chat completions endpoint,
# so the `openai` package talks to it unchanged -- only `base_url` differs.
#
#   QWEN_API_KEY   required
#   QWEN_BASE_URL  provider endpoint; defaults to DashScope. For Together AI:
#                  https://api.together.xyz/v1
#   QWEN_MODEL     model name, e.g. qwen2.5-72b-instruct
#
# Note that model names are provider-specific: DashScope wants
# `qwen2.5-72b-instruct`, Together AI wants `Qwen/Qwen2.5-72B-Instruct`. Set
# QWEN_MODEL to match whichever base URL you point at.
# ---------------------------------------------------------------------------

DASHSCOPE_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
TOGETHER_BASE_URL  = "https://api.together.xyz/v1"

NVIDIA_BASE_URL    = "https://integrate.api.nvidia.com/v1"

DEFAULT_MODEL = os.environ.get("QWEN_MODEL") or "nvidia/nemotron-3-ultra-550b-a55b"

# Axioms every Mathlib proof may use. Anything else -- the axiom behind
# `native_decide`, for one -- means the kernel did not check the whole proof.
STANDARD_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})

# Results that say nothing about the model: the network, the API account, the
# Lean server or the statement failed. They stay out of the pass rate and are
# attempted again by --resume.
INFRASTRUCTURE_RESULTS = frozenset({
    "FAILED_CONNECTIVITY_OUTAGE", "FAILED_LLM_ERROR", "FAILED_ELABORATION", "FAILED_LEAN_CRASH",
})

# ---------------------------------------------------------------------------
# Failure budgets
#
# Two different things can go wrong with an LLM call, and conflating them is
# expensive. In the 20260906_191021 run a ~40-second NIM outage destroyed 12
# consecutive theorems: three connection errors tripped the one circuit breaker
# there was, each proof aborted in ~4 seconds, and the batch marched on through
# the backlog without ever pausing. So they are now counted separately.
#
#   model failure         the endpoint answered, but nothing usable came back
#                         (empty completion after retries, 404, bad model name,
#                         auth rejection). Retrying will not help -- fail fast.
#   connectivity failure  the endpoint could not be reached at all (connection
#                         refused, read timeout, 5xx). The theorem is fine; the
#                         network is not. Wait it out, in place.
#
# Connectivity failures used to be logged as connectivity_error steps, with the
# proof loop backing off between them. That spent the model's step budget and
# put network noise into the transcript the model reads back as history: 382 of
# the 1349 steps across the August-October logs were connectivity_error. They
# are now retried inside the call and never become steps unless the retries run
# out.
# ---------------------------------------------------------------------------

# Abort a proof after this many consecutive *model* failures. The openai client
# already retries 429/5xx internally, so reaching this means the endpoint or the
# model name is wrong, not that it is briefly busy.
MAX_CONSECUTIVE_LLM_FAILURES = 3

# Retries of one LLM call after a connectivity failure, before the step is
# logged as connectivity_error and the proof aborts. Retry k (from 1) waits
# retry_delay * 3**(k-1): 5s, 15s, 45s at the default, ~65s in all. Overnight
# runs can pass a larger --retry-delay to sit out longer outages.
CONNECTIVITY_RETRIES = 3
DEFAULT_RETRY_DELAY = 5.0
CONNECTIVITY_BACKOFF_FACTOR = 3

# Hard ceiling on a single completion request. Proof 0024 of the 20260906_191021
# run consumed 22.3 hours inside one call: with no timeout the client waited on a
# socket that was never going to answer. 15 steps x 600s bounds a proof at 2.5h.
LLM_CALL_TIMEOUT_SECONDS = 600

# Hard ceilings on a single REPL command. lean_interact's LeanServer.run() takes
# `timeout` as a keyword, so these are enforced rather than merely hoped for.
#
# They must differ, and getting that wrong killed the 20260908_183715 run before
# it wrote a single proof. Theorems are submitted with their own `import Mathlib`
# header, so the elaboration Command re-imports Mathlib *inside the command* --
# measured at ~230s, not the few seconds a tactic takes. A flat 120s therefore
# timed out every elaboration on the first try.
#
# The stakes are higher than a lost command: on timeout lean_interact calls
# kill() on the server, so an over-tight timeout destroys the shared REPL that
# costs ~10 minutes to boot. _ensure_server_alive restarts it, but the cheaper
# fix is not to trip the timeout in the first place.
LEAN_ELABORATION_TIMEOUT_SECONDS = 900   # covers the command's own import Mathlib
LEAN_TACTIC_TIMEOUT_SECONDS = 120        # a tactic that needs longer is stuck

# Completion budget per tactic request, per provider.
#
# NVIDIA NIM has no per-request token cap, and Nemotron-3-Ultra-550B emits
# ~1700+ reasoning tokens on set-theory goals before committing to a tactic --
# 2048 truncated mid-reasoning on proof_0004, hence 8192.
#
# Groq's free tier caps *tokens per minute* at 8000 for the whole request, and
# max_tokens is counted against it up front. The prompt alone runs ~6-7k tokens
# once history accumulates, so 8192 guaranteed a 413:
#
#   Error code: 413 - Request too large for model `openai/gpt-oss-20b` ...
#   tokens per minute (TPM): Limit 8000, Requested 8381
#
# That was 41 of 42 LLM failures in the 20260913_011157 run, and no amount of
# backing off would have helped -- the request was structurally too big.
MAX_TOKENS = 8192          # NVIDIA NIM default
GROQ_MAX_TOKENS = 1024     # safe under the 8000 TPM free-tier ceiling


def _resolve_max_tokens(base_url: str, override: Optional[int] = None) -> int:
    """Completion budget for *base_url*, unless *override* says otherwise."""
    if override is not None:
        return override
    if "groq.com" in (base_url or ""):
        return GROQ_MAX_TOKENS
    return MAX_TOKENS


# ---------------------------------------------------------------------------
# Tactic extraction
#
# A model that reasons out loud returns a paragraph, not a tactic. Sending the
# paragraph to Lean wastes a step on `unknown tactic`, so the tactic is pulled
# out of the prose here. The raw completion is still what gets logged as
# llm_raw_response; extraction only decides what Lean is asked to run.
# ---------------------------------------------------------------------------

# Tactic heads recognised as a definite start-of-tactic. Not exhaustive -- it
# does not need to be, because a short unpunctuated line qualifies anyway. Its
# job is to rescue tactics that are too wordy for the length heuristic, e.g.
# `exact Nat.add_comm _ _`.
TACTIC_KEYWORDS = frozenset({
    "rw", "simp", "apply", "exact", "intro", "intros", "cases", "induction",
    "constructor", "use", "ring", "omega", "decide", "rfl", "norm_num",
    "linarith", "nlinarith", "field_simp", "push_neg", "contrapose",
    "by_contra", "have", "obtain", "rcases", "ext", "funext", "congr",
    "refine", "left", "right", "trivial", "tauto", "aesop",
    "by_cases", "specialize", "calc", "show", "change", "subst", "exfalso",
    "nth_rewrite", "simp_all", "simpa", "norm_cast", "push_cast", "ring_nf",
    "positivity", "gcongr", "interval_cases", "fin_cases", "split", "unfold",
    "convert", "suffices", "replace", "generalize", "symm", "rename_i",
    "erw", "rwa", "dsimp", "revert", "clear", "assumption", "contradiction",
})

# Trailing punctuation that marks a line as a sentence rather than a tactic.
_SENTENCE_ENDINGS = (".", ",", ";", ":", "!", "?")

# Leading identifier of a line: letters and underscores up to the first other
# character, so `rw [h]` -> "rw" and `norm_num` -> "norm_num".
_HEAD_RE = re.compile(r"^[A-Za-z_]+")

# A tactic that admits a goal instead of proving it. `\b` keeps `h_sorry`
# (an identifier) from matching; `sorry` inside a string literal would, and
# a tactic has no business containing one.
_SORRY_RE = re.compile(r"\b(sorry|admit)\b")
# What to do with a tactic that contains `sorry`/`admit`:
#   reject  refuse it before Lean sees it (the baseline setting)
#   allow   send it to Lean and score Lean's answer; the proof-status check
#           in _apply_tactic still refuses to count a sorry as progress, so
#           this changes what is measured, not what counts as proved
SORRY_POLICIES = ("reject", "allow")
SORRY_TACTIC_MESSAGE = ("rejected before Lean: the tactic contains `sorry`/`admit`, "
                        "which admits the goal instead of proving it and cannot count as progress")

# Tactics that make Lean look the lemma up, so that the step no longer shows
# what the model knew. Refused only where an experiment asks for it.
LIBRARY_SEARCH_RE = re.compile(
    r"(?<![\w.])(?:(?:exact|apply|rw|rewrites?|have|observe|says)\?|(?:hint|rw_search|polyrith)\b)"
    r"|#(?:loogle|leansearch|moogle|search|find)\b")
LIBRARY_SEARCH_MESSAGE = ("rejected before Lean: library-search tactics such as `exact?` and "
                          "`apply?` are not allowed here; name the lemma yourself")


# The REPL often reports only the last thing that went wrong. `rw [no_such_lemma]`
# gives "internal exception abortTactic", and `simp [no_such_lemma]` gives "`simp`
# made no progress"; the name Lean could not find is not mentioned. See
# _hidden_unknown_names.
_NAMES_REPORTED_RE = re.compile(r"unknown (?:identifier|constant)|environment does not contain|<input>:", re.I)
_NAME_RE = re.compile(r"(?<![\w.'✝])[^\W\d][\w'✝₀-₉]*(?:\.[^\W\d][\w'₀-₉]*)*")
_BINDER_RE = re.compile(r"\b(?:have|let|set|obtain|intros?|rintro|rcases|cases|induction|with|fun|by_cases|"
                        r"by_contra|suffices|show|ext|generalize|case|next)\b([^\n]*?)(?::=|=>|:|$|;|\n)|[∀∃λ∑∏]([^,\n]*),", re.M)


def _library_names(tactic: str) -> list[str]:
    """Names in *tactic* that read as library lemmas, in order.

    A name counts if it is dotted or has an underscore, and neither it nor its
    first part is introduced by the tactic itself.
    """
    text = re.sub(r"--[^\n]*", "", tactic)
    bound = {n for m in _BINDER_RE.finditer(text) for n in _NAME_RE.findall(m.group(1) or m.group(2) or "")
             if "." not in n}
    out = []
    for name in _NAME_RE.findall(text):
        if ("." in name or "_" in name) and name.split(".")[0] not in bound | {"this"} \
                and name not in TACTIC_KEYWORDS and name not in out:
            out.append(name)
    return out


def _line_head(line: str) -> str:
    match = _HEAD_RE.match(line)
    return match.group(0) if match else ""


def _looks_like_prose(line: str) -> bool:
    """True if *line* reads as a sentence rather than a tactic.

    Three signals, any of which is enough:
      - it ends in sentence punctuation
      - it has more than two spaces, i.e. more than three words
      - it opens with a capitalised word that is not a tactic keyword
    """
    if line.endswith(_SENTENCE_ENDINGS):
        return True
    if line.count(" ") > 2:
        return True
    first = line.split(" ", 1)[0] if " " in line else ""
    if first and first[:1].isupper() and first.lower() not in TACTIC_KEYWORDS:
        return True
    return False


# Words that legitimately follow a tactic head in Lean and are not narration.
# Without these, `simp only [h]` and `rw [h] at hx` read as prose.
LEAN_CONNECTIVES = frozenset({
    "at", "with", "using", "only", "by", "in", "generalizing",
})

# Characters that, immediately after a tactic head, mark a call rather than a
# sentence: argument brackets, a dotted path, a rewrite arrow, a numeral.
_CALL_STARTERS = "[(._←→⟨"


def _is_tactic_call(line: str, head: str) -> bool:
    """Decide whether a keyword-headed *line* is a tactic call or a sentence.

    A keyword head is necessary but not sufficient -- the model narrates *about*
    tactics constantly ("simp will rewrite the goal", "exact because the term
    has type"), and accepting those on the strength of the first word is what
    sent a 200-character sentence to Lean on proof_0004 step 3.

    What follows the head decides it. A call is followed by nothing, by argument
    syntax, or by a Lean identifier; narration is followed by an English word.
    """
    rest = line[len(head):]
    if not rest:
        return True                       # bare tactic: `omega`, `rfl`
    if rest[0] in _CALL_STARTERS or rest[0].isdigit():
        return True                       # `rw[h]`, `exact.foo`, `use 5`
    if not rest[0].isspace():
        # Anything else glued to the head is not a call -- notably a stray
        # backtick, which is how `` `simp` will rewrite ... `` slipped through.
        return False

    nxt = rest.lstrip()
    if not nxt:
        return True                       # trailing whitespace only
    if not nxt[0].isalpha():
        return True                       # `simp [h]`, `refine ⟨_, _⟩`, `use 5`

    word = nxt.split()[0]
    if any(c in word for c in "._[]()") or any(c.isdigit() for c in word):
        return True                       # `apply Nat.le_of_lt`, `exact h.symm`
    if len(word) == 1:
        return True                       # `intro h`, `ext x`, `have h : ...`
    if word.lower() in LEAN_CONNECTIVES:
        return True                       # `simp only [h]`, `rw [h] at hx`
    return False                          # `simp will rewrite`, `rw the goal`


def _is_tactic_line(line: str) -> bool:
    """True if *line* can plausibly be handed to Lean as a tactic."""
    # A known head is decided on its own terms -- `exact Nat.add_comm _ _` has
    # four spaces and is fine, `exact because the term ...` has four and is not.
    head = _line_head(line)
    if head in TACTIC_KEYWORDS:
        return _is_tactic_call(line, head)
    # A focusing bullet heads a tactic whatever follows it -- `· simp`, or
    # `· -- base case` with the real work on the indented lines below.
    if line.startswith(("·", "• ")):
        return True
    if _looks_like_prose(line):
        return False
    # Anything left that is short and unpunctuated -- `rfl`, `h.symm`, `⟨a, b⟩`.
    return len(line) <= 60


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _open_brackets(lines: list[str]) -> bool:
    text = "\n".join(lines)
    return any(text.count(o) > text.count(c) for o, c in ("()", "[]", "{}", "⟨⟩"))


def _tactic_block(entries: list[tuple[int, str]], index: int) -> str:
    """The whole tactic that the line at *index* belongs to.

    Lean lays tactics out by column: sibling tactics share a column, and a
    line indented deeper than the one before it continues that tactic --
    the body of a `have ... := by`, the tail of a wrapped `simp [a,\\n b]`,
    the branches of a `cases ... with`. So the tactic that owns line *index*
    starts at the outermost line above it that (a) sits at a strictly
    smaller indentation and (b) reads as a tactic itself, and runs down to
    the last line still indented deeper than that head. Sending only one
    line of such a block is what put `simp only [` in front of Lean on
    proof_0010 of the 20261024_223733 run.

    When that block is one of several sibling tactics written at the same
    column -- `intro h` / `simp [h]` as two lines -- the *first* sibling of
    the run is returned, because the harness evaluates one tactic against one
    goal per step and only the first line applies to the goal the model was
    shown. (Until 2026-10-25 the last sibling was returned, a rule inherited
    from whole-proof generation where the answer comes last.) The run of
    siblings stops at a line that is not a tactic -- prose, a `theorem`
    header, a fence -- so the answer is still the final code block of the
    completion, just read top-down.

    The block is returned dedented to its head, blank lines dropped, so a
    one-line tactic comes back exactly as before.
    """
    head = index
    while True:
        parent = next((j for j in range(head - 1, -1, -1)
                       if entries[j][0] < entries[head][0]), None)
        if parent is None or not _is_tactic_line(entries[parent][1]):
            break
        head = parent

    base = entries[head][0]
    for j in range(head - 1, -1, -1):
        ind, text = entries[j]
        if ind > base:
            continue                      # body of an earlier sibling
        if ind < base or not _is_tactic_line(text):
            break                         # left the code block
        head = j                          # an earlier sibling tactic

    block = [entries[head][1]]
    for ind, text in entries[head + 1:]:
        # A match arm, a calc step, a combinator or the rest of an open
        # bracket continues the tactic even at the tactic's own column.
        if ind <= base and not (ind == base and (
                text.startswith(("|", "_ ", "<;>")) or _open_brackets(block))):
            break
        block.append(" " * (ind - base) + text)
    return "\n".join(block)


def _extract_tactic(raw: str) -> str:
    """Pull the intended tactic out of a raw LLM completion.

    Scans the non-empty lines from the bottom up and returns the last one that
    reads as a tactic, because a reasoning model states its answer last. When
    that line is part of a multi-line tactic -- indented under a `have ... :=
    by`, say -- the whole block is returned, not the one line (see
    _tactic_block). If no line qualifies -- a completion truncated mid-thought,
    say -- the last non-empty line is returned so the caller still gets the
    model's own words and Lean's error names the real problem.

    Returns "" only for input that is entirely whitespace, fence markers or
    backticks; the caller's retry loop treats that as an empty completion.
    """
    if not raw or not raw.strip():
        return ""

    # (indentation, text) per content line. Indentation is measured on the
    # original line because it is what carries the block structure.
    entries: list[tuple[int, str]] = []
    for line in raw.strip("\n").splitlines():
        text = line.strip()
        if text.startswith("```"):      # ```lean / ``` fence markers
            continue
        text = text.strip("`").strip()  # inline backticks wrapping a tactic
        if text:
            entries.append((_indent(line.expandtabs(4)), text))

    if not entries:
        return ""

    for index in range(len(entries) - 1, -1, -1):
        if entries[index][1].startswith(("|", "_ ", "<;>")):
            continue                      # belongs to a tactic further up
        if _is_tactic_line(entries[index][1]):
            return _tactic_block(entries, index)
    return entries[-1][1]


def _jsonable(obj: object) -> object:
    """Best-effort JSON-safe view of a lean_interact response object.

    lean_interact returns pydantic models, which json cannot encode directly.
    Preference order: pass through anything already serialisable, otherwise
    dump the model, otherwise fall back to ``str()``. Returns None only if even
    stringifying fails -- the log gets null rather than the run dying over a
    field that exists purely for the record.
    """
    if obj is None:
        return None

    try:
        json.dumps(obj)
        return obj
    except (TypeError, ValueError):
        pass

    for attr in ("model_dump", "dict"):
        dump = getattr(obj, attr, None)
        if callable(dump):
            try:
                # Round-trip so nested non-serialisable leaves are flattened
                # here rather than surprising the logger.
                return json.loads(json.dumps(dump(), default=str))
            except Exception:
                pass

    try:
        return str(obj)
    except Exception:
        return None


# Substrings that mark a Lean message as a failure rather than information.
#
# Matching only "error" was not enough: Lean says `Unknown identifier` and
# `Unknown constant` without ever using the word. In the 20260909_002719 run
# that let 16 failed tactics be recorded as `advanced`, and the harness then
# adopted the broken proof state they returned. proof_0007 is the clearest
# case -- step 2's `exact h5` failed with "Unknown identifier `h5`", was called
# progress, and every one of the remaining 13 steps hit "No goals to be solved"
# against a state that had none. It also inflates the RQ4 advanced-rate.
LEAN_FAILURE_KEYWORDS = ("error", "unknown", "expected", "failed", "invalid")


def _messages_report_failure(messages) -> bool:
    """True if any Lean message indicates the tactic failed.

    Substring matching is blunt, but Lean's message text is the only signal
    lean_interact surfaces uniformly here, and a false positive merely costs a
    step that is reported as `error` instead of `advanced` -- far cheaper than
    a false negative, which corrupts the proof state for every later step.
    """
    for message in messages or []:
        severity = getattr(message, "severity", None)
        if severity is not None:
            if severity == "error":
                return True
            continue                      # a warning is not a failure
        low = str(getattr(message, "data", message)).lower()
        if any(keyword in low for keyword in LEAN_FAILURE_KEYWORDS):
            return True
    return False


# ---------------------------------------------------------------------------
# Groq tool_use_failed salvage
#
# Groq's harmony-format models (openai/gpt-oss-*) intermittently emit a channel
# marker that Groq's own parser mistakes for a tool call, then rejects with a
# 400 -- "Tool choice is none, but model called a tool". The completion never
# arrives, but the model's actual answer is sitting in the error body:
#
#   {'error': {'code': 'tool_use_failed',
#              'failed_generation': '{"name": "assistant",
#                                    "arguments": simp [inter_comm]}'}}
#
# Measured at 3 of 16 calls (~19%) on the 20260913_000127 Easy-5 run, and all
# three carried a usable tactic. Recovering them turns a wasted step into a
# real one. This is provider-specific salvage, so it is gated on the exact
# error code rather than folded into the general error path.
# ---------------------------------------------------------------------------

TOOL_USE_FAILED_CODE = "tool_use_failed"

# `failed_generation` looks like JSON but is not: the arguments value is
# unquoted, so json.loads() rejects the whole blob. Take everything between
# "arguments": and the closing brace.
_FAILED_ARGS_RE = re.compile(r'"arguments"\s*:\s*(.*?)\s*\}\s*$', re.DOTALL)


# The formatted exception carries the body as a Python repr after the status:
#   Error code: 400 - {'error': {...}}
_BODY_FROM_TEXT_RE = re.compile(r"Error code:\s*\d+\s*-\s*(\{.*\})\s*$", re.DOTALL)

# Last-resort scan of the raw text. Accepts either quote style around the key,
# because the repr form uses single quotes where the JSON-ish blob uses double.
# Deliberately NOT anchored to the end: in the text form the real closing brace
# is followed by the enclosing dict's own braces and quotes, so anchoring would
# swallow them -- "ring\n}'}" instead of "ring".
_ARGS_LOOSE_RE = re.compile(r"['\"]arguments['\"]\s*:\s*(.*)$", re.DOTALL)


def _clean_argument_value(value: str) -> Optional[str]:
    """Strip the closers and quoting that wrap a recovered arguments value."""
    value = str(value).strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        try:
            return str(json.loads(value)).strip() or None
        except ValueError:
            return value[1:-1].strip() or None
    # Text-form values trail the enclosing dict's punctuation: ring\n}'}}
    value = value.rstrip().rstrip("}'\"").rstrip()
    return value or None


def _salvage_from_body(body: object) -> Optional[str]:
    """Recover the arguments value from a parsed error body, or None."""
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict) or error.get("code") != TOOL_USE_FAILED_CODE:
        return None

    blob = error.get("failed_generation")
    if isinstance(blob, dict):                      # already-parsed shape
        arg = blob.get("arguments")
        return _clean_argument_value(arg) if arg is not None else None
    if not isinstance(blob, str) or not blob.strip():
        return None

    match = _FAILED_ARGS_RE.search(blob)
    return _clean_argument_value(match.group(1)) if match else None


def _salvage_from_text(text: str) -> Optional[str]:
    """Recover the arguments value from the formatted exception text, or None."""
    if not text or TOOL_USE_FAILED_CODE not in text:
        return None

    # Preferred: rebuild the dict and reuse the body path, which knows where
    # the value ends. literal_eval fails when Groq leaves a value unquoted.
    match = _BODY_FROM_TEXT_RE.search(text)
    if match:
        try:
            parsed = ast.literal_eval(match.group(1))
        except Exception:
            parsed = None
        recovered = _salvage_from_body(parsed)
        if recovered:
            return recovered

    loose = _ARGS_LOOSE_RE.search(text)
    return _clean_argument_value(loose.group(1)) if loose else None


def _salvage_failed_generation(exc: BaseException) -> Optional[str]:
    """Recover the model's text from a Groq tool_use_failed 400, or None.

    Returns None for every other error, so the caller's normal failure
    handling is untouched unless this exact provider bug is what happened.

    Two sources, in order. `.body` is the clean one, but the SDK leaves it
    unset on some errors even though the dict is plainly visible in the
    formatted message -- that is why salvage fired zero times across the three
    tool_use_failed events in the 20260913_011157 run despite the parser being
    correct. The text fallback covers that case.
    """
    return (_salvage_from_body(getattr(exc, "body", None))
            or _salvage_from_text(str(exc)))


class _SalvagedCompletion:
    """Minimal stand-in for a chat completion recovered from an error body.

    Shaped like the part of the OpenAI response the caller touches, and flagged
    so the step record can say the text came from salvage rather than a normal
    completion.
    """

    salvaged = True

    def __init__(self, content: str):
        message = type("msg", (), {"content": content})()
        choice = type("choice", (), {"message": message})()
        self.choices = [choice]


def _is_connectivity_error(exc: BaseException) -> bool:
    """True if *exc* means "could not reach the endpoint", not "bad request".

    The distinction drives which circuit breaker fires, so it errs toward
    connectivity only for causes that are genuinely transport-level. A 404, a
    401 or a bad model name is emphatically not one of them -- those should
    fail fast rather than sit through the retry backoff.

    Note openai.APITimeoutError subclasses openai.APIConnectionError, so the
    first check already covers per-call timeouts.

    429 counts as connectivity even though it is a 4xx: being throttled says
    nothing about the request, only that we asked too soon, and waiting is the
    documented remedy. Treating it as a model failure cost 25 of the 75 LLM
    failures in the 20260909_002719 run -- proofs 0041-0047 failed fast at three
    strikes apiece when backing off would have ridden the throttle out.
    """
    if isinstance(exc, openai.APIConnectionError):      # includes APITimeoutError
        return True
    if isinstance(exc, openai.InternalServerError):     # 5xx
        return True
    if isinstance(exc, openai.RateLimitError):          # 429 -- wait, don't fail
        return True
    if isinstance(exc, (httpx.TransportError, httpx.TimeoutException)):
        return True                                     # ConnectError, ReadTimeout, ...
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and 500 <= status < 600:
        return True
    if isinstance(exc, OSError):                        # socket-level failures
        return True
    return False


def completion_details(resp) -> dict:
    """What a completion says about itself, for the log.

    finish_reason "length" marks an answer cut off by max_tokens, and the
    reasoning text exists nowhere else once the call has returned.
    """
    choice = resp.choices[0]
    return {
        "finish_reason":     getattr(choice, "finish_reason", None),
        "reasoning_content": getattr(choice.message, "reasoning_content", None),
        "usage":             _jsonable(getattr(resp, "usage", None)),
        "served_model":      getattr(resp, "model", None),
    }


def _tag_call_count(exc: BaseException, count: int) -> None:
    """Record on *exc* how many LLM calls had been issued when it was raised.

    Lets the caller log the true cost of a step that died mid-retry instead of
    assuming 1. Best-effort: virtually all exceptions accept the attribute
    (including __slots__ subclasses, which still inherit BaseException's
    __dict__), but a type overriding __setattr__ can refuse it -- the caller
    falls back to 1 when the attribute is absent.
    """
    try:
        exc.llm_call_count = count          # type: ignore[attr-defined]
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------

@dataclass
class ProofResult:
    """Everything about a single proof attempt."""
    proof_id:        str
    theorem:         str
    # "PROVED" | "FAILED_BUDGET_EXHAUSTED" | "FAILED_ELABORATION"
    # | "FAILED_LLM_ERROR" | "FAILED_CONNECTIVITY_OUTAGE"
    outcome:         str
    total_steps:     int
    llm_calls:       int
    lean_calls:      int
    tactic_outcomes: dict[str, int]
    tactics_used:    list[str]

    @property
    def proved(self) -> bool:
        return self.outcome == "PROVED"

    @property
    def lean_calls_per_step(self) -> float:
        return self.lean_calls / self.total_steps if self.total_steps else 0.0

    @property
    def llm_calls_per_step(self) -> float:
        return self.llm_calls / self.total_steps if self.total_steps else 0.0


# ---------------------------------------------------------------------------
# Default prompts
# ---------------------------------------------------------------------------

DEFAULT_SYSTEM_PROMPT = """\
You are proving a Lean 4 theorem one tactic at a time.
You will be shown the current goal state and a history of what you tried.
Respond with EXACTLY ONE Lean 4 tactic and nothing else -- no explanation,
no code fences, no markdown. Just the tactic text, e.g.:
    rw [Nat.add_comm]

If the previous step returned an error, read it carefully and adjust.
If the goal did not change, your tactic had no effect -- try something different."""


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------

class LeanAgentHarness:
    """
    Drives a single Lean 4 proof attempt using an LLM agent.

    Parameters
    ----------
    project_dir : str
        Path to the Lean project (must have a lakefile.toml).
    log_path : str
        JSONL file to append log events to.
    model : str
        Qwen model name, e.g. "qwen2.5-72b-instruct". Must match the provider
        named by QWEN_BASE_URL.
    max_steps : int
        Hard budget: stop after this many tactic steps regardless of outcome.
    system_prompt : str | None
        Override the default system prompt.
    echo : bool
        Whether the logger should also print to stdout.
    retry_delay : float
        First wait, in seconds, before retrying an LLM call that could not
        reach the endpoint; later retries wait 3x and 9x this.
    """

    # A class attribute as well, so a harness built without __init__ (the tests
    # do this) still has one.
    retry_delay: float = DEFAULT_RETRY_DELAY
    sorry_policy: str = "reject"
    temperature: Optional[float] = None
    top_p: Optional[float] = None
    thinking: Optional[bool] = None
    allow_library_search: bool = True
    report_hidden_names: bool = False
    # Called before every request to the model; a runner with several workers
    # uses it to keep all of them under one rate limit.
    before_call = None
    # Off for a harness built without __init__ (tests with a scripted server).
    recheck: bool = False
    _env: Optional[MathlibEnv] = None
    _server_restarted: bool = False

    def __init__(
        self,
        project_dir:   str,
        log_path:      str  = "logs/proof_log.jsonl",
        model:         str  = DEFAULT_MODEL,
        max_steps:     int  = 10,
        system_prompt: Optional[str] = None,
        echo:          bool = True,
        max_tokens:    Optional[int] = None,
        retry_delay:   float = DEFAULT_RETRY_DELAY,
        sorry_policy:  str = "reject",
        temperature:   Optional[float] = None,
        top_p:         Optional[float] = None,
        thinking:      Optional[bool] = None,
        recheck:       bool = True,
        allow_library_search: bool = True,
        report_hidden_names: bool = False,
        before_call=None,
    ):
        self.report_hidden_names = report_hidden_names
        self.allow_library_search = allow_library_search
        self.before_call = before_call
        self.top_p    = top_p
        self.thinking = thinking
        self.recheck  = recheck
        if sorry_policy not in SORRY_POLICIES:
            raise ValueError("sorry_policy must be one of %s" % (SORRY_POLICIES,))
        self.sorry_policy  = sorry_policy
        # None leaves sampling temperature at the provider's default.
        self.temperature   = temperature
        self.project_dir   = project_dir
        self.model         = model
        self.max_steps     = max_steps
        self.system_prompt = system_prompt or DEFAULT_SYSTEM_PROMPT
        self._echo         = echo
        self.retry_delay   = retry_delay
        self.logger        = ProofLogger(log_path, echo=echo)

        # Verbatim record of the most recent LLM exchange, refilled by
        # _get_tactic on every step and read back by prove() when it logs.
        self._last_exchange: dict = {}

        # Build the Lean server once and reuse across calls to prove().
        project     = LocalProject(directory=project_dir)
        config      = LeanREPLConfig(project=project, verbose=False)
        self._server = LeanServer(config)
        self._env    = MathlibEnv(self._server)

        # Any OpenAI-compatible endpoint. The default is NVIDIA, so that a key
        # for it is never sent to another provider by omission.
        api_key = os.environ.get("QWEN_API_KEY") or os.environ.get("NVIDIA_API_KEY")
        if not api_key:
            raise RuntimeError(
                "NVIDIA_API_KEY (or QWEN_API_KEY) is not set. Export it before running the harness, "
                "e.g. in PowerShell:\n"
                '    $env:QWEN_API_KEY = "..."\n'
                "Optionally set QWEN_BASE_URL (default: NVIDIA) and QWEN_MODEL."
            )
        base_url = os.environ.get("QWEN_BASE_URL") or NVIDIA_BASE_URL
        self._client = openai.OpenAI(api_key=api_key, base_url=base_url)

        # Completion budget depends on the provider -- Groq's free tier counts
        # max_tokens against an 8000 TPM ceiling. An explicit max_tokens wins.
        self.max_tokens = _resolve_max_tokens(base_url, max_tokens)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def prove(self, theorem_statement: str, log_path: Optional[str] = None,
              meta: Optional[dict] = None) -> ProofResult:
        """
        Attempt to prove *theorem_statement*.

        The theorem must end with `by sorry` so that LeanInteract can extract
        the initial proof state from the sorry placeholder.

        If *log_path* is given, events for this proof go to that file instead of
        the one set at construction. This lets a caller reuse one harness -- and
        therefore one LeanServer, whose `import Mathlib` costs minutes -- across
        many theorems while still writing one JSONL per proof.

        *meta* identifies the problem (id, name, tier, domain); it is written
        into every log event of this proof.

        Returns a ProofResult with the outcome and all accumulated stats.
        """
        if log_path is not None:
            self.logger = ProofLogger(log_path, echo=self._echo)
        self.logger.context = dict(meta or {})

        proof_id = self.logger.new_proof_id()

        # ---- 1. Elaborate the theorem and get the initial goal ----------
        # Wrapped: an exception here used to escape prove() and take the whole
        # batch down with it (the 20260908_183715 run died on theorem 1 of 50,
        # losing summary.json). One bad theorem must cost one theorem.
        try:
            elab_resp = self._lean_file(theorem_statement)
        except Exception as exc:
            detail = f"Elaboration failed: {type(exc).__name__}: {exc}"
            # A timeout kills the REPL; bring it back for the next theorem.
            self._ensure_server_alive()
            self.logger.error(proof_id, theorem_statement, detail=detail, raw=None)
            self.logger.done(proof_id, theorem_statement,
                             result="FAILED_ELABORATION", total_steps=0)
            return ProofResult(
                proof_id=proof_id,
                theorem=theorem_statement,
                outcome="FAILED_ELABORATION",
                total_steps=0,
                llm_calls=0,
                lean_calls=1,
                tactic_outcomes={},
                tactics_used=[],
            )
        raw_elaboration = _jsonable(elab_resp)

        # A LeanError here has no `sorries` to read -- same shape mismatch as in
        # _apply_tactic. Treat it as a failed elaboration rather than crashing.
        if isinstance(elab_resp, LeanError):
            self.logger.error(
                proof_id, theorem_statement,
                detail=elab_resp.message or "Lean returned an error",
                raw=raw_elaboration,
            )
            self.logger.done(proof_id, theorem_statement, result="FAILED_ELABORATION", total_steps=0)
            return ProofResult(
                proof_id=proof_id,
                theorem=theorem_statement,
                outcome="FAILED_ELABORATION",
                total_steps=0,
                llm_calls=0,
                lean_calls=1,
                tactic_outcomes={},
                tactics_used=[],
            )

        if not elab_resp.sorries:
            # Lean rejected the statement itself (syntax/type error). The raw
            # response is the whole story here, so it rides on the error event
            # -- there is no start event on this path to carry it.
            detail = " | ".join(m.data for m in elab_resp.messages) if elab_resp.messages else "no sorry found"
            self.logger.error(proof_id, theorem_statement, detail=detail, raw=raw_elaboration)
            self.logger.done(proof_id, theorem_statement, result="FAILED_ELABORATION", total_steps=0)
            return ProofResult(
                proof_id=proof_id,
                theorem=theorem_statement,
                outcome="FAILED_ELABORATION",
                total_steps=0,
                llm_calls=0,
                lean_calls=1,
                tactic_outcomes={},
                tactics_used=[],
            )

        proof_state = elab_resp.sorries[0].proof_state
        goal_text   = elab_resp.sorries[0].goal
        self.logger.start(
            proof_id, theorem_statement,
            goal=goal_text,
            lean_raw_elaboration=raw_elaboration,
        )

        history: list[dict] = []
        accepted: list[str] = []          # tactics that make up the proof so far
        self._server_restarted = False
        # Connectivity failures need no counter here: _get_tactic retries them
        # itself, and one that still escapes means the outage outlasted every
        # retry.
        consecutive_model_failures = 0

        # ---- 2. Proof loop ----------------------------------------------
        for step in range(1, self.max_steps + 1):

            # --- 2a. Ask the agent for a tactic (>=1 LLM call per step) ---
            try:
                tactic, llm_call_count = self._get_tactic(goal_text, history)
            except Exception as exc:
                # Log the step and keep going, so one bad API response costs a
                # step rather than the whole batch.
                # True number of API calls this step cost before it blew up,
                # recorded by _get_tactic; 1 if the exception could not carry it.
                llm_call_count = getattr(exc, "llm_call_count", 1)
                detail = f"LLM call failed: {type(exc).__name__}: {exc}"
                connectivity = _is_connectivity_error(exc)

                # _get_tactic reset and part-filled this before it raised, so
                # the prompt it was sending -- and any completions it did get
                # back -- are still on the record for the failed step.
                exchange = self._last_exchange
                self._log_failed_step(
                    proof_id, theorem_statement, step, goal_text, detail,
                    outcome="connectivity_error" if connectivity else "error",
                    llm_calls=llm_call_count, exchange=exchange, history=history,
                )

                if connectivity:
                    # _get_tactic already retried this call CONNECTIVITY_RETRIES
                    # times with backoff, so the outage is sustained: stop.
                    self.logger.error(proof_id, theorem_statement, detail=detail, raw=None)
                    self.logger.done(
                        proof_id, theorem_statement,
                        result="FAILED_CONNECTIVITY_OUTAGE", total_steps=step,
                    )
                    return self._make_result(
                        proof_id, theorem_statement, "FAILED_CONNECTIVITY_OUTAGE", step
                    )

                consecutive_model_failures += 1
                if consecutive_model_failures >= MAX_CONSECUTIVE_LLM_FAILURES:
                    self.logger.error(proof_id, theorem_statement, detail=detail, raw=None)
                    self.logger.done(
                        proof_id, theorem_statement,
                        result="FAILED_LLM_ERROR", total_steps=step,
                    )
                    return self._make_result(
                        proof_id, theorem_statement, "FAILED_LLM_ERROR", step
                    )
                continue

            if not tactic.strip():
                # The API responded but the model gave nothing usable, even
                # after _get_tactic's retries. That is a model failure, and an
                # empty tactic cannot reach Lean anyway.
                consecutive_model_failures += 1
                detail = "LLM returned an empty tactic after retries"
                self._log_failed_step(
                    proof_id, theorem_statement, step, goal_text, detail,
                    outcome="error", llm_calls=llm_call_count,
                    exchange=self._last_exchange, history=history,
                )
                if consecutive_model_failures >= MAX_CONSECUTIVE_LLM_FAILURES:
                    self.logger.error(proof_id, theorem_statement, detail=detail, raw=None)
                    self.logger.done(
                        proof_id, theorem_statement,
                        result="FAILED_EMPTY_RESPONSE", total_steps=step,
                    )
                    return self._make_result(
                        proof_id, theorem_statement, "FAILED_EMPTY_RESPONSE", step
                    )
                continue

            consecutive_model_failures = 0

            # --- 2b. Send tactic to Lean (0 or 1 Lean calls) ---
            outcome, lean_messages, new_proof_state, new_goal, lean_call_count = (
                self._apply_tactic(tactic, proof_state)
            )
            if self.report_hidden_names and outcome == "error":
                lean_messages = self._hidden_unknown_names(tactic, proof_state, lean_messages) + lean_messages

            # --- 2c. Log the step ----------------------------------------
            # Logged before history grows, so history_passed serialises as the
            # history the model actually saw this step.
            exchange = self._last_exchange
            self.logger.step(
                proof_id    = proof_id,
                theorem     = theorem_statement,
                step        = step,
                tactic      = tactic,
                outcome     = outcome,
                goal_before = goal_text,
                goal_after  = new_goal if outcome != "proved" else None,
                lean_messages = lean_messages,
                llm_calls   = llm_call_count,
                lean_calls  = lean_call_count,
                llm_input        = exchange.get("llm_input"),
                llm_raw_response = exchange.get("llm_raw_response"),
                retry_attempts   = exchange.get("retry_attempts"),
                history_passed   = exchange.get("history_passed"),
            )

            history.append({
                "step":    step,
                "tactic":  tactic,
                "outcome": outcome,
                "message": lean_messages[0] if (lean_messages and outcome in ("error", "rejected")) else None,
            })

            if outcome == "proved":
                verdict, check = self._recheck(theorem_statement, accepted + [tactic])
                self.logger.done(proof_id, theorem_statement, result=verdict,
                                 total_steps=step, final_check=check)
                return self._make_result(proof_id, theorem_statement, verdict, step)

            if self._server_restarted:
                # The timeout killed the server and every proof state with it.
                # Without this, each later tactic fails with "Unknown proof
                # state" and the lost steps are charged to the model.
                self._server_restarted = False
                proof_state = self._restore_state(theorem_statement, accepted)
                if proof_state is None:
                    detail = "could not rebuild the proof state after a Lean restart"
                    self.logger.error(proof_id, theorem_statement, detail=detail, raw=None)
                    self.logger.done(proof_id, theorem_statement,
                                     result="FAILED_LEAN_CRASH", total_steps=step)
                    return self._make_result(proof_id, theorem_statement, "FAILED_LEAN_CRASH", step)

            # Advance the proof state for the next step
            if new_proof_state and outcome == "advanced":
                proof_state = new_proof_state
                accepted.append(tactic)
                goal_text   = new_goal or goal_text

        # ---- 3. Budget exhausted ----------------------------------------
        self.logger.done(
            proof_id, theorem_statement,
            result="FAILED_BUDGET_EXHAUSTED",
            total_steps=self.max_steps,
        )
        return self._make_result(proof_id, theorem_statement, "FAILED_BUDGET_EXHAUSTED", self.max_steps)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _lean_run(self, cmd, timeout: float = LEAN_TACTIC_TIMEOUT_SECONDS):
        """Thin wrapper so we can intercept/count Lean calls in future.

        The REPL gets a hard timeout: a tactic that sends Lean into an
        unbounded search would otherwise stall the whole batch behind it.
        Elaboration passes the longer budget -- see the constants for why.
        """
        return self._server.run(cmd, timeout=timeout)

    def _lean_file(self, text: str):
        """Run a whole file, reusing the one `import Mathlib` when there is one."""
        if self._env is not None:
            return self._env.run(text, timeout=LEAN_ELABORATION_TIMEOUT_SECONDS)
        return self._lean_run(Command(cmd=text), timeout=LEAN_ELABORATION_TIMEOUT_SECONDS)

    def _restore_state(self, theorem: str, accepted: list[str]):
        """Elaborate *theorem* again and replay *accepted*; None if that fails."""
        try:
            resp = self._lean_file(theorem)
            if isinstance(resp, LeanError) or not resp.sorries:
                return None
            state = resp.sorries[0].proof_state
            for tactic in accepted:
                result = self._lean_run(ProofStep(tactic=tactic, proof_state=state),
                                        timeout=LEAN_TACTIC_TIMEOUT_SECONDS)
                if isinstance(result, LeanError) or _messages_report_failure(result.messages):
                    return None
                state = result.proof_state
            return state
        except Exception:
            self._ensure_server_alive()
            return None

    def _recheck(self, theorem: str, tactics: list[str]) -> tuple[str, Optional[dict]]:
        """Compile the finished proof as one file and list its axioms.

        The step-by-step verdict comes from the REPL's own bookkeeping. This is
        the independent check behind every PROVED: the assembled proof must
        compile with no error and no sorry, and use only STANDARD_AXIOMS.
        """
        if not self.recheck:
            return "PROVED", None
        from .whole_proof_agent import _reconstruct, _strip_sorry
        names = re.findall(r"\b(?:theorem|lemma)\s+(\S+)", theorem)
        text = _reconstruct(_strip_sorry(theorem), "\n".join(tactics))
        if names:
            text += f"\n\n#print axioms {names[-1]}"
        check: dict = {"proof": text, "axioms": None, "messages": []}
        try:
            resp = self._lean_file(text)
        except Exception as exc:
            self._ensure_server_alive()
            check["messages"] = [f"{type(exc).__name__}: {exc}"]
            return "FAILED_LEAN_CRASH", check
        if isinstance(resp, LeanError):
            check["messages"] = [resp.message]
            return "FAILED_RECHECK", check
        check["messages"] = [f"{m.severity}: {m.data}" for m in resp.messages or []]
        if resp.sorries or _messages_report_failure(resp.messages):
            return "FAILED_RECHECK", check
        listed = re.search(r"depends on axioms: \[(.*?)\]", " ".join(check["messages"]), re.DOTALL)
        check["axioms"] = [a.strip() for a in listed.group(1).split(",")] if listed else []
        if set(check["axioms"]) - STANDARD_AXIOMS:
            return "FAILED_NONSTANDARD_AXIOM", check
        return "PROVED", check

    def _ensure_server_alive(self) -> bool:
        """Restart the REPL if a timeout killed it. True if it is usable.

        lean_interact kills the server when a command times out, so without
        this every later theorem in the batch would fail against a dead REPL.
        Best-effort: a server that will not come back is reported, not raised,
        so the batch still writes its summary.
        """
        server = getattr(self, "_server", None)
        if server is None:
            return False
        try:
            if server.is_alive():
                return True
        except Exception:
            pass
        try:
            server.restart()
            self._server_restarted = True
            if self._env is not None:
                self._env.forget()
            return True
        except Exception:
            return False

    def _log_failed_step(self, proof_id, theorem, step, goal_text, detail,
                         outcome, llm_calls, exchange, history) -> None:
        """Record a step that never reached Lean, and mirror it into history.

        Shared by the connectivity and model-failure paths so both keep the
        verbatim transcript fields and both stay visible to the next prompt.
        """
        self.logger.step(
            proof_id      = proof_id,
            theorem       = theorem,
            step          = step,
            tactic        = "",
            outcome       = outcome,
            goal_before   = goal_text,
            goal_after    = None,
            lean_messages = [detail],
            llm_calls     = llm_calls,
            lean_calls    = 0,   # never reached Lean
            llm_input        = exchange.get("llm_input"),
            llm_raw_response = exchange.get("llm_raw_response"),
            retry_attempts   = exchange.get("retry_attempts"),
            history_passed   = exchange.get("history_passed"),
        )
        history.append({
            "step":    step,
            "tactic":  "",
            "outcome": outcome,
            "message": detail,
        })

    def _sleep(self, seconds: float) -> None:
        """Indirection point so tests can observe backoff without waiting."""
        time.sleep(seconds)

    def _connectivity_backoff(self, retry: int) -> float:
        """Wait before connectivity retry *retry* (from 1); returns the delay."""
        delay = self.retry_delay * CONNECTIVITY_BACKOFF_FACTOR ** (retry - 1)
        self._sleep(delay)
        return delay

    def _get_tactic(self, goal_text: str, history: list[dict]) -> tuple[str, int]:
        """Call the LLM and return (tactic, llm_call_count).

        Retries up to 3 extra times if the model returns an empty completion;
        the returned count reflects how many API calls that actually took, so
        the caller can log it accurately. Separately, each call that cannot
        reach the endpoint is retried CONNECTIVITY_RETRIES times with backoff;
        those attempts are not counted.

        If a call raises, the exception is tagged with ``llm_call_count`` before
        propagating, so the caller can log the true cost of the failed step too.

        The verbatim exchange -- prompt sent, every raw completion parsed, and
        the history the model was shown -- is recorded on ``self._last_exchange``
        rather than returned, so the (tactic, count) contract is unchanged. It
        is reset on entry, so the caller reading it after an exception sees what
        this step managed to say, never the previous step's.
        """
        self._last_exchange = {
            "llm_input":        None,
            "llm_raw_response": None,
            "retry_attempts":   [],
            # The list itself, not a copy: it is what the LLM was shown, and the
            # caller logs it before appending this step's own entry.
            "history_passed":   history,
        }

        history_text = "\n".join(
            f"Step {h.get('step', i + 1)}: tried `{h['tactic']}` -> {h['outcome']}"
            + (f"  [error: {h['message']}]" if h.get("message") else "")
            for i, h in enumerate(history)
        ) or "(none yet)"

        user_msg = (
            f"Current goal:\n{goal_text}\n\n"
            f"History:\n{history_text}\n\n"
            f"Propose the next tactic."
        )

        messages = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user",   "content": user_msg},
        ]

        # Captured before the first call, so a step that dies mid-request still
        # logs what it was about to ask. Retries only append the nudge below,
        # which retry_attempts already accounts for.
        self._last_exchange["llm_input"] = {
            "system": self.system_prompt,
            "user":   user_msg,
        }

        # Ground truth for the metric: incremented on every API call the
        # endpoint answered -- completions, empty-completion retries, and calls
        # it rejected (404, ...). Calls that never reached it are not counted.
        calls = 0
        sampling: dict = {}
        if self.temperature is not None:
            sampling["temperature"] = self.temperature
        if self.top_p is not None:
            sampling["top_p"] = self.top_p
        if self.thinking is not None:
            sampling["extra_body"] = {"chat_template_kwargs": {"enable_thinking": self.thinking}}

        def _create():
            nonlocal calls
            for retry in range(CONNECTIVITY_RETRIES + 1):
                try:
                    if self.before_call is not None:
                        self.before_call()
                    resp = self._client.chat.completions.create(
                        model=self.model, max_tokens=self.max_tokens, messages=messages,
                        timeout=LLM_CALL_TIMEOUT_SECONDS, **sampling)
                    calls += 1
                    return resp
                except Exception as exc:
                    # Groq's tool_use_failed 400 carries the model's answer in
                    # the error body; recover it rather than spending the step.
                    recovered = _salvage_failed_generation(exc)
                    if recovered is not None:
                        calls += 1
                        return _SalvagedCompletion(recovered)
                    if not _is_connectivity_error(exc):
                        calls += 1
                        _tag_call_count(exc, calls)
                        raise
                    if retry == CONNECTIVITY_RETRIES:
                        _tag_call_count(exc, calls)
                        raise
                    delay = self._connectivity_backoff(retry + 1)
                    if self._echo:
                        print(f"  [connectivity] {type(exc).__name__}; waited {delay:.0f}s, "
                              f"retrying ({retry + 1}/{CONNECTIVITY_RETRIES})")
            raise AssertionError("unreachable: the last attempt returns or raises")

        attempts: list[dict] = self._last_exchange["retry_attempts"]
        tactic = ""

        resp = _create()

        # Some models intermittently return an empty completion. An empty
        # tactic is always rejected by the ProofStep validator before it
        # ever reaches Lean, so it burns a step for nothing -- re-ask.
        # Every response fetched is parsed: 1 initial call + up to 3 retries.
        for _attempt in range(4):
            if _attempt:
                messages[-1]["content"] += "\n\n[Your last response was empty. Respond with EXACTLY ONE Lean 4 tactic and nothing else.]"
                resp = _create()

            raw = resp.choices[0].message.content
            # What the model actually said, before any extraction. A missing
            # completion is recorded as "" so the field is always a string.
            raw_text = raw if isinstance(raw, str) else ("" if raw is None else str(raw))
            # ...and what we decided it meant. Only this reaches Lean; the log
            # keeps both so a bad tactic can be blamed on the model or on us.
            tactic = _extract_tactic(raw_text)

            attempt_record = {
                "attempt":          _attempt + 1,
                "raw_response":     raw_text,
                "extracted_tactic": tactic,
            }
            attempt_record.update(completion_details(resp))
            if getattr(resp, "salvaged", False):
                # Recovered from a provider error body, not a real completion.
                # Recorded so the log never implies the API answered normally.
                attempt_record["salvaged"] = True
                attempt_record["salvage_source"] = "groq_tool_use_failed"
            if tactic:
                attempt_record["accepted"] = True
            else:
                attempt_record["reason_skipped"] = "empty_tactic"
            attempts.append(attempt_record)
            self._last_exchange["llm_raw_response"] = raw_text

            if tactic:
                return tactic, calls
        return tactic, calls  # still empty after 4 calls; outer code handles it

    def _apply_tactic(
        self, tactic: str, proof_state: str
    ) -> tuple[str, list[str], Optional[str], Optional[str], int]:
        """
        Send *tactic* to Lean against *proof_state*.

        Returns (outcome, lean_messages, new_proof_state, new_goal,
        lean_call_count).

        Outcome classification:
            proved      proof_status == "Completed"
            advanced    proof_state changed and goals remain
            no_progress proof_state unchanged but no errors
            error       Lean returned error/warning messages, or reported a
                        proof status other than Completed with no goals left
                        (a sorry or an elaboration error closed the goal)
            rejected    ProofStep validation failed, the tactic contains
                        `sorry`/`admit`, or the REPL raised

        lean_call_count is 0 only when the tactic never left this process --
        i.e. ProofStep validation rejected it, which is what an empty tactic
        does, or it carried a sorry. Counting those as Lean calls inflates
        lean_calls_per_step, a primary benchmark metric, so the rejection
        causes are split.
        """
        # A tactic that writes `sorry` into the proof can only ever look like
        # progress: `have h : P := by sorry` is accepted by Lean, the goal it
        # fakes is then closed with `exact h`, and Lean reports the finished
        # proof as "Incomplete: contains sorry" -- which the old code scored
        # "advanced" with no goal left, so every remaining step was spent on
        # "No goals to be solved" (proofs 0008 and 0012 of 20261024_223733).
        # Refuse it here, before it costs a Lean call, and tell the model why.
        if self.sorry_policy == "reject" and _SORRY_RE.search(tactic):
            return "rejected", [SORRY_TACTIC_MESSAGE], None, None, 0
        if not self.allow_library_search and LIBRARY_SEARCH_RE.search(tactic):
            return "rejected", [LIBRARY_SEARCH_MESSAGE], None, None, 0

        # Build the request first: a validation failure here (e.g. an empty
        # tactic) never reaches the REPL, so it must not count as a Lean call.
        try:
            step = ProofStep(tactic=tactic, proof_state=proof_state)
        except Exception as exc:
            return "rejected", [str(exc)], None, None, 0

        try:
            result = self._lean_run(step, timeout=LEAN_TACTIC_TIMEOUT_SECONDS)
        except Exception as exc:
            # The REPL was called and failed (crash, timeout, protocol error).
            # A timeout leaves the server killed, so revive it before the next
            # step or theorem tries to use it.
            self._ensure_server_alive()
            return "rejected", [str(exc)], None, None, 1

        # The REPL answers with either a ProofStepResponse or a LeanError, and
        # LeanError carries `message` (str) instead of the `messages`/
        # `proof_status`/`proof_state` trio. Reading it as a ProofStepResponse
        # raises AttributeError and takes the whole batch down, so classify it
        # here: Lean did answer, and what it said was an error.
        if isinstance(result, LeanError):
            return "error", [result.message], None, None, 1

        messages = [m.data for m in result.messages] if result.messages else []
        has_errors = _messages_report_failure(result.messages)
        status = str(result.proof_status or "")

        # Errors first: `simp [h, no_such_lemma]` can close the goal and still
        # report the unknown name. Lean rejects a file with such a proof, so
        # calling it proved would end the attempt without telling the model.
        if has_errors:
            return "error", messages, None, None, 1

        if status == "Completed":
            return "proved", messages, result.proof_state, None, 1

        # The REPL's proof_status is the only place a sorry or a recovered
        # elaboration error shows up when `messages` is empty: "Incomplete:
        # contains sorry", "Error: ...". Neither is a state worth adopting.
        if "sorry" in status.lower() or getattr(result, "sorries", None):
            return "error", messages + [f"Lean proof status: {status or 'contains sorry'}"
                                        " -- a step that leaves a sorry in the proof is not accepted"], None, None, 1
        if status.startswith("Error"):
            return "error", messages + [f"Lean proof status: {status}"], None, None, 1

        if result.proof_state == proof_state:
            return "no_progress", messages, None, None, 1

        if not result.goals:
            # Nothing left to prove, yet Lean did not say Completed: the goal
            # was closed by something that does not count. Adopting this
            # state would leave the model staring at a stale goal text.
            return "error", messages + ["Lean proof status: %s -- the goal was closed but "
                                        "the proof is not complete" % (status or "unknown")], None, None, 1

        return "advanced", messages, result.proof_state, result.goals[0], 1

    def _hidden_unknown_names(self, tactic: str, proof_state, messages: list[str]) -> list[str]:
        """Lean's "Unknown ..." messages for names the REPL's message left out.

        Each candidate is given to Lean by itself with `exact @name`, against the
        same goal, and Lean's own wording is kept. These extra calls are not
        counted as Lean calls of the step.
        """
        if any(_NAMES_REPORTED_RE.search(m) for m in messages):
            return []
        found = []
        for name in _library_names(tactic):
            try:
                resp = self._lean_run(ProofStep(tactic=f"exact @{name}", proof_state=proof_state), timeout=30)
            except Exception:
                self._ensure_server_alive()
                break
            texts = [resp.message] if isinstance(resp, LeanError) else [m.data for m in resp.messages or []]
            found += [t for t in texts if t.lower().startswith(("unknown identifier", "unknown constant"))
                      or "environment does not contain" in t]
        return found

    def _make_result(self, proof_id: str, theorem: str, outcome: str, total_steps: int) -> ProofResult:
        return ProofResult(
            proof_id        = proof_id,
            theorem         = theorem,
            outcome         = outcome,
            total_steps     = total_steps,
            llm_calls       = self.logger.llm_calls_total(proof_id),
            lean_calls      = self.logger.lean_calls_total(proof_id),
            tactic_outcomes = self.logger.tactic_outcomes(proof_id),
            tactics_used    = self.logger._tactics_used[proof_id],
        )
