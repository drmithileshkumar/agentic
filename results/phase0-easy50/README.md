# Easy-50 · Phase 0 · 30 December 2026

**Lean verified proofs for 13 of 50 attempted problems (26%).** Among 39 problems without a stored proof, 4 were solved in this run.

This report covers the original Phase 0 run only. Later retries and the remaining batches are tracked separately.

The run lasted from 15:15:58 to 19:11:47 IST (3 h 55 min 49 s). The time includes startup.

| Prior proof status | Attempted | Proved | Pass rate | Step limit | Model error |
|---|---:|---:|---:|---:|---:|
| Stored proof | 11 | 9 | 81.8% | 2 | 0 |
| No stored proof | 39 | 4 | 10.3% | 30 | 5 |
| Overall | 50 | 13 | 26.0% | 32 | 5 |

## Proofs for candidates without a stored proof

| # | Candidate | ID | Steps | Model calls |
|---:|---|---|---:|---:|
| 10 | exercise_2_11_3 | 70eaed172fe8 | 6 | 6 |
| 27 | exercise_3_1_3a | 551d98b54777 | 7 | 10 |
| 30 | exercise_3_4_5a | 99a12ca3e404 | 5 | 6 |
| 31 | exercise_4_4_6a | b6f9e9714fdf | 2 | 2 |

## What the logs show

- All 50 statements elaborated. The harness logged 381 tactic steps and 667 model calls, including retries.
- 326 calls (48.9%) logged empty response text. 40 steps exhausted the retries for empty tactics. 5 problems stopped after three consecutive such steps.
- Lean reported an unknown identifier, constant or declaration on 101 steps across 30 problems.
- The runner recorded 0 connectivity errors. The logs do not establish why responses were empty.

## Reproducibility

The model was nvidia/nemotron-3-ultra-550b-a55b via NVIDIA NIM. The runner used master at dbab91a and the benchmark snapshot at 0fc0f1f with leanprover/lean4:v4.33.0-rc1. It attempted the first 50 Easy statements in manifest order with a 10-step limit per problem. The runner loaded the statements without the reference proofs.

The result applies to this ordered sample. The manifest and its verification flags remain unchanged. The proof file contains only the successful attempts, retaining the tactics that advanced or closed the goal. A separate Lean process compiled it with automatic implicit parameters disabled and checked the listed axioms for proof placeholders. All 13 proofs passed with only standard Lean axioms. The compiler issued 17 warnings about redundant tactics or style. The saved tactics are unchanged.

From the benchmark’s Lean project directory, run `lake env lean /path/to/Easy50.lean` using the path to the proof file. This check requires Mathlib and runs without model access.

[Results by problem](results.csv) · [Lean proofs](Easy50.lean)
