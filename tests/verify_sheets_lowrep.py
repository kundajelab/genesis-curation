"""Low-replicate subsets: grouping by tissue x genotype x treatment, BioSample units, the
spread across studies, and DAP-seq controls; and the sheet row order (good samples first)."""

from __future__ import annotations

import argparse
from types import SimpleNamespace
from unittest import mock

from genesis_curation.sheets import adjudicate, classify, lowrep, merging, order, treatment_ontology
from genesis_curation.sheets import cli as sheets_cli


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
    # Per-modality defaults: 1 replicate for rna-seq, 3 for other workflows.
    rows = [qc(f"SRR{i}", "A" if i < 3 else "B", f"S{i}") for i in range(5)]
    rows[4]["read_count"] = "9000000"
    assert lowrep.default_limit("rna-seq") == 1
    for wf in ("atac-seq", "tss-seq", "dap-seq", "scatac-reads"):
        assert lowrep.default_limit(wf) == 3, wf
    kept_one, counts_one = lowrep.subset("rna-seq", sheet_of(rows), rows)
    assert counts_one["groups"] == 1 and [r["sample_id"] for r in kept_one] == ["B_SRR4"], (
        kept_one,
        counts_one,
    )
    kept_atac, counts_atac = lowrep.subset("atac-seq", sheet_of(rows), rows)
    assert counts_atac["groups"] == 1 and len(kept_atac) == 3, counts_atac
    # Reference controls of two studies are one group: 3 of 5 BioSamples, both studies used.
    kept, counts = lowrep.subset("rna-seq", sheet_of(rows), rows, limit=3)
    kept_ids = [row["sample_id"] for row in kept]
    assert counts["groups"] == 1 and len(kept) == 3, counts
    assert "B_SRR4" in kept_ids  # deepest of study B
    assert {row.split("_")[0] for row in kept_ids} == {"A", "B"}
    # A treatment not stated is excluded by default, and matched only within its study when kept.
    rows = [qc(f"SRR{i}", "A" if i < 4 else "B", f"S{i}", treatment="not stated") for i in range(8)]
    kept_def, counts_def = lowrep.subset("rna-seq", sheet_of(rows), rows)
    assert len(kept_def) == 0 and counts_def["excluded_unstated_treatment_rows"] == 8, counts_def
    kept, counts = lowrep.subset(
        "rna-seq", sheet_of(rows), rows, limit=3, exclude_unstated_treatment=False
    )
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
    # Overridden genotype_class on a reference background must not collapse into reference or Col-0.
    ref = qc("SRR0", "A", "S0")
    legacy_ref = qc("SRR9", "A", "S9", genotype_class="")
    assert lowrep.genotype_key(ref) == ("reference",)
    assert lowrep.genotype_key(legacy_ref) == ("reference",)
    mut_a = qc(
        "SRR1", "A", "S1", genotype_class="mutant / transgenic", genotype_note="metadata review: m1"
    )
    mut_b = qc(
        "SRR2", "B", "S2", genotype_class="mutant / transgenic", genotype_note="metadata review: m2"
    )
    acc_a = qc(
        "SRR3",
        "A",
        "S3",
        genotype_class="other accession / cultivar",
        genotype_note="genotype: other accession / cultivar (tetraploid Col-0)",
    )
    unc_1 = qc(
        "SRR4",
        "A",
        "S4",
        genotype_class="uncertain (title suggests mutant)",
        genotype_note="sample title suggests a mutant: hda19",
    )
    unc_2 = qc(
        "SRR5",
        "A",
        "S5",
        genotype_class="uncertain (title suggests mutant)",
        genotype_note="sample title suggests a mutant: wrky22",
    )
    for row in (mut_a, mut_b, acc_a, unc_1, unc_2):
        assert lowrep.genotype_key(row) != ("reference",), row
    assert lowrep.genotype_key(mut_a) != lowrep.genotype_key(mut_b)
    assert lowrep.genotype_key(unc_1) != lowrep.genotype_key(unc_2)
    # Isolates that only number the samples of a named line are one line; alleles are not.
    numbered = {
        text: lowrep.genotype_key({"genotype_class": "mutant / transgenic", "genotype_text": text})
        for text in (
            "TBLMR1.1 | TBLMR1.1",
            "TBLMR1.1 | TBLMR1.1 | isolate: TBLMR1.1_3",
            "TBLMR1.1 | isolate: TBLMR1.1 rep4",
            "epr3 | isolate: epr3-1",
            "epr3 | isolate: epr3-2",
            "TBLMR1.1 | isolate: TBLMR1.2_3",
        )
    }
    assert len(set(numbered.values())) == 4, numbered
    assert numbered["TBLMR1.1 | TBLMR1.1"] == numbered["TBLMR1.1 | isolate: TBLMR1.1 rep4"]
    print("PASS groups: reference and controls shared, unknowns per study, lines by name")


def check_units() -> None:
    # Single-run BioSamples are preferred over deeper multi-run BioSamples (deepest first).
    rows = [qc("SRR1", "A", "S1"), qc("SRR2", "A", "S1")]
    rows += [qc(f"SRR{i}", "A", f"S{i}", read_count=str(i * 1_000_000)) for i in range(3, 7)]
    rows[0]["read_count"] = rows[1]["read_count"] = "50000000"
    kept, counts = lowrep.subset("rna-seq", sheet_of(rows), rows, limit=3)
    assert counts["samples"] == 5 and counts["kept_samples"] == 3, counts
    assert {row["sample_id"] for row in kept} == {"A_SRR4", "A_SRR5", "A_SRR6"}, kept
    # Even across studies, single-run BioSamples win before falling back to multi-run ones.
    cross = [
        qc("SRR1", "A", "S1", read_count="50000000"),
        qc("SRR2", "A", "S1", read_count="50000000"),
        qc("SRR3", "B", "S3", read_count="4000000"),
        qc("SRR4", "B", "S4", read_count="3000000"),
        qc("SRR5", "B", "S5", read_count="2000000"),
    ]
    kept, _ = lowrep.subset("rna-seq", sheet_of(cross), cross, limit=3)
    assert {row["sample_id"] for row in kept} == {"B_SRR3", "B_SRR4", "B_SRR5"}, kept
    # When fewer than 3 single-run BioSamples exist, multi-run BioSamples fill the rest
    # (fewest runs first) and all runs of a chosen BioSample stay together.
    fallback = [
        qc("SRR1", "A", "S1", read_count="5000000"),
        qc("SRR2", "A", "S1", read_count="5000000"),
        qc("SRR3", "A", "S2", read_count="2000000"),
        qc("SRR4", "B", "S3", read_count="1000000"),
        qc("SRR5", "C", "S4", read_count="9000000"),
        qc("SRR6", "C", "S4", read_count="9000000"),
        qc("SRR7", "C", "S4", read_count="9000000"),
    ]
    kept, counts = lowrep.subset("rna-seq", sheet_of(fallback), fallback, limit=3)
    assert counts["samples"] == 4 and counts["kept_samples"] == 3, counts
    assert {row["sample_id"] for row in kept} == {"A_SRR3", "B_SRR4", "A_SRR1", "A_SRR2"}, kept
    assert len(kept) == 4
    # Naive genome-depth floor (bp_per_read * num_reads / genome_size) + signal quality:
    # a shallow (<5x in Arabidopsis, ~0.60 Gb) or rRNA-rich (gene_fraction < 0.3) single-run
    # BioSample must not beat a deep, clean 2-run BioSample; in maize (2.13 Gb), a 3 Gb
    # single-run (~1.4x) is below 5x while a 12 Gb 2-run (~5.6x) qualifies.
    at_rows = [
        qc("SRR1", "A", "S1", base_count="1200000000", gene_fraction="0.9"),  # 10x single
        qc("SRR2", "A", "S2", base_count="200000000", gene_fraction="0.9"),  # 1.7x shallow single
        qc("SRR3", "A", "S3", base_count="2000000000", gene_fraction="0.15"),  # 16.7x weak signal
        qc("SRR4", "B", "S4", base_count="900000000", gene_fraction="0.9"),  # 2-run total 15x
        qc("SRR5", "B", "S4", base_count="900000000", gene_fraction="0.9"),
        qc("SRR6", "C", "S5", base_count="1500000000", gene_fraction="0.9"),  # 12.5x single
    ]
    at_sheet = [{**row, "species": "Arabidopsis_thaliana"} for row in sheet_of(at_rows)]
    kept, _ = lowrep.subset("rna-seq", at_sheet, at_rows, limit=3)
    assert {row["sample_id"] for row in kept} == {
        "A_SRR1",
        "C_SRR6",
        "B_SRR4",
        "B_SRR5",
    }, kept
    # Same bases in maize (2.13 Gb): 3 Gb single-run (1.4x) loses to 12 Gb 2-run (5.6x).
    zm_rows = [
        qc("SRR1", "A", "S1", base_count="3000000000", gene_fraction="0.9"),  # 1.4x
        qc("SRR2", "B", "S2", base_count="6000000000", gene_fraction="0.9"),  # 2-run 5.6x
        qc("SRR3", "B", "S2", base_count="6000000000", gene_fraction="0.9"),
    ]
    zm_sheet = [{**row, "species": "Zea_mays"} for row in sheet_of(zm_rows)]
    kept, _ = lowrep.subset("rna-seq", zm_sheet, zm_rows, limit=1)
    assert {row["sample_id"] for row in kept} == {"B_SRR2", "B_SRR3"}, kept
    # TSS-seq has a lower floor (1.0x): 2.5 Gb (~1.17x in maize) passes Tier 0.
    kept_tss, _ = lowrep.subset("tss-seq", zm_sheet, zm_rows, limit=1)
    assert {row["sample_id"] for row in kept_tss} == {"A_SRR1"}, kept_tss
    # SRA spots * read_lengths fallback works when base_count is absent (scATAC).
    assert lowrep.bases([{"spots": "1000000", "read_lengths": "50,16,50"}]) == 116_000_000
    # A BioSample shared across conflicting conditions (e.g. control + cold) is detected and
    # excluded by default; when opted out, it stays isolated per group.
    shared = [
        qc("SRR1", "A", "S1", read_count="1000000"),
        qc("SRR2", "A", "S1", read_count="9000000", treatment="treated", treatment_text="cold"),
        qc("SRR3", "A", "S2", read_count="5000000"),
        qc("SRR4", "A", "S3", read_count="5000000"),
        qc("SRR5", "A", "S4", read_count="5000000"),
    ]
    kept_clean, counts_clean = lowrep.subset("rna-seq", sheet_of(shared), shared, limit=3)
    assert {row["sample_id"] for row in kept_clean} == {"A_SRR3", "A_SRR4", "A_SRR5"}, kept_clean
    assert counts_clean["conflicting_biosamples"] == 1, counts_clean
    assert counts_clean["excluded_conflicting_biosample_rows"] == 2, counts_clean
    kept, counts = lowrep.subset(
        "rna-seq", sheet_of(shared), shared, limit=3, exclude_conflicting_biosamples=False
    )
    kept_ids = {row["sample_id"] for row in kept}
    assert "A_SRR2" in kept_ids and "A_SRR1" not in kept_ids, kept_ids
    assert counts["samples"] == 5 and counts["kept_samples"] == 4 and len(kept) == 4, counts
    # When both conditions pick the same shared BioSample, counts stay consistent (no overcount).
    pair = shared[:2]
    kept, counts = lowrep.subset(
        "rna-seq", sheet_of(pair), pair, limit=3, exclude_conflicting_biosamples=False
    )
    assert counts["samples"] == 2 and counts["kept_samples"] == 2 and len(kept) == 2, counts
    # BioSample conflict detector catches genotype, tissue, and treatment disagreements while
    # allowing technical replicates and samples legitimately reused across BioProjects.
    conflict_rows = [
        qc("SRR1", "A", "BS_OK", treatment="treated", treatment_text="100 mM NaCl"),
        qc("SRR2", "A", "BS_OK", treatment="treated", treatment_text="0.1 M NaCl"),
        qc("SRR3", "A", "BS_STUDY"),
        qc("SRR4", "B", "BS_STUDY"),
        qc("SRR5", "A", "BS_GENO"),
        qc(
            "SRR6",
            "A",
            "BS_GENO",
            genotype="mutant / transgenic",
            genotype_class="mutant / transgenic",
            genotype_text="abi5-1",
        ),
        qc("SRR7", "A", "BS_TISSUE", tissue="leaf"),
        qc("SRR8", "A", "BS_TISSUE", tissue="root"),
        qc("SRR9", "A", "BS_TR", treatment="treated", treatment_text="cold"),
        qc("SRR10", "A", "BS_TR", treatment="treated", treatment_text="salt"),
        # One run's record or review says less than another's: the same sample, no conflict.
        qc("SRR11", "A", "BS_LESS", treatment="treated", treatment_text="flg22", tissue="leaf"),
        qc("SRR12", "A", "BS_LESS", treatment="treated", treatment_text="", tissue="not stated"),
        qc("SRR13", "A", "BS_LESS", treatment="not stated", treatment_text=""),
        qc("SRR14", "A", "BS_CTRL", treatment="control / untreated"),
        qc("SRR15", "A", "BS_CTRL", treatment="not stated", treatment_text=""),
        qc("SRR16", "A", "BS_MUT", genotype_class="mutant / transgenic", genotype_text="abi5-1"),
        qc("SRR17", "A", "BS_MUT", genotype_class="mutant / transgenic", genotype_text=""),
        qc("SRR18", "A", "BS_MUT", genotype_class="uncertain (title suggests mutant)"),
        # Two known values still conflict: control against a treatment, even an unnamed one.
        qc("SRR19", "A", "BS_CT", treatment="control / untreated"),
        qc("SRR20", "A", "BS_CT", treatment="treated", treatment_text=""),
        qc("SRR21", "A", "BS_TWO", genotype_class="mutant / transgenic", genotype_text="abi5-1"),
        qc("SRR22", "A", "BS_TWO", genotype_class="mutant / transgenic", genotype_text="npr1-1"),
        qc("SRR23", "A", "BS_TWO", genotype_class="mutant / transgenic", genotype_text=""),
    ]
    assert classify.biosample_conflicts(conflict_rows) == {
        "BS_CT": ["treatment"],
        "BS_GENO": ["genotype"],
        "BS_TISSUE": ["tissue"],
        "BS_TR": ["treatment"],
        "BS_TWO": ["genotype"],
    }, classify.biosample_conflicts(conflict_rows)
    # One BioSample holds all 36 runs of a litchi study; its paper names two cultivars. The names
    # tell the runs apart, so they are no conflict and each run counts as a sample.
    ecotype = "other accession / cultivar"
    placeholder = [
        qc(run, run, "SAMD01666224", genotype_class=ecotype, genotype=ecotype, genotype_text=name)
        for run, name in (
            ("DRR776343", "Houxian"),
            ("DRR776344", "Houxian"),
            ("DRR776361", "Edanli"),
        )
    ]
    assert classify.biosample_conflicts(placeholder) == {}
    assert classify.shared_biosamples(placeholder) == {"SAMD01666224"}
    assert classify.shared_biosamples(placeholder[:2]) == set()
    kept, counts = lowrep.subset(
        "rna-seq", sheet_of(placeholder), placeholder, limit=1, exclude_ecotypes=False
    )
    assert counts["samples"] == 3 and counts["kept_samples"] == len(kept) == 2, counts
    # A treatment the records disagree on is still a conflict.
    placeholder[0].update(treatment="treated", treatment_canonical="cold")
    placeholder[1].update(treatment="control / untreated", treatment_canonical="control")
    assert classify.biosample_conflicts(placeholder) == {"SAMD01666224": ["treatment"]}
    # One BioSample holds 28 runs of a melon study, with and without iron. Read run by run, the
    # treatments tell the runs apart as the names of lines do.
    settled = [
        qc(
            "SRR1342450",
            "M",
            "BS_MELON",
            treatment="treated",
            treatment_canonical="iron_deficiency",
        ),
        qc("SRR1342454", "M", "BS_MELON", treatment="control / untreated"),
    ]
    assert classify.biosample_conflicts(settled) == {}
    assert classify.shared_biosamples(settled) == {"BS_MELON"}
    unsettled = [{**row, "run": f"SRR{i}"} for i, row in enumerate(settled, 1)]
    assert classify.biosample_conflicts(unsettled) == {"BS_MELON": ["treatment"]}
    print("PASS units: a BioSample's runs are kept together and conflicting BioSamples excluded")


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
    # Native DAP (_col_) and PCR-amplified ampDAP (_colamp_) for the same TF are separate groups
    # and never compete for the same replicate slot, even at limit=1.
    dap_amp = [
        qc("SRR30", "D", "", label="ABI3VP1_tnt.VRN1_col_a", role="treatment"),
        qc("SRR31", "D", "", label="ABI3VP1_tnt.VRN1_colamp_a", role="treatment"),
        qc("SRR32", "D", "", label="Control_TF_DNA", role="control"),
    ]
    for row in dap_amp:
        row["sample_id"] = row["label"]
    kept_amp, counts_amp = lowrep.subset("dap-seq", sheet_of(dap_amp), dap_amp, limit=1)
    assert counts_amp["groups"] == 2 and {r["sample_id"] for r in kept_amp} == {
        "ABI3VP1_tnt.VRN1_col_a",
        "ABI3VP1_tnt.VRN1_colamp_a",
        "Control_TF_DNA",
    }, (kept_amp, counts_amp)
    # TF names ending in R<digits> (e.g. maize MYBR21/MYBR26) stay distinct while _R1/-R2 strip.
    assert lowrep.dap_key(qc("SRR33", "D", "", label="MYBR21")) != lowrep.dap_key(
        qc("SRR34", "D", "", label="MYBR26")
    )
    assert lowrep.dap_key(qc("SRR35", "D", "", label="MYBR21_R1")) == lowrep.dap_key(
        qc("SRR36", "D", "", label="MYBR21-R2")
    )
    # With merge groups, an experiment is one sample: its four replicates stay together.
    for row in rows[:4]:
        row["merge_group"] = "D_HSFA6B"
    kept, counts = lowrep.subset("dap-seq", sheet_of(rows), rows)
    assert len(kept) == 5 and counts["samples"] == counts["kept_samples"] == 1, counts
    print("PASS dap-seq: replicates of one TF capped, experiments kept whole, controls kept")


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


def check_merge_groups() -> None:
    # Two replicates of one TF share a group; a lone TF and each control are their own.
    def row(sample: str, control: str, read2: str = "x") -> dict[str, str]:
        return {
            "sample_id": sample,
            "read1_url": f"x/{sample}_1.fastq.gz",
            "read2_url": read2,
            "control_sample": control,
        }

    sheet = [
        row("SRR1", "SRR9"),
        row("SRR2", "SRR8"),
        row("SRR3", "SRR8"),
        row("SRR8", "-"),
        row("SRR9", "-"),
    ]
    groups = {"SRR1": "P_MYC2", "SRR2": "P_MYC3", "SRR3": "P_MYC3", "SRR8": "", "SRR9": ""}
    qc = [{"run": run, "in_sheet": "yes", "merge_group": group} for run, group in groups.items()]
    rows, counts = merging.with_groups("dap-seq", sheet, qc)
    assert [r["merge_group"] for r in rows] == ["", "P_MYC3", "P_MYC3", "", ""], rows
    assert counts["groups"] == 4 and counts["merged_groups"] == 1, counts
    assert counts["merged_rows"] == 2 and counts["mixed_layout_groups"] == 0, counts
    sheet[2]["read2_url"] = "-"
    assert merging.with_groups("dap-seq", sheet, qc)[1]["mixed_layout_groups"] == 1
    # Other workflows: every row is its own group; the runs-qc is not needed.
    rows, counts = merging.with_groups("rna-seq", sheet, [])
    assert [r["merge_group"] for r in rows] == [""] * len(sheet), rows
    assert counts["merged_groups"] == 0, counts
    qc[0]["merge_group"] = ""
    try:
        merging.with_groups("dap-seq", sheet, qc)
    except ValueError as error:
        assert "SRR1" in str(error), error
    else:
        raise AssertionError("a treatment without a merge_group must fail")
    print("PASS merge-groups: replicates share a group, every other row is blank")


def check_canonical_treatments() -> None:
    # Spelling and SI unit variants merge; distinct doses and timepoints stay separate.
    a = treatment_ontology.canonicalize("treated", "100mM NaCl 60 min")
    b = treatment_ontology.canonicalize("treated", "0.1 M sodium chloride 1 hour")
    c = treatment_ontology.canonicalize("treated", "200 mM NaCl 1 h")
    d = treatment_ontology.canonicalize("treated", "100 mM NaCl 24 h")
    assert a == b == treatment_ontology.CanonicalTreatment("salt", "100 mM", "1 h"), (a, b)
    assert c == treatment_ontology.CanonicalTreatment("salt", "200 mM", "1 h"), c
    assert d == treatment_ontology.CanonicalTreatment("salt", "100 mM", "24 h"), d

    # Unicode micro variants merge; zero doses and zero hpi map to control.
    assert treatment_ontology.canonicalize("treated", "10 µM ABA 3h") == (
        treatment_ontology.CanonicalTreatment("aba", "10 uM", "3 h")
    )
    assert treatment_ontology.canonicalize("treated", "10um abscisic acid 3 hours") == (
        treatment_ontology.CanonicalTreatment("aba", "10 uM", "3 h")
    )
    assert treatment_ontology.canonicalize("treated", "0 mM NaCl").is_control
    assert treatment_ontology.canonicalize("treated", "title: 0hpi").is_control
    assert treatment_ontology.canonicalize("other condition", "DMSO").is_control
    assert treatment_ontology.canonicalize("other condition", "CK").is_control
    assert treatment_ontology.canonicalize(
        "other condition", "full day time course, 16h light, 8h dark, 20C"
    ).is_control
    # Additional baseline/control phrases, MS-agar sucrose, zero-nutrient, and effector checks.
    for ctrl_text, study_t in (
        ("Unwounded", "Mechanical wounding response"),
        ("not inoculated", "Botrytis cinerea infection"),
        ("Ground", "Spaceflight transcriptome on ISS"),
        ("plusMg", "Magnesium deficiency response"),
        ("1/2 MS", ""),
        ("pi-sufficient, 200 uM Pi", ""),
        ("SCDY1-treated seedlings under non-saline condition", "Salt stress"),
    ):
        assert treatment_ontology.canonicalize(
            "treated", ctrl_text, study_text=study_t
        ).is_control, (ctrl_text, study_t)
    assert treatment_ontology.canonicalize(
        "treated", "0.5 MS / 0.8% agar / 0.3% sucrose, flg22 1 uM 1 h"
    ) == treatment_ontology.CanonicalTreatment("pamp_elicitor", "1 uM", "1 h")
    assert treatment_ontology.canonicalize("treated", "5 days 0 mM KNO3") == (
        treatment_ontology.CanonicalTreatment("nitrogen_deficiency", "", "120 h")
    )
    # Timepoint unit normalization: 1 d == 24 h, 1 wk == 7 d == 168 h, 1 dpi == 24 hpi.
    assert treatment_ontology.normalize_timepoint("1 d") == ("24 h", False)
    assert treatment_ontology.normalize_timepoint("1.5 days") == ("36 h", False)
    assert treatment_ontology.normalize_timepoint("1 week") == ("168 h", False)
    assert treatment_ontology.normalize_timepoint("1 dpi") == ("24 hpi", False)
    assert lowrep.group_of(
        "rna-seq", qc("SRR1", "A", "S1", treatment="treated", treatment_text="drought 1 d")
    ) == lowrep.group_of(
        "rna-seq", qc("SRR2", "B", "S2", treatment="treated", treatment_text="drought 24 h")
    )
    # Negated stress/treatment phrases map to control, while nutrient deficiencies stay treated.
    for neg in (
        "non-inoculated",
        "no heat",
        "no stress",
        "without salt",
        "not heat-treated",
        "unheated",
        "Col-0 no heat stress",
    ):
        assert treatment_ontology.canonicalize("other condition", neg).is_control, neg
    assert (
        treatment_ontology.canonicalize("treated", "no nitrogen").canonical == "nitrogen_deficiency"
    )
    assert (
        treatment_ontology.canonicalize("treated", "without phosphate").canonical
        == "phosphate_deficiency"
    )
    # Mock/Control fallback titles stay control even when the title also names the study stimulus,
    # while "vs control" or "under the control of" does not flip treated samples to control.
    for fb in ("Mock_heat_rep1", "Control_drought_rep1", "Col-0 mock Pst DC3000"):
        assert treatment_ontology.canonicalize("not stated", "", fallback_text=fb).is_control, fb
    assert (
        treatment_ontology.canonicalize(
            "treated", "", fallback_text="salt-treated vs control"
        ).canonical
        == "salt"
    )
    # Ploidy (2C, 4C nuclei, 8C) and hyphenated alleles (abi1-1C) must not match cold / -1 C.
    for non_temp in ("4C nuclei", "2C nuclei", "8C ploidy", "abi1-1C", "Col-4C"):
        c_nt = treatment_ontology.canonicalize("other condition", non_temp)
        assert c_nt.canonical != "cold" and "-1 C" not in c_nt.dose and "4 C" not in c_nt.dose, (
            non_temp,
            c_nt,
        )
    for real_temp, exp_can, exp_dose in (
        ("4 °C cold", "cold", "4 C"),
        ("at 4C", "cold", "4 C"),
        ("-4C freezing", "cold", "-4 C"),
        ("37C heat", "heat", "37 C"),
    ):
        c_rt = treatment_ontology.canonicalize("treated", real_temp)
        assert (c_rt.canonical, c_rt.dose) == (exp_can, exp_dose), (real_temp, c_rt)
    assert treatment_ontology.canonicalize("treated", "0 mM Pi") == (
        treatment_ontology.CanonicalTreatment("phosphate_deficiency", "", "")
    )
    assert treatment_ontology.canonicalize("treated", "title: 4h | avrRps4") == (
        treatment_ontology.CanonicalTreatment("bacterial_pathogen:pseudomonas_syringae", "", "4 h")
    )
    assert treatment_ontology.canonicalize("other condition", "low_uv").canonical == "uv_radiation"

    # Spaceflight ground controls (KSC ISSES chamber, ecotype ISS-20, UV-sterilized hardware)
    # must not be misclassified as microgravity_spaceflight or uv_radiation.
    assert treatment_ontology.canonicalize(
        "other condition",
        "Col-0 grown for 11 days at Kennedy Space Center (KSC) within the "
        "ISS Environment Simulator (ISSES) Chamber imitating ISS environmental conditions",
    ).is_control
    assert (
        treatment_ontology.canonicalize(
            "other condition",
            "Ws germinated when Black-Out cloth was removed for 4 hours, then re-wrapped in "
            "Black-Out cloth at Kennedy Space Center (KSC) within the ISS Environment Simulator",
        ).canonical
        == "darkness"
    )
    assert (
        treatment_ontology.canonicalize(
            "treated",
            "Col-0 grown for 11 days on the ISS in ambient light",
        ).canonical
        == "microgravity_spaceflight"
    )
    assert (
        treatment_ontology.canonicalize(
            "other condition",
            "Ws wrapped in Black-Out cloth for 11-day growth period on the ISS",
        ).canonical
        == "darkness+microgravity_spaceflight"
    )
    assert (
        treatment_ontology.canonicalize("not stated", "", fallback_text="ISS-20 (9929)").canonical
        == ""
    )
    assert (
        treatment_ontology.canonicalize(
            "treated", "2D clinorotation on UV-sterilized hardware"
        ).canonical
        == "microgravity_spaceflight"
    )
    # Internal title_rules marker ("title lacks the control marker...") must NOT flip to control.
    assert not treatment_ontology.canonicalize(
        "treated", "title lacks the control marker of the study's other titles"
    ).is_control
    assert (
        treatment_ontology.canonicalize(
            "treated", "title lacks the control marker of the study's other titles | HNT"
        ).canonical
        == "other"
    )
    assert treatment_ontology.canonicalize(
        "treated", "title lacks the control marker of the study's other titles | well-watered"
    ).is_control
    # Explicit "control for ..." overrides listed stimuli; 0 uM AlCl3 does not trigger heavy_metal.
    assert treatment_ontology.canonicalize(
        "treated", "title: ABA | control for 3AT, ABA, MV and SA treatments"
    ).is_control
    assert (
        treatment_ontology.canonicalize(
            "treated", "0.5 mM CaCl2 solution (pH 4.5) containing 0 µM AlCl3 for 8 h."
        ).canonical
        == "ph_stress"
    )
    # "acc AL8/78" is an accession, ACC the ethylene precursor.
    assert treatment_ontology.canonicalize("treated", "Aegilops acc AL8/78").canonical != "ethylene"
    assert treatment_ontology.canonicalize("treated", "10 uM ACC").canonical == "ethylene"
    # Underscore-separated terms, ATAC-seq / scATAC / rice / sorghum cases.
    for ctrl in (
        "control_10d",
        "day5_Uninfested",
        "transposase treatment for ATAC-seq",
        "WT",
        "Field grown",
    ):
        assert treatment_ontology.canonicalize("other condition", ctrl).is_control, ctrl
    assert treatment_ontology.canonicalize("other condition", "N-0%").canonical == (
        "nitrogen_deficiency"
    )
    assert treatment_ontology.canonicalize("other condition", "minusP").canonical == (
        "phosphate_deficiency"
    )
    assert treatment_ontology.canonicalize("other condition", "title: 1h | LRFR 1h") == (
        treatment_ontology.CanonicalTreatment("low_light_shade", "", "1 h")
    )
    assert treatment_ontology.canonicalize("other condition", "Striga").canonical == (
        "parasitic_plant"
    )
    assert treatment_ontology.canonicalize(
        "treated",
        "title lacks the control marker of the study's other titles | 1000 ppm carbon dioxide",
    ) == treatment_ontology.CanonicalTreatment("co2_elevation", "1000 ppm", "")

    # Plant age ("14-day-old") is ignored as a treatment timepoint.
    age_salt = treatment_ontology.canonicalize("treated", "14-day-old seedlings, 150mM NaCl 6h")
    assert age_salt == treatment_ontology.CanonicalTreatment("salt", "150 mM", "6 h"), age_salt

    # Non-treatment dose false positives (read counts, buffers, RH%, agar/DMSO) are ignored.
    for noise in (
        "generating 20M clean paired-end reads",
        "sample 17M leaf",
        "8 M LiCl and 1 M Tris buffer",
        "50-70% relative humidity, 1% agar, 0.1% (v/v) DMSO",
    ):
        assert treatment_ontology.normalize_dose(noise) == ("", False), noise
    assert treatment_ontology.normalize_dose("0.3 M sorbitol") == ("300 mM", False)
    assert treatment_ontology.normalize_dose("10% PEG-6000") == ("10%", False)

    # Multi-stress combines deterministically in sorted order; pathogen subterms refine parent.
    m1 = treatment_ontology.canonicalize("treated", "heat stress and drought")
    m2 = treatment_ontology.canonicalize("treated", "drought + high temperature")
    assert m1.canonical == m2.canonical == "drought+heat", (m1, m2)
    pst = treatment_ontology.canonicalize("treated", "Pst DC3000 24hpi")
    assert pst == treatment_ontology.CanonicalTreatment(
        "bacterial_pathogen:pseudomonas_syringae", "", "24 hpi"
    ), pst

    # Single-stress study title resolves a timepoint-only run; multi-stress title does not.
    single = treatment_ontology.canonicalize(
        "treated", "title: 24hpi", study_text="Botrytis cinerea infection of leaves"
    )
    assert single == treatment_ontology.CanonicalTreatment(
        "fungal_pathogen:botrytis_cinerea", "", "24 hpi"
    ), single
    multi = treatment_ontology.canonicalize(
        "treated", "title: 6h", study_text="Response to cold, heat and salt stress"
    )
    assert multi.canonical == "" and multi.timepoint == "6 h", multi

    # lowrep merges canonical spelling/unit variants across studies; collapse='none' keeps doses
    # and timepoints apart, while default collapse='dose-timepoint' merges them per stimulus.
    r1 = qc("SRR1", "A", "S1", treatment="treated", treatment_text="100mM NaCl 1h")
    r2 = qc("SRR2", "B", "S2", treatment="treated", treatment_text="0.1 M sodium chloride 60 min")
    r3 = qc("SRR3", "A", "S3", treatment="treated", treatment_text="200 mM NaCl 1h")
    r4 = qc("SRR4", "A", "S4", treatment="treated", treatment_text="100 mM NaCl 24h")
    assert lowrep.group_of("rna-seq", r1, collapse="none") == lowrep.group_of(
        "rna-seq", r2, collapse="none"
    )
    assert lowrep.group_of("rna-seq", r1, collapse="none") != lowrep.group_of(
        "rna-seq", r3, collapse="none"
    )
    assert lowrep.group_of("rna-seq", r1, collapse="none") != lowrep.group_of(
        "rna-seq", r4, collapse="none"
    )
    assert lowrep.group_of("rna-seq", r1) == lowrep.group_of("rna-seq", r3)
    # Explicit canonical columns in runs-qc take precedence.
    r5 = qc(
        "SRR5",
        "C",
        "S5",
        treatment="treated",
        treatment_text="salt",
        treatment_canonical="salt",
        treatment_dose="100 mM",
        treatment_timepoint="1 h",
    )
    assert lowrep.group_of("rna-seq", r1, collapse="none") == lowrep.group_of(
        "rna-seq", r5, collapse="none"
    )

    # Stimulus-specific peak windows avoid both premature and chronic/senescent timepoints:
    # flg22 (pamp_elicitor) peaks at [1, 6] h, whereas drought peaks at [24, 72] h.
    assert treatment_ontology.peak_window("pamp_elicitor") == (1.0, 6.0)
    assert treatment_ontology.peak_window("drought") == (24.0, 72.0)
    assert treatment_ontology.peak_distance("pamp_elicitor", "3 h") == 0.0
    assert treatment_ontology.peak_distance("pamp_elicitor", "14 d") > 2.0
    assert treatment_ontology.peak_distance("drought", "48 h") == 0.0
    assert treatment_ontology.peak_distance("drought", "1 h") > 2.0

    # --collapse-treatment timepoint selects the stimulus peak window (6h over 15min & 14d),
    # and paper-reported peak_effect="yes" overrides the heuristic peak window.
    tc_rows = [
        qc("SRR1", "A", "S1", treatment="treated", treatment_text="flg22 15 min"),
        qc("SRR2", "A", "S2", treatment="treated", treatment_text="flg22 3 h"),
        qc("SRR3", "A", "S3", treatment="treated", treatment_text="flg22 6 h"),
        qc("SRR4", "A", "S4", treatment="treated", treatment_text="flg22 14 d"),
    ]
    kept_tp, _ = lowrep.subset(
        "rna-seq", sheet_of(tc_rows), tc_rows, limit=1, collapse_treatment="timepoint"
    )
    assert [r["sample_id"] for r in kept_tp] == ["A_SRR3"], kept_tp  # 6 h beats 14 d senescence
    tc_paper = [dict(r) for r in tc_rows]
    tc_paper[1]["peak_effect"] = "yes"  # paper explicitly reported 3 h as peak DEG count
    kept_paper, _ = lowrep.subset(
        "rna-seq", sheet_of(tc_paper), tc_paper, limit=1, collapse_treatment="timepoint"
    )
    assert [r["sample_id"] for r in kept_paper] == ["A_SRR2"], kept_paper

    # Default collapse_treatment='dose-timepoint' picks highest dose within the peak window
    # (200 mM 6h beats both 50 mM 6h and 200 mM 14d chronic/senescent).
    dt_rows = [
        qc("SRR1", "A", "S1", treatment="treated", treatment_text="50 mM NaCl 6 h"),
        qc("SRR2", "A", "S2", treatment="treated", treatment_text="200 mM NaCl 6 h"),
        qc("SRR3", "A", "S3", treatment="treated", treatment_text="200 mM NaCl 14 d"),
    ]
    kept_dt, _ = lowrep.subset("rna-seq", sheet_of(dt_rows), dt_rows, limit=1)
    assert [r["sample_id"] for r in kept_dt] == ["A_SRR2"], kept_dt

    # Herbicide split, bioactive chemical_inhibitor retention, selection_marker, and
    # unhelpful / weird treatment exclusion (with --exclude-weird-treatment default True).
    assert treatment_ontology.canonicalize("treated", "Glyphosate").canonical == "herbicide"
    assert treatment_ontology.canonicalize("treated", "Mesotrione").canonical == "herbicide"
    assert treatment_ontology.canonicalize("treated", "Basta").canonical == "herbicide"
    assert (
        treatment_ontology.canonicalize("not stated", "", fallback_text="Basta-1 (9619)").canonical
        == ""
    )
    assert (
        treatment_ontology.canonicalize("treated", "50 uM antimycin A").canonical
        == "chemical_inhibitor"
    )
    assert (
        treatment_ontology.canonicalize("treated", "kanamycin selection").canonical
        == "selection_marker"
    )
    assert (
        treatment_ontology.canonicalize(
            "not stated", "", study_text="Arabidopsis trehalose-6-phosphate synthase1 (tps1) mutant"
        ).canonical
        == ""
    )

    filt_rows = [
        qc("SRR1", "A", "S1", treatment="treated", treatment_text="Glyphosate 1 mM"),
        qc("SRR2", "A", "S2", treatment="treated", treatment_text="50 uM antimycin A"),
        qc("SRR3", "A", "S3", treatment="treated", treatment_text="10 uM Dexamethasone"),
        qc("SRR4", "A", "S4", treatment="treated", treatment_text="kanamycin"),
        qc("SRR5", "A", "S5", treatment="treated", treatment_text="circadian time course"),
        qc("SRR6", "A", "S6", treatment="treated", treatment_text="opaque_code_XYZ"),
        qc("SRR7", "A", "S7", treatment="treated", treatment_text="Spaceflight on ISS"),
        qc("SRR8", "A", "S8", treatment="treated", treatment_text="Dark grown, Spaceflight"),
    ]
    kept_default, counts_default = lowrep.subset("rna-seq", sheet_of(filt_rows), filt_rows)
    assert {r["sample_id"] for r in kept_default} == {"A_SRR1", "A_SRR2"}, kept_default
    assert counts_default["excluded_treatment_rows"] == 6, counts_default

    kept_weird, counts_weird = lowrep.subset(
        "rna-seq", sheet_of(filt_rows), filt_rows, exclude_weird=False
    )
    assert {r["sample_id"] for r in kept_weird} == {
        "A_SRR1",
        "A_SRR2",
        "A_SRR7",
        "A_SRR8",
    }, kept_weird
    assert counts_weird["excluded_treatment_rows"] == 4, counts_weird

    # filter_candidates marks builder candidates identically and respects exclude_weird.
    cands = [
        SimpleNamespace(
            reason="",
            sample=SimpleNamespace(treatment_canonical="herbicide"),
        ),
        SimpleNamespace(
            reason="",
            sample=SimpleNamespace(treatment_canonical="chemical_inhibitor"),
        ),
        SimpleNamespace(
            reason="",
            sample=SimpleNamespace(treatment_canonical="inducible_chemical"),
        ),
        SimpleNamespace(
            reason="",
            sample=SimpleNamespace(treatment_canonical="microgravity_spaceflight"),
        ),
    ]
    dropped = treatment_ontology.filter_candidates(cands, exclude_weird=True)
    assert dropped == 2 and cands[0].reason == "" and cands[1].reason == ""
    assert "unhelpful" in cands[2].reason and "weird" in cands[3].reason
    cands_keep_weird = [
        SimpleNamespace(
            reason="",
            sample=SimpleNamespace(treatment_canonical="microgravity_spaceflight"),
        ),
    ]
    assert treatment_ontology.filter_candidates(cands_keep_weird, exclude_weird=False) == 0

    # CLI flags: treatment/ecotype exclusions default to False in build (preserve full sheets)
    # and True in low-replicate.
    parser = argparse.ArgumentParser()
    sheets_cli.configure(parser)
    b_default = parser.parse_args(
        ["build", "--workflow", "rna-seq", "--species", "Arabidopsis_thaliana", "--out", "o"]
    )
    b_excl = parser.parse_args(
        [
            "build",
            "--workflow",
            "rna-seq",
            "--species",
            "Arabidopsis_thaliana",
            "--out",
            "o",
            "--exclude-unhelpful-treatment",
            "--exclude-weird-treatment",
            "--exclude-ecotypes",
            "--exclude-whole-plant",
            "--exclude-unstated-tissue",
            "--exclude-unnamed-mutants",
        ]
    )
    l_default = parser.parse_args(
        [
            "low-replicate",
            "--workflow",
            "rna-seq",
            "--sheet",
            "s.tsv",
            "--runs-qc",
            "q.tsv",
            "--out",
            "o.tsv",
        ]
    )
    l_no = parser.parse_args(
        [
            "low-replicate",
            "--workflow",
            "rna-seq",
            "--sheet",
            "s.tsv",
            "--runs-qc",
            "q.tsv",
            "--out",
            "o.tsv",
            "--no-exclude-weird-treatment",
            "--no-exclude-whole-plant",
            "--no-exclude-unnamed-mutants",
        ]
    )
    assert b_default.exclude_unhelpful_treatment is False
    assert b_default.exclude_weird_treatment is False
    assert b_default.exclude_ecotypes is False
    assert b_default.exclude_whole_plant is False
    assert b_default.exclude_unstated_tissue is False
    assert b_default.exclude_unnamed_mutants is False
    assert b_excl.exclude_unhelpful_treatment is True
    assert b_excl.exclude_weird_treatment is True
    assert b_excl.exclude_ecotypes is True
    assert b_excl.exclude_whole_plant is True
    assert b_excl.exclude_unstated_tissue is True
    assert b_excl.exclude_unnamed_mutants is True
    assert l_default.exclude_weird_treatment is True and l_no.exclude_weird_treatment is False
    assert l_default.exclude_whole_plant is True and l_no.exclude_whole_plant is False
    assert l_default.exclude_unnamed_mutants is True and l_no.exclude_unnamed_mutants is False

    # Paper-reported peak_effect="yes" on a good-quality multi-run BioSample beats a non-peak
    # single-run BioSample when collapsing treatments.
    peak_tier_rows = [
        qc(
            "SRR1",
            "A",
            "S1",
            treatment="treated",
            treatment_text="50 mM NaCl 6 h",
            base_count="1200000000",
            gene_fraction="0.9",
        ),
        qc(
            "SRR2",
            "B",
            "S2",
            treatment="treated",
            treatment_text="100 mM NaCl 3 h",
            base_count="600000000",
            gene_fraction="0.9",
            peak_effect="yes",
        ),
        qc(
            "SRR3",
            "B",
            "S2",
            treatment="treated",
            treatment_text="100 mM NaCl 3 h",
            base_count="600000000",
            gene_fraction="0.9",
            peak_effect="yes",
        ),
    ]
    peak_sheet = [{**row, "species": "Arabidopsis_thaliana"} for row in sheet_of(peak_tier_rows)]
    kept_pk, _ = lowrep.subset("rna-seq", peak_sheet, peak_tier_rows, limit=1)
    assert {r["sample_id"] for r in kept_pk} == {"B_SRR2", "B_SRR3"}, kept_pk

    # --exclude-ecotypes / --no-exclude-ecotypes defaults to True across build and low-replicate.
    eco_rows = [
        qc("SRR1", "A", "S1"),  # reference
        qc(
            "SRR2",
            "A",
            "S2",
            genotype="mutant / transgenic",
            genotype_class="mutant / transgenic",
            genotype_text="abi5-1",
        ),
        qc(
            "SRR3",
            "A",
            "S3",
            genotype="other accession / cultivar",
            genotype_class="other accession / cultivar",
            genotype_text="Ler-0",
        ),
    ]
    kept_eco_def, counts_eco_def = lowrep.subset("rna-seq", sheet_of(eco_rows), eco_rows)
    assert {r["sample_id"] for r in kept_eco_def} == {"A_SRR1", "A_SRR2"}, kept_eco_def
    assert counts_eco_def["excluded_ecotype_rows"] == 1, counts_eco_def
    kept_eco_all, counts_eco_all = lowrep.subset(
        "rna-seq", sheet_of(eco_rows), eco_rows, exclude_ecotypes=False
    )
    assert {r["sample_id"] for r in kept_eco_all} == {"A_SRR1", "A_SRR2", "A_SRR3"}, kept_eco_all
    assert counts_eco_all["excluded_ecotype_rows"] == 0, counts_eco_all

    eco_cands = [
        SimpleNamespace(reason="", genotype_class="reference", sample=None),
        SimpleNamespace(reason="", genotype_class="other accession / cultivar", sample=None),
    ]
    assert classify.filter_ecotypes(eco_cands, exclude=True) == 1
    assert eco_cands[0].reason == "" and "ecotype" in eco_cands[1].reason
    l_no_eco = parser.parse_args(
        [
            "low-replicate",
            "--workflow",
            "rna-seq",
            "--sheet",
            "s.tsv",
            "--runs-qc",
            "q.tsv",
            "--out",
            "o.tsv",
            "--no-exclude-ecotypes",
        ]
    )
    assert l_default.exclude_ecotypes is True and l_no_eco.exclude_ecotypes is False

    # Tissue exclusion: 'whole plant' and 'not stated' are excluded by default in lowrep & build.
    tis_rows = [
        qc("SRR1", "A", "S1", tissue="leaf"),
        qc("SRR2", "A", "S2", tissue="seedling"),
        qc("SRR3", "A", "S3", tissue="whole plant"),
        qc("SRR4", "A", "S4", tissue="not stated"),
        # a liverwort's thallus is one tissue, not a mixture of organs
        qc("SRR5", "A", "S5", tissue="whole plant", tissue_po="PO:0030027"),
    ]
    kept_tis, counts_tis = lowrep.subset("rna-seq", sheet_of(tis_rows), tis_rows)
    assert {r["sample_id"] for r in kept_tis} == {"A_SRR1", "A_SRR2", "A_SRR5"}, kept_tis
    assert counts_tis["excluded_tissue_rows"] == 2, counts_tis
    tis_cands = [
        SimpleNamespace(reason="", sample=SimpleNamespace(tissue="leaf")),
        SimpleNamespace(reason="", sample=SimpleNamespace(tissue="whole plant")),
        SimpleNamespace(reason="", sample=SimpleNamespace(tissue="not stated")),
    ]
    assert classify.filter_tissues(tis_cands) == 2
    assert tis_cands[0].reason == ""
    assert tis_cands[1].reason == "excluded tissue (whole plant)"
    assert tis_cands[2].reason == "excluded tissue (not stated)"

    # Mutant key normalization merges fragmented spellings while preserving allele numbers.
    assert classify.normalize_mutant_key("ddm1 mutant | Col-0") == "ddm1"
    assert classify.normalize_mutant_key("ddm1-/-") == "ddm1"
    assert classify.normalize_mutant_key("hda9-1(SALK_007123)") == "hda9-1"
    assert classify.normalize_mutant_key("hda9-1 | Columbia") == "hda9-1"
    assert classify.normalize_mutant_key("atxr5/atxr6 mutant | Col0") == "atxr5 atxr6"
    assert classify.normalize_mutant_key("atxr5; atxr6") == "atxr5 atxr6"
    assert classify.normalize_mutant_key("npr1-1") != classify.normalize_mutant_key("npr1-2")
    assert classify.normalize_mutant_key("LYK4 OE") == "lyk4 oe"
    assert classify.normalize_mutant_key("LYK4 overexpression | Col-0") == "lyk4 oe"
    assert classify.normalize_mutant_key("LYK4-OX") == "lyk4 oe"
    assert classify.normalize_mutant_key("lyk4 mutant | Col-0") == "lyk4"
    assert classify.normalize_mutant_key("overexpression line | Col-0") == ""
    assert classify.normalize_mutant_key("spx4-2 | Col-4 | Col-4") == "spx4-2"
    assert classify.normalize_mutant_key("var1-1 | Columbia (Col) | Columbia (Col)") == "var1-1"
    assert classify.normalize_mutant_key("VaNAC17-OE | Arabidopsis thaliana") == "vanac17 oe"
    assert classify.normalize_mutant_key("col3-1 | Col-0") == "col3-1"
    assert classify.normalize_mutant_key("mutant | isolate: Arabidopsis sample") == ""
    # Overridden mutant notes normalize across studies while boilerplate-only notes stay per-study.
    ov_a = qc(
        "SRR1",
        "A",
        "S1",
        genotype_class="mutant / transgenic",
        genotype_note="metadata review: npr1-1 mutant",
    )
    ov_b = qc(
        "SRR2",
        "B",
        "S2",
        genotype_class="mutant / transgenic",
        genotype_note="genotype: mutant / transgenic (npr1-1 mutant)",
    )
    assert (
        lowrep.genotype_key(ov_a)
        == lowrep.genotype_key(ov_b)
        == (
            "mutant / transgenic",
            "npr1-1",
        )
    )
    alias_a = qc(
        "SRR3",
        "A",
        "S3",
        genotype_class="mutant / transgenic",
        genotype_note="genotype: mutant / transgenic (named in the sample alias)",
    )
    alias_b = qc(
        "SRR4",
        "B",
        "S4",
        genotype_class="mutant / transgenic",
        genotype_note="genotype: mutant / transgenic (named in the sample alias)",
    )
    assert lowrep.genotype_key(alias_a) != lowrep.genotype_key(alias_b)

    # Standalone lowrep excludes unresolved genotypes & treatments by default; opt-in via flag.
    unres_rows = [
        qc("SRR1", "A", "S1"),  # clean reference + control
        qc("SRR2", "A", "S2", genotype_class="not stated", genotype="not stated"),
        qc(
            "SRR3",
            "A",
            "S3",
            genotype_class="wild type, accession not stated",
            genotype="wild type, accession not stated",
        ),
        qc(
            "SRR4",
            "A",
            "S4",
            genotype_class=classify.UNCERTAIN,
            genotype_note="title suggests mutant",
        ),
        qc("SRR5", "A", "S5", treatment="not stated", treatment_text=""),
        qc("SRR6", "A", "S6", treatment="treated", treatment_text="title: 6h"),
    ]
    kept_u, counts_u = lowrep.subset("rna-seq", sheet_of(unres_rows), unres_rows)
    assert [r["sample_id"] for r in kept_u] == ["A_SRR1"], kept_u
    assert counts_u["excluded_unstated_genotype_rows"] == 3, counts_u
    assert counts_u["excluded_unstated_treatment_rows"] == 2, counts_u
    l_allow = parser.parse_args(
        [
            "low-replicate",
            "--workflow",
            "rna-seq",
            "--sheet",
            "s.tsv",
            "--runs-qc",
            "q.tsv",
            "--out",
            "o.tsv",
            "--allow-unstated-metadata",
        ]
    )
    assert l_default.allow_unstated_metadata is False and l_allow.allow_unstated_metadata is True

    # Neutral reporter lines merge into reference in lowrep; unnamed mutants are excluded.
    mut_rows = [
        qc(
            "SRR1",
            "A",
            "S1",
            genotype="mutant / transgenic",
            genotype_class="mutant / transgenic",
            genotype_text="ddm1 mutant | Col-0",
        ),
        qc(
            "SRR2",
            "B",
            "S2",
            genotype="mutant / transgenic",
            genotype_class="mutant / transgenic",
            genotype_text="ddm1-/-",
        ),
        qc(
            "SRR3",
            "C",
            "S3",
            genotype="mutant / transgenic",
            genotype_class="mutant / transgenic",
            genotype_text="PET111:GFP | Col-0",
        ),
        qc(
            "SRR4",
            "D",
            "S4",
            genotype="mutant / transgenic",
            genotype_class="mutant / transgenic",
            genotype_text="",
        ),
        qc(
            "SRR5",
            "E",
            "S5",
            genotype="mutant / transgenic",
            genotype_class="mutant / transgenic",
            genotype_text="mutant",
        ),
    ]
    assert (
        lowrep.genotype_key(mut_rows[0])
        == lowrep.genotype_key(mut_rows[1])
        == (
            "mutant / transgenic",
            "ddm1",
        )
    )
    assert lowrep.genotype_key(mut_rows[2]) == ("reference",)
    kept_mut, counts_mut = lowrep.subset("rna-seq", sheet_of(mut_rows), mut_rows, limit=3)
    assert {r["sample_id"] for r in kept_mut} == {"A_SRR1", "B_SRR2", "C_SRR3"}, kept_mut
    assert counts_mut["excluded_unnamed_mutant_rows"] == 2, counts_mut
    # The build's `unnamed_mutant` label (which also read titles) decides when present.
    labelled = [
        {**mut_rows[3], "unnamed_mutant": ""},
        {**mut_rows[4], "unnamed_mutant": "yes"},
    ]
    kept_lab, counts_lab = lowrep.subset("rna-seq", sheet_of(labelled), labelled, limit=3)
    assert {r["sample_id"] for r in kept_lab} == {"D_SRR4"}, kept_lab
    assert counts_lab["excluded_unnamed_mutant_rows"] == 1, counts_lab

    # Unnamed mutants escalate to paper lookup (unstated_pool & needs_escalation).
    unnamed_cand = SimpleNamespace(
        run={"run_accession": "SRR99"},
        reason="",
        genotype_class="mutant / transgenic",
        genotype_note="",
        sample=SimpleNamespace(
            genotype_text="",
            tissue="leaf",
            treatment="control / untreated",
            treatment_canonical="control",
        ),
    )
    assert adjudicate.unstated_pool([unnamed_cand]) == {"SRR99"}
    # A mutant its sample title names is resolved, so it is not sent for review.
    titled = SimpleNamespace(
        **{
            **vars(unnamed_cand),
            "run": {"run_accession": "SRR98", "sample_title": "Mutant ZmNFYA1"},
        }
    )
    assert adjudicate.unstated_pool([titled]) == set()
    # The tissue scope: unresolved tissue or unnamed mutant, not other unstated fields.
    no_tissue = SimpleNamespace(
        **{
            **vars(titled),
            "run": {"run_accession": "SRR97"},
            "genotype_class": "not stated",
            "sample": SimpleNamespace(**{**vars(titled.sample), "tissue": "not stated"}),
        }
    )
    no_genotype = SimpleNamespace(
        **{**vars(no_tissue), "run": {"run_accession": "SRR96"}, "sample": titled.sample}
    )
    assert adjudicate.tissue_pool([unnamed_cand, titled, no_tissue, no_genotype]) == {
        "SRR99",
        "SRR97",
    }
    assert adjudicate.needs_escalation(
        {"decision": "keep", "genotype_class": "mutant / transgenic", "reason": "mutant line"},
        "rna-seq",
    )
    assert not adjudicate.needs_escalation(
        {"decision": "keep", "genotype_class": "mutant / transgenic", "reason": "abi5-7 mutant"},
        "rna-seq",
    )
    print("PASS canonical treatments: ontology, SI doses, timepoints, and dose-aware lowrep")


def check_peco_terms() -> None:
    """Every treatment slug names a current PECO term (issue #50: the ids were unchecked, and
    51 of 56 named other or obsolete terms, e.g. heat -> cold temperature exposure)."""
    terms = treatment_ontology.peco_terms()
    assert len(terms) > 400, len(terms)
    for rule in treatment_ontology.load_rules():
        assert rule.peco in terms, (rule.id, rule.peco)
    names = {rule.id: terms[rule.peco] for rule in treatment_ontology.load_rules()}
    assert names["heat"] == "high temperature exposure", names["heat"]
    assert names["cold"] == "cold temperature exposure", names["cold"]
    assert names["salt"] == "sodium chloride exposure", names["salt"]
    assert names["auxin"] == "auxin exposure", names["auxin"]
    broader = {rule.id for rule in treatment_ontology.load_rules() if rule.peco_broader}
    assert "strigolactone" in broader and "heat" not in broader, broader
    peco = treatment_ontology.peco
    assert peco("drought+heat") == "PECO:0007404+PECO:0007173", peco("drought+heat")
    assert peco("bacterial_pathogen:pseudomonas_syringae") == "PECO:0007246"
    assert peco("control") == treatment_ontology.PECO_CONTROL
    assert terms[treatment_ontology.PECO_CONTROL] == "control exposure"
    for value in ("", "other", "not stated", "uncertain", "drought+unknown_slug"):
        assert peco(value) == "", (value, peco(value))
    print("PASS peco terms")


def main() -> None:
    check_peco_terms()
    check_order()
    check_groups()
    check_units()
    check_dap()
    check_merge_groups()
    # The treatment patterns themselves, without the cached model answers that come first in
    # builds (data/normalized/treatment.tsv; checked in verify_sheets_rna).
    with mock.patch.object(
        treatment_ontology, "NORMALIZED_PATH", treatment_ontology.NORMALIZED_PATH.with_name("none")
    ):
        treatment_ontology.normalized.cache_clear()
        try:
            check_canonical_treatments()
        finally:
            treatment_ontology.normalized.cache_clear()


if __name__ == "__main__":
    main()
