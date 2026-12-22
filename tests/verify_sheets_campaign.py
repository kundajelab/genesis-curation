"""Sheet campaign: reused gold measurements per workflow, scoring only with gold, failures
recorded without stopping the other workflows; species with several taxa."""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path
from typing import Any
from unittest import mock

from genesis_curation.sheets import cli
from genesis_curation.sheets.species import load


def check_taxa() -> None:
    sorghum, rice = load("Sorghum_bicolor"), load("Oryza_sativa")
    assert sorghum.tax_query == "tax_eq(4558)", sorghum.tax_query
    # Indica, aus and the crosses are rice too (2026-12-22); Oryza rufipogon (4529) is not.
    assert rice.tax_query.startswith("(tax_eq(4530) OR tax_eq(39947) OR tax_eq(39946) OR ")
    assert all(rice.has_taxon(t) for t in ("39947", "39946", "1736659", "1050722"))
    assert not rice.has_taxon("4529")
    assert load("Zea_mays").has_taxon("4579") and load("Solanum_lycopersicum").has_taxon("195583")
    assert rice.ncbi_organism.startswith("(txid4530[Organism:noexp] OR ")


def check_atac_threads() -> None:
    seen: list[tuple[str | None, int]] = []

    def fake_find(chromap: str | None = None, threads: int = 2) -> cli.atac_checks.Tools:
        seen.append((chromap, threads))
        return cli.atac_checks.Tools(chromap or "chromap", threads)

    with mock.patch.object(cli.atac_checks.Tools, "find", fake_find):
        for total, expected in ((16, 4), (8, 2), (2, 1)):
            args = cli.build_namespace(no_measure=False, chromap="/bin/chromap", threads=total)
            options = cli.atac_options(args, Path("/tmp/cache"))
            assert options.tools is not None and options.tools.threads == expected, (total, options)
    assert seen == [("/bin/chromap", 4), ("/bin/chromap", 2), ("/bin/chromap", 1)], seen


def check_tsv_headers() -> None:
    qc_text = (
        "run\tstudy\tsample\tsample_id\tin_sheet\tread_count\ttissue\tgenotype\t"
        "genotype_class\tgenotype_text\tgenotype_note\ttreatment\ttreatment_text\n"
        "SRR1\tS1\tSAMN1\tS1_SRR1\tyes\t1000000\tleaf\treference (Col-0)\t"
        "reference\tCol-0\t\tcontrol / untreated\tmock\n"
    )
    variants = (
        b"sample_id\tread1_url\r\nS1_SRR1\tx/SRR1.fastq.gz\r\n",
        b"sample_id\tread1_url\rS1_SRR1\tx/SRR1.fastq.gz\r",
        b'"sample_id"\t"read1_url"\r\nS1_SRR1\tx/SRR1.fastq.gz\r\n',
    )
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        qc = root / "runs-qc.tsv"
        qc.write_text(qc_text)
        for index, payload in enumerate(variants):
            sheet = root / f"sheet_{index}.tsv"
            sheet.write_bytes(payload)
            low_out = root / f"low_{index}" / "subset.tsv"
            _, status = cli.run_low_replicate(
                argparse.Namespace(
                    workflow="rna-seq", sheet=sheet, runs_qc=qc, out=low_out, limit=3
                )
            )
            assert status == 0
            assert low_out.read_text() == "sample_id\tread1_url\nS1_SRR1\tx/SRR1.fastq.gz\n"
            ord_out = root / f"ord_{index}" / "ordered.tsv"
            _, status = cli.run_order(
                argparse.Namespace(workflow="rna-seq", sheet=sheet, runs_qc=qc, out=ord_out)
            )
            assert status == 0
            assert ord_out.read_text() == "sample_id\tread1_url\nS1_SRR1\tx/SRR1.fastq.gz\n"


def main() -> None:
    check_taxa()
    check_atac_threads()
    check_tsv_headers()
    builds: list[argparse.Namespace] = []
    scored: list[str] = []

    def fake_build(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
        builds.append(args)
        if args.workflow == "dap-seq":
            raise RuntimeError("archive unavailable")
        args.out.mkdir(parents=True)
        return {"in_sheet": 2, "runs": 3}, 0

    def fake_score(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
        scored.append(args.workflow)
        return {"precision": 1.0, "recall": 0.5, "traps": {"passed": 1, "checked": 2}}, 0

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        manifest = root / "gold.yaml"
        manifest.write_text(
            "gold:\n"
            "  - {species: Sorghum_bicolor, workflow: rna-seq, sheet: s.tsv, runs_qc: s.qc.tsv}\n"
            "  - {species: Sorghum_bicolor, workflow: tss-seq, sheet: t.tsv, runs_qc: t.qc.tsv}\n"
            "  - {species: Oryza_sativa_x, workflow: atac-seq, sheet: a.tsv, runs_qc: a.qc.tsv}\n"
        )
        parser = argparse.ArgumentParser()
        cli.configure(parser)
        args = parser.parse_args(
            [
                "campaign",
                "--species",
                "Sorghum_bicolor",
                "--out",
                str(root / "out"),
                "--workflows",
                "rna-seq",
                "tss-seq",
                "atac-seq",
                "dap-seq",
                "scatac-reads",
                "--gold-dir",
                str(root / "gold"),
                "--offline",
                "--no-probe",
                "--atac-extra-runs",
                str(root / "extra.tsv"),
                "--scatac-extra-runs",
                str(root / "scatac-extra.tsv"),
                "--dap-skip-runs-in",
                str(root / "repo.tsv"),
                "--manifest",
                str(manifest),
                "--traps",
                str(root / "missing-traps.yaml"),
                "--label",
                "test",
            ]
        )
        with (
            mock.patch.object(cli, "run_build", fake_build),
            mock.patch.object(cli, "run_score", fake_score),
        ):
            report, status = cli.run_campaign(args)

        by_workflow = {b.workflow: b for b in builds}
        assert by_workflow["rna-seq"].strandedness_from == root / "gold" / "s.qc.tsv"
        assert by_workflow["rna-seq"].no_measure is True
        assert by_workflow["tss-seq"].measure_from == root / "gold" / "t.qc.tsv"
        # no Sorghum ATAC gold in this manifest: nothing to reuse
        assert by_workflow["atac-seq"].measure_from is None
        assert by_workflow["atac-seq"].extra_runs == root / "extra.tsv"
        assert by_workflow["scatac-reads"].extra_runs == root / "scatac-extra.tsv"
        assert by_workflow["dap-seq"].skip_runs_in == [root / "repo.tsv"]
        assert by_workflow["tss-seq"].cache == root / "out" / "cache" / "tss-seq"
        assert scored == ["rna-seq", "tss-seq"], scored
        assert status == 1
        workflows = report["workflows"]
        assert "error" in workflows["dap-seq"]
        assert workflows["rna-seq"]["traps"] == "1/2"
        assert "precision" not in workflows["atac-seq"]
        saved = json.loads((root / "out" / "campaign.json").read_text())
        assert saved == report
        assert (root / "out" / "rna-seq" / "score.json").exists()
    print("sheets campaign: ok")


if __name__ == "__main__":
    main()
