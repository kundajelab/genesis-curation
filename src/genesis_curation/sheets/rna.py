"""Build an rna-seq sample sheet for one species from ENA, with a reason for every run left out.

Reasons are checked in this order; the first that applies is recorded:
 1. not bulk short-read RNA-seq (library source, platform, small-RNA size selection);
 2. the sample's deepest run has under 1M reads;
 3. the run's titles or library selection name another assay (classify.ASSAYS);
 4. a curated exception (data/exceptions.yaml) other than a genotype;
 5. read files: paired run served as one file, no files, FASTQ under 1 MB (files.py);
    a study whose read 2 cannot be aligned is used from read 1 alone (data/read1_only.yaml);
 6. tissue: cell culture (protoplasts, callus or cultured cells);
 7. duplicate submission of another kept run (same first reads);
 8. strandedness: download failed, too few reads on genes, unclear, or not measured.
    Calls that full-data processing showed wrong are corrected first (data/strandedness.yaml).

Genotype labels runs and does not leave them out (classify.genotype_label, runs-qc
`genotype_class` and `genotype_note`): mutants, transgenics, other accessions and genotypes
nobody states are kept, and so are treated samples (issue #13). A reference sample whose
within-study title rules, titles (a transgene or mutant) or sample alias (a transgene,
promoter fusion or lower-case mutant allele) suggest a mutant is labelled
"uncertain (title suggests mutant)".
"""

from __future__ import annotations

import csv
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Collection
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

from . import adjudicate as adjudication
from . import classify, files, genotype_terms, treatment_ontology, writers
from .archives import Archive, Run, Sample, study_name, unlisted_runs
from .measure import duplicates, strand
from .species import DATA, Species

WORKFLOW = "rna-seq"
MIN_SAMPLE_READS = 1_000_000
# "ssRNA-seq" (strand-specific) is a newer strategy name for the same bulk libraries.
STRATEGIES = ("RNA-Seq", "ssRNA-seq")
NCBI_TERM = '"rna seq"[Strategy] OR "ssrna seq"[Strategy]'
REUSED = {
    "too_few_reads": "too few reads on genes",
    "unclear": "strandedness unclear",
}


@dataclass
class Options:
    cache: Path
    measure: bool = True
    strandedness_from: Path | None = None
    released: Path | None = None  # runs-qc of the last release (`--keep-ids-from`)
    references: Path | None = None
    star_index: Path | None = None
    tools: strand.Tools | None = None
    probe_duplicates: bool = True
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
    sample_id: str = ""
    sample: classify.SampleClass | None = None
    reads: files.ReadFiles = field(default_factory=files.ReadFiles)
    reason: str = ""
    call: strand.StrandCall | None = None
    adjudication: tuple[str, str] | None = None
    genotype_class: str = ""
    genotype_note: str = ""


TISSUE_LEFT_OUT = "tissue: cell culture (protoplasts, callus or cultured cells)"


def exceptions(species: Species) -> dict[str, str]:
    data = yaml.safe_load((DATA / "exceptions.yaml").read_text()) or {}
    entries = (data.get(WORKFLOW) or {}).get(species.folder) or []
    return {run: entry["reason"] for entry in entries for run in entry["runs"]}


def read1_only_studies(species: Species) -> set[str]:
    """Paired-end studies processed from read 1 alone, as their read 2 cannot be aligned
    (data/read1_only.yaml)."""
    data = yaml.safe_load((DATA / "read1_only.yaml").read_text()) or {}
    entries = (data.get(WORKFLOW) or {}).get(species.folder) or []
    for entry in entries:
        if not entry.get("why"):
            raise ValueError(f"read1_only.yaml: {entry.get('study')} has no evidence")
    return {entry["study"] for entry in entries}


def read1_only(reads: files.ReadFiles, study: str, studies: set[str]) -> files.ReadFiles:
    """A run's read files, without read 2 if its study is processed from read 1 alone."""
    if study in studies and not reads.reason and reads.read2 != "-":
        return replace(reads, read2="-")
    return reads


def strandedness_overrides(species: Species) -> dict[str, tuple[str, str]]:
    """Run -> (strandedness, forward fraction) measured on the full data
    (data/strandedness.yaml), for runs whose 20,000-read call was wrong."""
    data = yaml.safe_load((DATA / "strandedness.yaml").read_text()) or {}
    entries = (data.get(WORKFLOW) or {}).get(species.folder) or []
    out: dict[str, tuple[str, str]] = {}
    for entry in entries:
        value = entry["strandedness"]
        if value not in strand.CALLS:
            raise ValueError(f"strandedness.yaml: {value!r} for {entry['runs']}")
        fractions = entry["forward_fraction"]
        if len(fractions) != len(entry["runs"]):
            raise ValueError(f"strandedness.yaml: one forward_fraction per run of {entry['study']}")
        for run, fraction in zip(entry["runs"], fractions, strict=True):
            out[run] = (value, str(fraction))
    return out


def corrected(
    calls: dict[str, strand.StrandCall], overrides: dict[str, tuple[str, str]]
) -> dict[str, strand.StrandCall]:
    """The calls with full-data corrections applied (a run with no call gets one)."""
    out = dict(calls)
    for run, (value, fraction) in overrides.items():
        call = out.get(run) or strand.StrandCall(run=run, strandedness=value)
        out[run] = replace(call, strandedness=value, forward_fraction=fraction)
    return out


def reused_calls(path: Path) -> dict[str, strand.StrandCall]:
    """Strandedness measured earlier: a TSV with `run` and `strandedness` columns (and
    optionally reads_sampled, forward_fraction, gene_fraction), such as a runs-qc table. A
    failed download is not a call: the run is measured again."""
    calls = {}
    with path.open(newline="") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            value = REUSED.get(row.get("strandedness", ""), row.get("strandedness", ""))
            if not value or value == "NA" or value.startswith("download failed"):
                continue
            reads = row.get("reads_sampled", "")
            calls[row["run"]] = strand.StrandCall(
                run=row["run"],
                strandedness=value,
                reads_sampled=int(reads) if reads.isdigit() else 0,
                forward_fraction=row.get("forward_fraction") or "NA",
                gene_fraction=row.get("gene_fraction") or "NA",
            )
    return calls


def released_rows(path: Path | None) -> dict[str, dict[str, str]]:
    if path is None:
        return {}
    with path.open(newline="") as handle:
        return {row["run"]: row for row in csv.DictReader(handle, delimiter="\t")}


def unindexed_runs(
    species: Species, archive: Archive, found: list[Run], released: dict[str, dict[str, str]]
) -> list[Run]:
    """Released runs the taxon search misses because ENA lists them with no taxon: their
    submitter gave them new BioSamples that ENA has not mirrored yet (PRJNA1365057). They
    keep the released BioSample, whose record is known. A run ENA now files under another
    taxon or strategy, or no longer serves, is not restored."""
    missed = released.keys() - {run["run_accession"] for run in found}
    restored = []
    for run in archive.runs(missed) if missed else []:
        if run["tax_id"] or run["library_strategy"] != "RNA-Seq":
            continue
        row = released[run["run_accession"]]
        siblings = (r["scientific_name"] for r in found if r["sample_accession"] == row["sample"])
        name = row.get("organism") or next(siblings, "") or species.scientific_name
        restored.append(run | {"sample_accession": row["sample"], "scientific_name": name})
    return restored


def metadata(
    species: Species,
    archive: Archive,
    log: Callable[[str], None],
    released: dict[str, dict[str, str]] | None = None,
) -> list[Candidate]:
    """Every ENA RNA-Seq run of the species with its metadata reason ('' when kept so far)."""
    runs = archive.search_runs(species.tax_query, "RNA-Seq")
    log(f"{species.folder}: {len(runs)} ENA RNA-Seq runs")
    more = unlisted_runs(archive, species.taxa, NCBI_TERM, (r["run_accession"] for r in runs))
    if more := [run for run in more if run["library_strategy"] in STRATEGIES]:
        log(f"{species.folder}: {len(more)} more runs from NCBI's search")
        runs += more
    if restored := unindexed_runs(species, archive, runs, released or {}):
        log(f"{species.folder}: {len(restored)} released runs ENA lists with no taxon")
        runs += restored
    candidates = [Candidate(run, reason=classify.usable(run)) for run in runs]
    by_sample: dict[str, list[Candidate]] = defaultdict(list)
    for item in candidates:
        if not item.reason:
            by_sample[item.run["sample_accession"]].append(item)
    samples = archive.samples(by_sample)
    log(f"{species.folder}: attributes of {len(samples)} samples")
    by_study: dict[str, list[Run]] = defaultdict(list)
    for run in runs:
        by_study[run["study_accession"]].append(run)
    titles = {study: classify.StudyTitles(species, rows) for study, rows in by_study.items()}
    curated = exceptions(species)
    read1_studies = read1_only_studies(species)
    # A sample's own genotype field outweighs title words only where it tells the study's
    # samples apart (WT next to pgdh3-1); a study whose every sample says "WT" may be
    # stating the background of a transgenic line (PRJNA684618).
    stated = {
        accession: classify.stated_genotype(samples.get(accession) or Sample(accession))
        for accession in by_sample
    }
    mixed_studies = {
        item.run["study_accession"]
        for accession, items in by_sample.items()
        for item in items
        if stated[accession] and not classify.states_wild_type(stated[accession])
    }
    for accession, items in by_sample.items():
        depth = max(int(c.run["read_count"] or 0) for c in items)
        sample = samples.get(accession) or Sample(accession, missing=True)
        for item in items:
            run = item.run
            # Classify each run: one BioSample can hold both control and treated runs,
            # told apart only by their experiment titles (PRJNA990533).
            value = titles[run["study_accession"]].record(
                classify.classify_sample(species, sample, run), run
            )
            study = run["study_accession"] or accession
            item.sample = value
            item.sample_id = (
                f"{study}_{classify.tissue_label(value.tissue)}_{accession}_{run['run_accession']}"
            )
            item.reads = read1_only(files.resolve(run), study, read1_studies)
            exception = curated.get(run["run_accession"], "")
            study_titles = titles[run["study_accession"]]
            item.genotype_class, item.genotype_note = classify.genotype_label(
                value,
                exception,
                (
                    study_titles.flag(run),
                    classify.transgene_flag(
                        run,
                        study_titles.wild_type,
                        stated[accession] if run["study_accession"] in mixed_studies else "",
                    ),
                    classify.alias_flag(run, study_titles.wild_type),
                ),
            )
            item.reason = next(
                (
                    reason
                    for reason in (
                        "sample under 1M reads" if depth < MIN_SAMPLE_READS else "",
                        classify.assay_flag(run),
                        "not standard RNA-seq (subcellular fraction)"
                        if classify.nuclei_tissue_flag(sample, run)
                        else "",
                        "" if exception.startswith("genotype: ") else exception,
                        item.reads.reason,
                        # Protoplasts, callus and cultured cells are not plant tissue (policy
                        # 2026-11-19); checked last, since any other reason is more specific.
                        TISSUE_LEFT_OUT
                        if value.tissue == "cell culture" or classify.cell_culture_flag(run)
                        else "",
                    )
                    if reason
                ),
                "",
            )
    return candidates


def alias_pool(species: Species, candidates: list[Candidate]) -> set[str]:
    """Kept runs whose alias lacks the wild-type marker other aliases of their study carry."""
    return adjudication.alias_pool(species, candidates)


def unstated_pool(candidates: list[Candidate]) -> set[str]:
    """Kept runs whose archive metadata left genotype, tissue or treatment unresolved."""
    return adjudication.unstated_pool(candidates)


def measured_copies(
    kept: list[Candidate], uncompared: Collection[str], prefer: Collection[str]
) -> dict[str, str]:
    """run -> the run it duplicates, where an archive did not serve the first reads that settle
    it (`uncompared`): the read counts are equal, and so are the shares of the same first reads
    that fall on genes and on their strand. Two different libraries with one read count
    practically never agree in both. A `prefer` run (kept in a release) stays ahead of
    the others, and one run of a group stays."""
    by_run = {c.run["run_accession"]: c for c in kept}
    found = {}
    counts = {run: c.run["read_count"] for run, c in by_run.items()}
    for group in duplicates.candidate_groups(counts):
        alike: dict[tuple[str, str], list[str]] = defaultdict(list)
        for run in group:
            call = by_run[run].call
            if call and "NA" not in (call.forward_fraction, call.gene_fraction):
                alike[call.forward_fraction, call.gene_fraction].append(run)
        for runs in alike.values():
            first = next((run for run in runs if run in prefer), runs[0])
            for run in runs:
                if run != first and {run, first} & set(uncompared):
                    found[run] = first
    return found


def build(
    species: Species,
    archive: Archive,
    out: Path,
    options: Options,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    started = time.monotonic()
    released = released_rows(options.released)
    candidates = metadata(species, archive, log, released)
    kept = [c for c in candidates if c.sample and not c.reason]
    log(f"{species.folder}: {len(kept)} runs kept on metadata")
    uncompared: list[str] = []
    published = {run for run, row in released.items() if row["in_sheet"] == "yes"}
    if options.probe_duplicates:
        counts = {c.run["run_accession"]: c.run["read_count"] for c in kept}
        found = duplicates.find(
            counts,
            {c.run["run_accession"]: c.reads.read1 for c in kept},
            options.cache,
            offline=archive.offline,
            prefer=published,
        )
        if uncompared := duplicates.unread(counts, options.cache):
            log(
                f"{len(uncompared)} runs not compared for duplicates, no reads: "
                + ", ".join(uncompared)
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
    kept = [c for c in candidates if c.sample and not c.reason]
    calls = reused_calls(options.strandedness_from) if options.strandedness_from else {}
    unmeasured = {c.run["run_accession"]: c.reads.read1 for c in kept}
    overrides = strandedness_overrides(species)
    unmeasured = {
        run: url for run, url in unmeasured.items() if run not in calls and run not in overrides
    }
    if unmeasured and options.measure:
        if not (options.references and options.tools):
            raise ValueError("Measuring strandedness needs --references and the tool paths")
        refs = species.references
        index = options.star_index or options.references / refs.star_index
        calls |= strand.measure(
            unmeasured,
            options.cache / "strandedness" / species.folder,
            index,
            options.references / refs.annotation,
            options.tools,
            log=log,
        )
    options.timings["strandedness_seconds"] = round(time.monotonic() - started, 1)
    calls = corrected(calls, overrides)
    for item in kept:
        item.call = calls.get(item.run["run_accession"])
        value = item.call.strandedness if item.call else "strandedness not measured"
        if value not in strand.CALLS:
            item.reason = value

    copies = measured_copies([c for c in kept if not c.reason], uncompared, published)
    for item in kept:
        if first := copies.get(item.run["run_accession"]):
            item.reason = f"duplicate submission of {first} (same read count and measurements)"

    rows, qc = sheet_rows(species, candidates)
    writers.write_runs_qc(out / f"{WORKFLOW}.runs-qc.tsv", qc)
    writers.write_sheet(out / f"{WORKFLOW}.tsv", WORKFLOW, rows, qc)
    reasons = Counter(
        re.sub(r" of \S+", "", row["reason_left_out"].split(" (")[0].split(":")[0]) for row in qc
    )
    summary = {
        "species": species.folder,
        "workflow": WORKFLOW,
        "runs": len(qc),
        "in_sheet": len(rows),
        "paired": sum(row["read2_url"] != "-" for row in rows),
        "studies": len({row["sample_id"].split("_")[0] for row in rows}),
        "strandedness": dict(Counter(row["strandedness"] for row in rows)),
        "reasons": dict(reasons.most_common()),
        "reused_strandedness": len(calls) if options.strandedness_from else 0,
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
        "ena_requests": archive.requests,
        "timings": options.timings,
    }
    return summary


def sheet_rows(
    species: Species, candidates: list[Candidate]
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    refs = species.references
    rows, qc = [], []
    reviewed = any(c.adjudication for c in candidates)
    for item in candidates:
        run, value, call = item.run, item.sample, item.call
        if not item.reason:
            assert call is not None
            rows.append(
                {
                    "sample_id": item.sample_id,
                    "species": species.folder,
                    "read1_url": item.reads.read1,
                    "read2_url": item.reads.read2,
                    "strandedness": call.strandedness,
                    "reference_fasta": refs.fasta,
                    "reference_annotation": refs.annotation,
                    "organelle_contigs": refs.organelle_contigs,
                }
            )
        qc.append(
            {
                "run": run["run_accession"],
                "study": study_name(run),
                "sample_id": item.sample_id,
                "in_sheet": "no" if item.reason else "yes",
                "reason_left_out": item.reason,
                "sample": run["sample_accession"],
                "read_count": run["read_count"],
                "base_count": run.get("base_count", ""),
                "organism": run.get("scientific_name", ""),
                "ena_layout": run["library_layout"],
                "layout": item.reads.layout,
                "strandedness": call.strandedness if call else "NA",
                "reads_sampled": str(call.reads_sampled) if call else "NA",
                "forward_fraction": call.forward_fraction if call else "NA",
                "gene_fraction": call.gene_fraction if call else "NA",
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
