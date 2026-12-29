"""Build a bulk atac-seq sheet for one species, with a reason for every run left out.

Candidates are ENA runs with library strategy ATAC-seq, ENA runs of another strategy whose
experiment title names ATAC-seq (submitters label some ATAC libraries ChIP-Seq or OTHER; their
strategy and selection are ignored, as is the strategy GEO appends to the title), plus the runs
of a metadata-sheet tab export (`--extra-runs`, such as the "Bulk ATAC Fable Curated" tab):
INSDC runs only the tab lists are fetched from ENA, and GSA runs (CRR) take their metadata
from the tab and their files from the GSA download servers.

Reasons are checked in this order; the first that applies is recorded:
 1. another species (the run's taxon); 2. not short reads;
 3. read files: none, a paired run served as one file, FASTQ under 1 MB, or single-end (the
    workflow needs read 2; layout comes from the served files, as in files.py);
 4. not bulk ATAC: single-cell source, ChIP/DNase/MNase selection, or the titles name a
    control or another assay (classify.ATAC_ASSAY);
 5. a curated exception (data/exceptions.yaml) other than a genotype;
 6. reads (measure/atac.py, first 200,000 pairs mapped with chromap): not measured, mapped
    fraction under 0.05, organelle fraction over 0.95, or TSS enrichment under 1.5 (genomic
    DNA and input controls score 0.97-1.16);
 7. another copy of a kept run: every measurement of the first 200,000 pairs is the same
    (same_reads), or the read and base counts are (same_counts). The run with the most reads
    stays, then the lowest accession.
Genotype labels runs and does not leave them out (classify.genotype_label): mutants, other
accessions and genotypes nobody states are kept, and so are treated samples (issue #13). A
reference sample whose within-study title rules (classify.StudyTitles), titles or alias
suggest a mutant is labelled "uncertain (title suggests mutant)". Runs of studies the team
processed before (data/processed.yaml) follow the same rules; the runs-qc records them.
"""

from __future__ import annotations

import csv
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

from . import adjudicate as adjudication
from . import classify, files, genotype_terms, processed, treatment_ontology, writers
from .archives import Archive, Run, Sample, organism, study_name, unlisted_runs
from .measure import atac as checks
from .species import DATA, Species
from .tabs import tab_rows

WORKFLOW = "atac-seq"
STRATEGY = "ATAC-seq"
NCBI_TERM = '"atac seq"[Strategy] OR ATAC*[Title]'
TITLED = "ena, title"  # source of runs found by their experiment title, not their strategy
# ATAC as a word in an experiment title: "ATAC-seq", "ATACseq", "ATAC_WT"; not gene names
# such as "Atacyr1" that ENA's `*ATAC*` wildcard also returns.
ATAC_TITLE = re.compile(r"(?<![a-z0-9])atac(?:-?seq)?(?![a-z])", re.I)
MIN_MAPPED = 0.05
MAX_ORGANELLE = 0.95
MIN_TSS = 1.5
# Read as genotype in addition to classify's fields: ATAC submitters often use these.
GENOTYPE_FIELDS = ("variety", "accession", "background", "genetic background")
METRIC_COLUMNS = (
    "mapped_fraction",
    "organelle_fraction",
    "tss_enrichment",
    "tss_peak",
    "nfr_fraction",
    "median_fragment",
    "genic_fraction",
    "promoter_fraction",
)


@dataclass
class Options:
    cache: Path
    measure: bool = True
    measure_from: Path | None = None
    extra_runs: Path | None = None
    references: Path | None = None
    chromap_index: Path | None = None
    tools: checks.Tools | None = None
    pairs: int = checks.PAIRS
    adjudicate: adjudication.Settings | None = None
    exclude_unhelpful_treatment: bool = False
    exclude_weird_treatment: bool = False
    exclude_ecotypes: bool = False
    exclude_whole_plant: bool = False
    exclude_unstated_tissue: bool = False
    exclude_unnamed_mutants: bool = False
    exclude_conflicting_biosamples: bool = True
    timings: dict[str, float] = field(default_factory=dict)


@dataclass
class Candidate:
    run: Run
    source: str
    sample_id: str = ""
    sample: classify.SampleClass | None = None
    reads: files.ReadFiles = field(default_factory=files.ReadFiles)
    reason: str = ""
    metrics: checks.Metrics | None = None
    processed: str = ""  # the processed study's label (data/processed.yaml)
    adjudication: tuple[str, str] | None = None
    genotype_class: str = ""
    genotype_note: str = ""


def exceptions(species: Species) -> dict[str, str]:
    data = yaml.safe_load((DATA / "exceptions.yaml").read_text()) or {}
    entries = (data.get(WORKFLOW) or {}).get(species.folder) or []
    return {run: entry["reason"] for entry in entries for run in entry["runs"]}


def reused_metrics(path: Path) -> dict[str, checks.Metrics]:
    """Metrics measured earlier: a TSV with `run` and the metric columns (any subset), such
    as a runs-qc table. Rows without a mapped fraction are skipped (not measured)."""
    found = {}
    with path.open(newline="") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            if checks.number(row.get("mapped_fraction") or "NA") is None:
                continue
            values = {k: row[k] for k in METRIC_COLUMNS if row.get(k)}
            found[row["run"]] = replace(checks.Metrics(row["run"]), **values)
    return found


def gsa_run(row: dict[str, str], run: str, archive: Archive) -> tuple[Run, Sample]:
    """An ENA-shaped record and sample for a GSA run, from its tab row and download folder."""
    study = row.get("study_accession", "")
    served = archive.gsa_files(study, run) if study else []
    instrument = row.get("instrument", "")
    record = {
        "run_accession": run,
        "study_accession": study,
        "sample_accession": row.get("biosample", ""),
        "scientific_name": row.get("species", ""),
        "library_strategy": row.get("library_strategy", ""),
        "library_source": row.get("library_source", ""),
        "library_selection": "",
        "library_layout": row.get("library_layout", ""),
        "instrument_platform": "ILLUMINA" if "illumina" in instrument.lower() else instrument,
        "read_count": row.get("spots", ""),
        "study_title": row.get("study_title", ""),
        "experiment_title": row.get("library_name", ""),
        "sample_title": row.get("sample_title") or row.get("sample_name", ""),
        "sample_description": row.get("sample_attributes", ""),
        "fastq_ftp": ";".join(url for url, _ in served),
        "fastq_bytes": ";".join(str(size) for _, size in served),
    }
    attributes = {
        key.strip().lower(): value.strip()
        for key, _, value in (
            part.partition("=") for part in record["sample_description"].split(";")
        )
        if value.strip()
    }
    return record, Sample(record["sample_accession"], attributes=attributes)


def gather(
    species: Species, archive: Archive, extra: Path | None, log: Callable[[str], None]
) -> tuple[list[Candidate], dict[str, Sample]]:
    """Candidate runs and the samples of GSA runs (ENA samples are fetched later)."""
    runs = archive.search_runs(species.tax_query, STRATEGY)
    candidates = {run["run_accession"]: Candidate(run, "ena") for run in runs}
    log(f"{species.folder}: {len(runs)} ENA {STRATEGY} runs")
    query = f'{species.tax_query} AND library_strategy!="{STRATEGY}" AND experiment_title="*ATAC*"'
    titled = [
        run
        for run in archive.search(query)
        if run["run_accession"] not in candidates
        and ATAC_TITLE.search(run.get("experiment_title", ""))
    ]
    for run in titled:
        candidates[run["run_accession"]] = Candidate(run, TITLED)
    log(f"{species.folder}: {len(titled)} ENA runs of another strategy titled ATAC")
    more = 0
    for run in unlisted_runs(archive, species.taxa, NCBI_TERM, candidates):
        if run["library_strategy"] == STRATEGY:
            candidates[run["run_accession"]] = Candidate(run, "ncbi")
        elif ATAC_TITLE.search(run.get("experiment_title", "")):
            candidates[run["run_accession"]] = Candidate(run, TITLED)
        else:
            continue
        more += 1
    if more:
        log(f"{species.folder}: {more} more runs from NCBI's search")
    gsa_samples: dict[str, Sample] = {}
    if extra:
        tab = tab_rows(extra, species)
        insdc = [run for run in tab if run not in candidates and not run.startswith("CRR")]
        for run in archive.runs(insdc):
            candidates[run["run_accession"]] = Candidate(run, "tab")
        gsa = sorted(run for run in tab if run.startswith("CRR"))
        with ThreadPoolExecutor(archive.workers) as pool:
            found = list(pool.map(lambda run: gsa_run(tab[run], run, archive), gsa))
        for run, (record, sample) in zip(gsa, found, strict=True):
            candidates[run] = Candidate(record, "tab, GSA")
            gsa_samples[run] = sample
        missing = [run for run in insdc if run not in candidates]
        log(
            f"{species.folder}: {len(tab)} tab runs; {len(insdc) - len(missing)} more from ENA,"
            f" {len(gsa)} from GSA, {len(missing)} not in ENA"
        )
    return list(candidates.values()), gsa_samples


def as_labelled(item: Candidate) -> Run:
    """The run as the assay flags should see it: a run found by its ATAC title has a wrong
    strategy, so its selection and the strategy GEO appends to the experiment title
    ("... Arabidopsis thaliana ChIP-Seq") are dropped."""
    run = item.run
    if item.source != TITLED:
        return run
    title = run.get("experiment_title", "")
    strategy = run.get("library_strategy", "")
    if strategy and title.endswith(" " + strategy):
        title = title[: -len(strategy) - 1]
    return {**run, "library_selection": "", "experiment_title": title}


def first_reason(*reasons: str) -> str:
    return next((reason for reason in reasons if reason), "")


def basic_reason(species: Species, item: Candidate) -> str:
    run = item.run
    if other_taxon(species, item):
        return f"other species (taxon {run.get('tax_id', '')})"
    if run.get("instrument_platform") not in classify.SHORT_READ:
        return f"not short-read ({run.get('instrument_platform') or 'platform not stated'})"
    if not run.get("sample_accession"):
        return "no sample accession"
    item.reads = files.resolve(run)
    if item.reads.reason:
        return item.reads.reason
    return "single-end" if item.reads.layout == "single" else ""


def other_taxon(species: Species, item: Candidate) -> bool:
    entry = processed.study(WORKFLOW, species.folder, item.run)
    taxon = item.run.get("tax_id", "")
    return bool(taxon) and not species.has_taxon(taxon) and not (entry and taxon in entry.taxa)


def metadata(
    species: Species, archive: Archive, extra: Path | None, log: Callable[[str], None]
) -> list[Candidate]:
    """Every candidate run with its metadata reason ('' when kept so far)."""
    candidates, gsa_samples = gather(species, archive, extra, log)
    for item in candidates:
        item.processed = processed.label(WORKFLOW, species.folder, item.run)
        item.reason = basic_reason(species, item)
    wanted = {
        item.run["sample_accession"]
        for item in candidates
        if item.run.get("sample_accession") and item.source != "tab, GSA"
    }
    samples = archive.samples(wanted)
    log(f"{species.folder}: attributes of {len(samples) + len(gsa_samples)} samples")

    def sample_for(run: Run) -> Sample:
        accession = run.get("sample_accession", "")
        return (
            gsa_samples.get(run["run_accession"])
            or samples.get(accession)
            or Sample(accession, missing=True)
        )

    sample_titles = {item.run["run_accession"]: sample_for(item.run).title for item in candidates}
    by_study: dict[str, list[Run]] = defaultdict(list)
    for item in candidates:
        by_study[item.run["study_accession"]].append(item.run)
    experiments = {
        study: {
            classify.SEQUENCING_PREFIX.sub("", r.get("experiment_title", "")).strip() for r in rows
        }
        for study, rows in by_study.items()
    }

    def label(run: Run) -> str:
        """Sample titles, plus the experiment title when it differs within the study (a
        study-wide experiment title describes the study, not the run)."""
        experiment = classify.SEQUENCING_PREFIX.sub("", run.get("experiment_title", "")).strip()
        varied = len(experiments[run["study_accession"]]) > 1
        return classify.joined(
            experiment if varied else "",
            run.get("sample_title"),
            sample_titles[run["run_accession"]],
        )

    titles = {
        study: classify.StudyTitles(species, rows, label=label) for study, rows in by_study.items()
    }
    curated = exceptions(species)
    for item in candidates:
        run = item.run
        accession = run.get("sample_accession", "")
        sample = sample_for(run)
        value = classify.classify_sample(
            species,
            sample,
            run,
            treated=classify.ATAC_TREATED,
            more_genotype=GENOTYPE_FIELDS,
            more_descriptive=("sample_alias",),
        )
        exception = curated.get(run["run_accession"], "")
        # The reference accession is named in the titles, or in a source a curator checked
        # (a "genotype: reference (...)" exception, such as the paper's methods).
        if value.genotype == "wild type, accession not stated" and (
            species.reference.search(label(run)) or exception.startswith("genotype: reference")
        ):
            value = replace(value, genotype=f"reference ({species.reference_genotype})")
        value = titles[run["study_accession"]].record(value, run)
        item.sample = value
        study = run["study_accession"] or accession
        item.sample_id = f"{study}_{classify.tissue_label(value.tissue)}_{run['run_accession']}"
        study_titles = titles[run["study_accession"]]
        item.genotype_class, item.genotype_note = classify.genotype_label(
            value,
            exception,
            (
                study_titles.flag(run),
                classify.transgene_flag(run, study_titles.wild_type),
                classify.alias_flag(run, study_titles.wild_type),
            ),
        )
        if item.reason:
            continue
        item.reason = first_reason(
            classify.atac_assay_flag(as_labelled(item), sample.title),
            "" if exception.startswith("genotype: ") else exception,
        )
    return candidates


def read_reason(metrics: checks.Metrics | None) -> str:
    """Why the reads leave a run out."""
    if metrics is None:
        return "not measured"
    if metrics.failed:
        return f"not measured ({metrics.failed})"
    mapped = checks.number(metrics.mapped_fraction)
    organelle = checks.number(metrics.organelle_fraction)
    tss = checks.number(metrics.tss_enrichment)
    if mapped is None or mapped < MIN_MAPPED:
        return f"few fragments (mapped fraction {metrics.mapped_fraction})"
    if organelle is not None and organelle > MAX_ORGANELLE:
        return f"mostly organelle reads ({metrics.organelle_fraction})"
    if tss is None or tss < MIN_TSS:
        return f"no accessibility signal (TSS enrichment {metrics.tss_enrichment})"
    return ""


def same_reads(kept: list[Candidate]) -> dict[str, str]:
    """run -> the kept run it is a copy of. The sample is always a file's first pairs, so the
    same library submitted again, to another archive or topped up with more reads, measures
    the same in every column; different libraries never do. GSA states no read counts, so a
    copy in ENA stays ahead of it."""
    groups: dict[tuple[str, ...], list[Candidate]] = defaultdict(list)
    for item in kept:
        values = tuple(getattr(item.metrics, name, "") for name in METRIC_COLUMNS)
        if all(checks.number(value or "NA") is not None for value in values):
            groups[values].append(item)
    copies = {}
    for group in [*groups.values(), *same_counts(kept)]:
        first, *others = sorted(
            (c for c in group if c.run["run_accession"] not in copies),
            key=lambda c: (-int(c.run.get("read_count") or 0), c.run["run_accession"]),
        )
        copies |= {c.run["run_accession"]: first.run["run_accession"] for c in others}
    return copies | mirrored(kept, copies)


def same_counts(kept: list[Candidate]) -> list[list[Candidate]]:
    """Runs with the same number of reads and bases whose measurements agree wherever both have
    one: older measurements miss columns, so `same_reads` cannot compare them (A. thaliana
    PRJNA597758 was submitted twice, PRJNA889573 again as PRJNA1061528). Round counts and small
    files can agree by chance, and so can counts alone."""
    groups: dict[tuple[int, int], list[Candidate]] = defaultdict(list)
    for item in kept:
        reads, bases = (int(item.run.get(name) or 0) for name in ("read_count", "base_count"))
        if reads >= 1_000_000 and reads % 1000 and bases:
            groups[reads, bases].append(item)

    def values(item: Candidate) -> dict[str, float]:
        found = {n: checks.number(getattr(item.metrics, n, "") or "NA") for n in METRIC_COLUMNS}
        return {name: value for name, value in found.items() if value is not None}

    def agree(one: Candidate, two: Candidate) -> bool:
        a, b = values(one), values(two)
        shared = a.keys() & b.keys()
        return {"mapped_fraction", "tss_enrichment"} <= shared and all(
            a[name] == b[name] for name in shared
        )

    return [
        [first, *same]
        for first, *others in groups.values()
        if (same := [item for item in others if agree(first, item)])
    ]


def number(run: str) -> int:
    return int(re.sub(r"\D", "", run))


def alike(one: Candidate, two: Candidate) -> bool:
    """Whether two samples can come from one library: two shares within 0.02 and the TSS
    enrichment within 10%."""
    pair = [
        [checks.number(getattr(item.metrics, name, "") or "NA") for item in (one, two)]
        for name in ("mapped_fraction", "organelle_fraction", "tss_enrichment")
    ]
    if any(value is None for values in pair for value in values):
        return False
    mapped, organelle, tss = [[value or 0.0 for value in values] for values in pair]
    near = all(abs(a - b) <= 0.02 for a, b in (mapped, organelle))
    return near and abs(tss[0] - tss[1]) <= 0.1 * max(tss)


def mirrored(kept: list[Candidate], copies: dict[str, str]) -> dict[str, str]:
    """The GSA runs of a study mirrored at INSDC that `same_reads` could not prove one by one:
    a slow GSA download gives fewer pairs, and the measurements then differ a little. A mirror
    keeps the order of the runs (CRR2378265-73 are DRR1225877-85), so when two or more runs of
    the two studies are copies at one distance, so is every other pair at that distance that
    measures alike."""
    items = {c.run["run_accession"]: c for c in kept}

    def series(copy: str, original: str) -> tuple[str, str, int]:
        study, mirror = (items[run].run.get("study_accession", "") for run in (copy, original))
        return study, mirror, number(original) - number(copy)

    gsa = {run: item for run, item in items.items() if run.startswith("CRR")}
    proven = Counter(
        series(copy, original)
        for copy, original in copies.items()
        if copy in gsa and original not in gsa
    )
    found = {}
    for original, item in items.items():
        for (study, mirror, distance), pairs in proven.items():
            copy = f"CRR{number(original) - distance}"
            if (
                pairs > 1
                and original not in gsa
                and copy in gsa
                and copy not in copies
                and series(copy, original) == (study, mirror, distance)
                and alike(gsa[copy], item)
            ):
                found[copy] = original
    return found


def measure(
    species: Species,
    kept: list[Candidate],
    options: Options,
    log: Callable[[str], None],
) -> dict[str, checks.Metrics]:
    found = reused_metrics(options.measure_from) if options.measure_from else {}
    todo = {
        c.run["run_accession"]: (c.reads.read1, c.reads.read2)
        for c in kept
        if c.run["run_accession"] not in found
    }
    if not (todo and options.measure):
        return found
    work = options.cache / "atac" / species.folder
    if todo.keys() <= (saved := checks.load_metrics(work / "metrics.tsv")).keys():
        return found | {run: saved[run] for run in todo}  # nothing to map: no index needed
    if not (options.references and options.tools):
        raise ValueError("Measuring ATAC runs needs --references and chromap")
    refs = species.references
    fasta = options.references / refs.fasta
    index = options.chromap_index or checks.chromap_index(
        fasta, options.cache / "chromap" / f"{refs.fasta}.index", options.tools
    )
    organelles = set(refs.organelle_contigs.split(","))
    log(f"{species.folder}: measuring {len(todo)} runs")
    return found | checks.measure(
        todo,
        work,
        fasta,
        index,
        options.references / refs.genes,
        organelles,
        options.tools,
        pairs=options.pairs,
        log=log,
    )


def build(
    species: Species,
    archive: Archive,
    out: Path,
    options: Options,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    started = time.monotonic()
    candidates = metadata(species, archive, options.extra_runs, log)
    kept = [c for c in candidates if not c.reason]
    log(f"{species.folder}: {len(kept)} runs kept on metadata")
    options.timings["metadata_seconds"] = round(time.monotonic() - started, 1)

    reviewed: dict[str, Any] = {}
    if options.adjudicate:
        started = time.monotonic()
        pool = [c for c in candidates if c.sample]
        only = adjudication.scope_runs(species, pool, options.adjudicate.scope, log)
        reviewed = adjudication.apply(
            pool, species, WORKFLOW, archive, options.adjudicate, log, only=only
        )
        options.timings["adjudication_seconds"] = round(time.monotonic() - started, 1)

    biosample_conflicts, excluded_conflict_runs = classify.filter_conflicting_biosamples(
        candidates, exclude=options.exclude_conflicting_biosamples
    )
    if biosample_conflicts:
        preview = ", ".join(list(biosample_conflicts)[:10])
        more = f" (+{len(biosample_conflicts) - 10} more)" if len(biosample_conflicts) > 10 else ""
        log(
            f"{species.folder}: {len(biosample_conflicts)} BioSamples have conflicting runs "
            f"({excluded_conflict_runs} runs left out): {preview}{more}"
        )
    treatment_ontology.filter_candidates(
        candidates,
        exclude_unhelpful=options.exclude_unhelpful_treatment,
        exclude_other=options.exclude_unhelpful_treatment
        and bool(options.adjudicate and options.adjudicate.require_stated_metadata),
        exclude_weird=options.exclude_weird_treatment,
    )
    classify.filter_ecotypes(candidates, exclude=options.exclude_ecotypes)
    classify.filter_tissues(
        candidates,
        exclude_whole_plant=options.exclude_whole_plant,
        exclude_not_stated=options.exclude_unstated_tissue,
    )
    classify.filter_unnamed_mutants(candidates, exclude=options.exclude_unnamed_mutants)
    kept = [c for c in candidates if not c.reason]

    started = time.monotonic()
    found = measure(species, kept, options, log)
    options.timings["measure_seconds"] = round(time.monotonic() - started, 1)
    for item in candidates:
        item.metrics = found.get(item.run["run_accession"])
    for item in kept:
        item.reason = read_reason(item.metrics)
    kept = [c for c in kept if not c.reason]
    copies = same_reads(kept)
    for item in kept:
        if original := copies.get(item.run["run_accession"]):
            item.reason = f"duplicate submission of {original} (same reads)"

    rows, qc = sheet_rows(species, candidates)
    # Runs-qc first: when no run is kept, the sheet is refused but the reasons are written.
    writers.write_runs_qc(out / f"{WORKFLOW}.runs-qc.tsv", qc)
    writers.write_sheet(out / f"{WORKFLOW}.tsv", WORKFLOW, rows, qc)
    reasons = Counter(re.sub(r" \(.*|:.*", "", row["reason_left_out"]) for row in qc)
    return {
        "species": species.folder,
        "workflow": WORKFLOW,
        "runs": len(qc),
        "in_sheet": len(rows),
        "studies": len({row["sample_id"].split("_")[0] for row in rows}),
        "sources": dict(Counter(c.source for c in candidates)),
        "reasons": dict(reasons.most_common()),
        "reused_metrics": sum(
            1 for c in kept if options.measure_from and c.metrics and c.metrics.pairs == 0
        ),
        "ena_requests": archive.requests,
        "timings": options.timings,
        **(
            {
                "conflicting_biosamples": {
                    "count": len(biosample_conflicts),
                    "excluded_runs": excluded_conflict_runs,
                    "samples": biosample_conflicts,
                }
            }
            if biosample_conflicts
            else {}
        ),
        **({"adjudication": reviewed} if reviewed else {}),
    }


def sheet_rows(
    species: Species, candidates: list[Candidate]
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    refs = species.references
    reviewed = any(c.adjudication for c in candidates)
    rows, qc = [], []
    for item in candidates:
        run, value, metrics = item.run, item.sample, item.metrics
        if not item.reason:
            rows.append(
                {
                    "sample_id": item.sample_id,
                    "species": species.folder,
                    "read1_url": item.reads.read1,
                    "read2_url": item.reads.read2,
                    "reference_fasta": refs.fasta,
                    "reference_genes": refs.genes,
                    "organelle_contigs": refs.organelle_contigs,
                }
            )
        measured = {name: getattr(metrics, name) if metrics else "NA" for name in METRIC_COLUMNS}
        qc.append(
            {
                "run": run["run_accession"],
                "study": study_name(run),
                "sample_id": item.sample_id,
                "in_sheet": "no" if item.reason else "yes",
                "reason_left_out": item.reason,
                "source": item.source,
                "processed_earlier": item.processed,
                "sample": run.get("sample_accession", ""),
                "read_count": run.get("read_count", ""),
                "base_count": run.get("base_count", ""),
                "organism": organism(run),
                "ena_layout": run.get("library_layout", ""),
                "layout": item.reads.layout,
                "pairs_sampled": str(metrics.pairs) if metrics and metrics.pairs else "NA",
                **measured,
                "genotype_class": item.genotype_class,
                "genotype_note": item.genotype_note,
                "unnamed_mutant": classify.unnamed_mutant_label(item),
                "genotype": value.genotype if value else "",
                "treatment": value.treatment if value else "",
                "treatment_canonical": value.treatment_canonical if value else "",
                "treatment_peco": (
                    treatment_ontology.peco(value.treatment_canonical) if value else ""
                ),
                "treatment_basis": value.treatment_basis if value else "",
                "treatment_dose": value.treatment_dose if value else "",
                "treatment_timepoint": value.treatment_timepoint if value else "",
                "peak_effect": value.peak_effect if value else "",
                "tissue": value.tissue if value else "",
                "tissue_po": value.tissue_po if value else "",
                "tissue_basis": value.tissue_basis if value else "",
                **genotype_terms.columns(species.folder, value.genotype_text if value else ""),
                "genotype_text": value.genotype_text if value else "",
                "treatment_text": value.treatment_text if value else "",
                "tissue_text": value.tissue_text if value else "",
                "titles": classify.joined(run.get("experiment_title"), run.get("sample_title"))[
                    :200
                ],
                **(
                    {
                        "adjudication": item.adjudication[0] if item.adjudication else "",
                        "adjudication_reason": item.adjudication[1] if item.adjudication else "",
                    }
                    if reviewed
                    else {}
                ),
            }
        )
    return rows, qc
