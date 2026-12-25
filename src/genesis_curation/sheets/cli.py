"""`genesis sheets`: gold sets and scoring of genesis-preprocessing sample sheets."""

from __future__ import annotations

import argparse
import csv
import datetime
import hashlib
import json
import os
import sys
import urllib.request
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from ..llm import providers
from . import (
    adjudicate,
    atac,
    audit,
    classify,
    dap,
    lowrep,
    merging,
    normalize,
    order,
    reference_check,
    relabel,
    rna,
    scatac,
    species,
    tss,
)
from . import score as scoring
from .archives import Archive
from .measure import atac as atac_checks
from .measure import readlength
from .measure.strand import Tools
from .tables import FIELDS, Sheet, load_runs_qc, load_sheet, read_tsv

# The repository's evals folder; installed copies (the web image) set GENESIS_SHEETS_EVALS.
EVALS = Path(
    os.environ.get("GENESIS_SHEETS_EVALS") or Path(__file__).resolve().parents[3] / "evals"
)


def gold_entries(manifest: Path, section: str = "gold") -> list[dict[str, Any]]:
    value = yaml.safe_load(manifest.read_text())
    return value.get(section, [])


def fetch(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    manifest = yaml.safe_load(args.manifest.read_text())
    base = manifest["base_url"].rstrip("/")
    fetched, kept = [], []
    for entry in manifest["gold"]:
        for kind in ("sheet", "runs_qc"):
            if kind not in entry:
                continue
            name, digest = entry[kind], entry[f"{kind}_sha256"]
            target = args.to / name
            if target.exists() and hashlib.sha256(target.read_bytes()).hexdigest() == digest:
                kept.append(name)
                continue
            with urllib.request.urlopen(f"{base}/{name}", timeout=120) as response:
                data = response.read()
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError(f"{name}: checksum differs from {args.manifest.name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            fetched.append(name)
    return {"directory": str(args.to), "fetched": fetched, "unchanged": len(kept)}, 0


def resolve_gold(args: argparse.Namespace) -> tuple[Path, Path | None]:
    if args.gold_sheet:
        return args.gold_sheet, args.gold_qc
    if args.gold_dir is None:
        raise ValueError("Give --gold-sheet, or --gold-dir with --species (see gold-fetch)")
    for entry in gold_entries(args.manifest):
        if entry["species"] == args.species and entry["workflow"] == args.workflow:
            return args.gold_dir / entry["sheet"], args.gold_dir / entry["runs_qc"]
    raise ValueError(f"No gold sheet for {args.species} {args.workflow} in {args.manifest}")


def run_score(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    gold_sheet, gold_qc = resolve_gold(args)
    result = scoring.score(
        args.workflow, gold_sheet, args.candidate_sheet, gold_qc, args.candidate_qc
    )
    result["species"] = args.species
    if args.traps.exists():
        candidate = load_sheet(args.candidate_sheet, args.workflow)
        qc = load_runs_qc(args.candidate_qc) if args.candidate_qc else {}
        traps = scoring.load_traps(args.traps)
        result["traps"] = scoring.check_traps(traps, args.workflow, args.species, candidate, qc)
    if args.history:
        append_history(args.history, args.label or args.candidate_sheet.name, result)
    return result, 0


def append_history(path: Path, label: str, result: dict[str, Any]) -> None:
    fields = result["fields"]
    accuracy = [item["accuracy"] for item in fields.values() if item["accuracy"] is not None]
    traps = result.get("traps") or {}
    row = [
        datetime.date.today().isoformat(),
        result["species"] or "-",
        result["workflow"],
        label,
        str(result["precision"]),
        str(result["recall"]),
        str(min(accuracy)) if accuracy else "-",
        f"{traps.get('passed', 0)}/{traps.get('checked', 0)}" if traps else "-",
    ]
    if "| Date |" not in (path.read_text() if path.exists() else ""):
        with path.open("a") as handle:
            handle.write(
                "| Date | Species | Workflow | Candidate | Precision | Recall | Min field accuracy "
                "| Traps |\n|---|---|---|---|---|---|---|---|\n"
            )
    with path.open("a") as handle:
        handle.write("| " + " | ".join(row) + " |\n")


BUILDERS = {
    "rna-seq": rna,
    "scatac-reads": scatac,
    "tss-seq": tss,
    "dap-seq": dap,
    "atac-seq": atac,
}
EXTRA_RUNS_ARGS = {
    "atac-seq": "atac_extra_runs",
    "tss-seq": "tss_extra_runs",
    "scatac-reads": "scatac_extra_runs",
}


def atac_options(args: argparse.Namespace, cache: Path) -> atac.Options:
    tools = None
    if not args.no_measure:
        try:
            # measure.atac maps up to 4 runs in parallel; divide the thread budget across them.
            tools = atac_checks.Tools.find(args.chromap, max(1, args.threads // 4))
        except ValueError:
            if not args.measure_from:  # without chromap, only runs not reused fail later
                raise
    return atac.Options(
        cache=cache,
        measure=not args.no_measure,
        measure_from=args.measure_from,
        extra_runs=args.extra_runs,
        references=args.references,
        chromap_index=args.chromap_index,
        tools=tools,
        pairs=args.pairs,
        adjudicate=adjudication_settings(args),
        exclude_unhelpful_treatment=getattr(args, "exclude_unhelpful_treatment", False),
        exclude_weird_treatment=getattr(args, "exclude_weird_treatment", False),
        exclude_ecotypes=getattr(args, "exclude_ecotypes", False),
        exclude_whole_plant=getattr(args, "exclude_whole_plant", False),
        exclude_unstated_tissue=getattr(args, "exclude_unstated_tissue", False),
        exclude_unnamed_mutants=getattr(args, "exclude_unnamed_mutants", False),
    )


def run_build(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    summary, code = build_sheets(args)
    released = getattr(args, "keep_ids_from", None)
    if released is not None and code == 0:
        summary["kept_released_ids"] = keep_released_ids(args.out, args.workflow, released)
        write_report(args.out, summary)
    return summary, code


def write_report(out: Path, summary: dict[str, Any]) -> None:
    (out / "build.json").write_text(json.dumps(summary, indent=2) + "\n")


def note_not_at_ena(archive: Archive, summary: dict[str, Any]) -> None:
    """Tell of runs only NCBI has: they are new or withheld at ENA, and a later build may
    take them."""
    if archive.not_at_ena:
        summary["not_at_ena"] = sorted(archive.not_at_ena)
        log(f"{len(archive.not_at_ena)} runs are at NCBI but not yet at ENA (see build.json)")


def keep_released_ids(out: Path, workflow: str, released: Path) -> int:
    """Give each kept run the sample_id it had in the `released` runs-qc table, in the built
    sheet (`sample_id`, and DAP-seq `control_sample`) and runs-qc. Returns the number of ids
    kept."""
    before = {
        row["run"]: row["sample_id"]
        for row in read_tsv(released)
        if row.get("in_sheet") == "yes" and row.get("sample_id")
    }
    qc_path = out / f"{workflow}.runs-qc.tsv"
    renamed = {
        row["sample_id"]: before[row["run"]]
        for row in read_tsv(qc_path)
        if row.get("in_sheet") == "yes"
        and row["run"] in before
        and row["sample_id"] != before[row["run"]]
    }
    if not renamed:
        return 0
    # A paired control used single-end is a `<id>_read1` row of the sheet.
    read1 = {f"{old}_read1": f"{new}_read1" for old, new in renamed.items()}
    for path, columns in (
        (out / f"{workflow}.tsv", ("sample_id", "control_sample")),
        (qc_path, ("sample_id",)),
    ):
        lines = path.read_text().splitlines(keepends=True)
        header = lines[0].rstrip("\n").split("\t")
        indexes = [header.index(name) for name in columns if name in header]
        for number, line in enumerate(lines[1:], 1):
            cells = line.rstrip("\n").split("\t")
            for index in indexes:
                if index < len(cells):
                    cells[index] = (renamed | read1).get(cells[index], cells[index])
            lines[number] = "\t".join(cells) + "\n"
        path.write_text("".join(lines))
    return len(renamed)


def build_sheets(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    chosen = species.load(args.species)
    cache = args.cache or args.out / "cache"
    archive = Archive(
        cache / "ena",
        offline=args.offline,
        ncbi_search=not getattr(args, "no_ncbi_search", False),
    )
    review = adjudication_settings(args)
    if args.workflow == "tss-seq":
        summary = tss.build(
            chosen, archive, args.out, tss.options(args, cache, adjudicate=review), log=log
        )
        note_not_at_ena(archive, summary)
        write_report(args.out, summary)
        return summary, 0
    if args.workflow == "scatac-reads":
        found = scatac.build(
            chosen,
            archive,
            args.out,
            scatac.Options(
                cache=cache,
                probe=not args.no_probe,
                vdb_dump=args.vdb_dump,
                extra_runs=args.extra_runs,
                adjudicate=review,
                exclude_unhelpful_treatment=getattr(args, "exclude_unhelpful_treatment", False),
                exclude_weird_treatment=getattr(args, "exclude_weird_treatment", False),
                exclude_ecotypes=getattr(args, "exclude_ecotypes", False),
                exclude_whole_plant=getattr(args, "exclude_whole_plant", False),
                exclude_unstated_tissue=getattr(args, "exclude_unstated_tissue", False),
                exclude_unnamed_mutants=getattr(args, "exclude_unnamed_mutants", False),
            ),
            log=log,
        )
        note_not_at_ena(archive, found)
        write_report(args.out, found)
        return found, 0
    if args.workflow == "dap-seq":
        options = dap.Options(
            cache, probe=not args.no_probe, skip_runs_in=args.skip_runs_in, adjudicate=review
        )
        summary = dap.build(chosen, archive, args.out, options, log=log)
        note_not_at_ena(archive, summary)
        write_report(args.out, summary)
        return summary, 0
    if args.workflow == "atac-seq":
        summary = atac.build(chosen, archive, args.out, atac_options(args, cache), log=log)
        note_not_at_ena(archive, summary)
        write_report(args.out, summary)
        return summary, 0
    tools = None
    if not args.no_measure:
        tools = Tools.find(args.star, args.featurecounts, args.gffread, args.threads)
    options = rna.Options(
        cache=cache,
        measure=not args.no_measure,
        strandedness_from=args.strandedness_from,
        released=getattr(args, "keep_ids_from", None),
        references=args.references,
        star_index=args.star_index,
        tools=tools,
        probe_duplicates=not args.no_probe,
        adjudicate=review,
        exclude_unhelpful_treatment=getattr(args, "exclude_unhelpful_treatment", False),
        exclude_weird_treatment=getattr(args, "exclude_weird_treatment", False),
        exclude_ecotypes=getattr(args, "exclude_ecotypes", False),
        exclude_whole_plant=getattr(args, "exclude_whole_plant", False),
        exclude_unstated_tissue=getattr(args, "exclude_unstated_tissue", False),
        exclude_unnamed_mutants=getattr(args, "exclude_unnamed_mutants", False),
    )
    summary = rna.build(chosen, archive, args.out, options, log=log)
    note_not_at_ena(archive, summary)
    write_report(args.out, summary)
    return summary, 0


def adjudication_settings(args: argparse.Namespace) -> adjudicate.Settings | None:
    runtime = getattr(args, "adjudicate", None)
    recorded = getattr(args, "adjudication_from", None)
    if runtime is None and recorded is None:
        return None
    if args.workflow not in adjudicate.CRITERIA:
        raise ValueError(f"--adjudicate does not support workflow {args.workflow!r}")
    return adjudicate.Settings(
        runtime,
        getattr(args, "adjudicate_provider", None),
        args.adjudicate_limit,
        getattr(args, "adjudicate_scope", "title"),
        adjudicate.recorded_decisions(recorded) if recorded else {},
        papers=not getattr(args, "no_papers", False),
        require_stated_metadata=not getattr(args, "allow_unstated_metadata", False),
    )


def build_namespace(**values: object) -> argparse.Namespace:
    """`build` arguments with their defaults, overridden by `values`."""
    defaults: dict[str, object] = {
        "cache": None,
        "strandedness_from": None,
        "measure_from": None,
        "no_measure": True,
        "no_probe": False,
        "adjudicate": None,
        "adjudicate_provider": None,
        "adjudicate_limit": 2000,
        "adjudicate_scope": "title",
        "adjudication_from": None,
        "no_papers": False,
        "allow_unstated_metadata": False,
        "exclude_unhelpful_treatment": False,
        "exclude_weird_treatment": False,
        "exclude_ecotypes": False,
        "exclude_whole_plant": False,
        "exclude_unstated_tissue": False,
        "exclude_unnamed_mutants": False,
        "keep_ids_from": None,
        "vdb_dump": None,
        "skip_runs_in": [],
        "offline": False,
        "no_ncbi_search": False,
        "references": None,
        "star_index": None,
        "star": None,
        "featurecounts": None,
        "gffread": None,
        "threads": 16,
        "extra_runs": None,
        "chromap": None,
        "chromap_index": None,
        "pairs": atac_checks.PAIRS,
    }
    return argparse.Namespace(**(defaults | values))


def run_campaign(
    args: argparse.Namespace, step: Callable[[int, str], None] | None = None
) -> tuple[dict[str, Any], int]:
    """Metadata-only builds of several workflows for one species, each scored against gold
    when the manifest has a gold set for it. Gold runs-qc tables, when given with
    --gold-dir, supply the read measurements a metadata-only build cannot make."""
    gold = (
        {
            entry["workflow"]: entry
            for entry in gold_entries(args.manifest)
            if entry["species"] == args.species
        }
        if args.gold_dir
        else {}
    )
    skip_runs_in = args.dap_skip_runs_in
    cache = args.cache or args.out / "cache"
    results: dict[str, Any] = {}
    failed = 0
    for number, workflow in enumerate(args.workflows):
        if step:
            step(number, workflow)
        out = args.out / workflow
        entry = gold.get(workflow) if args.gold_dir else None
        reuse = args.gold_dir / entry["runs_qc"] if entry else None
        build_args = build_namespace(
            workflow=workflow,
            species=args.species,
            out=out,
            cache=cache / workflow,
            offline=args.offline,
            no_ncbi_search=getattr(args, "no_ncbi_search", False),
            no_probe=args.no_probe,
            strandedness_from=reuse if workflow == "rna-seq" else None,
            measure_from=reuse if workflow in ("tss-seq", "atac-seq") else None,
            extra_runs=getattr(args, EXTRA_RUNS_ARGS.get(workflow, ""), None),
            skip_runs_in=skip_runs_in if workflow == "dap-seq" else [],
        )
        log(f"campaign: {args.species} {workflow}")
        try:
            summary, _ = run_build(build_args)
        except Exception as error:  # one workflow failing must not stop the others
            failed += 1
            results[workflow] = {"error": f"{type(error).__name__}: {error}"}
            log(f"campaign: {workflow} failed: {error}")
            continue
        item: dict[str, Any] = {
            "in_sheet": summary.get("in_sheet"),
            "runs": summary.get("runs"),
            "sheet": str(out / f"{workflow}.tsv") if (out / f"{workflow}.tsv").exists() else None,
        }
        if entry:
            score_args = argparse.Namespace(
                workflow=workflow,
                species=args.species,
                candidate_sheet=out / f"{workflow}.tsv",
                candidate_qc=out / f"{workflow}.runs-qc.tsv",
                gold_sheet=None,
                gold_qc=None,
                gold_dir=args.gold_dir,
                manifest=args.manifest,
                traps=args.traps,
                history=args.history,
                label=f"{args.label} ({workflow})" if args.label else None,
            )
            result, _ = run_score(score_args)
            (out / "score.json").write_text(json.dumps(result, indent=2) + "\n")
            traps = result.get("traps") or {}
            item |= {
                "precision": result["precision"],
                "recall": result["recall"],
                "traps": f"{traps.get('passed', 0)}/{traps.get('checked', 0)}",
            }
        results[workflow] = item
    report = {"species": args.species, "workflows": results}
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "campaign.json").write_text(json.dumps(report, indent=2) + "\n")
    return report, 1 if failed else 0


def tsv_header(path: Path) -> list[str]:
    """Column names from the first TSV row, parsed the same way `read_tsv` does."""
    with path.open(newline="") as handle:
        return next(csv.reader(handle, delimiter="\t"), [])


def run_long_reads(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    import shutil

    tools = {
        name: getattr(args, name.replace("-", "_")) or shutil.which(name)
        for name in ("sra-stat", "vdb-dump")
    }
    missing = [name for name, path in tools.items() if not path]
    if missing:
        raise ValueError(f"The read-length screen needs {', '.join(missing)} (sra-tools)")
    rows = [row for path in args.runs_qc for row in read_tsv(path)]
    study = {row["run"]: row.get("study", "") for row in rows}
    wanted = {row["run"] for row in rows if args.all_runs or row.get("in_sheet") == "yes"}
    found = readlength.screen_runs(
        wanted,
        args.cache,
        readlength.sra_stat(str(tools["sra-stat"])),
        readlength.read_lengths(str(tools["vdb-dump"])),
        workers=args.workers,
        log=lambda message: print(message, file=sys.stderr, flush=True),
    )
    results = [found[run] for run in sorted(wanted) if run in found]
    long = [
        {
            "run": r.run,
            "study": study.get(r.run, ""),
            "longest": r.longest,
            "reads_over_limit": r.reads_over_limit,
            "spots": r.spots,
        }
        for r in results
        if r.too_long
    ]
    errors = sorted(r.run for r in results if r.stored.startswith("error"))
    return {
        "runs": len(wanted),
        "stored_as_alignments": sum(r.stored == "alignments" for r in results),
        "limit": readlength.STAR_MAX_READ,
        "too_long": long,
        "errors": errors,
    }, 0


def run_normalize(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """Send the tissue texts of --runs-qc that nothing places (or, with --field treatment, the
    treatment texts no model answer decided), and that the cache lacks, to the model once;
    merge the answers into data/normalized/<field>.tsv."""
    if getattr(args, "field", "tissue") == "treatment":
        return _normalize_treatments(args)
    if getattr(args, "field", "tissue") == "genotype":
        return _normalize_genotypes(args)
    path = normalize.cache_path("tissue", args.cache_dir)
    existing = normalize.read_cache(path)
    known = {row["text"] for row in existing if row["species"] == args.species}
    rows = [row for table in args.runs_qc for row in read_tsv(table)]
    texts = [text for text in normalize.unresolved_tissues(rows) if text not in known]
    summary: dict[str, Any] = {
        "species": args.species,
        "unresolved_texts": len(texts),
        "cached_before": len(known),
        "batches": -(-len(texts) // normalize.BATCH),
        "cache": str(path),
    }
    if args.runtime is None or not texts:
        return summary, 0
    if len(texts) > args.limit:
        raise ValueError(f"{len(texts)} strings to classify is over --limit {args.limit}")
    providers_path = args.runtime / "config/providers.json"
    config = providers.select(
        providers_path, args.provider or providers.default_id(providers_path) or ""
    )
    answers, usage = normalize.classify(args.runtime, config, args.species, texts, log=log)
    normalize.write_cache(path, normalize.merge(existing, args.species, answers, config["model"]))
    summary |= {
        "classified": len(answers),
        "values": dict(Counter(value for value, _ in answers.values())),
        "model": config["model"],
        **usage,
    }
    return summary, 0


def _normalize_treatments(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    path = normalize.cache_path("treatment", args.cache_dir)
    existing = normalize.read_cache(path)
    known = {row["text"] for row in existing}
    rows = [row for table in args.runs_qc for row in read_tsv(table)]
    texts = [text for text in normalize.unresolved_treatments(rows) if text not in known]
    summary: dict[str, Any] = {
        "species": args.species,
        "field": "treatment",
        "unresolved_texts": len(texts),
        "cached_before": len(known),
        "batches": -(-len(texts) // normalize.BATCH),
        "cache": str(path),
    }
    if args.runtime is None or not texts:
        return summary, 0
    if len(texts) > args.limit:
        raise ValueError(f"{len(texts)} strings to classify is over --limit {args.limit}")
    providers_path = args.runtime / "config/providers.json"
    config = providers.select(
        providers_path, args.provider or providers.default_id(providers_path) or ""
    )
    answers, usage = normalize.classify_treatments(args.runtime, config, texts, log=log)
    merged = normalize.merge_treatments(existing, answers, config["model"])
    normalize.write_cache(path, merged, normalize.TREATMENT_COLUMNS)
    summary |= {
        "classified": len(answers),
        "kinds": dict(Counter(kind for kind, _ in answers.values())),
        "model": config["model"],
        **usage,
    }
    return summary, 0


def _normalize_genotypes(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    path = normalize.cache_path("genotype", args.cache_dir)
    existing = normalize.read_cache(path)
    known = {row["text"] for row in existing if row["species"] == args.species}
    rows = (row for table in args.runs_qc for row in read_tsv(table))
    texts = [t for t in normalize.unresolved_genotypes(args.species, rows) if t not in known]
    summary: dict[str, Any] = {
        "species": args.species,
        "field": "genotype",
        "unresolved_texts": len(texts),
        "cached_before": len(known),
        "batches": -(-len(texts) // normalize.BATCH),
        "cache": str(path),
    }
    if args.runtime is None or not texts:
        return summary, 0
    if len(texts) > args.limit:
        raise ValueError(f"{len(texts)} strings to classify is over --limit {args.limit}")
    providers_path = args.runtime / "config/providers.json"
    config = providers.select(
        providers_path, args.provider or providers.default_id(providers_path) or ""
    )
    answers, usage = normalize.classify_genotypes(
        args.runtime,
        config,
        args.species,
        texts,
        log=log,
        workers=args.workers,
        max_usd=args.max_usd,
    )
    merged = normalize.merge_genotypes(existing, args.species, answers, config["model"])
    normalize.write_cache(path, merged, normalize.GENOTYPE_COLUMNS)
    summary |= {
        "classified": len(answers),
        "kinds": dict(Counter(kind for kind, _, _ in answers.values())),
        "model": config["model"],
        **usage,
    }
    return summary, 0


def run_low_replicate(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    columns = tsv_header(args.sheet)
    allow_unstated = getattr(args, "allow_unstated_metadata", False)
    runs_qc = read_tsv(args.runs_qc)
    conflicts = (
        classify.biosample_conflicts(row for row in runs_qc if row.get("in_sheet") == "yes")
        if args.workflow in lowrep.BIOSAMPLE_WORKFLOWS
        else {}
    )
    kept, counts = lowrep.subset(
        args.workflow,
        read_tsv(args.sheet),
        runs_qc,
        args.limit,
        min_depth=getattr(args, "min_depth", None),
        collapse_treatment=getattr(args, "collapse_treatment", lowrep.DEFAULT_COLLAPSE),
        exclude_weird=getattr(args, "exclude_weird_treatment", True),
        exclude_ecotypes=getattr(args, "exclude_ecotypes", True),
        exclude_whole_plant=getattr(args, "exclude_whole_plant", True),
        exclude_unstated_tissue=not allow_unstated,
        exclude_unstated_genotype=not allow_unstated,
        exclude_unstated_treatment=not allow_unstated,
        exclude_unnamed_mutants=getattr(args, "exclude_unnamed_mutants", True),
    )
    if conflicts:
        preview = ", ".join(list(conflicts)[:10])
        more = f" (+{len(conflicts) - 10} more)" if len(conflicts) > 10 else ""
        log(
            f"low-replicate: {len(conflicts)} BioSamples have conflicting runs "
            f"({counts['excluded_conflicting_biosample_rows']} rows excluded): {preview}{more}"
        )
    lines = ["\t".join(columns)] + ["\t".join(row[name] for name in columns) for row in kept]
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(lines) + "\n")
    report: dict[str, Any] = {"sheet": str(args.out), **counts}
    controls = {row.get("control_sample", "-") for row in kept} - {"-", ""}
    if not kept or (args.workflow == "dap-seq" and not controls):
        report["unusable"] = "no rows" if not kept else "no library with its control"
        log(f"low-replicate: {report['unusable']}: release no subset, and withdraw an older one")
    if conflicts:
        report["conflicting_biosample_details"] = conflicts
    return report, 0


def run_merge_groups(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    columns = [name for name in tsv_header(args.sheet) if name != merging.COLUMN]
    rows, counts = merging.with_groups(args.workflow, read_tsv(args.sheet), read_tsv(args.runs_qc))
    columns.append(merging.COLUMN)
    lines = ["\t".join(columns)] + ["\t".join(row[name] for name in columns) for row in rows]
    out = args.out or args.sheet
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n")
    return {"sheet": str(out), **counts}, 0


def run_relabel(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    rows, report = relabel.relabel(read_tsv(args.released), read_tsv(args.rebuilt))
    columns = tsv_header(args.released)
    audit.write(args.out, columns, ([row[c] for c in columns] for row in rows))
    return {"runs_qc": str(args.out), **report}, 0


def run_audit(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    findings, counts = audit.audit(args.folder)
    if args.out:
        audit.write(args.out, audit.Finding._fields, findings)
    if args.counts:
        header = list(counts[0]) if counts else []
        audit.write(args.counts, header, (row.values() for row in counts))
    checks = Counter(finding.check for finding in findings)
    report: dict[str, Any] = {"tables": len(counts), "findings": dict(checks.most_common())}
    if not args.out:
        report["details"] = [finding._asdict() for finding in findings]
    return report, 0


def run_check_reference(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    report = reference_check.check(args.fasta, args.gff, tuple(args.organelles))
    return report, 1 if report["problems"] else 0


def run_order(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    header = tsv_header(args.sheet)
    rows = read_tsv(args.sheet)
    qc = read_tsv(args.runs_qc)
    sorted_rows = order.ordered(args.workflow, rows, qc)
    out = args.out or args.sheet
    lines = ["\t".join(header)] + ["\t".join(row[name] for name in header) for row in sorted_rows]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n")
    by_run = {row["run"]: row for row in qc}
    tiers = Counter(
        order.tier(args.workflow, row, [by_run[r] for r in Sheet.row_runs(row) if r in by_run])
        for row in sorted_rows
    )
    return {"sheet": str(out), "tiers": {str(k): tiers[k] for k in sorted(tiers)}}, 0


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def configure(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="operation", required=True)
    gold = commands.add_parser("gold-fetch", help="Download the gold sheets listed in a manifest")
    gold.add_argument(
        "--manifest", type=Path, default=EVALS / "gold.yaml", help="Default: evals/gold.yaml"
    )
    gold.add_argument("--to", type=Path, required=True, help="Directory to download into")
    gold.set_defaults(curation_handler=fetch)

    build = commands.add_parser(
        "build", help="Build a sample sheet and runs-qc table for one species from ENA/SRA"
    )
    build.add_argument("--workflow", required=True, choices=sorted(BUILDERS))
    build.add_argument("--species", required=True, help="Folder name, e.g. Sorghum_bicolor")
    build.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Output folder for the sheet, runs-qc and build.json",
    )
    build.add_argument("--cache", type=Path, help="ENA and measurement cache (default OUT/cache)")
    build.add_argument(
        "--strandedness-from", type=Path, help="Reuse calls from a TSV with run, strandedness"
    )
    build.add_argument(
        "--measure-from",
        type=Path,
        help="tss-seq, atac-seq: reuse read measurements from a runs-qc TSV",
    )
    build.add_argument(
        "--no-measure", action="store_true", help="Leave runs without a call out, unmeasured"
    )
    build.add_argument(
        "--no-probe",
        action="store_true",
        help="Skip read probes (rna-seq duplicate reads; scatac-reads instruments; "
        "dap-seq read lengths)",
    )
    build.add_argument("--vdb-dump", help="vdb-dump executable (default: on PATH)")
    build.add_argument(
        "--skip-runs-in",
        type=Path,
        action="append",
        default=[],
        help="dap-seq: a sheet whose studies are left out (every run of a study with a run "
        "in it: 'in repository sheet NAME'); repeatable",
    )
    build.add_argument("--offline", action="store_true", help="Use only cached ENA responses")
    build.add_argument(
        "--no-ncbi-search",
        action="store_true",
        help="Search ENA only, which misses every run ENA serves without a species (needed with"
        " --offline and a cache made before the NCBI search existed)",
    )
    build.add_argument("--references", type=Path, help="Folder with the species' references")
    build.add_argument("--star-index", type=Path, help="Default: REFERENCES/<fasta>.<gff>.star")
    build.add_argument("--star", help="STAR executable (default: on PATH)")
    build.add_argument("--featurecounts", help="featureCounts executable (default: on PATH)")
    build.add_argument("--gffread", help="gffread executable (default: on PATH)")
    build.add_argument("--threads", type=int, default=16, help="Threads for read measurements")
    review = build.add_argument_group("metadata review (all workflows)")
    review.add_argument(
        "--adjudicate",
        type=Path,
        metavar="RUNTIME",
        help="Ask the runtime's model provider to decide runs that rest on free-text metadata",
    )
    review.add_argument("--adjudicate-provider", help="Provider ID (default: the runtime's)")
    review.add_argument(
        "--adjudicate-limit",
        type=int,
        default=2000,
        help="Refuse to start if more runs than this would be sent (default 2000)",
    )
    review.add_argument(
        "--adjudicate-scope",
        choices=("title", "alias", "unstated", "tissue"),
        default="title",
        help="title: every kept run and every run the title rule left out; alias: only kept "
        "runs whose sample alias lacks the wild-type marker other aliases of the study carry; "
        "unstated: only kept runs whose archive metadata left genotype, tissue or treatment "
        "unresolved; tissue: only kept runs whose tissue is unresolved or that are unnamed "
        "mutants",
    )
    review.add_argument(
        "--adjudication-from",
        type=Path,
        metavar="RUNS_QC",
        help="Reuse the decisions a reviewed build recorded in its runs-qc TSV; other runs go "
        "to the model only with --adjudicate",
    )
    review.add_argument(
        "--no-papers",
        action="store_true",
        help="Disable originating-paper lookup for runs left unresolved by archive metadata",
    )
    review.add_argument(
        "--allow-unstated-metadata",
        action="store_true",
        help="Keep reviewed runs even when genotype, tissue or treatment remains unresolved",
    )
    build.add_argument(
        "--exclude-unhelpful-treatment",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Exclude unhelpful treatment buckets (inducible_chemical, selection_marker, "
        "circadian_photoperiod, and post-adjudication other; default: keep in full sheets)",
    )
    build.add_argument(
        "--exclude-weird-treatment",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Exclude niche/unusual treatments such as microgravity_spaceflight "
        "(default: keep in full sheets; excluded by default in low-replicate)",
    )
    build.add_argument(
        "--exclude-ecotypes",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Exclude non-reference ecotypes, accessions, and cultivars "
        "('other accession / cultivar'; default: keep in full sheets; excluded by default in "
        "low-replicate)",
    )
    build.add_argument(
        "--exclude-whole-plant",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Exclude samples with 'whole plant' tissue (default: keep in full sheets; excluded "
        "by default in low-replicate)",
    )
    build.add_argument(
        "--exclude-unstated-tissue",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Exclude samples whose tissue is 'not stated' (default: keep in full sheets; "
        "excluded by default in low-replicate)",
    )
    build.add_argument(
        "--exclude-unnamed-mutants",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Exclude 'mutant / transgenic' samples with no identifiable gene, allele, or "
        "construct name (default: keep in full sheets; excluded by default in low-replicate)",
    )
    build.add_argument(
        "--extra-runs",
        type=Path,
        help="atac-seq, tss-seq, scatac-seq: more candidate runs, from a metadata-sheet tab "
        "export (TSV with species and run_accessions, sra_runs or experiment_accession)",
    )
    atac_group = build.add_argument_group("atac-seq")
    atac_group.add_argument("--chromap", help="chromap executable (default: on PATH)")
    atac_group.add_argument("--chromap-index", type=Path, help="Default: built into the cache")
    atac_group.add_argument(
        "--pairs", type=int, default=atac_checks.PAIRS, help="Read pairs sampled per run"
    )
    build.add_argument(
        "--keep-ids-from",
        type=Path,
        metavar="RUNS_QC",
        help="A released runs-qc table: runs kept in both keep their released sample_id, even "
        "when a better tissue label would change it (processed results are named by it)",
    )
    build.set_defaults(curation_handler=run_build)

    campaign = commands.add_parser(
        "campaign",
        help="Metadata-only builds of several workflows for one species, scored against gold",
    )
    campaign.add_argument("--species", required=True, help="Folder name, e.g. Sorghum_bicolor")
    campaign.add_argument(
        "--out", type=Path, required=True, help="Output folder; one subfolder per workflow"
    )
    campaign.add_argument(
        "--workflows",
        nargs="+",
        choices=sorted(BUILDERS),
        default=sorted(BUILDERS),
        help="Default: all",
    )
    campaign.add_argument(
        "--gold-dir",
        type=Path,
        help="Directory filled by gold-fetch: scores each workflow that has gold, and reuses "
        "its read measurements",
    )
    campaign.add_argument("--cache", type=Path, help="Default: OUT/cache")
    campaign.add_argument("--offline", action="store_true", help="Use only cached responses")
    campaign.add_argument(
        "--no-ncbi-search", action="store_true", help="Search ENA only (see build)"
    )
    campaign.add_argument("--no-probe", action="store_true", help="Skip read probes")
    for workflow, attr in EXTRA_RUNS_ARGS.items():
        campaign.add_argument(
            f"--{attr.replace('_', '-')}",
            type=Path,
            help=f"{workflow}: more candidate runs (TSV, see build --extra-runs)",
        )
    campaign.add_argument(
        "--dap-skip-runs-in",
        type=Path,
        action="append",
        default=[],
        help="dap-seq: leave out studies in this sheet; repeatable",
    )
    campaign.add_argument(
        "--manifest", type=Path, default=EVALS / "gold.yaml", help="Default: evals/gold.yaml"
    )
    campaign.add_argument(
        "--traps", type=Path, default=EVALS / "traps.yaml", help="Default: evals/traps.yaml"
    )
    campaign.add_argument("--history", type=Path, help="Markdown table to append rows to")
    campaign.add_argument("--label", help="Candidate name for the history rows")
    campaign.set_defaults(curation_handler=run_campaign)

    low = commands.add_parser(
        "low-replicate",
        help="Subset of a sheet with at most N samples per tissue x genotype x treatment",
    )
    low.add_argument("--workflow", required=True, choices=sorted(BUILDERS))
    low.add_argument("--sheet", type=Path, required=True, help="The curated sheet (TSV)")
    low.add_argument("--runs-qc", type=Path, required=True, help="Its runs-qc table (TSV)")
    low.add_argument("--out", type=Path, required=True, help="The subset sheet to write")
    low.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Samples per group (default: 1 for rna-seq, 3 for other workflows)",
    )
    low.add_argument(
        "--min-depth",
        type=float,
        help="Minimum naive genome depth (bases / genome_size) for preferred single-run samples "
        "(defaults to per-modality floor in lowrep.MIN_GENOME_DEPTH)",
    )
    low.add_argument(
        "--collapse-treatment",
        choices=lowrep.COLLAPSE_MODES,
        default=lowrep.DEFAULT_COLLAPSE,
        help="Collapse doses and timepoints per canonical treatment (default: dose-timepoint), "
        "selecting paper-reported peak_effect first, then closest to the stimulus peak window; "
        "pass timepoint or none to keep doses and/or timepoints separate",
    )
    low.add_argument(
        "--exclude-weird-treatment",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Exclude niche/unusual treatments such as microgravity_spaceflight (default: exclude; "
        "pass --no-exclude-weird-treatment to keep them)",
    )
    low.add_argument(
        "--exclude-ecotypes",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Exclude non-reference ecotypes, accessions, and cultivars "
        "('other accession / cultivar'; default: exclude; pass --no-exclude-ecotypes to keep them)",
    )
    low.add_argument(
        "--exclude-whole-plant",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Exclude samples with 'whole plant' tissue (default: exclude; pass "
        "--no-exclude-whole-plant to keep them)",
    )
    low.add_argument(
        "--exclude-unnamed-mutants",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Exclude 'mutant / transgenic' samples with no identifiable gene, allele, or "
        "construct name (default: exclude; pass --no-exclude-unnamed-mutants to keep them)",
    )
    low.add_argument(
        "--allow-unstated-metadata",
        action="store_true",
        help="Keep rows whose genotype, tissue, or treatment is unresolved ('not stated', "
        "'uncertain', or 'wild type, accession not stated')",
    )
    low.set_defaults(curation_handler=run_low_replicate)

    merge = commands.add_parser(
        "merge-groups",
        help="Add the merge_group column: the rows to merge before calling peaks or counting",
    )
    merge.add_argument("--workflow", required=True, choices=sorted(BUILDERS))
    merge.add_argument("--sheet", type=Path, required=True, help="The curated sheet (TSV)")
    merge.add_argument("--runs-qc", type=Path, required=True, help="Its runs-qc table (TSV)")
    merge.add_argument("--out", type=Path, help="Default: rewrite --sheet in place")
    merge.set_defaults(curation_handler=run_merge_groups)

    reorder = commands.add_parser(
        "order", help="Rewrite a sheet in build order: reliable, good-quality samples first"
    )
    reorder.add_argument("--workflow", required=True, choices=sorted(BUILDERS))
    reorder.add_argument("--sheet", type=Path, required=True, help="The sheet (TSV)")
    reorder.add_argument("--runs-qc", type=Path, required=True, help="Its runs-qc table (TSV)")
    reorder.add_argument("--out", type=Path, help="Default: rewrite --sheet in place")
    reorder.set_defaults(curation_handler=run_order)

    labels = commands.add_parser(
        "relabel",
        help="A released runs-qc table with the labels of a rebuild: rows, ids and measurements "
        "stay, and no label is replaced by a vaguer one",
    )
    labels.add_argument("--released", type=Path, required=True, help="Released runs-qc (TSV)")
    labels.add_argument("--rebuilt", type=Path, required=True, help="Rebuilt runs-qc (TSV)")
    labels.add_argument("--out", type=Path, required=True, help="The runs-qc table to write")
    labels.set_defaults(curation_handler=run_relabel)

    check = commands.add_parser(
        "audit",
        help="Studies and subsets to look at in a folder of curated tables "
        "(<Species>/<workflow>-curated*.tsv), and the row counts of every sheet",
    )
    check.add_argument("folder", type=Path)
    check.add_argument("--out", type=Path, help="Write the findings here (TSV)")
    check.add_argument("--counts", type=Path, help="Write the row counts here (TSV)")
    check.set_defaults(curation_handler=run_audit)

    genome = commands.add_parser(
        "check-reference",
        help="Problems of a genome and its annotation that lose reads: exons or sequences "
        "missing, gene models of another assembly, every allele of a chromosome present",
    )
    genome.add_argument("--fasta", type=Path, required=True)
    genome.add_argument("--gff", type=Path, required=True, help="GFF3")
    genome.add_argument(
        "--organelles", nargs="*", default=["Mt", "Pt"], help="Sequences whose RNA is edited"
    )
    genome.set_defaults(curation_handler=run_check_reference)

    norm = commands.add_parser(
        "normalize",
        help="Classify the tissue texts no ontology term places, or the treatment texts, once, "
        "with the model; answers are cached in data/normalized/ so builds make no model calls",
    )
    norm.add_argument(
        "--field",
        choices=normalize.FIELDS,
        default="tissue",
        help="tissue (default): class and Plant Ontology term; treatment: kind and stimuli; "
        "genotype: kind, accession and genes the text names",
    )
    norm.add_argument("--species", required=True, help="Species folder name, e.g. Zea_mays")
    norm.add_argument(
        "--runs-qc", type=Path, nargs="+", required=True, help="Built runs-qc tables (TSV)"
    )
    norm.add_argument(
        "--runtime", type=Path, help="Runtime with the model provider; without it, only count"
    )
    norm.add_argument("--provider", help="Provider ID (default: the runtime's default)")
    norm.add_argument(
        "--limit", type=int, default=20000, help="Refuse to send more strings than this"
    )
    norm.add_argument(
        "--workers", type=int, default=1, help="Batches sent at once (--field genotype)"
    )
    norm.add_argument(
        "--max-usd",
        type=float,
        help="Send no further batch once this much is spent, at the provider's configured prices "
        "(--field genotype)",
    )
    norm.add_argument(
        "--cache-dir", type=Path, help="Default: the package's sheets/data/normalized"
    )
    norm.set_defaults(curation_handler=run_normalize)

    long_reads = commands.add_parser(
        "long-reads",
        help="Find runs with reads longer than STAR's 650-base limit; list them, with the "
        "evidence, in data/exceptions.yaml",
    )
    long_reads.add_argument(
        "--runs-qc", type=Path, nargs="+", required=True, help="Built runs-qc tables (TSV)"
    )
    long_reads.add_argument(
        "--cache", type=Path, required=True, help="Per-run results (TSV), kept between screens"
    )
    long_reads.add_argument("--workers", type=int, default=8, help="Runs screened at once")
    long_reads.add_argument(
        "--all-runs", action="store_true", help="Screen every run, not only those in the sheet"
    )
    long_reads.add_argument("--sra-stat", help="sra-stat path (default: on PATH)")
    long_reads.add_argument("--vdb-dump", help="vdb-dump path (default: on PATH)")
    long_reads.set_defaults(curation_handler=run_long_reads)

    run = commands.add_parser("score", help="Score a candidate sheet against gold and traps")
    run.add_argument("--workflow", required=True, choices=sorted(FIELDS))
    run.add_argument("--species", default="", help="Species folder name, e.g. Sorghum_bicolor")
    run.add_argument("--candidate-sheet", type=Path, required=True, help="The built sheet (TSV)")
    run.add_argument("--candidate-qc", type=Path, help="The built runs-qc table (TSV)")
    run.add_argument("--gold-sheet", type=Path, help="Overrides the manifest lookup")
    run.add_argument("--gold-qc", type=Path, help="Overrides the manifest lookup")
    run.add_argument("--gold-dir", type=Path, help="Directory filled by gold-fetch")
    run.add_argument(
        "--manifest", type=Path, default=EVALS / "gold.yaml", help="Default: evals/gold.yaml"
    )
    run.add_argument(
        "--traps", type=Path, default=EVALS / "traps.yaml", help="Default: evals/traps.yaml"
    )
    run.add_argument("--history", type=Path, help="Markdown table to append a summary row to")
    run.add_argument("--label", help="Candidate name for the history row")
    run.set_defaults(curation_handler=run_score)
