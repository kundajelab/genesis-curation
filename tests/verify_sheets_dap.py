"""DAP-seq sheet building, offline: DAP wording, control words, automatic and declared pairing,
split mates, layout rules, the read-length probe and an end-to-end build from recorded ENA
responses (tests/fixtures/sheets-dap)."""

from __future__ import annotations

import gzip
import tempfile
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

from helpers import rejects

from genesis_curation.sheets import classify, dap, lowrep, pairing, probes, species
from genesis_curation.sheets.archives import Archive, Sample
from genesis_curation.sheets.pairing import Catalog, Library, StudyRule
from genesis_curation.sheets.tables import load_runs_qc, load_sheet, read_tsv

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "sheets-dap"
AT = species.load("Arabidopsis_thaliana")
OS = species.load("Oryza_sativa")


def check_replicate_group() -> None:
    # Runs of one replicate sequenced twice share a group (PRJNA550273); other labels do not.
    group = pairing.replicate_group
    assert group("PRJ1", "GST-MSD1_75bp_rep1") == group("PRJ1", "GST-MSD1_100bp_rep1")
    assert group("PRJ1", "GST-MSD1_100bp_rep1") == "PRJ1_GST_MSD1_rep1"
    assert group("PRJ1", "GST-MSD1_75bp_rep1") != group("PRJ1", "GST-MSD1_75bp_rep2")
    assert group("PRJ1", "HSFA1b") != group("PRJ1", "HSFA1b_37")  # 37 C is a condition
    assert group("PRJ1", "PLT3_DAP_IM_rep2") != group("PRJ1", "PLT3_DAP_SAM_rep2")
    assert group("PRJ1", "awn1_L001") == group("PRJ1", "awn1_L002") != group("PRJ1", "awn1_input")
    print("PASS replicate_group joins re-sequenced runs of one replicate only")


def check_merge_group() -> None:
    # One TF in one study, whatever the replicate or read length (PRJNA550273, PRJNA856673).
    group = pairing.merge_group
    msd1 = {group("PRJ1", f"GST-MSD1_{n}bp_rep{r}") for n in (75, 100) for r in (1, 2, 3)}
    assert msd1 == {"PRJ1_GST_MSD1"}, msd1
    assert group("PRJ1", "ADABI5-1_R1") == group("PRJ1", "ADABI5-2_R1") == "PRJ1_ADABI5"
    assert group("PRJ1", "MYB67 replicate 2") == group("PRJ1", "MYB67 replicate 1") == "PRJ1_MYB67"
    assert group("PRJ1", "NAC103-Halo, DAP, rep1") == "PRJ1_NAC103_Halo_DAP"
    assert group("PRJ1", "WRKY1 DAP-2") == group("PRJ1", "WRKY1 DAP-1") == "PRJ1_WRKY1_DAP"
    # A TF's number, a condition, a tissue, another study or a line name are kept apart.
    assert group("PRJ1", "MYC2_rep1") != group("PRJ1", "MYC3_rep1")
    assert group("PRJ1", "HSFA1b") != group("PRJ1", "HSFA1b_37")
    assert group("PRJ1", "PLT3_DAP_IM_rep2") != group("PRJ1", "PLT3_DAP_SAM_rep2")
    assert group("PRJ1", "SbBES1 rep1") != group("PRJ2", "SbBES1 rep1")
    assert group("PRJ1", "1301_WOX11_2") == "PRJ1_1301_WOX11"
    # Brackets split words too (PRJNA739488), so replicates still merge and names stay safe.
    wt = {group("PRJ1", f"ZmO2_DAP_Seq_endosperm_from_WT_(replicate_{r})") for r in (1, 2)}
    assert wt == {"PRJ1_ZmO2_DAP_Seq_endosperm_from_WT"}, wt
    assert group("PRJ1", "GST_OsHSFA4d_DAPseq_(CRX1621361_CRA024613)") == (
        "PRJ1_GST_OsHSFA4d_DAPseq"
    )
    # An accession, a technical replicate's letter or a pull-down's number is no experiment.
    for one, two, name in (
        ("SEP1_1 (CRX2241107)", "SEP1_2 (CRX2241109)", "SEP1"),
        ("NIGT2-1 (CRX1775009 CRA026752)", "NIGT2-2 (CRX1775010 CRA026752)", "NIGT2"),
        ("AtBIM1-DAP-ip1 (CRX2780739)", "AtBIM1-DAP-ip2 (CRX2780740)", "AtBIM1_DAP_ip"),
        ("SlGATA6_ip1", "SlGATA6_ip2", "SlGATA6_ip"),
        (
            "IDD7 library from biological replicate 2, technical replicate A",
            "IDD7 library from biological replicate 4, technical replicate B",
            "IDD7_library_from_biological",
        ),
    ):
        assert group("PRJ1", one) == group("PRJ1", two) == f"PRJ1_{name}", (one, two)
    assert group("PRJ1", "SEP1_1 (CRX2241107)") != group("PRJ1", "SEP3_1 (CRX2241108)")
    assert group("PRJ1", "MpBES1-DAP-ip1") != group("PRJ1", "MpBIM1-DAP-ip1")
    # Adam He's report (2026-12-21): replicates told apart only by an accession (PRJDB45489),
    # O'Malley `col_a`/`col_b` (not `colamp`), PRJNA817215 `_p1`/`_p2`; elsewhere a letter
    # and digit suffix stays.
    assert group("PRJDB45489", "Rep1 (CRX2804437)") == group("PRJDB45489", "Rep2 (CRX2804438)")
    assert group("PRJDB45489", "Rep1 (SAMC7674593)") == "PRJDB45489"
    # r1/r2 were replicates before this rule; their released names stay.
    assert (
        group("PRJNA817215", "ps-bZIP2..ph-bZIP9_Col..h-B_r1")
        == "PRJNA817215_ps_bZIP2_ph_bZIP9_Col_h_B"
    )
    assert group("PRJNA257556", "ABI3VP1_tnt.FUS3_col_a") == group(
        "PRJNA257556", "ABI3VP1_tnt.FUS3_col_b"
    )
    assert group("PRJNA257556", "ABI3VP1_tnt.FUS3_col_a") != group(
        "PRJNA257556", "ABI3VP1_tnt.FUS3_colamp_a"
    )
    p1, p2 = (group("PRJNA817215", f"ps-bZIP11..ph-bZIP10_Col..h-B_p{n}") for n in (1, 2))
    assert p1 == p2 and p1 != group("PRJNA817215", "ps-bZIP11..ph-bZIP10_Col..h-B_o")
    assert group("PRJ1", "AtMYB2_s1") != group("PRJ1", "AtMYB2_s2")
    # A GFP pull-down is a control, whatever the file extension left in its label.
    assert pairing.is_control("GFP-1.fq") and pairing.is_control("GFP-2.fastq")
    assert not pairing.is_control("ZmEREB97-1.fq")
    # Nor does the archive's accession make it a protein (PRJDB37124).
    assert pairing.is_control("GFP-1 (CRX1775007 CRA026752)")
    assert not pairing.is_control("NIGT2-1 (CRX1775009 CRA026752)")
    # JGI multiDAP: one TF on one gDNA on several plates (and a re-pooled well) is one
    # experiment; another TF, or the same TF on another genotype, is not.
    plates = {
        group("PRJNA1177481", f"AL1G11460.t1_A_thaliana_Col-0_{well}")
        for well in (
            "DAPi712A10-ORGi5005-96P247",
            "DAPi709A10-ORGi5005-96P354",
            "DAPi710A10-ORGi5005-96P151-repool",
        )
    }
    assert plates == {"PRJNA1177481_AL1G11460_t1_A_thaliana_Col"}, plates
    assert group("PRJ1", "AL1G11460.t1_A_thaliana_Col-0_DAPi712A10-ORGi5005-96P247") != group(
        "PRJ1", "AL1G23550.t1_A_thaliana_Col-0_DAPi712A10-ORGi5005-96P247"
    )
    assert group("PRJ1", "X.t1_O_sativa_Nipponbare_DAPi712A10-ORGi5010-96P247") != group(
        "PRJ1", "X.t1_O_sativa_Kitaake_DAPi712A10-ORGi5010-96P247"
    )
    # replicate_group still keeps each plate's library apart.
    assert pairing.replicate_group(
        "PRJ1", "X_DAPi712A10-ORGi5005-96P247"
    ) != pairing.replicate_group("PRJ1", "X_DAPi709A10-ORGi5005-96P354")
    print("PASS merge_group joins an experiment's replicates and re-sequenced runs")


def check_maize_controls() -> None:
    # Maize controls (2026-12-11): a tag on a plasmid backbone or on a named inbred's DNA,
    # and "CK" (check) as a whole label; a protein named CK2 or a CKX gene is not one.
    for label in ("pUC57-Halo, repeat 3", "GST-B73", "GST-Mo17", "CK-1", "CK", "pIX-HALO"):
        assert pairing.is_control(label), label
    for label in ("CK2", "ZmCKX1", "BZIP10", "GI2-1", "GST-MSD1_75bp_rep1", "s2023-B73"):
        assert not pairing.is_control(label), label
    print("PASS controls: tags on backbones or inbred DNA, and CK; proteins are not")


def check_wording() -> None:
    for text in ("HY5 DAP-seq", "WRKY1 DAP-1", "DAPseq_GUS", "LFY ampDAP-seq", "seq-DAP-seq"):
        assert dap.names_dap(text), text
    for text in ("Col-0 endosperm 7 DAP rep 3", "R1_84DAP_I", "seed_DAP6", "at_6_dap_1"):
        assert not dap.names_dap(text), text  # days after pollination
    for text in ("dark-adapted", "DAPI staining", "multiDAP sequencing"):
        assert not dap.names_dap(text), text
    strategies = {"OTHER"}
    run = {
        "experiment_title": "NextSeq 500 sequencing: WT rep 1 5GRO-seq",
        "library_strategy": "OTHER",
    }
    assert dap.assay_reason(run, strategies) == "not DAP-seq (5GRO-seq)"
    run = {"experiment_title": "HiSeq X Ten sequencing: Input AthDNAc", "library_strategy": "OTHER"}
    assert dap.assay_reason(run, strategies) == ""  # an instrument name is not an assay
    run = {"experiment_title": "NAC103-GFP, input, rep1", "library_strategy": "ChIP-Seq"}
    assert dap.assay_reason(run, strategies) == "not DAP-seq (ChIP-Seq)"
    for name in ("Cuttag", "CUT&Tag", "cut-and-run", "CUTnRUN"):
        run = {"experiment_title": f"{name} run of IgG in fruit", "library_strategy": "OTHER"}
        assert dap.assay_reason(run, strategies) == f"not DAP-seq ({name})", name
        assert classify.ATAC_ASSAY.search(f"{name} run of IgG in fruit"), name
    run = {"experiment_title": "DAP-seq of cut stems, run 2", "library_strategy": "OTHER"}
    assert dap.assay_reason(run, strategies) == ""
    # genomic DNA from another cultivar is not the reference genotype (rice ZH11, Kitaake)
    rule = StudyRule("PRJNA1")
    assert dap.genotype(OS, rule, {"cultivar": "Zhonghua 11"}) == "Zhonghua 11"
    assert dap.genotype(OS, rule, {"cultivar": "Nipponbare"}) == "Nipponbare"
    assert dap.genotype(OS, rule, {"cultivar": "missing"}) == "unknown"
    for filler in (
        *("mising", "Oryza sativa", "japonica", "not applicable", "N/A", "wild type"),
        *("Oryza sativa L. spp. japonica", "Oryza sativa L.", "inbred line"),
    ):
        assert dap.genotype(OS, rule, {"cultivar": filler}) == "unknown", filler
    assert dap.genotype(OS, rule, {"ecotype": "missing", "cultivar": "China 45"}) == "China 45"
    named = "Oryza sativa L. cv. Kitaake"  # the species' name and a line
    assert dap.genotype(OS, rule, {"cultivar": named}) == named
    assert dap.genotype_class("zmros1ab mutant", "B73") == "mutant / transgenic"
    print("PASS DAP wording and other assays")


def check_controls() -> None:
    for label in (
        "PIX-HALO",
        "pHALO_Sb_1",
        "pIXHALO_Col-B_b",
        "GFP_DAP_IM_rep2",
        "NAC103-Halo, input",
        "empty vector replicate 1",
        "bead-only rep 1",
        "DAPseq_GUS",
        "AtInput",
        "no bait protein (empty) DAP-seq",
    ):
        assert pairing.is_control(label), label
    for label in (
        "NAC103-Halo, DAP, rep2",
        "Halo-awn1",
        "GST-MSD1 rep 2",
        "DAP-bHLH99",
        "repeat 1",
    ):
        assert not pairing.is_control(label), label
    assert pairing.replicate("MYB67 replicate 2") == "2"
    assert pairing.replicate("SbBES1_1") == "1"
    assert pairing.names("GSM5958417 lib_8") == set()  # accessions and numbers name nothing
    print("PASS control words")


def run(accession: str, title: str, **values: str) -> dict[str, str]:
    base = {
        "run_accession": accession,
        "experiment_title": f"NextSeq 500 sequencing: {title}",
        "scientific_name": "Arabidopsis thaliana",
        "library_layout": "PAIRED",
        "read_count": "5000000",
        "instrument_model": "NextSeq 500",
    }
    return base | values


def check_pairing() -> None:
    runs = [
        run("SRR1", "MYC2_rep1", instrument_model="HiSeq 2500"),
        run("SRR2", "MYC4_rep1", instrument_model="NovaSeq 6000"),
        run("SRR3", "Input DNAa_rep1", instrument_model="HiSeq 2500"),
        run("SRR4", "Input DNAa_rep2", instrument_model="HiSeq 2500"),
        run("SRR5", "Input DNAb", instrument_model="NovaSeq 6000"),
    ]
    units = {u.label: u for u in pairing.assign(runs, StudyRule("PRJNA1"))}
    assert units["MYC2_rep1"].control == "Input DNAa_rep1", units["MYC2_rep1"]
    assert units["MYC4_rep1"].control == "Input DNAb"  # sequenced in the same batch
    assert units["Input DNAb"].role == "control"
    declared = pairing.catalog().rule("PRJNA649293")
    units = {u.label: u for u in pairing.assign(runs, declared)}
    assert units["MYC2_rep1"].pairing == "declared"
    # Mates uploaded as two single-end runs: read 2 is left out, read 1 stays single-end.
    runs = [
        run("SRR10", "MwMYB1"),
        run("SRR12", "Input2", library_layout="SINGLE", read_count="46570824"),
        run("SRR13", "Input1", library_layout="SINGLE", read_count="46570824"),
    ]
    units = {u.run["run_accession"]: u for u in pairing.assign(runs, StudyRule("PRJNA2"))}
    assert units["SRR12"].reason.startswith("read 2 of SRR13"), units["SRR12"]
    assert units["SRR13"].label == "Input" and units["SRR10"].control == units["SRR13"].label
    print("PASS automatic, declared and split-mate pairing")


def check_assemble() -> None:
    pe, se = ("https://x/T_1.fastq.gz", "https://x/T_2.fastq.gz"), ("https://x/C.fastq.gz", "-")
    built = pairing.assemble(
        [Library("t_pe", *pe, "c_se"), Library("t_se", *se, "c_pe")],
        [Library("c_se", *se), Library("c_pe", "https://x/C_1.fastq.gz", "https://x/C_2.fastq.gz")],
        "Arabidopsis_thaliana",
        "ref.fa.gz",
    )
    rows = {row["sample_id"]: row for row in built.rows}
    assert rows["t_pe"]["read2_url"] == "-"  # paired treatment, single-end control: read 1 only
    assert rows["t_se"]["control_sample"] == "c_pe_read1"
    assert rows["c_pe_read1"]["read2_url"] == "-" and "c_pe" not in rows  # only the copy is used
    assert set(rows) == {"t_pe", "t_se", "c_se", "c_pe_read1"}
    bad = [dict(rows["t_pe"], control_sample="missing")]
    rejects(lambda: pairing.check_controls(bad), "not a sheet row")
    print("PASS layout rules and control checks")


def check_spare_control() -> None:
    """A treatment whose own control was uploaded trimmed uses the study's other usable
    control of the same layout (PRJNA1241487 MYC2 Rep2); without one it stays out."""
    from genesis_curation.sheets.files import ReadFiles
    from genesis_curation.sheets.pairing import Unit

    def lib(
        accession: str, label: str, role: str, control: str = "", fixed: str = ""
    ) -> dap.Candidate:
        run = {"run_accession": accession, "study_accession": "PRJTEST1", "instrument_model": "X"}
        return dap.Candidate(
            run=run,
            fixed=fixed,
            unit=Unit(run, label=label, role=role, control=control),
            sample_id=f"PRJTEST1_{label}_{accession}",
            reads=ReadFiles(
                f"https://x/{accession}_1.fastq.gz", f"https://x/{accession}_2.fastq.gz"
            ),
        )

    trimmed = "reads trimmed before upload"
    items = [
        lib("R1", "MYC2Input_Rep1", "control"),
        lib("R2", "MYC2Input_Rep2", "control", fixed=trimmed),
        lib("R3", "MYC2_Rep1", "treatment", "MYC2Input_Rep1"),
        lib("R4", "MYC2_Rep2", "treatment", "MYC2Input_Rep2"),
    ]
    pairs = dap.link({"PRJTEST1": items}, {("PRJTEST1", c.unit.label): c for c in items if c.unit})
    used = {t.unit.label: c.unit.label for t, c in pairs.treatments if t.unit and c.unit}
    assert used == {"MYC2_Rep1": "MYC2Input_Rep1", "MYC2_Rep2": "MYC2Input_Rep1"}, used
    assert items[3].unit is not None and "not usable" in items[3].unit.pairing
    # No usable control left: the treatment keeps its reason.
    alone = [lib("R5", "In", "control", fixed=trimmed), lib("R6", "TF", "treatment", "In")]
    dap.link({"PRJTEST1": alone}, {("PRJTEST1", c.unit.label): c for c in alone if c.unit})
    assert alone[1].reason.startswith("its control (In) is not usable"), alone[1].reason
    print("PASS spare control: a trimmed control is replaced by the study's usable one")


def fastq(lengths: list[int]) -> bytes:
    records = "".join(f"@r{i}\n{'A' * n}\n+\n{'I' * n}\n" for i, n in enumerate(lengths))
    return gzip.compress(records.encode())


def check_probe() -> None:
    raw = fastq([100] * 150)
    assert probes.read_lengths(raw[: len(raw) // 2]) == [100] * len(
        probes.read_lengths(raw[: len(raw) // 2])
    )
    # Multi-member / BGZF gzip FASTQ prefixes read across members and survive truncated tails.
    m1, m2 = fastq([100] * 10), fastq([80] * 10)
    assert probes.read_lengths(m1 + m2) == [100] * 10 + [80] * 10
    partial = probes.read_lengths(m1 + m2[: len(m2) // 2])
    assert partial[:10] == [100] * 10 and all(n == 80 for n in partial[10:])
    assert probes.read_lengths(m1 + b"\x1f\x8b") == [100] * 10
    assert probes.probe("u", lambda url, size: b"not gzip").error.startswith("error")
    assert probes.probe("u", lambda url, size: raw).uniform
    trimmed = probes.probe("u", lambda url, size: fastq([100, 98, 75] * 40))
    assert trimmed.problem.startswith("reads trimmed before upload (first 100 reads have 3 lengths")
    calls: list[str] = []

    def failing(url: str, size: int) -> bytes:
        calls.append(url)
        raise OSError("refused")

    with tempfile.TemporaryDirectory() as tmp:
        cache = probes.LengthCache(
            Path(tmp) / "lengths.json", failing, attempts=2, sleep=lambda s: None
        )
        assert cache.lengths(["https://x/a"])["https://x/a"].problem.startswith(
            "read-length probe failed"
        )
        assert len(calls) == 2
        again = probes.LengthCache(Path(tmp) / "lengths.json", lambda url, size: raw)
        assert again.lengths(["https://x/a"])["https://x/a"].uniform  # failures are retried
        offline = probes.LengthCache(Path(tmp) / "lengths.json", failing, offline=True)
        assert offline.lengths(["https://x/a"])["https://x/a"].uniform  # read from the cache
    print("PASS read-length probe")


def fixture_fetch(url: str, data: bytes | None) -> str:
    if "/filereport" in url:
        accession = parse_qs(urlparse(url).query)["accession"][0]
        path = FIXTURES / f"{accession}.tsv"
        if path.exists():
            return path.read_text()
        return (FIXTURES / "search.tsv").read_text().splitlines()[0] + "\n"
    assert data is not None and b"tax_eq%283702%29" in data, data
    return (FIXTURES / "search.tsv").read_text()


TRIMMED = ("SRR28539615", "SRR28539616", "SRR28539628")  # PRJNA1095882: FUL-SOC1, FUL, input


def fake_reads(url: str, size: int) -> bytes:
    return fastq([151, 149, 120] * 40 if any(r in url for r in TRIMMED) else [150] * 120)


def check_build() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        repository = root / "dap-seq-REPO.tsv"
        repository.write_text(
            "sample_id\tread1_url\nx\thttps://ftp.sra.ebi.ac.uk/vol1/fastq/SRR393/056/SRR39373456/"
            "SRR39373456_1.fastq.gz\n"
        )
        archive = Archive(root / "cache", fetcher=fixture_fetch)
        options = dap.Options(root / "cache", skip_runs_in=[repository], fetch_reads=fake_reads)
        dap.build(AT, archive, root, options, log=lambda message: None)
        sheet = load_sheet(root / "dap-seq.tsv", "dap-seq")
        qc = load_runs_qc(root / "dap-seq.runs-qc.tsv")
        assert any(row["organism"] for row in qc.values()), "organism column"
        reasons = {run: row["reason_left_out"] for run, row in qc.items()}
        # PRJNA1090874: input read 2 uploaded as its own run; treatments use read 1 only.
        assert reasons["SRR28418942"].startswith("read 2 of SRR28418943")
        assert sheet.fields("SRR28418941") == {
            "layout": "single",
            "control": "SRR28418943",
            "reference_fasta": "Athaliana_447_TAIR10.fa.gz",
        }
        # PRJNA1086931: replicate n pairs with empty vector replicate n.
        assert sheet.fields("SRR28314166")["control"] == "SRR28314164"
        # PRJNA649293: declared batch inputs; tomato and Marchantia DNA left out.
        assert sheet.fields("SRR12341146")["control"] == "SRR12341150"
        assert reasons["SRR12341135"].startswith("DNA of another species (Solanum")
        assert reasons["SRR12341124"] == ""  # 1.0M reads: kept
        assert reasons["SRR12341125"].startswith("too few reads")
        # PRJNA1095882: reads trimmed before upload, so its treatments lose their control.
        assert reasons["SRR28539615"].startswith("reads trimmed before upload")
        # PRJNA1483568: one of its runs is in a repository sheet, so the whole study is.
        assert reasons["SRR39373456"] == "in repository sheet dap-seq-REPO"
        assert reasons["SRR39373459"] == "in repository sheet dap-seq-REPO"
        assert reasons["ERR17427126"] == dap.DAYS_REASON
        assert all(
            row["control_sample"] == "-"
            or row["control_sample"] in {r["sample_id"] for r in sheet.rows}
            for row in sheet.rows
        )
        offline = Archive(root / "cache", offline=True)
        options = dap.Options(root / "cache", skip_runs_in=[repository])
        dap.build(AT, offline, root / "again", options, log=lambda message: None)
        assert (root / "again" / "dap-seq.tsv").read_text() == (root / "dap-seq.tsv").read_text()
    print("PASS end-to-end build from recorded ENA responses")


def check_listed_studies() -> None:
    # Studies whose titles never say DAP-seq are found because the catalog names them for their
    # species (2026-12-22: 389 maize and 13 soybean libraries of the metadata sheet were missed).
    for folder, study in (("Zea_mays", "PRJNA1153532"), ("Glycine_max", "PRJNA796028")):
        assert study in {rule.accession for rule in pairing.catalog().for_species(folder)}
    print("PASS studies that never name DAP-seq are found from the catalog")


def check_described_studies() -> None:
    """A study listed as `described`, and the DNA's line from the sample record."""
    rules = pairing.catalog()
    for folder in ("Sorghum_bicolor", "Oryza_sativa", "Zea_mays"):
        assert rules.of(folder).rule("PRJNA1162020").described, folder
    assert not rules.of("Arabidopsis_thaliana").rule("PRJNA1162020").described
    geo = run("SRR1", "GSM1: GmNAC181_1 Glycine max ChIP-Seq", library_strategy="ChIP-Seq")
    assert dap.assay_reason(geo, {"ChIP-Seq"}, described=True) == ""
    assert dap.assay_reason(geo, {"ChIP-Seq"}).startswith("not DAP-seq (ChIP")
    named = run("SRR2", "H3K4me3 ChIP of leaf", library_strategy="ChIP-Seq")
    assert dap.assay_reason(named, {"ChIP-Seq"}, described=True).startswith("not DAP-seq")
    assert dap.names_dap("NovaSeq 6000 sequencing: DAPSeqofLf2") and not dap.names_dap("DAPI")

    lines = {
        "S1": {"accession": "G1812 (PI428198)", "cultivar": "wheat"},
        "S2": {"genotype": "wild type"},
        "S3": {"cultivar": "Chinese Spring"},
    }
    items = [
        dap.Candidate(run(f"SRR{i}", "x", sample_accession=name), genotype="unknown")
        for i, name in enumerate(lines)
    ]
    items.append(dap.Candidate(run("SRR9", "x", sample_accession="S3"), genotype="Fielder"))
    with tempfile.TemporaryDirectory() as tmp:
        archive = Archive(Path(tmp))
        samples = {name: Sample(name, attributes=values) for name, values in lines.items()}
        with mock.patch.object(archive, "samples", side_effect=lambda wanted: samples):
            dap.line_from_samples(species.load("Triticum_aestivum"), archive, items)
    assert [c.genotype for c in items][:2] == ["G1812 (PI428198)", "unknown"], items
    assert items[2].genotype_class == "reference" and items[3].genotype == "Fielder", items
    print("PASS studies DAP-seq by description only, and DNA lines from the sample record")


def check_quiet_controls() -> None:
    """Controls no word marks, and controls only another field names."""

    def paired(rows: list[tuple[str, str, str]]) -> dict[str, tuple[str, str]]:
        """alias, library name, title of each run -> its label and control."""
        runs = [
            run(
                f"SRR{i}", f"NovaSeq 6000 sequencing: {title}", sample_alias=alias, library_name=lib
            )
            for i, (alias, lib, title) in enumerate(rows)
        ]
        units = pairing.assign(runs, StudyRule("PRJNA1"))
        return {u.run["run_accession"]: (u.role, u.control) for u in units}

    soybean = [
        ("IN_GmTCP2_1", "Glycine max-632", "DAP-seq of GmTCP2 in soybean"),
        ("IP_GmTCP2_1_1", "Glycine max-634", "DAP-seq of GmTCP2 in soybean"),
        ("IP_GmTCP2_2_1", "Glycine max-636", "DAP-seq of GmTCP2 in soybean"),
    ]
    assert paired(soybean) == {
        "SRR0": ("control", ""),
        "SRR1": ("treatment", "IN_GmTCP2_1"),
        "SRR2": ("treatment", "IN_GmTCP2_1"),
    }, paired(soybean)
    for labels in (
        ["pHALO-1", "MYB30A-1"],
        ["pIXHALO_PN94-B_r1", "VvMYB13_PN94-B_r1"],
        ["halo_nac_r1", "NAC61_rep1"],
        ["CmHALO-rep1", "CmWIP1-N-rep1"],
        ["HALO-GST_500_berry", "VvNAC33_500_berry"],
        ["Lf2DAPIn", "Lf2DAP1"],
    ):
        found = paired([("", "", label) for label in labels])
        assert found == {"SRR0": ("control", ""), "SRR1": ("treatment", labels[0])}, found
    # Every bait on the vector, and a study without any control: nothing is made a control.
    for labels in (["pIXHALO_MYB1", "pIXHALO_MYB2"], ["IP_MYB1", "IP_MYB2"], ["MYB1", "MYB2"]):
        found = paired([("", "", label) for label in labels])
        assert {role for role, _ in found.values()} == {"treatment"}, found
    print("PASS controls marked by IN/IP, an empty vector or only the sample alias")


def check_replicates_with_one_title() -> None:
    title = "NextSeq 500 sequencing: library enriched by recombinant {} protein"
    runs = [
        run(f"SRR{i}", title.format(bait), sample_accession=f"SAMN{sample}")
        for i, (bait, sample) in enumerate(
            [("Halo-Tag control", 1), ("Halo-Tag control", 2), ("PF1~Halo", 3), ("PF1~Halo", 4)]
            + [("PF1~Halo", 4)]  # the last library sequenced again
        )
    ]
    units = pairing.assign(runs, StudyRule("PRJNA1"))
    assert [u.label.rsplit(" ", 1)[1] for u in units] == ["rep1", "rep2", "rep1", "rep2", "rep2"]
    assert [u.control.rsplit(" ", 1)[-1] for u in units[2:]] == ["rep1", "rep2", "rep2"], units
    quiet = [
        run(f"SRR{i}", f"NovaSeq 6000 sequencing: {bait}", sample_accession=f"SAMN{i}")
        for i, bait in enumerate(("halo_nac", "halo_nac", "NAC61", "NAC61"))
    ]
    units = pairing.assign(quiet, StudyRule("PRJNA1"))
    assert [u.role for u in units] == ["control"] * 2 + ["treatment"] * 2, units
    assert [u.control for u in units[2:]] == ["halo_nac rep1", "halo_nac rep2"], units
    print("PASS samples that share one title are replicates")


def check_rna_libraries() -> None:
    """RNA of a study that also declares genomic libraries is not DAP-seq; where every library is
    declared as RNA, the field says nothing."""
    dna = run("SRR1", "ip1", library_strategy="OTHER", library_source="GENOMIC")
    rna = run("SRR2", "MS1", library_strategy="OTHER", library_source="TRANSCRIPTOMIC")
    cell = rna | {"library_source": "TRANSCRIPTOMIC SINGLE CELL"}
    named = rna | {"experiment_title": "DAP-seq of SlGATA6 ip1"}
    mixed = dap.has_genomic([dna, rna], {"OTHER"})
    assert mixed and not dap.has_genomic([rna, named], {"OTHER"})
    wgs = dna | {"library_strategy": "WGS"}
    assert not dap.has_genomic([wgs, rna], {"OTHER"})
    for item, expected in ((dna, ""), (named, ""), (rna, "TRANSCRIPTOMIC"), (cell, "SINGLE CELL")):
        reason = dap.assay_reason(item, {"OTHER"}, genomic=mixed)
        assert expected in reason and bool(reason) == bool(expected), (item, reason)
    assert dap.assay_reason(rna, {"OTHER"}) == ""
    for title in ("merip-TK1-IP", "MeRIP input", "m6A IP 1"):
        assert dap.assay_reason(run("SRR3", title, library_strategy="OTHER"), {"OTHER"}), title
    titles = ("GPC6 DAP replicate 1-1", "GPC6 DAP replicate 2-1", "NIP endosperm replicate 1")
    rule = pairing.catalog().of("Oryza_sativa").rule("PRJNA1460285")
    units = pairing.assign([run(f"SRR{i}", t) for i, t in enumerate(titles)], rule)
    assert [u.role for u in units] == ["treatment", "treatment", "control"], units
    print("PASS RNA libraries of a mixed study, m6A, and a control named by its study's entry")


def check_run_alias() -> None:
    """A study whose titles and samples are all alike is told apart by the runs' own names."""
    names = ["X:Control_TF_DNA_r1", "X:Bradi1g04510_r1", "X:Bradi1g48525_r1", "X:Bradi2g00280_r1"]
    table = "run_accession\trun_alias\n" + "".join(f"SRR{i}\t{n}\n" for i, n in enumerate(names))
    runs = [run(f"SRR{i}", "NovaSeq 6000 sequencing: DAPseq") for i in range(4)]
    rule = StudyRule("PRJNA1")
    assert pairing.alike(runs, rule) and not pairing.alike(runs[:3], rule)
    with tempfile.TemporaryDirectory() as tmp:
        dap.add_run_aliases(Archive(Path(tmp), fetcher=lambda *_: table), "PRJNA1", runs)
    units = pairing.assign(runs, rule)
    assert [u.role for u in units] == ["control"] + ["treatment"] * 3, units
    assert {u.control for u in units[1:]} == {names[0]}, units
    # The declared studies: Brachypodium's names, and wheat SBP genes beside an SBP tag.
    catalog = pairing.catalog()
    alias = "E-MTAB-17382:Bradi1g04510.5.v3.2_B_distachyon_Bd21_DAPi709A01-ORGi5002-96P176_R"
    brachy = catalog.rule("PRJEB122876")
    unit = pairing.assign([run("ERR1", "DAPseq", run_alias=alias)], brachy)[0]
    assert unit.label == alias[13:-2] and unit.control.startswith("Control_TF_DNA"), unit
    wheat = [
        run(f"SRR{i}", f"NovaSeq 6000 sequencing: {name}")
        for i, name in enumerate(("Halo-merge", "SBP-7B-2"))
    ]
    units = pairing.assign(wheat, catalog.rule("PRJNA793259"))
    assert [(u.role, u.control) for u in units] == [("control", ""), ("treatment", "Halo-merge")]
    print("PASS runs all titled alike are named by their run alias")


def check_borrowed_maize_controls() -> None:
    """Maize studies without a usable control of their own borrow PRJNA660361's GST control made
    from the same DNA line, with a note; each library's DNA line comes from its title."""
    maize = species.load("Zea_mays")
    rules = pairing.catalog().of("Zea_mays")
    lender = {"GST-B73": "SRR12551226", "GST-Mo17": "SRR12551224"}
    rule = rules.rule("PRJNA1153532")
    # NKD1 and NKD2 on B73 are PRJNA884295's reads again; the Mo17 libraries are not.
    twice = [run(f"SRR{i}", f"NKD{i}_{dna}") for i in (1, 2) for dna in ("B73", "Mo17")]
    reasons = {u.label: u.reason for u in pairing.assign(twice, rule)}
    assert all(("same reads" in why) == label.endswith("B73") for label, why in reasons.items())
    assert len(reasons) == 4, reasons
    labels = ("HALO-GST_Mo17", "DOF24_Mo17", "BZIP23_B73")
    runs = [run(f"SRR{i}", label, sample_title=label) for i, label in enumerate(labels)]
    units = {unit.label: unit for unit in pairing.assign(runs, rule)}
    assert units["HALO-GST_Mo17"].role == "control" and not units["HALO-GST_Mo17"].note
    assert units["DOF24_Mo17"].control == "GST-Mo17" and units["BZIP23_B73"].control == "GST-B73"
    for label in ("DOF24_Mo17", "BZIP23_B73"):
        assert "borrowed from PRJNA660361" in units[label].note, units[label]
    assert rule.external_controls == lender
    lines = {label: dap.genotype(maize, rule, r) for label, r in zip(labels, runs, strict=True)}
    assert lines == {"HALO-GST_Mo17": "Mo17", "DOF24_Mo17": "Mo17", "BZIP23_B73": "B73"}
    assert dap.genotype_class(lines["BZIP23_B73"], maize.reference_genotype) == "reference"
    assert dap.genotype_class(lines["DOF24_Mo17"], maize.reference_genotype) != "reference"
    # Only B73 libraries borrow in the other studies, and only from B73 DNA.
    for study in (
        "PRJNA832702",
        "PRJNA1091355",
        "PRJNA884295",
        "PRJNA1043907",
        "PRJNA610093",
        "PRJNA1196590",
        "PRJNA626025",
        "PRJNA1105127",
    ):
        rule = rules.rule(study)
        assert rule.external_controls == {"GST-B73": lender["GST-B73"]}, study
        assert "borrowed from PRJNA660361" in (rule.note or " ".join(rule.notes.values())), study
    # The lender pairs each of its own treatments with the control of the same DNA line.
    runs = [run(f"SRR{i}", label, sample_title=label) for i, label in enumerate(lender)]
    runs += [run("SRR8", "s2023-B73", sample_title="s2023-B73")]
    units = {u.label: u for u in pairing.assign(runs, rules.rule("PRJNA660361"))}
    assert units["s2023-B73"].control == "GST-B73"
    # PRJNA1105127: only the DAP-seq library is paired; spatial transcriptomes are left out.
    rule = rules.rule("PRJNA1105127")
    wus = run("SRR1", "ZmWUS1, DAP-seq", sample_title="ZmWUS1, DAP-seq")
    slide = run("SRR2", "Slide1_WT_Replicate1", sample_title="Slide1_WT_Replicate1")
    units = {u.label: u for u in pairing.assign([wus, slide], rule)}
    assert units["ZmWUS1, DAP-seq"].control == "GST-B73"
    assert units["Slide1_WT_Replicate1"].reason == "not DAP-seq (spatial transcriptome)"
    assert dap.genotype(maize, rule, wus) == "B73" and dap.genotype(maize, rule, slide) != "B73"
    # PRJNA587226 has GFP controls of its own, named in the experiment titles only.
    rule = rules.rule("PRJNA587226")
    titles = {"SRR1": "GFP-1", "SRR2": "GFP-2", "SRR3": "NLP6-1", "SRR4": "NLP6-2"}
    runs = [
        run(a, "x", experiment_title=f"Illumina HiSeq 2500 sequencing: DAP-Seq of {t}")
        | {"sample_title": "Biological replicate 1"}
        for a, t in titles.items()
    ]
    units = {u.label: u for u in pairing.assign(runs, rule)}
    assert units["GFP-1"].role == units["GFP-2"].role == "control"
    assert units["NLP6-1"].control == "GFP-1" and units["NLP6-2"].control == "GFP-2"
    assert not rule.external_controls
    print("PASS maize studies without a usable control borrow one made from the same DNA line")


def check_multidap_species() -> None:
    """Every multiDAP study pairs its libraries with one empty-vector well of its own gDNA."""
    wells = {
        "PRJNA1177487": "Control_TF_DNA_B_oleracea_TO1000DH3_DAPi712H12-ORGi5021-96P155-repool",
        "PRJNA1177479": "Control_TF_DNA_A_lyrata_MN47_DAPi712H12-ORGi5038-96P155-repool",
        "PRJNA1177484": "Control_TF_DNA_C_rubella_Monte_Gargano_DAPi712H12-ORGi5037-96P155-repool",
        "PRJNA1177482": "Control_TF_DNA_S_tuberosum_DM_1-3-516-R44_DAPi712A12-ORGi5012-96P247",
        "PRJNA1177480": "Control_TF_DNA_P_trichocarpa_Nisqually-1_DAPi712A12-ORGi5033-96P247",
        "PRJNA1177485": "Control_TF_DNA_F_vesca_Hawaii-4-F7_DAPi712A12-ORGi5034-96P247",
    }
    for study, control in wells.items():
        treatment = control.replace("Control_TF_DNA", "AT1G01060").replace("A12", "B03")
        other = control.replace("712", "711")
        runs = [
            run(f"SRR{i}", "", library_name=x) for i, x in enumerate((control, treatment, other))
        ]
        units = {unit.label: unit for unit in pairing.assign(runs, pairing.catalog().rule(study))}
        assert units[control].role == units[other].role == "control", study
        assert units[treatment].control == control, (study, units[treatment])
    print("PASS multiDAP studies of six more species use their declared control")


def check_subspecies() -> None:
    # ENA files cabbage, broccoli and cauliflower under varieties of Brassica oleracea.
    cabbage = species.load("Brassica_oleracea")
    assert cabbage.has_taxon(3716) and "tax_eq(3716)" in cabbage.tax_query
    print("PASS varieties are searched with their species")


def check_rules_of_other_species() -> None:
    """A study rule written for one species says nothing about the study's other species."""
    rules = pairing.catalog()
    assert rules.of("Arabidopsis_thaliana").rule("PRJNA1200602").skip
    for folder in ("Marchantia_polymorpha", "Solanum_lycopersicum"):
        for study in ("PRJNA1200602", "PRJNA649293"):
            rule = rules.of(folder).rule(study)
            assert not (rule.skip or rule.pairs or rule.genotype), rule
    runs = [
        run(
            "SRR1", "GSM1: DAP-MpoMYCx; Marchantia polymorpha; OTHER", study_accession="PRJNA649293"
        ),
        run(
            "SRR2",
            "GSM2: Input MpoDNA; Marchantia polymorpha; OTHER",
            study_accession="PRJNA649293",
        ),
    ]
    units = pairing.assign(runs, rules.of("Marchantia_polymorpha").rule("PRJNA649293"))
    assert units[1].role == "control" and units[0].control == units[1].label, units
    # Cotton WRKY46: its GST control is named only in the title; histone ChIP is left out.
    cotton = [
        run("SRR3", "GST_DAP-seq"),
        run("SRR4", "WRKY46_GST_DAP-seq"),
        run("SRR5", "fiber8_input_H3K4me3_H3K27me3"),
    ]
    units = pairing.assign(cotton, rules.of("Gossypium_hirsutum").rule("PRJNA719256"))
    assert [u.role for u in units[:2]] == ["control", "treatment"], units
    assert units[1].control == units[0].label and "ChIP" in units[2].reason, units
    print("PASS a study's rule applies to its own species only; cotton GST control")


def check_external_controls() -> None:
    """Two studies sharing an external_controls label for different runs both keep their control
    with distinct sample_ids, and every kept external control appears in runs-qc so lowrep works
    (both newly fetched controls and controls borrowed from a --skip-runs-in study)."""
    header = "\t".join(dap.FIELDS)

    def tsv(rows: list[dict[str, str]]) -> str:
        lines = [header]
        for r in rows:
            lines.append("\t".join(r.get(field, "") for field in dap.FIELDS))
        return "\n".join(lines) + "\n"

    def ena_row(accession: str, study: str, title: str) -> dict[str, str]:
        return {
            "run_accession": accession,
            "study_accession": study,
            "sample_accession": "S" + accession,
            "experiment_accession": "E" + accession,
            "tax_id": "3702",
            "scientific_name": "Arabidopsis thaliana",
            "study_title": f"DAP-seq study {study}",
            "experiment_title": f"NextSeq 500 sequencing: {title}",
            "sample_title": title,
            "library_strategy": "OTHER",
            "library_layout": "SINGLE",
            "read_count": "5000000",
            "fastq_ftp": f"ftp.sra.ebi.ac.uk/vol1/fastq/{accession}/{accession}.fastq.gz",
            "fastq_bytes": "50000000",
        }

    records = {
        "PRJNA901": [ena_row("SRR9101", "PRJNA901", "MYB1_DAP")],
        "PRJNA902": [ena_row("SRR9201", "PRJNA902", "MYB2_DAP")],
        "PRJNA903": [ena_row("SRR9301", "PRJNA903", "shared_ctrl")],
        "PRJNA904": [ena_row("SRR9401", "PRJNA904", "WRKY1_DAP")],
        "SRR9001": [ena_row("SRR9001", "PRJNA801", "input_ctrl_1")],
        "SRR9002": [ena_row("SRR9002", "PRJNA802", "input_ctrl_2")],
    }
    search_tsv = tsv(records["PRJNA901"] + records["PRJNA902"] + records["PRJNA904"])

    def fetch(url: str, data: bytes | None) -> str:
        if "/filereport" in url:
            accession = parse_qs(urlparse(url).query)["accession"][0]
            return tsv(records.get(accession, []))
        return search_tsv

    cat = Catalog(
        studies={
            "PRJNA901": StudyRule.parse(
                "PRJNA901",
                {
                    "species": "Arabidopsis_thaliana",
                    "genotype": "Col-0",
                    "external_controls": {"input": "SRR9001"},
                    "pairs": [{"match": ".", "control": "input"}],
                },
            ),
            "PRJNA902": StudyRule.parse(
                "PRJNA902",
                {
                    "species": "Arabidopsis_thaliana",
                    "genotype": "Col-0",
                    "external_controls": {"input": "SRR9002"},
                    "pairs": [{"match": ".", "control": "input"}],
                },
            ),
            "PRJNA903": StudyRule.parse(
                "PRJNA903", {"species": "Arabidopsis_thaliana", "genotype": "Col-0"}
            ),
            "PRJNA904": StudyRule.parse(
                "PRJNA904",
                {
                    "species": "Arabidopsis_thaliana",
                    "genotype": "Col-0",
                    "external_controls": {"shared_ctrl": "SRR9301"},
                    "pairs": [{"match": ".", "control": "shared_ctrl"}],
                },
            ),
        },
        bait_exclusions=(),
    )

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        repo = root / "dap-seq-REPO.tsv"
        repo.write_text(
            "sample_id\tread1_url\n"
            "shared_ctrl\thttps://ftp.sra.ebi.ac.uk/vol1/fastq/SRR9301/SRR9301.fastq.gz\n"
        )
        archive = Archive(root / "cache", fetcher=fetch)
        options = dap.Options(root / "cache", probe=False, skip_runs_in=[repo])
        with mock.patch.object(pairing, "catalog", return_value=cat):
            dap.build(AT, archive, root, options, log=lambda _: None)

        sheet = load_sheet(root / "dap-seq.tsv", "dap-seq")
        qc = load_runs_qc(root / "dap-seq.runs-qc.tsv")
        assert sheet.fields("SRR9101")["control"] == "SRR9001"
        assert sheet.fields("SRR9201")["control"] == "SRR9002"
        assert sheet.fields("SRR9401")["control"] == "SRR9301"
        by_run = {run: row["sample_id"] for run, row in sheet.by_run.items()}
        assert by_run["SRR9001"] == "input_SRR9001"
        assert by_run["SRR9002"] == "input_SRR9002"
        assert by_run["SRR9301"] == "shared_ctrl"
        for ctrl in ("SRR9001", "SRR9002", "SRR9301"):
            assert qc[ctrl]["in_sheet"] == "yes" and qc[ctrl]["role"] == "control", qc[ctrl]
        kept, counts = lowrep.subset(
            "dap-seq", read_tsv(root / "dap-seq.tsv"), read_tsv(root / "dap-seq.runs-qc.tsv")
        )
        assert len(kept) == 6 and counts["kept_rows"] == 6, counts
    print("PASS external_controls: colliding labels stay separate and appear in runs-qc for lowrep")


def main() -> None:
    check_replicate_group()
    check_merge_group()
    check_maize_controls()
    check_wording()
    check_controls()
    check_pairing()
    check_assemble()
    check_probe()
    check_build()
    check_listed_studies()
    check_described_studies()
    check_quiet_controls()
    check_run_alias()
    check_rna_libraries()
    check_replicates_with_one_title()
    check_borrowed_maize_controls()
    check_multidap_species()
    check_subspecies()
    check_rules_of_other_species()
    check_external_controls()
    check_spare_control()


if __name__ == "__main__":
    main()
