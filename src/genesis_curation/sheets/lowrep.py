"""Low-replicate subsets of a curated sheet: at most N samples per tissue x genotype x treatment.

A curated sheet is already one species and one modality. Its low-replicate subset keeps, for
each combination of tissue, genotype and treatment, at most `limit` samples (default 1 for
`rna-seq`, 3 for other workflows), so a first round of processing covers many conditions without
spending most of its time on replicates. The subset has the same columns as the sheet; rows keep
their order.

What counts as one sample:
- rna-seq, atac-seq, tss-seq: a BioSample (runs-qc `sample`); every row of a chosen BioSample is
  kept, since runs of one BioSample are the same library or sequencing of it, not replicates.
  A BioSample that stands for several lines or tissues (`classify.shared_biosamples`) counts by
  sheet row.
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
group spans as many studies as it can, deepest sample first. For BioSample-based modalities
(RNA-seq, ATAC-seq, TSS-seq, scATAC), selection uses three quality-gated tiers based on naive
genome coverage (`bp_per_read * num_reads / genome_size`, per-modality cutoffs in
`MIN_GENOME_DEPTH`) and `order.WEAK` signal checks:
1. Single-run BioSamples meeting the modality's depth floor and signal quality (deepest first).
2. Multi-run BioSamples meeting the depth floor and signal quality (fewest runs first, then
   deepest; all runs of a chosen BioSample stay together).
3. Remaining shallow or weak-signal BioSamples (deepest first), only when fewer than `limit`
   good-quality BioSamples exist in the group, so no biological condition is lost.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from . import classify, order, species, treatment_ontology
from .tables import Sheet

LIMIT = 3
DEFAULT_LIMIT: dict[str, int] = {
    "rna-seq": 1,
    "atac-seq": 3,
    "tss-seq": 3,
    "dap-seq": 3,
    "scatac-reads": 3,
}
BIOSAMPLE_WORKFLOWS = ("rna-seq", "atac-seq", "tss-seq")
COLLAPSE_MODES = ("none", "timepoint", "dose-timepoint")
DEFAULT_COLLAPSE = "dose-timepoint"


def default_limit(workflow: str) -> int:
    """Default maximum samples per condition group for `workflow`."""
    return DEFAULT_LIMIT.get(workflow, LIMIT)


# Naive genome coverage (total sequenced bases / genome_size) required for a BioSample to
# qualify as good-depth in low-replicate selection. Scales cleanly from Arabidopsis (~120 Mb)
# to maize (~2.1 Gb):
#   rna-seq:      5.0x  (0.60 Gb Arabidopsis, 1.9 Gb rice, 3.5 Gb sorghum, 10.7 Gb maize)
#   atac-seq:     5.0x  (genome-wide chromatin accessibility profiling)
#   tss-seq:      1.0x  (short 5'-end tags targeting transcription start sites)
#   scatac-reads: 10.0x (multi-cell chromatin accessibility libraries)
MIN_GENOME_DEPTH: dict[str, float] = {
    "rna-seq": 5.0,
    "atac-seq": 5.0,
    "tss-seq": 1.0,
    "scatac-reads": 10.0,
}

NOT_STATED = {"", "not stated", "-", "na", "n/a"}
NOISE = re.compile(r"^(isolate|ecotype|cultivar|genotype|strain)\s*:\s*", re.I)
# "_3", " 3", "_rep3", "-rep3": which sample of the line, never an allele.
SAMPLE_NUMBER = re.compile(r"(?:[_ ]\d{1,2}|[-_ .]*(?:rep|replicate)[-_ .]?\d{1,2})$")
EMPTY_PART = {"not applicable", "not collected", "missing", "none", "na", "n/a", "unknown"}
# Replicate suffixes in DAP-seq labels: "_rep2", " rep1", "-R1", "_col_a", "_colamp_b".
# Single-letter "r<n>" requires a leading separator so TF names like MYBR21/MYBR26 stay distinct.
DAP_REPLICATE = re.compile(
    r"([_\- .]*(?:rep|replicate)\s*\d+|[_\- .]+r\s*\d+|_col(amp)?_[a-z]\d*|[_\-][a-c])$", re.I
)
DAP_PLATE = re.compile(r"_DAPi\w+$")
# PCR-amplified (unmethylated gDNA) ampDAP-seq libraries are biologically distinct from native
# methylated DAP-seq for the same TF and must not compete for the same replicate slot.
DAP_AMP = re.compile(r"(?<![a-z0-9])(?:colamp|amp[-_ ]?dap(?:[-_ ]?seq)?|amp)(?![a-z0-9])", re.I)


def without_sample_numbers(text: str) -> str:
    """Genotype text without an isolate that only numbers the samples of a line named beside it.

    "TBLMR1.1 | isolate: TBLMR1.1_3" is line TBLMR1.1. A number after a hyphen stays, because it
    may be an allele or a line ("epr3 | isolate: epr3-1")."""
    parts = [part.strip() for part in text.split("|")]
    names = [part.lower() for part in parts if not part.lower().startswith("isolate:")]
    kept = []
    for part in parts:
        if part.lower().startswith("isolate:"):
            line = SAMPLE_NUMBER.sub("", part[len("isolate:") :].strip().lower())
            if line != part[len("isolate:") :].strip().lower() and line in names:
                continue
        kept.append(part)
    return " | ".join(kept)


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
    raw_text = without_sample_numbers(row.get("genotype_text", ""))
    note = row.get("genotype_note", "")
    if label == "mutant / transgenic" and (
        classify.neutral_reporter_label(raw_text) or classify.neutral_reporter_label(note)
    ):
        return ("reference",)
    overridden = bool(
        row.get("genotype_class") and row.get("genotype") and row["genotype"] != label
    )
    if label == "mutant / transgenic":
        canon_mut = "" if overridden else classify.normalize_mutant_key(raw_text)
        if not canon_mut and note:
            canon_mut = classify.normalize_mutant_key(classify.clean_mutant_note(note))
        if not canon_mut and not raw_text and not note:
            inferred = classify.extract_named_mutant_from_text(row.get("tissue_text", ""))
            if inferred:
                canon_mut = classify.normalize_mutant_key(inferred)
        if canon_mut:
            return (label, canon_mut)
        return (label, row.get("study", ""), note)
    text = "" if overridden else normalize(raw_text)
    if label == "other accession / cultivar" and text:
        return (label, text)
    # Not stated, wild type of an unnamed accession, overridden background, or title-only flag.
    return (label or "not stated", row.get("study", ""), text or note)


def _resolved_treatment(row: dict[str, str]) -> tuple[str, str, str]:
    label = row.get("treatment", "").strip()
    if label == "control / untreated":
        return "control", "", ""
    raw = row.get("treatment_text", "")
    if "treatment_canonical" in row:
        return (
            row.get("treatment_canonical", "").strip(),
            row.get("treatment_dose", "").strip(),
            row.get("treatment_timepoint", "").strip(),
        )
    if label in ("treated", "other condition"):
        derived = treatment_ontology.canonicalize(
            label,
            raw,
            study_text=row.get("ena_study_title", ""),
        )
        return derived.canonical, derived.dose, derived.timepoint
    return "", "", ""


def treatment_key(row: dict[str, str], *, collapse: str = DEFAULT_COLLAPSE) -> tuple[str, ...]:
    label = row.get("treatment", "").strip()
    if label == "control / untreated":
        return ("control",)
    raw = row.get("treatment_text", "")
    text = normalize(raw)
    canonical, dose, timepoint = _resolved_treatment(row)
    if canonical == "control":
        return ("control",)
    if canonical and canonical not in ("other", "not stated", "uncertain"):
        if collapse == "dose-timepoint":
            return ("canonical", canonical)
        if collapse == "timepoint":
            return ("canonical", canonical, dose)
        return ("canonical", canonical, dose, timepoint)
    if label in ("treated", "other condition") and text and not raw.startswith("title"):
        if collapse == "dose-timepoint":
            return ("other", text)
        if collapse == "timepoint":
            return ("other", text, dose)
        return ("other", text, dose, timepoint)
    return (label or "not stated", row.get("study", ""), text)


def dap_key(row: dict[str, str]) -> tuple[str, ...]:
    label = row.get("label", "") or row.get("sample_id", "")
    tf = DAP_PLATE.sub("", label)
    tf = DAP_REPLICATE.sub("", tf).lower()
    assay_text = " ".join(
        filter(
            None,
            (label, row.get("sample_id", ""), row.get("control", ""), row.get("title", "")),
        )
    )
    assay = "amp" if DAP_AMP.search(assay_text) else "dap"
    return (row.get("study", ""), row.get("genotype", ""), assay, tf)


def depth(rows: Iterable[dict[str, str]]) -> int:
    total = 0
    for row in rows:
        value = row.get("read_count") or row.get("spots") or ""
        total += int(value) if value.isdigit() else 0
    return total


def bases(rows: Iterable[dict[str, str]]) -> int:
    """Total sequenced bases (bp_per_read * num_reads) across `rows`.

    Uses `base_count` / `ena_base_count` when present, else `spots * sum(read_lengths)` for
    SRA-backed tables (`scatac-reads`), else falls back to `read_count * (200 if paired else 100)`
    for legacy runs-qc tables lacking `base_count`.
    """
    total = 0
    for row in rows:
        raw_bases = row.get("base_count") or row.get("ena_base_count") or ""
        if raw_bases.isdigit() and int(raw_bases) > 0:
            total += int(raw_bases)
            continue
        raw_reads = row.get("read_count") or row.get("spots") or ""
        reads = int(raw_reads) if raw_reads.isdigit() else 0
        if not reads:
            continue
        lengths = [int(tok) for tok in (row.get("read_lengths") or "").split(",") if tok.isdigit()]
        if lengths:
            total += reads * sum(lengths)
            continue
        layout = (row.get("layout") or row.get("ena_layout") or "").lower()
        total += reads * (200 if layout == "paired" else 100)
    return total


def genome_depth(rows: Iterable[dict[str, str]], genome_size: int) -> float:
    """Naive genome coverage: total sequenced bases divided by `genome_size` (bp)."""
    return bases(rows) / genome_size if genome_size > 0 else 0.0


def species_genome_size(sheet: Sequence[dict[str, str]]) -> int:
    """Reference genome size (bp) for the sheet's species, or 0 when absent/unknown."""
    folder = next((row.get("species", "").strip() for row in sheet if row.get("species")), "")
    if not folder:
        return 0
    try:
        return species.load(folder).genome_size
    except ValueError:
        return 0


def effect_rank(
    rows: Sequence[dict[str, str]], *, rank_dose: bool = False
) -> tuple[int, float, int, float, float]:
    """Smaller tuple = closer to peak biological effect when collapsing timepoints/doses.

    1. Paper-reported `peak_effect` (`yes`) wins first.
    2. Smallest log-ratio distance from the stimulus's `peak_hours` window (0.0 inside window,
       avoiding both premature pre-response points and chronic/senescent timepoints).
    3. When collapsing doses (`rank_dose=True`), stronger physiological dose wins.
    4. Later timepoint within the peak window breaks ties.
    """
    is_peak = any(r.get("peak_effect", "").lower() in {"yes", "true", "1"} for r in rows)
    canonical, dose, timepoint = _resolved_treatment(rows[0])
    dist = treatment_ontology.peak_distance(canonical, timepoint)
    hours = treatment_ontology.timepoint_hours(timepoint)
    if rank_dose:
        has_dose, mag = treatment_ontology.dose_magnitude(dose)
    else:
        has_dose, mag = 0, 0.0
    return (
        0 if is_peak else 1,
        round(dist, 6),
        -has_dose,
        -mag,
        -(hours if hours is not None else -1.0),
    )


def _round_robin(
    units: dict[str, list[dict[str, str]]],
    limit: int,
    *,
    fewest_first: bool = False,
    prefer_peak: bool = False,
    rank_dose: bool = False,
) -> list[str]:
    by_study: dict[str, list[tuple[tuple[Any, ...], str]]] = defaultdict(list)
    for unit, rows in units.items():
        base_key: tuple[Any, ...] = (
            len(rows) if fewest_first else 0,
            *(effect_rank(rows, rank_dose=rank_dose) if prefer_peak else ()),
            -bases(rows),
            -depth(rows),
            unit,
        )
        by_study[rows[0].get("study", "")].append((base_key, unit))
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
    min_bases: float = 0.0,
    weak: Callable[[Mapping[str, Any]], bool] | None = None,
    prefer_peak: bool = False,
    rank_dose: bool = False,
) -> list[str]:
    """At most `limit` units: one per study in turn, deepest first. When `prefer_single_run` is
    True, prefers single-run units passing `min_bases` and not flagged by `weak`, then good
    multi-run units (fewest runs first), then any remaining shallow/weak units (deepest first).
    When `prefer_peak` is True, ranks units within each tier by paper-reported `peak_effect`
    then proximity to the stimulus's biological peak window (and dose if `rank_dose`)."""
    if not prefer_single_run:
        return _round_robin(
            units, limit, fewest_first=False, prefer_peak=prefer_peak, rank_dose=rank_dose
        )

    def good(rows: list[dict[str, str]]) -> bool:
        if min_bases > 0 and bases(rows) < min_bases:
            return False
        return not (weak and any(weak(row) for row in rows))

    def is_peak_unit(rows: list[dict[str, str]]) -> bool:
        return any((row.get("peak_effect") or "").strip().lower() == "yes" for row in rows)

    chosen: list[str] = []
    # Paper-reported peak_effect samples meeting depth/signal quality rank ahead of non-peak
    # single-run samples (still preferring single-run over multi-run among peak units).
    if prefer_peak:
        peak_singles = {
            unit: rows
            for unit, rows in units.items()
            if len(rows) == 1 and good(rows) and is_peak_unit(rows)
        }
        chosen.extend(
            _round_robin(
                peak_singles,
                limit - len(chosen),
                fewest_first=False,
                prefer_peak=True,
                rank_dose=rank_dose,
            )
        )
        if len(chosen) < limit:
            peak_multis = {
                unit: rows
                for unit, rows in units.items()
                if len(rows) > 1 and good(rows) and is_peak_unit(rows)
            }
            chosen.extend(
                _round_robin(
                    peak_multis,
                    limit - len(chosen),
                    fewest_first=True,
                    prefer_peak=True,
                    rank_dose=rank_dose,
                )
            )
    if len(chosen) < limit:
        picked = set(chosen)
        singles = {
            unit: rows
            for unit, rows in units.items()
            if unit not in picked and len(rows) == 1 and good(rows)
        }
        chosen.extend(
            _round_robin(
                singles,
                limit - len(chosen),
                fewest_first=False,
                prefer_peak=prefer_peak,
                rank_dose=rank_dose,
            )
        )
    if len(chosen) < limit:
        picked = set(chosen)
        multis = {
            unit: rows
            for unit, rows in units.items()
            if unit not in picked and len(rows) > 1 and good(rows)
        }
        chosen.extend(
            _round_robin(
                multis,
                limit - len(chosen),
                fewest_first=True,
                prefer_peak=prefer_peak,
                rank_dose=rank_dose,
            )
        )
    if len(chosen) < limit:
        picked = set(chosen)
        rest = {unit: rows for unit, rows in units.items() if unit not in picked}
        chosen.extend(
            _round_robin(
                rest,
                limit - len(chosen),
                fewest_first=False,
                prefer_peak=prefer_peak,
                rank_dose=rank_dose,
            )
        )
    return chosen


def unit_of(workflow: str, sample_id: str, qc: dict[str, str]) -> str:
    if workflow in BIOSAMPLE_WORKFLOWS and qc.get("sample"):
        return qc["sample"]
    if workflow == "dap-seq" and qc.get("merge_group"):
        return qc["merge_group"]
    return sample_id


def group_of(
    workflow: str, qc: dict[str, str], *, collapse: str = DEFAULT_COLLAPSE
) -> tuple[str, ...]:
    if workflow == "dap-seq":
        return dap_key(qc)
    return (*tissue_key(qc), "/", *genotype_key(qc), "/", *treatment_key(qc, collapse=collapse))


def subset(
    workflow: str,
    sheet: Sequence[dict[str, str]],
    runs_qc: Sequence[dict[str, str]],
    limit: int | None = None,
    *,
    min_depth: float | None = None,
    genome_size: int | None = None,
    collapse_treatment: str = DEFAULT_COLLAPSE,
    exclude_unhelpful: bool = True,
    exclude_weird: bool = True,
    exclude_ecotypes: bool = True,
    exclude_whole_plant: bool = True,
    exclude_unstated_tissue: bool = True,
    exclude_unstated_genotype: bool = True,
    exclude_unstated_treatment: bool = True,
    exclude_unnamed_mutants: bool = True,
    exclude_conflicting_biosamples: bool = True,
) -> tuple[list[dict[str, str]], dict[str, int]]:
    """The rows of `sheet` kept in its low-replicate subset, and counts for the log.

    `limit` defaults per modality (`DEFAULT_LIMIT`: 1 for `rna-seq`, 3 for other workflows).
    `min_depth` overrides the modality's default naive genome-coverage floor (`MIN_GENOME_DEPTH`,
    multiples of `genome_size`); `genome_size` defaults to `species.yaml`'s value for the sheet's
    species when present. `collapse_treatment` ('none', 'timepoint', or 'dose-timepoint')
    collapses timepoints (and optionally doses) per stimulus, preferring paper-reported peak
    effects and stimulus-specific peak windows over premature or chronic/senescent samples.
    When `exclude_unhelpful` is True (default), unhelpful treatment buckets (`other`,
    `inducible_chemical`, `selection_marker`, `circadian_photoperiod`) are dropped; when
    `exclude_weird` is True (default), niche treatments (`microgravity_spaceflight`) are dropped.
    """
    if collapse_treatment not in COLLAPSE_MODES:
        raise ValueError(f"collapse_treatment must be one of {COLLAPSE_MODES}")
    cap = default_limit(workflow) if limit is None else limit
    qc_by_run = {row["run"]: row for row in runs_qc if row.get("in_sheet") == "yes"}
    qc_by_sample = {
        row["sample_id"]: [qc_by_run[run] for run in Sheet.row_runs(row) if run in qc_by_run]
        for row in sheet
    }
    missing = [sample for sample, rows in qc_by_sample.items() if not rows]
    if missing:
        raise ValueError(f"{len(missing)} sheet rows have no runs-qc row, e.g. {missing[0]}")
    conflicts = (
        classify.biosample_conflicts(qc_by_run.values()) if workflow in BIOSAMPLE_WORKFLOWS else {}
    )
    shared = classify.shared_biosamples(qc_by_run.values())
    groups: dict[tuple[str, ...], dict[str, list[dict[str, str]]]] = defaultdict(dict)
    group_unit_rows: dict[tuple[tuple[str, ...], str], list[str]] = defaultdict(list)
    controls: set[str] = set()
    excluded_rows = 0
    excluded_ecotypes = 0
    excluded_tissues = 0
    excluded_unstated_genotypes = 0
    excluded_unstated_treatments = 0
    excluded_unnamed_mutants = 0
    excluded_conflicting_biosamples = 0
    for row in sheet:
        qc = qc_by_sample[row["sample_id"]]
        if workflow == "dap-seq" and qc[0].get("role") == "control":
            controls.add(row["sample_id"])
            continue
        if (
            exclude_conflicting_biosamples
            and conflicts
            and (qc[0].get("sample") or "").strip() in conflicts
        ):
            excluded_conflicting_biosamples += 1
            continue
        if workflow != "dap-seq":
            if classify.tissue_exclusion_reason(
                qc[0].get("tissue", ""),
                qc[0].get("tissue_po", ""),
                exclude_whole_plant=exclude_whole_plant,
                exclude_not_stated=exclude_unstated_tissue,
            ):
                excluded_tissues += 1
                continue
            if exclude_ecotypes and classify.is_ecotype(
                qc[0].get("genotype_class", ""), qc[0].get("genotype", "")
            ):
                excluded_ecotypes += 1
                continue
            geno_class = (qc[0].get("genotype_class", "") or qc[0].get("genotype", "")).strip()
            if exclude_unstated_genotype and geno_class in classify.UNRESOLVED_GENOTYPES:
                excluded_unstated_genotypes += 1
                continue
            geno_text = qc[0].get("genotype_text", "")
            geno_note = qc[0].get("genotype_note", "")
            is_reporter = bool(
                classify.neutral_reporter_label(geno_text)
                or classify.neutral_reporter_label(geno_note)
            )
            # The build's `unnamed_mutant` label read the sample's titles too; older runs-qc
            # tables without that column fall back to the fields they record.
            labelled = qc[0].get("unnamed_mutant")
            if (
                exclude_unnamed_mutants
                and not is_reporter
                and (
                    labelled == "yes"
                    if labelled is not None
                    else classify.is_unnamed_mutant(
                        geno_class,
                        geno_text,
                        geno_note,
                        fallback_text=qc[0].get("tissue_text", ""),
                    )
                )
            ):
                excluded_unnamed_mutants += 1
                continue
            tr_label = qc[0].get("treatment", "").strip()
            canonical, _, _ = _resolved_treatment(qc[0])
            if exclude_unstated_treatment and (
                (
                    tr_label in classify.UNRESOLVED_METADATA
                    and canonical in classify.UNRESOLVED_METADATA
                )
                or (
                    tr_label in ("treated", "other condition")
                    and canonical in classify.UNRESOLVED_METADATA
                )
            ):
                excluded_unstated_treatments += 1
                continue
            if treatment_ontology.exclusion_reason(
                canonical,
                exclude_unhelpful=exclude_unhelpful,
                exclude_other=exclude_unhelpful,
                exclude_weird=exclude_weird,
            ):
                excluded_rows += 1
                continue
        group = group_of(workflow, qc[0], collapse=collapse_treatment)
        unit = unit_of(workflow, row["sample_id"], qc[0])
        if unit in shared:
            unit = row["sample_id"]
        groups[group].setdefault(unit, []).extend(qc)
        group_unit_rows[(group, unit)].append(row["sample_id"])
    gsize = species_genome_size(sheet) if genome_size is None else genome_size
    depth_floor = MIN_GENOME_DEPTH.get(workflow, 0.0) if min_depth is None else min_depth
    min_bp = depth_floor * gsize if gsize > 0 and depth_floor > 0 else 0.0
    weak_fn = order.WEAK.get(workflow)
    prefer_peak = collapse_treatment != "none"
    rank_dose = collapse_treatment == "dose-timepoint"
    keep: set[str] = set()
    kept_units = 0
    for group, units in groups.items():
        chosen = pick(
            units,
            cap,
            prefer_single_run=workflow != "dap-seq",
            min_bases=min_bp,
            weak=weak_fn,
            prefer_peak=prefer_peak,
            rank_dose=rank_dose,
        )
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
        "groups_over_limit": sum(len(units) > cap for units in groups.values()),
        "excluded_treatment_rows": excluded_rows,
        "excluded_ecotype_rows": excluded_ecotypes,
        "excluded_tissue_rows": excluded_tissues,
        "excluded_unstated_genotype_rows": excluded_unstated_genotypes,
        "excluded_unstated_treatment_rows": excluded_unstated_treatments,
        "excluded_unnamed_mutant_rows": excluded_unnamed_mutants,
        "conflicting_biosamples": len(conflicts),
        "excluded_conflicting_biosample_rows": excluded_conflicting_biosamples,
    }
    return kept, counts
