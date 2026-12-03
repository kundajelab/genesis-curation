"""Low-replicate subsets: grouping by tissue x genotype x treatment, BioSample units, the
spread across studies, and DAP-seq controls; and the sheet row order (good samples first)."""

from __future__ import annotations

from genesis_curation.sheets import lowrep, order


def qc(run: str, study: str, sample: str, **values: str) -> dict[str, str]:
    row = {
        "run": run,
        "study": study,
        "sample": sample,
        "sample_id": f"{study}_{run}",
        "in_sheet": "yes",
        "read_count": "1000000",
        "tissue": "leaf",
        "genotype": "reference (Col-0)",
        "genotype_class": "reference",
        "genotype_text": "Col-0",
        "genotype_note": "",
        "treatment": "control / untreated",
        "treatment_text": "mock",
    }
    return row | values


def sheet_of(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    return [
        {"sample_id": row["sample_id"], "read1_url": f"x/{row['run']}.fastq.gz"} for row in rows
    ]


def check_groups() -> None:
    # Reference controls of two studies are one group: 3 of 5 BioSamples, both studies used.
    rows = [qc(f"SRR{i}", "A" if i < 3 else "B", f"S{i}") for i in range(5)]
    rows[4]["read_count"] = "9000000"
    kept, counts = lowrep.subset("rna-seq", sheet_of(rows), rows)
    kept_ids = [row["sample_id"] for row in kept]
    assert counts["groups"] == 1 and len(kept) == 3, counts
    assert "B_SRR4" in kept_ids  # deepest of study B
    assert {row.split("_")[0] for row in kept_ids} == {"A", "B"}
    # A treatment not stated is matched only within its study.
    rows = [qc(f"SRR{i}", "A" if i < 4 else "B", f"S{i}", treatment="not stated") for i in range(8)]
    kept, counts = lowrep.subset("rna-seq", sheet_of(rows), rows)
    assert counts["groups"] == 2 and len(kept) == 6, counts
    # The same mutant line in two studies is one group; different lines are not.
    mutant = {"genotype": "mutant / transgenic", "genotype_class": "mutant / transgenic"}
    rows = [
        qc("SRR1", "A", "S1", genotype_text="abi5-7 | abi5-7", **mutant),
        qc("SRR2", "B", "S2", genotype_text="ABI5-7", **mutant),
        qc("SRR3", "B", "S3", genotype_text="abi4-1", **mutant),
    ]
    groups = {lowrep.group_of("rna-seq", row) for row in rows}
    assert len(groups) == 2, groups
    # Treatments known from a title only are matched only within their study.
    a = qc("SRR1", "A", "S1", treatment="treated", treatment_text="title: 6h")
    b = qc("SRR2", "B", "S2", treatment="treated", treatment_text="title: 6h")
    assert lowrep.group_of("rna-seq", a) != lowrep.group_of("rna-seq", b)
    print("PASS groups: reference and controls shared, unknowns per study, lines by name")


def check_units() -> None:
    # Two runs of one BioSample are one sample: both rows stay, and they count once.
    rows = [qc("SRR1", "A", "S1"), qc("SRR2", "A", "S1")]
    rows += [qc(f"SRR{i}", "A", f"S{i}") for i in range(3, 7)]
    rows[0]["read_count"] = rows[1]["read_count"] = "5000000"
    kept, counts = lowrep.subset("rna-seq", sheet_of(rows), rows)
    assert counts["samples"] == 5 and counts["kept_samples"] == 3, counts
    assert {"A_SRR1", "A_SRR2"} <= {row["sample_id"] for row in kept}
    assert len(kept) == 4
    print("PASS units: a BioSample's runs are kept together")


def check_dap() -> None:
    rows = [
        qc(f"SRR1{i}", "D", "", label=f"HSF_tnt.HSFA6B_col_{rep}", role="treatment")
        for i, rep in enumerate("abcd")
    ]
    rows.append(qc("SRR20", "D", "", label="Control_TF_DNA", role="control"))
    for row in rows:
        row["sample_id"] = row["label"]
    kept, counts = lowrep.subset("dap-seq", sheet_of(rows), rows)
    names = [row["sample_id"] for row in kept]
    assert counts["groups"] == 1 and len(names) == 4 and "Control_TF_DNA" in names, names
    print("PASS dap-seq: replicates of one TF capped, controls kept")


def check_order() -> None:
    gsa = "https://download.cncb.ac.cn/gsa3/CRA1/CRR1/CRR1_f1.fq.gz"
    rows = [
        {"sample_id": "A_gsa", "read1_url": gsa},
        {"sample_id": "B_weak", "read1_url": "x/SRR2.fastq.gz"},
        {"sample_id": "C_good", "read1_url": "x/SRR3.fastq.gz"},
        {"sample_id": "D_good", "read1_url": "x/SRR4.fastq.gz"},
    ]
    qc = [
        {"run": "SRR2", "tss_enrichment": "1.7", "organelle_fraction": "0.2"},
        {"run": "SRR3", "tss_enrichment": "3.1", "organelle_fraction": "0.9"},
        {"run": "SRR4", "tss_enrichment": "2.5", "organelle_fraction": "0.3"},
    ]
    names = [row["sample_id"] for row in order.ordered("atac-seq", rows, qc)]
    assert names == ["D_good", "B_weak", "C_good", "A_gsa"], names
    print("PASS order: ENA good, then weaker signal, then GSA downloads")


def main() -> None:
    check_order()
    check_groups()
    check_units()
    check_dap()


if __name__ == "__main__":
    main()
