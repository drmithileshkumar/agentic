# Experiment 1: baseline

A model proves Lean theorems one tactic at a time and sees Lean's reply after
each one. Main question: when Lean says a lemma does not exist, does the model
stop inventing lemmas?

300 theorems (100 Easy, 100 Medium, 100 Hard), three attempts each, 15 tactics
per attempt, with two models: Nemotron 3 Ultra and Nemotron 3.5 Lightning, both
on NVIDIA's API. All settings are in `settings.py`. Do not change them, or
`problems.txt`, once a run has started.

## Run it (Linux)

All commands are run from the top folder of the repository.

**1. Install, once**

```bash
git checkout experiment/01-baseline
python3 -m venv harness-venv
source harness-venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # then put the NVIDIA key in .env
```

**2. Lean, once.** This experiment needs Lean v4.33.0-rc1 and Mathlib v4.33.0-rc1.
If a project with exactly these is already built, use it:

```bash
export LEAN_PROJECT_DIR=/path/to/that/project
```

Otherwise build the one in this repository (downloads about 3 GB):

```bash
cd benchmark && lake exe cache get && lake build && cd ..
```

**3. Check the setup.** It tests the key, both models, Lean, and all 300 statements,
and says what to fix.

```bash
python experiments/01_baseline/run.py --check
```

**4. Trial.** Six theorems for each model, then an estimate of the full run time.

```bash
python experiments/01_baseline/run.py --model ultra --trial
python experiments/01_baseline/run.py --model lightning --trial
```

**5. Full run.** One model after the other, since both share the key's rate limit.
`tmux` keeps it going after you close the terminal.

```bash
tmux new -s baseline
python experiments/01_baseline/run.py --model ultra
python experiments/01_baseline/run.py --model lightning
```

If it stops for any reason, give the same command again. It continues where it was.
`--workers 4` and `--calls-per-minute 30` are the defaults. Each worker needs about
3 GB of memory. NVIDIA's free limit is reported to be 40 calls a minute.

**6. Results**

```bash
python experiments/01_baseline/analyze_baseline.py
```

This writes `logs/01_baseline/analysis/report.md`. Send back the whole
`logs/01_baseline` folder: it holds every prompt, answer and Lean message.

## Checking the labels by hand

The analysis writes `label_sheet.csv` with 100 failed tactics. Two people each fill
in their own copy of the `your_label` column, using the label names in `labels.py`,
without looking at `label_key.csv` or at each other's. Then:

```bash
python experiments/01_baseline/analyze_baseline.py --agreement person1.csv person2.csv
```

## What to know when writing it up

- **Main comparison.** How often an invented name follows an invented name, against
  how often it follows any other error. Some theorems draw more invented names than
  others, which makes a gap appear by itself. So the errors of each attempt are
  shuffled 2,000 times, and only the part of the gap that shuffling does not
  reproduce counts as an effect.
- **Hidden names.** Lean's interface for programs does not name an unknown lemma
  inside `rw [...]`; it says only "internal exception abortTactic". The harness then
  asks Lean about each name, and adds Lean's answer to what the model sees. Earlier
  runs did not do this, so their counts of invented lemmas are too low.
- **Older runs.** Harness versions before 0.4.1 could accept a tactic although Lean could
  not find a name in it. The report warns when a run contains such tactics; do not
  quote its numbers.
- **Outdated names** are names declared in Mathlib, Batteries or Lean at v4.9.0,
  v4.16.0 or v4.24.0 and not at v4.33.0-rc1. They were read from the source text, so a
  few are missed, and names from other versions count as invented.
- **Whole answers.** The model sometimes answers with a whole theorem. Only its first
  tactic is used. The report says how often this happened.
- **Library search** (`exact?`, `apply?` and similar) is refused, and the model is told so.
- The theorems come from miniF2F and ProofNet, which are public, so the models may
  have seen some of them.

## Files

| File | What it is |
|---|---|
| `settings.py` | Models, repeats, sampling settings and prompt |
| `problems.txt` | The frozen list of 300 theorem ids, drawn by `draw_problems.py` |
| `run.py` | Setup check, trial and full run |
| `labels.py` | The label given to each failed tactic, and the rules |
| `analyze_baseline.py` | Results, statistics and the sheet for hand labelling |
| `names/` | Name lists made by `build_name_lists.py` |
