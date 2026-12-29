"""ATAC-seq sheet building, offline: assay and treatment rules, GSA files, read metrics, a
mapped run with a stand-in chromap, and an end-to-end Sorghum build from recorded ENA and GSA
responses (tests/fixtures/sheets-atac)."""

from __future__ import annotations

import gzip
import json
import stat
import sys
import tempfile
from collections import Counter
from collections.abc import Iterator
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.error import HTTPError

from helpers import rejects

from genesis_curation.sheets import (
    adjudicate,
    atac,
    classify,
    files,
    processed,
    species,
    tss,
    writers,
)
from genesis_curation.sheets.archives import Archive, Sample, organism
from genesis_curation.sheets.measure import atac as checks
from genesis_curation.sheets.tables import load_runs_qc, load_sheet

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "sheets-atac"
AT = species.load("Arabidopsis_thaliana")
SB = species.load("Sorghum_bicolor")


def quiet(message: str) -> None:
    del message


def run(**values: str) -> dict[str, str]:
    base = {
        "run_accession": "SRR1000001",
        "study_accession": "PRJNA1",
        "sample_accession": "SAMN1",
        "tax_id": "3702",
        "library_source": "GENOMIC",
        "library_selection": "other",
        "library_layout": "PAIRED",
        "instrument_platform": "ILLUMINA",
        "experiment_title": "",
        "sample_title": "",
        "study_title": "",
        "fastq_ftp": "",
        "fastq_bytes": "",
    }
    return base | values


def check_assays() -> None:
    for title, term in (
        ("Col0_WTgDNA", "gDNA"),  # glued to the sample name
        ("ATAC input1", "input"),  # digits after the term
        ("leaf_CUT&Tag_H3K27me3", "CUT&Tag"),
        ("sci-ATAC-seq plate 2", "sci-ATAC"),
        ("Tn5 only control", "Tn5 only"),
        ("MNase_rep1", "MNase"),
    ):
        flag = classify.atac_assay_flag(run(sample_title=title))
        assert flag == f"not bulk ATAC (title: {term})", (title, flag)
    for title in ("ATAC-seq of Col-0 leaves rep1", "inputs of nitrogen are not here", "chipped"):
        assert classify.atac_assay_flag(run(sample_title=title)) == "", title
    assert classify.atac_assay_flag(run(library_source="GENOMIC SINGLE CELL")).endswith("CELL)")
    assert classify.atac_assay_flag(run(library_selection="MNase")) == (
        "not bulk ATAC (selection MNase)"
    )
    assert classify.atac_assay_flag(run(study_title="Capture ATAC of maize")).endswith(
        "capture ATAC)"
    )
    assert classify.atac_assay_flag(run(), "Hi-C library") == "not bulk ATAC (title: Hi-C)"
    # A run found by its ATAC title: its wrong strategy and selection do not leave it out.
    chip = run(
        library_strategy="ChIP-Seq",
        library_selection="ChIP",
        experiment_title="GSM1: ATAC-Seq_WT_R1 Arabidopsis thaliana ChIP-Seq",
    )
    assert classify.atac_assay_flag(chip) == "not bulk ATAC (selection ChIP)"
    assert classify.atac_assay_flag(atac.as_labelled(atac.Candidate(chip, atac.TITLED))) == ""
    assert atac.as_labelled(atac.Candidate(chip, "ena")) is chip
    for title, word in (("ATAC-Seq_WT_R1", True), ("FANS-ATAC-seq_rep1", True), ("Atacyr1", False)):
        assert bool(atac.ATAC_TITLE.search(title)) is word, title

    def treatment(text: str) -> str:
        sample = Sample("SAMN1", attributes={"treatment": text})
        value = classify.classify_sample(AT, sample, run(), treated=classify.ATAC_TREATED)
        return value.treatment

    for text in (
        "CIM 4 days",
        "shoot regeneration",
        "Pst DC3000 24 hpi",
        "2,4-D",
        "Water deficit in greenhouse",
    ):
        assert treatment(text) == "treated", text
        assert classify.classify_sample(
            AT, Sample("S", attributes={"treatment": text}), run()
        ).treatment in ("other condition", "treated")
    assert treatment("mock") == "control / untreated"
    background = Sample("S", attributes={"genetic background": "Ler"})
    value = classify.classify_sample(AT, background, run(), more_genotype=atac.GENOTYPE_FIELDS)
    assert value.genotype == "other accession / cultivar", value
    assert classify.classify_sample(AT, background, run()).genotype == "not stated"
    # INTACT lines: a promoter fusion to the nuclear tag (rice p35S:NTF2, pCMZ:NTF)
    for text in ("Nipponbarre | p35S:NTF2 (Reynoso et al., 2018)", "pCMZ:NTF", "INTACT line"):
        intact = Sample("S", attributes={"genotype": text})
        assert classify.classify_sample(AT, intact, run()).genotype == "mutant / transgenic", text
    # "acc." is an accession, not ACC, the ethylene precursor (cotton PRJNA1041939).
    for text, treated in (("tissues of G. hirsutum acc. J668", False), ("10 uM ACC, 4 h", True)):
        sample = Sample("SAMN1", title=text, attributes={})
        value = classify.classify_sample(AT, sample, run(), treated=classify.ATAC_TREATED)
        assert (value.treatment == "treated") == treated, (text, value.treatment)
        assert ("ethylene" in value.treatment_canonical) == treated, (text, value)
    # What the codes of a study's titles state (sample_codes.yaml): petals of a line whose
    # grandparents colchicine doubled, neither treated nor mutant; a stated field wins.
    arenosa = species.load("Arabidopsis_arenosa")
    title = "neoL2young_R1_1_Pet_ATAC"
    text = "neotetraploid Line 2 (F1 of Neo-4X, where Neo-4X are colchicine-treated SNO diploids)."
    study = run(study_accession="PRJEB77194", sample_title=title)
    sample = Sample("SAMEA1", title=title, description=text, attributes={})
    value = classify.classify_sample(arenosa, sample, study, treated=classify.ATAC_TREATED)
    assert (value.tissue, value.tissue_po) == ("flower", "PO:0009032"), value
    assert (value.genotype, value.treatment) == ("other accession / cultivar", "not stated"), value
    assert value.genotype_text == "SNO neotetraploid L2", value
    sample = Sample("SAMEA2", title=title, attributes={"tissue": "root"})
    assert classify.classify_sample(arenosa, sample, study).tissue == "root"
    other = run(study_accession="PRJEB1", sample_title=title)
    sample = Sample("SAMEA3", title=title, attributes={})
    assert classify.classify_sample(arenosa, sample, other).tissue == "not stated"
    # An entry with `instead` replaces what the record says, on the run too; `runs` tells apart
    # libraries of one BioSample.
    wheat, cotton = species.load("Triticum_aestivum"), species.load("Gossypium_hirsutum")
    named = run(run_accession="SRR23703258", study_accession="PRJNA939846", cultivar="8")
    sample = Sample("SAMN4", title="8", attributes={"cultivar": "8", "ecotype": "8"})
    assert classify.classify_sample(wheat, sample, named).genotype_text == "DD12"
    sample = Sample("SAMN5", attributes={"tissue": "anther, hypocotyl, ovule, petal, radicle"})
    tissues = [
        classify.classify_sample(
            cotton, sample, run(run_accession=name, study_accession="PRJNA1041939")
        ).tissue
        for name in ("SRR26894170", "SRR26894174", "SRR26894182", "SRR26894181")
    ]
    assert tissues == ["root", "stem", "flower", "seed"], tissues
    eti = run(study_accession="PRJNA807671", sample_title="Leaves, DEPs_ETI_1h, Rep2")
    value = classify.classify_sample(AT, Sample("SAMN7", attributes={"treatment": "50 μM Ed"}), eti)
    assert (value.treatment, value.treatment_canonical) == ("treated", "inducible_chemical"), value
    text = {"treatment": "ATAC_rep1", "tissue": "endosperm"}
    maize = species.load("Zea_mays")
    value = classify.classify_sample(
        maize, Sample("SAMN6", attributes=text), run(study_accession="PRJNA1102971")
    )
    assert (value.treatment, value.treatment_text) == ("not stated", ""), value
    # Neither the study's titles nor an earlier review answer reads a treatment into it again.
    runs = [run(sample_title="ATAC_rep1"), run(sample_title="ATAC control")]
    assert classify.StudyTitles(maize, runs).record(value, runs[0]) == value
    item = SimpleNamespace(adjudication=("", ""), reason="", sample=value)
    adjudicate.decide(
        item, "keep", "", "", Counter(), treatment="other condition", treatment_canonical="other"
    )
    assert item.sample == value, item.sample
    # A tissue replaced by an entry is not read from the record's other tissue fields.
    arabidopsis = run(
        study_accession="PRJDB41695", sample_title="At_ATAC_Shoot_R1", tissue_type="Leaf"
    )
    value = classify.classify_sample(
        AT, Sample("SAMC1", attributes={"tissue": "Leaf"}), arabidopsis
    )
    assert (value.tissue, value.tissue_text) == ("shoot", "shoot"), value
    # Words that only contain a treatment ("wheat", "faba", "SUVR2") are none.
    for folder, title, stated in (
        ("Triticum_aestivum", "Wheat leaf transcriptome", "not stated"),
        ("Triticum_aestivum", "wheat leaf, heat 38C", "treated"),
        ("Vicia_faba", "Vicia faba flower transcriptome data", "not stated"),
        ("Vicia_faba", "Vicia faba leaf ABA 2h", "treated"),
        ("Brassica_oleracea", "Brassica oleracea var. botrytis curd", "not stated"),
        ("Brassica_oleracea", "cabbage leaf Botrytis cinerea 24h", "treated"),
        ("Vitis_vinifera", "Cabernet Sauvignon berry", "not stated"),
        ("Vitis_vinifera", "Sauvignon berry UV-C", "treated"),
        ("Brachypodium_distachyon", "leaf sheath", "not stated"),
        ("Arabidopsis_thaliana", "suvr2_r1", "not stated"),
        ("Arabidopsis_thaliana", "pER8-LEC2-suvh1/3-A-R1", "not stated"),
        ("Arabidopsis_thaliana", "uvr8-6 rosette", "not stated"),
        ("Arabidopsis_thaliana", "uvr8-6 rosette UV-B", "treated"),
    ):
        plain = Sample("SAMN1", title=title, attributes={})
        for pattern in (classify.TREATED, classify.ATAC_TREATED):
            value = classify.classify_sample(species.load(folder), plain, run(), treated=pattern)
            assert value.treatment == stated, (title, value)
    # An alias or a description can hold the code, and a value can take a group of its pattern.
    for folder, study, title, alias, words, genotype, tissue in (
        ("Hordeum_vulgare", "PRJEB64639", "RNA-Seq, replicate 3 of tissue embryo from accession",
         "HOR 13942 embryo replicate 3", "", "HOR 13942", "seed"),
        ("Hordeum_vulgare", "PRJEB29972", "Cold_FT581_H_2", "Sample_B_046", "", "FT581 x Morex",
         "not stated"),
        ("Hordeum_vulgare", "PRJEB36578", "Barke", "1749387", "RNA-Seq raw data 1 of CAR2", "",
         "seed"),
        ("Triticum_dicoccoides", "PRJEB19929", "wild emmer wheat RNAseq", "L008_R1_2_DS_1.5_cm",
         "RNAseq from 20 time/tissue sample", "Zavitan", "flower"),
    ):  # fmt: skip
        sample = Sample("SAMEA4", title=title, description=words, attributes={})
        study_run = run(study_accession=study, sample_title=title, sample_alias=alias)
        value = classify.classify_sample(species.load(folder), sample, study_run)
        assert (value.genotype_text, value.tissue) == (genotype, tissue), (study, value)
    print("PASS ATAC assay flags, treatments (CIM/SIM, regeneration, hpi) and genotype fields")


def check_files() -> None:
    folder = "download.cncb.ac.cn/gsa3/CRA002789/CRR145290/"
    gsa = run(
        run_accession="CRR145290",
        fastq_ftp=f"{folder}CRR145290_f1.fastq.gz;{folder}CRR145290_r2.fastq.gz",
        fastq_bytes="4264738330;4096632824",
    )
    reads = files.resolve(gsa)
    assert reads.layout == "paired" and reads.read2 == f"https://{folder}CRR145290_r2.fastq.gz"
    fq = gsa | {"fastq_ftp": gsa["fastq_ftp"].replace("fastq.gz", "fq.gz")}
    assert files.resolve(fq).read1.endswith("CRR145290_f1.fq.gz")
    other = gsa | {"fastq_ftp": f"{folder}XCRR145290_1.fastq.gz;{folder}CRR145290.fastq.gz"}
    assert files.resolve(other | {"library_layout": "SINGLE"}).layout == "single"
    one_file = "ftp.sra.ebi.ac.uk/x/SRR1000001/SRR1000001.fastq.gz"
    item = atac.Candidate(run(fastq_ftp=one_file, library_layout="SINGLE"), "ena")
    assert atac.basic_reason(AT, item) == "single-end"
    assert atac.basic_reason(AT, atac.Candidate(run(tax_id="3701"), "tab")) == (
        "other species (taxon 3701)"
    )
    listing = (FIXTURES / "gsa-listing.html").read_text()

    def fetch(url: str, data: bytes | None) -> str:
        if "/gsa3/" in url:
            return listing
        raise ValueError("HTTP 404")

    with tempfile.TemporaryDirectory() as tmp:
        archive = Archive(Path(tmp), fetcher=fetch, attempts=1)
        found = archive.gsa_files("CRA002789", "CRR145290")
        assert [size for _, size in found] == [4264738330, 4096632824], found
        assert found[0][0] == f"{folder}CRR145290_f1.fastq.gz"
        again = Archive(Path(tmp), offline=True).gsa_files("CRA002789", "CRR145290")
        assert again == found  # kept in gsa.json
        rejects(lambda: Archive(Path(tmp), offline=True).gsa_files("CRA1", "CRR1"), "offline")

        def busy(url: str, data: bytes | None) -> str:
            if "/gsa2/" in url:
                raise HTTPError(url, 503, "busy", Message(), None)
            raise ValueError("HTTP 404")

        flaky = Archive(Path(tmp), fetcher=busy, sleep=lambda _: None)
        assert flaky.gsa_files("CRA2", "CRR2") == []
        assert "CRR2" not in json.loads((Path(tmp) / "gsa.json").read_text())  # asked again

        # ENA answers 400 for a batch holding a GSA sample (SAMC...): that sample is missing,
        # the build goes on.
        def no_gsa(url: str, data: bytes | None) -> str:
            if "SAMC" in url:
                raise ValueError(f"HTTP 400 for {url}")
            return "<SAMPLE_SET/>"

        mixed = Archive(Path(tmp) / "mixed", fetcher=no_gsa, attempts=1).samples(
            ["SAMC1", "SAMEA1"]
        )
        assert mixed["SAMC1"].missing and mixed["SAMEA1"].missing, mixed

        # GSA rows sharing a BioSample (or with empty biosample) must not overwrite each other.
        tab_path = Path(tmp) / "gsa-shared.tsv"
        tab_path.write_text(
            "species\trun_accessions\tstudy_accession\tbiosample\tlibrary_strategy\t"
            "library_source\tlibrary_layout\tinstrument\tsample_title\tsample_attributes\n"
            "Arabidopsis thaliana\tCRR1001\tCRA1\tSAMC1\tATAC-seq\tGENOMIC\tPAIRED\tIllumina\t"
            "Leaf WT\ttissue=leaf;genotype=Col-0\n"
            "Arabidopsis thaliana\tCRR1002\tCRA1\tSAMC1\tATAC-seq\tGENOMIC\tPAIRED\tIllumina\t"
            "Root mutant\ttissue=root;genotype=abc1-1 mutant\n"
            "Arabidopsis thaliana\tCRR1003\tCRA1\t\tATAC-seq\tGENOMIC\tPAIRED\tIllumina\t"
            "Shoot\ttissue=shoot;genotype=Col-0\n"
            "Arabidopsis thaliana\tCRR1004\tCRA1\t\tATAC-seq\tGENOMIC\tPAIRED\tIllumina\t"
            "Flower\ttissue=flower;genotype=Ler\n"
        )

        gsa_archive = Archive(Path(tmp) / "gsa-arch", fetcher=lambda _u, _d: "")
        with (
            mock.patch.object(gsa_archive, "search_runs", return_value=[]),
            mock.patch.object(gsa_archive, "search", return_value=[]),
            mock.patch.object(gsa_archive, "samples", return_value={}),
            mock.patch.object(gsa_archive, "gsa_files", return_value=[]),
        ):
            by_run = {
                c.run["run_accession"]: c
                for c in atac.metadata(AT, gsa_archive, tab_path, lambda _: None)
            }
        assert by_run["CRR1001"].sample is not None and by_run["CRR1001"].sample.tissue == "leaf"
        assert by_run["CRR1001"].genotype_class == "reference"
        assert by_run["CRR1002"].sample is not None and by_run["CRR1002"].sample.tissue == "root"
        assert by_run["CRR1002"].genotype_class == "mutant / transgenic"
        assert by_run["CRR1003"].sample is not None and by_run["CRR1003"].sample.tissue == "shoot"
        assert by_run["CRR1004"].sample is not None and by_run["CRR1004"].sample.tissue == "flower"
    print("PASS GSA mates (_f1/_r2) and download-server listings; PE only")


def genes_bed(path: Path) -> Path:
    # Two genes on Chr1: + strand TSS at 10,000 and - strand TSS at 29,999 (end 30,000).
    path.write_text("Chr1\t10000\t15000\tg1\t0\t+\nChr1\t25000\t30000\tg2\t0\t-\n")
    return path


def fragments(center: int, flank: int) -> Iterator[str]:
    """`center` fragments with both cut sites at the + TSS, `flank` ones 1,950 bp away, two
    organelle fragments and one on a contig without genes."""
    for _ in range(center):
        yield "Chr1\t9996\t10005\tx\t1\n"  # cuts at 10,000 and 10,000
    for _ in range(flank):
        yield "Chr1\t11946\t11955\tx\t1\n"  # cuts at +1,950
    yield "ChrC\t100\t300\tx\t1\n"
    yield "ChrM\t100\t300\tx\t1\n"
    yield "scaffold_9\t100\t400\tx\t1\n"


def check_metrics() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        genes = checks.Genes(genes_bed(Path(tmp) / "genes.bed"))
        assert genes.genic("Chr1", 12_000) and not genes.genic("Chr1", 20_000)
        item = checks.fragment_metrics("R1", 100, fragments(20, 10), genes, {"ChrC", "ChrM"})
        assert item.mapped_fragments == 33 and item.mapped_fraction == "0.330", item
        assert item.organelle_fraction == "0.061", item
        # 40 cuts in the central bin over 20 cuts spread across 200 flank bins: 0.4 / 0.1.
        assert item.tss_enrichment == "4.00" and item.tss_peak == "4.00", item
        assert item.nfr_fraction == "0.968" and item.median_fragment == "9", item
        assert item.promoter_fraction == "0.6452", item  # 40 of 62 nuclear cuts
        flat = checks.fragment_metrics("R2", 100, fragments(0, 10), genes, set())
        assert flat.tss_enrichment == "0.00", flat
        empty = checks.fragment_metrics("R3", 100, iter(()), genes, set())
        assert empty.tss_enrichment == "NA" and empty.organelle_fraction == "NA"

        one, two = Path(tmp) / "r1.fq", Path(tmp) / "r2.fq"
        one.write_text("@a\nAC\n+\nII\n" * 5)
        two.write_text("@a\nAC\n+\nII\n" * 3)
        assert checks.pair_files(one, two) == 3 and one.read_text().count("@a") == 3
        rejects(lambda: checks.Tools.find("/missing/chromap"), "chromap")
    for metrics, reason in (
        (None, "not measured"),
        (checks.Metrics("R", failed="chromap failed"), "not measured (chromap failed)"),
        (checks.Metrics("R", mapped_fraction="0.01"), "few fragments (mapped fraction 0.01)"),
        (
            checks.Metrics("R", mapped_fraction="0.5", organelle_fraction="0.97"),
            "mostly organelle reads (0.97)",
        ),
        (
            checks.Metrics(
                "R", mapped_fraction="0.5", organelle_fraction="0.1", tss_enrichment="1.0"
            ),
            "no accessibility signal (TSS enrichment 1.0)",
        ),
        (checks.Metrics("R", mapped_fraction="0.5", tss_enrichment="2.3"), ""),
    ):
        assert atac.read_reason(metrics) == reason, (metrics, reason)
    print("PASS read metrics: TSS enrichment, organelle, NFR, promoter share, cut-offs")


def fake_chromap(folder: Path) -> str:
    """A stand-in chromap: index mode writes the index; mapping writes fragments at the TSS."""
    script = folder / "chromap"
    script.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "args = sys.argv[1:]\n"
        "out = args[args.index('-o') + 1]\n"
        "if '-i' in args:\n"
        "    open(out, 'w').write('index -w ' + args[args.index('-w') + 1])\n"
        "else:\n"
        "    near, far = 'Chr1\\t9996\\t10005\\tx\\t1\\n', 'Chr1\\t11946\\t11955\\tx\\t1\\n'\n"
        "    open(out, 'w').writelines([near] * 300 + [far] * 200)\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script)


def check_measure() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        tools = checks.Tools.find(fake_chromap(root))
        fasta = root / "genome.fa.gz"
        fasta.write_bytes(gzip.compress(b">Chr1\nACGT\n"))
        index = checks.chromap_index(fasta, root / "cache" / "genome.index", tools)
        assert index.read_text() == "index -w 7"  # chromap's own default
        # chromap aborts above 2^31 minimizers: genomes over about 8.5 Gb get a wider window.
        sizes = {"maize": 2_182_000_000, "sugarcane": 7_100_000_000, "wheat": 14_547_261_565}
        windows = {name: checks.index_window(bases) for name, bases in sizes.items()}
        assert windows == {"maize": 7, "sugarcane": 7, "wheat": 16}, windows
        assert all(2 * bases / (windows[name] + 1) < 1 << 31 for name, bases in sizes.items())
        assert checks.genome_bases(fasta) == 0  # too small to matter: not read
        with mock.patch.object(checks, "SMALL_FASTA", 1):
            assert checks.genome_bases(fasta) == 4
            with mock.patch.object(checks, "genome_bases", return_value=sizes["wheat"]):
                large = checks.chromap_index(fasta, root / "cache" / "large.index", tools)
        assert large.read_text() == "index -w 16"
        calls: list[str] = []

        def sampler(name: str, url: str, target: Path, pairs: int) -> int:
            calls.append(url)
            if "broken" in url:
                return 0
            target.write_text("@r\nACGT\n+\nIIII\n" * pairs)
            return pairs

        runs = {"SRR1": ("u1", "u2"), "SRR2": ("broken1", "broken2")}
        args = (root / "work", fasta, index, genes_bed(root / "genes.bed"), {"ChrC"}, tools)
        found = checks.measure(runs, *args, pairs=checks.MIN_PAIRS, sampler=sampler, log=quiet)
        assert found["SRR1"].mapped_fraction == "0.025" and found["SRR1"].pairs == 20_000
        assert found["SRR2"].failed.startswith("download failed"), found["SRR2"]
        assert not (root / "work" / "runs" / "SRR1").exists()  # reads deleted
        calls.clear()
        again = checks.measure(runs, *args, pairs=checks.MIN_PAIRS, sampler=sampler, log=quiet)
        assert again["SRR1"] == found["SRR1"] and calls == ["broken1", "broken2"], calls
    print("PASS chromap measurement resumes from metrics.tsv and retries failed downloads")


def fixture_fetch(url: str, data: bytes | None) -> str:
    if url.endswith("/search"):
        assert data is not None
        name = "ena-runs.tsv" if b"tax_eq%284558%29" in data else "ena-tab-runs.tsv"
        if b"library_strategy%21%3D" in data:  # runs of another strategy titled ATAC
            name = "ena-titled-runs.tsv"
        return (FIXTURES / name).read_text()
    if "/browser/api/xml/" in url:
        return (FIXTURES / "ena-samples.xml").read_text()
    if "esearch.fcgi" in url:  # NCBI does not know the samples ENA lacks either
        return "<eSearchResult><Count>0</Count><IdList/></eSearchResult>"
    if "download.cncb.ac.cn/gsa3/" in url:
        run_id = url.rstrip("/").rsplit("/", 1)[-1]
        return (FIXTURES / "gsa-listing.html").read_text().replace("CRR145290", run_id)
    raise ValueError(f"HTTP 404 for {url}")


def check_build() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        archive = Archive(root / "cache", fetcher=fixture_fetch, attempts=1)
        options = atac.Options(
            cache=root / "cache",
            measure=False,
            measure_from=FIXTURES / "metrics.tsv",
            extra_runs=FIXTURES / "tab.tsv",
            # Synthetic SRR9900001 reuses SAMN11158921 from SRR8742450 with a different title.
            exclude_conflicting_biosamples=False,
        )
        summary = atac.build(SB, archive, root / "out", options, log=lambda _: None)
        # SRR8742450's title only suggests a mutant (uncertain), which fits SRR9900001's
        # reference genotype: the same BioSample, no conflict.
        assert "conflicting_biosamples" not in summary, summary
        # SRR9900001 is ATAC labelled ChIP-Seq; "Atacyr1" (a gene name) is not a candidate.
        assert summary["runs"] == 40, summary
        assert summary["sources"] == {"ena": 31, "ena, title": 1, "tab": 4, "tab, GSA": 4}
        assert "SRR9900002" not in load_runs_qc(root / "out" / "atac-seq.runs-qc.tsv")
        sheet = load_sheet(root / "out" / "atac-seq.tsv", "atac-seq")
        qc = load_runs_qc(root / "out" / "atac-seq.runs-qc.tsv")
        # GSA runs take the tab's species; runs ENA serves without taxonomy, their NCBI organism.
        assert all(row["organism"] for row in qc.values()), "organism column"
        assert organism({"run_accession": "SRR36842027", "scientific_name": ""}) == (
            "Solanum lycopersicum"
        )
        reasons = {r: row["reason_left_out"] for r, row in qc.items()}
        # CRR145290: FRiP 0.066 in a full run; the study's others have 0.056-0.062, so it stays.
        kept = {"CRR145290", "CRR145291", "CRR145292", "CRR145293", "SRR5748780", "SRR5748781"}
        kept |= {"SRR5748782", "SRR8742450", "SRR8742451"}
        # Genotype labels runs: SRP308654 (other Sorghum lines) and an unstated genotype stay.
        kept |= {f"SRR138104{n}" for n in (44, 45, 47, 48, 49, 50, 51, 52, 53, 54, 55, 56, 58, 59)}
        kept |= {"SRR37075961", "SRR9900001"}
        assert set(sheet.by_run) == kept, reasons
        expected = {
            "SRR8742452": "not bulk ATAC (title: Input)",
            "SRR27500249": "not bulk ATAC (title: sci-ATAC)",
            "SRR27704580": "not bulk ATAC (library_source GENOMIC SINGLE CELL)",
        }
        for accession, reason in expected.items():
            assert reasons[accession] == reason, (accession, reasons[accession])
        row = sheet.by_run["CRR145291"]
        assert row["read1_url"].endswith("/gsa3/CRA002789/CRR145291/CRR145291_f1.fastq.gz")
        assert row["sample_id"] == "CRA002789_leaf_CRR145291"
        assert row["reference_genes"] == "Sbicolor_730_v5.1_PtMt.genes.bed"
        assert qc["SRR5748780"]["tss_enrichment"] == "2.79"
        assert qc["SRR13810444"]["processed_earlier"] == "SRP308654"
        assert qc["SRR13810444"]["genotype"] == "other accession / cultivar"
        assert qc["SRR13810444"]["genotype_class"] == "other accession / cultivar"
        # Its record names only the species; the paper names BTx623 (data/study_labels.tsv).
        assert qc["SRR37075961"]["genotype_class"] == "reference"
        assert qc["SRR5748780"]["genotype_class"] == "reference"
        writers.validate("atac-seq", sheet.rows)
        # A rebuild reads the cache only.
        offline = Archive(root / "cache", offline=True)
        atac.build(SB, offline, root / "again", options, log=lambda _: None)
        assert (root / "again" / "atac-seq.tsv").read_text() == (
            root / "out" / "atac-seq.tsv"
        ).read_text()
        # Without reused metrics nothing is measured, and every run says why.
        bare = atac.Options(cache=root / "cache", measure=False, extra_runs=FIXTURES / "tab.tsv")
        atac.build(SB, offline, root / "bare", bare, log=quiet)
        assert not (root / "bare" / "atac-seq.tsv").exists()  # no sheet with no runs
        qc = load_runs_qc(root / "bare" / "atac-seq.runs-qc.tsv")
        assert qc["SRR5748780"]["reason_left_out"] == "not measured"
        # Opt-in exclude_ecotypes=True drops non-reference cultivars (SRP308654).
        eco_opts = atac.Options(
            cache=root / "cache",
            measure=False,
            measure_from=FIXTURES / "metrics.tsv",
            extra_runs=FIXTURES / "tab.tsv",
            exclude_ecotypes=True,
        )
        atac.build(SB, offline, root / "no-eco", eco_opts, log=lambda _: None)
        eco_qc = load_runs_qc(root / "no-eco" / "atac-seq.runs-qc.tsv")
        assert eco_qc["SRR13810444"]["reason_left_out"] == (
            "excluded ecotype / cultivar (other accession / cultivar)"
        )
        assert eco_qc["SRR5748780"]["in_sheet"] == "yes"
        rejects(
            lambda: atac.build(
                SB, offline, root / "x", atac.Options(cache=root / "cache"), log=lambda _: None
            ),
            "chromap",
        )
    print("PASS offline Sorghum build: ENA, tab and GSA runs, reused metrics, one reason each")


def check_processed() -> None:
    """Studies the team processed before are recorded and follow the same quality floors."""
    earlier = run(study_accession="PRJNA394532", secondary_study_accession="SRP111984")
    assert processed.label("atac-seq", "Arabidopsis_thaliana", earlier) == "GSE101482"
    by_srp = run(study_accession="", secondary_study_accession="SRP308654")
    assert processed.label("atac-seq", "Sorghum_bicolor", by_srp) == "SRP308654"
    assert processed.label("atac-seq", "Arabidopsis_thaliana", run()) == ""
    assert processed.label("dap-seq", "Sorghum_bicolor", run(study_accession="PRJNA1177471"))
    weak = checks.Metrics(
        "R", mapped_fraction="0.5", organelle_fraction="0.97", tss_enrichment="1.2"
    )
    assert atac.read_reason(weak).startswith("mostly organelle")
    unmapped = checks.Metrics("R", mapped_fraction="0.001")
    assert atac.read_reason(unmapped).startswith("few fragments")
    rice = species.load("Oryza_sativa")
    indica = run(study_accession="PRJNA695000", tax_id="39946")
    assert tss.other_species(rice, indica) == ""
    assert not atac.other_taxon(rice, atac.Candidate(run(tax_id="39946"), "ena"))
    # Oryza rufipogon is another species, unless a processed study's entry lists its taxon.
    wild = run(study_accession="PRJNA695000", tax_id="4529")
    assert tss.other_species(rice, wild) == "other species (taxon 4529)"
    assert atac.other_taxon(rice, atac.Candidate(run(tax_id="4529"), "ena"))
    listed = processed.Study("SRP303369", ("4529",))
    with mock.patch.object(processed, "study", return_value=listed):
        assert tss.other_species(rice, wild) == ""
    print("PASS processed studies: listed by any study accession; only run problems leave them out")


def check_saved_metrics() -> None:
    """Runs measured before need no references, chromap or index."""
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "atac" / SB.folder
        folder.mkdir(parents=True)
        (folder / "metrics.tsv").write_text(
            "run\tpairs\tmapped_fragments\tmapped_fraction\nSRR1\t200000\t80000\t0.400\n"
        )
        options = atac.Options(cache=Path(tmp))
        old = atac.Candidate(run(run_accession="SRR1"), "ena")
        found = atac.measure(SB, [old], options, quiet)
        assert found["SRR1"].pairs == 200_000 and found["SRR1"].mapped_fraction == "0.400"
        new = atac.Candidate(run(run_accession="SRR2"), "ena")
        try:
            atac.measure(SB, [old, new], options, quiet)
        except ValueError as error:
            assert "chromap" in str(error)
        else:
            raise AssertionError("an unmeasured run needs chromap")
    print("PASS saved ATAC measurements are used without building an index")


def check_copies() -> None:
    """One of several copies stays: the most reads, then the lowest accession, GSA last."""
    base = checks.Metrics(
        "R",
        mapped_fraction="0.4",
        organelle_fraction="0.06",
        tss_enrichment="2.57",
        tss_peak="2.65",
        nfr_fraction="0.583",
        median_fragment="120",
        genic_fraction="0.096",
        promoter_fraction="0.0782",
    )

    def kept(accession: str, reads: str, **values: str) -> atac.Candidate:
        item = atac.Candidate(run(run_accession=accession, read_count=reads), "ena")
        item.metrics = checks.replace(base, run=accession, **values)
        return item

    runs = [
        kept("CRR1", ""),
        kept("SRR9", "500"),
        kept("SRR3", "500"),
        kept("SRR1", "100"),
        kept("SRR2", "500", tss_peak="2.66"),  # another library
        kept("SRR4", "500", median_fragment="NA"),  # not measured in full: nothing to compare
        kept("SRR5", "500", median_fragment="NA"),
    ]
    expected = {"CRR1": "SRR3", "SRR9": "SRR3", "SRR1": "SRR3"}
    assert atac.same_reads(runs) == expected
    assert atac.same_reads(runs[::-1]) == expected
    print("PASS copies: the same reads under several accessions stay once")

    # Older measurements miss columns: equal reads and bases settle it where the rest agrees.
    def counted(accession: str, reads: str, **values: str) -> atac.Candidate:
        item = kept(accession, reads, median_fragment="NA", **values)
        item.run["base_count"] = "300"
        return item

    old = [
        counted("SRR11", "16688709"),
        counted("SRR21", "16688709"),
        counted("SRR31", "16688709", tss_enrichment="9.99"),  # equal by chance, another library
        counted("SRR12", "20000000"),  # a round number says nothing
        counted("SRR22", "20000000"),
    ]
    assert atac.same_reads(old) == {"SRR21": "SRR11"}
    print("PASS copies: equal read and base counts, for measurements with missing columns")

    # A GSA study mirrored at DDBJ: two runs are proven copies, a third got fewer reads from GSA.
    def of(study: str, accession: str, reads: str, **values: str) -> atac.Candidate:
        item = kept(accession, reads, **values)
        item.run["study_accession"] = study
        return item

    pairs = [("4.01", "4.01"), ("3.02", "3.02"), ("2.50", "2.62"), ("2.00", "3.00")]
    mirror = [
        item
        for n, (gsa, ddbj) in enumerate(pairs, 1)
        for item in (
            of("CRA1", f"CRR10{n}", "", tss_enrichment=gsa),
            of("PRJDB1", f"DRR20{n}", "900", tss_enrichment=ddbj),
        )
    ]
    # The fourth pair measures differently, so it is kept twice rather than guessed.
    assert atac.same_reads(mirror) == {f"CRR10{n}": f"DRR20{n}" for n in (1, 2, 3)}
    # One proven copy alone tells nothing about the others.
    assert atac.same_reads(mirror[2:]) == {"CRR102": "DRR202"}
    # Another study at the same distance is not the mirrored one.
    other = of("CRA2", "CRR103", "", tss_enrichment="2.50")
    assert "CRR103" not in atac.same_reads(
        [other, *(m for m in mirror if m.run["run_accession"] != "CRR103")]
    )
    print("PASS copies: a GSA study mirrored at DDBJ is recognized as a series")


def main() -> None:
    check_processed()
    check_saved_metrics()
    check_copies()
    check_assays()
    check_files()
    check_metrics()
    check_measure()
    check_build()


if __name__ == "__main__":
    main()
