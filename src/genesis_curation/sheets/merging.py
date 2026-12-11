"""DAP-seq merge groups: the runs of one experiment, to merge before calling peaks.

An experiment is one TF in one study (runs-qc `merge_group`: the label without read lengths,
lanes or replicate numbers). Its replicates and the runs that sequence one replicate again are
merged, and so are the controls they use, then peaks are called once (Adam He, 2026-12-11). The
sheet keeps one row per run, so per-run QC can still leave a run out before merging.

`with_groups` adds the `merge_group` column to a DAP-seq sheet: the experiment for a treatment
row, `-` for a control row (a control is merged with the others its group's treatments use).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

from .tables import Sheet

COLUMN = "merge_group"


def with_groups(
    sheet: Sequence[dict[str, str]],
    runs_qc: Sequence[dict[str, str]],
    *,
    only_merged: bool = False,
) -> tuple[list[dict[str, str]], dict[str, int]]:
    """The sheet's rows with `merge_group`, and counts for the log. With `only_merged`, only the
    experiments of more than one row and the controls they use."""
    qc_by_run = {row["run"]: row for row in runs_qc if row.get("in_sheet") == "yes"}
    rows: list[dict[str, str]] = []
    for row in sheet:
        if row["control_sample"] == "-":
            rows.append(row | {COLUMN: "-"})
            continue
        groups = {qc_by_run[run].get(COLUMN, "") for run in Sheet.row_runs(row) if run in qc_by_run}
        if len(groups) != 1 or not (group := groups.pop()):
            raise ValueError(f"{row['sample_id']}: no single {COLUMN} in the runs-qc")
        rows.append(row | {COLUMN: group})
    sizes = Counter(row[COLUMN] for row in rows if row[COLUMN] != "-")
    merged = {group for group, size in sizes.items() if size > 1}
    if only_merged:
        treatments = [row for row in rows if row[COLUMN] in merged]
        keep = {row["sample_id"] for row in treatments} | {
            row["control_sample"] for row in treatments
        }
        rows = [row for row in rows if row["sample_id"] in keep]
    layouts = {
        group: {row["read2_url"] == "-" for row in rows if row[COLUMN] == group} for group in merged
    }
    counts = {
        "rows": len(rows),
        "experiments": len(sizes),
        "merged_experiments": len(merged),
        "merged_rows": sum(sizes[group] for group in merged),
        "mixed_layout_experiments": sum(len(kinds) > 1 for kinds in layouts.values()),
    }
    return rows, counts
