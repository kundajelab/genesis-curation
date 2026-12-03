"""Row order of a curated sheet: reliable, good-quality samples first.

A sheet run from the top and stopped part way should already hold the best data, so rows are
written in three tiers, each sorted by sample_id (which keeps a study's rows together):

0. Reads served by ENA, with no quality warning.
1. Reads served by ENA, with a weaker signal that still passed the sheet's floors:
   - rna-seq: under 0.3 of sampled reads on genes (rRNA- or organelle-rich);
   - atac-seq: TSS enrichment under 2, or over 0.8 of fragments on the organelles;
   - tss-seq: under 0.35 of 5' ends within 100 bp of an annotated start;
   - dap-seq: a TF library under 3M reads (controls stay with tier 0, since treatments need
     them).
2. Reads served by GSA (download.cncb.ac.cn), which often fails or drops long downloads.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .tables import Sheet

GSA_HOST = "download.cncb.ac.cn"


def number(row: Mapping[str, Any], name: str) -> float | None:
    try:
        return float(row.get(name) or "")
    except TypeError, ValueError:
        return None


def below(row: Mapping[str, Any], name: str, floor: float) -> bool:
    value = number(row, name)
    return value is not None and value < floor


def above(row: Mapping[str, Any], name: str, ceiling: float) -> bool:
    value = number(row, name)
    return value is not None and value > ceiling


WEAK: dict[str, Callable[[Mapping[str, Any]], bool]] = {
    "rna-seq": lambda qc: below(qc, "gene_fraction", 0.3),
    "atac-seq": lambda qc: below(qc, "tss_enrichment", 2.0) or above(qc, "organelle_fraction", 0.8),
    "tss-seq": lambda qc: below(qc, "near_TSS_100", 0.35),
    "dap-seq": lambda qc: qc.get("role") != "control" and below(qc, "read_count", 3_000_000),
}


def tier(workflow: str, row: Mapping[str, Any], qc: Sequence[Mapping[str, Any]]) -> int:
    if any(GSA_HOST in str(row.get(name) or "") for name in ("read1_url", "read2_url")):
        return 2
    weak = WEAK.get(workflow)
    return 1 if weak and any(weak(item) for item in qc) else 0


def ordered(
    workflow: str, rows: Sequence[dict[str, str]], runs_qc: Sequence[Mapping[str, Any]] = ()
) -> list[dict[str, str]]:
    """Sheet rows by tier, then sample_id; `runs_qc` rows are matched by run accession."""
    by_run = {str(row["run"]): row for row in runs_qc if row.get("run")}

    def key(row: dict[str, str]) -> tuple[int, str]:
        qc = [by_run[run] for run in Sheet.row_runs(row) if run in by_run]
        return tier(workflow, row, qc), row["sample_id"]

    return sorted(rows, key=key)
