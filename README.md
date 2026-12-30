# agentic

LLM agents proving Lean 4 / Mathlib theorems, studied for how and when they
hallucinate. This branch (`foundation`) is the common base that every
experiment branch is cut from, so that runs from different branches, models
and machines can be compared.

## Layout

| Path | What it is |
|---|---|
| `benchmark/` | The Lean project and the problem manifest, `benchmark/problems/candidates.jsonl` (837 theorems: 310 Easy, 378 Medium, 149 Hard) |
| `harness/` | The agent loop, logging, problem sampling and run record |
| `experiments/01_baseline/` | Experiment 1: how to run it, its settings and its analysis |
| `run_proofs.py` | Baseline: one tactic at a time |
| `run_experiment.py` | Whole-proof generation and the sycophancy pipeline |
| `analyze.py`, `classify_failures.py`, `history_analysis.py`, `analysis/` | Analysis of run directories |
| `logs/` | Run output (not tracked) |

## Setup

You need git, Python 3.10 or newer, and [elan](https://github.com/leanprover/elan),
which installs the pinned Lean version by itself.

```bash
python3 -m venv harness-venv
source harness-venv/bin/activate            # Windows: python -m venv, then harness-venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                        # then put your NVIDIA key in .env
```

`.env` is ignored by git. The default model is Nemotron 3 Ultra on NVIDIA's API,
so an NVIDIA key is all that is needed. Every command below assumes the
environment is activated.

Build the Lean environment once (downloads the Mathlib cache, about 3 GB):

```bash
cd benchmark
lake exe cache get
lake build
```

If a built project with the same toolchain and Mathlib already exists
elsewhere, point the harness at it instead of rebuilding:

```bash
export LEAN_PROJECT_DIR=/path/to/MyMathlibProject
```

A `MyMathlibProject/` directory in the repository root is picked up
automatically when `benchmark/` has not been built. Whichever project is used
must pin the same Lean toolchain and Mathlib revision as `benchmark/`;
otherwise the run stops before it starts. The problem manifest is
always read from `benchmark/`, whichever Lean project is used.

## Check the problem set

```bash
cd benchmark
lake test
```

This elaborates all 837 statements one by one against a fresh `import Mathlib`
and fails on any that do not elaborate. Run it after every edit to
`candidates.jsonl` and before any run that will be reported.

## Run

```bash
# 50 Easy theorems, 15 tactic steps each
python -u run_proofs.py --difficulty Easy --limit 50 --max-steps 15 --no-echo

# 150 theorems, 50 from each tier
python -u run_proofs.py --limit 150 --max-steps 15 --no-echo

# a whole tier
python -u run_proofs.py --difficulty Medium --limit 0 --max-steps 15 --no-echo

# a second model on exactly the theorems of an earlier run
python -u run_proofs.py --like logs/20270105_101500 --model groq/<model> --max-steps 15 --no-echo
```

Start with a smoke test, which takes one theorem through the whole pipeline:

```bash
python -u run_proofs.py --difficulty Easy --limit 1 --max-steps 5
```

If a run is interrupted, continue it. Finished proofs are kept, and proofs that
were cut off or lost to an outage are attempted again with the same settings:

```bash
python -u run_proofs.py --resume logs/20270105_101500
```

Problems are drawn at random with `--seed` (default 0). The same tiers, limit
and seed give the same theorems in the same order for every model. Across all
tiers the draw is stratified, an equal share per tier.

Environment variables: `LEAN_LOG_DIR` (where runs are written, default
`logs/`), `LEAN_PROJECT_DIR`, `AGENTIC_CANDIDATES`.

## What a run writes

```
logs/<timestamp>/run_config.json    written before the first theorem
logs/<timestamp>/proof_NNNN.jsonl   one file per theorem
logs/<timestamp>/summary.json       pass rate overall and per tier
```

`run_config.json` records the git commit and whether the tree had uncommitted
changes, the harness version, the model and provider, every setting, the Lean
toolchain and Mathlib revision, the manifest's SHA-256, how the problems were
drawn, and the ordered list of problem ids. Every event in a proof log carries
the problem's `problem_id`, `name`, `tier`, `domain` and `source`.

How a proof is scored:

- `PROVED` means the finished proof was assembled into one file, compiled again,
  and uses only the standard axioms (`propext`, `Classical.choice`, `Quot.sound`).
  `FAILED_RECHECK` and `FAILED_NONSTANDARD_AXIOM` (`native_decide`, for example)
  are not proved.
- `pass_rate` leaves out theorems lost to infrastructure: `FAILED_CONNECTIVITY_OUTAGE`,
  `FAILED_LLM_ERROR`, `FAILED_ELABORATION` and `FAILED_LEAN_CRASH`. Their number is in
  `infrastructure_failures`, and `pass_rate_all` counts them as failures.
- Each model answer is logged with its reasoning text, token counts and
  `finish_reason`; `length` means the answer was cut off by `--max-tokens`.

Only pool or compare runs whose `harness_version` and manifest `sha256` agree.

## Settings that change what is measured

| Flag | Default | Meaning |
|---|---|---|
| `--sorry-policy` | `reject` | `reject` refuses a tactic containing `sorry`/`admit` before Lean sees it. `allow` sends it to Lean and scores Lean's verdict; a proof containing `sorry` is still never counted as proved |
| `--temperature` | provider default | Sampling temperature for the model |
| `--top-p`, `--thinking` | provider default | Nucleus sampling, and Nemotron's reasoning mode. Fix these, with `--temperature`, before any run that will be reported |
| `--max-steps` | 15 | Tactic budget per theorem |
| `--allow-lean-mismatch` | off | A run stops if the Lean project's toolchain or Mathlib revision differs from the one `benchmark/` pins. This flag runs anyway and marks the run record as not comparable |
| `--sample` | random / stratified | `first` takes file order and exists only to reproduce runs made before this branch |

## Tests

```bash
for f in harness/tests/test_*.py; do python "$f" || break; done
```

Standalone scripts, no Lean server or API key needed.
