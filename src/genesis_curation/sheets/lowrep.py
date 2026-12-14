"""Low-replicate subsets of a curated sheet: at most N samples per tissue x genotype x treatment.

A curated sheet is already one species and one modality. Its low-replicate subset keeps, for
each combination of tissue, genotype and treatment, at most `limit` samples (default 3), so a
first round of processing covers many conditions without spending most of its time on
replicates. The subset has the same columns as the sheet; rows keep their order.

What counts as one sample:
- rna-seq, atac-seq, tss-seq: a BioSample (runs-qc `sample`); every row of a chosen BioSample is
  kept, since runs of one BioSample are the same library or sequencing of it, not replicates.
- scatac-reads: a sheet row (one library).
- dap-seq: an experiment (runs-qc `merge_group`: one TF in one study, replicates and re-sequenced
  runs together), so a cap never splits an experiment; a row where the runs-qc has none.

How the group of a sample is decided (runs-qc columns):
- tissue: the tissue class (leaf, root, ...).
- genotype: the specific line. Reference-genotype samples form one group. Mutants, transgenics
  and other accessions are grouped by their genotype text, so the same line in two studies is
  one group.
- treatment: untreated controls form one group. A treatment is grouped by its text.
- A value that is not stated (or a genotype or treatment known only from a run title, which
  means something only inside its study) is not assumed to match another study's: such a
  sample is grouped within its study.
- dap-seq has no tissue or treatment: a group is one TF (the label without its replicate
  suffix) on one genotype's DNA. Control libraries are all kept.

Which samples are kept in a group with more than `limit`: one from each study in turn, so the
group spans as many studies as it can, deepest sample (most reads) first. For BioSample-based
modalities (RNA-seq, ATAC-seq, TSS-seq, scATAC), single-run BioSamples are preferred over
multi-run BioSamples (deepest first), falling back to multi-run BioSamples (fewest runs first,
then deepest) only when fewer than `limit` single-run BioSamples exist in the group.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Sequence

from . import treatment_ontology
from .tables import Sheet

LIMIT = 3

NOT_STATED = {"", "not stated", "-", "na", "n/a"}
NOISE = re.compile(r"^(isolate|ecotype|cultivar|genotype|strain)\s*:\s*", re.I)
EMPTY_PART = {"not applicable", "not collected", "missing", "none", "na", "n/a", "unknown"}
# Replicate suffixes in DAP-seq labels: "_rep2", " rep1", "-R1", "_col_a", "_colamp_b".
DAP_REPLICATE = re.compile(
    r"([_\- .]*(rep|r|replicate)\s*\d+|_col(amp)?_[a-z]\d*|[_\-][a-c])$", re.I
)
DAP_PLATE = re.compile(r"_DAPi\w+$")


def normalize(text: str) -> str:
    """Genotype or treatment text in a comparable form: lower case, distinct parts."""
    parts: dict[str, None] = {}
    for part in text.split("|"):
        part = " ".join(NOISE.sub("", part).split()).lower().strip(" ;,.")
        if part and part not in EMPTY_PART:
            parts.setdefault(part, None)
    return " | ".join(parts)


def tissue_key(row: dict[str, str]) -> tuple[str, ...]:
    value = row.get("tissue", "").strip().lower()
    if value in NOT_STATED:
        return ("tissue not stated", row.get("study", ""))
    return (value,)


def genotype_key(row: dict[str, str]) -> tuple[str, ...]:
    label = row.get("genotype_class", "") or row.get("genotype", "")
    if label.startswith("reference"):
        return ("reference",)
    overridden = bool(
        row.get("genotype_class") and row.get("genotype") and row["genotype"] != label
    )
    text = "" if overridden else normalize(row.get("genotype_text", ""))
    if label in ("mutant / transgenic", "other accession / cultivar") and text:
        return (label, text)
    # Not stated, wild type of an unnamed accession, overridden background, or title-only flag.
    return (label or "not stated", row.get("study", ""), text or row.get("genotype_note", ""))


def treatment_key(row: dict[str, str]) -> tuple[str, ...]:
    label = row.get("treatment", "").strip()
    if label == "control / untreated":
        return ("control",)
    raw = row.get("treatment_text", "")
    text = normalize(raw)
    if "treatment_canonical" in row:
        canonical = row.get("treatment_canonical", "").strip()
        dose = row.get("treatment_dose", "").strip()
        timepoint = row.get("treatment_timepoint", "").strip()
    elif label in ("treated", "other condition"):
        # Older runs-qc tables without canonical columns: derive on the fly.
        derived = treatment_ontology.canonicalize(
            label,
            raw,
            study_text=row.get("ena_study_title", ""),
        )
        canonical = derived.canonical
        dose = derived.dose
        timepoint = derived.timepoint
    else:
        canonical, dose, timepoint = "", "", ""
    if canonical == "control":
        return ("control",)
    if canonical and canonical not in ("other", "not stated", "uncertain"):
        return ("canonical", canonical, dose, timepoint)
    if label in ("treated", "other condition") and text and not raw.startswith("title"):
        return ("other", text, dose, timepoint)
    return (label or "not stated", row.get("study", ""), text)


def dap_key(row: dict[str, str]) -> tuple[str, ...]:
    label = row.get("label", "") or row.get("sample_id", "")
    tf = DAP_PLATE.sub("", label)
    tf = DAP_REPLICATE.sub("", tf).lower()
    return (row.get("study", ""), row.get("genotype", ""), tf)


def depth(rows: Iterable[dict[str, str]]) -> int:
    total = 0
    for row in rows:
        value = row.get("read_count") or row.get("spots") or ""
        total += int(value) if value.isdigit() else 0
    return total


def _round_robin(
    units: dict[str, list[dict[str, str]]], limit: int, *, fewest_first: bool = False
) -> list[str]:
    by_study: dict[str, list[tuple[tuple[int, int, str], str]]] = defaultdict(list)
    for unit, rows in units.items():
        key = (len(rows) if fewest_first else 0, -depth(rows), unit)
        by_study[rows[0].get("study", "")].append((key, unit))
    queues = [sorted(items) for items in by_study.values()]
    queues.sort(key=lambda queue: queue[0])
    chosen: list[str] = []
    while len(chosen) < limit and any(queues):
        for queue in queues:
            if queue and len(chosen) < limit:
                chosen.append(queue.pop(0)[1])
    return chosen


def pick(
    units: dict[str, list[dict[str, str]]],
    limit: int,
    *,
    prefer_single_run: bool = True,
) -> list[str]:
    """At most `limit` units: one per study in turn, deepest first. When `prefer_single_run` is
    True, single-run units are picked before multi-run units (fewest runs first on fallback),
    keeping all runs of any chosen unit together."""
    if not prefer_single_run:
        return _round_robin(units, limit, fewest_first=False)
    singles = {unit: rows for unit, rows in units.items() if len(rows) == 1}
    chosen = _round_robin(singles, limit, fewest_first=False)
    if len(chosen) < limit:
        multis = {unit: rows for unit, rows in units.items() if len(rows) > 1}
        chosen.extend(_round_robin(multis, limit - len(chosen), fewest_first=True))
    return chosen


def unit_of(workflow: str, sample_id: str, qc: dict[str, str]) -> str:
    if workflow in ("rna-seq", "atac-seq", "tss-seq") and qc.get("sample"):
        return qc["sample"]
    if workflow == "dap-seq" and qc.get("merge_group"):
        return qc["merge_group"]
    return sample_id


def group_of(workflow: str, qc: dict[str, str]) -> tuple[str, ...]:
    if workflow == "dap-seq":
        return dap_key(qc)
    return (*tissue_key(qc), "/", *genotype_key(qc), "/", *treatment_key(qc))


def subset(
    workflow: str,
    sheet: Sequence[dict[str, str]],
    runs_qc: Sequence[dict[str, str]],
    limit: int = LIMIT,
) -> tuple[list[dict[str, str]], dict[str, int]]:
    """The rows of `sheet` kept in its low-replicate subset, and counts for the log."""
    qc_by_run = {row["run"]: row for row in runs_qc if row.get("in_sheet") == "yes"}
    qc_by_sample = {
        row["sample_id"]: [qc_by_run[run] for run in Sheet.row_runs(row) if run in qc_by_run]
        for row in sheet
    }
    missing = [sample for sample, rows in qc_by_sample.items() if not rows]
    if missing:
        raise ValueError(f"{len(missing)} sheet rows have no runs-qc row, e.g. {missing[0]}")
    groups: dict[tuple[str, ...], dict[str, list[dict[str, str]]]] = defaultdict(dict)
    group_unit_rows: dict[tuple[tuple[str, ...], str], list[str]] = defaultdict(list)
    controls: set[str] = set()
    for row in sheet:
        qc = qc_by_sample[row["sample_id"]]
        if workflow == "dap-seq" and qc[0].get("role") == "control":
            controls.add(row["sample_id"])
            continue
        group = group_of(workflow, qc[0])
        unit = unit_of(workflow, row["sample_id"], qc[0])
        groups[group].setdefault(unit, []).extend(qc)
        group_unit_rows[(group, unit)].append(row["sample_id"])
    keep: set[str] = set()
    kept_units = 0
    for group, units in groups.items():
        chosen = pick(units, limit, prefer_single_run=workflow != "dap-seq")
        kept_units += len(chosen)
        for unit in chosen:
            keep.update(group_unit_rows[(group, unit)])
    keep |= controls
    kept = [row for row in sheet if row["sample_id"] in keep]
    counts = {
        "rows": len(sheet),
        "kept_rows": len(kept),
        "samples": len(group_unit_rows),
        "kept_samples": kept_units,
        "groups": len(groups),
        "groups_over_limit": sum(len(units) > limit for units in groups.values()),
    }
    return kept, counts
