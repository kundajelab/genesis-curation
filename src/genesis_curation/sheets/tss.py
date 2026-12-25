"""Build a tss-seq sample sheet for one species from ENA, with a reason for every run left out.

Candidates are runs of the species whose library selection is CAGE or whose study, experiment
or sample title or library name names a TSS method, plus every other run of those studies (so
RNA-seq and control runs inside a TSS study are seen and explained), plus the runs of a
metadata-sheet tab (`--extra-runs`, see tabs.py) that the search missed, such as ENA runs
without taxonomy. Reasons are checked in this order; the first that applies is recorded:
 1. listed in the tab but not served by ENA; another species; not short-read
    transcriptomic, or no sample accession;
 2. an unsupported 5'-end method (nanoPARE/degradome, NAD-RNA capture, TIF-seq, PEAT, nascent
    capped RNA, differential TSS RNA-seq) or a cap-less control library;
 3. no supported method (the run's own text names another assay such as RNA-seq or small RNA,
    or nothing names a TSS method); the method comes from the run's text, then the study title,
    then a CAGE library selection, then a per-study entry in `data/tss.yaml`;
 4. a per-study exclusion in `data/tss.yaml`; 5. read files (files.py; the method's mates);
 6. duplicate submission of another kept run (same first reads);
 7. TSS signal of the first 20,000 reads at the chosen trim: at least 10,000 reads sampled,
    at least 20% uniquely mapped, at least 30% of 5' ends within 100 bases of an annotated
    transcript start.
Genotype labels runs and does not leave them out (genotype_label): mutants, other accessions
and genotypes nobody states are kept, and so are treated samples (issue #13). A reference
sample whose text names an allele or mutant, or lacks the wild-type marker other runs of the
study carry, is labelled "uncertain (title suggests mutant)". Runs of studies the team
processed before (data/processed.yaml) follow the same rules; the taxa listed there count as
the species.
trim_5p is the trim that puts the offset mode of 5' ends at 0 (-1 for cap-trapping methods,
whose added G the workflow removes); adapter_3p is the most frequent known 3' adapter in the
reads (TruSeq when none reaches 1%). See measure/tss.py.
"""

from __future__ import annotations

import argparse
import csv
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import adjudicate as adjudication
from . import classify, files, genotype_terms, processed, treatment_ontology, writers
from .archives import RUN_FIELDS, Archive, Run, Sample, organism, unlisted_runs
from .measure import duplicates
from .measure import tss as signal
from .species import DATA, Species
from .tabs import is_gsa, tab_rows

WORKFLOW = "tss-seq"
MIN_SAMPLED, MIN_UNIQUE, MIN_NEAR = 10_000, 0.2, 0.3
FIELDS = (*RUN_FIELDS, "library_name")
L, R = classify.L, classify.R

# Text searched in ENA (case-insensitive, as substrings) to find TSS studies.
SEARCH_TERMS = (
    "TSS",
    "transcription start",
    "start site",
    "CAGE",
    "csRNA",
    "cap analysis",
    "capped",
    "cap-trap",
    "cap trap",
    "oligo-cap",
    "oligocap",
    "RAMPAGE",
    "Smar2C2",
    "5' cap",
    # Unsupported 5'-end methods, so that their runs are seen and explained. ENA wildcards
    # match nothing once the term holds "+" or "'", so NAD+ capture is found by its "NAD_"
    # sample names and 5'GRO-seq is not searched.
    "nanoPARE",
    "NAD_",
    "GRO-cap",
)
# NCBI also searches study abstracts and protocols, so only the methods' names are asked for.
NCBI_TERM = " OR ".join(
    (
        "cage[Selection]",
        *(
            f'"{name}"[All Fields]'
            for name in ("TSS-seq", "CAGE-seq", "nanoCAGE", "nAnT-iCAGE", "csRNA-seq", "RAMPAGE")
        ),
        *(f'"{name}"[All Fields]' for name in ("Smar2C2", "STRIPE-seq", "nanoPARE", "GRO-cap")),
    )
)
SEARCH_FIELDS = ("study_title", "experiment_title", "sample_title", "library_name")

# Supported methods (the schema's), first match wins. Specific protocol names come before the
# generic "TSS-seq", which some studies use for nanoCAGE or oligo-capping libraries alike.
METHODS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (method, re.compile(L + pattern + R, re.I))
    for method, pattern in (
        ("Smar2C2", r"smart?-?2-?c-?2"),
        ("RAMPAGE", r"rampage"),
        ("nAnT-iCAGE", r"nant-?icage"),
        ("csRNA-seq", r"csrna(-?seq)?"),
        ("oligo-capping", r"oligo-?cap\w*"),
        (
            "CAGE",
            r"(nano)?cage(-?(seq|xl|\d+))?|cap[-_ ]?trap\w*|cap analysis of gene expression",
        ),
        ("TSS-seq", r"tss[-_ ]?seq\w*|tss sequencing"),
    )
)
CAP_TRAPPING = {"CAGE", "nAnT-iCAGE"}
TEMPLATE_SWITCHING = {"RAMPAGE", "Smar2C2"}
# 5'-end methods the workflow does not support, named in a run's text or its study title.
UNSUPPORTED: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(L + pattern + R, re.I), reason)
    for pattern, reason in (
        (
            r"nanopare|pare|degradome|gmuct|uncapped",
            "5' ends of capped and uncapped RNA (nanoPARE, degradome); not a supported method",
        ),
        (
            r"nad\+?[-_ ]?(capture-?seq|captureseq|tag-?seq|seq|rnas?|capped)|nad\+?",
            "NAD-RNA capture, not 5' cap TSS mapping",
        ),
        (r"tif-?seq", "TIF-seq (paired 5'-3' ends of full transcripts); not a supported method"),
        (
            r"peat",
            "PEAT (paired-end analysis of TSSs, other read structure); not a supported method",
        ),
        (
            r"5'?[-_ ]?gro-?seq|gro-?cap|pro-?cap|start-?seq",
            "nascent capped RNA (5'GRO-seq, GRO-cap); not a supported method",
        ),
        (
            r"tss[-_ ]rna-?seq|d-?rna-?seq",
            "differential TSS RNA-seq (TAP/TEX); not a supported method",
        ),
    )
)
CAP_LESS = re.compile(
    L + r"cap[-_ ]?less|no[-_ ]?cap|minus[-_ ]?cap|without[-_ ]cap|non[-_ ]?cap\w*" + R, re.I
)
RNA_SEQ = re.compile(L + r"m?rna-?seq\w*|rna-?sequencing|transcriptome" + R, re.I)
SUFFIX_STRATEGY = re.compile(r"\s+(rna-seq|other|ncrna-seq|mirna-seq|cloneend|fl-cdna)\s*$", re.I)


@dataclass
class Options:
    cache: Path
    measure: bool = True
    measure_from: Path | None = None
    references: Path | None = None
    star_index: Path | None = None
    tools: signal.Tools | None = None
    probe_duplicates: bool = True
    extra_runs: Path | None = None
    adjudicate: adjudication.Settings | None = None
    exclude_unhelpful_treatment: bool = False
    exclude_weird_treatment: bool = False
    exclude_ecotypes: bool = False
    exclude_whole_plant: bool = False
    exclude_unstated_tissue: bool = False
    exclude_unnamed_mutants: bool = False
    exclude_conflicting_biosamples: bool = True
    timings: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class Signal:
    """TSS signal of a run at its chosen trim, measured now or reused from a TSV."""

    reads_sampled: int
    unique_fraction: float
    near_close: float | None
    near: float
    offset_mode: str
    trim: int
    adapter: str
    first_g: str = "NA"
    source: str = "measured"


@dataclass
class Candidate:
    run: Run
    study: str
    method: str = ""
    method_source: str = ""
    sample_id: str = ""
    sample: classify.SampleClass | None = None
    reads: files.ReadFiles = field(default_factory=files.ReadFiles)
    reason: str = ""
    signal: Signal | None = None
    processed: str = ""  # the processed study's label (data/processed.yaml)
    adjudication: tuple[str, str] | None = None
    genotype_class: str = ""
    genotype_note: str = ""


def study_of(run: Run) -> str:
    return run.get("secondary_study_accession") or run.get("study_accession") or ""


def run_text(run: Run, species: Species) -> str:
    """The run's own text: experiment title without the instrument prefix and the GEO
    "<species> <strategy>" suffix, the sample title and the library name."""
    title = classify.SEQUENCING_PREFIX.sub("", run.get("experiment_title", ""))
    title = SUFFIX_STRATEGY.sub("", title)
    title = re.sub(
        r"\s*" + re.escape(species.scientific_name) + r"\s*$", "", title.strip(), flags=re.I
    )
    return " | ".join(
        value
        for value in (title, run.get("sample_title", ""), run.get("library_name", ""))
        if value
    )


def named_method(text: str) -> str:
    return next((method for method, pattern in METHODS if pattern.search(text)), "")


def unsupported(text: str) -> str:
    return next((reason for pattern, reason in UNSUPPORTED if pattern.search(text)), "")


def without_methods(text: str) -> str:
    for _, pattern in METHODS:
        text = pattern.sub(" ", text)
    return text


def other_assay(text: str) -> str:
    """Another assay named in a run's own text (TSS method names removed first, so that
    "Cap_trap" is not a translatome TRAP), or ''."""
    rest = without_methods(text)
    for pattern, label in classify.ASSAYS:
        if label != "TSS" and pattern.search(rest):
            return label
    return "RNA-seq" if RNA_SEQ.search(rest) else ""


def usable(run: Run) -> str:
    if run.get("library_source") != "TRANSCRIPTOMIC":
        return f"library source {run.get('library_source') or 'not stated'}"
    if run.get("instrument_platform") not in classify.SHORT_READ:
        return f"not short-read ({run.get('instrument_platform') or 'platform not stated'})"
    if not run.get("sample_accession"):
        return "no sample accession"
    return ""


def override_for(run: Run, table: dict[str, Any]) -> dict[str, Any]:
    """Study override entry matching `run` by secondary or primary accession, scoped by `runs`."""
    entry = table.get(study_of(run)) or table.get(run.get("study_accession", "")) or {}
    if entry.get("runs") and run["run_accession"] not in entry["runs"]:
        return {}
    return entry


def method_of(run: Run, species: Species, overrides: dict[str, Any]) -> tuple[str, str, str]:
    """(method, where it came from, reason the run is not a supported TSS library)."""
    text = run_text(run, species)
    study_title = run.get("study_title", "")
    entry = override_for(run, overrides)
    if reason := unsupported(text):
        return "", "", reason
    if CAP_LESS.search(text):
        return "", "", "cap-less control library (no cap selection)"
    method, source = named_method(text), "run text"
    if not method:
        if assay := other_assay(text):
            return "", "", f"not a TSS library ({assay} run in the study)"
        if reason := unsupported(study_title):
            return "", "", reason
        method, source = named_method(study_title), "study title"
    if not method and run.get("library_selection") == "CAGE":
        if RNA_SEQ.search(study_title):
            return "", "", "not a TSS library (CAGE selection, but the study is RNA-seq)"
        method, source = "CAGE", "library selection"
    if entry.get("method"):
        method, source = entry["method"], "data/tss.yaml"
    if not method:
        return "", "", "not a TSS library (no TSS method named)"
    return method, source, ""


class StudyTitles:
    """Genotype and treatment named in a run's own text, with the study's other runs as
    context: a run is a mutant when it names an allele or mutant, or when other runs of its
    study carry a wild-type marker that its own text lacks."""

    def __init__(self, species: Species, texts: list[str]) -> None:
        self.wild_type = re.compile(
            f"{classify.TITLE_WILD_TYPE}|{species.title_marker.pattern}", re.I
        )
        self.study_wild_type = any(self.wild_type.search(text) for text in texts)

    def genotype(self, text: str) -> str:
        mutant = classify.MUTANT.search(text)
        if mutant:
            return f"text names a mutant ({mutant.group(0)})"
        if self.study_wild_type and not self.wild_type.search(text):
            return "no wild-type marker, which other runs of the study have"
        return ""


def genotype_label(
    species: Species, value: classify.SampleClass, text: str, titles: StudyTitles
) -> tuple[str, str]:
    """The run's genotype label and note (classify.genotype_label), where a line derived from
    the reference genotype (such as a cell line) counts as the reference."""
    line = species.reference_lines
    found = line.search(f"{value.genotype_text} | {text}") if line else None
    if found:
        return "reference", f"line of the reference genotype ({found.group(0)})"
    return classify.genotype_label(value, "", (titles.genotype(text),))


def overrides(species: Species) -> dict[str, Any]:
    data = yaml.safe_load((DATA / "tss.yaml").read_text()) or {}
    return data.get(species.folder) or {}


def discover(species: Species, archive: Archive, log: Callable[[str], None]) -> list[Run]:
    """Runs of TSS studies of the species (see the module docstring)."""
    taxon = species.tax_query
    text = " OR ".join(f'{f}="*{t}*"' for f in SEARCH_FIELDS for t in SEARCH_TERMS)
    found: dict[str, Run] = {}
    for query in (f'{taxon} AND library_selection="CAGE"', f"{taxon} AND ({text})"):
        for run in archive.search(query, FIELDS):
            found[run["run_accession"]] = run
    more = unlisted_runs(archive, species.taxa, NCBI_TERM, found, FIELDS)
    found.update((run["run_accession"], run) for run in more)
    studies = sorted({run["study_accession"] for run in found.values() if run["study_accession"]})
    for start in range(0, len(studies), 50):
        chunk = " OR ".join(f'study_accession="{s}"' for s in studies[start : start + 50])
        for run in archive.search(f"{taxon} AND ({chunk})", FIELDS):
            found.setdefault(run["run_accession"], run)
    log(f"{species.folder}: {len(found)} runs in {len(studies)} candidate TSS studies")
    return sorted(found.values(), key=lambda run: run["run_accession"])


NOT_IN_ENA = "not in ENA (listed in the metadata sheet)"
GSA_ONLY = "GSA run (listed in the metadata sheet); not in ENA"


def tab_runs(
    species: Species, archive: Archive, extra: Path, known: set[str], log: Callable[[str], None]
) -> tuple[list[Run], dict[str, str]]:
    """ENA records of the runs a sheet tab lists that the search missed (ENA runs without
    taxonomy among them), and a reason for each listed accession ENA does not serve."""
    tab = tab_rows(extra, species)
    wanted = [a for a in tab if a not in known and not is_gsa(a)]
    fetched = {run["run_accession"]: run for run in archive.runs(wanted, FIELDS)}
    found = [run for accession, run in fetched.items() if accession not in known]
    served = {run["run_accession"] for run in found} | {
        run.get("experiment_accession", "") for run in found
    }
    absent = {a: GSA_ONLY if is_gsa(a) else NOT_IN_ENA for a in tab if a not in known}
    absent = {a: why for a, why in absent.items() if a not in served}
    for accession in absent:
        if accession.startswith(("SRX", "ERX", "DRX", "CRX")):
            absent[accession] = absent[accession].replace("not in ENA", "no runs in ENA")
    log(
        f"{species.folder}: {len(tab)} tab accessions; {len(found)} more runs from ENA,"
        f" {len(absent)} not served"
    )
    return found, absent


def other_species(species: Species, run: Run) -> str:
    taxon = run.get("tax_id", "")
    entry = processed.study(WORKFLOW, species.folder, run)
    if entry and taxon in entry.taxa:
        return ""
    return f"other species (taxon {taxon})" if taxon and not species.has_taxon(taxon) else ""


def metadata(
    species: Species, archive: Archive, log: Callable[[str], None], extra: Path | None = None
) -> list[Candidate]:
    runs = discover(species, archive, log)
    absent: dict[str, str] = {}
    if extra:
        known = {run["run_accession"] for run in runs}
        known |= {run.get("experiment_accession", "") for run in runs}
        more, absent = tab_runs(species, archive, extra, known, log)
        runs += more
        runs += [
            {**dict.fromkeys(FIELDS, ""), "run_accession": accession}
            for accession in sorted(absent)
        ]
    table = overrides(species)
    candidates = []
    for run in runs:
        item = Candidate(
            run, study_of(run), processed=processed.label(WORKFLOW, species.folder, run)
        )
        item.reason = (
            absent.get(run["run_accession"], "") or other_species(species, run) or usable(run)
        )
        if not item.reason:
            item.method, item.method_source, item.reason = method_of(run, species, table)
        candidates.append(item)
    by_sample: dict[str, list[Candidate]] = defaultdict(list)
    for item in candidates:
        if not item.reason:
            by_sample[item.run["sample_accession"]].append(item)
    samples = archive.samples(by_sample)
    by_study: dict[str, list[str]] = defaultdict(list)
    for item in candidates:
        by_study[item.study].append(run_text(item.run, species))
    titles = {study: StudyTitles(species, texts) for study, texts in by_study.items()}
    study_runs: dict[str, list[Run]] = defaultdict(list)
    for item in candidates:
        study_runs[item.study].append(item.run)
    treated = {study: classify.StudyTitles(species, runs) for study, runs in study_runs.items()}
    for accession, items in by_sample.items():
        sample = samples.get(accession) or Sample(accession, missing=True)
        for item in items:
            run = item.run
            value = treated[item.study].record(classify.classify_sample(species, sample, run), run)
            entry = override_for(run, table)
            text = run_text(run, species)
            item.sample = value
            item.sample_id = (
                f"{item.study}_{classify.tissue_label(value.tissue)}_{run['run_accession']}"
            )
            item.reads = tss_files(run, item.method, entry.get("tss_read"))
            item.genotype_class, item.genotype_note = genotype_label(
                species, value, text, titles[item.study]
            )
            item.reason = next(
                (reason for reason in (entry.get("reason", ""), item.reads.reason) if reason),
                "",
            )
    return candidates


def tss_files(run: Run, method: str, tss_read: int | None = None) -> files.ReadFiles:
    """The file whose reads start at the TSS: read 1, RAMPAGE's read 2 (or read 1 where
    data/tss.yaml says so), both mates for Smar2C2."""
    reads = files.resolve(run)
    if reads.reason:
        return reads
    if method == "Smar2C2":
        return reads if reads.read2 != "-" else files.ReadFiles(reason="Smar2C2 run without mates")
    if method == "RAMPAGE":
        if reads.read2 == "-":
            return files.ReadFiles(reason="RAMPAGE run without read 2")
        return files.ReadFiles(reads.read1 if tss_read == 1 else reads.read2)
    return files.ReadFiles(reads.read1)


def reused_signals(path: Path) -> dict[str, Signal]:
    """Signals measured earlier: a runs-qc TSV with run, reads_sampled,
    mapped_unique_fraction, near_TSS_100 and trim_5p/adapter_3p (and optionally near_TSS_10,
    offset_mode), such as the curated runs-qc table or an earlier build's."""
    found = {}
    with path.open(newline="") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            reads = row.get("reads_sampled", "")
            if not reads.isdigit() or not row.get("trim_5p"):
                continue
            try:
                unique = float(row["mapped_unique_fraction"])
                near = float(row["near_TSS_100"])
            except KeyError, ValueError:
                continue
            close = row.get("near_TSS_10", "")
            found[row["run"]] = Signal(
                reads_sampled=int(reads),
                unique_fraction=unique,
                near_close=float(close) if re.fullmatch(r"[0-9.]+", close) else None,
                near=near,
                offset_mode=row.get("offset_mode") or "NA",
                trim=0 if row["trim_5p"] == "-" else int(row["trim_5p"]),
                adapter=row.get("adapter_3p") or signal.TRUSEQ,
                first_g=row.get("first_g") or "NA",
                source="reused",
            )
    return found


def target_offset(method: str) -> int:
    return -1 if method in CAP_TRAPPING else 0


def measured_signal(method: str, value: signal.Measurement) -> Signal | None:
    if not value.profile.reads or not value.sweep:
        return None
    trim = signal.choose_trim(value.sweep, target_offset(method))
    at = value.sweep[trim]
    # Smar2C2 maps only the reads holding the primer, UMI and AT (of both mates).
    mapped = value.profile.reads
    if method == "Smar2C2":
        mapped = round(value.profile.reads * value.profile.smart_rate)
    return Signal(
        reads_sampled=value.profile.reads,
        unique_fraction=round(at.unique_fraction(mapped), 3),
        near_close=round(at.near_close / at.unique, 3) if at.unique else None,
        near=round(at.near_fraction, 3),
        offset_mode="NA" if at.offset_mode is None else str(at.offset_mode),
        trim=trim,
        adapter=value.profile.adapter,
        first_g=f"{value.profile.first_g:.3f}",
    )


def signal_reason(item: Candidate) -> str:
    value = item.signal
    if value is None:
        return "TSS signal not measured"
    if value.reads_sampled < MIN_SAMPLED:
        return f"too few reads sampled ({value.reads_sampled})"
    if value.unique_fraction < MIN_UNIQUE:
        return f"few uniquely mapped reads ({value.unique_fraction:.2f})"
    if value.near < MIN_NEAR:
        return f"no TSS signal (near_TSS_100 {value.near:.3f})"
    return ""


def build(
    species: Species,
    archive: Archive,
    out: Path,
    options: Options,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    started = time.monotonic()
    candidates = metadata(species, archive, log, options.extra_runs)
    kept = [c for c in candidates if not c.reason]
    log(f"{species.folder}: {len(kept)} runs kept on metadata")
    if options.probe_duplicates:
        found = duplicates.find(
            {c.run["run_accession"]: c.run["read_count"] for c in kept},
            {c.run["run_accession"]: c.reads.read1 for c in kept},
            options.cache,
            offline=archive.offline,
        )
        for item in kept:
            if item.run["run_accession"] in found:
                item.reason = (
                    f"duplicate submission of {found[item.run['run_accession']]} (same reads)"
                )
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

    started = time.monotonic()
    kept = [c for c in kept if not c.reason]
    signals = reused_signals(options.measure_from) if options.measure_from else {}
    todo = [c for c in kept if c.run["run_accession"] not in signals]
    if todo and options.measure:
        if not (options.references and options.tools):
            raise ValueError("Measuring TSS signal needs --references and --star")
        refs = species.references
        index = options.star_index or options.references / refs.star_index
        jobs = [
            signal.Job(
                run=c.run["run_accession"],
                urls=(c.reads.read1, c.reads.read2) if c.method == "Smar2C2" else (c.reads.read1,),
                local=c.method in TEMPLATE_SWITCHING,
                smart=c.method == "Smar2C2",
            )
            for c in todo
        ]
        measured = signal.measure(
            jobs,
            options.cache / "tss" / species.folder,
            index,
            options.references / refs.annotation,
            options.tools,
            log=log,
        )
        for item in todo:
            value = measured_signal(item.method, measured[item.run["run_accession"]])
            if value:
                signals[item.run["run_accession"]] = value
            else:
                item.reason = "download failed"
    options.timings["signal_seconds"] = round(time.monotonic() - started, 1)
    for item in kept:
        item.signal = signals.get(item.run["run_accession"])
        item.reason = item.reason or signal_reason(item)

    rows, qc = sheet_rows(species, candidates)
    writers.write_runs_qc(out / f"{WORKFLOW}.runs-qc.tsv", qc)
    if rows:
        writers.write_sheet(out / f"{WORKFLOW}.tsv", WORKFLOW, rows, qc)
    else:  # the schema wants at least one sample; an empty sheet is only a header
        writers.write_tsv(out / f"{WORKFLOW}.tsv", writers.header(WORKFLOW), [])
    reasons = Counter(re.sub(r" \(.*| of \S+", "", row["reason_left_out"]) for row in qc)
    return {
        "species": species.folder,
        "workflow": WORKFLOW,
        "runs": len(qc),
        "in_sheet": len(rows),
        "studies": len({row["sample_id"].split("_")[0] for row in rows}),
        "methods": dict(Counter(row["method"] for row in rows)),
        "trims": dict(Counter(row["trim_5p"] for row in rows)),
        "reasons": dict(reasons.most_common()),
        "reused_signals": sum(1 for c in kept if c.signal and c.signal.source == "reused"),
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
        run, value, measured = item.run, item.sample, item.signal
        trim = "NA" if measured is None else str(measured.trim) if measured.trim else "-"
        if not item.reason:
            assert measured is not None
            rows.append(
                {
                    "sample_id": item.sample_id,
                    "species": species.folder,
                    "read1_url": item.reads.read1,
                    "read2_url": item.reads.read2,
                    "method": item.method,
                    "trim_5p": trim,
                    "adapter_3p": measured.adapter,
                    "reference_fasta": refs.fasta,
                    "reference_annotation": refs.annotation,
                    "organelle_contigs": refs.organelle_contigs,
                }
            )
        qc.append(
            {
                "run": run["run_accession"],
                "study": item.study,
                "sample_id": item.sample_id,
                "in_sheet": "no" if item.reason else "yes",
                "reason_left_out": item.reason,
                "processed_earlier": item.processed,
                "sample": run.get("sample_accession", ""),
                "read_count": run.get("read_count", ""),
                "base_count": run.get("base_count", ""),
                "organism": organism(run),
                "ena_layout": run.get("library_layout", ""),
                "layout": item.reads.layout,
                "library_selection": run.get("library_selection", ""),
                "method": item.method,
                "method_source": item.method_source,
                "trim_5p": trim,
                "adapter_3p": measured.adapter if measured else "NA",
                "reads_sampled": str(measured.reads_sampled) if measured else "NA",
                "mapped_unique_fraction": f"{measured.unique_fraction:.3f}" if measured else "NA",
                "near_TSS_10": (
                    f"{measured.near_close:.3f}"
                    if measured and measured.near_close is not None
                    else "NA"
                ),
                "near_TSS_100": f"{measured.near:.3f}" if measured else "NA",
                "offset_mode": measured.offset_mode if measured else "NA",
                "first_g": measured.first_g if measured else "NA",
                "signal_source": measured.source if measured else "",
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
                "title": run_text(run, species)[:200],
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


def options(
    args: argparse.Namespace,
    cache: Path,
    adjudicate: adjudication.Settings | None = None,
) -> Options:
    """Options from `genesis sheets build` arguments."""
    measure = not args.no_measure
    return Options(
        cache=cache,
        measure=measure,
        measure_from=args.measure_from,
        references=args.references,
        star_index=args.star_index,
        tools=signal.Tools.find(args.star, args.threads) if measure else None,
        probe_duplicates=not args.no_probe,
        extra_runs=args.extra_runs,
        adjudicate=adjudicate,
        exclude_unhelpful_treatment=getattr(args, "exclude_unhelpful_treatment", False),
        exclude_weird_treatment=getattr(args, "exclude_weird_treatment", False),
        exclude_ecotypes=getattr(args, "exclude_ecotypes", False),
        exclude_whole_plant=getattr(args, "exclude_whole_plant", False),
        exclude_unstated_tissue=getattr(args, "exclude_unstated_tissue", False),
        exclude_unnamed_mutants=getattr(args, "exclude_unnamed_mutants", False),
    )
