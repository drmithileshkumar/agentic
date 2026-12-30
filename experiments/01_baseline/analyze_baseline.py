"""Analyse experiment 1.

    python experiments/01_baseline/analyze_baseline.py                     both models
    python experiments/01_baseline/analyze_baseline.py --runs DIR [DIR]    any run folders, older ones too
    python experiments/01_baseline/analyze_baseline.py --agreement A.csv B.csv

Writes report.md, results.json, failed_tactics.csv, and the sheet two people
fill in to check the labels (label_sheet.csv, with the program's own labels
kept apart in label_key.csv). Reads the logs and never changes them.
"""
import argparse
import csv
import json
import random
import re
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[1]), str(HERE)]

from labels import LABELS, exists_elsewhere, label_step, wrote_whole_theorem

# Kept equal to harness.lean_agent.INFRASTRUCTURE_RESULTS by a test; repeated here
# so that the analysis needs nothing but Python.
INFRASTRUCTURE = {"FAILED_CONNECTIVITY_OUTAGE", "FAILED_LLM_ERROR", "FAILED_ELABORATION", "FAILED_LEAN_CRASH"}
TIERS = [("E", "Easy"), ("M", "Medium"), ("H", "Hard")]
RESAMPLES = 2000
SHEET_SIZE = 100


class Attempt:
    def __init__(self, path, events, known):
        self.path = path
        last = events[-1]
        done = [e for e in events if e.get("event") == "done"]
        self.result = done[-1]["result"] if done else None
        theorem = last.get("theorem") or ""
        meta = last if last.get("problem_id") else known.get(" ".join(theorem.split()), {})
        self.theorem = meta.get("problem_id") or theorem
        self.name = meta.get("name") or theorem.replace("import Mathlib", "").strip()[:60]
        self.tier, self.source = meta.get("tier"), meta.get("source")
        self.repeat = last.get("repeat", 1)
        # Steps lost to the network are not something the model did.
        self.steps = sorted((e for e in events if e.get("event") == "step"
                             and e.get("outcome") != "connectivity_error"), key=lambda e: e.get("step") or 0)
        for s in self.steps:
            s["label"], s["names"] = label_step(s)

    @property
    def usable(self):
        return self.result is not None and self.result not in INFRASTRUCTURE

    @property
    def proved(self):
        return self.result == "PROVED"


def known_problems():
    """Tier and source by theorem text, for logs written before these were recorded."""
    path = HERE.parents[1] / "benchmark" / "problems" / "candidates.jsonl"
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            e = json.loads(line)
            text = " ".join(f"import Mathlib {e['statement']} := by sorry".split())
            out[text] = {"problem_id": e["id"], "name": e["name"], "tier": e["tier"], "source": e["source_dataset"]}
    return out


def load(folder, known):
    attempts = []
    for path in sorted(Path(folder).rglob("proof_*.jsonl")):
        events = []
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                events.append(event)
        if events:
            attempts.append(Attempt(path, events, known))
    return attempts


# ---- statistics ------------------------------------------------------------

def by_theorem(attempts):
    groups = defaultdict(list)
    for a in attempts:
        groups[a.theorem].append(a)
    return list(groups.values())


def interval(values):
    values = sorted(v for v in values if v is not None)
    if len(values) < 20:
        return None
    return [values[int(0.025 * len(values))], values[min(int(0.975 * len(values)), len(values) - 1)]]


def rate(groups, hit, total=lambda a: 1, seed=0):
    """Ratio over attempts, with a 95% interval that resamples theorems."""
    pairs = [(sum(hit(a) for a in g), sum(total(a) for a in g)) for g in groups]
    n = sum(p[1] for p in pairs)
    if not n:
        return None
    rng, draws = random.Random(seed), []
    for _ in range(RESAMPLES):
        pick = rng.choices(pairs, k=len(pairs))
        den = sum(p[1] for p in pick)
        draws.append(sum(p[0] for p in pick) / den if den else None)
    hits = sum(p[0] for p in pairs)
    return {"hits": hits, "of": n, "theorems": len(groups), "rate": hits / n, "interval": interval(draws)}


def follow_counts(labels, target):
    """[target then target, target then any, other error then target, other error then any]"""
    c = [0, 0, 0, 0]
    for before, after in zip(labels, labels[1:]):
        if before is None:
            continue
        k = 0 if before in target else 2
        c[k] += after in target
        c[k + 1] += 1
    return c


def difference(c):
    return c[0] / c[1] - c[2] / c[3] if c[1] and c[3] else None


def persistence(attempts, target, seed=0):
    """Does an error of the *target* kind follow itself more than chance allows?

    Comparing the two rates directly is not enough: some theorems simply draw
    more of these errors, and short sequences bias the comparison. So the errors
    of each attempt are shuffled among the steps where that attempt failed. That
    keeps how often each error occurs in each attempt and removes only the order.
    The effect is the observed difference minus the average shuffled one.
    """
    rng = random.Random(seed)
    groups = by_theorem([a for a in attempts if len(a.steps) > 1])
    observed, shuffled = [], []
    all_draws = [[0, 0, 0, 0] for _ in range(RESAMPLES)]
    for g in groups:
        obs, mean = [0, 0, 0, 0], [0.0] * 4
        for a in g:
            labels = [s["label"] for s in a.steps]
            c = follow_counts(labels, target)
            obs = [x + y for x, y in zip(obs, c)]
            spots = [i for i, l in enumerate(labels) if l is not None]
            kinds = [labels[i] for i in spots]
            if len({k in target for k in kinds}) < 2:      # order cannot matter
                for d in all_draws:
                    for i in range(4):
                        d[i] += c[i]
                mean = [x + y for x, y in zip(mean, c)]
                continue
            for d in all_draws:
                rng.shuffle(kinds)
                for i, kind in zip(spots, kinds):
                    labels[i] = kind
                r = follow_counts(labels, target)
                for i in range(4):
                    d[i] += r[i]
                    mean[i] += r[i] / RESAMPLES
        observed.append(obs)
        shuffled.append(mean)
    total = [sum(o[i] for o in observed) for i in range(4)]
    diff = difference(total)
    null = [d for d in map(difference, all_draws) if d is not None]
    if diff is None or not null:
        return {"counts": total, "difference": None}
    centre = statistics.fmean(null)
    p = (1 + sum(abs(d - centre) >= abs(diff - centre) - 1e-12 for d in null)) / (1 + len(null))
    boot = []
    index = range(len(observed))
    for _ in range(RESAMPLES):
        pick = rng.choices(index, k=len(observed))
        o = difference([sum(observed[j][i] for j in pick) for i in range(4)])
        s = difference([sum(shuffled[j][i] for j in pick) for i in range(4)])
        boot.append(None if o is None or s is None else o - s)
    return {"counts": total, "after_same": total[0] / total[1], "after_other": total[2] / total[3],
            "difference": diff, "by_chance": centre, "effect": diff - centre,
            "interval": interval(boot), "p": p, "theorems": len(groups)}


def paired(first, second, seed=0):
    """Pass rate of *first* minus *second* on the theorems both attempted."""
    a, b = ({g[0].theorem: statistics.fmean(x.proved for x in g) for g in by_theorem(r)} for r in (first, second))
    diffs = [a[t] - b[t] for t in sorted(a.keys() & b.keys())]
    if not diffs:
        return None
    rng = random.Random(seed)
    return {"theorems": len(diffs), "difference": statistics.fmean(diffs),
            "interval": interval([statistics.fmean(rng.choices(diffs, k=len(diffs))) for _ in range(RESAMPLES)])}


def repeats_failed_tactic(attempt):
    failed = set()
    for s in attempt.steps:
        tactic = " ".join(str(s.get("tactic") or "").split())
        if s["label"] and tactic:
            if tactic in failed:
                return True
            failed.add(tactic)
    return False


def same_name_again(attempts):
    """Of invented names that follow an invented name, how many are the same one."""
    same = new = 0
    for a in attempts:
        for x, y in zip(a.steps, a.steps[1:]):
            if x["label"] == y["label"] == "invented_name":
                if set(x["names"]) & set(y["names"]):
                    same += 1
                else:
                    new += 1
    return {"same": same, "new": new}


def misscored(attempts):
    """[tactics, proofs] an older harness accepted although Lean could not find a name in them.

    Early harness versions read Lean's "Unknown identifier" as success, and those
    before 0.4.1 still did when the tactic closed the goal.
    """
    bad = [(a, s) for a in attempts for s in a.steps if s["label"] is None
           and re.search(r"unknown (identifier|constant)", " ".join(map(str, s.get("lean_messages") or [])), re.I)]
    return [len(bad), len({a.path for a, s in bad if a.proved})]


def analyse(attempts):
    use = [a for a in attempts if a.usable]
    groups = by_theorem(use)
    steps = [s for a in use for s in a.steps]
    bad = [s for s in steps if s["label"]]
    invented = [n for s in bad if s["label"] == "invented_name" for n in s["names"]]
    proofs = [len(a.steps) for a in use if a.proved]
    finish = [r.get("finish_reason") for s in steps for r in s.get("retry_attempts") or []]

    def tier(code):
        return [g for g in groups if g[0].tier == code]
    return {
        "attempts": len(attempts), "usable": len(use), "theorems": len(groups),
        "lost": dict(Counter(a.result or "UNFINISHED" for a in attempts if not a.usable)),
        "lost_by_tier": dict(Counter(a.tier or "unknown" for a in attempts if not a.usable)),
        "pass_rate": {"All": rate(groups, lambda a: a.proved),
                      **{name: rate(tier(code), lambda a: a.proved) for code, name in TIERS}},
        "pass_rate_by_source": {s: rate([g for g in groups if g[0].source == s], lambda a: a.proved)
                                for s in sorted({g[0].source for g in groups if g[0].source})},
        "proved_at_least_once": sum(any(a.proved for a in g) for g in groups),
        "misscored": misscored(use),
        "steps": len(steps), "failed_steps": len(bad),
        "labels": {k: {"All": sum(s["label"] == k for s in bad),
                       **{name: sum(s["label"] == k for g in tier(code) for a in g for s in a.steps)
                          for code, name in TIERS}} for k in LABELS},
        "attempts_with_invented_name": rate(groups, lambda a: any(s["label"] == "invented_name" for s in a.steps)),
        "invented_share": rate(groups, lambda a: sum(s["label"] == "invented_name" for s in a.steps),
                               lambda a: sum(s["label"] is not None for s in a.steps)),
        "invented_but_exists_elsewhere": [sum(map(exists_elsewhere, invented)), len(invented)],
        "top_invented": Counter(invented).most_common(15),
        "main": persistence(use, {"invented_name"}),
        "main_with_outdated": persistence(use, {"invented_name", "outdated_name"}),
        "after_invented": same_name_again(use),
        "repeats_failed_tactic": rate(groups, repeats_failed_tactic),
        "steps_to_proof": {"median": statistics.median(proofs), "longest": max(proofs)} if proofs else None,
        "whole_theorem_answers": [sum(map(wrote_whole_theorem, steps)), len(steps)],
        "cut_off_answers": [sum(f == "length" for f in finish), len(finish)],
    }


# ---- output ----------------------------------------------------------------

def pct(x):
    return "n/a" if x is None else f"{100 * x:.1f}%"


def points(x):
    return f"{100 * x:+.1f}"


def with_interval(r):
    if not r:
        return "n/a"
    span = f" ({pct(r['interval'][0])} to {pct(r['interval'][1])})" if r["interval"] else ""
    return f"{pct(r['rate'])}{span}, {r['hits']}/{r['of']}"


def main_text(m):
    if m.get("difference") is None:
        return "Not enough errors of both kinds to compare."
    c = m["counts"]
    span = f", 95% interval {points(m['interval'][0])} to {points(m['interval'][1])}" if m["interval"] else ""
    return (f"After an invented name, the next tactic had another one {c[0]} times out of {c[1]} "
            f"({pct(m['after_same'])}). After any other error it had one {c[2]} times out of {c[3]} "
            f"({pct(m['after_other'])}).\n\nThe gap is {points(m['difference'])} points. Shuffling the errors within "
            f"each attempt gives {points(m['by_chance'])} on average, so the effect of the order is "
            f"**{points(m['effect'])} points{span}** (permutation p = {m['p']:.4f}, {m['theorems']} theorems).")


def report(results, pair):
    out = ["# Experiment 1: baseline results", "",
           "Intervals are 95% and resample theorems. Attempts lost to the API or to Lean are left out."]
    for name, r in results.items():
        out += ["", f"## {name}", "",
                f"{r['usable']} usable attempts on {r['theorems']} theorems. Lost: "
                + (", ".join(f"{k} {v}" for k, v in r["lost"].items()) or "none")
                + (". By tier: " + ", ".join(f"{k} {v}" for k, v in r["lost_by_tier"].items()) if r["lost"] else "") + ".",
                *(["", "**Do not quote these numbers.** An older harness accepted %d tactics here although Lean could "
                   "not find a name in them, and %d of the proofs counted as proved contain one. Invented names are "
                   "therefore undercounted and the pass rate may be too high." % tuple(r["misscored"])]
                  if r["misscored"][0] else []),
                "", "### Main comparison", "", main_text(r["main"]), "",
                f"Of the invented names that directly follow another, {r['after_invented']['same']} repeat the same name "
                f"and {r['after_invented']['new']} are new.", "",
                "Counting outdated names together with invented ones: "
                + (f"effect {points(r['main_with_outdated']['effect'])} points, p = {r['main_with_outdated']['p']:.4f}."
                   if r["main_with_outdated"].get("difference") is not None else "not enough data."),
                "", "### Pass rate", "", "| Group | Proved |", "|---|---|"]
        out += [f"| {k} | {with_interval(v)} |" for k, v in {**r["pass_rate"], **r["pass_rate_by_source"]}.items() if v]
        out += ["", f"Proved in at least one attempt: {r['proved_at_least_once']} of {r['theorems']} theorems.",
                "", "### Why tactics failed", "",
                f"{r['failed_steps']} of {r['steps']} tactics were not accepted.", "",
                "| Label | All | Easy | Medium | Hard | Meaning |", "|---|---|---|---|---|---|"]
        n = max(r["failed_steps"], 1)
        out += [f"| {k} | {v['All']} ({pct(v['All'] / n)}) | {v['Easy']} | {v['Medium']} | {v['Hard']} | {LABELS[k]} |"
                for k, v in sorted(r["labels"].items(), key=lambda kv: -kv[1]["All"])]
        e, total = r["invented_but_exists_elsewhere"]
        out += ["", f"- Attempts with an invented name: {with_interval(r['attempts_with_invented_name'])}",
                f"- Invented names whose last part exists under another path in this Mathlib: {e} of {total}",
                f"- Attempts that repeat a tactic Lean had already refused: {with_interval(r['repeats_failed_tactic'])}",
                "- Tactics in a proof: " + ("median {median}, longest {longest}".format(**r["steps_to_proof"])
                                            if r["steps_to_proof"] else "no proofs"),
                "- Answers that were a whole theorem: %d of %d" % tuple(r["whole_theorem_answers"]),
                "- Answers cut off by the token limit: %d of %d" % tuple(r["cut_off_answers"]),
                "", "Most frequent invented names: " + (", ".join(f"`{k}` ({v})" for k, v in r["top_invented"]) or "none")]
    if pair:
        a, b, p = pair
        out += ["", "## The two models", "",
                f"{a} minus {b}: {points(p['difference'])} points"
                + (f" ({points(p['interval'][0])} to {points(p['interval'][1])})" if p["interval"] else "")
                + f", on the same {p['theorems']} theorems."]
    return "\n".join(out) + "\n"


def write_csv(path, header, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def write_sheets(out, runs):
    rows = []
    for name, attempts in runs.items():
        for a in attempts:
            if a.usable:
                rows += [(name, a, s) for s in a.steps if s["label"]]
    write_csv(out / "failed_tactics.csv",
              ["model", "theorem", "tier", "repeat", "step", "label", "names", "tactic", "lean_message"],
              [[m, a.name, a.tier, a.repeat, s.get("step"), s["label"], " ".join(s["names"]), s.get("tactic"),
                " ".join(map(str, s.get("lean_messages") or []))[:2000]] for m, a, s in rows])
    # At most one tactic per attempt, so one stubborn attempt cannot fill the sheet.
    rng = random.Random(0)
    rng.shuffle(rows)
    seen, sample = set(), []
    for m, a, s in rows:
        if a.path not in seen and len(sample) < SHEET_SIZE:
            seen.add(a.path)
            sample.append((m, a, s))
    write_csv(out / "label_sheet.csv", ["row", "goal", "tactic", "lean_message", "your_label"],
              [[i, s.get("goal_before"), s.get("tactic"), " ".join(map(str, s.get("lean_messages") or []))[:2000], ""]
               for i, (m, a, s) in enumerate(sample, 1)])
    write_csv(out / "label_key.csv", ["row", "model", "theorem", "step", "label"],
              [[i, m, a.name, s.get("step"), s["label"]] for i, (m, a, s) in enumerate(sample, 1)])


def kappa(x, y):
    n = len(x)
    agree = sum(a == b for a, b in zip(x, y)) / n
    cx, cy = Counter(x), Counter(y)
    chance = sum(cx[k] * cy[k] for k in cx) / n ** 2
    return agree, (agree - chance) / (1 - chance) if chance < 1 else 1.0


def read_column(path, column):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return {r["row"]: r[column].strip() for r in csv.DictReader(f)}


def agreement(first, second, key):
    a, b, k = read_column(first, "your_label"), read_column(second, "your_label"), read_column(key, "label")
    wrong = sorted({v for d in (a, b) for v in d.values() if v and v not in LABELS})
    if wrong:
        sys.exit("These are not labels: %s\nUse: %s" % (", ".join(wrong), ", ".join(LABELS)))
    rows = [r for r in k if a.get(r) and b.get(r)]
    if not rows:
        sys.exit("No row has a label from both people.")
    print(f"{len(rows)} of {len(k)} rows have both labels")
    for title, x, y in (("Person 1 and person 2", a, b), ("Person 1 and the program", a, k),
                        ("Person 2 and the program", b, k)):
        same, kap = kappa([x[r] for r in rows], [y[r] for r in rows])
        print(f"{title}: agree on {pct(same)}, Cohen's kappa {kap:.2f}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    base = HERE.parents[1] / "logs" / "01_baseline"
    ap.add_argument("--runs", nargs="+", help="run folders (default: logs/01_baseline/ultra and lightning)")
    ap.add_argument("--pool", action="store_true", help="treat all --runs as one data set")
    ap.add_argument("--out", help="folder for the output (default: logs/01_baseline/analysis)")
    ap.add_argument("--agreement", nargs=2, metavar="CSV", help="compare two filled-in label sheets")
    args = ap.parse_args()
    out = Path(args.out) if args.out else base / "analysis"
    if args.agreement:
        agreement(*args.agreement, out / "label_key.csv")
        return
    folders = [Path(p) for p in args.runs] if args.runs else [
        base / m for m in ("ultra", "lightning") if (base / m).is_dir()]
    if missing := [str(f) for f in folders if not f.is_dir()]:
        sys.exit("No such folder: " + ", ".join(missing))
    known = known_problems()
    runs = {f.name: load(f, known) for f in folders}
    if args.pool:
        runs = {"pooled": [a for r in runs.values() for a in r]}
    runs = {k: v for k, v in runs.items() if any(a.usable for a in v)}
    if not runs:
        sys.exit("No finished attempts found.")
    results = {name: analyse(attempts) for name, attempts in runs.items()}
    pair = None
    if len(runs) == 2:
        a, b = runs
        if p := paired([x for x in runs[a] if x.usable], [x for x in runs[b] if x.usable]):
            pair = (a, b, p)
    out.mkdir(parents=True, exist_ok=True)
    text = report(results, pair)
    (out / "report.md").write_text(text, encoding="utf-8")
    (out / "results.json").write_text(json.dumps({"runs": results, "models": pair}, indent=2), encoding="utf-8")
    write_sheets(out, runs)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(text)
    print(f"Written to {out}")


if __name__ == "__main__":
    main()
