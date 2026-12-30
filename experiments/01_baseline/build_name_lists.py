"""Build names/older_names.txt.gz and names/current_endings.txt.gz.

Already done and committed; only needed again if the pinned Mathlib changes.

    python build_name_lists.py --current SRC... --older SRC...

SRC are source folders of Mathlib, Batteries and Lean's own `src`, checked out
at the pinned version (--current) and at earlier versions (--older).

older_names       full names declared in an earlier version and not the current one
current_endings   last part of every name declared in the current version, so that
                  a real lemma written without its namespace can be told apart

Declarations are read from the source text. Names that Lean generates itself are
missed, except the additive copies made by `to_additive`, which are approximated.
"""
import argparse
import gzip
import re
from pathlib import Path

NAME = r"(?:«[^»]+»|[^\s:({\[⦃⟨,«»\])}]+)"
OPEN = re.compile(r"^(namespace|section|noncomputable section|public section|mutual)\b\s*(" + NAME + ")?")
END = re.compile(r"^end\b\s*(" + NAME + ")?")
DECL = re.compile(
    r"(?:^|\s)(?:theorem|lemma|def|abbrev|instance|structure|class|inductive|axiom|opaque|alias|class inductive)\s+(" + NAME + ")")
TO_ADD = re.compile(r"to_additive[^\]\n]*?\s([A-Za-z_][\w.']*)\s*(?:\]|\"|,|$)")
IFF_ALIAS = re.compile(r"alias\s*⟨\s*([^,⟩\s]+)\s*,\s*([^,⟩\s]+)\s*⟩")
ADDITIVE = [("mul", "add"), ("one", "zero"), ("inv", "neg"), ("div", "sub"), ("pow", "nsmul"),
            ("prod", "sum"), ("Mul", "Add"), ("Group", "AddGroup"), ("Monoid", "AddMonoid"),
            ("Subgroup", "AddSubgroup"), ("Submonoid", "AddSubmonoid")]


def additive(name):
    parts = re.split(r"([._])", name)
    table = dict(ADDITIVE)
    return "".join(table.get(p, p) for p in parts)


def names_in(text):
    text = re.sub(r"/-.*?-/", " ", text, flags=re.DOTALL)
    stack, pending = [], ""
    for line in text.splitlines():
        line = line.split("--")[0].rstrip()
        if not line.strip():
            continue
        if m := OPEN.match(line):
            stack.append(m[2] if m[1] == "namespace" else None)
            continue
        if END.match(line):
            if stack:
                stack.pop()
            continue
        if "to_additive" in line:
            pending = line
        found = [m for m in IFF_ALIAS.findall(line) for m in m]
        m = DECL.search(line)
        if m:
            found.append(m[1])
        for name in found:
            if name in ("_", ":", "where") or name.startswith(("«", "$")):
                continue
            prefix = ".".join(s for s in stack if s)
            full = name[7:] if name.startswith("_root_.") else (prefix + "." + name if prefix else name)
            yield full
            if pending:
                yield additive(full)
                if a := TO_ADD.search(pending):
                    yield a[1]
                    if prefix:
                        yield prefix + "." + a[1]
        if m:
            pending = ""


def scan(folders):
    out = set()
    for folder in folders:
        for path in Path(folder).rglob("*.lean"):
            out.update(names_in(path.read_text(encoding="utf-8", errors="replace")))
    return out


def write(path, names):
    path.parent.mkdir(exist_ok=True)
    data = "\n".join(sorted(names)).encode("utf-8")
    path.write_bytes(gzip.compress(data, 9, mtime=0))
    print(f"{path.name}: {len(names)} names, {path.stat().st_size // 1024} KB")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--current", nargs="+", required=True)
    ap.add_argument("--older", nargs="+", required=True)
    args = ap.parse_args()
    current = scan(args.current)
    here = Path(__file__).resolve().parent / "names"
    write(here / "older_names.txt.gz", scan(args.older) - current)
    write(here / "current_endings.txt.gz", {n.rsplit(".", 1)[-1] for n in current})
