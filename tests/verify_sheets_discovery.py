"""Checks of the NCBI search that finds the runs ENA's species search cannot return."""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import parse_qs

from helpers import rejects

from genesis_curation.sheets import atac, dap, rna, species
from genesis_curation.sheets.archives import Archive, unlisted_runs, with_samples
from genesis_curation.sheets.cli import note_not_at_ena

RICE = species.load("Oryza_sativa")

# run -> (ENA taxon, strategy, experiment title, study, study title, taxon at NCBI)
RUNS = {
    "SRR1": ("4530", "RNA-Seq", "leaf", "PRJNA1", "Rice leaves", "4530"),
    "SRR2": ("", "RNA-Seq", "root", "PRJNA2", "Rice roots", "39947"),
    "SRR3": ("", "ssRNA-seq", "stem", "PRJNA2", "Rice roots", "4530"),
    "SRR4": ("4577", "RNA-Seq", "maize", "PRJNA3", "Moved to maize", "4530"),
    "SRR5": ("", "ATAC-seq", "leaf", "PRJNA4", "Open chromatin", "4530"),
    "SRR6": ("", "OTHER", "NAC1 DAPSeqofNAC1", "PRJNA5", "NAC1", "4530"),
    "SRR7": ("", "OTHER", "NAC1 input", "PRJNA5", "NAC1", "4577"),
    "SRR8": ("4530", "OTHER", "SHR_rep1", "PRJNA6", "GRAS binding", "4530"),
    "SRR9": ("4530", "RNA-Seq", "SHR mutant", "PRJNA6", "GRAS binding", "4530"),
}
TERMS = {"rna seq": "RNA-Seq ssRNA-seq", "atac seq": "ATAC-seq", "DAP-seq": "OTHER RNA-Seq"}


def ena_rows(runs: list[str], fields: str) -> str:
    names = fields.split(",")
    lines = ["\t".join(names)]
    for run in runs:
        taxon, strategy, title, study, study_title, _ = RUNS[run]
        values = {
            "run_accession": run,
            "tax_id": taxon,
            "scientific_name": "Oryza sativa" if taxon == "4530" else "",
            "library_strategy": strategy,
            "experiment_title": title,
            "study_accession": study,
            "study_title": study_title,
            "sample_accession": f"SAMN{run[-1]}",
        }
        lines.append("\t".join(values.get(name, "") for name in names))
    return "\n".join(lines) + "\n"


def fetch(url: str, data: bytes | None) -> str:
    """ENA and NCBI as they answer: ENA's species search returns only runs with a taxon."""
    form = {k: v[0] for k, v in parse_qs((data or b"").decode()).items()}
    if "esearch" in url:
        taxon = form["term"].split("txid")[1].split("[")[0]
        wanted = next((v for k, v in TERMS.items() if k in form["term"]), "")
        found = [
            run
            for run, (_, strategy, _, study, _, at_ncbi) in RUNS.items()
            if at_ncbi == taxon and (strategy in wanted.split() or f"{study}[" in form["term"])
        ]
        ids = "".join(f"<Id>{run[-1]}</Id>" for run in found)
        return f"<eSearchResult><Count>{len(found)}</Count><IdList>{ids}</IdList></eSearchResult>"
    if "efetch" in url:
        return "acc\n" + "".join(f"SRR{uid}\n" for uid in form["id"].split(","))
    if "esummary" in url:
        name = f"Taxon {form['id']}"
        item = f'<Item Name="ScientificName">{name}</Item>'
        return f"<eSummaryResult><DocSum>{item}</DocSum></eSummaryResult>"
    if "filereport" in url:
        query = {k: v[0] for k, v in parse_qs(url.split("?")[1]).items()}
        study = query["accession"]
        return ena_rows([r for r, row in RUNS.items() if row[3] == study], query["fields"])
    if "includeAccessions" in form:
        return ena_rows(form["includeAccessions"].split(","), form["fields"])
    strategy = form["query"].split('library_strategy="')[-1].split('"')[0]
    known = [r for r, row in RUNS.items() if row[0] == "4530" and row[1] == strategy]
    return ena_rows(known if "library_strategy=" in form["query"] else [], form["fields"])


def with_archive(check: Callable[[Archive], None], ncbi_search: bool = True) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        check(Archive(Path(tmp), fetcher=fetch, sleep=lambda _: None, ncbi_search=ncbi_search))


def quiet(_: str) -> None:
    pass


def check_unlisted() -> None:
    def found(archive: Archive) -> None:
        runs = unlisted_runs(archive, RICE.taxa, rna.NCBI_TERM, ["SRR1"])
        rows = {r["run_accession"]: (r["tax_id"], r["scientific_name"]) for r in runs}
        # The taxon and its name are NCBI's; a run ENA files under maize is left alone.
        assert rows["SRR2"] == ("39947", "Taxon 39947"), rows
        assert rows["SRR3"] == ("4530", "Taxon 4530") and "SRR4" not in rows, rows
        assert not archive.not_at_ena, archive.not_at_ena

    with_archive(found)

    def silent(archive: Archive) -> None:
        assert unlisted_runs(archive, RICE.taxa, rna.NCBI_TERM, []) == []

    with_archive(silent, ncbi_search=False)

    def absent(url: str, data: bytes | None) -> str:
        form = {k: v[0] for k, v in parse_qs((data or b"").decode()).items()}
        if "includeAccessions" in form:
            form["includeAccessions"] = form["includeAccessions"].replace("SRR3", "SRR1")
            return ena_rows(form["includeAccessions"].split(","), form["fields"])
        return fetch(url, data)

    # A run NCBI has and ENA lacks is reported in build.json, not dropped in silence.
    with tempfile.TemporaryDirectory() as tmp:
        archive = Archive(Path(tmp), fetcher=absent, sleep=lambda _: None, ncbi_search=True)
        unlisted_runs(archive, [4530], rna.NCBI_TERM, ["SRR1"])
        summary: dict[str, Any] = {}
        note_not_at_ena(archive, summary)
        assert summary == {"not_at_ena": ["SRR3"]}, summary

    # ENA can leave the sample blank (JGI's sorghum libraries): NCBI's experiment names it.
    def package(url: str, data: bytes | None) -> str:
        if "esearch" in url:
            form = parse_qs((data or b"").decode())
            assert form["term"] == ["SRX1 OR SRX2"], form
            return "<eSearchResult><Count>1</Count><IdList><Id>7</Id></IdList></eSearchResult>"
        sample = (
            "<SAMPLE accession='SRS1'><IDENTIFIERS><EXTERNAL_ID namespace='BioSample'>SAMN7"
            "</EXTERNAL_ID></IDENTIFIERS></SAMPLE>"
        )
        experiment = f"<EXPERIMENT accession='SRX1'/>{sample}"
        return (
            "<EXPERIMENT_PACKAGE_SET><EXPERIMENT_PACKAGE>"
            f"{experiment}</EXPERIMENT_PACKAGE></EXPERIMENT_PACKAGE_SET>"
        )

    with tempfile.TemporaryDirectory() as tmp:
        archive = Archive(Path(tmp), fetcher=package, sleep=lambda _: None, ncbi_search=True)
        given = [("SRX1", ""), ("SRX2", ""), ("SRX3", "SAMN3")]
        blank = [{"experiment_accession": x, "sample_accession": s} for x, s in given]
        filled = [run["sample_accession"] for run in with_samples(archive, blank)]
        assert filled == ["SAMN7", "", "SAMN3"], filled

    with tempfile.TemporaryDirectory() as tmp:
        pages: list[str] = []

        def broken(url: str, data: bytes | None) -> str:
            pages.append(url)
            return "Service unavailable" if "efetch" in url else fetch(url, data)

        archive = Archive(Path(tmp), fetcher=broken, sleep=lambda _: None, ncbi_search=True)
        # An error page is asked again, then reported: runs are never missed in silence.
        rejects(lambda: unlisted_runs(archive, [4530], rna.NCBI_TERM, []), "run list")
        assert sum("efetch" in page for page in pages) == 2, pages
    print("PASS runs without a species at ENA are found through NCBI")


def check_builders() -> None:
    def rna_runs(archive: Archive) -> None:
        runs = {c.run["run_accession"] for c in rna.metadata(RICE, archive, quiet)}
        assert runs >= {"SRR1", "SRR2", "SRR3", "SRR9"} and "SRR4" not in runs, runs

    def atac_runs(archive: Archive) -> None:
        found, _ = atac.gather(RICE, archive, None, quiet)
        assert [(c.run["run_accession"], c.source) for c in found] == [("SRR5", "ncbi")]

    def dap_runs(archive: Archive) -> None:
        runs, studies = dap.discover(RICE, archive, quiet)
        by_run = {r["run_accession"]: r for r in runs}
        assert "PRJNA5" in studies and "PRJNA6" not in studies, studies
        # SRR7 is maize DNA in the same study: without a taxon at ENA it stays unstated.
        assert by_run["SRR6"]["tax_id"] == "4530" and by_run["SRR7"]["tax_id"] == "", by_run
        # A study only described as DAP-seq is shown with what to do, not dropped.
        assert dap.undecided_reason(by_run["SRR8"]) == dap.DESCRIBED_REASON
        assert dap.undecided_reason(by_run["SRR9"]) == "not DAP-seq (RNA-Seq)"
        days = {"experiment_title": "seed 10 DAP", "library_strategy": "OTHER"}
        assert dap.undecided_reason(days) == dap.DAYS_REASON

    for check in (atac_runs, dap_runs):
        with_archive(check)
    with tempfile.TemporaryDirectory() as tmp:
        # Sample records are read elsewhere; here every sample is one ENA has no text for.
        archive = Archive(Path(tmp), fetcher=fetch, sleep=lambda _: None, ncbi_search=True)
        with mock.patch.object(archive, "samples", return_value={}):
            rna_runs(archive)
    print("PASS every builder takes the runs NCBI adds")


def main() -> None:
    check_unlisted()
    check_builders()


if __name__ == "__main__":
    main()
