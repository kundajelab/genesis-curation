"""Checks of the commands for released tables and references: relabel, audit, check-reference."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from genesis_curation.sheets import audit, classify, relabel
from genesis_curation.sheets.reference_check import check

QC = ("run", "study", "sample_id", "in_sheet", "sample", "genotype_class", "genotype_text")
QC += ("treatment", "treatment_canonical", "treatment_basis", "treatment_text", "tissue")


def row(run: str, **values: str) -> dict[str, str]:
    base = {"run": run, "study": "PRJNA1", "sample_id": f"id_{run}", "in_sheet": "yes"}
    base |= {"sample": f"SAMN_{run}", "genotype_class": "reference", "tissue": "leaf"}
    return dict.fromkeys(QC, "") | base | values


def treated(run: str, name: str, basis: str, text: str = "", **values: str) -> dict[str, str]:
    kind = "control / untreated" if name == "control" else "treated"
    return row(
        run,
        treatment=kind,
        treatment_canonical=name,
        treatment_basis=basis,
        treatment_text=text,
        **values,
    )


def check_relabel() -> None:
    lacks = classify.LACKS_CONTROL
    released = [
        treated("R1", "abscisic_acid", "model", "ABA 10 uM"),
        treated("R2", "other", "pattern", lacks),
        treated("R3", "salt", "review", "150 mM"),
        treated("R4", "salt", "pattern", "salt"),
        treated("R5", "control", "pattern", "mock", tissue="root"),
        treated("R6", "cold", "pattern", "cold"),
    ]
    rebuilt = [
        treated("R1", "other", "pattern", "ABA 10 uM"),  # vaguer than the sample's own words
        treated("R2", "control", "pattern", "", sample_id="renamed"),
        treated("R3", "control", "pattern", "150 mM"),  # a review answer outranks a pattern
        treated("R4", "control", "curated", "salt"),
        treated("R5", "control", "pattern", "mock", tissue="not stated"),
        treated("R6", "cold", "pattern", "cold", in_sheet="no"),
        treated("R7", "control", "pattern"),
    ]
    rows, report = relabel.relabel(released, rebuilt)
    names = {r["run"]: r["treatment_canonical"] for r in rows}
    expected = {"R1": "abscisic_acid", "R2": "control", "R3": "salt", "R4": "control"}
    assert names == expected | {"R5": "control", "R6": "cold"}, names
    assert rows[1]["sample_id"] == "id_R2" and rows[4]["tissue"] == "root", rows
    assert rows[5]["in_sheet"] == "yes" and report["left_out_by_rebuild"] == ["R6"], report
    assert report["added_by_rebuild"] == ["R7"] and report["changed"] == 2, report
    assert report["kept_as_released"] == {"treatment": 2, "tissue": 1}, report
    print("PASS relabel keeps rows, ids and names that say more")


def tsv(path: Path, rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    audit.write(path, rows[0], (r.values() for r in rows))


def check_dna_like() -> None:
    """Resequencing filed as RNA-Seq (soybean PRJNA910939): few reads on genes and no strand in
    every run. Poor or stranded RNA, and a study with one good run, are not reported."""

    def runs(study: str, shares: list[str], strandedness: str = "unstranded") -> list[dict]:
        return [
            row(f"{study}{i}", study=study, gene_fraction=share, strandedness=strandedness)
            for i, share in enumerate(shares)
        ]

    rows = runs("RNA", ["0.88"] * 9) + runs("DNA", ["0.16", "0.19", "NA"])
    rows += runs("RIBO", ["0.30", "0.25"]) + runs("ONE", ["0.16", "0.80"])
    rows += runs("TAGS", ["0.10", "0.12"], "forward")
    rows += [r | {"in_sheet": "no"} for r in runs("OUT", ["0.10", "0.12"])]
    found = audit.dna_like("Glycine_max", "rna-seq", rows)
    assert [(f.study, f.check, f.runs) for f in found] == [
        ("DNA", "few reads on genes, no strand (genomic DNA?)", 2)
    ], found
    assert not audit.dna_like("Glycine_max", "atac-seq", rows)
    print("PASS studies whose reads look like genomic DNA are reported")


def check_audit() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        kept = [treated(f"SRR{i}", "salt", "pattern", study="PRJNA2") for i in range(1, 7)]
        kept += [
            row("SRR7", genotype_text="hy5-215 mutant"),
            row("SRR8", sample="S", tissue="leaf"),
        ]
        kept += [row("SRR9", sample="S", tissue="root"), row("SRR10", in_sheet="no")]
        kept += [row("SRR11", genotype_text="Col-0"), treated("SRR12", "control", "pattern")]
        sheet = [
            {"sample_id": r["sample_id"], "read1_url": f"https://x/{r['run']}_1.fastq.gz"}
            for r in kept
        ]
        tsv(root / "A_one/rna-seq-curated.runs-qc.tsv", kept)
        tsv(root / "A_one/rna-seq-curated.tsv", sheet)
        tsv(
            root / "A_one/rna-seq-curated-low-replicate.tsv",
            [sheet[0], sheet[0] | {"sample_id": "old"}],
        )
        tsv(root / "B_two/rna-seq-curated.tsv", sheet[:1])
        (root / "B_two/rna-seq-curated-low-replicate.tsv").write_text("sample_id\tread1_url\n")
        findings, counts = audit.audit(root)
        seen = {(f.species, f.check, f.runs) for f in findings}
        assert seen == {
            ("A_one", "no untreated run", 6),
            ("A_one", "reference label, but the text names a mutant or construct", 1),
            ("A_one", "one BioSample with several tissues", 2),
            ("A_one", "sheet row the runs-qc table leaves out", 1),
            ("A_one", "subset row the sheet lacks", 1),
            ("B_two", "subset without rows", 0),
            ("A_one", "run kept in two sheets", 1),
        }, seen
        assert counts[0] == {
            "species": "A_one",
            "workflow": "rna-seq",
            "rows": 12,
            "studies": 2,
            "low_replicate_rows": 2,
            "runs_checked": 12,
        }, counts
    print("PASS audit reports studies, copies and subsets to look at")


CODING = "ATG" + "GCTGAAAAC" * 12 + "TAA"  # 114 bases, no inner stop


def genome(
    root: Path, flip: bool = False, exons: bool = True, copies: int = 1
) -> tuple[Path, Path]:
    """Sixty single-exon genes, each with its own coding sequence, on every chromosome copy."""
    genes = [
        CODING[:3] + f"{i:06b}".replace("0", "GCT").replace("1", "GAA") + CODING[3:]
        for i in range(60)
    ]
    chromosome = "".join(gene + "TTTTT" for gene in genes)
    lines = ["##gff-version 3"]
    text = ""
    for copy in range(copies):
        name, start = f"chr{copy + 1}", 1
        body = chromosome + "A" * copy
        if flip:
            body = body.translate(str.maketrans("ACGT", "TGCA"))[::-1]
        text += f">{name} test\n{body}\n"
        for i, gene in enumerate(genes):
            place = f"{name}\tx\t{{}}\t{start}\t{start + len(gene) - 1}\t.\t+\t{{}}\t"
            own = f"{copy}.{i}"
            lines.append(place.format("gene", ".") + f"ID=g{own}")
            lines.append(place.format("mRNA", ".") + f"ID=t{own};Parent=g{own}")
            if exons:
                lines.append(place.format("exon", ".") + f"Parent=t{own}")
            lines.append(place.format("CDS", "0") + f"Parent=t{own}")
            start += len(gene) + 5
    (root / "g.fa").write_text(text)
    (root / "g.gff3").write_text("\n".join(lines) + "\n")
    return root / "g.fa", root / "g.gff3"


def check_references() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        good = check(*genome(root))
        assert good["problems"] == [] and good["genes"] == 60 and good["start_with_atg"] == 1, good
        assert (
            "gene models and sequence do not match"
            in check(*genome(root, flip=True))["problems"][0]
        )
        # Every coding sequence without its first codon: partial models on the right sequence.
        fasta, gff = genome(root)
        rows = [line.split("\t") for line in gff.read_text().splitlines()]
        for cells in rows:
            if len(cells) == 9 and cells[2] == "CDS":
                cells[3] = str(int(cells[3]) + 3)
        gff.write_text("\n".join("\t".join(cells) for cells in rows) + "\n")
        partial = check(fasta, gff)
        assert partial["problems"] == [] and "partial gene models" in partial["notes"][0], partial
        assert "have no exon" in check(*genome(root, exons=False))["problems"][0]
        # Coding parts under the gene and one exon across the intron (A. halleri from EMBL).
        fasta, gff = genome(root)
        lines = []
        for line in gff.read_text().splitlines():
            cells = line.split("\t")
            if len(cells) == 9 and cells[2] == "CDS":
                start, end = int(cells[3]), int(cells[4])
                under = cells[8].replace("Parent=t", "Parent=g")
                lines.append("\t".join([*cells[:4], str(start + 29), *cells[5:8], under]))
                lines.append("\t".join([*cells[:3], str(start + 60), str(end), *cells[5:8], under]))
            else:
                lines.append(line)
        gff.write_text("\n".join(lines) + "\n")
        assert "60 of 60 spliced" in check(fasta, gff)["problems"][0]
        # A RefSeq pseudogene: its exons have no transcript.
        fasta, gff = genome(root)
        gff.write_text(
            gff.read_text() + "chr1\tx\tpseudogene\t1\t90\t.\t+\t.\tID=p\n"
            "chr1\tx\texon\t1\t30\t.\t+\t.\tID=e1;Parent=p\n"
            "chr1\tx\texon\t60\t90\t.\t+\t.\tID=e2;Parent=p\n"
        )
        assert "1 genes hold their exons themselves" in " ".join(check(fasta, gff)["problems"])
        assert "every allele" in check(*genome(root, copies=4))["problems"][0]
        fasta, gff = genome(root)
        gff.write_text(
            gff.read_text() + "chrX\tx\tgene\t1\t9\t.\t+\t.\tID=z\n"
            "chr1\tx\tgene\t1\t99999\t.\t+\t.\tID=y\n"
        )
        problems = " ".join(check(fasta, gff)["problems"])
        assert "not in the FASTA: ['chrX']" in problems and "past the end" in problems, problems
        command = [sys.executable, "-m", "genesis_curation.cli", "sheets", "check-reference"]
        done = subprocess.run(
            [*command, "--fasta", fasta, "--gff", gff], capture_output=True, text=True
        )
        assert done.returncode == 1 and len(json.loads(done.stdout)["problems"]) == 2, done
    print("PASS check-reference finds the annotation faults that lose reads")


def check_breeding_lines() -> None:
    for text in ("inbred line 6457", "self-fertile inbred line 7415", "breeding line 12"):
        assert not classify.MUTANT.search(text), text
    for text in ("psp RNAi line 17", "Line10", "slscz mutant line 12", "pPHE1:ARF22#Line2"):
        assert classify.MUTANT.search(text), text
    print("PASS a numbered inbred line is no mutant")


def main() -> None:
    check_relabel()
    check_dna_like()
    check_audit()
    check_references()
    check_breeding_lines()


if __name__ == "__main__":
    main()
