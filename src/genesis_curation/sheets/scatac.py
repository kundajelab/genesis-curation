"""Build a scatac-reads sample sheet for one species from NCBI SRA: one row per 10x library
with its runs, and a reason for every candidate run left out.

Candidates are SRA experiments of the species (not its sub-taxa) found by an Entrez search
for ATAC-seq, single-cell genomic libraries and single-cell ATAC terms, plus every other
experiment of a study that holds a 10x-like run (mixed-species pools, BAM resubmissions,
lanes in other experiments). An experiment is a candidate when it looks single-cell: a
single-cell library source, a 16- or 24-base read, three or more reads per spot,
single-cell words in its titles (or, for ATAC-seq, its study title), a BioSample shared
with such an experiment, or a listing in a metadata-sheet tab (`--extra-runs`, see tabs.py).
Bulk ATAC-seq of two reads is not a candidate. A listed run SRA does not serve (GSA runs) is
recorded with that reason.

Runs are grouped into libraries: one SRA experiment, merged with the other experiments of
its study that share its BioSample and whose titles differ only by a lane or sample-index
suffix (`atsht_S1` .. `atsht_S4`), plus the merges in `data/scatac.yaml`.

A library's reason is the first that applies:
 1. a run has no reads in SRA, or is not public;
 2. mixed-species pool (sample of another taxon whose titles name this species);
 3. not ATAC (RNA, CUT&Tag, histone marks, ...) by library source, strategy or titles;
 4. the same library as a 10x experiment, resubmitted without the barcode read (same
    BioSample and spot count, usually a BAM), or listed in `same_as`;
 5. excluded by hand (`exclude` in data/scatac.yaml);
 6. read structure: every run needs exactly one barcode read (16 bases: 10x-atac-v1 with
    the 737K-cratac-v1 whitelist; 24 bases: 10x-multiome-atac with 737K-arc-v1; 28 bases:
    sci-atac, a sample index then the combinatorial cell index, no whitelist) and two
    genomic reads of at least 30 bases. A barcode read of another length is reported as
    such.
    When a library's runs differ in structure, it keeps the runs of the chemistry with the
    most spots and leaves the others out (issue #14: rice SRP438549 has 24-base multiome
    runs and runs whose 16-base barcode read is reverse-complemented, without the spacer);
 7. mixed instruments: reads after the first 200,000 come from another instrument family
    (measure/instruments.py), so the workflow's single barcode orientation is wrong for them.
Genotype labels libraries and does not leave them out (classify.genotype_label, with study
values from data/scatac.yaml): mutants, other accessions and genotypes nobody states are kept,
and so are treated samples (issue #13). A reference sample whose within-study title rules
(classify.StudyTitles), transgene words or alias suggest a mutant is labelled
"uncertain (title suggests mutant)".
"""

from __future__ import annotations

import dataclasses
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import adjudicate as adjudication
from . import classify, genotype_terms, treatment_ontology, writers
from .archives import Archive, Run, Sample, SraExperiment, SraRun, sra_experiments, sra_search
from .classify import L, R
from .measure import instruments
from .species import DATA, Species
from .tabs import is_gsa, tab_rows

WORKFLOW = "scatac-reads"
# Barcode read length -> (chemistry, whitelist), as workflows/scatac-reads.nf reads them.
# The whitelist follows the chemistry, not the assay: multiome ATAC barcodes come from Cell
# Ranger ARC's ATAC list (737K-arc-v1, issue #17), which the workflow downloads from a
# versioned Zenodo record when it is missing from the references folder. Read length
# cannot tell 10x kits that share a read structure apart (Next GEM from GEM-X); such a kit
# needs its own chemistry and list.
BARCODES = {
    16: ("10x-atac-v1", "737K-cratac-v1.txt"),
    24: ("10x-multiome-atac", "737K-arc-v1.txt"),
    28: ("sci-atac", "-"),
}
MIN_GENOMIC = 30
NOT_LOADED = "no reads in SRA (not loaded)"
MIN_INDEX = 6  # shorter reads are sample indexes, not cell barcodes
SEARCH = (
    '{organism} AND ("atac seq"[Strategy] OR "genomic single cell"[Source] '
    'OR scATAC OR snATAC OR "sci-ATAC" OR multiome OR "single cell ATAC" '
    'OR "single nucleus ATAC" OR "single nuclei ATAC")'
)
ATAC_STRATEGIES = {"ATAC-seq", "OTHER"}
SINGLE_CELL = re.compile(
    L + r"s[cn]-?atac\w*|sci-?atac\w*|s-?nuc-?atac\w*|single[- ]?(cell|nucle\w*)|multiome|"
    r"10x|chromium" + R,
    re.I,
)
NOT_ATAC = re.compile(
    L + r"(sn|sc)?cut ?(&|and) ?(tag|run)|(sn|sc)?his|h3k\d+\w*|chip-?seq|methyl\w*|"
    r"bisulfite|gex|(sc|sn)rna\w*|rna-?seq|rna" + R,
    re.I,
)
LANE = re.compile(r"(?:[_-](?:s|l|lane)0*\d+|[,;]?\s*lane\s*\d+)\s*$", re.I)
REPLICATE = re.compile(r"(?<![a-z])rep(?:licate)?[ _-]?(\d+)", re.I)
TIME = re.compile(r"(?<![a-z0-9.])(\d+) ?(h|hr|hpi|d|dpi)(?![a-z])", re.I)
CONTROL_WORD = re.compile(r"(?<![a-z])(mock|control|untreated)(?![a-z])", re.I)


QC_FIELDS = (
    "run", "study", "sample_id", "in_sheet", "reason_left_out", "experiments", "sra_runs",
    "biosample", "organism", "spots", "read_lengths", "chemistry", "strategy", "source",
    "instruments",
    "genotype_class", "genotype_note", "genotype", "treatment", "treatment_canonical",
    "treatment_peco", "treatment_basis", "treatment_dose", "treatment_timepoint", "peak_effect",
    "tissue", "tissue_po", "tissue_basis", "genotype_accession", "genotype_accession_id",
    "genotype_genes", "genotype_gene_names", "genotype_basis", "genotype_text",
    "treatment_text", "titles", "submitted_files",
)  # fmt: skip


@dataclass
class Options:
    cache: Path
    probe: bool = True
    vdb_dump: str | None = None
    extra_runs: Path | None = None
    dump: instruments.Dump | None = None  # replaces vdb-dump in tests
    adjudicate: adjudication.Settings | None = None
    exclude_unhelpful_treatment: bool = False
    exclude_weird_treatment: bool = False
    exclude_ecotypes: bool = False
    exclude_whole_plant: bool = False
    exclude_unstated_tissue: bool = False
    exclude_unnamed_mutants: bool = False
    timings: dict[str, float] = field(default_factory=dict)


@dataclass
class Library:
    experiments: list[SraExperiment]
    reason: str = ""
    chemistry: str = ""
    sample: classify.SampleClass | None = None
    genotype_class: str = ""
    genotype_note: str = ""
    sample_id: str = ""
    adjudication: tuple[str, str] | None = None
    probes: dict[str, instruments.RunInstruments] = field(default_factory=dict)
    dropped: dict[str, str] = field(default_factory=dict)  # run -> why it is left out

    @property
    def run(self) -> Run:
        fields = self.lead.run_fields()
        fields["study_title"] = self.lead.study_title
        if not fields["run_accession"]:
            fields["run_accession"] = self.lead.accession
        return fields

    @property
    def lead(self) -> SraExperiment:
        return self.experiments[0]

    @property
    def all_runs(self) -> list[SraRun]:
        return sorted(
            (run for experiment in self.experiments for run in experiment.runs),
            key=lambda run: (len(run.accession), run.accession),
        )

    @property
    def runs(self) -> list[SraRun]:
        """The runs the sheet lists: every run but those left out on their own."""
        return [run for run in self.all_runs if run.accession not in self.dropped]


@dataclass(frozen=True)
class Decisions:
    """data/scatac.yaml for one species."""

    studies: dict[str, dict[str, str]] = field(default_factory=dict)
    merge: list[list[str]] = field(default_factory=list)
    same_as: dict[str, str] = field(default_factory=dict)  # experiment -> reason
    exclude: dict[str, str] = field(default_factory=dict)  # experiment -> reason


def decisions(species: Species, path: Path = DATA / "scatac.yaml") -> Decisions:
    data = (yaml.safe_load(path.read_text()) or {}).get(species.folder) or {}
    for section in ("merge", "same_as", "exclude"):
        for entry in data.get(section) or []:
            if not entry.get("why"):
                raise ValueError(f"{path.name}: {species.folder} {section} entry without why")
    for study, entry in (data.get("studies") or {}).items():
        if not entry.get("why"):
            raise ValueError(f"{path.name}: {species.folder} study {study} without why")
    return Decisions(
        studies={
            study: {k: str(v) for k, v in entry.items() if k in ("genotype", "treatment")}
            for study, entry in (data.get("studies") or {}).items()
        },
        merge=[list(entry["experiments"]) for entry in data.get("merge") or []],
        same_as={
            entry["experiment"]: f"same library as {entry['library']}: {entry['reason']}"
            for entry in data.get("same_as") or []
        },
        exclude={
            experiment: entry["reason"]
            for entry in data.get("exclude") or []
            for experiment in entry["experiments"]
        },
    )


def run_structure(run: SraRun) -> tuple[str, str]:
    """(chemistry, '') for a 10x ATAC or sci-ATAC run, or ('', why not)."""
    if not run.public:
        return "", "run not public"
    if not run.spots or not run.reads:
        return "", NOT_LOADED
    lengths = run.lengths
    barcode = [n for n in lengths if n in BARCODES]
    genomic = [n for n in lengths if n >= MIN_GENOMIC]
    if len(barcode) == 1 and len(genomic) >= 2:
        return BARCODES[barcode[0]][0], ""
    shown = ",".join(map(str, lengths))
    short = [str(n) for n in lengths if MIN_INDEX <= n < MIN_GENOMIC]
    if short:
        return "", (
            f"barcode read of {','.join(short)} bases, not a chemistry the workflow reads "
            f"(reads of {shown} bases; plate-based or another index layout)"
        )
    return "", f"no barcode read in SRA: reads of {shown} bases (sci-ATAC or plate-based)"


def keep_main_chemistry(library: Library, structures: Sequence[tuple[str, str]]) -> str:
    """The chemistry of a library whose runs differ in structure: the readable 10x chemistry
    with the most spots. Runs of another structure, or with no readable barcode, are left
    out on their own; '' when no run has a readable chemistry."""
    spots: Counter[str] = Counter()
    for run, (chemistry, _) in zip(library.all_runs, structures, strict=True):
        if chemistry:
            spots[chemistry] += run.spots
    if not spots:
        return ""
    main = spots.most_common(1)[0][0]
    for run, (chemistry, why) in zip(library.all_runs, structures, strict=True):
        if chemistry != main:
            library.dropped[run.accession] = (
                f"{why or 'barcode read is ' + chemistry}; differs from the library's other "
                f"runs, which are kept ({main})"
            )
    return main


def ten_x(experiment: SraExperiment) -> bool:
    return any(run_structure(run)[0] for run in experiment.runs)


def names_species(species: Species, value: str) -> bool:
    genus, _, epithet = species.scientific_name.lower().partition(" ")
    pattern = rf"(?<![a-z])({genus}[ _]?{epithet}|{genus[0]}\.?[ _]?{epithet})(?![a-z])"
    return bool(re.search(pattern, value, re.I))


def mixed_pool(species: Species, experiment: SraExperiment) -> bool:
    """A sample of another taxon (or a pool of several) that names this species."""
    if species.has_taxon(experiment.taxon) and len(experiment.pool) <= 1:
        return False
    text = " ".join(
        (experiment.title, experiment.library_name, experiment.sample.title, experiment.organism)
    )
    return names_species(species, text) or species.scientific_name in experiment.pool


def looks_single_cell(experiment: SraExperiment) -> bool:
    titles = " ".join((experiment.title, experiment.library_name, experiment.sample.title))
    return bool(
        "SINGLE CELL" in experiment.source.upper()
        or any(len(run.reads) >= 3 or set(run.lengths) & set(BARCODES) for run in experiment.runs)
        or SINGLE_CELL.search(titles)
        or (experiment.strategy == "ATAC-seq" and SINGLE_CELL.search(experiment.study_title))
    )


def candidates(
    species: Species, found: Iterable[SraExperiment], listed: Collection[str] = ()
) -> list[SraExperiment]:
    """Experiments of the species (or pools naming it) that look single-cell or that the
    metadata sheet lists, with the experiments sharing their BioSample in the same study."""
    mine = [e for e in found if species.has_taxon(e.taxon) or mixed_pool(species, e)]
    chosen = {
        e.accession
        for e in mine
        if looks_single_cell(e) or e.accession in listed or listed_run(e, listed)
    }
    samples = {(e.study, e.sample.accession) for e in mine if e.accession in chosen}
    chosen |= {e.accession for e in mine if (e.study, e.sample.accession) in samples}
    return sorted((e for e in mine if e.accession in chosen), key=lambda e: e.accession)


def listed_run(experiment: SraExperiment, listed: Collection[str]) -> bool:
    return any(run.accession in listed for run in experiment.runs)


def tab_experiments(
    archive: Archive, listed: Sequence[str], known: dict[str, SraExperiment]
) -> list[SraExperiment]:
    """SRA experiments of the accessions a sheet tab lists that the search missed."""
    seen = set(known) | {run.accession for e in known.values() for run in e.runs}
    wanted = [a for a in listed if a not in seen and not is_gsa(a)]
    found: list[SraExperiment] = []
    for start in range(0, len(wanted), 50):
        term = " OR ".join(f"{a}[Accession]" for a in wanted[start : start + 50])
        found += sra_experiments(archive, sra_search(archive, term))
    return found


def discover(
    species: Species, archive: Archive, log: Callable[[str], None], extra: Path | None = None
) -> tuple[list[SraExperiment], dict[str, dict[str, str]]]:
    """Candidate experiments, and the tab rows of listed accessions SRA does not serve."""
    uids = sra_search(archive, SEARCH.format(organism=species.ncbi_organism))
    found = {e.accession: e for e in sra_experiments(archive, uids)}
    log(f"{species.folder}: {len(found)} SRA experiments from the search")
    tab = tab_rows(extra, species) if extra else {}
    for experiment in tab_experiments(archive, list(tab), found):
        found.setdefault(experiment.accession, experiment)
    studies = sorted({e.study for e in found.values() if species.has_taxon(e.taxon) and ten_x(e)})
    for start in range(0, len(studies), 50):
        batch = studies[start : start + 50]
        wanted_studies = set(batch)
        term = " OR ".join(f"{study}[Accession]" for study in batch)
        for experiment in sra_experiments(archive, sra_search(archive, term)):
            if experiment.study in wanted_studies:
                found.setdefault(experiment.accession, experiment)
    chosen = candidates(species, found.values(), set(tab))
    served = set(found) | {run.accession for e in found.values() for run in e.runs}
    absent = {a: row for a, row in tab.items() if a not in served}
    log(
        f"{species.folder}: {len(chosen)} candidate experiments in {len(studies)} 10x studies;"
        f" {len(tab)} tab accessions, {len(absent)} not in SRA"
    )
    return chosen, absent


def absent_rows(absent: dict[str, dict[str, str]]) -> list[dict[str, str]]:
    """runs-qc rows for accessions a sheet tab lists that SRA does not serve: GSA runs
    have no SRA record of their read structure, so the chemistry cannot be checked."""
    rows = []
    for accession, row in sorted(absent.items()):
        reason = (
            "GSA run (listed in the metadata sheet): no SRA record of the read structure"
            if is_gsa(accession)
            else "not in SRA (listed in the metadata sheet)"
        )
        rows.append(
            {
                **dict.fromkeys(QC_FIELDS, ""),
                "run": accession,
                "study": row.get("study_accession", ""),
                "in_sheet": "no",
                "reason_left_out": reason,
                "experiments": row.get("experiment_accession", ""),
                "biosample": row.get("biosample", ""),
                "organism": row.get("scientific_name", ""),
                "spots": row.get("spots", ""),
                "chemistry": "NA",
                "instruments": "NA",
                "titles": " | ".join(
                    t for t in (row.get("library_name"), row.get("sample_title")) if t
                )[:300],
            }
        )
    return rows


def lane_free(value: str) -> str:
    previous = None
    while previous != value:
        previous, value = value, LANE.sub("", value)
    return value.strip().lower()


def bam_duplicates(experiments: Sequence[SraExperiment]) -> dict[str, str]:
    """Experiment -> why it repeats a 10x experiment of the same study and BioSample: it
    has no barcode read and the same number of spots (within 1%). Spot counts, not the
    file type, decide: a study can also hold long-read BAMs of the same BioSample."""
    by_sample: dict[tuple[str, str], list[SraExperiment]] = defaultdict(list)
    for experiment in experiments:
        if experiment.sample.accession:
            by_sample[(experiment.study, experiment.sample.accession)].append(experiment)
    found = {}
    for group in by_sample.values():
        tenx = [e for e in group if ten_x(e)]
        for experiment in group:
            spots = sum(run.spots for run in experiment.runs)
            if ten_x(experiment) or not spots:
                continue
            for other in tenx:
                other_spots = sum(run.spots for run in other.runs)
                if abs(spots - other_spots) <= other_spots / 100:
                    form = "BAM" if any(run.bam for run in experiment.runs) else "reads"
                    found[experiment.accession] = (
                        f"same library as {other.accession}, submitted as {form} without the "
                        "barcode read"
                    )
                    break
    return found


def group(experiments: Sequence[SraExperiment], chosen: Decisions) -> list[Library]:
    """Libraries from experiments: hand merges first, then experiments of one study and
    BioSample whose library names and titles differ only by a lane suffix."""
    by_accession = {e.accession: e for e in experiments}
    duplicates = bam_duplicates(experiments)
    owner: dict[str, str] = {}
    for merged in chosen.merge:
        for accession in merged:
            owner[accession] = merged[0]
    keys: dict[tuple[str, ...], str] = {}
    for experiment in experiments:
        if experiment.accession in owner or experiment.accession in duplicates:
            continue
        if not experiment.sample.accession:
            continue
        key = (
            experiment.study,
            experiment.sample.accession,
            lane_free(experiment.library_name),
            lane_free(experiment.title),
            experiment.sample.title.lower(),
        )
        owner[experiment.accession] = keys.setdefault(key, experiment.accession)
    members: dict[str, list[SraExperiment]] = defaultdict(list)
    for experiment in experiments:
        members[owner.get(experiment.accession, experiment.accession)].append(experiment)
    libraries = []
    for lead, items in members.items():
        if lead in by_accession:
            items.sort(key=lambda e: (e.accession != lead, e.accession))
        libraries.append(Library(items))
    return sorted(libraries, key=lambda library: (library.lead.study, library.lead.accession))


def not_atac(experiment: SraExperiment) -> str:
    if experiment.source.upper().startswith("TRANSCRIPTOMIC") or experiment.strategy in (
        "RNA-Seq",
        "ssRNA-seq",
        "miRNA-Seq",
    ):
        return "not ATAC (RNA)"
    match = NOT_ATAC.search(f"{experiment.title} | {experiment.library_name}")
    if match:
        return f"not ATAC ({match.group(1)})"
    if experiment.strategy not in ATAC_STRATEGIES:
        return f"not ATAC (strategy {experiment.strategy or 'not stated'})"
    return ""


def classify_library(
    species: Species, library: Library, study: dict[str, str]
) -> classify.SampleClass:
    lead = library.lead
    sample = lead.sample
    if study:
        sample = dataclasses.replace(sample, attributes=sample.attributes | study)
    return classify.classify_sample(species, sample, lead.run_fields())


def sample_ids(libraries: Sequence[Library]) -> None:
    """`<study>_<tissue>[_<time>][_<mock|control>][_rep<N>]` from the titles, with the
    experiment appended where that repeats within the study."""
    bases = {}
    for library in libraries:
        lead = library.lead
        tissue = classify.tissue_label(library.sample.tissue if library.sample else "not stated")
        text = " ".join((lead.title, lead.sample.title, lead.library_name))
        parts = [lead.study, tissue]
        if point := TIME.search(text):
            parts.append(f"{point.group(1)}{point.group(2).lower()}")
        if control := CONTROL_WORD.search(text):
            parts.append(control.group(1).lower())
        if replicate := REPLICATE.search(text):
            parts.append(f"rep{replicate.group(1)}")
        bases[id(library)] = "_".join(parts)
    counts = Counter(bases.values())
    for library in libraries:
        base = re.sub(r"[^A-Za-z0-9_.-]+", "-", bases[id(library)])
        library.sample_id = (
            base if counts[bases[id(library)]] == 1 else f"{base}_{library.lead.accession}"
        )


def metadata(
    species: Species, experiments: Sequence[SraExperiment], chosen: Decisions
) -> list[Library]:
    libraries = group(experiments, chosen)
    duplicates = bam_duplicates(experiments)
    by_study: dict[str, list[Run]] = defaultdict(list)
    for experiment in experiments:
        if not mixed_pool(species, experiment):
            by_study[experiment.study].append(experiment.run_fields())
    titles = {study: classify.StudyTitles(species, runs) for study, runs in by_study.items()}
    for library in libraries:
        lead = library.lead
        decided = chosen.studies.get(lead.study, {})
        library.sample = classify_library(species, library, decided)
        if lead.study in titles and "treatment" not in decided:
            library.sample = titles[lead.study].record(library.sample, lead.run_fields())
        structures = [run_structure(run) for run in library.all_runs]
        chemistry = {c for c, _ in structures}
        library.chemistry = (
            chemistry.pop() if len(chemistry) == 1 else keep_main_chemistry(library, structures)
        )
        missing = [why for _, why in structures if why in ("run not public", NOT_LOADED)]
        missing += [] if library.all_runs else ["no runs in SRA"]
        value = library.sample
        study_titles = titles.get(lead.study)
        reasons = (
            missing[0] if missing else "",
            "mixed-species pool" if mixed_pool(species, lead) else "",
            not_atac(lead),
            chosen.same_as.get(lead.accession, "") or duplicates.get(lead.accession, ""),
            next(
                (
                    chosen.exclude[e.accession]
                    for e in library.experiments
                    if e.accession in chosen.exclude
                ),
                "",
            ),
            ""
            if library.chemistry
            else next((why for _, why in structures if why), "runs differ in read structure"),
        )
        library.genotype_class, library.genotype_note = classify.genotype_label(
            value,
            "",
            (
                study_titles.flag(lead.run_fields()),
                classify.transgene_flag(lead.run_fields(), study_titles.wild_type),
                classify.alias_flag(lead.run_fields(), study_titles.wild_type),
            )
            if study_titles
            else (),
        )
        library.reason = next((reason for reason in reasons if reason), "")
    sample_ids(libraries)
    return libraries


def probe_instruments(
    libraries: Sequence[Library], options: Options, log: Callable[[str], None]
) -> None:
    kept = [library for library in libraries if not library.reason]
    runs = {run.accession: run.spots for library in kept for run in library.runs}
    dump = options.dump or instruments.vdb_dump(instruments.find_vdb_dump(options.vdb_dump))
    found = instruments.measure(runs, options.cache / "instruments", dump, log=log)
    for library in kept:
        library.probes = {run.accession: found[run.accession] for run in library.runs}
        failed = [p for p in library.probes.values() if p.error]
        if failed:
            library.reason = f"instrument probe failed: {failed[0].run}: {failed[0].error}"
            continue
        library.reason = instruments.library_verdict(
            [library.probes[run.accession] for run in library.runs]
        )


class _LibrarySamples:
    """Samples lookup backed by the SRA packages already parsed for scATAC libraries."""

    def __init__(self, libraries: Sequence[Library], archive: adjudication.Samples) -> None:
        self._known = {
            lib.lead.sample.accession: lib.lead.sample
            for lib in libraries
            if lib.lead.sample.accession
        }
        self._archive = archive

    def samples(self, accessions: Iterable[str]) -> dict[str, Sample]:
        wanted = list(accessions)
        found = {a: self._known[a] for a in wanted if a in self._known}
        missing = [a for a in wanted if a and a not in found]
        if missing:
            found |= self._archive.samples(missing)
        return found


def build(
    species: Species,
    archive: Archive,
    out: Path,
    options: Options,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    started = time.monotonic()
    chosen = decisions(species)
    experiments, absent = discover(species, archive, log, options.extra_runs)
    libraries = metadata(species, experiments, chosen)
    options.timings["metadata_seconds"] = round(time.monotonic() - started, 1)

    reviewed: dict[str, Any] = {}
    if options.adjudicate:
        started = time.monotonic()
        only = adjudication.scope_runs(species, libraries, options.adjudicate.scope, log)
        reviewed = adjudication.apply(
            libraries,
            species,
            WORKFLOW,
            _LibrarySamples(libraries, archive),
            options.adjudicate,
            log,
            only=only,
        )
        sample_ids(libraries)
        options.timings["adjudication_seconds"] = round(time.monotonic() - started, 1)

    treatment_ontology.filter_candidates(
        libraries,
        exclude_unhelpful=options.exclude_unhelpful_treatment,
        exclude_other=options.exclude_unhelpful_treatment
        and bool(options.adjudicate and options.adjudicate.require_stated_metadata),
        exclude_weird=options.exclude_weird_treatment,
    )
    classify.filter_ecotypes(libraries, exclude=options.exclude_ecotypes)
    classify.filter_tissues(
        libraries,
        exclude_whole_plant=options.exclude_whole_plant,
        exclude_not_stated=options.exclude_unstated_tissue,
    )
    classify.filter_unnamed_mutants(libraries, exclude=options.exclude_unnamed_mutants)

    started = time.monotonic()
    if options.probe:
        probe_instruments(libraries, options, log)
    options.timings["probe_seconds"] = round(time.monotonic() - started, 1)

    rows, qc = sheet_rows(species, libraries)
    qc += absent_rows(absent)
    if rows:
        writers.write_sheet(out / f"{WORKFLOW}.tsv", WORKFLOW, rows, qc)
    else:
        log(f"{species.folder}: no library passes; the workflow rejects an empty sheet")
    writers.write_runs_qc(out / f"{WORKFLOW}.runs-qc.tsv", qc)
    reasons = Counter(re.sub(r" (as|of) \S+.*| \(.*|:.*", "", row["reason_left_out"]) for row in qc)
    return {
        "species": species.folder,
        "workflow": WORKFLOW,
        "candidate_experiments": len(experiments),
        "libraries": len(libraries),
        "in_sheet": len(rows),
        "runs_in_sheet": sum(len(row["sra_runs"].split(",")) for row in rows),
        "runs": len(qc),
        "chemistry": dict(Counter(row["chemistry"] for row in rows)),
        "studies": len({library.lead.study for library in libraries if not library.reason}),
        "reasons": dict(reasons.most_common()),
        "requests": archive.requests,
        "timings": options.timings,
        **({"adjudication": reviewed} if reviewed else {}),
    }


def sheet_rows(
    species: Species, libraries: Sequence[Library]
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    refs = species.references
    reviewed = any(lib.adjudication for lib in libraries)
    rows, qc = [], []
    for library in libraries:
        runs = ",".join(run.accession for run in library.runs)
        lead, value = library.lead, library.sample
        if not library.reason:
            rows.append(
                {
                    "sample_id": library.sample_id,
                    "species": species.folder,
                    "sra_runs": runs,
                    "chemistry": library.chemistry,
                    "cells_url": "-",
                    "reference_fasta": refs.fasta,
                    "reference_genes": refs.genes,
                    "organelle_contigs": refs.organelle_contigs,
                    "barcode_whitelist": next(
                        w for c, w in BARCODES.values() if c == library.chemistry
                    ),
                }
            )
        for run in library.all_runs or [SraRun(lead.accession, 0)]:
            probe = library.probes.get(run.accession)
            reason = (
                library.reason
                or library.dropped.get(run.accession, "")
                or ("" if library.all_runs else "no runs in SRA")
            )
            qc.append(
                {
                    "run": run.accession,
                    "study": lead.study,
                    "sample_id": library.sample_id,
                    "in_sheet": "no" if reason else "yes",
                    "reason_left_out": reason,
                    "experiments": ",".join(e.accession for e in library.experiments),
                    "sra_runs": runs,
                    "biosample": lead.sample.accession,
                    "organism": lead.organism,
                    "spots": str(run.spots),
                    "read_lengths": ",".join(map(str, run.lengths)),
                    "chemistry": library.chemistry or "NA",
                    "strategy": lead.strategy,
                    "source": lead.source,
                    "instruments": instruments.summary(probe) if probe else "NA",
                    "genotype_class": library.genotype_class,
                    "genotype_note": library.genotype_note,
                    "unnamed_mutant": classify.unnamed_mutant_label(library),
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
                    "titles": " | ".join(
                        dict.fromkeys(
                            t for t in (lead.title, lead.library_name, lead.sample.title) if t
                        )
                    )[:300],
                    "submitted_files": ",".join(run.files[:4])[:300],
                    **(
                        {
                            "adjudication": (
                                library.adjudication[0] if library.adjudication else ""
                            ),
                            "adjudication_reason": (
                                library.adjudication[1] if library.adjudication else ""
                            ),
                        }
                        if reviewed
                        else {}
                    ),
                }
            )
    return rows, qc
