"""Findings to look at in a folder of curated tables, by study.

`audit` reads `<folder>/<Species>/<workflow>-curated*.tsv` (the layout the sheets are released
in) and reports what reading published labels study by study has shown to be often wrong:

- no untreated run: every kept run of a study is treated or uncertain, though most designs have
  a control (a misread control word, or a time zero);
- uncertain genotype or treatment for a whole study;
- RNA-seq whose reads look like genomic DNA: no strand and few on genes, in every run (some
  resequencing studies are filed as RNA-Seq);
- a reference label beside the sample's own text that names a mutant or construct;
- one BioSample with several tissues;
- one run kept in two sheets of a workflow (two species, or a copy);
- subsets that no longer follow their sheet: rows the sheet lacks, no rows, only controls;
- sheet rows whose run the runs-qc table leaves out or lacks.

These are questions, not corrections: nothing is changed.
"""

from __future__ import annotations

import csv
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path
from statistics import median
from typing import Any, NamedTuple

from .classify import MUTANT, neutral_reporter_label
from .tables import read_tsv, runs_in

MIN_RUNS = 6  # smaller studies often have no control or one unlabelled group
# Reads on genes, against the median run of the table: genomic DNA has about a fifth, and poor RNA
# (ribosomal, degraded, laser-dissected) seldom less than a quarter in every run of a study.
DNA_SHARE = 0.25
SHEET, LOW, QC = "-curated.tsv", "-curated-low-replicate.tsv", "-curated.runs-qc.tsv"


class Finding(NamedTuple):
    species: str
    workflow: str
    study: str
    check: str
    runs: int
    detail: str


def gene_share(row: Mapping[str, str]) -> float | None:
    value = row.get("gene_fraction", "")
    return float(value) if value and value != "NA" else None


def dna_like(species: str, workflow: str, rows: Iterable[Mapping[str, str]]) -> list[Finding]:
    kept = [row for row in rows if row.get("in_sheet") == "yes"]
    shares = [share for row in kept if (share := gene_share(row)) is not None]
    if workflow != "rna-seq" or not shares:
        return []
    usual = median(shares)
    studies: dict[str, list[Mapping[str, str]]] = defaultdict(list)
    for row in kept:
        if gene_share(row) is not None:
            studies[row.get("study", "")].append(row)
    check = "few reads on genes, no strand (genomic DNA?)"
    return [
        Finding(species, workflow, study, check, len(items), f"{high:.2f} on genes, {usual:.2f}")
        for study, items in studies.items()
        if all(row.get("strandedness") == "unstranded" for row in items)
        and (high := max(gene_share(row) or 0.0 for row in items)) < DNA_SHARE * usual
    ]


def study_findings(species: str, workflow: str, rows: Iterable[Mapping[str, str]]) -> list[Finding]:
    studies: dict[str, list[Mapping[str, str]]] = defaultdict(list)
    for row in rows:
        if row.get("in_sheet") == "yes":
            studies[row.get("study", "")].append(row)
    found = []

    def add(study: str, check: str, items: list[Mapping[str, str]], detail: str) -> None:
        found.append(Finding(species, workflow, study, check, len(items), detail))

    for study, items in studies.items():
        treatments = Counter(row.get("treatment", "") for row in items)
        if len(items) >= MIN_RUNS and treatments.keys() - {""}:
            if all(value.startswith("uncertain") for value in treatments):
                add(study, "treatment uncertain for every run", items, "")
            elif all(value == "treated" or value.startswith("uncertain") for value in treatments):
                names = Counter(row.get("treatment_canonical", "") for row in items)
                shown = ", ".join(f"{k or '-'} {v}" for k, v in names.most_common(4))
                add(study, "no untreated run", items, shown)
        classes = {row.get("genotype_class", "") for row in items}
        if len(items) >= MIN_RUNS and all(value.startswith("uncertain") for value in classes):
            add(study, "genotype uncertain for every run", items, "")
        named = [
            row
            for row in items
            if row.get("genotype_class") == "reference"
            and MUTANT.search(row.get("genotype_text", ""))
            and not neutral_reporter_label(row.get("genotype_text", ""))
        ]
        if named:
            text = Counter(row.get("genotype_text", "") for row in named).most_common(1)[0][0]
            add(study, "reference label, but the text names a mutant or construct", named, text)
        samples: dict[str, list[Mapping[str, str]]] = defaultdict(list)
        for row in items:
            samples[row.get("sample", "")].append(row)
        for sample, runs in samples.items():
            tissues = sorted({row.get("tissue", "") for row in runs} - {""})
            if sample and len(tissues) > 1:
                add(study, "one BioSample with several tissues", runs, f"{sample}: {tissues}")
    return found


def sheet_runs(rows: Iterable[Mapping[str, str]]) -> set[str]:
    return {
        run
        for row in rows
        for run in runs_in(row.get("sra_runs", ""), row.get("read1_url", ""))
        or [row.get("sample_id", "")]
    }


def listing(where: tuple[str, str], check: str, names: set[str]) -> list[Finding]:
    shown = ", ".join(sorted(names)[:5])
    return [Finding(*where, "", check, len(names), shown)] if names else []


def audit(folder: Path) -> tuple[list[Finding], list[dict[str, Any]]]:
    """The findings, and the row counts of every sheet (what a README should state)."""
    findings: list[Finding] = []
    counts: list[dict[str, Any]] = []
    owners: dict[tuple[str, str], list[str]] = defaultdict(list)
    for path in sorted(folder.glob(f"*/*{SHEET}")):
        species, workflow = path.parent.name, path.name.removesuffix(SHEET)
        sheet = read_tsv(path)
        qc_path, low_path = path.with_name(workflow + QC), path.with_name(workflow + LOW)
        qc = read_tsv(qc_path) if qc_path.exists() else []
        low = read_tsv(low_path) if low_path.exists() else None
        findings += study_findings(species, workflow, qc)
        findings += dna_like(species, workflow, qc)

        here = (species, workflow)
        listed = sheet_runs(sheet)
        for run in listed:
            owners[(workflow, run)].append(species)
        kept = {
            run
            for row in qc
            if row.get("in_sheet") == "yes"
            for run in runs_in(row.get("run", ""), row.get("runs", ""))
        }
        if qc:
            findings += listing(here, "sheet row the runs-qc table leaves out", listed - kept)
        ids = {row["sample_id"] for row in sheet}
        if low is not None:
            lost = {row["sample_id"] for row in low} - ids
            findings += listing(here, "subset row the sheet lacks", lost)
            controls = {row.get("control_sample", "-") for row in low} - {"-", ""}
            if not low:
                findings.append(Finding(*here, "", "subset without rows", 0, low_path.name))
            elif workflow == "dap-seq" and not controls:
                findings.append(
                    Finding(*here, "", "subset without a control pair", len(low), low_path.name)
                )
        studies = {row.get("study", "") for row in qc if row.get("in_sheet") == "yes"}
        counts.append(
            {
                "species": species,
                "workflow": workflow,
                "rows": len(sheet),
                "studies": len(studies),
                "low_replicate_rows": "" if low is None else len(low),
                "runs_checked": len(qc),
            }
        )
    for (workflow, run), names in sorted(owners.items()):
        if len(names) > 1:
            findings.append(
                Finding(names[0], workflow, "", "run kept in two sheets", 1, f"{run}: {names}")
            )
    return findings, counts


def write(path: Path, header: Iterable[str], rows: Iterable[Iterable[Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)
