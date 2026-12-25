"""New labels for a released table, without the rest of a rebuild.

A rebuild of a released species can drop good rows (duplicate checks and measurements it cannot
repeat offline) and can turn a name read from a sample's own words into a vaguer one. `relabel`
takes only the label columns of the rebuild, run by run, and keeps every row, sample_id and
measurement of the released table. A label is left as released when the new one says less:
- treatment: a curated entry always stands; a name for the sample's own words is not replaced
  by none or `other`, nor a model's or reviewer's answer by a pattern's;
- tissue and genotype: a stated class is not replaced by "not stated".
Rows the rebuild leaves out, and runs it adds, are reported and not applied.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Sequence
from typing import Any

from .classify import LACKS_CONTROL

LABELS = ("treatment", "tissue", "genotype")
UNSTATED = {"", "not stated", "unknown"}
VAGUE = {"", "other"}
Row = dict[str, str]


def own_words(text: str) -> str:
    """A treatment text without the notes the builder adds from titles."""
    parts = (part.strip() for part in text.split(" | "))
    return " | ".join(p for p in parts if p != LACKS_CONTROL and not p.lower().startswith("title:"))


def treatment_stands(old: Row, new: Row) -> bool:
    """Whether the rebuilt treatment replaces the released one."""
    before, after = old.get("treatment_canonical", ""), new.get("treatment_canonical", "")
    was, now = old.get("treatment_basis", ""), new.get("treatment_basis", "")
    if now == "curated":
        return True
    if was == "curated":
        return False
    if was == "review" and now != "review" and not (before in VAGUE and after not in VAGUE):
        return False
    if not own_words(old.get("treatment_text", "")) or before in VAGUE:
        return True  # the released label came from titles alone, or named nothing
    return after not in VAGUE and not (was == "model" and now != "model")


def label_columns(label: str, columns: Sequence[str]) -> list[str]:
    more = {"unnamed_mutant"} if label == "genotype" else set()
    return [c for c in columns if c == label or c.startswith(f"{label}_") or c in more]


def relabel(released: Sequence[Row], rebuilt: Sequence[Row]) -> tuple[list[Row], dict[str, Any]]:
    """The released rows with the rebuild's labels, and what changed, was kept or differs."""
    fresh = {row["run"]: row for row in rebuilt}
    shared = [c for c in released[0] if rebuilt and c in rebuilt[0]] if released else []
    columns = {label: label_columns(label, shared) for label in LABELS}
    rows: list[Row] = []
    moves: Counter[tuple[str, str, str]] = Counter()
    kept: Counter[str] = Counter()
    studies: dict[str, set[str]] = defaultdict(set)
    dropped: list[str] = []
    for old in released:
        new = fresh.get(old["run"])
        row = dict(old)
        rows.append(row)
        if old.get("in_sheet") != "yes" or new is None:
            continue
        if new.get("in_sheet") != "yes":
            dropped.append(old["run"])
        if not any(new.get(label) for label in LABELS):
            continue  # left out before it was classified
        for label in LABELS:
            names = columns[label]
            if all(old[c] == new[c] for c in names):
                continue
            main = "genotype_class" if label == "genotype" and "genotype_class" in names else label
            if label == "treatment":
                stands = treatment_stands(old, new)
            else:
                stands = new.get(main, "") not in UNSTATED or old.get(main, "") in UNSTATED
            if not stands:
                kept[label] += 1
                continue
            row.update({c: new[c] for c in names})
            studies[old.get("study", "")].add(old["run"])
            if old.get(main, "") != new.get(main, ""):
                moves[(main, old.get(main, ""), new.get(main, ""))] += 1
    known = {row["run"] for row in released}
    report = {
        "rows": len(rows),
        "changed": len({run for runs in studies.values() for run in runs}),
        "kept_as_released": dict(kept),
        "changes": [
            {"column": column, "from": before, "to": after, "runs": count}
            for (column, before, after), count in moves.most_common()
        ],
        "changed_by_study": {
            study: len(runs) for study, runs in sorted(studies.items(), key=lambda i: -len(i[1]))
        },
        "left_out_by_rebuild": dropped,
        "added_by_rebuild": [
            row["run"]
            for row in rebuilt
            if row["run"] not in known and row.get("in_sheet") == "yes"
        ],
    }
    return rows, report
