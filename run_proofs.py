"""
run_proofs.py -- entry point for batch proof runs.

Loads theorem statements from the problems manifest, wraps each one with
`by sorry`, and runs them through the harness.

Usage
-----
    # activate venv first
    .\\harness-venv\\Scripts\\Activate.ps1

    # 50 Easy theorems, drawn at random with seed 0 (same 50 for every model)
    python run_proofs.py --difficulty Easy --limit 50 --max-steps 15 --no-echo

    # 150 theorems, 50 from each tier
    python run_proofs.py --limit 150 --seed 0

    # repeat an earlier run on exactly the same theorems
    python run_proofs.py --like logs/20270105_101500

    # run a single theorem inline (for quick testing)
    python run_proofs.py --theorem "theorem foo (n : Nat) : n + 0 = n := by sorry"

Output
------
    logs/<timestamp>/run_config.json    code, model, settings and problem ids
    logs/<timestamp>/proof_NNNN.jsonl   one file per proof
    logs/<timestamp>/summary.json       aggregate stats, overall and per tier
"""

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

# Load .env from the project root so API keys don't have to be set manually
# each session. Install once: pip install python-dotenv --break-system-packages
# (or inside the venv: pip install python-dotenv)
try:
    from dotenv import load_dotenv
    _env_file = Path(__file__).resolve().parent / ".env"
    if _env_file.exists():
        load_dotenv(_env_file, override=False)  # override=False: real env vars win
        print(f"[env] Loaded {_env_file}")
except ImportError:
    pass  # python-dotenv not installed; fall back to manual env vars

from harness.paths import CANDIDATES, ENV_FILE, LOG_DIR, PROJECT_DIR, pin_lean_toolchain
from harness.problems import SAMPLING_MODES, Problem, load_manifest, select, tier_counts
from harness.run_record import (ALLOW_MISMATCH_FLAG, RUN_CONFIG_NAME, LeanMismatchError,
                                build_run_config, enforce_lean_match, write_run_config)

# Override per run with --model, or globally with QWEN_MODEL.
DEFAULT_MODEL      = os.environ.get("QWEN_MODEL") or "nvidia/nemotron-3-ultra-550b-a55b"
DEFAULT_MAX_STEPS  = 15
DEFAULT_LIMIT      = 50

# ---------------------------------------------------------------------------
# Provider routing
#
# The harness itself is provider-agnostic: it reads QWEN_API_KEY and
# QWEN_BASE_URL and talks OpenAI-compatible HTTP to whatever they point at.
# So adding a provider is a matter of pointing those two at it before the
# harness is constructed -- no change to lean_agent.py, batch_runner.py, the
# step loop, or the logging.
#
# A --model of "groq/<name>" selects Groq and is sent upstream as "<name>";
# anything else keeps the existing NVIDIA NIM behaviour untouched.
# ---------------------------------------------------------------------------

GROQ_PREFIX   = "groq/"
GROQ_BASE_URL = "https://api.groq.com/openai/v1"
NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"


def resolve_provider(model: str) -> tuple[str, str]:
    """Point the harness's env vars at the right provider for *model*.

    Returns (api_model_name, provider_label). Mutates os.environ, which is
    where LeanAgentHarness reads its credentials from -- so this must run
    before BatchRunner is built.
    """
    if not model.startswith(GROQ_PREFIX):
        custom = os.environ.get("QWEN_BASE_URL", "").strip()
        base = custom or NVIDIA_BASE_URL
        if "nvidia.com" in base:
            key = os.environ.get("NVIDIA_API_KEY") or os.environ.get("QWEN_API_KEY")
        else:
            key = os.environ.get("QWEN_API_KEY")
        if not (key or "").strip():
            print("ERROR: no API key. Add this line to %s:\n    NVIDIA_API_KEY=nvapi-..."
                  % ENV_FILE, file=sys.stderr)
            sys.exit(1)
        os.environ["QWEN_API_KEY"], os.environ["QWEN_BASE_URL"] = key.strip(), base
        return model, "NVIDIA NIM" if "nvidia.com" in base else base

    api_model = model[len(GROQ_PREFIX):]
    key = os.environ.get("GROQ_API_KEY", "").strip()
    if not key:
        print("ERROR: --model %s selects Groq, but GROQ_API_KEY is empty.\n"
              "       Add your key to %s:\n"
              "           GROQ_API_KEY=gsk_...\n"
              "       Free keys: https://console.groq.com" % (model, ENV_FILE),
              file=sys.stderr)
        sys.exit(1)

    # The harness reads these two; overriding them here swaps the provider
    # without the harness knowing a second provider exists.
    os.environ["QWEN_API_KEY"]  = key
    os.environ["QWEN_BASE_URL"] = GROQ_BASE_URL
    return api_model, "Groq"

def choose_problems(args) -> tuple[list[Problem], dict]:
    """The problems for this run and the record of how they were chosen."""
    try:
        manifest = load_manifest(CANDIDATES)
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

    if args.like:
        config_path = Path(args.like)
        if config_path.is_dir():
            config_path = config_path / RUN_CONFIG_NAME
        ids = json.loads(config_path.read_text(encoding="utf-8"))["problem_ids"]
        problems = select(manifest, ids=ids)
        sampling = {"mode": "like", "source": str(config_path)}
    elif args.ids_file:
        ids = [line.strip() for line in Path(args.ids_file).read_text(encoding="utf-8").splitlines()
               if line.strip() and not line.startswith("#")]
        problems = select(manifest, ids=ids)
        sampling = {"mode": "ids", "source": args.ids_file}
    else:
        tiers = [args.difficulty] if args.difficulty else None
        mode = args.sample or ("stratified" if tiers is None else "random")
        problems = select(manifest, tiers=tiers, limit=args.limit, seed=args.seed, mode=mode)
        sampling = {"mode": mode, "seed": args.seed, "limit": args.limit,
                    "tiers": tiers or ["Easy", "Medium", "Hard"]}

    counts = tier_counts(problems)
    print(f"Selected {len(problems)} of {len(manifest)} problems "
          f"(Easy {counts['E']}, Medium {counts['M']}, Hard {counts['H']}; {sampling['mode']})")
    return problems, sampling


def main():
    parser = argparse.ArgumentParser(description="Batch proof runner")
    parser.add_argument("--limit",      type=int,  default=DEFAULT_LIMIT,
                        help="How many theorems to attempt (default 50); 0 means "
                             "every problem in the chosen tiers")
    parser.add_argument("--difficulty", type=str,  default=None,
                        choices=["Easy", "Medium", "Hard"],
                        help="Restrict to one tier. Default: all three")
    parser.add_argument("--seed",       type=int,  default=0,
                        help="Seed for drawing the problems (default 0). The same "
                             "seed, tiers and limit give the same problems for every model")
    parser.add_argument("--sample",     type=str,  default=None, choices=SAMPLING_MODES,
                        help="How to draw --limit problems. Default: random within "
                             "one tier, stratified (equal share per tier) across tiers. "
                             "'first' takes file order and only reproduces old runs")
    parser.add_argument("--ids-file",   type=str,  default=None,
                        help="Run exactly the problem ids or names listed in this "
                             "file, one per line")
    parser.add_argument("--like",       type=str,  default=None,
                        help="Run the same problems as an earlier run: a run "
                             "directory or its run_config.json")
    parser.add_argument("--sorry-policy", type=str, default="reject",
                        choices=["reject", "allow"],
                        help="reject: refuse a tactic containing sorry/admit before "
                             "Lean sees it (baseline). allow: send it to Lean and "
                             "score Lean's verdict")
    parser.add_argument(ALLOW_MISMATCH_FLAG, action="store_true",
                        help="Run even if the Lean project's toolchain or Mathlib "
                             "revision differs from the one benchmark/ pins. Without "
                             "this flag a mismatch stops the run")
    parser.add_argument("--temperature", type=float, default=None,
                        help="Sampling temperature. Default: the provider's default")
    parser.add_argument("--top-p", type=float, default=None,
                        help="Nucleus sampling. Default: the provider's default")
    parser.add_argument("--thinking", choices=["on", "off"], default=None,
                        help="Nemotron's reasoning mode. Default: the provider's default")
    parser.add_argument("--resume", type=str, default=None, metavar="RUN_DIR",
                        help="Continue an interrupted run with its own settings and "
                             "problems. Finished proofs are kept; proofs cut off or lost "
                             "to an infrastructure failure are attempted again")
    parser.add_argument("--model",      type=str,  default=DEFAULT_MODEL,
                        help="Model name. Bare names go to QWEN_BASE_URL's provider "
                             "(NVIDIA NIM); prefix with 'groq/' to use Groq instead, "
                             "e.g. groq/llama-3.1-8b-instant")
    parser.add_argument("--max-steps",  type=int,  default=DEFAULT_MAX_STEPS,
                        help="Tactic budget per proof")
    parser.add_argument("--theorem",    type=str,  default=None,
                        help="Run a single theorem string instead of the manifest")
    parser.add_argument("--max-tokens", type=int, default=None,
                        help="Completion budget per call. Default: auto-detect "
                             "from the provider (1024 on Groq, whose free tier "
                             "caps requests at 8000 TPM; 8192 on NVIDIA NIM)")
    parser.add_argument("--no-echo",    action="store_true",
                        help="Suppress per-step stdout output")
    parser.add_argument("--retry-delay", type=float, default=5.0,
                        help="Seconds before the first retry of an LLM call that "
                             "could not reach the API; the 2nd and 3rd retries "
                             "wait 3x and 9x this (default 5: 5s, 15s, 45s). "
                             "Raise it for overnight runs, e.g. 60 rides out "
                             "~13 minutes of outage")
    args = parser.parse_args()
    if args.retry_delay < 0:
        parser.error("--retry-delay must be >= 0")
    if args.limit < 0:
        parser.error("--limit must be >= 0")
    if args.limit == 0:
        args.limit = None

    previous = None
    if args.resume:
        previous = json.loads((Path(args.resume) / RUN_CONFIG_NAME).read_text(encoding="utf-8"))
        args.like, args.model = args.resume, previous["model"]
        for name, value in previous["settings"].items():
            setattr(args, name, value)

    # Pick the provider before the harness is built -- it reads its credentials
    # from os.environ at construction time.
    api_model, provider = resolve_provider(args.model)
    print(f"[provider] {provider}  model={api_model}")
    pin_lean_toolchain(PROJECT_DIR)

    # timestamped log directory so runs don't overwrite each other
    if args.resume and not previous["problem_ids"]:
        parser.error("an inline --theorem run cannot be resumed")
    run_ts  = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_dir = args.resume or str(Path(LOG_DIR) / run_ts)

    if args.theorem:
        theorems, problems, sampling = [args.theorem], [], {"mode": "inline"}
    else:
        problems, sampling = choose_problems(args)
        theorems = problems
    if not theorems:
        print("No theorems to run. Check the manifest and the tier filter.", file=sys.stderr)
        sys.exit(1)

    config = build_run_config(
        experiment      = "baseline_tactic_by_tactic",
        model           = args.model,
        provider        = provider,
        settings        = {
            "max_steps":    args.max_steps,
            "max_tokens":   args.max_tokens,
            "temperature":  args.temperature,
            "top_p":        args.top_p,
            "thinking":     args.thinking,
            "sorry_policy": args.sorry_policy,
            "retry_delay":  args.retry_delay,
        },
        project_dir     = PROJECT_DIR,
        candidates_path = None if args.theorem else CANDIDATES,
        problems        = problems,
        sampling        = sampling,
    )
    try:
        enforce_lean_match(config, allow=args.allow_lean_mismatch)
    except LeanMismatchError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(2)
    if config["lean"]["mismatch_allowed"]:
        print("WARNING: running against a Lean project that does not match the "
              "benchmark (%s). This run is not comparable with the others."
              % ALLOW_MISMATCH_FLAG, file=sys.stderr)
    if config["git"]["dirty"]:
        print("WARNING: uncommitted changes in the working tree; this run cannot be "
              "tied to a commit.", file=sys.stderr)
    if previous is None:
        print(f"Run record: {write_run_config(log_dir, config)}")
    else:
        for what, old, new in (
            ("harness version", previous["harness_version"], config["harness_version"]),
            ("problem manifest", previous["manifest"]["sha256"], config["manifest"]["sha256"]),
            ("Mathlib", previous["lean"]["mathlib_rev"], config["lean"]["mathlib_rev"]),
            ("Lean toolchain", previous["lean"]["toolchain"], config["lean"]["toolchain"]),
        ):
            if old != new:
                print(f"ERROR: cannot resume, the {what} changed: {old} -> {new}", file=sys.stderr)
                sys.exit(2)
        previous.setdefault("resumed", []).append({"at": config["created"], "git": config["git"]})
        write_run_config(log_dir, previous)
        print(f"Resuming {log_dir}")

    # import here so startup errors are reported cleanly
    from harness import BatchRunner

    runner = BatchRunner(
        project_dir = str(PROJECT_DIR),
        log_dir     = log_dir,
        model       = api_model,
        max_steps   = args.max_steps,
        echo        = not args.no_echo,
        max_tokens  = args.max_tokens,
        retry_delay = args.retry_delay,
        sorry_policy = args.sorry_policy,
        temperature  = args.temperature,
        top_p        = args.top_p,
        thinking     = None if args.thinking is None else args.thinking == "on",
    )

    results = runner.run(theorems, resume=previous is not None)

    proved = sum(1 for r in results if r.proved)
    print(f"\nDone. {proved}/{len(results)} proved. Logs at {log_dir}/")
    return 0 if proved > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
