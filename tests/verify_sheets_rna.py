"""RNA-seq sheet building, offline: classes, assay flags, read files, strandedness, duplicates,
writers and an end-to-end build from recorded ENA responses (tests/fixtures/sheets-rna)."""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import re
import sys
import tempfile
import zlib
from collections import Counter
from collections.abc import Callable, Iterator
from email.message import Message
from http.client import HTTPResponse
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock
from urllib.error import HTTPError, URLError
from urllib.request import Request

import yaml
from helpers import rejects

from genesis_curation.registry import store
from genesis_curation.sheets import (
    adjudicate,
    archives,
    classify,
    connect,
    files,
    genotype_terms,
    normalize,
    probes,
    rna,
    species,
    tissue_terms,
    treatment_ontology,
    writers,
)
from genesis_curation.sheets.archives import Archive, Sample
from genesis_curation.sheets.measure import duplicates, strand
from genesis_curation.sheets.species import DATA
from genesis_curation.sheets.tables import load_runs_qc, load_sheet

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "sheets-rna"
AT = species.load("Arabidopsis_thaliana")
LINE_KINDS = ("line", "other line", "mutant", "not stated")
SB = species.load("Sorghum_bicolor")
ZM = species.load("Zea_mays")


def run(**values: str) -> dict[str, str]:
    base = {
        "run_accession": "SRR1000001",
        "study_accession": "PRJNA1",
        "sample_accession": "SAMN1",
        "library_source": "TRANSCRIPTOMIC",
        "library_selection": "cDNA",
        "library_layout": "SINGLE",
        "instrument_platform": "ILLUMINA",
        "read_count": "20000000",
        "experiment_title": "",
        "sample_title": "",
        "fastq_ftp": "",
        "fastq_bytes": "",
    }
    return base | values


def genotype(entry: species.Species, value: str) -> str:
    sample = Sample("SAMN1", attributes={"genotype": value})
    return classify.classify_sample(entry, sample, run()).genotype


def check_species() -> None:
    assert AT.references.star_index == (
        "Athaliana_447_TAIR10.Athaliana_447_Araport11.gene_exons.gff3.star"
    )
    assert SB.references.organelle_contigs == "Pt,Mt" and SB.taxon == 4558
    rejects(lambda: species.load("Zea_mays_unknown"), "no species entry")
    # Every entry: its own reference genotype is labelled reference, never mutant, and the
    # organelle contigs agree with the reference file names we build (_PtMt, _Pt, _Mt).
    for name in species.catalog():
        entry = species.load(name)
        assert genotype(entry, entry.reference_genotype).startswith("reference"), name
        # File systems take no name over 255 bytes; the index folder's name joins the other two.
        assert len(entry.references.star_index) <= 255, name
        contigs = entry.references.organelle_contigs.split(",")
        # The pipeline takes "-" for a genome without organelle contigs, never an empty cell.
        assert contigs == ["-"] or all(re.fullmatch(r"[A-Za-z0-9_.:|]+", c) for c in contigs), name
        pt, mt = "Pt" in contigs, any(c.startswith("Mt") for c in contigs)
        suffix = ("_Pt" if pt else "") + (("Mt" if pt else "_Mt") if mt else "")
        if re.search(r"_(PtMt|Pt|Mt)\.fa\.gz$", entry.references.fasta):
            assert entry.references.fasta.endswith(f"{suffix}.fa.gz"), name
    # Species added from the checked research (Dec 2026): look-alike lines stay other.
    cases = (
        ("Arabidopsis_arenosa", "AARE701a", "reference (AARE701a)"),
        ("Cucumis_sativus", "9930", "reference (9930)"),
        ("Cucumis_sativus", "Chinese long", "other accession / cultivar"),
        ("Cucumis_sativus", "ChineseLong_v3", "other accession / cultivar"),
        ("Brassica_rapa", "Chiifu", "reference (Chiifu-401-42)"),
        ("Brassica_rapa", "Chiifu-401-1", "other accession / cultivar"),
        ("Panicum_miliaceum", "390", "reference (CGRIS 00000390)"),
        ("Panicum_miliaceum", "1390", "other accession / cultivar"),
        ("Panicum_miliaceum", "Longmi 390", "other accession / cultivar"),
        ("Brassica_rapa", "R-o-18", "other accession / cultivar"),
        ("Medicago_truncatula", "R108", "other accession / cultivar"),
        ("Capsella_grandiflora", "83.17", "reference (83.17)"),
        ("Capsella_grandiflora", "83.170", "other accession / cultivar"),
        ("Litchi_chinensis", "Fei Zi Xiao", "reference (Feizixiao)"),
        ("Saccharum_officinarum", "LA-purple", "reference (LA Purple)"),
        ("Saccharum_officinarum", "Badila", "other accession / cultivar"),
        ("Suaeda_aralocaspica", "Xinjiang", "other accession / cultivar"),
        ("Zoysia_japonica", "Meyer", "other accession / cultivar"),
        ("Triticum_turgidum", "cv. Svevo", "reference (Svevo)"),
        ("Hordeum_bulbosum", "FB19_011_3", "reference (FB19-011-3)"),
        ("Hordeum_bulbosum", "GRA2256", "other accession / cultivar"),
        ("Hordeum_marinum", "H559", "reference (H559)"),
        ("Physalis_grisea", "G20", "reference (G20)"),
        ("Actinidia_valvata", "DE", "reference (DE)"),
        ("Actinidia_valvata", "KR5", "other accession / cultivar"),
        ("Camelina_sativa", "DH55", "reference (DH55)"),
        ("Camelina_sativa", "Suneson", "other accession / cultivar"),
        ("Pyrus_pyrifolia", "Cuiguan", "reference (Cuiguan)"),
        ("Ziziphus_jujuba", "huizao", "other accession / cultivar"),
    )
    # Once by the patterns alone, once with the saved labels, which know that a region is no line.
    saved = {("Suaeda_aralocaspica", "Xinjiang"): "not stated"}
    with (
        tempfile.TemporaryDirectory() as folder,
        mock.patch.object(genotype_terms, "NORMALIZED", Path(folder)),
    ):
        genotype_terms.normalized.cache_clear()
        try:
            for name, text, expected in cases:
                assert genotype(species.load(name), text) == expected, (name, text)
        finally:
            genotype_terms.normalized.cache_clear()
    for name, text, expected in cases:
        label = genotype(species.load(name), text)
        assert label == saved.get((name, text), expected), (name, text, label)
    print("PASS species table")


def check_classes() -> None:
    assert genotype(AT, "Col-0") == "reference (Col-0)"
    assert genotype(AT, "Columbia_0") == "reference (Col-0)"
    assert genotype(AT, "Col0-1") == "reference (Col-0)"
    assert genotype(AT, "col0-1") == "reference (Col-0)"
    assert genotype(AT, "abi3-1") == "mutant / transgenic"
    assert genotype(AT, "pif4-101") == "mutant / transgenic"
    assert genotype(AT, "abi3 x abi5") == "mutant / transgenic"
    assert genotype(AT, "phl1") == "mutant / transgenic"  # bare gene name
    assert genotype(AT, "ProWRKY22:WRKY22wrky22-/- | Col-0") == "mutant / transgenic"
    assert genotype(AT, "Col0 x Ler") == "other accession / cultivar"
    assert genotype(SB, "Tx430 x BTx623") == "other accession / cultivar"
    assert genotype(SB, "Tx430") == "other accession / cultivar"  # same shape, a cultivar
    assert genotype(SB, "BTx623") == "reference (BTx623)"
    assert genotype(SB, "BTx623 bmr6") == "mutant / transgenic"
    # Maize: B73 is the reference; other inbreds, hybrids with B73 and Zm transgenes are not.
    assert ZM.tax_query.startswith("(tax_eq(4577) OR tax_eq(381124) OR tax_eq(76912) OR ")
    assert genotype(ZM, "B73") == "reference (B73)"
    assert genotype(ZM, "B-73") == "reference (B73)"
    assert genotype(ZM, "Mo17") == "other accession / cultivar"
    assert genotype(ZM, "PH207") == "other accession / cultivar"
    assert genotype(ZM, "B73 x Mo17") == "other accession / cultivar"
    assert genotype(ZM, "B73 ZmMADS69 overexpression") == "mutant / transgenic"
    assert genotype(ZM, "B73 mu1033562") == "mutant / transgenic"
    assert genotype(ZM, "B73 bm3") == "mutant / transgenic"
    assert classify.MUTANT.search("Nipponbare | 35S:OsNTF2-7")
    assert classify.MUTANT.search("Osslr1-1") and classify.MUTANT.search("Oself3-1 -/-")
    assert classify.MUTANT.search("35S:His6-FLAG:OsRPL18-2")
    assert not classify.MUTANT.search("IR64 x Cultivar 93-11")
    # Uppercase or non-allele labels in descriptive text must not trigger MUTANT.
    for title in ("Col-0 Rep1-2", "Col-0 Pb0-3", "Col-0 ENO2-3", "Col-0 flg22-2"):
        found = classify.classify_sample(AT, Sample("S"), run(sample_title=title))
        assert found.genotype == "reference (Col-0)", (title, found.genotype)
    # protoplasts, callus and cell lines are cell culture; a bacterial suspension is not
    for tissue, expected in (
        ("root protoplasts", "cell culture"),
        ("hypocotyl explant-derived callus", "cell culture"),
        ("Cell suspension culture", "cell culture"),
        ("Total mRNAs from callus, leaf, panicle, root, seed, and shoot", "whole plant"),
        ("a mixture of 22 organs (Sheath, Blade, Callus)", "whole plant"),
        ("leaves infiltrated with a bacterial suspension", "leaf"),
        # Refined tissue classification rules:
        ("Plant sample from Oryza sativa", "not stated"),
        ("plant structure development stage", "not stated"),
        ("root and leaf", "whole plant"),
        ("Whole seedling (root and shoot)", "seedling"),
        ("Rice axillary bud", "shoot"),
        ("tillering bud and basal part", "shoot"),
        ("whole plant flowering stage", "whole plant"),
        ("stem cells", "not stated"),
        ("apical (= distal) leaf halves of fully expanded leaves", "leaf"),
        ("apical part", "shoot"),
        ("SAM", "shoot"),
        ("unfertilized ovules (Ov)", "flower"),
        ("lemma", "flower"),
        ("spikelet", "flower"),
    ):
        found = classify.classify_sample(AT, Sample("S", attributes={"tissue": tissue}), run())
        assert found.tissue == expected, (tissue, found.tissue)
    # protoplasts or callus named outside the tissue fields (gold v6); bulk controls are tissue
    for field, text, flagged in (
        ("sample_alias", "Irradiated or unirradiated seedling protoplasts in the root tip", True),
        ("sample_title", "At_root_proto_RNA", True),
        ("sample_title", "Callus_0day_WT_rep1", True),
        ("dev_stage", "after protoplast", True),
        ("dev_stage", "before protoplast", False),
        ("sample_title", "12h non-dissociated rep1", False),
        ("sample_title", "P. syringae-treated Arabidopsis leaf (bulk, replicate 1)", False),
        ("sample_title", "root explants, callus induction 4 d", False),
        ("sample_title", "callose synthase gsl8", False),
        ("sample_title", "Col-0 leaf protocol B", False),
        ("sample_title", "Total mRNAs from callus, leaf, panicle and root", False),
    ):
        assert bool(classify.cell_culture_flag({field: text})) is flagged, (field, text)
    assert genotype(AT, "wild type") == "wild type, accession not stated"
    sample = Sample("SAMN1", attributes={"treatment": "mock", "tissue": "rosette leaves"})
    value = classify.classify_sample(AT, sample, run())
    assert (value.treatment, value.tissue) == ("control / untreated", "leaf"), value
    sample = Sample("SAMN1", attributes={"treatment": "heat stress 2 h"})
    assert classify.classify_sample(AT, sample, run()).treatment == "treated"
    assert classify.tissue_label("whole plant") == "whole-plant"
    # a growth protocol or stage can state the treatment the treatment field denies
    deficit = {"treatment": "No treatment", "growth_protocol": "Phosphorous deficit"}
    assert (
        classify.classify_sample(SB, Sample("S", attributes=deficit), run()).treatment == "treated"
    )
    routine = {"treatment": "none", "growth_protocol": "16 h light / 8 h dark, 22 C"}
    assert (
        classify.classify_sample(AT, Sample("S", attributes=routine), run()).treatment != "treated"
    )
    mock = {"growth_protocol": "inoculated with 2ul PBSx1 close to the root tip"}
    assert classify.classify_sample(AT, Sample("S", attributes=mock), run()).treatment != "treated"
    for stage, expected in (
        ("4 days after aphid infestation", True),
        ("0 days after aphid infestation", False),
    ):
        value = classify.classify_sample(SB, Sample("S", attributes={"dev_stage": stage}), run())
        assert (value.treatment == "treated") is expected, stage
    assert genotype(SB, "Tx623*SV") == "other accession / cultivar"
    bare = Sample("S", attributes={"cultivar": "BTx623", "genotype": "MT"})
    assert classify.classify_sample(SB, bare, run()).genotype == "mutant / transgenic"
    # ArrayExpress `stimulus` attribute and title-level Ground Control are recognized.
    stim_ctrl = Sample(
        "S",
        title="ctl-15-1",
        description="UV-sterilized hardware; 2D clinorotation or darkness control",
        attributes={"stimulus": "control"},
    )
    sc = classify.classify_sample(AT, stim_ctrl, run())
    assert (sc.treatment, sc.treatment_canonical) == ("control / untreated", "control"), sc
    stim_mg = Sample("S", title="mg-15-1", attributes={"stimulus": "microgravity"})
    sc_mg = classify.classify_sample(AT, stim_mg, run())
    assert sc_mg.treatment_canonical == "microgravity_spaceflight", sc_mg
    gc = Sample("S", title="Ground Control, 4 days old, Col-0 Rep1")
    sc_gc = classify.classify_sample(
        AT, gc, run(study_title="Plant development on ISS differs from ground")
    )
    assert (sc_gc.treatment, sc_gc.treatment_canonical) == ("control / untreated", "control"), sc_gc
    # Structural protocol exclusion: Protocols: dumps and multi-sentence methods/abstracts in
    # sample.description do not leak stimuli, while short single-line sample labels still work.
    proto_dump = Sample(
        "S",
        title="Col-0_rep1",
        description="Protocols: Seeds were heat sterilized, stratified at 4°C, grown at 28 C, "
        "wrapped in aluminium foil, stored at -80°C, and RNA checked on NanoDrop UV.",
    )
    sc_pd = classify.classify_sample(AT, proto_dump, run())
    assert (sc_pd.treatment, sc_pd.treatment_canonical) == ("not stated", ""), sc_pd
    prose_abs = Sample(
        "S",
        title="Plant sample from Arabidopsis thaliana",
        description="Auxin signaling controls root growth. Plants were grown at 28 C in soil.",
    )
    sc_pa = classify.classify_sample(AT, prose_abs, run())
    assert (sc_pa.treatment, sc_pa.treatment_canonical) == ("not stated", ""), sc_pa
    short_lbl = Sample("S", title="AL1", description="acs7_lowK_biorep1")
    assert classify.classify_sample(AT, short_lbl, run()).treatment_canonical == (
        "potassium_deficiency"
    )
    binom_lbl = Sample(
        "S",
        title="Pst_L_24h_1",
        description="Leaves collected at 24 h from plants infected with P. syringae",
    )
    assert (
        classify.classify_sample(AT, binom_lbl, run()).treatment_canonical
        == "bacterial_pathogen:pseudomonas_syringae"
    )
    # Sentence-scoped growth_protocol: only the stress sentence enters treatment_text.
    gp_sample = Sample(
        "S",
        title="Col-0_drought_1",
        attributes={
            "growth_protocol": "Seeds stratified at 4°C. Grown at 28 C. Plants exposed to drought."
        },
    )
    assert classify.classify_sample(AT, gp_sample, run()).treatment_canonical == "drought"
    gp_routine = Sample(
        "S",
        title="Col-0_1",
        attributes={"growth protocol": "grown at 28 C under 16h light/8h dark"},
    )
    assert classify.classify_sample(AT, gp_routine, run()).treatment_canonical == ""
    assert classify.nuclei_tissue_flag(Sample("S", attributes={"tissue": "seed nuclei"}), run())
    assert not classify.nuclei_tissue_flag(Sample("S", attributes={"tissue": "seed"}), run())
    assert classify.assay_flag(run(sample_title="Grid-seq spatial transcriptomics")) == (
        "not standard RNA-seq (spatial transcriptomics)"
    )
    # Natural ecotypes in cultivar/ecotype fields must not be misclassified as mutant/transgenic,
    # while lowercase mutants filed in ecotype/cultivar stay mutant/transgenic, bare species names
    # are not ecotypes, and -/- zygosity markers survive cleanup.
    for acc in ("Borky1", "Zdarec3", "Draha2", "Ko-2", "Lag1-4", "UKNW06-481", "Lerik2-6"):
        eco = classify.classify_sample(AT, Sample("S", attributes={"cultivar": acc}), run())
        assert eco.genotype == "other accession / cultivar", (acc, eco.genotype)
    for field, val in (
        ("ecotype", "tcp14-1"),
        ("cultivar", "pif3"),
        ("ecotype", "npr1"),
        ("ecotype", "tpst-1"),
        ("ecotype", "hy5/hyh"),
        ("genotype", "syd-/-"),
        ("genotype", "brm-/-"),
        ("genotype", "pif1pif3pif4pif5 -/-/-/-"),
    ):
        mut_res = classify.classify_sample(AT, Sample("S", attributes={field: val}), run())
        assert mut_res.genotype == "mutant / transgenic", (field, val, mut_res.genotype)
    for sp_label in ("Arabidopsis thaliana", "Arabidopsis", "A. thaliana"):
        sp_res = classify.classify_sample(AT, Sample("S", attributes={"ecotype": sp_label}), run())
        assert sp_res.genotype == "not stated", (sp_label, sp_res.genotype)
    # Tissue edge cases: maize ear leaf -> leaf (not flower); shoot-borne roots and stem cell
    # niche must not trigger multi-organ pool -> whole plant.
    assert classify.classify_tissue(["ear leaf"]) == "leaf"
    assert classify.classify_tissue(["Ear-leaf blade"]) == "leaf"
    assert classify.classify_tissue(["young ear"]) == "flower"
    assert classify.classify_tissue(["shoot-borne roots"]) == "root"
    assert classify.classify_tissue(["root tip | stem cell niche (SCN)"]) == "root"
    assert classify.classify_tissue(["Arabidopsis_stem_Col-0"]) == "stem"
    assert classify.classify_tissue(["R3_apex"]) == "shoot"
    assert classify.classify_tissue(["root and leaf"]) == "whole plant"
    assert classify.classify_tissue(["leaf, stem, root"]) == "whole plant"
    assert (
        classify.classify_sample(
            AT, Sample("S", attributes={"ecotype": "RPS5A>>ATML1"}), run()
        ).genotype
        == "mutant / transgenic"
    )
    assert (
        classify.classify_sample(
            species.load("Oryza_sativa"),
            Sample("S", attributes={"cultivar": "osgelp77"}),
            run(),
        ).genotype
        == "mutant / transgenic"
    )
    assert (
        classify.classify_sample(
            species.load("Sorghum_bicolor"),
            Sample("S", attributes={"cultivar": "Bmr12_OE"}),
            run(),
        ).genotype
        == "mutant / transgenic"
    )
    # A line name in the isolate or genotype field, glued to digits or underscores, beside a field
    # that gives only the background; accessions and cultivars that look alike stay what they are.
    LINEAGE = classify.LINEAGE_FIELD
    for attrs, expected_line in (
        ({"cultivar": "Col-0", "isolate": "OE5_3"}, "mutant / transgenic"),
        ({"cultivar": "Col-0", "isolate": "atac_oe_2"}, "mutant / transgenic"),
        ({"cultivar": "Col-0", "isolate": "CYC-KO27-1"}, "mutant / transgenic"),
        ({"cultivar": "Col-0", "isolate": "miR394A-OX plants rep2"}, "mutant / transgenic"),
        ({"genotype": "OE3", "ecotype": "Col-0"}, "mutant / transgenic"),
        ({"genotype": "Thil_KO", "ecotype": "Col-0"}, "mutant / transgenic"),
        ({"genotype": "KO353C_Wk2_Ctrl_1", "ecotype": "Col-0"}, "mutant / transgenic"),
        ({"genotype": "at4g33780-ko-1", "ecotype": "Col-0"}, "mutant / transgenic"),
        ({"ecotype": "Col-0", "isolate": "atac_wt_2"}, "reference (Col-0)"),
        ({"ecotype": "Col-0", "isolate": "NAC-KO_WT"}, "reference (Col-0)"),
        ({"ecotype": "Ko-2"}, "other accession / cultivar"),
        # ENA's own field for a line, read when no other field names one (PRJEB54034).
        ({"genotype": "wildtype", LINEAGE: "Com-1"}, "other accession / cultivar"),
        ({"genotype": "met1 mutant", LINEAGE: "Com-1"}, "mutant / transgenic"),
        ({LINEAGE: "Accession Col-0"}, "reference (Col-0)"),
        ({"ecotype": "Col-0", LINEAGE: "Com-1"}, "reference (Col-0)"),
    ):
        got = classify.classify_sample(AT, Sample("S", attributes=attrs), run()).genotype
        assert got == expected_line, (attrs, got)
    # That field gives the background of a mutant named only in the description or in
    # data/study_labels.tsv (the second run): both names stay.
    for description, accession, expected_line, expected_text in (
        ("met1 mutant", "ERR0", "mutant / transgenic", "met1 | Est-1"),
        ("wildtype", "ERR0", "other accession / cultivar", "Est-1"),
        ("Inflorescence, control.", "ERR15326962", "mutant / transgenic", "CS72900"),
    ):
        value = classify.classify_sample(
            AT,
            Sample("S", description=description, attributes={LINEAGE: "Est-1"}),
            run(run_accession=accession, study_accession="PRJEB83417"),
        )
        assert value.genotype == expected_line, (description, value.genotype)
        assert value.genotype_text.startswith(expected_text), value.genotype_text
        assert "Est-1" in value.genotype_text, value.genotype_text
    for name, text in (("Zea_mays", "KO679Y"), ("Brassica_oleracea", "OX-heart 923")):
        value = classify.classify_sample(
            species.load(name), Sample("S", attributes={"cultivar": text}), run()
        )
        assert value.genotype == "other accession / cultivar", (name, value.genotype)
    value = classify.classify_sample(
        species.load("Glycine_max"),
        Sample("S", attributes={"cultivar": "Williams 82"}),
        run(run_accession="DRR1262957", study_accession="PRJDB45320"),
    )
    assert value.genotype == "mutant / transgenic" and value.treatment == "control / untreated"
    value = classify.classify_sample(
        species.load("Cucumis_melo"),
        Sample("S", attributes={"tissue": "Nectary"}),
        run(run_accession="SRR36984040", study_accession="PRJNA1399385"),
    )
    assert value.tissue == "flower", value.tissue
    # Codes are read in the experiment title too, when no other text matches.
    for folder, study, title, expected in (
        ("Arabidopsis_thaliana", "PRJNA1232845", "Col-0 in 0 mM SA and 1 mM JA", "jasmonate"),
        ("Arabidopsis_thaliana", "PRJNA1232845", "Col-0 in 1 mM SA and 0 mM JA", "salicylic_acid"),
        (
            "Arabidopsis_thaliana",
            "PRJNA1232845",
            "npr3-1 npr4-3 in 0.1 mM SA and 0.33 mM JA",
            "jasmonate+salicylic_acid",
        ),
        ("Arabidopsis_thaliana", "PRJNA1232845", "Col-0 in 0 mM SA and 0 mM JA", "control"),
        ("Vitis_vinifera", "PRJNA1223384", "berries non-exposed to smoke (control)", "control"),
        ("Vitis_vinifera", "PRJNA1223384", "berries from cluster V5exposed to smoke", "other"),
    ):
        told = run(run_accession="SRR1", study_accession=study, experiment_title=title)
        coded = classify.classify_sample(species.load(folder), Sample("S"), told)
        assert coded.treatment_canonical == expected, (title, coded.treatment_canonical)
    told = run(
        run_accession="SRR1",
        study_accession="PRJNA1434317",
        experiment_title="GSM1: Bd21-3, Mutant, M0950, juvenile leaf tissue",
    )
    line = Sample("S", attributes={"cultivar": "M0950", "treatment": "Mutant"})
    coded = classify.classify_sample(species.load("Brachypodium_distachyon"), line, told)
    assert (coded.genotype, coded.treatment) == ("mutant / transgenic", "control / untreated")
    # Neutral reporter-only lines in reference background merge into reference with a note;
    # mutants, inducible TFs, and functional gene fusions stay mutant / transgenic.
    for attrs, expected_reporter in (
        ({"genotype": "PET111:GFP", "ecotype": "Col-0"}, "PET111:GFP"),
        ({"genotype": "CLV3:H2B-mCherry", "ecotype": "Col-0"}, "CLV3:H2B-mCherry"),
        ({"ecotype": "Col-0", "isolate": "pWRKY33-LUC"}, "pWRKY33-LUC"),
        ({"genotype": "35spro:EYFP (transgenic control)", "ecotype": "Col-0"}, "35spro:EYFP"),
        ({"genotype": "proQRT2::nlsGFP-GUS"}, "proQRT2::nlsGFP-GUS"),
        ({"genotype": "Col-0/pER-GUS"}, "pER-GUS"),
    ):
        rep_val = classify.classify_sample(
            AT, Sample("S", attributes=attrs), run(sample_title=expected_reporter)
        )
        cls, note = classify.genotype_label(rep_val, flags=("title mentions GFP",))
        assert cls == "reference" and note == f"neutral reporter line ({expected_reporter})", (
            attrs,
            cls,
            note,
        )
    for non_neutral in (
        "pCASP1::FLS2-GFP fls2",
        "XVE:ROS1-YFP line 5",
        "UBQ10::YFP-TCP14-4",
        "pUBI10::mCherry-GR-linker-WUS",
        "pTPR1:TPR1-GFP sid2-1",
        "35S:ANT-GR in a Ler background",
        "PIN1::PIN1-GFP in Col-0",
        "auxin resistant pIAA26::IAA26-P108H-GFP transgenic | Shahdara",
        "Transgenes pCLV::H2BmCherry and pAGO9::GFP-AGO9 in Col-0 ecotype",
        "wox5 x pCYCD6:GUS-GFP (CEI marker)",
        "pUBI10::GFP:IDD4:SRDX | Columbia",
        "35S::Mlp72983:GFP",
        "phyA-GFP",
        "hy5 35S:GFP",
        "rhd6 WER::GFP | Columbia | Columbia",
        "ColO, pUBI10::IDD4-AA:RFP",
        "pATML1::GFP+CSLD5-csld5",
        "pC2-YFP",
    ):
        mut_val = classify.classify_sample(
            AT, Sample("S", attributes={"genotype": non_neutral}), run()
        )
        assert mut_val.genotype == "mutant / transgenic", (non_neutral, mut_val.genotype)
    assert classify.is_unnamed_mutant("mutant / transgenic", "", "")
    assert classify.is_unnamed_mutant("mutant / transgenic", "mutant | Col-0", "mutant | Col-0")
    assert classify.is_unnamed_mutant(
        "mutant / transgenic", "mutant | mutant | isolate: Arabidopsis sample", ""
    )
    assert not classify.is_unnamed_mutant(
        "mutant / transgenic", "Col-0", "metadata review: Osatg7-1 autophagy mutant."
    )
    assert not classify.is_unnamed_mutant(
        "mutant / transgenic",
        "Col-0 | Col-0",
        "genotype: mutant / transgenic (named in the sample alias)",
    )
    assert not classify.is_unnamed_mutant(
        "mutant / transgenic", "", "", fallback_text="Est_P2_3 | met1 mutant | Est_P2_3"
    )
    assert classify.is_unnamed_mutant(
        "mutant / transgenic", "", "", fallback_text="A. thaliana Col-0 Transgenic line"
    )
    # Wild-type / reference runs whose study-wide experiment_title mentions mutants (PRJEB33339
    # WT_CON_A, PRJEB47979 Col_018D1, PRJEB53354 Est_WT) or whose Treatment mentions a pathogen
    # mutant (PRJEB34959 wt_kv_4h_1) stay wild type / reference instead of unnamed mutant;
    # companion mutant samples extract their mutant gene name into genotype_text.
    exp_33339 = (
        "Illumina HiSeq 2500 sequencing: Single-end sequencing of Arabidopsis thaliana leaf "
        "before and during heat or cold or salt stress in four mediator mutants and WT plants"
    )
    wt_con = classify.classify_sample(
        AT,
        Sample("S", "P6960_101", "WT_CON_A"),
        run(sample_title="P6960_101", experiment_title=exp_33339),
    )
    assert wt_con.genotype == "wild type, accession not stated", wt_con
    med9 = classify.classify_sample(
        AT,
        Sample("S", "P6960_105", "med9_CON_A"),
        run(sample_title="P6960_105", experiment_title=exp_33339),
    )
    assert med9.genotype == "mutant / transgenic" and med9.genotype_text == "med9", med9
    assert not classify.is_unnamed_mutant(med9.genotype, med9.genotype_text)
    est_wt = classify.classify_sample(
        AT,
        Sample("S", "Est_WT_3", "wildtype"),
        run(
            sample_title="Est_WT_3",
            experiment_title="Illumina HiSeq 3000 sequencing: met1 mutants across accessions",
        ),
    )
    assert est_wt.genotype == "wild type, accession not stated", est_wt
    est_p2 = classify.classify_sample(
        AT,
        Sample("S", "Est_P2_3", "met1 mutant"),
        run(sample_title="Est_P2_3", experiment_title="Illumina HiSeq 3000 sequencing"),
    )
    assert est_p2.genotype == "mutant / transgenic" and est_p2.genotype_text == "met1", est_p2
    col0_18d = classify.classify_sample(
        AT,
        Sample("S", "Col_018D1", "Replicate 1 of the genotype Col_0 collected at 18D"),
        run(
            sample_title="Col_018D1",
            experiment_title=(
                "Illumina NovaSeq 6000 sequencing: trehalose 6-phosphate synthase 1 mutant"
            ),
        ),
    )
    assert col0_18d.genotype == "reference (Col-0)", col0_18d
    atac_wt = classify.classify_sample(
        AT,
        Sample(
            "S",
            "wt_kv_4h_1",
            "22 degree, short-day light. Genotype: wt=Col-0. Replicate: 1st biological replicate. "
            "Treatment: Infiltration leaves with Pf0-1:AvrRps4(KRVY135-138AAAA mutant).",
        ),
        run(sample_title="wt_kv_4h_1"),
    )
    assert atac_wt.genotype == "reference (Col-0)", atac_wt
    # "control for <mutant/OE/KO>" names a wild-type control, not a mutant; "under the control of"
    # names a transgenic promoter and stays mutant / transgenic.
    for attrs, expected_geno in (
        (
            {"genotype/variation": "control for KO", "ecotype/background": "Col0"},
            "reference (Col-0)",
        ),
        (
            {"genotype/variation": "control for overexpression", "ecotype/background": "Col0"},
            "reference (Col-0)",
        ),
        (
            {"genotype/variation": "control for induction", "ecotype/background": "Col0"},
            "reference (Col-0)",
        ),
        (
            {"genotype": "Wild type (control for lsm4 mutant)", "ecotype": "Columbia"},
            "reference (Col-0)",
        ),
        (
            {"genotype": "Wild type (control for lsm5/sad1 mutant)", "ecotype": "C24"},
            "other accession / cultivar",
        ),
        (
            {
                "genotype": "Col-0 transformed with PRPL4 CDS under the control of "
                "dexamethasone-inducible promoter"
            },
            "mutant / transgenic",
        ),
    ):
        ctrl_val = classify.classify_sample(AT, Sample("S", attributes=attrs), run())
        assert ctrl_val.genotype == expected_geno, (attrs, ctrl_val.genotype)
    # filter_conflicting_biosamples catches conflicts even when half of a reused BioSample's runs
    # were already marked unresolved, while ignoring non-assay exclusions. A treatment one run
    # does not state is no conflict with another run's control.
    c_keep_ref = rna.Candidate(
        run=run(run_accession="SRR1", sample_accession="SAMN_BAD", study_accession="PRJ1"),
        sample=classify.SampleClass(
            "reference (Col-0)", "control / untreated", "leaf", treatment_canonical="control"
        ),
        genotype_class="reference",
    )
    c_unres_mut = rna.Candidate(
        run=run(run_accession="SRR2", sample_accession="SAMN_BAD", study_accession="PRJ1"),
        sample=classify.SampleClass(
            "mutant / transgenic", "not stated", "leaf", genotype_text="npr1-1"
        ),
        genotype_class="mutant / transgenic",
        reason="unresolved treatment (not stated)",
    )
    c_non_assay = rna.Candidate(
        run=run(run_accession="SRR3", sample_accession="SAMN_OK", study_accession="PRJ1"),
        sample=classify.SampleClass("mutant / transgenic", "treated", "root"),
        genotype_class="mutant / transgenic",
        reason="not standard RNA-seq (ChIP)",
    )
    c_ok = rna.Candidate(
        run=run(run_accession="SRR4", sample_accession="SAMN_OK", study_accession="PRJ1"),
        sample=classify.SampleClass(
            "reference (Col-0)", "control / untreated", "leaf", treatment_canonical="control"
        ),
        genotype_class="reference",
    )
    conflicts, dropped = classify.filter_conflicting_biosamples(
        [c_keep_ref, c_unres_mut, c_non_assay, c_ok]
    )
    assert conflicts == {"SAMN_BAD": ["genotype"]} and dropped == 1, (conflicts, dropped)
    assert c_keep_ref.reason == "conflicting runs share one BioSample (genotype)"
    assert c_ok.reason == ""
    print("PASS genotype, treatment and tissue classes")


def check_assays() -> None:
    for title, label in (
        ("RNAseq_Col0_Polysome", "polysome"),  # underscore before the term
        ("RNA-Seq of Arabidopsis thaliana POT1a IP: cell culture", "IP"),
        ("CK-S IP sequencing data replicate 1", "IP"),
        ("m6A IP rep1", "m6A IP"),
        ("QuantSeq for Arabidopsis thaliana", "3' end"),
        ("Sorghum Root smar2C2", "TSS"),
        ("scRNA-seq of cotyledon", "single-cell"),
        ("TRAP_seq in 35S_LD", "translatome"),
        ("hyl1_p35S_HF-RPL18-IP Rep1", "translatome"),
        ("Control GMUCT Rep1 Arabidopsis thaliana", "degradome"),
        ("icSHAPE library", "RNA structure"),
    ):
        flag = classify.assay_flag(run(experiment_title=title))
        assert flag == f"not standard RNA-seq ({label})", (title, flag)
    for title in ("leaf shape mutants are not here", "Col-0 rosette, ripening", "trapped"):
        assert classify.assay_flag(run(experiment_title=title)) == "", title
    for title in (
        "Arabidopsis leaf spatial transcriptomics",
        "GaST-seq wounding rep1",
        "10x Visium inflorescence",
        "Stereo-seq leaf section",
    ):
        assert classify.assay_flag(run(sample_title=title)) == (
            "not standard RNA-seq (spatial transcriptomics)"
        ), title
    assert (
        classify.assay_flag(
            run(
                experiment_title="NextSeq 500 sequencing",
                study_title="Arabidopsis thaliana spatial transcriptomics of aphid probing",
            )
        )
        == "not standard RNA-seq (spatial transcriptomics)"
    )
    assert (
        classify.assay_flag(
            run(
                experiment_title="dcp5-1 T15 poly rep3 Arabidopsis thaliana RNA-Seq",
                study_title="Polysome profiling of Arabidopsis translatome upon hypertonic stress",
            )
        )
        == "not standard RNA-seq (polysome)"
    )
    assert (
        classify.assay_flag(
            run(
                experiment_title="dcp5-1 T15 input rep3 Arabidopsis thaliana RNA-Seq",
                study_title="Polysome profiling of Arabidopsis translatome upon hypertonic stress",
            )
        )
        == ""
    )
    assert classify.assay_flag(run(library_selection="CAGE")).endswith("(selection CAGE)")
    reference = classify.StudyTitles(AT, []).wild_type
    assert classify.transgene_flag(run(sample_title="35S:SUC2_OE line"), reference)
    study_level = run(experiment_title="RNAseq of rog mutants", sample_title="Col0_cont-rep3")
    assert classify.transgene_flag(study_level, reference) == ""
    assert classify.transgene_flag(study_level | {"sample_title": "rep3"}, reference)
    # Inducible and tagged lines (2026-11-23 gold review).
    for title in (
        "seedlings of VP16-GR (DEX)",
        "pER8-LEC2-72h-R1",
        "VPS34 DN line2_rep3",
        "ECT2 HyperTRIBE FLAG-ADAR",
        "tps1-2 GVG::TPS1",
    ):
        assert classify.transgene_flag(run(sample_title=title), reference), title
    # The line is often named only in the sample alias.
    for alias in (
        "bon123pad4-1_MOCK1",
        "OE-E2Fa-DPa-3",
        "brx_mutant",
        "DN2-4 VPS34 DN",
        "cat2 gsnor1-3 biological replicate 4",
        "eno2-1",
        "WT/p35S::CUC2:GR DEX",
    ):
        assert classify.alias_flag(run(sample_alias=alias), reference), alias
    for alias in (
        "GSM8014186",
        "SAMD01597362",
        "E-MTAB-7203:L5 23 set_A",
        "Col-0_mock_1",
        "WT_KO_line_pool",
        "control-1_S11",
        "GR_leaf_rep1",
        "ENO2-1",
        "Pb0-1",
        "NP3-2",
        "rep1-2",
        "flg22-2",
        "Irradiated or unirradiated",
        "FN.pp5-1",
    ):
        assert classify.alias_flag(run(sample_alias=alias), reference) == "", alias
    # An allele-like code beside a run title saying wild type (rice: we12-1 = WT embryo, 12 h),
    # unless the title names the code's stem or a mutant.
    wt = run(sample_alias="we12-1", experiment_title="WT embryo, 12 hours after imbibition")
    assert classify.alias_flag(wt, reference) == ""
    mt = run(sample_alias="me12-1", experiment_title="mutant embryo, 12 hours after imbibition")
    assert classify.alias_flag(mt, reference)
    listed = run(sample_alias="nrp1 nrp2-1", experiment_title="seedlings: nrp1 nrp2 and WT")
    assert classify.alias_flag(listed, reference)
    for title in ("RNA-seq of Col-0 (control for 10X tpp-KO)", "chromatin interaction network"):
        assert classify.assay_flag(run(experiment_title=title)) == "", title
    assert classify.assay_flag(run(sample_title="chromatin-bound RNA")).endswith("fraction)")
    assert classify.assay_flag(run(sample_title="chromatin rep2 RNA-seq")).endswith("fraction)")
    # Rice PRJNA766175; A. thaliana PRJNA245920.
    for title, label in (
        ("RNA-seq (Repeat 1) of chromatin enriched RNAs of rice shoots.", "subcellular fraction"),
        ("Intermediate sized RNA-seq (Repeat 2) of total RNAs of rice shoots.", "small RNA"),
        ("dcl 234 nrpd1 dsRNAseq rep1", "double-stranded RNA"),
        ("17_L1_dsRNA_enrichment", "double-stranded RNA"),
    ):
        assert classify.assay_flag(run(experiment_title=title)).endswith(f"({label})"), title
    for title in ("RNA-seq (Repeat 1) of total RNAs of rice shoots.", "leaf, dsRNA spray, rep1"):
        assert classify.assay_flag(run(experiment_title=title)) == "", title
    assert classify.usable(run(instrument_platform="OXFORD_NANOPORE")).startswith("not short")
    assert classify.usable(run(library_selection="size fractionation")).startswith("small RNA")

    study = [
        run(experiment_title="x", sample_title="WT_mock_1"),
        run(experiment_title="x", sample_title="WT_heat_1"),
        run(experiment_title="x", sample_title="pif4_mock_1"),
    ]
    rule = classify.StudyTitles(AT, study)
    assert rule.flag(study[0]) == ""
    assert rule.flag(study[1]) == ""  # issue #13: treatment is recorded, not a reason
    plain = classify.SampleClass("reference (Col-0)", "not stated", "leaf")
    assert rule.record(plain, study[1]).treatment_text == "title: heat"
    assert rule.record(plain, study[0]) == plain
    # "Non-Stress" is no stress and "un-treated" no treatment (cotton PRJNA1180205, PRJNA1516114).
    for calm, stressed in (
        ("Root Non-Stress 48H_R1_Gb4", "Root Drought-Stress 48H_R1_Gb4"),
        ("Col-0 no stress", "Col-0 salt stress"),
        ("un-treated ovules", "JA-treated ovules"),
    ):
        pair = [run(sample_title=calm), run(sample_title=stressed)]
        two = classify.StudyTitles(AT, pair)
        assert two.treatment(pair[0]) == "", calm
        assert two.record(plain, pair[1]).treatment == "treated", stressed
    primed = [run(sample_title="no-stress primed rep1"), run(sample_title="control rep1")]
    assert classify.StudyTitles(AT, primed).treatment(primed[0])
    cases = classify.StudyTitles(
        AT, [run(sample_title="Col-0,control,rep1"), run(sample_title="Col-0,case,rep1")]
    )
    assert cases.record(plain, run(sample_title="Col-0,case,rep1")).treatment == "treated"
    hours = classify.StudyTitles(
        AT, [run(sample_title="seedling_0h_rep1"), run(sample_title="seedling_12h_rep1")]
    )
    assert hours.treatment(run(sample_title="seedling_12h_rep1")) == "title: 12h"
    assert hours.treatment(run(sample_title="seedling_0h_rep1")) == ""
    # The study's title says infection; the sample's own title says it was not infected
    # (rice PRJNA818435, A. thaliana PRJEB37046).
    title = "HiSeq X Ten sequencing: Rice transcriptome during sheath blight infection"
    blight = [
        run(experiment_title=title, sample_title="Oryza sativa uninfected_3 (OsUI_3)"),
        run(experiment_title=title, sample_title="gsnor1 without infection 2"),
        run(experiment_title=title, sample_title="infection with Rhizoctonia solani 48 h_3"),
        run(experiment_title=title, sample_title="uninfected adjacent leaf 12h"),
    ]
    sick = classify.StudyTitles(AT, blight)
    kinds = [sick.record(plain, item).treatment for item in blight]
    assert kinds == ["control / untreated"] * 2 + ["treated"] * 2, kinds
    # Unless the sample's title or own text names another treatment (tomato PRJNA905675,
    # A. thaliana PRJNA1364015).
    seq = "Illumina NovaSeq 6000 sequencing: "
    water = [
        run(experiment_title=seq + t, sample_title=t)
        for t in (
            "R2 Non-inoculated + water deficit stress",
            "R1 Non-inoculated + Irrigated",
            "R1 Trichoderma inoculated + water deficit stress",
        )
    ]
    dry = classify.StudyTitles(AT, water)
    kinds = [dry.record(plain, item).treatment for item in water]
    assert kinds == ["treated", "control / untreated", "treated"], kinds
    # A factorial design (A. thaliana PRJNA1177658): PsJN or control, each with or without
    # Botrytis. Only "control non infected" is the control; a mock infection stays a control.
    seq = "Illumina NovaSeq X Plus sequencing: RNA-seq of arabidopsis leaves "
    cells = [
        run(experiment_title=seq + t, sample_title="Plant sample from Arabidopsis thaliana")
        for t in ("PsJN Bc infected 1", "control Bc infected 1", "PsJN non infected 1")
        + ("control non infected 1", "mock infected 1")
    ]
    both = classify.StudyTitles(AT, cells)
    kinds = [both.record(plain, item).treatment for item in cells]
    assert kinds == ["treated"] * 3 + [plain.treatment] * 2, kinds
    assert both.record(plain, cells[1]).treatment_text.startswith("title: infected")
    salty = classify.SampleClass(
        "reference (Col-0)", "not stated", "root", treatment_text="mock-inoculated, 50 mM NaCl"
    )
    salt = run(experiment_title="x", sample_title="Col-0 non-inoculated NaCl rep1")
    assert classify.StudyTitles(AT, [salt]).record(salty, salt).treatment == "treated"
    salt = run(experiment_title="x", sample_title="Col-0 non-inoculated rep1")
    assert classify.StudyTitles(AT, [salt]).treatment(salt, salty.treatment_text) == ""
    assert "no wild-type marker" in rule.flag(study[2])
    # A wild type named as the control of a mutant experiment stays.
    control = [
        run(experiment_title="cbp80 RNA-seq", sample_title="wild-type control for cbp80 mutant"),
        run(experiment_title="cbp80 RNA-seq", sample_title="cbp80 mutant rep1"),
    ]
    rule = classify.StudyTitles(AT, control)
    assert rule.flag(control[0]) == ""
    assert "names a mutant" in rule.flag(control[1])
    # A mutant named only in a title every run shares says nothing about each run.
    shared = [
        run(experiment_title="gatcab mutant RNA-seq", sample_title="WT rep1"),
        run(experiment_title="gatcab mutant RNA-seq", sample_title="WT rep2"),
    ]
    rule = classify.StudyTitles(AT, shared)
    assert rule.flag(shared[0]) == "" and rule.flag(shared[1]) == ""
    # ...and a shared alias naming WT does not give the mutant runs a wild-type marker.
    listed = [
        run(sample_alias="RNA-seq analysis of WT, pskr1 and stop1", sample_title="pskr1 rep1"),
        run(sample_alias="RNA-seq analysis of WT, pskr1 and stop1", sample_title="WT rep1"),
    ]
    rule = classify.StudyTitles(AT, listed)
    assert "no wild-type marker" in rule.flag(listed[0])
    assert rule.flag(listed[1]) == ""
    # A run-specific experiment title naming a mutant overrides a wild-type sample title.
    own = [
        run(experiment_title="RNA-seq of pif4 mutant", sample_title="WT rep1"),
        run(experiment_title="RNA-seq of Col-0", sample_title="WT rep2"),
    ]
    rule = classify.StudyTitles(AT, own)
    assert rule.flag(own[0]) != "" and rule.flag(own[1]) == ""
    # issue #13: a treatment stated only in the study text comes from data/treatments.yaml
    known = treatment_ontology.term_ids() | {"other", classify.CURATED_CONTROL}
    treated = run(run_accession="DRR737567", study_accession="PRJDB36269")
    assert "nitrogen deprivation" in classify.curated_treatment("Oryza_sativa", treated)
    assert classify.curated_treatment("Oryza_sativa", run(run_accession="DRR1")) == ""
    for folder, entries in yaml.safe_load((DATA / "treatments.yaml").read_text()).items():
        assert all(e.get("why") and e.get("treatment") for e in entries), folder
        stimuli = [e.get("stimulus", "other").split("+") for e in entries]
        assert all(known.issuperset(s) and s == sorted(set(s)) for s in stimuli), folder
    # Titles that only suggest a treatment are settled in data/study_treatments.tsv.
    with (DATA / "study_treatments.tsv").open(newline="") as handle:
        settled = list(csv.DictReader(handle, delimiter="\t"))
    accessions = [(row["species"], name) for row in settled for name in row["runs"].split()]
    assert len(set(accessions)) == len(accessions) > 12_000
    assert all(row["treatment"] and row["evidence"] for row in settled)  # some runs name no study
    named = [row["stimulus"].split("+") for row in settled if row["stimulus"]]
    assert all(known >= {part.split(":")[0] for part in s} and s == sorted(set(s)) for s in named)
    plain = [row for row in settled if row["treatment"] in ("control", classify.NO_TREATMENT)]
    assert not any(row["stimulus"] for row in plain)
    # A study decision names the stimulus itself, or says that nothing was compared.
    told = {
        "SRR1": ("INA, 24 h", "salicylic_acid"),
        "SRR2": (classify.NO_TREATMENT, ""),
        "SRR3": (classify.CURATED_CONTROL, ""),
    }
    with mock.patch.object(classify, "study_treatments", lambda folder: told):
        for accession, expected in (
            ("SRR1", ("treated", "salicylic_acid", "24 h")),
            ("SRR2", ("not stated", "", "")),
            ("SRR3", ("control / untreated", "control", "")),
            ("SRR4", ("uncertain (title suggests treatment)", "grafting", "")),
        ):
            titled = run(run_accession=accession, study_accession="PRJX", sample_title="grafted 1")
            hot = Sample("S", title="grafted 1")
            found = classify.classify_sample(species.load("Oryza_sativa"), hot, titled)
            found = classify.StudyTitles(species.load("Oryza_sativa"), [titled]).record(
                found, titled
            )
            got = (found.treatment, found.treatment_canonical, found.treatment_timepoint)
            assert got == expected, (accession, got)
    # The treatment field of some records holds the replicate or the assay.
    for text in ("rep 2", "Biological replicate 3", "ATAC", "TDE1"):
        plain_field = Sample("S", attributes={"treatment": text})
        found = classify.classify_sample(
            species.load("Oryza_sativa"), plain_field, run(run_accession="SRR9")
        )
        assert (found.treatment, found.treatment_text) == ("not stated", ""), found
    assert not [a for f, a in accessions if a in classify.curated_treatments(f)]
    for folder, accession, title, expected in (
        # Doxycycline stops translation in mitochondria here; it selects no transgenic plants.
        ("Arabidopsis_thaliana", "SRR26319254", "seedlings", ("treated", "chemical_inhibitor")),
        ("Arabidopsis_thaliana", "SRR13344615", "Bur-0", ("control / untreated", "control")),
    ):
        told = run(run_accession=accession, study_accession="PRJX", sample_title=title)
        others = [told, run(run_accession="SRR2", study_accession="PRJX", sample_title="mock 1")]
        coded = classify.classify_sample(species.load(folder), Sample("S", title=title), told)
        coded = classify.StudyTitles(species.load(folder), others).record(coded, told)
        assert (coded.treatment, coded.treatment_canonical) == expected, coded
    check_study_labels()
    # A stimulus the cached model answer misread ("Non-Pi stress" as no stress, rice
    # PRJNA1067651) is named in data/treatments.yaml, with its evidence.
    starved = run(run_accession="SRR27683499", study_accession="PRJNA1067651")
    sample = Sample("SAMN2", attributes={"treatment": "Non-Pi stress of day 3"})
    named = classify.classify_sample(species.load("Oryza_sativa"), sample, starved)
    assert (named.treatment, named.treatment_canonical, named.treatment_basis) == (
        "treated",
        "phosphate_deficiency",
        "curated",
    ), named
    assert "Non-Pi stress of day 3" in named.treatment_text, named
    assert classify.curated_stimulus("Oryza_sativa", treated) == ""
    # Codes whose meaning only the study description gives: Eplus roots carry an endophyte.
    for accession, expected in (
        ("SRR39623924", "beneficial_microbe"),
        ("SRR39623953", classify.CURATED_CONTROL),
    ):
        coded = run(run_accession=accession, study_accession="PRJNA1495289")
        assert classify.curated_stimulus("Arabidopsis_thaliana", coded) == expected, accession
    # Time zero of that series is starved but not resupplied yet.
    zero = run(run_accession="DRR737566", study_accession="PRJDB36269")
    assert classify.curated_stimulus("Oryza_sativa", zero) == "nitrogen_deficiency"
    # What the words of these records say is not what the sample got: EL is excess light, "0 mM
    # NaCl" stands beside a protocol with every dose, Mock is in a whitefly study, and a shift
    # down to moderate temperature is no heat.
    for folder, study, accession, told_treatment, expected in (
        ("Arabidopsis_thaliana", "PRJNA1465850", "SRR38566306", "EL", ("treated", "high_light")),
        (
            "Arabidopsis_thaliana",
            "PRJNA1465850",
            "SRR38566300",
            "S+EL+HS",
            ("treated", "heat+high_light+salt"),
        ),
        (
            "Arabidopsis_thaliana",
            "PRJNA1214420",
            "SRR32087941",
            "",
            ("control / untreated", "control"),
        ),
        (
            "Arabidopsis_thaliana",
            "PRJNA1214420",
            "SRR32087936",
            "",
            ("treated", "insect_herbivory"),
        ),
        (
            "Arabidopsis_thaliana",
            "PRJNA318918",
            "SRR3403542",
            "temperature shift",
            ("treated", "other"),
        ),
        (
            "Glycine_max",
            "PRJNA1577249",
            "SRR42301635",
            "0 mM NaCl (control) | 0, 75 or 150 mM NaCl",
            ("control / untreated", "control"),
        ),
    ):
        told = run(run_accession=accession, study_accession=study)
        attributes = {"treatment": told_treatment} if told_treatment else {}
        named = classify.classify_sample(
            species.load(folder), Sample("SAMN4", attributes=attributes), told
        )
        assert (named.treatment, named.treatment_canonical) == expected, (accession, named)
    # One arm of an experiment is the control of the other, whatever the study's title says;
    # the phr1 phl2 records name only the mutant's background (label audit, 2026-12-27).
    mutant = "mutant / transgenic"
    for folder, study, accession, title, record, expected in (
        *(
            ("Arabidopsis_thaliana", study, accession, title, {"ecotype": "Col-0"}, expected)
            for study, accession, title, expected in (
                ("PRJNA722035", "SRR14240558", "aplus_1_2", (mutant, "control")),
                ("PRJNA722477", "SRR14252990", "mutP3", (mutant, "control")),
                ("PRJNA717818", "SRR14085644", "a1_3", ("reference (Col-0)", "control")),
                ("PRJNA846134", "SRR19592003", "wild type in darkness 3", (None, "control")),
                ("PRJDB35587", "DRR703329", "Col-0 Dark CAGE-seq", (None, "control")),
                ("SRP199385", "SRR9117196", "s14_TSS-Seq_hen2_RT_rep1", (None, "control")),
            )
        ),
        ("Sorghum_bicolor", "PRJNA1046450", "SRR26989938", "timepoint 12h", {}, (None, "other")),
        ("Oryza_sativa", "PRJNA1046450", "SRR26989986", "timepoint 12h", {}, (None, "other")),
    ):
        named = classify.classify_sample(
            species.load(folder),
            Sample("SAMN5", title=title, attributes=record),
            run(run_accession=accession, study_accession=study, sample_title=title),
        )
        assert named.treatment_canonical == expected[1], (accession, named)
        assert expected[0] in (None, named.genotype), (accession, named)
        assert (named.treatment == "control / untreated") == (expected[1] == "control"), named
    for study, title, record, tissue in (
        ("PRJDB5793", "2 days after germination planta", {"tissue": "seed"}, "seedling"),
        ("PRJNA1464623", "snATAC_Athaliana_shoot2", {"tissue": "seedling"}, "shoot"),
        ("PRJNA1464623", "snATAC_Athaliana_root2", {"tissue": "root"}, "root"),
    ):
        named = classify.classify_sample(
            species.load("Arabidopsis_thaliana"),
            Sample("SAMN6", title=title, attributes=record),
            run(study_accession=study, sample_title=title),
        )
        assert named.tissue == tissue, (study, title, named)
    # A protocol that describes both groups says nothing about one sample; its title does
    # (rapeseed PRJNA1392483). Wild plants of a field study are no controls (PRJEB89549).
    both = (
        "The young seedlings were divided into two groups: the control group cultivated under "
        "normal conditions and the treatment group submerged in water for 24 hours"
    )
    for folder, study, title, attributes, expected in (
        (
            "Brassica_napus",
            "PRJNA1392483",
            "Resistant rapeseed treated by submergence-bio rep 3",
            {"treatment": both},
            ("treated", "hypoxia_flooding"),
        ),
        (
            "Brassica_napus",
            "PRJNA1392483",
            "Resistant rapeseed control-bio rep 3",
            {"treatment": both},
            ("control / untreated", "control"),
        ),
        ("Arabidopsis_thaliana", "PRJEB89549", "C166", {}, ("other condition", "other")),
        # Codes: BL is brassinolide, not blue light; CLA the corn leaf aphid; C a control.
        (
            "Arabidopsis_thaliana",
            "PRJNA615658",
            "BL_8hr_2",
            {"treatment": "BL"},
            ("treated", "brassinosteroid"),
        ),
        (
            "Arabidopsis_thaliana",
            "PRJNA817005",
            "10 m_C_B",
            {"treatment": "C"},
            ("control / untreated", "control"),
        ),
        (
            "Zea_mays",
            "PRJNA661336",
            "Mp708-0h-CLA-R3",
            {"treatment": "CLA"},
            ("control / untreated", "control"),
        ),
        (
            "Zea_mays",
            "PRJNA661336",
            "Mp708-24h-CLA-R2",
            {"treatment": "CLA"},
            ("treated", "insect_herbivory"),
        ),
        (
            "Vitis_vinifera",
            "PRJNA541089",
            "C11_R1",
            {"treatment": "C"},
            ("control / untreated", "control"),
        ),
        # Day 0 is before the cold; the dark ground samples of a spaceflight study did not fly.
        (
            "Arabidopsis_thaliana",
            "PRJNA494179",
            "cold_0d_poly(A)+ rep2",
            {"treatment": "0 day post cold treatment"},
            ("control / untreated", "control"),
        ),
        (
            "Arabidopsis_thaliana",
            "PRJNA1069768",
            "Ground control, Ws, Dark, bio rep1",
            {},
            ("treated", "darkness"),
        ),
        # MF is Monilinia fructicola and CT the untreated fruit, by the experiment titles.
        (
            "Prunus_persica",
            "PRJNA1035538",
            "MF_12_replicate 1",
            {"treatment": "MF_12_replicate 1"},
            ("treated", "fungal_pathogen:monilinia"),
        ),
        (
            "Prunus_persica",
            "PRJNA1040451",
            "CT_24_replicate 2",
            {"treatment": "CT_24_replicate 2"},
            ("control / untreated", "control"),
        ),
        # A title that says control stands when the treatment field holds only a time.
        (
            "Glycine_max",
            "PRJNA478017",
            "12 Hours Rag1 Control",
            {"treatment": "12 Hours"},
            ("control / untreated", "control"),
        ),
    ):
        told = run(run_accession="SRR1", study_accession=study, sample_title=title)
        sample = Sample("SAMN5", title=title, attributes=attributes)
        named = classify.classify_sample(species.load(folder), sample, told)
        named = classify.StudyTitles(species.load(folder), [told]).record(named, told)
        assert (named.treatment, named.treatment_canonical) == expected, (title, named)
    # "avrrps4 carrying" is the bacterium that infects Col-0 plants (PRJEB34958, title col_kv_4h).
    told = run(run_accession="ERR3604600", study_accession="PRJEB34958", sample_title="col_kv_4h")
    infected = Sample("SAMEA1", title="col_kv_4h", attributes={"genotype": "avrrps4 carrying"})
    named = classify.classify_sample(species.load("Arabidopsis_thaliana"), infected, told)
    assert "Col-0" in named.genotype_text and "avrrps4" not in named.genotype_text, named
    assert named.genotype.startswith("reference"), named
    # Pearl millet PRJNA926343 writes "heat" for its 25 C controls too; its 42 C runs stay treated.
    heat = Sample("SAMN3", attributes={"treatment": "heat"})
    millet = species.load("Pennisetum_glaucum")
    for accession, expected in (
        ("SRR23185784", ("control / untreated", "control")),
        ("SRR23185787", ("treated", "heat")),
    ):
        told = run(run_accession=accession, study_accession="PRJNA926343")
        named = classify.classify_sample(millet, heat, told)
        assert (named.treatment, named.treatment_canonical) == expected, named
        if expected[1] == "control":  # a title that says "heat" does not undo it
            told["sample_title"] = "heat rep1"
            assert classify.StudyTitles(millet, [told]).record(named, told) == named
    # Hours of zeocin damage DNA (moss PRJDB8603); the class for transformant selection is excluded.
    moss = Sample("SAMN4", attributes={"treatment": "medium with zeocin for 6 hours"})
    told = run(run_accession="DRR186556", study_accession="PRJDB8603")
    named = classify.classify_sample(species.load("Physcomitrium_patens"), moss, told)
    assert named.treatment_canonical == "chemical_inhibitor", named
    print("PASS assay flags (lookarounds, not \\b), transgene and within-study title rules")


def served(name: str, layout: str, *mates: tuple[str, int]) -> dict[str, str]:
    urls = ";".join(f"ftp.sra.ebi.ac.uk/vol1/fastq/X/{name}/{name}{m}.fastq.gz" for m, _ in mates)
    sizes = ";".join(str(size) for _, size in mates)
    return run(run_accession=name, library_layout=layout, fastq_ftp=urls, fastq_bytes=sizes)


def check_files() -> None:
    one = files.resolve(served("SRR20079009", "PAIRED", ("", 493170989)))
    assert one.reason == "paired run served as one file", one
    pair = files.resolve(served("SRR2", "SINGLE", ("_1", 9_000_000), ("_2", 9_000_000)))
    assert pair.layout == "paired" and pair.read2.endswith("SRR2_2.fastq.gz"), pair
    three = served("SRR3", "PAIRED", ("", 5_000_000), ("_1", 9_000_000), ("_2", 9_000_000))
    assert files.resolve(three).layout == "paired"
    single = files.resolve(served("SRR4", "SINGLE", ("", 9_000_000)))
    assert single.layout == "single" and single.read1.startswith("https://ftp.sra.ebi.ac.uk/")
    assert files.resolve(served("SRR5", "SINGLE", ("", 999_999))).reason == "FASTQ under 1 MB"
    assert files.resolve(run()).reason == "no read files"
    print("PASS read files from ENA's served list")


def fastq(n: int, length: int = 50) -> bytes:
    return b"".join(b"@r%d\n%s\n+\n%s\n" % (i, b"A" * length, b"I" * length) for i in range(n))


def chunks_of(data: bytes) -> Iterator[bytes]:
    for start in range(0, len(data), 1000):
        yield data[start : start + 1000]


def check_strand() -> None:
    assert strand.call(19_000, 1_000) == "forward"
    assert strand.call(100, 2_900) == "reverse"
    assert strand.call(1_500, 1_500) == "unstranded"
    assert strand.call(2_100, 900) == "strandedness unclear"
    assert strand.call(1_000, 900) == "too few reads on genes"
    item = strand.result("SRR1", 20_000, 9_000, 1_000)
    assert (item.forward_fraction, item.gene_fraction) == ("0.900", "0.500"), item

    # Two gzip members, as some uploads are; records stream across chunk boundaries.
    data = gzip.compress(fastq(30)) + gzip.compress(fastq(30))
    assert len(list(strand.fastq_records(chunks_of(data)))) == 60
    for broken, message in (
        (fastq(5) + b"@r\nAAAA\n+\nII\n", "invalid"),
        (fastq(5) + b"@r\nAA\0A\n+\nIIII\n", "NUL"),
        (fastq(5) + b"@r\nAAAA\n", "truncated"),
    ):
        rejects(lambda b=broken: list(strand.fastq_records(chunks_of(gzip.compress(b)))), message)

    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "SRR1.fq"
        calls: list[str] = []

        def flaky(url: str) -> Iterator[bytes]:
            calls.append(url)
            body = fastq(10) if len(calls) > 1 else fastq(3) + b"@r\nAA\0A\n+\nIIII\n"
            return chunks_of(gzip.compress(body))

        assert strand.sample_reads("SRR1", "u", target, reads=8, chunks=flaky, pause=0) == 8
        assert len(calls) == 2, calls  # the NUL-corrupted first download was retried
        lines = target.read_text().splitlines()
        assert lines[0] == "@SRR1:r0" and len(lines) == 32
        assert strand.sample_reads("SRR1", "u", target, chunks=flaky) == 8  # resumed

        def broken(url: str) -> Iterator[bytes]:
            return chunks_of(gzip.compress(fastq(3) + b"@r\nAA\0A\n+\nIIII\n"))

        short = Path(tmp) / "SRR2.fq"
        # Three valid reads before a fault on every attempt: too few to keep, so it failed.
        assert strand.sample_reads("SRR2", "u", short, reads=8, chunks=broken, pause=0) == 0
        assert not short.exists()

        core = Path(tmp) / "core"
        core.write_text("SRR1:r0\tAssigned\t1\tg\nSRR1:r1\tUnassigned_NoFeatures\t0\tNA\n")
        assert strand.assigned(core) == {"SRR1": 1}

        store = Path(tmp) / "calls.tsv"
        header = "run\tstrandedness\treads_sampled\tforward_reads\treverse_reads\t"
        store.write_text(
            header + "forward_fraction\tgene_fraction\nSRR1\treverse\t20000\t1\t9\t0.1\t0.5\n"
        )
        assert strand.load_calls(store)["SRR1"].reverse_reads == 9

        # Multi-member / BGZF .gff3.gz must not truncate after the first gzip member.
        gff = Path(tmp) / "genes.gff3.gz"
        gff.write_bytes(
            gzip.compress(b"chr1\t.\tgene\t1\t10\n") + gzip.compress(b"chr2\t.\tgene\t1\t10\n")
        )
        fake_gffread = Path(tmp) / "fake_gffread.py"
        fake_gffread.write_text(
            f"#!{sys.executable}\n"
            "import pathlib, sys\n"
            "pathlib.Path(sys.argv[sys.argv.index('-o') + 1]).write_text("
            "pathlib.Path(sys.argv[1]).read_text())\n"
        )
        fake_gffread.chmod(0o755)
        gtf_dir = Path(tmp) / "gtf"
        gtf_dir.mkdir()
        gtf = strand.annotation_gtf(gff, strand.Tools("star", "fc", str(fake_gffread)), gtf_dir)
        assert gtf.read_text().splitlines() == ["chr1\t.\tgene\t1\t10", "chr2\t.\tgene\t1\t10"]
        # A gene whose exons hang on the gene itself has no gene_id in gffread's GTF (RefSeq
        # Brassica napus): it is its own gene. A GTF cached before is repaired too.
        exon = 'chr1\tRefSeq\texon\t1\t10\t.\t+\t.\ttranscript_id "gene-LOC1"; gene_name "LOC1";'
        named = 'chr1\tRefSeq\texon\t20\t30\t.\t+\t.\ttranscript_id "rna-X1"; gene_id "gene-X";'
        gtf.write_text(f"{exon}\n{named}\n")
        gtf = strand.annotation_gtf(gff, strand.Tools("star", "fc", str(fake_gffread)), gtf_dir)
        fixed = exon.replace("transcript_id", 'gene_id "gene-LOC1"; transcript_id')
        assert gtf.read_text().splitlines() == [fixed, named]
    rejects(
        lambda: strand.Tools.find(star="/missing/STAR", featurecounts="/x", gffread="/x"), "STAR"
    )
    print("PASS strandedness calls, FASTQ validation, retried downloads and resumable calls")


def check_unindexed_runs() -> None:
    """Released runs that ENA lists with no taxon come back with their released BioSample."""
    rice = species.load("Oryza_sativa")
    released = {
        run: {"run": run, "sample": f"SAMN{run[-1]}", "in_sheet": "yes"}
        for run in ("SRR1", "SRR2", "SRR3", "SRR4")
    }
    records = "run_accession\tsample_accession\ttax_id\tscientific_name\tlibrary_strategy\n"
    records += "SRR2\tSAMN92\t\t\tRNA-Seq\n"  # new BioSample not mirrored yet
    records += "SRR3\tSAMN93\t4532\tOryza australiensis\tRNA-Seq\n"  # moved to another taxon
    with tempfile.TemporaryDirectory() as tmp:
        archive = Archive(Path(tmp), fetcher=lambda _u, _d: records)
        sibling = {"run_accession": "SRR1", "sample_accession": "SAMN2"}
        sibling["scientific_name"] = "Oryza sativa Japonica Group"
        restored = rna.unindexed_runs(rice, archive, [sibling], released)
    assert [(r["run_accession"], r["sample_accession"]) for r in restored] == [("SRR2", "SAMN2")]
    assert restored[0]["scientific_name"] == "Oryza sativa Japonica Group"
    print("PASS released runs without a taxon at ENA are restored")


def check_duplicates() -> None:
    reads = {"SRR1": b"A", "SRR2": b"C", "SRR3": b"A", "SRR4": b"G"}

    def head(url: str) -> bytes:
        return gzip.compress(b"@x\n%s\n+\nI\n" % (reads[url] * 20) * 60)

    # A file written again in a slightly different order is a copy; a few common reads are not.
    first = [f"{i:05d}" for i in range(50)]
    assert duplicates.same_reads(first, [*first[15:], *(f"x{i}" for i in range(15))])
    assert not duplicates.same_reads(first, [*first[:4], *(f"x{i}" for i in range(46))])
    assert not duplicates.same_reads(["AAAA"] * 50, ["AAAA"] * 49 + ["CCCC"])
    # Files that start with reads of N only are not shown to be copies.
    assert not duplicates.same_reads(["NNNN"] * 50, ["NNNN"] * 50)
    assert duplicates.same_reads(["NNNN"] * 48 + ["ACGT"] * 2, ["NNNN"] * 48 + ["ACGT"] * 2)
    counts = {"SRR1": "12345678", "SRR2": "12345678", "SRR3": "12345678", "SRR4": "2000000"}
    assert duplicates.candidate_groups(counts) == [["SRR1", "SRR2", "SRR3"]]
    with tempfile.TemporaryDirectory() as tmp:
        cache = Path(tmp)
        # Offline mode must never invoke fetch on uncached runs.
        assert (
            duplicates.find(
                counts,
                {r: r for r in counts},
                cache,
                fetch=lambda _u: (_ for _ in ()).throw(AssertionError("offline fetch")),
                offline=True,
            )
            == {}
        )
        found = duplicates.find(counts, {r: r for r in counts}, cache, fetch=head)
        assert found == {"SRR3": "SRR1"}, found
        # A run kept in the last release stays; the lower accession becomes its duplicate.
        kept = duplicates.find(counts, {r: r for r in counts}, cache, fetch=head, prefer={"SRR3"})
        assert kept == {"SRR1": "SRR3"}, kept
        both = duplicates.find(
            counts, {r: r for r in counts}, cache, fetch=head, prefer={"SRR1", "SRR3"}
        )
        # A release that kept both counted the same reads twice: the first one stays.
        assert both == {"SRR3": "SRR1"}, both
        assert duplicates.unread(counts, cache) == []
        assert duplicates.unread(counts | {"SRR8": "123457", "SRR9": "123457"}, cache) == [
            "SRR8",
            "SRR9",
        ]
        assert set(json.loads((cache / "first-reads.json").read_text())) == {
            "SRR1",
            "SRR2",
            "SRR3",
        }
        assert not list(cache.glob("*.part"))
        # Offline mode reuses cached first-reads.json without fetching.
        assert duplicates.find(
            counts,
            {r: r for r in counts},
            cache,
            fetch=lambda _u: (_ for _ in ()).throw(AssertionError("offline fetch")),
            offline=True,
        ) == {"SRR3": "SRR1"}
        # Concurrent Archive.request() writes to the same URL must not collide on .part files.
        from concurrent.futures import ThreadPoolExecutor

        arch = Archive(cache / "concurrent", fetcher=lambda _u, _d: "ok")
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(lambda _: arch.request("https://example.test/same"), range(16)))
        assert results == ["ok"] * 16
        assert not list((cache / "concurrent").rglob("*.part"))
    # Multi-member / BGZF FASTQ prefixes must read across gzip members (and survive truncation).
    m1 = gzip.compress(b"@r1\nAAAA\n+\nIIII\n@r2\nCCCC\n+\nIIII\n")
    m2 = gzip.compress(b"@r3\nGGGG\n+\nIIII\n@r4\nTTTT\n+\nIIII\n")
    assert duplicates.first_sequences(m1 + m2) == ["AAAA", "CCCC", "GGGG", "TTTT"]
    assert duplicates.first_sequences(m1 + b"\x1f\x8b") == ["AAAA", "CCCC"]
    try:
        duplicates.first_sequences(b"not gzip")
    except zlib.error:
        pass
    else:
        raise AssertionError("expected zlib.error on non-gzip input")
    print("PASS duplicate submissions by equal read counts and first reads")


def check_measured_copies() -> None:
    """Copies whose first reads the archive did not serve (peanut PRJNA1259747 holds 500 samples
    twice) are found by their read count and strand measurement."""

    def candidate(run: str, count: str, forward: str, genes: str) -> rna.Candidate:
        call = strand.StrandCall(run, "reverse", 20000, 0, 0, forward, genes)
        return rna.Candidate({"run_accession": run, "read_count": count}, call=call)

    kept = [
        candidate("SRR29012025", "25359579", "0.021", "0.713"),
        candidate("SRR33516404", "25359579", "0.021", "0.713"),
        candidate("SRR33516405", "25359579", "0.022", "0.713"),  # another library
        candidate("SRR7", "20000000", "0.021", "0.713"),  # a round count says nothing
        candidate("SRR8", "20000000", "0.021", "0.713"),
        candidate("SRR9", "31234567", "NA", "NA"),  # not measured
        candidate("SRR10", "31234567", "NA", "NA"),
    ]
    every = [c.run["run_accession"] for c in kept]
    assert rna.measured_copies(kept, every, ()) == {"SRR33516404": "SRR29012025"}
    # First reads that were compared settle it; one missing side is enough to need this check.
    assert rna.measured_copies(kept, (), ()) == {}
    assert rna.measured_copies(kept, ["SRR33516404"], ()) == {"SRR33516404": "SRR29012025"}
    # A published run stays, and its copy leaves; of two published runs the first stays.
    assert rna.measured_copies(kept, every, {"SRR33516404"}) == {"SRR29012025": "SRR33516404"}
    both = {"SRR29012025", "SRR33516404"}
    assert rna.measured_copies(kept, every, both) == {"SRR33516404": "SRR29012025"}
    print("PASS copies by read count and measurements where first reads are missing")


def check_writers() -> None:
    source = json.loads((writers.SCHEMAS / "SOURCE.json").read_text())
    for name, digest in source["sha256"].items():
        assert hashlib.sha256((writers.SCHEMAS / name).read_bytes()).hexdigest() == digest, name
    assert "rna-seq.samples.schema.json" in source["sha256"]
    assert writers.header("rna-seq") == [
        "sample_id",
        "species",
        "read1_url",
        "read2_url",
        "strandedness",
        "reference_fasta",
        "reference_annotation",
        "organelle_contigs",
    ]
    row = {
        "sample_id": "P_leaf_S_SRR1",
        "species": "Arabidopsis_thaliana",
        "read1_url": "https://x.org/SRR1.fastq.gz",
        "read2_url": "-",
        "strandedness": "reverse",
        "reference_fasta": "genome.fa.gz",
        "reference_annotation": "genes.gff3.gz",
        "organelle_contigs": "ChrC,ChrM",
    }
    writers.validate("rna-seq", [row])
    rejects(lambda: writers.validate("rna-seq", [row | {"strandedness": "unclear"}]), "schema")
    rejects(lambda: writers.validate("rna-seq", [row, row]), "repeats")
    with tempfile.TemporaryDirectory() as tmp:
        bad = [{"run": "SRR1", "in_sheet": "no", "reason_left_out": ""}]
        rejects(lambda: writers.write_runs_qc(Path(tmp) / "qc.tsv", bad), "in_sheet=no")
        # The genotype column never calls a run "reference" that its class does not.
        uncertain = "uncertain (title suggests mutant)"
        classes = {
            "SRR1": ("reference", "reference (Col-0)", "reference (Col-0)"),
            "SRR2": (
                "mutant / transgenic",
                "reference (Col-0)",
                "mutant / transgenic (background Col-0)",
            ),
            "SRR3": (uncertain, "reference (Col-0)", "uncertain (the record says Col-0)"),
            "SRR4": (uncertain, uncertain, uncertain),
            "SRR5": ("reference", "wild type, accession not stated", None),
            "SRR6": ("", "reference (Col-0)", "reference (Col-0)"),
        }
        kept = {"in_sheet": "yes", "reason_left_out": "", "study": "P", "sample_id": "s"}
        rows = [
            kept | {"run": name, "genotype_class": label, "genotype": text}
            for name, (label, text, _) in classes.items()
        ]
        writers.write_runs_qc(Path(tmp) / "qc.tsv", rows)
        for name, row in load_runs_qc(Path(tmp) / "qc.tsv").items():
            assert row["genotype"] == (classes[name][2] or classes[name][1]), (name, row)
            assert row["genotype_class"] == classes[name][0], (name, row)
    print("PASS vendored schemas match SOURCE.json; header, schema and runs-qc invariants")


def fixture_fetch(url: str, data: bytes | None) -> str:
    if url.endswith("/search"):
        assert data is not None and b"tax_eq%283702%29" in data, data
        return (FIXTURES / "ena-runs.tsv").read_text()
    if "/browser/api/xml/" in url:
        return (FIXTURES / "ena-samples.xml").read_text()
    raise AssertionError(url)


def check_stopped_measuring() -> None:
    """A build stopped before its first batch leaves an empty calls.tsv: the next one writes the
    header, so its own calls can be read back."""
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        (work / "calls.tsv").touch()
        batches: list[int] = []

        def count(batch: dict[str, int], *_: object) -> list[strand.StrandCall]:
            batches.append(len(batch))
            return [strand.result(run, reads, 0, 0) for run, reads in batch.items()]

        def measure() -> dict[str, strand.StrandCall]:
            urls = {"SRR1": "u", "SRR2": "u"}
            tools = strand.Tools("STAR", "featureCounts", "gffread", 1)
            return strand.measure(urls, work, work, work, tools, log=lambda _: None)

        with (
            mock.patch.object(strand, "annotation_gtf", lambda *_: work),
            mock.patch.object(strand, "sample_reads", lambda *_: 20000),
            mock.patch.object(strand, "count_batch", count),
        ):
            assert set(measure()) == set(measure()) == {"SRR1", "SRR2"}
        assert batches == [2]  # the second build measured nothing again
    print("PASS an empty results file gets its header")


def check_refused_connections() -> None:
    """A refused connection is tried again, up to a limit; any other error is raised at once.
    Every download of the sheets goes through it (ENA refused half of them on 2026-12-22)."""
    waits: list[float] = []
    calls: list[int] = []
    answer = cast(HTTPResponse, object())

    def server(refusals: int, reason: OSError) -> Callable[..., HTTPResponse]:
        def opener(_request: Request, timeout: float) -> HTTPResponse:
            calls.append(1)
            assert timeout == 7
            if len(calls) <= refusals:
                raise URLError(reason)
            return answer

        return opener

    def fetch(refusals: int, reason: OSError, attempts: int = 12) -> HTTPResponse:
        calls.clear()
        waits.clear()
        opener = server(refusals, reason)
        return connect.open_url(Request("http://x"), 7, attempts, opener, waits.append)

    refused = ConnectionRefusedError(111, "Connection refused")
    assert fetch(8, refused) is answer and len(calls) == 9
    assert waits == [1, 2, 3, 4, 5, 5, 5, 5]
    rejects(lambda: fetch(99, refused, attempts=3), "refused")
    assert len(calls) == 3
    rejects(lambda: fetch(1, TimeoutError("timed out")), "timed out")
    assert len(calls) == 1 and not waits
    for module in (archives, probes, strand):
        assert not hasattr(module, "urlopen") and module.open_url is connect.open_url
    print("PASS refused connections are tried again; other errors are not")


def check_archive_retries() -> None:
    attempts: list[int] = []

    def throttled(url: str, data: bytes | None) -> str:
        attempts.append(1)
        if len(attempts) < 3:
            raise HTTPError(url, 429, "slow down", Message(), None)
        return "a\tb\n1\t2\n"

    with tempfile.TemporaryDirectory() as tmp:
        waits: list[float] = []
        archive = Archive(Path(tmp), fetcher=throttled, sleep=waits.append)
        assert archive.request("https://x/search", {"q": "1"}) == "a\tb\n1\t2\n"
        assert waits == [2.0, 4.0] and archive.requests == 1
        assert Archive(Path(tmp), offline=True).request("https://x/search", {"q": "1"})
        rejects(lambda: Archive(Path(tmp), offline=True).request("https://x/other"), "offline")
    print("PASS ENA requests back off on 429, are cached by request and work offline")

    def unknown_sample(url: str, data: bytes | None) -> str:
        names = url.rsplit("/", 1)[-1].split(",")
        if "SAMN2" in names:
            raise HTTPError(url, 404, "not found", Message(), None)
        return (
            "<SAMPLE_SET>"
            + "".join(f'<SAMPLE accession="{n}"><TITLE>t</TITLE></SAMPLE>' for n in names)
            + "</SAMPLE_SET>"
        )

    with tempfile.TemporaryDirectory() as tmp:
        arch = Archive(Path(tmp), fetcher=unknown_sample)
        found = arch.samples(["SAMN1", "SAMN2", "SAMN3"])
        assert not found["SAMN1"].missing and not found["SAMN3"].missing, found
        assert found["SAMN2"].missing, found
        # Repeated samples() calls use the in-memory cache without re-reading samples.jsonl.
        with mock.patch.object(Path, "read_text", side_effect=AssertionError("re-read disk")):
            assert arch.samples(["SAMN1", "SAMN2", "SAMN3"]) == found
    print("PASS a sample ENA does not know is recorded missing without failing its batch")

    package = (
        "<EXPERIMENT_PACKAGE><EXPERIMENT accession='{x}'/><SAMPLE accession='{x}'><IDENTIFIERS>"
        "<EXTERNAL_ID namespace='BioSample'>{name}</EXTERNAL_ID></IDENTIFIERS>"
        "<TITLE>{title}</TITLE>"
        "<SAMPLE_ATTRIBUTES><SAMPLE_ATTRIBUTE><TAG>Tissue</TAG><VALUE>leaf</VALUE></SAMPLE_ATTRIBUTE>"
        "</SAMPLE_ATTRIBUTES></SAMPLE></EXPERIMENT_PACKAGE>"
    )

    def only_ncbi(url: str, data: bytes | None) -> str:
        if "esearch" in url:
            assert data and b"SAMC" not in data and b"SAMN1" not in data, data
            ids = "<IdList><Id>1</Id><Id>2</Id></IdList>"
            return f"<eSearchResult><Count>2</Count>{ids}</eSearchResult>"
        if "efetch" in url:
            found = package.format(x="X1", name="SAMN2", title="Rep 2")
            other = package.format(x="X2", name="SAMN07", title="a human sample")
            return f"<EXPERIMENT_PACKAGE_SET>{found}{other}</EXPERIMENT_PACKAGE_SET>"
        return unknown_sample(url, data) if "SAMC" not in url and "SAMEA7" not in url else gone(url)

    def gone(url: str) -> str:
        raise HTTPError(url, 404, "not found", Message(), None)

    with tempfile.TemporaryDirectory() as tmp:
        arch = Archive(Path(tmp), fetcher=only_ncbi, sleep=lambda _: None)
        found = arch.samples(["SAMN1", "SAMN2", "SAMEA7", "SAMC3"])
        assert found["SAMN2"].title == "Rep 2" and not found["SAMN2"].missing, found
        assert found["SAMN2"].attributes == {"tissue": "leaf"}, found
        # The search also hit SAMN07 by its number: another sample's record is never taken.
        assert found["SAMEA7"].missing and found["SAMC3"].missing and "SAMN07" not in found, found
    print("PASS samples ENA lacks come from NCBI, by their exact accession")

    asked: list[str] = []

    def lacks_many(url: str, data: bytes | None) -> str:
        """ENA holds SAMN20 only and NCBI all others; a refused batch is not split for them."""
        if "esearch" in url:
            ids = "".join(f"<Id>{n}</Id>" for n in range(20))
            return f"<eSearchResult><Count>20</Count><IdList>{ids}</IdList></eSearchResult>"
        if "efetch" in url:
            packages = (package.format(x=f"X{n}", name=f"SAMN{n}", title="t") for n in range(20))
            return f"<EXPERIMENT_PACKAGE_SET>{''.join(packages)}</EXPERIMENT_PACKAGE_SET>"
        asked.append(url)
        if url.endswith("/SAMN20"):
            return unknown_sample(url, data).replace("SAMN1", "SAMN20")
        return gone(url)

    with tempfile.TemporaryDirectory() as tmp:
        arch = Archive(Path(tmp), fetcher=lacks_many, sleep=lambda _: None)
        found = arch.samples(f"SAMN{n}" for n in range(21))
        assert not any(sample.missing for sample in found.values()), found
        assert len(asked) == 2, asked  # the batch, then the one sample NCBI lacks
    print("PASS a batch of samples ENA lacks is asked of NCBI at once")

    for busy in (HTTPError("x", 500, "busy", Message(), None), TimeoutError("timed out")):

        def too_busy(url: str, data: bytes | None, error: Exception = busy) -> str:
            """ENA serves no batch of samples; a single one still comes."""
            if "," in url:
                asked.append(url)
                raise error
            return lacks_many(url, data)

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(archives, "SAMPLE_BATCH", 10):
            asked.clear()
            arch = Archive(Path(tmp), workers=1, fetcher=too_busy, sleep=lambda _: None)
            found = arch.samples(f"SAMN{n}" for n in range(20))
            assert not any(sample.missing for sample in found.values()), found
            assert len(asked) == 1, asked  # the second batch goes to NCBI without asking ENA
    timeouts: list[float] = []

    def opened(_request: Request, timeout: float) -> HTTPResponse:
        timeouts.append(timeout)
        raise TimeoutError("timed out")

    with mock.patch.object(archives, "open_url", opened):
        for url in (archives.BROWSER_XML + "SAMN1", archives.PORTAL + "search"):
            rejects(lambda url=url: archives.http_fetch(url, None), "timed out")
    assert timeouts == [archives.SAMPLE_TIMEOUT, 600]
    print("PASS when ENA is too busy for a batch of samples, NCBI is asked instead")

    def flaky_batches(url: str, data: bytes | None) -> str:
        names = url.rsplit("/", 1)[-1].split(",")
        if len(names) > 2 or "SAMN9" in names:
            raise HTTPError(url, 500, "server error", Message(), None)
        samples = "".join(f'<SAMPLE accession="{n}"><TITLE>t</TITLE></SAMPLE>' for n in names)
        return f"<SAMPLE_SET>{samples}</SAMPLE_SET>"

    with tempfile.TemporaryDirectory() as tmp:
        arch = Archive(Path(tmp), fetcher=flaky_batches, sleep=lambda _: None)
        found = arch.samples(["SAMN1", "SAMN2", "SAMN3", "SAMN4"])
        assert all(not found[n].missing for n in ("SAMN1", "SAMN2", "SAMN3", "SAMN4")), found
        # One sample that still fails is an error, not a missing sample.
        rejects(lambda: arch.samples(["SAMN9"]), "after retries")
    print("PASS a batch ENA keeps failing with a server error is split; one sample is an error")


def check_control_words() -> None:
    """A title without the study's control word is no proof of a treatment."""
    none = classify.SampleClass("not stated", "not stated", "leaf")

    def labels(*titles: str, value: classify.SampleClass = none) -> list[str]:
        runs = [{"run_accession": f"R{i}", "sample_title": t} for i, t in enumerate(titles)]
        study = classify.StudyTitles(AT, runs)
        return [study.record(value, run).treatment for run in runs]

    unsure = classify.UNCERTAIN_TREATMENT
    # A panel of lines with one CK sample (cotton PRJNA730082, tea PRJDB41112).
    assert labels("ck_line1", "ji91-18", "BPA68") == ["not stated", unsure, unsure]
    assert labels("CK_1", "NaCl_1", "heat_1") == ["not stated", "treated", "treated"]
    other = classify.SampleClass("not stated", "other condition", "leaf", treatment_text="HAC")
    assert labels("ck_1", "line 2", value=other)[1] == "other condition"
    # A bare time is no proof either, and never hides what the sample's record says.
    assert labels("10 DAP_24h", "mk_4h") == [unsure, unsure]
    assert labels("leaf 24 hpi", "treated 4h") == ["treated", "treated"]
    dmso = classify.SampleClass(
        "not stated", "control / untreated", "leaf", treatment_text="1% DMSO", tissue_text="x"
    )
    assert labels("30min_1", "30min_2", value=dmso) == ["control / untreated"] * 2
    assert labels("treated_1", "NaCl_2", value=dmso) == ["control / untreated", "treated"]
    named = classify.SampleClass(
        "", "other condition", "leaf", treatment_text="50 uM Ed", treatment_canonical="other"
    )
    assert labels("30min_1", "30min_2", value=named) == ["treated"] * 2
    # Cached answers: a text with quotes is read as written, and a stimulus read behind the
    # marker belongs to the text itself.
    rows = [["text", "kind", "stimuli", "model", "date"]]
    rows += [['"weedy" plot', "treatment", "drought", "m", "d"]]
    rows += [
        [f"{classify.LACKS_CONTROL} | {x}", *y, "m", "d"]
        for x, y in (
            ("5 day after mealybug", ("treatment", "insect_herbivory")),
            ("plain", ("control", "")),
            ("mixed", ("control", "")),
            ("own", ("treatment", "drought")),
        )
    ]
    rows += [["title: treated_rep1 | na2seo3", "treatment", "heavy_metal", "m", "d"]]
    rows += [["title: 24h | mixed", "treatment", "drought", "m", "d"]]
    rows += [["own", "control", "", "m", "d"], ["hnt", "none", "", "m", "d"]]
    rows += [["title: 6hr | hnt", "treatment", "heat", "m", "d"]]
    released = treatment_ontology.NORMALIZED_PATH
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "treatment.tsv"
        with path.open("w", newline="") as handle:
            csv.writer(handle, delimiter="\t", lineterminator="\n").writerows(rows)
        try:
            treatment_ontology.NORMALIZED_PATH = path
            treatment_ontology.normalized.cache_clear()
            known = treatment_ontology.normalized()
        finally:
            treatment_ontology.NORMALIZED_PATH = released
            treatment_ontology.normalized.cache_clear()
    assert known['"weedy" plot'] == ("treatment", ("drought",)), known
    assert known["5 day after mealybug"] == ("treatment", ("insect_herbivory",)), known
    assert known["plain"] == ("control", ()), known
    assert "mixed" not in known and known["own"] == ("control", ()), known
    assert known["hnt"] == ("treatment", ("heat",)), known
    assert known["na2seo3"] == ("treatment", ("heavy_metal",)), known
    # Time zero is a control; the end of "10d", "20h" or "2.0h" is not.
    word = classify.TITLE_CONTROL
    for title in ("ATAC_0d_1", "00h_1", "T00", "0h", "0 h rep1", "T0", "Day 0", "x-0min"):
        assert word.search(title), title
    for title in ("en10d_1", "100h", "20h", "30min", "2.0h", "T01", "day 05x"):
        assert not word.search(title), title
    assert labels("nematode at 10d", "nematode at 5 dpi")[0] == "not stated"
    print("PASS a title that lacks the control word is uncertain, and 10d is not time zero")


def check_build() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        reused = root / "calls.tsv"
        reused.write_text(
            "run\tstrandedness\treads_sampled\tforward_fraction\tgene_fraction\n"
            "DRR031752\tunstranded\t20000\t0.499\t0.975\n"
            "SRR8294703\tforward\t20000\t0.948\t0.9\n"
            "SRR29139257\treverse\t20000\t0.030\t0.9\n"
            "SRR99332297\ttoo_few_reads\t20000\t0.5\t0.01\n"
        )
        archive = Archive(root / "cache", fetcher=fixture_fetch)
        options = rna.Options(
            cache=root / "cache", measure=False, strandedness_from=reused, probe_duplicates=False
        )
        summary = rna.build(AT, archive, root / "out", options, log=lambda _: None)
        assert summary["runs"] == 12 and archive.requests == 2, summary
        sheet = load_sheet(root / "out" / "rna-seq.tsv", "rna-seq")
        qc = load_runs_qc(root / "out" / "rna-seq.runs-qc.tsv")
        assert any(row["organism"] for row in qc.values()), "organism column"
        reasons = {r: row["reason_left_out"] for r, row in qc.items()}
        # Default build keeps whole plant tissue (SRR8294703); opt-in exclude_whole_plant drops it.
        assert set(sheet.by_run) == {"DRR031752", "SRR8294703", "SRR29139257"}, reasons
        assert sheet.fields("SRR29139257")["strandedness"] == "reverse"
        assert sheet.fields("DRR031752")["layout"] == "paired"
        expected = {
            "SRR20079009": "paired run served as one file",
            "SRR9618710": "not standard RNA-seq (single-cell)",
            "SRR12272506": "not standard RNA-seq (3' end)",
            "SRR26414733": "not standard RNA-seq (IP)",
            "SRR28843394": "not standard RNA-seq (polysome)",
            "SRR10742663": "not standard RNA-seq (IP)",
            "SRR99332297": "too few reads on genes",
            "DRR031755": "strandedness not measured",
        }
        for accession, reason in expected.items():
            assert reasons[accession] == reason, (accession, reasons[accession])
        assert all(reasons[r] for r in qc if r not in sheet.by_run)
        row = sheet.by_run["DRR031752"]
        assert row["sample_id"].startswith("PRJDB3784_shoot_SAMD") and row["reference_fasta"] == (
            "Athaliana_447_TAIR10.fa.gz"
        )
        # An old run without a BioProject: the SRA study is printed, the sample keeps its name.
        ena = [line.split("\t") for line in (FIXTURES / "ena-runs.tsv").read_text().splitlines()]
        srp = next(x[2] for x in ena if x[0] == "SRR29139257")

        def without_bioproject(url: str, data: bytes | None) -> str:
            text = fixture_fetch(url, data)
            lines = [line.split("\t") for line in text.splitlines()]
            if url.endswith("/search"):
                lines = [[x[0], "", *x[2:]] if x[0] == "SRR29139257" else x for x in lines]
                text = "\n".join("\t".join(x) for x in lines) + "\n"
            return text

        other = Archive(root / "old", fetcher=without_bioproject)
        rna.build(AT, other, root / "out-old", options, log=lambda _: None)
        old_qc = load_runs_qc(root / "out-old" / "rna-seq.runs-qc.tsv")
        assert srp.startswith("SRP") and old_qc["SRR29139257"]["study"] == srp
        assert old_qc["SRR29139257"]["sample_id"].startswith("SAMN")
        assert old_qc["DRR031752"]["study"] == "PRJDB3784"
        # A rebuild reads the cache only.
        offline = Archive(root / "cache", offline=True)
        rna.build(AT, offline, root / "again", options, log=lambda _: None)
        assert (root / "again" / "rna-seq.tsv").read_text() == (
            root / "out" / "rna-seq.tsv"
        ).read_text()
        # Opt-in exclude_whole_plant=True drops SRR8294703 ("whole plant 35").
        wp_opts = rna.Options(
            cache=root / "cache",
            measure=False,
            strandedness_from=reused,
            probe_duplicates=False,
            exclude_whole_plant=True,
        )
        rna.build(AT, offline, root / "no-wp", wp_opts, log=lambda _: None)
        wp_qc = load_runs_qc(root / "no-wp" / "rna-seq.runs-qc.tsv")
        assert wp_qc["SRR8294703"]["reason_left_out"] == "excluded tissue (whole plant)"
        assert wp_qc["DRR031752"]["in_sheet"] == "yes"
    print("PASS offline build from recorded ENA responses with reused strandedness")


def check_alias_candidates() -> None:
    reference = classify.StudyTitles(AT, []).wild_type
    study = [
        run(run_accession="SRR1", sample_alias="Col-0_rep1", sample_title="leaf"),
        run(run_accession="SRR2", sample_alias="hda19-3_rep1", sample_title="leaf"),
        run(run_accession="SRR3", sample_alias="PFBS_treated_1", sample_title="WT leaf"),
        run(run_accession="SRR4", sample_alias="SAMN123", sample_title="leaf"),
        run(run_accession="SRR5", sample_alias="", sample_title="leaf"),
    ]
    # only SRR2: SRR3's title names the wild type, SRR4 and SRR5 have no named alias
    assert classify.alias_candidates(study, reference) == {"SRR2"}
    # without a wild-type alias in the study there is nothing to compare against
    assert classify.alias_candidates(study[1:], reference) == set()
    items = [rna.Candidate(r, sample=classify.classify_sample(AT, Sample("S"), r)) for r in study]
    items[1].reason = "genotype: mutant"
    assert rna.alias_pool(AT, items) == set()
    items[1].reason = ""
    assert rna.alias_pool(AT, items) == {"SRR2"}

    seen: list[str] = []

    def answer(*args: object, **_: object) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        pairs = cast(list[tuple[dict[str, str], None]], args[5])
        seen.extend(r["run_accession"] for r, _ in pairs)
        decision = {
            "decision": "keep",
            "reason_class": "",
            "genotype_class": "mutant / transgenic",
            "reason": "hda19",
        }
        return [{"run": r["run_accession"], **decision, "quotes": ["x"]} for r, _ in pairs], {}

    with (
        mock.patch.object(adjudicate, "adjudicate_study", answer),
        mock.patch.object(adjudicate.providers, "select", lambda path, ident: {}),
        mock.patch.object(adjudicate.providers, "default_id", lambda path: "test"),
        mock.patch("genesis_curation.web.mining_sources.inspect", side_effect=ValueError("off")),
    ):
        archive = mock.Mock()
        archive.samples.return_value = {}
        settings = adjudicate.Settings(Path("runtime"), scope="alias")
        summary = adjudicate.apply(
            items, AT, "rna-seq", archive, settings, lambda _: None, {"SRR2"}
        )
    assert seen == ["SRR2"] and summary["runs"] == 1, (seen, summary)
    # mutants are kept in the sheet and labeled in genotype_class
    assert [c.reason for c in items[:2]] == ["", ""], items
    assert (items[1].genotype_class, items[1].genotype_note) == (
        "mutant / transgenic",
        "metadata review: hda19",
    )

    # orthogonal decision + genotype_class: accessions, UNCERTAIN resolution, dual-issue exclusion
    counts: Counter[str] = Counter()
    accession_item = rna.Candidate(study[0], genotype_class="reference")
    adjudicate.decide(
        accession_item, "keep", "cultivar Ler-0", "", counts, "other accession / cultivar"
    )
    assert accession_item.reason == ""
    assert (accession_item.genotype_class, accession_item.genotype_note) == (
        "other accession / cultivar",
        "metadata review: cultivar Ler-0",
    )

    structured_acc = rna.Candidate(
        study[0], genotype_class="other accession / cultivar", genotype_note="Ler-0"
    )
    adjudicate.decide(
        structured_acc, "keep", "ecotype Ler-0", "", counts, "other accession / cultivar"
    )
    assert structured_acc.genotype_note == "Ler-0"  # structured note preserved on agreement

    uncertain_wt = rna.Candidate(
        study[0], genotype_class=classify.UNCERTAIN, genotype_note="sample title suggests a mutant"
    )
    adjudicate.decide(uncertain_wt, "keep", "Col-0 wild type", "", counts, "reference")
    assert (uncertain_wt.genotype_class, uncertain_wt.genotype_note) == (
        "reference",
        "metadata review: Col-0 wild type",
    )

    curated_note = "genotype: reference (Nipponbare, stated in the paper's methods)"
    curated = rna.Candidate(study[0], genotype_class="reference", genotype_note=curated_note)
    adjudicate.decide(curated, "keep", "named line", "", counts, "mutant / transgenic")
    assert (curated.genotype_class, curated.genotype_note) == ("reference", curated_note)

    still_uncertain = rna.Candidate(
        study[0], genotype_class=classify.UNCERTAIN, genotype_note="sample title suggests a mutant"
    )
    adjudicate.decide(still_uncertain, "keep", "opaque code", "", counts, "uncertain")
    assert (still_uncertain.genotype_class, still_uncertain.genotype_note) == (
        classify.UNCERTAIN,
        "sample title suggests a mutant",
    )

    dual_issue = rna.Candidate(study[0], genotype_class="reference")
    adjudicate.decide(
        dual_issue, "leave", "transgenic protoplasts", "tissue", counts, "mutant / transgenic"
    )
    assert dual_issue.reason == "metadata review: tissue"
    assert (dual_issue.genotype_class, dual_issue.genotype_note) == (
        "mutant / transgenic",
        "metadata review: transgenic protoplasts",
    )

    # decisions recorded by reviewed builds (new, transitional, and legacy) reuse cleanly
    with tempfile.TemporaryDirectory() as tmp:
        qc = Path(tmp) / "runs-qc.tsv"
        qc.write_text(
            "run\treason_left_out\tgenotype_class\tgenotype_note\tadjudication\tadjudication_reason\n"
            "SRR1\tmetadata review: tissue\tmutant / transgenic\t"
            "metadata review: callus\tleave\tcallus\n"
            "SRR2\t\tother accession / cultivar\tmetadata review: Ler-0\tkeep\tLer-0\n"
            "SRR3\t\treference\t\tkeep\ttreated wild type\n"
            "SRR4\tgenotype: not stated\t\t\t\t\n"
            "SRR5\tmetadata review: treatment\treference\t\tleave\tdrought\n"
            "SRR8\t\tmutant / transgenic\tmetadata review: hda19\tleave\thda19\n"
            "SRR9\tsample title suggests a mutant: OE\t\t\tleave\tOE line\n"
        )
        recorded = adjudicate.recorded_decisions(qc)
    assert recorded == {
        "SRR1": ("leave", "callus", "tissue", "mutant / transgenic"),
        "SRR2": ("keep", "Ler-0", "", "other accession / cultivar"),
        "SRR3": ("keep", "treated wild type", "", "reference"),
        "SRR5": ("leave", "drought", "treatment", ""),
        "SRR8": ("leave", "hda19", "genotype", "mutant / transgenic"),
        "SRR9": ("leave", "OE line", "genotype", "mutant / transgenic"),
    }, recorded
    items = [rna.Candidate(r, sample=classify.classify_sample(AT, Sample("S"), r)) for r in study]
    items[2].genotype_class = classify.UNCERTAIN
    items[2].genotype_note = "sample title suggests a mutant"
    settings = adjudicate.Settings(None, recorded=recorded)
    summary = adjudicate.apply(items, AT, "rna-seq", mock.Mock(), settings, lambda _: None)
    reasons = [c.reason for c in items]
    assert reasons == ["metadata review: tissue", "", "", "", ""], items
    assert items[0].genotype_class == "mutant / transgenic"
    assert (items[1].genotype_class, items[1].genotype_note) == (
        "other accession / cultivar",
        "metadata review: Ler-0",
    )
    assert (items[2].genotype_class, items[2].genotype_note) == (
        "reference",
        "metadata review: treated wild type",
    )
    assert (summary["reused"], summary["unreviewed"]) == (4, 1), summary
    print("PASS alias candidates go to the metadata review, other kept runs do not")


def check_genotype_label() -> None:
    """Genotype labels runs (policy 2026-11-30): no class leaves a run out."""
    col = classify.SampleClass("reference (Col-0)", "not stated", "leaf")
    assert classify.genotype_label(col) == ("reference", "")
    flag = "sample title suggests a mutant: names a mutant or transgene (hda19)"
    assert classify.genotype_label(col, "", ("", flag)) == (classify.UNCERTAIN, flag)
    mutant = classify.SampleClass("mutant / transgenic", "", "", genotype_text="hda19-3")
    assert classify.genotype_label(mutant, "", (flag,)) == ("mutant / transgenic", "hda19-3")
    curated = "genotype: other accession / cultivar (hybrid Col x C24)"
    assert classify.genotype_label(col, curated) == ("other accession / cultivar", curated)
    assert classify.genotype_label(None) == ("", "")
    data = yaml.safe_load((DATA / "exceptions.yaml").read_text())
    known = {
        "reference",  # the reference accession, named only outside the run records
        "mutant / transgenic",
        "other accession / cultivar",
        "not stated",
    }
    for workflow in data.values():
        for entries in workflow.values():
            for entry in entries:
                if entry["reason"].startswith("genotype: "):
                    assert classify.genotype_label(col, entry["reason"])[0] in known, entry
    print("PASS genotype labels runs; curated genotype exceptions name a known class")


def check_study_labels() -> None:
    """data/study_labels.tsv names a tissue, line or mutant where the record gives none, and
    replaces a wrong one where it says so (`instead`)."""
    with (DATA / "study_labels.tsv").open(newline="") as handle:
        rows = list(csv.DictReader(handle, delimiter="\t"))
    fields = Counter((r["species"], r["field"], name) for r in rows for name in r["runs"].split())
    assert max(fields.values()) == 1, [key for key, n in fields.items() if n > 1][:5]
    assert all(r["value"] and r["evidence"] for r in rows)
    kinds = {"tissue": set(tissue_terms.CLASSES), "genotype": set(LINE_KINDS)}
    assert all(r["class"] in kinds[r["field"]] for r in rows)
    # The paper names the background of a whole study; its knock-outs stay mutants.
    named = {
        name: r["class"] for r in rows if r["study"] == "PRJNA1378113" for name in r["runs"].split()
    }
    assert (named["SRR36379507"], named["SRR36379508"]) == ("mutant", "line")
    table = {
        "SRR1": {"genotype": classify.StudyLabel("line", "48")},
        "SRR2": {"genotype": classify.StudyLabel("line", "Nipponbare")},
        "SRR3": {"genotype": classify.StudyLabel("mutant", "mhz5")},
        "SRR4": {"tissue": classify.StudyLabel("leaf", "flag leaves")},
        "SRR5": {"genotype": classify.StudyLabel("line", "Dongjin")},
        "SRR6": {
            "genotype": classify.StudyLabel("mutant", "ppr34", instead=True),
            "tissue": classify.StudyLabel("root", "root", instead=True),
        },
        "SRR7": {"genotype": classify.StudyLabel("line", "Nipponbare", instead=True)},
        "SRR8": {"genotype": classify.StudyLabel("not stated", "not stated", instead=True)},
        "SRR9": {"genotype": classify.StudyLabel("other line", "Nipponbare x Kasalath")},
        "SRR10": {"genotype": classify.StudyLabel("line", "48", instead=True)},
        "SRR11": {"genotype": classify.StudyLabel("not stated", "wild type", instead=True)},
    }

    def label(accession: str, title: str = "", **attributes: str) -> classify.SampleClass:
        sample = Sample("S", title=title, attributes=attributes)
        made = run(run_accession=accession, study_accession="PRJNA1", sample_title=title)
        return classify.classify_sample(species.load("Oryza_sativa"), sample, made)

    with mock.patch.object(classify, "study_labels", lambda folder: table):
        code = label("SRR1")
        assert (code.genotype, code.genotype_text) == (classify.ECOTYPE_CLASS, "48 (PRJNA1)"), code
        assert label("SRR2").genotype == "reference (Nipponbare)"
        assert label("SRR9").genotype == classify.ECOTYPE_CLASS  # another parent's DNA
        assert label("SRR3").genotype == "mutant / transgenic"
        # An unnamed mutant gets its name; a line the record states stays.
        unnamed = label("SRR3", genotype="mutant")
        assert unnamed.genotype_text.split(" | ") == ["mhz5", "mutant"], unnamed
        assert label("SRR1", cultivar="Kitaake").genotype_text == "Kitaake"
        assert label("SRR5").genotype_text == "Dongjin"
        leaf = label("SRR4")
        assert (leaf.tissue, leaf.tissue_text, leaf.tissue_basis) == (
            "leaf",
            "flag leaves",
            "study",
        )
        assert leaf.tissue_po.startswith("PO:"), leaf
        assert label("SRR4", tissue="root").tissue == "root"
        # With `instead` the label stands in place of what the record says.
        leaf = label("SRR6", tissue="leaf", cultivar="34DT_3")
        assert (leaf.tissue, leaf.tissue_basis) == ("root", "study"), leaf
        assert (leaf.genotype, leaf.genotype_text) == ("mutant / transgenic", "ppr34"), leaf
        settled = label("SRR7", cultivar="Q34", genotype="mutant")
        assert classify.genotype_label(settled, "", ("title: mutant",)) == ("reference", "")
        unknown = label("SRR8", cultivar="BR-1")
        assert (unknown.genotype, unknown.genotype_text) == ("not stated", ""), unknown
        # A code stays tied to its study; a wild type without a name is no accession.
        assert label("SRR10", cultivar="leaf 3").genotype_text == "48 (PRJNA1)"
        wild = label("SRR11", cultivar="WT-5")
        assert (wild.genotype, wild.genotype_text) == ("wild type, accession not stated", "")
    text = {"in_sheet": "yes", "genotype_text": "48 (PRJNA1)"}
    assert normalize.unresolved_genotypes("Oryza_sativa", [text]) == []
    print("PASS labels read in a study's paper; a record's own stays unless it is wrong")


def check_excluded_runs() -> None:
    """Runs left out by hand: each once per species and assay, with its evidence."""
    data = yaml.safe_load((DATA / "exceptions.yaml").read_text())
    for workflow, by_species in data.items():
        for folder, entries in by_species.items():
            runs = [run for entry in entries for run in entry["runs"]]
            twice = {run for run in runs if runs.count(run) > 1} if len(runs) < 5000 else set()
            assert not twice, (workflow, folder, sorted(twice)[:5])
            for entry in entries:
                assert entry["runs"] and entry["reason"] and entry.get("why"), entry
    rice = rna.exceptions(species.load("Oryza_sativa"))
    tomato = rna.exceptions(species.load("Solanum_lycopersicum"))
    maize = rna.exceptions(species.load("Zea_mays"))
    # An egg cell among bulk libraries, a duplicate submission, a wild tomato, polysomes.
    assert "single-cell" in rice["DRR398256"], rice["DRR398256"]
    # Single nuclei whose titles do not say so, found in the study's paper.
    thaliana = rna.exceptions(species.load("Arabidopsis_thaliana"))
    assert "single-cell" in thaliana["SRR17332297"], thaliana["SRR17332297"]
    assert rice["SRR12772286"].startswith("duplicate submission")
    studies = {
        entry["study"]: entry
        for entry in data["rna-seq"]["Solanum_lycopersicum"] + data["rna-seq"]["Zea_mays"]
    }
    for study, words in (
        ("PRJNA1079550", "other species"),
        ("PRJNA1188997", "polysome"),
        ("PRJNA821882", "not standard RNA-seq"),
    ):
        run = studies[study]["runs"][0]
        assert words in (tomato | maize)[run], (study, (tomato | maize)[run])
    # Resequencing and amplicon libraries filed as RNA-Seq; root sections of an "Exome" study stay.
    soybean = rna.exceptions(species.load("Glycine_max"))
    assert all("genomic DNA" in soybean[run] for run in ("SRR22721217", "SRR32083376"))
    assert "genomic DNA" in rna.exceptions(species.load("Cucumis_sativus"))["SRR17072985"]
    assert "genomic DNA" in rna.exceptions(species.load("Camptotheca_acuminata"))["ERR2040479"]
    assert "genomic DNA" in rice["SRR20338067"] and "amplicons" in rice["SRR24489042"]
    sections = rna.exceptions(species.load("Arabidopsis_thaliana"))["SRR7538958"]
    assert sections.startswith("genotype: "), sections
    # Aegilops tauschii and synthetic AADD samples filed under T. urartu; its own samples stay.
    urartu = rna.exceptions(species.load("Triticum_urartu"))
    assert "Aegilops tauschii" in urartu["SRR18085278"] and "AADD" in urartu["SRR18085308"]
    assert "AADD" in urartu["SRR19659689"] and not {"SRR18085277", "SRR19659706"} & set(urartu)
    wheat = rna.exceptions(species.load("Triticum_aestivum"))
    assert all("AADD" in wheat[run] for run in ("SRR5096868", "SRR11210500")), wheat
    assert "emmer" in wheat["SRR35742451"] and "urartu" in wheat["SRR11210508"]
    print("PASS runs left out by hand are listed once, with evidence")


def check_reused_calls() -> None:
    """Earlier calls are reused; a failed download is measured again."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "runs-qc.tsv"
        path.write_text(
            "run\tstrandedness\treads_sampled\n"
            "SRR1\treverse\t200000\n"
            "SRR2\tdownload failed\t0\n"
            "SRR3\tunclear\t200000\n"
            "SRR4\tNA\tNA\n"
        )
        calls = rna.reused_calls(path)
    assert sorted(calls) == ["SRR1", "SRR3"], calls
    assert calls["SRR3"].strandedness == "strandedness unclear"
    print("PASS reused strandedness calls skip failed downloads")


def check_strandedness_overrides() -> None:
    """Full-data strandedness corrects a wrong 20,000-read call, measured or reused."""
    rice = species.load("Oryza_sativa")
    overrides = rna.strandedness_overrides(rice)
    assert overrides["ERR12307826"] == ("reverse", "0.154"), overrides
    athal = rna.strandedness_overrides(species.load("Arabidopsis_thaliana"))
    assert {athal[r][0] for r in ("SRR4300699", "SRR4300749", "SRR4300867")} == {"unstranded"}
    calls = {
        "ERR12307826": strand.StrandCall(
            run="ERR12307826", strandedness="forward", reads_sampled=20000, forward_fraction="0.9"
        ),
        "SRR9": strand.StrandCall(run="SRR9", strandedness="forward", reads_sampled=20000),
    }
    fixed = rna.corrected(calls, overrides)
    assert fixed["ERR12307826"].strandedness == "reverse"
    assert fixed["ERR12307826"].forward_fraction == "0.154"
    assert fixed["ERR12307826"].reads_sampled == 20000
    assert fixed["SRR9"] == calls["SRR9"]
    assert fixed["ERR13160516"].strandedness == "reverse"  # no call of its own: one is made
    data = yaml.safe_load((DATA / "strandedness.yaml").read_text())
    for folder, entries in data["rna-seq"].items():
        for entry in entries:
            assert entry["why"] and entry["study"], entry
            for run in entry["runs"]:
                assert run in rna.strandedness_overrides(species.load(folder)), run
    print("PASS full-data strandedness overrides wrong 20,000-read calls")


def check_genotype_terms() -> None:
    """Accessions and genes come from exact lookup, not from the shape of a name (issue #50)."""
    athal, rice, maize = "Arabidopsis_thaliana", "Oryza_sativa", "Zea_mays"
    match = genotype_terms.match
    # Accessions: our spellings give the canonical name; 1001 Genomes names give their id.
    assert match(athal, "Landsberg erecta | Ler").accession == "Ler-0"
    assert match(athal, "Borky1").accession_id == "1001G:428"
    assert match(rice, "cv. ZH11 | isolate: missing").accession == "Zhonghua 11"
    assert match(maize, "inbred line Mo17").accession == "Mo17"
    # Genes: symbols, alleles, double mutants and locus tags, each to its locus.
    assert match(athal, "hy5-215 | Col-0") == genotype_terms.Terms(
        "Col-0", match(athal, "Col-0").accession_id, "AT5G11260", "accession+gene"
    )
    assert match(athal, "clf/swn").genes == "AT2G23380|AT4G02020"
    assert match(rice, "phr2").genes == "Os07g0438800"  # as the annotations name the locus
    assert match(maize, "rth3").genes.startswith("Zm00001eb")
    assert match(athal, "at5g11260 mutant").genes == "AT5G11260"
    # Nothing is guessed: sentences, wild-type zygotes, sample numbers and unknown names.
    for text in ("grown under dark", "cold", "isolate: mt-1", "try LP1", "nosuch1", "", "missing"):
        assert not match(athal, text).genes, text
    assert not match(maize, "nkd1 (-/-), nkd2 (+/+), o2 (+/+) | W22").genes
    assert match(athal, "co").genes and match(athal, "Co-1").accession == "Co-1"
    # Lower-case symbols alone are a mutant; TitleCase names and wild type are not.
    for species_name, text in ((athal, "hy5"), (athal, "phyB | C24"), (maize, "rth3 | rth3")):
        assert genotype_terms.names_mutant(species_name, text), text
    for text in ("Sku5", "Sha", "Est1", "FRI", "wild type genotype | tcp9", "isolate: cold1"):
        assert not genotype_terms.names_mutant(athal, text), text
    for folder, genotype, expected in (
        (athal, "tpst", "mutant / transgenic"),
        (athal, "Sku5", "other accession / cultivar"),
        (maize, "rth3", "mutant / transgenic"),
        (maize, "Mo17", "other accession / cultivar"),
    ):
        sample = Sample("SAMN1", "", "", {"genotype": genotype})
        found = classify.classify_sample(species.load(folder), sample, {})
        assert found.genotype == expected, (genotype, found.genotype)
    # Every species' reference genotype is a known accession.
    for name in species.catalog():
        reference = species.load(name).reference_genotype
        assert genotype_terms.accession(name, reference)[0] == reference, name
    print("PASS genotype accessions and genes by exact lookup")


def check_genotype_model() -> None:
    """Issue #50 tier 2: a genotype text no table places takes the model's cached answer."""
    from genesis_curation.sheets import cli, normalize

    athal, sorghum = "Arabidopsis_thaliana", "Sorghum_bicolor"
    key = genotype_terms.text_key
    # The key drops repeats and isolates that are a number or a placeholder, not real names.
    assert key("bmr6 mutant | CMSXS101B | bmr6 mutant | isolate: 3") == "bmr6 mutant | CMSXS101B"
    assert key("10015") == "10015" and key("missing | isolate: not collected") == ""
    rows = [
        {"in_sheet": "yes", "genotype_text": text}
        for text in ("pifq", "10015", "pifq | isolate: 2", "hy5", "Ler", "missing", "")
    ] + [{"in_sheet": "no", "genotype_text": "left out"}]
    # most frequent first; what the tables place, and runs left out, are not sent
    assert normalize.unresolved_genotypes(athal, rows) == ["pifq", "10015"]

    # A name the text does not hold is dropped; empty fields may be left out of an answer.
    answers: list[dict[str, Any]] = [
        {"id": 0, "k": "M", "a": "Col-0", "g": ["pifq", "phyB"]},
        {"id": 1, "k": "X", "a": "Ler x C24"},
        {"id": 2, "k": "N"},
    ]
    texts = ["pifq", "LerxC24", "Tolerant"]
    usage = {"prompt_tokens": 100_000, "completion_tokens": 100_000}
    config = {"pricing": {"input_per_million": 2.0, "output_per_million": 10.0}}
    calls: list[int] = []

    def invoke(*_: object, data: dict[str, Any], **__: object) -> dict[str, Any]:
        calls.append(len(data["items"]))
        held = [a for a in answers if a["id"] < len(data["items"])]
        return {"data": {"usage": usage, "response": {"answers": held}}}

    with mock.patch.object(normalize.providers, "invoke", invoke):
        found, spent = normalize.classify_genotypes(Path("unused"), config, athal, texts)
        assert found == {
            "pifq": ("mutant or transgenic", "", "pifq"),
            "LerxC24": ("cross or population", "Ler x C24", ""),
            "Tolerant": ("not stated", "", ""),
        }, found
        assert spent["calls"] == 1
        # The cap stops further batches: each costs $1.20 here, two are sent at a time.
        calls.clear()
        with mock.patch.object(normalize, "BATCH", 1):
            normalize.classify_genotypes(
                Path("unused"), config, athal, [f"t{n}" for n in range(9)], workers=2, max_usd=3.0
            )
        assert len(calls) == 4, calls
        rejects(
            lambda: normalize.classify_genotypes(Path("unused"), {}, athal, texts, max_usd=1.0),
            "needs the provider's prices",
        )

    cached = {
        athal: found
        | {
            "Columbia wild": ("accession", "Columbia", ""),
            "Mrk-0_pJW121 | Mrk-0 line": ("mutant or transgenic", "Mrk-0", "hy5|nosuch1"),
            "fis mutant crossed to Ler": ("cross or population", "Ler", "fis"),
            "Line22 mutant": ("accession", "Line22", ""),
            "clean wild": ("wild type", "", ""),
            "isolate: SAGC": ("accession", "SAGC", ""),
        },
        sorghum: {"rog1_Stage2": ("mutant or transgenic", "", "rog1")},
    }
    with tempfile.TemporaryDirectory() as folder:
        table: list[dict[str, str]] = []
        for name, entries in cached.items():
            table = normalize.merge_genotypes(table, name, entries, "a-model")
        path = normalize.cache_path("genotype", Path(folder))
        normalize.write_cache(path, table, normalize.GENOTYPE_COLUMNS)
        # the command sends only texts the cache lacks
        runs_qc = Path(folder) / "runs-qc.tsv"
        runs_qc.write_text("in_sheet\tgenotype_text\nyes\tpifq\nyes\tnew1x\n")
        counted, _ = cli.run_normalize(
            argparse_namespace(
                field="genotype",
                species=athal,
                runs_qc=[runs_qc],
                runtime=None,
                cache_dir=Path(folder),
            )
        )
        assert (counted["unresolved_texts"], counted["cached_before"]) == (1, 9), counted
        with mock.patch.object(genotype_terms, "NORMALIZED", Path(folder)):
            genotype_terms.normalized.cache_clear()
            try:
                named = genotype_terms.columns(athal, "Mrk-0_pJW121 | Mrk-0 line")
                assert named["genotype_basis"] == "model", named
                assert named["genotype_accession"] == "Mrk-0", named
                assert named["genotype_genes"] == "AT5G11260", named  # only a known symbol
                assert named["genotype_gene_names"] == "hy5|nosuch1", named
                # Exact lookup comes first, and an answer belongs to one species.
                assert genotype_terms.lookup(athal, "hy5").basis == "gene"
                assert genotype_terms.lookup(sorghum, "pifq") == genotype_terms.Terms()
                assert genotype_terms.columns(athal, "Tolerant")["genotype_basis"] == ""
                # a gene bank's code is no accession
                assert genotype_terms.lookup(athal, "isolate: SAGC").kind == "not stated"
                for sp, text, expected in (
                    (AT, "pifq", "mutant / transgenic"),
                    (SB, "rog1_Stage2", "mutant / transgenic"),
                    (AT, "LerxC24", "other accession / cultivar"),
                    (AT, "Tolerant", "not stated"),
                    (AT, "Columbia wild", "reference (Col-0)"),
                    (AT, "clean wild", "wild type, accession not stated"),
                    # a mutant the rules found is never cleared
                    (AT, "Line22 mutant", "mutant / transgenic"),
                    (AT, "fis mutant crossed to Ler", "mutant / transgenic"),
                ):
                    sample = Sample("SAMN1", "", "", {"genotype": text})
                    got = classify.classify_sample(sp, sample, {}).genotype
                    assert got == expected, (text, got)
            finally:
                genotype_terms.normalized.cache_clear()
    print("PASS genotype texts no table places take the model's cached answer")


def check_read1_only() -> None:
    """Studies whose read 2 cannot be aligned are used from read 1 alone."""
    rice = rna.read1_only_studies(species.load("Oryza_sativa"))
    assert {"PRJDB10729", "PRJDB11867", "PRJNA282397"} <= rice, rice
    assert "PRJNA1078323" in rna.read1_only_studies(species.load("Zea_mays"))
    paired = files.ReadFiles(read1="https://x/R_1.fastq.gz", read2="https://x/R_2.fastq.gz")
    single = rna.read1_only(paired, "PRJDB10729", rice)
    assert (single.read1, single.read2, single.layout) == (paired.read1, "-", "single"), single
    assert rna.read1_only(paired, "PRJNA1", rice) == paired
    failed = files.ReadFiles(reason="no files")
    assert rna.read1_only(failed, "PRJDB10729", rice) == failed
    data = yaml.safe_load((DATA / "read1_only.yaml").read_text())
    assert all(e["why"] for entries in data["rna-seq"].values() for e in entries)
    print("PASS studies with an unalignable read 2 are used from read 1 alone")


def check_tissue_terms() -> None:
    """Issues #49/#50: tissues the patterns miss come from tissues.yaml, the Plant Ontology
    and cached model classes; a young plant is a seedling, never a whole plant."""
    tissue = classify.classify_tissue
    # Plant Ontology names (po_tissues.tsv) and our own additions (tissues.yaml)
    assert tissue(["mesocotyl"]) == "stem"
    assert tissue(["Pericarp"]) == "seed"
    assert tissue(["Lodicule | Lodicule"]) == "flower"
    assert tissue(["Microspore"]) == "pollen"
    assert tissue(["Petiole | Petiole | fer-4"]) == "leaf"
    assert tissue(["coleoptile_tip"]) == "shoot"
    assert tissue(["0 DAP silk"]) == "flower"
    assert tissue(["7d first node"]) == "stem"
    assert tissue(["egg cell"]) == "flower"
    assert tissue(["zygote"]) == "seed"
    # mosses and liverworts: the gametophyte is the plant, with the ontology's own term
    from genesis_curation.sheets import tissue_terms as terms

    assert terms.term_match("protonema | protonema") == ("whole plant", "PO:0030003")
    assert terms.term_match("Thalli") == ("whole plant", "PO:0030027")
    assert terms.term_match("gemmalings") == ("whole plant", "PO:0030027")
    assert terms.term_match("Gametophore enriched") == ("shoot", "PO:0030018")
    assert tissue(["thallus", "", "2-week-old"]) == "whole plant"
    assert tissue(["thallus", "", "2-week-old"], "Marchantia_polymorpha") == "whole plant"
    assert tissue(["gemmalings"], "Marchantia_polymorpha") == "whole plant"
    # In a seed plant's record such a word names nothing (8-day-old A. thaliana, PRJNA917430).
    assert tissue(["Gemmalings | Gemmalings"], "Arabidopsis_thaliana") == "not stated"
    assert tissue(["thallus", "", "2-week-old"], "Arabidopsis_thaliana") == "seedling"
    assert tissue(["whole plant", "", "2-week-old"]) == "seedling"
    # "index" in a library title is no dexamethasone
    assert not classify.TREATED.search("10x Genomics Multiome ATAC, index SI-NA-B4")
    assert classify.TREATED.search("35S:GR 10uM DEX 4h") and classify.TREATED.search("+dex")
    assert terms.term_match("rosette") == ("leaf", "PO:0025034")
    # archive spellings
    assert tissue(["leave | leave"]) == "leaf"
    assert tissue(["panical"]) == "flower"
    assert tissue(["seedings"]) == "seedling"
    # whole organisms; a last word alone never makes a whole plant
    assert tissue(["whole organism"]) == "whole plant"
    assert tissue(["Arabidopsis plant"]) == "whole plant"
    assert tissue(["Natural occurring/Wild Arabidopsis thaliana plant"]) == "not stated"
    assert tissue(["infected plant material, 2 days post infection"]) == "not stated"
    # a word list's whole plant yields to a later field naming a tissue
    assert tissue(["plant", "", "", "7-day-old seedlings"]) == "seedling"
    assert tissue(["plant", "leaf blades"]) == "leaf"
    # parts naming different classes resolve to nothing
    assert tissue(["mesocotyl and coleoptile"]) == "not stated"
    # titles (the fourth source) are not read for ontology words
    assert tissue(["", "", "", "Mesocotyl"]) == "not stated"
    # issue #49: an adult whole plant only; a plant at most 14 days old is a seedling
    assert tissue(["Seven-day-old plants"]) == "seedling"
    assert tissue(["6 day-old aerial parts"]) == "seedling"
    assert tissue(["two-week-old plants"]) == "seedling"
    assert tissue(["whole plant", "", "21 days old"]) == "whole plant"
    assert tissue(["aerial part", "", "three-week-old"]) == "whole plant"
    # the ontology table is externally curated: generated, labelled, every value a class
    from genesis_curation.sheets import tissue_terms

    header = (DATA / "po_tissues.tsv").read_text().splitlines()[0]
    assert header.startswith("# Plant Ontology") and "CC BY 4.0" in header
    assert set(tissue_terms.ontology_terms().values()) <= set(tissue_terms.CLASSES)
    assert set(tissue_terms.curated_terms().values()) <= set(tissue_terms.CLASSES)
    assert set(tissue_terms.CLASSES) == set(adjudicate.TISSUE_CLASSES) - {"uncertain", "not stated"}
    print("PASS tissue terms: Plant Ontology, tissues.yaml, seedling age, weak whole plant")


def check_normalize_cache() -> None:
    """Issue #50 tier 2: unplaced tissue texts go to the model once; builds read the cache."""
    from genesis_curation.sheets import cli, normalize, tissue_terms

    rows = [
        {"in_sheet": "yes", "tissue": "not stated", "tissue_text": "Gall tissue | Gall tissue"},
        {"in_sheet": "yes", "tissue": "not stated", "tissue_text": "gall tissue | gall tissue"},
        {"in_sheet": "yes", "tissue": "not stated", "tissue_text": "mesocotyl"},
        {"in_sheet": "no", "tissue": "not stated", "tissue_text": "xylem"},
        {"in_sheet": "yes", "tissue": "leaf", "tissue_text": "phloem"},
        {"in_sheet": "yes", "tissue": "not stated", "tissue_text": "RNAseq"},
    ]
    # case and spacing fold into one key; placed, left-out and named-tissue rows are skipped
    assert normalize.unresolved_tissues(rows) == ["gall tissue | gall tissue", "rnaseq"]
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        runtime = root / "runtime"
        (runtime / "config").mkdir(parents=True)
        store.initialize(runtime / "state" / "catalog")
        config = {
            "id": "test",
            "mode": "mock",
            "endpoint": None,
            "model": "test-model",
            "model_revision": None,
            "serving_revision": None,
            "external": False,
            "credential": None,
            "allowed_tasks": ["probe", "metadata", "diagnose", "ask"],
            "allowed_classifications": ["public"],
            "context_chars": 100000,
            "max_tokens": 512,
            "timeout_seconds": 1,
            "max_retries": 1,
            "concurrency": 1,
            "format_repair": False,
            "capabilities": {"json_schema": True, "tools": False, "streaming": False},
            "mock_response": {
                "answers": [
                    {"id": 0, "value": "leaf", "po_term": "Flag leaf"},
                    {"id": 1, "value": "not stated", "po_term": ""},
                ]
            },
        }
        (runtime / "config/providers.json").write_text(
            json.dumps({"schema_version": 1, "default_provider": "test", "providers": [config]})
        )
        table = root / "rna-seq.runs-qc.tsv"
        header = ["run", "in_sheet", "tissue", "tissue_text"]
        table.write_text(
            "\t".join(header)
            + "\n"
            + "".join(
                f"R{n}\t" + "\t".join(r[k] for k in header[1:]) + "\n" for n, r in enumerate(rows)
            )
        )
        cache_dir = root / "normalized"
        base = {"species": "Zea_mays", "runs_qc": [table], "provider": None, "limit": 10}
        counted, _ = cli.run_normalize(
            argparse_namespace(**base, runtime=None, cache_dir=cache_dir)
        )
        assert counted["unresolved_texts"] == 2 and not (cache_dir / "tissue.tsv").exists()
        done, _ = cli.run_normalize(
            argparse_namespace(**base, runtime=runtime, cache_dir=cache_dir)
        )
        assert done["classified"] == 2 and done["calls"] == 1, done
        cached = normalize.read_cache(cache_dir / "tissue.tsv")
        assert {(r["text"], r["value"], r["po_id"]) for r in cached} == {
            ("gall tissue | gall tissue", "leaf", "PO:0020103"),
            ("rnaseq", "not stated", ""),
        }
        # a second run sends only strings the cache lacks: none
        again, _ = cli.run_normalize(
            argparse_namespace(**base, runtime=runtime, cache_dir=cache_dir)
        )
        assert again["unresolved_texts"] == 0
        # over the limit: refused before any call
        rejects(
            lambda: cli.run_normalize(
                argparse_namespace(
                    **(base | {"limit": 1, "species": "Oryza_sativa"}),
                    runtime=runtime,
                    cache_dir=cache_dir,
                )
            ),
            "over --limit",
        )
        # builds read the cache for that species only
        with mock.patch.object(tissue_terms, "NORMALIZED", cache_dir):
            tissue_terms.normalized.cache_clear()
            try:
                assert classify.tissue_match(["Gall tissue | Gall tissue"], "Zea_mays") == (
                    "leaf",
                    "PO:0020103",
                    "model",
                )
                assert (
                    classify.classify_tissue(["Gall tissue | Gall tissue"], "Oryza_sativa")
                    == "not stated"
                )
                assert classify.classify_tissue(["RNAseq"], "Zea_mays") == "not stated"
            finally:
                tissue_terms.normalized.cache_clear()
    # A PO term the table lacks, or gives another class, falls back to the class's term.
    assert normalize.po_id("leaf", "no such term") == tissue_terms.CLASS_PO["leaf"]
    assert normalize.po_id("root", "flag leaf") == tissue_terms.CLASS_PO["root"]
    assert normalize.po_id("not stated", "") == ""
    # With a tissue_basis column, texts a pattern placed are sent too; ontology, model and
    # review placements are not. "Developing pod" was placed by the stage field ("seedling").
    based = [
        {"in_sheet": "yes", "tissue": "leaf", "tissue_basis": basis, "tissue_text": text}
        for basis, text in (
            ("pattern", "Total mRNAs from callus, leaf, panicle"),
            ("", "sample 12"),
            ("ontology", "flag leaf"),
            ("ontology", "Developing pod"),
            ("model", "gall tissue"),
            ("review", "xyz"),
        )
    ]
    assert normalize.unresolved_tissues(based) == [
        "developing pod",
        "sample 12",
        "total mrnas from callus, leaf, panicle",
    ], normalize.unresolved_tissues(based)
    print("PASS normalize: unplaced texts once, cached by species, read by builds, limit")


def check_time_zero() -> None:
    """A sample taken when the treatment starts is the baseline, also when the model names the
    treatment of its text; not after a recovery, or beside another treatment."""
    model = treatment_ontology.BASIS_MODEL
    baseline = ("0 min with heat stress", "cordycepin 0 h", "+Pst DC3000 0 hpi", "0h with Guy11")
    treated = (
        "Recovery 0 h post heat stress",
        "0 hour after post rehydration",
        "freezing stress at -4 C; sampled 0 h after the chamber reached -4 C",
        "Elevated [CO2] and 0 min of drought stress (control)-Biological replicate 1",
        "TuYV-0h aphids",
    )
    for text in baseline:
        found = treatment_ontology.canonicalize("treated", text)
        assert (found.canonical, found.is_control) == ("control", True), (text, found)
        assert treatment_ontology.time_zero(text), text
    for text in treated:
        found = treatment_ontology.canonicalize("treated", text)
        assert not found.is_control and found.basis == model, (text, found)
    # Microbes killed by heat are a microbe treatment, not heat.
    for text in ("heat-killed SynCom33", "heat inactivated Pseudomonas", "heat-killed cells"):
        assert "heat" not in treatment_ontology.by_patterns("treated", text).canonical, text
    for text in ("heat stress", "heat shock", "heat-treated"):
        assert treatment_ontology.by_patterns("treated", text).canonical == "heat", text
    for text in ("avrRpm1 4h", "10 h of 0.0 h light", "10d NaCl"):
        assert not treatment_ontology.time_zero(text), text
    # The library names of PRJEB25079 name line, elicitor and minutes; its other fields do not.
    for accession, expected in (
        ("ERR2316554", ("control / untreated", "control")),  # Col_mock_5
        ("ERR2314545", ("treated", "pamp_elicitor")),  # Col_nlp20_30
    ):
        found = classify.classify_sample(
            species.load("Arabidopsis_thaliana"),
            Sample("SAMEA1", title="Time course transcriptomics study", attributes={}),
            run(run_accession=accession, study_accession="PRJEB25079"),
        )
        assert (found.treatment, found.treatment_canonical) == expected, (accession, found)
    print("PASS time zero: the baseline of a treatment is a control")


def check_treatment_normalizer() -> None:
    """Issue #50: treatment texts go to the model once, cached by text; builds take the cached
    kind and stimuli before the treatment patterns, and parse dose and timepoint as before."""
    from genesis_curation.sheets import cli, normalize, treatment_ontology

    # "Ga" is Gossypium arboreum or the accession Ga-0; GA, ga3 and Ga3 are the hormone.
    for text, slug in (
        ("Ga:cold:CAGE-seq", "cold"),
        ("GA 10 uM", "gibberellin"),
        ("ga3", "gibberellin"),
        ("Ga3 spray", "gibberellin"),
        ("Ga-0 drought", "drought"),
    ):
        assert treatment_ontology.by_patterns("treated", text).canonical == slug, text
    rows = [
        {"in_sheet": "yes", "treatment_text": "100 mM NaCl, 6 h", "treatment_basis": "pattern"},
        {"in_sheet": "yes", "treatment_text": "100 mM  NaCl, 6 h", "treatment_basis": "pattern"},
        {"in_sheet": "yes", "treatment_text": "Mock vs flg22 | mock", "treatment_basis": ""},
        {"in_sheet": "yes", "treatment_text": "replicate 2", "treatment_basis": ""},
        {"in_sheet": "yes", "treatment_text": "decided", "treatment_basis": "model"},
        {"in_sheet": "yes", "treatment_text": "reviewed", "treatment_basis": "review"},
        {"in_sheet": "yes", "treatment_text": "25% PEG | 28C", "treatment_basis": "curated"},
        {"in_sheet": "no", "treatment_text": "left out", "treatment_basis": ""},
        {"in_sheet": "yes", "treatment_text": "", "treatment_basis": ""},
    ]
    texts = normalize.unresolved_treatments(rows)
    assert texts == ["100 mm nacl, 6 h", "mock vs flg22 | mock", "replicate 2"], texts
    # every slug in the instruction, with its PECO name
    assert "salt (sodium chloride exposure)" in normalize.treatment_instruction()
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        runtime = root / "runtime"
        (runtime / "config").mkdir(parents=True)
        store.initialize(runtime / "state" / "catalog")
        config = {
            "id": "test",
            "mode": "mock",
            "endpoint": None,
            "model": "test-model",
            "model_revision": None,
            "serving_revision": None,
            "external": False,
            "credential": None,
            "allowed_tasks": ["probe", "metadata", "diagnose", "ask"],
            "allowed_classifications": ["public"],
            "context_chars": 100000,
            "max_tokens": 512,
            "timeout_seconds": 1,
            "max_retries": 1,
            "concurrency": 1,
            "format_repair": False,
            "capabilities": {"json_schema": True, "tools": False, "streaming": False},
            "mock_response": {
                "answers": [
                    {"id": 0, "kind": "treatment", "stimuli": ["salt"]},
                    {"id": 1, "kind": "treatment", "stimuli": ["pamp_elicitor"]},
                    {"id": 2, "kind": "none", "stimuli": ["salt"]},
                ]
            },
        }
        (runtime / "config/providers.json").write_text(
            json.dumps({"schema_version": 1, "default_provider": "test", "providers": [config]})
        )
        table = root / "rna-seq.runs-qc.tsv"
        header = ["run", "in_sheet", "treatment_text", "treatment_basis"]
        table.write_text(
            "\t".join(header)
            + "\n"
            + "".join(
                f"R{n}\t" + "\t".join(r[k] for k in header[1:]) + "\n" for n, r in enumerate(rows)
            )
        )
        cache_dir = root / "normalized"
        base = {
            "species": "Arabidopsis_thaliana",
            "runs_qc": [table],
            "provider": None,
            "limit": 10,
            "field": "treatment",
        }
        done, _ = cli.run_normalize(
            argparse_namespace(**base, runtime=runtime, cache_dir=cache_dir)
        )
        assert done["classified"] == 3 and done["calls"] == 1, done
        cached = normalize.read_cache(cache_dir / "treatment.tsv")
        # 'none' keeps no stimuli (the schema allows only known slugs)
        assert {(r["text"], r["kind"], r["stimuli"]) for r in cached} == {
            ("100 mm nacl, 6 h", "treatment", "salt"),
            ("mock vs flg22 | mock", "treatment", "pamp_elicitor"),
            ("replicate 2", "none", ""),
        }, cached
        again, _ = cli.run_normalize(
            argparse_namespace(**base, runtime=runtime, cache_dir=cache_dir)
        )
        assert again["unresolved_texts"] == 0
        canonicalize = treatment_ontology.canonicalize
        with mock.patch.object(treatment_ontology, "NORMALIZED_PATH", cache_dir / "treatment.tsv"):
            treatment_ontology.normalized.cache_clear()
            try:
                salt = canonicalize("treated", "100 mM NaCl, 6 h")
                assert (salt.canonical, salt.dose, salt.timepoint, salt.basis) == (
                    "salt",
                    "100 mM",
                    "6 h",
                    "model",
                ), salt
                # The model reads the stimulus where a control word ruled before.
                pamp = canonicalize("control / untreated", "Mock vs flg22 | mock")
                assert (pamp.canonical, pamp.is_control, pamp.basis) == (
                    "pamp_elicitor",
                    False,
                    "model",
                ), pamp
                # 'none': the fallbacks decide, by the patterns.
                fallback = canonicalize("treated", "replicate 2", fallback_text="heat stress 2 h")
                assert (fallback.canonical, fallback.basis) == ("heat", "pattern"), fallback
                # A text the model has not seen: the patterns.
                drought = canonicalize("treated", "drought stress")
                assert (drought.canonical, drought.basis) == ("drought", "pattern"), drought
                assert canonicalize("not stated", "").basis == ""
                # Where the model names no stimulus the patterns may (Dec 21 rebuild): routine
                # growth it finds no condition in stays a control; a bare 'Treated' in a drought
                # study takes the study's stimulus.
                with (cache_dir / "treatment.tsv").open("a") as handle:
                    handle.write("field grown\tnone\t\tm\td\n")
                    handle.write("treated\ttreatment\t\tm\td\n")
                    handle.write("sterilized seeds\tnone\t\tm\td\n")
                treatment_ontology.normalized.cache_clear()
                grown = canonicalize("treated", "Field grown")
                assert (grown.canonical, grown.is_control, grown.basis) == (
                    "control",
                    True,
                    "pattern",
                ), grown
                study = canonicalize("treated", "Treated", study_text="Sorghum drought response")
                assert (study.canonical, study.basis) == ("drought", "pattern"), study
                bare = canonicalize("treated", "Treated", study_text="Sorghum time course")
                assert (bare.canonical, bare.basis) == ("other", "model"), bare
                assert canonicalize("treated", "sterilized seeds").canonical == ""
            finally:
                treatment_ontology.normalized.cache_clear()
    print("PASS treatment normalizer: texts once, cached by text, before the patterns")


def check_tissue_ontology() -> None:
    """Each placed tissue has a Plant Ontology term and the basis that placed it (issue #50):
    a PO name or synonym before a tissue pattern, which keeps only its class's term."""
    from genesis_curation.sheets import tissue_terms

    match = classify.tissue_match
    assert match(["flag leaf"]) == ("leaf", "PO:0020103", "ontology"), match(["flag leaf"])
    assert match(["root tip"])[1:] == ("PO:0000025", "ontology"), match(["root tip"])
    # Parts naming different terms of one class keep the class's term.
    assert match(["flag leaf, leaf lamina"]) == ("leaf", "PO:0025034", "ontology")
    # Only a pattern places this one: the class's term, basis 'pattern'.
    assert match(["Arabidopsis_stem_Col-0"]) == ("stem", "PO:0009047", "pattern")
    assert match(["root and leaf"]) == ("whole plant", "PO:0000003", "pool")
    assert match(["", "", "", "RNA-seq library 4"]) == ("not stated", "", "")
    assert match(["whole plant", "", "7-day-old"])[:2] == ("seedling", "PO:0008037")
    # Found when the ontology first went first (Dec 21 RNA-seq rebuild): a part qualifying its
    # organs is no exact term, and PO terms sampled as another organ have their own anchor.
    assert match(["7-day-old seedlings with roots"])[0] == "seedling", match(
        ["7-day-old seedlings with roots"]
    )
    assert match(["whole seedling (except the root)"])[0] == "seedling"
    assert match(["14 day seedlings without of roots"])[0] != "root"
    assert match(["flower bud"])[:2] == ("flower", "PO:0000056")
    assert match(["unopened flower bud"])[0] == "flower"
    assert match(["Floral Meristem"])[:2] == ("flower", "PO:0000229")
    assert match(["vegetative shoot apex"])[:2] == ("shoot", "PO:0025223")
    assert match(["embryo sac"])[0] == "flower"
    assert match(["Embryo scutellar node tissue"])[0] == "seed"
    assert tissue_terms.term_match("seedlings with roots", exact=True) == ("", "")
    for value, term in tissue_terms.CLASS_PO.items():
        assert value in tissue_terms.CLASSES and term.startswith("PO:"), (value, term)
    print("PASS tissue ontology: PO term and basis for every placed tissue")


def argparse_namespace(**values: object) -> argparse.Namespace:
    return argparse.Namespace(**values)


def check_unnamed_mutants() -> None:
    """Issue #51: an unnamed mutant is one no field or title names; full sheets keep and
    label it (runs-qc `unnamed_mutant`)."""
    unnamed = classify.is_unnamed_mutant
    mt = "mutant / transgenic"
    # names in titles, after the word mutant, and species-prefixed gene symbols
    assert not unnamed(mt, "mutant", "", fallback_text="Mutant ZmNFYA1, replicate 3")
    assert not unnamed(mt, "", "", fallback_text="RNA-Seq of SAM from par1 mutant (replicate 3)")
    assert not unnamed(mt, "", "", fallback_text="RNAseq for mutant o2")
    assert not unnamed(mt, "CRISPR", "", fallback_text="ZmWRKY53-KO CK, 7 days, rep3")
    assert not unnamed(mt, "", "", fallback_text="14DAP endosperm from zmros1ab mutant")
    assert not unnamed(mt, "", "", fallback_text="PtrpC:GLS1")
    # the study title counts by gene symbol only
    assert not unnamed(mt, "Mutant", "", study_text="Zm-Prx5 confers resistance to stalk rot")
    assert unnamed(mt, "Mutant", "", study_text="Leaf angle mutant of maize")
    # stock lines, reporters, upper-case and other-species gene symbols in titles
    for named in (
        "SALK_98205 phase 3",
        "Mock-treated Col-0 seedlings harboring DR5:GFP",
        "overexpression RBP45A rep 1",
        "HYP1ox_5P_1",
        "SiLRL1-OX-5-1",
    ):
        assert not unnamed(mt, "", "", fallback_text=named), named
    assert not unnamed(mt, "", "", study_text="Expression of Dendrobium catenatum DcCIPK24")
    assert not unnamed(mt, "", "", study_text="Sorted pWER::GFP Marker Line")
    # counters and generic words are not names
    assert unnamed(mt, "mutant", "", fallback_text="sample REP2 DAP14 HPI24")
    assert unnamed(mt, "", "", fallback_text="Illumina NovaSeq 6000 sequencing")
    assert unnamed(mt, "mutant", "", fallback_text="mutant rep1")
    assert unnamed(mt, "mutant", "", fallback_text="osmotic stress mutant")
    assert unnamed(mt, "", "", fallback_text="Mutant_JA-treatment, replicate 3")
    # "Wisc" is a maize panel, not a WiscDsLox T-DNA line
    wisc = Sample("S", title="Wisc maize leaf 14 Transcriptome (full plate)")
    zea = species.load("Zea_mays")
    assert classify.classify_sample(zea, wisc, run()).genotype != mt
    assert classify.MUTANT.search("WiscDsLox461-464")
    # the runs-qc label
    item = SimpleNamespace(
        genotype_class=mt,
        genotype_note="",
        sample=SimpleNamespace(genotype_text="mutant", tissue_text=""),
        run={"sample_title": "Mutant ZmNFYA1", "study_title": ""},
    )
    assert classify.unnamed_mutant_label(item) == ""
    item.run = {"sample_title": "mutant rep1", "study_title": ""}
    assert classify.unnamed_mutant_label(item) == "yes"
    print("PASS unnamed mutants: titles, gene symbols, study gene, Wisconsin panel, label")


def check_released_ids() -> None:
    """A rebuild keeps released sample ids even when a better tissue label changes them."""
    from genesis_curation.sheets import cli

    with tempfile.TemporaryDirectory() as folder:
        out = Path(folder)
        released = out / "released.tsv"
        released.write_text(
            "run\tsample_id\tin_sheet\n"
            "R1\tP_not-stated_S1_R1\tyes\nR2\tP_leaf_S2_R2\tyes\nR3\tP_root_S3_R3\tno\n"
        )
        (out / "rna-seq.tsv").write_text(
            "sample_id\tspecies\nP_stem_S1_R1\tZea_mays\nP_leaf_S2_R2\tZea_mays\n"
            "P_seed_S3_R3\tZea_mays\n"
        )
        (out / "rna-seq.runs-qc.tsv").write_text(
            "run\tsample_id\tin_sheet\ttissue\nR1\tP_stem_S1_R1\tyes\tstem\n"
            "R2\tP_leaf_S2_R2\tyes\tleaf\nR3\tP_seed_S3_R3\tyes\tseed\n"
        )
        assert cli.keep_released_ids(out, "rna-seq", released) == 1
        assert (out / "rna-seq.tsv").read_text().splitlines()[1:] == [
            "P_not-stated_S1_R1\tZea_mays",
            "P_leaf_S2_R2\tZea_mays",
            "P_seed_S3_R3\tZea_mays",
        ]
        qc = (out / "rna-seq.runs-qc.tsv").read_text().splitlines()
        assert qc[1] == "R1\tP_not-stated_S1_R1\tyes\tstem", qc
        # DAP-seq: a control's kept id follows into its treatments' control_sample.
        (out / "dap-seq.tsv").write_text(
            "sample_id\tcontrol_sample\nP_In_SAMC1_R4\t-\nP_Rep1_SAMC2_R5\tP_In_SAMC1_R4\n"
        )
        (out / "dap-seq.runs-qc.tsv").write_text(
            "run\tsample_id\tin_sheet\nR4\tP_In_SAMC1_R4\tyes\nR5\tP_Rep1_SAMC2_R5\tyes\n"
        )
        released.write_text(
            "run\tsample_id\tin_sheet\nR4\tP_In_CRX1_R4\tyes\nR5\tP_Rep1_CRX2_R5\tyes\n"
        )
        assert cli.keep_released_ids(out, "dap-seq", released) == 2
        assert (out / "dap-seq.tsv").read_text().splitlines()[1:] == [
            "P_In_CRX1_R4\t-",
            "P_Rep1_CRX2_R5\tP_In_CRX1_R4",
        ]
        # ... and into the single-end copy of a paired control.
        (out / "dap-seq.tsv").write_text(
            "sample_id\tcontrol_sample\nP_In_SAMC1_R4_read1\t-\n"
            "P_Rep1_CRX2_R5\tP_In_SAMC1_R4_read1\n"
        )
        (out / "dap-seq.runs-qc.tsv").write_text(
            "run\tsample_id\tin_sheet\nR4\tP_In_SAMC1_R4\tyes\nR5\tP_Rep1_CRX2_R5\tyes\n"
        )
        assert cli.keep_released_ids(out, "dap-seq", released) == 1
        assert (out / "dap-seq.tsv").read_text().splitlines()[1:] == [
            "P_In_CRX1_R4_read1\t-",
            "P_Rep1_CRX2_R5\tP_In_CRX1_R4_read1",
        ]
    print("PASS released sample ids are kept; the tissue column carries the new label")


def check_long_reads() -> None:
    from genesis_curation.sheets.measure import readlength

    stats = {
        "SRR1": "<AlignInfo>\n</AlignInfo>",
        "SRR2": '<Ref seqId="NC_003070.9"/>',
        "SRR3": '<Ref seqId="NC_003070.9"/>',
    }
    lens = {"SRR2": ["76, 61", "75, 828", "742, 76"], "SRR3": ["150, 150"]}
    asked: list[str] = []

    def stat(run: str) -> str:
        asked.append(run)
        if run == "SRR4":
            raise OSError("timeout")
        return stats[run]

    def lengths(run: str) -> list[str]:
        assert run in ("SRR2", "SRR3"), run  # read lengths only for runs stored as alignments
        return lens[run]

    with tempfile.TemporaryDirectory() as tmp:
        cache = Path(tmp) / "lengths.tsv"
        runs = ["SRR1", "SRR2", "SRR3", "SRR4"]
        found = readlength.screen_runs(runs, cache, stat, lengths, workers=2)
        assert found["SRR1"] == readlength.Screen("SRR1", "reads"), found["SRR1"]
        assert found["SRR2"] == readlength.Screen("SRR2", "alignments", 3, 828, 2), found
        assert not found["SRR3"].too_long and found["SRR2"].too_long
        assert found["SRR4"].stored == "error: timeout"
        asked.clear()
        again = readlength.screen_runs(runs, cache, stat, lengths, workers=2)
        assert asked == ["SRR4"] and again["SRR2"] == found["SRR2"], asked  # errors asked again
    print("PASS long reads: only runs stored as alignments are read; cached, errors retried")


def main() -> None:
    check_species()
    check_classes()
    check_genotype_label()
    check_excluded_runs()
    check_reused_calls()
    check_strandedness_overrides()
    check_genotype_terms()
    check_genotype_model()
    check_read1_only()
    check_assays()
    check_files()
    check_strand()
    check_duplicates()
    check_unindexed_runs()
    check_measured_copies()
    check_writers()
    check_archive_retries()
    check_stopped_measuring()
    check_refused_connections()
    check_control_words()
    check_build()
    check_alias_candidates()
    check_tissue_terms()
    check_normalize_cache()
    check_tissue_ontology()
    check_time_zero()
    check_treatment_normalizer()
    check_unnamed_mutants()
    check_released_ids()
    check_long_reads()


if __name__ == "__main__":
    main()
