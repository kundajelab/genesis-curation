"""Merge groups: the sheet rows to merge before calling peaks or counting, one name per group.

Every curated sheet, and its low-replicate subset, carries a `merge_group` column (added by
`with_groups`, after `order` and before `low-replicate`). A row that is merged with no other
has a blank `merge_group`, which genesis-preprocessing reads as the row's own `sample_id`;
a blank keeps the sheets smaller than repeating the name.

- dap-seq: an experiment is one TF in one study (runs-qc `merge_group`: the label without read
  lengths, lanes or replicate numbers). Its replicates and the runs that sequence one replicate
  again are merged, and so are the controls they use, then peaks are called once (Adam He,
  2026-12-11). The treatments of an experiment of more than one row share the experiment's
  name. A control row is its own group: the controls merged with an experiment are the ones
  its rows name in `control_sample`.
- Other workflows: every row is its own group.

The sheet keeps one row per run, so per-run QC can still leave a run out before merging.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

from .tables import Sheet

COLUMN = "merge_group"


def experiments(
    sheet: Sequence[dict[str, str]], runs_qc: Sequence[dict[str, str]]
) -> dict[str, str]:
    """The runs-qc experiment of each DAP-seq treatment row, by sample_id."""
    qc_by_run = {row["run"]: row for row in runs_qc if row.get("in_sheet") == "yes"}
    found: dict[str, str] = {}
    for row in sheet:
        if row["control_sample"] == "-":
            continue
        groups = {qc_by_run[run].get(COLUMN, "") for run in Sheet.row_runs(row) if run in qc_by_run}
        if len(groups) != 1 or not (group := groups.pop()):
            raise ValueError(f"{row['sample_id']}: no single {COLUMN} in the runs-qc")
        found[row["sample_id"]] = group
    return found


def with_groups(
    workflow: str,
    sheet: Sequence[dict[str, str]],
    runs_qc: Sequence[dict[str, str]],
) -> tuple[list[dict[str, str]], dict[str, int]]:
    """The sheet's rows, in order, with `merge_group`, and counts for the log."""
    found = experiments(sheet, runs_qc) if workflow == "dap-seq" else {}
    sizes = Counter(found.values())
    merged = {group for group, size in sizes.items() if size > 1}
    rows = [
        row | {COLUMN: group if (group := found.get(row["sample_id"])) in merged else ""}
        for row in sheet
    ]
    layouts = {
        group: {row.get("read2_url", "-") == "-" for row in rows if row[COLUMN] == group}
        for group in merged
    }
    counts = {
        "rows": len(rows),
        "groups": len({row[COLUMN] or row["sample_id"] for row in rows}),
        "merged_groups": len(merged),
        "merged_rows": sum(sizes[group] for group in merged),
        "mixed_layout_groups": sum(len(kinds) > 1 for kinds in layouts.values()),
    }
    return rows, counts
