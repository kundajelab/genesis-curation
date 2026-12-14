"""Offline verification of originating-paper retrieval, JATS XML slicing, quote-verified
study glossary extraction, disk caching, and escalation-only adjudication."""

from __future__ import annotations

import json
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from unittest import mock

from verify_ai import configuration

from genesis_curation.llm import evaluation, providers
from genesis_curation.registry import store
from genesis_curation.sheets import adjudicate, atac, classify, cli, dap, rna, scatac, tss
from genesis_curation.sheets.archives import Sample, SraExperiment, SraRun
from genesis_curation.sheets.species import load
from genesis_curation.web import intake, paper_glossary

JATS_ARTICLE = """<article>
  <front>
    <article-meta>
      <title-group>
        <article-title>Drought recovery transcriptome of Sorghum bicolor lines</article-title>
      </title-group>
      <abstract>
        <p>All plants were grown in the BTx623 background under greenhouse conditions.
        We profiled control (CK), drought treatment (DT), and drought recovery (DTR) leaves.</p>
      </abstract>
    </article-meta>
  </front>
  <body>
    <sec sec-type="intro">
      <title>Introduction</title>
      <p>Introductory paragraph one with general background.</p>
      <p>Introductory paragraph two without sample codes.</p>
      <p>Introductory paragraph three discussing drought physiology.</p>
      <p>Introductory paragraph four with unrelated text.</p>
    </sec>
    <sec sec-type="results">
      <title>Results</title>
      <p>Results paragraph before context window.</p>
      <p>Results lead-in one.</p>
      <p>Results lead-in two.</p>
      <p>Line X0 is a CRISPR knockout of SbDREB1 generated in BTx623.</p>
      <p>Results follow-up one.</p>
      <p>Results follow-up two.</p>
      <p>Distant results paragraph outside the two-paragraph window.</p>
      <table-wrap id="T1">
        <label>Table 1</label>
        <caption><p>Summary of sequenced libraries and sample codes.</p></caption>
        <table>
          <thead>
            <tr><th>Code</th><th>Genotype</th><th>Treatment</th></tr>
          </thead>
          <tbody>
            <tr><td>CK</td><td>BTx623 wild type</td><td>well-watered control</td></tr>
            <tr><td>DT</td><td>BTx623 wild type</td><td>10-day drought stress</td></tr>
            <tr><td>DTR</td><td>BTx623 wild type</td><td>48 h re-watering recovery</td></tr>
          </tbody>
        </table>
        <table-wrap-foot><p>Three biological replicates per condition.</p></table-wrap-foot>
      </table-wrap>
      <fig id="F1">
        <label>Figure 1</label>
        <caption><p>Phenotypes of X0 and PAW100 plants under DT stress.</p></caption>
      </fig>
    </sec>
    <sec sec-type="materials|methods">
      <title>Materials and Methods</title>
      <p>Seeds of Sorghum bicolor BTx623 and transgenic line PAW100 were sown in soil.</p>
      <p>Total RNA was extracted from fourth leaves for stranded polyA RNA-seq.</p>
    </sec>
  </body>
  <back>
    <notes notes-type="data-availability">
      <title><bold>Data Availability</bold></title>
      <p>Raw RNA-seq reads generated in this study were deposited at NCBI under PRJNA999001.</p>
    </notes>
  </back>
</article>"""

PUBMED_XML = """<PubmedArticleSet>
  <PubmedArticle>
    <MedlineCitation>
      <Article>
        <ArticleTitle>Abstract-only Arabidopsis line study</ArticleTitle>
        <Abstract>
          <AbstractText Label="METHODS">CAS denotes a cas1 mutant in Col-0.</AbstractText>
        </Abstract>
      </Article>
    </MedlineCitation>
    <PubmedData>
      <ArticleIdList>
        <ArticleId IdType="pubmed">38000001</ArticleId>
      </ArticleIdList>
    </PubmedData>
  </PubmedArticle>
</PubmedArticleSet>"""

PUBMED_WITH_PMC_XML = """<PubmedArticleSet>
  <PubmedArticle>
    <MedlineCitation>
      <Article>
        <ArticleTitle>Linked PMC study</ArticleTitle>
        <Abstract><AbstractText>Short abstract.</AbstractText></Abstract>
      </Article>
    </MedlineCitation>
    <PubmedData>
      <ArticleIdList>
        <ArticleId IdType="pubmed">38000002</ArticleId>
        <ArticleId IdType="pmc">PMC9999999</ArticleId>
      </ArticleIdList>
    </PubmedData>
  </PubmedArticle>
</PubmedArticleSet>"""


def check_pmids_and_originating() -> None:
    geo = "!Series_title = Example\n!Series_pubmed_id = 38000001\n"
    ena = (
        "<STUDY><STUDY_LINKS><STUDY_LINK><XREF_LINK>"
        "<DB>PUBMED</DB><ID>38000002</ID>"
        "</XREF_LINK></STUDY_LINK></STUDY_LINKS></STUDY>"
    )
    url_text = "See https://pubmed.ncbi.nlm.nih.gov/38000003/ for details."
    assert paper_glossary.extract_pmids(geo, ena, url_text) == [
        "38000001",
        "38000002",
        "38000003",
    ]

    # <notes notes-type="data-availability"> with nested <title><bold>Data Availability</bold>
    tree = ET.fromstring(JATS_ARTICLE)
    decl = paper_glossary.is_originating_jats(tree, ["PRJNA999001"])
    assert "PRJNA999001" in decl and "deposited" in decl, decl
    assert paper_glossary.is_originating_jats(tree, ["PRJNA000000"]) == ""

    # <sec sec-type="data-availability"> and <sec><title><bold>Data Availability</bold></title>
    sec_xml = (
        "<article><back><sec><title><bold>Data Availability Statement</bold></title>"
        "<p>Sequencing data are available in GEO under GSE777777.</p></sec></back></article>"
    )
    assert "GSE777777" in paper_glossary.is_originating_jats(ET.fromstring(sec_xml), ["GSE777777"])

    # Reject a citing paper mentioning the accession only in Discussion without data availability
    citing_xml = (
        "<article><body><sec><title>Discussion</title>"
        "<p>We compared our data with PRJNA999001 deposited previously.</p></sec></body></article>"
    )
    assert paper_glossary.is_originating_jats(ET.fromstring(citing_xml), ["PRJNA999001"]) == ""

    # Methods deposit-sentence fallback accepts first-party deposit in Materials & Methods
    methods_deposit = (
        '<article><body><sec sec-type="materials|methods"><title>Materials and methods</title>'
        "<p>Total RNA was extracted. The RNA-seq reads were deposited in the NCBI Sequence Read "
        "Archive under BioProject accession PRJNA1173527.</p></sec></body></article>"
    )
    decl_m = paper_glossary.is_originating_jats(ET.fromstring(methods_deposit), ["PRJNA1173527"])
    assert "PRJNA1173527" in decl_m and "deposited" in decl_m, decl_m

    # Methods fallback rejects reuse cues, bibliographic citations, and meta-analysis lists
    for bad_methods in (
        '<article><body><sec sec-type="methods"><title>Methods</title>'
        "<p>Reads for PRJNA1173527 were downloaded and re-analyzed from SRA.</p>"
        "</sec></body></article>",
        '<article><body><sec sec-type="methods"><title>Methods</title>'
        "<p>Reads for PRJNA1173527, previously deposited by Smith et al. (2024), were used.</p>"
        "</sec></body></article>",
        '<article><body><sec sec-type="methods"><title>Methods</title>'
        '<p>Data deposited under PRJNA1173527 <xref ref-type="bibr">[12]</xref> were compared.</p>'
        "</sec></body></article>",
        '<article><body><sec sec-type="methods"><title>Methods</title>'
        "<p>Reads deposited under PRJNA1173527, PRJNA222222, and PRJNA333333 were combined.</p>"
        "</sec></body></article>",
    ):
        assert (
            paper_glossary.is_originating_jats(ET.fromstring(bad_methods), ["PRJNA1173527"]) == ""
        ), bad_methods


def check_codes_and_slicing() -> None:
    tokens = paper_glossary.extract_code_tokens(
        [
            "CK_rep1",
            "DT-2",
            "DTR_R3",
            "X0 leaf",
            "CAS_seedling",
            "PAW100",
            "HCBP_bio1",
            "SRR123456",
            "SAMN987654",
            "WT leaf control",
        ]
    )
    for expected in ("CK", "DT", "DTR", "X0", "CAS", "PAW100", "HCBP"):
        assert expected in tokens, (expected, tokens)
    for excluded in ("rep1", "R3", "bio1", "SRR123456", "SAMN987654", "WT", "leaf", "control"):
        assert excluded not in tokens, (excluded, tokens)

    # Full-text JATS slicing
    sliced = paper_glossary.slice_jats(JATS_ARTICLE, ["CK_rep1", "DT_rep1", "X0_rep1", "PAW100"])
    assert sliced["source_kind"] == "full_text"
    text = sliced["text"]
    assert "[title]" in text and "Drought recovery transcriptome" in text
    assert "[abstract]" in text and "BTx623" in text
    assert "[table:Table 1]" in text and "CK | BTx623 wild type | well-watered control" in text
    assert "[fig:Figure 1]" in text and "PAW100" in text
    assert "[methods:p1]" in text and "transgenic line PAW100" in text
    # +-2 paragraph window around X0 hit included, distant paragraphs excluded
    assert "Line X0 is a CRISPR knockout of SbDREB1" in text
    assert "Results lead-in one." in text and "Results follow-up two." in text
    assert "Distant results paragraph outside the two-paragraph window." not in text
    assert "Introductory paragraph one" not in text

    # Budget cap respected
    capped = paper_glossary.slice_jats(JATS_ARTICLE, ["CK", "X0"], max_chars=500)
    assert len(capped["text"]) <= 500, len(capped["text"])

    # PubMed abstract-only slicing
    ab_sliced = paper_glossary.slice_jats(PUBMED_XML, ["CAS"])
    assert ab_sliced["source_kind"] == "abstract"
    assert "CAS denotes a cas1 mutant in Col-0." in ab_sliced["text"]


def check_fetch_paper(root: Path) -> None:
    state = root / "fetch-state"

    # 1. Archive-linked PMID -> PMC full text
    def fake_fetch_pmc(
        _state: Path, url: str, cancel: object = None, *, max_bytes: int = 0
    ) -> dict[str, Any]:
        if "efetch.fcgi" in url and "38000002" in url:
            return {"url": url, "text": PUBMED_WITH_PMC_XML}
        if "PMC9999999/fullTextXML" in url:
            assert max_bytes == paper_glossary.MAX_PAPER_BYTES
            return {"url": url, "text": JATS_ARTICLE}
        raise ValueError("unexpected url: " + url)

    with mock.patch.object(intake, "fetch", side_effect=fake_fetch_pmc):
        paper = paper_glossary.fetch_paper(
            state, "PRJNA999001", study_text="!Series_pubmed_id = 38000002"
        )
    assert paper is not None
    assert paper["source_kind"] == "full_text" and paper["pmcid"] == "PMC9999999"
    assert paper["relationship"] == "archive-linked"

    # 2. Archive-linked PMID with no PMC ID -> PubMed abstract fallback
    with mock.patch.object(
        intake,
        "fetch",
        side_effect=lambda _s, url, _c=None, **_k: {"url": url, "text": PUBMED_XML},
    ):
        paper = paper_glossary.fetch_paper(
            state, "PRJNA888888", study_text="!Series_pubmed_id = 38000001"
        )
    assert paper is not None and paper["source_kind"] == "abstract" and paper["pmid"] == "38000001"

    # 3. Europe PMC search: rejects citing paper without data availability, accepts originating
    citing_xml = "<article><body><p>We reused PRJNA999001.</p></body></article>"
    search_json = json.dumps(
        {
            "resultList": {
                "result": [
                    {"pmid": "10101010", "pmcid": "PMC1010101", "isOpenAccess": "N"},
                    {"pmid": "11111111", "pmcid": "PMC1111111"},
                    {"pmid": "22222222", "pmcid": "PMC2222222"},
                ]
            }
        }
    )

    def fake_search(
        _state: Path, url: str, cancel: object = None, *, max_bytes: int = 0
    ) -> dict[str, Any]:
        if "rest/search" in url:
            return {"url": url, "text": search_json}
        if "PMC1111111/fullTextXML" in url:
            return {"url": url, "text": citing_xml}
        if "PMC2222222/fullTextXML" in url:
            return {"url": url, "text": JATS_ARTICLE}
        raise ValueError("unexpected url: " + url)

    with mock.patch.object(intake, "fetch", side_effect=fake_search):
        paper = paper_glossary.fetch_paper(state, "PRJNA999001", study_text="")
    assert paper is not None
    assert paper["pmcid"] == "PMC2222222"
    assert paper["relationship"] == "explicit-data-availability"


def check_verify_and_cache(root: Path) -> None:
    paper_text = (
        "[abstract] All plants were grown in the BTx623 background.\n"
        "[table:Table 1] CK | BTx623 wild type | well-watered control\n"
        "[body:p4] Line X0 is a CRISPR knockout of SbDREB1 generated in BTx623."
    )
    raw = {
        "study_defaults": {
            "genotype": "BTx623",
            "genotype_class": "reference",
            "tissue": "leaf",
            "treatment": "",
            "treatment_class": "control / untreated",
            "peak_effect": "",
            "quotes": [
                "All plants were grown in the BTx623 background.",
                "fabricated quote not in text",
            ],
        },
        "entries": [
            {
                "code": "X0",
                "field": "genotype",
                "meaning": "CRISPR knockout of SbDREB1 in BTx623",
                "genotype_class": "mutant / transgenic",
                "locator": "body:p4",
                "quote": "Line X0 is a CRISPR knockout of SbDREB1 generated in BTx623.",
            },
            {
                "code": "FAKE",
                "field": "genotype",
                "meaning": "hallucinated mutant",
                "genotype_class": "mutant / transgenic",
                "locator": "body:p99",
                "quote": "FAKE is a hallucinated mutant not in the paper.",
            },
        ],
    }
    verified = paper_glossary.verify_glossary(raw, paper_text)
    assert verified["study_defaults"]["genotype"] == "BTx623"
    assert verified["study_defaults"]["tissue"] == "leaf"
    assert verified["study_defaults"]["treatment_class"] == "control / untreated"
    assert verified["study_defaults"]["quotes"] == [
        "All plants were grown in the BTx623 background."
    ]
    assert [e["code"] for e in verified["entries"]] == ["X0"], verified
    assert paper_glossary.has_signal(verified)

    # Study defaults with only fabricated quotes are cleared
    cleared = paper_glossary.verify_glossary(
        {
            "study_defaults": {
                "genotype": "Col-0",
                "genotype_class": "reference",
                "treatment": "",
                "quotes": ["not in paper"],
            },
            "entries": [],
        },
        paper_text,
    )
    assert not paper_glossary.has_signal(cleared)

    # Disk caching in for_study(): second call hits disk cache with zero provider calls
    state = root / "cache-state"
    store.initialize(state / "catalog")
    config = {**configuration(), "mock_response": raw}
    fake_paper = {
        "url": "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC2222222/fullTextXML",
        "pmid": "22222222",
        "pmcid": "PMC2222222",
        "source_kind": "full_text",
        "relationship": "explicit-data-availability",
        "xml": JATS_ARTICLE,
    }
    with (
        mock.patch.object(paper_glossary, "fetch_paper", return_value=fake_paper),
        mock.patch.object(providers, "invoke", wraps=providers.invoke) as invoke_spy,
    ):
        first, usage1 = paper_glossary.for_study(
            state,
            config,
            species_name="Sorghum bicolor",
            reference_genotype="BTx623",
            study_accession="PRJNA999001",
            study_title="Drought recovery",
            study_text="",
            sample_labels=["CK_rep1", "X0_rep1"],
        )
        second, usage2 = paper_glossary.for_study(
            state,
            config,
            species_name="Sorghum bicolor",
            reference_genotype="BTx623",
            study_accession="PRJNA999001",
            study_title="Drought recovery",
            study_text="",
            sample_labels=["X0_rep1", "CK_rep1"],  # same set, different order -> same cache key
        )
    assert invoke_spy.call_count == 1, f"expected 1 provider call, got {invoke_spy.call_count}"
    assert first is not None and second == first
    assert usage1 and usage2 == {}
    assert list((state / "paper-glossaries").glob("PRJNA999001_*.json"))


def check_escalation_and_cli(root: Path) -> None:
    @dataclass
    class Item:
        run: dict[str, str]
        reason: str = ""
        adjudication: tuple[str, str] | None = None
        genotype_class: str = ""
        genotype_note: str = ""

    class FakeArchive:
        def samples(self, accessions: Iterable[str]) -> dict[str, Sample]:
            return {a: Sample(a) for a in accessions}

    runtime = root / "esc-runtime"
    (runtime / "config").mkdir(parents=True)
    config = configuration()
    (runtime / "config" / "providers.json").write_text(
        json.dumps({"schema_version": 1, "providers": [config], "default_provider": "test"})
    )
    store.initialize(runtime / "state" / "catalog")
    sorghum = load("Sorghum_bicolor")

    # Study A: fully resolved in Pass 1 -> never calls fetch_paper
    items_a = [
        Item(
            {
                "run_accession": "SRR10",
                "sample_accession": "SAMN10",
                "study_accession": "PRJNA10",
                "study_title": "BTx623 leaf",
                "sample_title": "BTx623 wild type leaf",
            }
        )
    ]

    def pass1_resolved(*args: object, **kwargs: object) -> dict[str, Any]:
        return {
            "data": {
                "response": {
                    "decisions": [
                        {
                            "run": "SRR10",
                            "decision": "keep",
                            "reason_class": "",
                            "genotype_class": "reference",
                            "reason": "BTx623 wild type",
                            "quotes": ["BTx623 wild type leaf"],
                        }
                    ]
                },
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            }
        }

    with (
        mock.patch("genesis_curation.web.mining_sources.inspect", side_effect=ValueError("off")),
        mock.patch.object(paper_glossary, "fetch_paper") as fetch_mock,
        mock.patch.object(providers, "invoke", side_effect=pass1_resolved),
    ):
        stats_a = adjudicate.apply(
            items_a,
            sorghum,
            "rna-seq",
            FakeArchive(),
            adjudicate.Settings(runtime),
            log=lambda _: None,
        )
    assert fetch_mock.call_count == 0
    assert stats_a["papers_checked"] == 0 and stats_a["papers_found"] == 0

    # Study B: SRR20 resolved in Pass 1, SRR21 opaque code X0 unresolved -> escalates once,
    # re-adjudicates ONLY SRR21 with paper_glossary, and accepts verified paper quote
    items_b = [
        Item(
            {
                "run_accession": "SRR20",
                "sample_accession": "SAMN20",
                "study_accession": "PRJNA999001",
                "study_title": "Drought study",
                "sample_title": "BTx623 leaf control",
            }
        ),
        Item(
            {
                "run_accession": "SRR21",
                "sample_accession": "SAMN21",
                "study_accession": "PRJNA999001",
                "study_title": "Drought study",
                "sample_title": "X0 leaf",
            }
        ),
    ]
    fake_paper = {
        "url": "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC2222222/fullTextXML",
        "pmid": "22222222",
        "pmcid": "PMC2222222",
        "source_kind": "full_text",
        "relationship": "explicit-data-availability",
        "xml": JATS_ARTICLE,
    }
    invocations: list[dict[str, Any]] = []

    def staged_invoke(*args: object, **kwargs: object) -> dict[str, Any]:
        data = kwargs["data"]
        assert isinstance(data, dict)
        invocations.append(data)
        if "paper_passages" in data:
            return {
                "data": {
                    "response": {
                        "study_defaults": {
                            "genotype": "BTx623",
                            "genotype_class": "reference",
                            "tissue": "leaf",
                            "treatment": "",
                            "treatment_class": "control / untreated",
                            "peak_effect": "",
                            "quotes": ["All plants were grown in the BTx623 background"],
                        },
                        "entries": [
                            {
                                "code": "X0",
                                "field": "genotype",
                                "meaning": "CRISPR knockout of SbDREB1 in BTx623",
                                "genotype_class": "mutant / transgenic",
                                "locator": "body:p4",
                                "quote": (
                                    "Line X0 is a CRISPR knockout of SbDREB1 generated in BTx623."
                                ),
                            }
                        ],
                    },
                    "usage": {"prompt_tokens": 500, "completion_tokens": 80},
                }
            }
        if "paper_glossary" in data:
            assert list(data["runs"]) == ["SRR21"], (
                f"expected only unresolved run, got {data['runs']}"
            )
            return {
                "data": {
                    "response": {
                        "decisions": [
                            {
                                "run": "SRR21",
                                "decision": "keep",
                                "reason_class": "",
                                "genotype_class": "mutant / transgenic",
                                "reason": "X0 is CRISPR knockout per paper glossary",
                                "quotes": [
                                    "Line X0 is a CRISPR knockout of SbDREB1 generated in BTx623."
                                ],
                            }
                        ]
                    },
                    "usage": {"prompt_tokens": 200, "completion_tokens": 40},
                }
            }
        return {
            "data": {
                "response": {
                    "decisions": [
                        {
                            "run": "SRR20",
                            "decision": "keep",
                            "reason_class": "",
                            "genotype_class": "reference",
                            "reason": "BTx623 control",
                            "quotes": ["BTx623 leaf control"],
                        },
                        {
                            "run": "SRR21",
                            "decision": "keep",
                            "reason_class": "",
                            "genotype_class": "uncertain",
                            "reason": "opaque code X0",
                            "quotes": ["X0 leaf"],
                        },
                    ]
                },
                "usage": {"prompt_tokens": 150, "completion_tokens": 30},
            }
        }

    with (
        mock.patch("genesis_curation.web.mining_sources.inspect", side_effect=ValueError("off")),
        mock.patch.object(paper_glossary, "fetch_paper", return_value=fake_paper) as fetch_mock,
        mock.patch.object(providers, "invoke", side_effect=staged_invoke),
    ):
        stats_b = adjudicate.apply(
            items_b,
            sorghum,
            "rna-seq",
            FakeArchive(),
            adjudicate.Settings(runtime),
            log=lambda _: None,
        )
    assert fetch_mock.call_count == 1
    assert len(invocations) == 3  # Pass 1 + glossary + Pass 2 (SRR21 only)
    assert items_b[1].genotype_class == "mutant / transgenic", items_b[1]
    assert stats_b["papers_checked"] == 1
    assert stats_b["papers_found"] == 1
    assert stats_b["glossary_resolved"] == 1
    assert stats_b["prompt_tokens"] == 850 and stats_b["completion_tokens"] == 150

    # --no-papers / papers=False skips escalation completely
    items_off = [
        Item(
            {
                "run_accession": "SRR21",
                "sample_accession": "SAMN21",
                "study_accession": "PRJNA999001",
                "study_title": "Drought study",
                "sample_title": "X0 leaf",
            }
        )
    ]
    with (
        mock.patch("genesis_curation.web.mining_sources.inspect", side_effect=ValueError("off")),
        mock.patch.object(paper_glossary, "fetch_paper") as fetch_off,
        mock.patch.object(providers, "invoke", side_effect=staged_invoke),
    ):
        stats_off = adjudicate.apply(
            items_off,
            sorghum,
            "rna-seq",
            FakeArchive(),
            adjudicate.Settings(runtime, papers=False),
            log=lambda _: None,
        )
    assert fetch_off.call_count == 0
    assert "papers_checked" not in stats_off

    # CLI flags default to papers=True and opt out with --no-papers
    ns_default = cli.build_namespace(workflow="rna-seq", adjudicate=True, runtime=runtime)
    assert adjudicate.Settings(runtime).papers is True
    settings_default = cli.adjudication_settings(ns_default)
    assert settings_default is not None and settings_default.papers is True
    ns_off = cli.build_namespace(
        workflow="rna-seq", adjudicate=True, runtime=runtime, no_papers=True
    )
    settings_off = cli.adjudication_settings(ns_off)
    assert settings_off is not None and settings_off.papers is False

    # evaluation.run_adjudicate logs paper_escalated and respects papers=False
    eval_cases = [
        {
            "species": "Sorghum_bicolor",
            "workflow": "rna-seq",
            "study": "PRJNA999001",
            "run": "SRR21",
            "expected": "keep",
            "reason_class": "",
            "genotype_class": "mutant / transgenic",
        }
    ]
    fake_run = {
        "run_accession": "SRR21",
        "sample_accession": "SAMN21",
        "study_accession": "PRJNA999001",
        "study_title": "Drought study",
        "sample_title": "X0 leaf",
    }
    eval_state = root / "eval-state"
    store.initialize(eval_state / "catalog")
    with (
        mock.patch.object(evaluation.Archive, "runs", lambda self, a, f=None: [fake_run]),
        mock.patch.object(
            evaluation.Archive, "samples", lambda self, a: {"SAMN21": Sample("SAMN21")}
        ),
        mock.patch("genesis_curation.web.mining_sources.inspect", side_effect=ValueError("off")),
        mock.patch.object(paper_glossary, "fetch_paper", return_value=fake_paper),
        mock.patch.object(providers, "invoke", side_effect=staged_invoke),
    ):
        res_on = evaluation.run_adjudicate(
            eval_state, config, eval_cases, root / "cache", papers=True
        )
        res_off = evaluation.run_adjudicate(
            eval_state, config, eval_cases, root / "cache", papers=False
        )
    assert res_on[0]["paper_escalated"] is True
    assert res_on[0]["predicted_genotype"] == "mutant / transgenic"
    assert res_off[0]["paper_escalated"] is False
    assert res_off[0]["predicted_genotype"] == "uncertain"


def check_tissue_treatment_refinement(root: Path) -> None:
    """Paper escalation resolves unstated tissue & treatment (updating sample & sample_id),
    treats standard baseline growth as control / untreated, excludes runs that remain
    unstated or resolve to cell culture, and supports --adjudicate-scope unstated."""

    class FakeArchive:
        def samples(self, accessions: Iterable[str]) -> dict[str, Sample]:
            return {a: Sample(a) for a in accessions}

    runtime = root / "tt-runtime"
    (runtime / "config").mkdir(parents=True)
    config = configuration()
    (runtime / "config" / "providers.json").write_text(
        json.dumps({"schema_version": 1, "providers": [config], "default_provider": "test"})
    )
    store.initialize(runtime / "state" / "catalog")
    sorghum = load("Sorghum_bicolor")

    def cand(
        acc: str, tissue: str, treatment: str, genotype_class: str = "reference"
    ) -> rna.Candidate:
        return rna.Candidate(
            run={
                "run_accession": acc,
                "sample_accession": "SAMN" + acc,
                "study_accession": "PRJNA999001",
                "study_title": "Standard growth study",
                "sample_title": f"{acc} BTx623",
            },
            sample_id=f"PRJNA999001_{classify.tissue_label(tissue)}_SAMN{acc}_{acc}",
            sample=classify.SampleClass(
                genotype="reference (BTx623)" if genotype_class == "reference" else genotype_class,
                treatment=treatment,
                tissue=tissue,
            ),
            genotype_class=genotype_class,
        )

    # unstated_pool picks kept runs missing genotype, tissue or treatment.
    c_resolved = cand("SRR30", "leaf", "control / untreated")
    c_missing_both = cand("SRR31", "not stated", "not stated", genotype_class="not stated")
    c_still_missing = cand("SRR32", "not stated", "not stated")
    c_cell = cand("SRR33", "not stated", "control / untreated")
    c_missing_geno = cand("SRR34", "leaf", "control / untreated", genotype_class="not stated")
    c_uncertain_geno = cand(
        "SRR35", "leaf", "control / untreated", genotype_class=classify.UNCERTAIN
    )
    assert rna.unstated_pool(
        [c_resolved, c_missing_both, c_still_missing, c_cell, c_missing_geno, c_uncertain_geno]
    ) == {
        "SRR31",
        "SRR32",
        "SRR33",
        "SRR34",
        "SRR35",
    }

    fake_paper = {
        "url": "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC2222222/fullTextXML",
        "pmid": "22222222",
        "pmcid": "PMC2222222",
        "source_kind": "full_text",
        "relationship": "explicit-data-availability",
        "xml": JATS_ARTICLE,
    }

    def tt_invoke(*args: object, **kwargs: object) -> dict[str, Any]:
        data = kwargs["data"]
        assert isinstance(data, dict)
        if "paper_passages" in data:
            return {
                "data": {
                    "response": {
                        "study_defaults": {
                            "genotype": "BTx623",
                            "genotype_class": "reference",
                            "tissue": "leaf",
                            "treatment": "well-watered greenhouse",
                            "treatment_class": "control / untreated",
                            "peak_effect": "",
                            "quotes": [
                                "All plants were grown in the BTx623 background under "
                                "greenhouse conditions.",
                                "Total RNA was extracted from fourth leaves for stranded "
                                "polyA RNA-seq.",
                            ],
                        },
                        "entries": [],
                    },
                    "usage": {"prompt_tokens": 300, "completion_tokens": 50},
                }
            }
        if "paper_glossary" in data:
            return {
                "data": {
                    "response": {
                        "decisions": [
                            {
                                "run": "SRR31",
                                "decision": "keep",
                                "reason_class": "",
                                "genotype_class": "reference",
                                "tissue": "leaf",
                                "treatment": "control / untreated",
                                "treatment_detail": "",
                                "reason": "fourth leaves in standard greenhouse conditions",
                                "quotes": [
                                    "Total RNA was extracted from fourth leaves for stranded "
                                    "polyA RNA-seq."
                                ],
                            },
                            {
                                "run": "SRR32",
                                "decision": "keep",
                                "reason_class": "",
                                "genotype_class": "reference",
                                "tissue": "not stated",
                                "treatment": "not stated",
                                "treatment_detail": "",
                                "reason": "tissue and treatment still unclear",
                                "quotes": ["SRR32 BTx623"],
                            },
                            {
                                "run": "SRR33",
                                "decision": "keep",
                                "reason_class": "",
                                "genotype_class": "reference",
                                "tissue": "cell culture",
                                "treatment": "control / untreated",
                                "treatment_detail": "",
                                "reason": "protoplasts",
                                "quotes": ["SRR33 BTx623"],
                            },
                            {
                                "run": "SRR34",
                                "decision": "keep",
                                "reason_class": "",
                                "genotype_class": "not stated",
                                "tissue": "leaf",
                                "treatment": "control / untreated",
                                "treatment_detail": "",
                                "reason": "genotype not stated",
                                "quotes": ["SRR34 BTx623"],
                            },
                            {
                                "run": "SRR35",
                                "decision": "keep",
                                "reason_class": "",
                                "genotype_class": "uncertain",
                                "tissue": "leaf",
                                "treatment": "control / untreated",
                                "treatment_detail": "",
                                "reason": "unclear mutant title",
                                "quotes": ["SRR35 BTx623"],
                            },
                        ]
                    },
                    "usage": {"prompt_tokens": 120, "completion_tokens": 40},
                }
            }
        # Pass 1: archive-only leaves tissue/treatment (and SRR31/34/35 genotype) unresolved
        return {
            "data": {
                "response": {
                    "decisions": [
                        {
                            "run": r,
                            "decision": "keep",
                            "reason_class": "",
                            "genotype_class": (
                                "not stated" if r in {"SRR31", "SRR34", "SRR35"} else "reference"
                            ),
                            "tissue": "leaf" if r in {"SRR34", "SRR35"} else "not stated",
                            "treatment": (
                                "control / untreated" if r in {"SRR34", "SRR35"} else "not stated"
                            ),
                            "treatment_detail": "",
                            "reason": "archive omits metadata",
                            "quotes": [f"{r} BTx623"],
                        }
                        for r in data["runs"]
                    ]
                },
                "usage": {"prompt_tokens": 100, "completion_tokens": 30},
            }
        }

    items = [c_missing_both, c_still_missing, c_cell, c_missing_geno, c_uncertain_geno]
    with (
        mock.patch("genesis_curation.web.mining_sources.inspect", side_effect=ValueError("off")),
        mock.patch.object(paper_glossary, "fetch_paper", return_value=fake_paper) as fetch_mock,
        mock.patch.object(providers, "invoke", side_effect=tt_invoke),
    ):
        stats = adjudicate.apply(
            items,
            sorghum,
            "rna-seq",
            FakeArchive(),
            adjudicate.Settings(runtime, scope="unstated"),
            log=lambda _: None,
        )
    assert fetch_mock.call_count == 1 and stats["papers_checked"] == 1
    # SRR31 resolved via paper glossary -> kept, labeled reference, sample & sample_id updated!
    assert c_missing_both.reason == ""
    assert c_missing_both.genotype_class == "reference"
    assert c_missing_both.sample is not None
    assert c_missing_both.sample.tissue == "leaf"
    assert c_missing_both.sample.treatment == "control / untreated"
    assert c_missing_both.sample_id == "PRJNA999001_leaf_SAMNSRR31_SRR31"
    # SRR32 stayed not stated after paper lookup -> excluded!
    assert c_still_missing.reason == "metadata review: tissue and treatment not stated"
    # SRR33 resolved to cell culture -> excluded!
    assert c_cell.reason == "metadata review: tissue"
    # SRR34 and SRR35 stayed uncertain/not stated genotype -> unlabeled and excluded!
    assert c_missing_geno.genotype_class == ""
    assert c_missing_geno.reason == "metadata review: genotype not stated"
    assert c_uncertain_geno.genotype_class == ""
    assert c_uncertain_geno.reason == "metadata review: genotype not stated"

    # --allow-unstated-metadata keeps SRR32 and SRR34 when opted out
    c_opt_out = cand("SRR32", "not stated", "not stated")
    c_opt_out_geno = cand("SRR34", "leaf", "control / untreated", genotype_class="not stated")
    with (
        mock.patch("genesis_curation.web.mining_sources.inspect", side_effect=ValueError("off")),
        mock.patch.object(paper_glossary, "fetch_paper", return_value=None),
        mock.patch.object(providers, "invoke", side_effect=tt_invoke),
    ):
        adjudicate.apply(
            [c_opt_out, c_opt_out_geno],
            sorghum,
            "rna-seq",
            FakeArchive(),
            adjudicate.Settings(runtime, require_stated_metadata=False),
            log=lambda _: None,
        )
    assert c_opt_out.reason == ""
    assert c_opt_out_geno.reason == "" and c_opt_out_geno.genotype_class == "not stated"

    # recorded_decisions round-trips resolved fields and excludes still-unstated genotype/tissue
    qc = root / "tt-runs-qc.tsv"
    qc.write_text(
        "run\treason_left_out\tgenotype_class\tgenotype_note\ttissue\ttreatment\t"
        "treatment_text\tadjudication\tadjudication_reason\n"
        "SRR31\t\treference\t\tleaf\tcontrol / untreated\t\tkeep\tgreenhouse leaves\n"
        "SRR32\tmetadata review: tissue and treatment not stated\treference\t\t"
        "not stated\tnot stated\t\tkeep\tstill unclear\n"
        "SRR34\tmetadata review: genotype not stated\t\t\t"
        "leaf\tcontrol / untreated\t\tkeep\tgenotype not stated\n"
    )
    rec = adjudicate.recorded_decisions(qc)
    assert rec["SRR31"] == (
        "keep",
        "greenhouse leaves",
        "",
        "reference",
        "leaf",
        "control / untreated",
        "",
    )
    c_r1 = cand("SRR31", "not stated", "not stated", genotype_class="not stated")
    c_r2 = cand("SRR32", "not stated", "not stated")
    c_r3 = cand("SRR34", "leaf", "control / untreated", genotype_class="not stated")
    adjudicate.apply(
        [c_r1, c_r2, c_r3],
        sorghum,
        "rna-seq",
        FakeArchive(),
        adjudicate.Settings(None, recorded=rec),
        log=lambda _: None,
    )
    assert c_r1.reason == "" and c_r1.genotype_class == "reference" and c_r1.sample is not None
    assert (c_r1.sample.tissue, c_r1.sample.treatment) == ("leaf", "control / untreated")
    assert c_r1.sample_id == "PRJNA999001_leaf_SAMNSRR31_SRR31"
    assert c_r2.reason == "metadata review: tissue and treatment not stated"
    assert c_r3.genotype_class == "" and c_r3.reason == "metadata review: genotype not stated"

    # --allow-unstated-metadata also keeps recorded unstated drops on replay.
    c_r2_allow = cand("SRR32", "not stated", "not stated")
    adjudicate.apply(
        [c_r2_allow],
        sorghum,
        "rna-seq",
        FakeArchive(),
        adjudicate.Settings(None, recorded=rec, require_stated_metadata=False),
        log=lambda _: None,
    )
    assert c_r2_allow.reason == ""

    # Legacy RNA runs-qc (already has tissue/treatment columns, but review predated unstated
    # drops so reason_left_out is empty) must NOT drop kept runs on replay.
    legacy_qc = root / "legacy-rna-runs-qc.tsv"
    legacy_qc.write_text(
        "run\treason_left_out\tgenotype_class\tgenotype_note\ttissue\ttreatment\t"
        "treatment_text\tadjudication\tadjudication_reason\n"
        "SRR40\t\treference\t\tnot stated\tnot stated\t\tkeep\tconfirmed bulk RNA-seq\n"
        "SRR43\t\treference\t\tleaf\ttreated\ttitle: 6h\tkeep\tconfirmed treated RNA-seq\n"
    )
    legacy_rec = adjudicate.recorded_decisions(legacy_qc)
    c_legacy = cand("SRR40", "not stated", "not stated")
    c_legacy_tr = cand("SRR43", "leaf", "treated")
    adjudicate.apply(
        [c_legacy, c_legacy_tr],
        sorghum,
        "rna-seq",
        FakeArchive(),
        adjudicate.Settings(None, recorded=legacy_rec),
        log=lambda _: None,
    )
    assert c_legacy.reason == "", c_legacy.reason
    assert c_legacy_tr.reason == "", c_legacy_tr.reason

    # DAP-seq replay (no tissue/treatment columns in runs-qc) must drop the same unresolved
    # genotypes that a live DAP-seq run dropped, and keep them with --allow-unstated-metadata.
    dap_qc = root / "dap-runs-qc.tsv"
    dap_qc.write_text(
        "run\treason_left_out\tgenotype_class\tgenotype_note\tadjudication\tadjudication_reason\n"
        "SRR41\tmetadata review: genotype not stated\t\t\tkeep\tgenotype not stated\n"
        "SRR42\t\treference\tmetadata review: BTx623\tkeep\tBTx623 gDNA\n"
    )
    dap_rec = adjudicate.recorded_decisions(dap_qc)
    dap_c1 = rna.Candidate(
        run={"run_accession": "SRR41", "study_accession": "PRJNA999001", "sample_accession": "S41"},
        genotype_class="not stated",
    )
    dap_c2 = rna.Candidate(
        run={"run_accession": "SRR42", "study_accession": "PRJNA999001", "sample_accession": "S42"},
        genotype_class="not stated",
    )
    adjudicate.apply(
        [dap_c1, dap_c2],
        sorghum,
        "dap-seq",
        FakeArchive(),
        adjudicate.Settings(None, recorded=dap_rec),
        log=lambda _: None,
    )
    assert dap_c1.reason == "metadata review: genotype not stated" and dap_c1.genotype_class == ""
    assert dap_c2.reason == "" and dap_c2.genotype_class == "reference"
    dap_c1_allow = rna.Candidate(
        run={"run_accession": "SRR41", "study_accession": "PRJNA999001", "sample_accession": "S41"},
        genotype_class="not stated",
    )
    adjudicate.apply(
        [dap_c1_allow],
        sorghum,
        "dap-seq",
        FakeArchive(),
        adjudicate.Settings(None, recorded=dap_rec, require_stated_metadata=False),
        log=lambda _: None,
    )
    assert dap_c1_allow.reason == "" and dap_c1_allow.genotype_class == "not stated"

    # Model must not overwrite an already-stated rule/curated tissue or treatment (which would
    # also rewrite sample_id), except excluding cell culture.
    c_stated = cand("SRR50", "seedling", "treated")
    assert c_stated.sample is not None
    c_stated.sample = replace(c_stated.sample, treatment_text="100 mM NaCl")
    counts_s: Counter[str] = Counter()
    adjudicate.decide(
        c_stated,
        "keep",
        "paper says whole plant control",
        "",
        counts_s,
        genotype="reference",
        tissue="whole plant",
        treatment="control / untreated",
        treatment_detail="",
        require_stated_metadata=True,
    )
    assert c_stated.reason == ""
    assert c_stated.sample is not None
    assert c_stated.sample.tissue == "seedling"
    assert c_stated.sample_id == "PRJNA999001_seedling_SAMNSRR50_SRR50"
    assert c_stated.sample.treatment == "treated"
    assert c_stated.sample.treatment_text == "100 mM NaCl"
    # Bare stated 'treated' with empty treatment_text may still get treatment_text populated.
    c_bare = cand("SRR51", "leaf", "treated")
    adjudicate.decide(
        c_bare,
        "keep",
        "drought stress",
        "",
        counts_s,
        genotype="reference",
        tissue="root",
        treatment="treated",
        treatment_detail="drought 48 h",
        require_stated_metadata=True,
    )
    assert c_bare.sample is not None
    assert c_bare.sample.tissue == "leaf" and c_bare.sample.treatment_text == "drought 48 h"
    # Model revealing cell culture still overrides a stated organ tissue to exclude it.
    c_proto = cand("SRR52", "leaf", "control / untreated")
    adjudicate.decide(
        c_proto,
        "keep",
        "mesophyll protoplasts",
        "",
        counts_s,
        genotype="reference",
        tissue="cell culture",
        treatment="control / untreated",
        require_stated_metadata=True,
    )
    assert c_proto.sample is not None and c_proto.sample.tissue == "cell culture"
    assert c_proto.reason == "metadata review: tissue"

    # CLI wiring for --adjudicate-scope unstated and --allow-unstated-metadata
    ns = cli.build_namespace(
        workflow="rna-seq",
        adjudicate=runtime,
        adjudicate_scope="unstated",
        allow_unstated_metadata=True,
    )
    settings = cli.adjudication_settings(ns)
    assert settings is not None
    assert settings.scope == "unstated" and settings.require_stated_metadata is False


def check_cross_modal_adjudicate(root: Path) -> None:
    """Verify --adjudicate works across all five modalities (rna, atac, tss, dap, scatac)."""
    runtime = root / "cross-modal-runtime"
    (runtime / "config").mkdir(parents=True)
    (runtime / "config" / "providers.json").write_text(
        json.dumps(
            {"schema_version": 1, "providers": [configuration()], "default_provider": "test"}
        )
    )
    store.initialize(runtime / "state" / "catalog")
    sorghum = load("Sorghum_bicolor")

    # 1. CLI adjudication_settings accepts all five modalities
    for wf in ("rna-seq", "atac-seq", "tss-seq", "dap-seq", "scatac-reads"):
        assert wf in adjudicate.CRITERIA
        ns = cli.build_namespace(workflow=wf, adjudicate=runtime, adjudicate_scope="unstated")
        settings = cli.adjudication_settings(ns)
        assert settings is not None and settings.scope == "unstated"

    # 2. DAP-seq does not escalate on unstated tissue/treatment (only decision + genotype)
    dap_resolved = {
        "decision": "keep",
        "genotype_class": "reference",
        "tissue": "not stated",
        "treatment": "not stated",
    }
    assert adjudicate.needs_escalation(dap_resolved, "dap-seq") is False
    assert adjudicate.needs_escalation(dap_resolved, "atac-seq") is True
    assert adjudicate.needs_escalation({**dap_resolved, "genotype_class": "not stated"}, "dap-seq")

    class FakeArchive:
        def samples(self, accessions: Iterable[str]) -> dict[str, Sample]:
            return {a: Sample(a) for a in accessions}

    def ok_invoke(*args: object, **kwargs: object) -> dict[str, Any]:
        data = kwargs["data"]
        assert isinstance(data, dict)
        return {
            "data": {
                "response": {
                    "decisions": [
                        {
                            "run": r,
                            "decision": "keep",
                            "reason_class": "",
                            "genotype_class": "reference",
                            "tissue": "leaf",
                            "treatment": "control / untreated",
                            "treatment_detail": "",
                            "reason": "BTx623 leaf control",
                            "quotes": [f"{r} BTx623"],
                        }
                        for r in data["runs"]
                    ]
                },
                "usage": {"prompt_tokens": 80, "completion_tokens": 20},
            }
        }

    def make_run(acc: str) -> dict[str, str]:
        return {
            "run_accession": acc,
            "sample_accession": "SAMN" + acc,
            "study_accession": "PRJNA888001",
            "study_title": "BTx623 chromatin study",
            "sample_title": f"{acc} BTx623",
            "experiment_title": f"{acc} BTx623",
            "library_layout": "PAIRED",
            "read_count": "10000000",
        }

    # 3. ATAC-seq candidate adjudication + runs-qc columns
    atac_cand = atac.Candidate(
        run=make_run("SRR_ATAC1"),
        source="ena",
        sample_id="PRJNA888001_not-stated_SAMNSRR_ATAC1_SRR_ATAC1",
        sample=classify.SampleClass("not stated", "not stated", "not stated"),
        genotype_class="not stated",
    )
    assert adjudicate.scope_runs(sorghum, [atac_cand], "unstated", lambda _: None) == {"SRR_ATAC1"}
    with (
        mock.patch("genesis_curation.web.mining_sources.inspect", side_effect=ValueError("off")),
        mock.patch.object(paper_glossary, "fetch_paper", return_value=None),
        mock.patch.object(providers, "invoke", side_effect=ok_invoke),
    ):
        adjudicate.apply(
            [atac_cand],
            sorghum,
            atac.WORKFLOW,
            FakeArchive(),
            adjudicate.Settings(runtime, scope="unstated"),
            log=lambda _: None,
        )
    assert atac_cand.reason == "" and atac_cand.genotype_class == "reference"
    assert atac_cand.sample is not None and atac_cand.sample.tissue == "leaf"
    assert atac_cand.sample_id == "PRJNA888001_leaf_SAMNSRR_ATAC1_SRR_ATAC1"
    _, atac_qc = atac.sheet_rows(sorghum, [atac_cand])
    assert atac_qc[0]["adjudication"] == "keep"

    # 4. TSS-seq candidate adjudication + runs-qc columns
    tss_cand = tss.Candidate(
        run=make_run("SRR_TSS1"),
        study="PRJNA888001",
        method="CAGE",
        sample_id="PRJNA888001_not-stated_SAMNSRR_TSS1_SRR_TSS1",
        sample=classify.SampleClass("not stated", "not stated", "not stated"),
        genotype_class="not stated",
    )
    with (
        mock.patch("genesis_curation.web.mining_sources.inspect", side_effect=ValueError("off")),
        mock.patch.object(paper_glossary, "fetch_paper", return_value=None),
        mock.patch.object(providers, "invoke", side_effect=ok_invoke),
    ):
        adjudicate.apply(
            [tss_cand],
            sorghum,
            tss.WORKFLOW,
            FakeArchive(),
            adjudicate.Settings(runtime, scope="unstated"),
            log=lambda _: None,
        )
    assert tss_cand.reason == "" and tss_cand.genotype_class == "reference"
    tss_cand.signal = tss.Signal(10000, 0.8, 0.5, 0.6, "0", 0, "TruSeq")
    _, tss_qc = tss.sheet_rows(sorghum, [tss_cand])
    assert tss_qc[0]["adjudication"] == "keep"

    # 5. DAP-seq candidate adjudication (no sample/tissue/treatment; genotype only)
    dap_cand = dap.Candidate(
        run=make_run("SRR_DAP1"),
        genotype="unknown",
        genotype_class="not stated",
    )
    with (
        mock.patch("genesis_curation.web.mining_sources.inspect", side_effect=ValueError("off")),
        mock.patch.object(paper_glossary, "fetch_paper", return_value=None),
        mock.patch.object(providers, "invoke", side_effect=ok_invoke),
    ):
        adjudicate.apply(
            [dap_cand],
            sorghum,
            dap.WORKFLOW,
            FakeArchive(),
            adjudicate.Settings(runtime, scope="unstated"),
            log=lambda _: None,
        )
    assert dap_cand.reason == "" and dap_cand.genotype_class == "reference"
    dap_qc = dap.runs_qc([dap_cand], sorghum.reference_genotype)
    assert dap_qc[0]["genotype_class"] == "reference" and dap_qc[0]["adjudication"] == "keep"

    # 6. scATAC-reads Library adjudication + sample_ids refresh + runs-qc columns
    exp = SraExperiment(
        accession="SRX_SC1",
        study="PRJNA888001",
        study_title="BTx623 single-cell chromatin study",
        title="SRR_SC1 BTx623",
        library_name="lib1",
        strategy="ATAC-seq",
        source="GENOMIC",
        selection="other",
        instrument="Illumina NovaSeq 6000",
        taxon=4558,
        organism="Sorghum bicolor",
        sample=Sample("SAMN_SC1", title="SRR_SC1 BTx623"),
        runs=(SraRun("SRR_SC1", 5_000_000, (50.0, 16.0, 50.0)),),
    )
    lib = scatac.Library(
        experiments=[exp],
        chemistry="10x-atac-v1",
        sample=classify.SampleClass("not stated", "not stated", "not stated"),
        genotype_class="not stated",
    )
    scatac.sample_ids([lib])
    assert lib.sample_id == "PRJNA888001_not-stated"
    with (
        mock.patch("genesis_curation.web.mining_sources.inspect", side_effect=ValueError("off")),
        mock.patch.object(paper_glossary, "fetch_paper", return_value=None),
        mock.patch.object(providers, "invoke", side_effect=ok_invoke),
    ):
        adjudicate.apply(
            [lib],
            sorghum,
            scatac.WORKFLOW,
            scatac._LibrarySamples([lib], FakeArchive()),
            adjudicate.Settings(runtime, scope="unstated"),
            log=lambda _: None,
        )
    scatac.sample_ids([lib])
    assert lib.reason == "" and lib.genotype_class == "reference"
    assert lib.sample is not None and lib.sample.tissue == "leaf"
    assert lib.sample_id == "PRJNA888001_leaf"
    _, sc_qc = scatac.sheet_rows(sorghum, [lib])
    assert sc_qc[0]["adjudication"] == "keep"

    # 7. Unknown generic "treated" runs escalate under unstated scope and are excluded if
    # treatment_canonical remains unresolved after adjudication; resolved doses/timepoints keep.
    c_unknown_tr = rna.Candidate(
        run=make_run("SRR_UNK_TR"),
        sample_id="PRJNA888001_leaf_SAMN_UNK_TR_SRR_UNK_TR",
        sample=classify.SampleClass(
            genotype="reference (BTx623)",
            treatment="treated",
            tissue="leaf",
            treatment_text="title: 6h",
            treatment_canonical="",
            treatment_timepoint="6 h",
        ),
        genotype_class="reference",
    )
    c_known_tr = rna.Candidate(
        run=make_run("SRR_KNOWN_TR"),
        sample_id="PRJNA888001_leaf_SAMN_KNOWN_TR_SRR_KNOWN_TR",
        sample=classify.SampleClass(
            genotype="reference (BTx623)",
            treatment="treated",
            tissue="leaf",
            treatment_text="title: 6h",
            treatment_canonical="",
            treatment_timepoint="6 h",
        ),
        genotype_class="reference",
    )
    assert adjudicate.unstated_pool([c_unknown_tr, c_known_tr]) == {"SRR_UNK_TR", "SRR_KNOWN_TR"}
    assert adjudicate.needs_escalation(
        {
            "decision": "keep",
            "genotype_class": "reference",
            "tissue": "leaf",
            "treatment": "treated",
            "treatment_canonical": "not stated",
        },
        "rna-seq",
    )

    def tr_invoke(*args: object, **kwargs: object) -> dict[str, Any]:
        data = kwargs["data"]
        assert isinstance(data, dict)
        return {
            "data": {
                "response": {
                    "decisions": [
                        {
                            "run": "SRR_UNK_TR",
                            "decision": "keep",
                            "reason_class": "",
                            "genotype_class": "reference",
                            "tissue": "leaf",
                            "treatment": "treated",
                            "treatment_detail": "",
                            "treatment_canonical": "not stated",
                            "treatment_dose": "",
                            "treatment_timepoint": "6 h",
                            "reason": "treatment identity not stated",
                            "quotes": ["SRR_UNK_TR BTx623"],
                        },
                        {
                            "run": "SRR_KNOWN_TR",
                            "decision": "keep",
                            "reason_class": "",
                            "genotype_class": "reference",
                            "tissue": "leaf",
                            "treatment": "treated",
                            "treatment_detail": "0.15 M NaCl 6 hours",
                            "treatment_canonical": "salt",
                            "treatment_dose": "0.15 M",
                            "treatment_timepoint": "6 hours",
                            "peak_effect": True,
                            "reason": "salt stress 150 mM",
                            "quotes": ["SRR_KNOWN_TR BTx623"],
                        },
                    ]
                },
                "usage": {"prompt_tokens": 90, "completion_tokens": 30},
            }
        }

    with (
        mock.patch("genesis_curation.web.mining_sources.inspect", side_effect=ValueError("off")),
        mock.patch.object(paper_glossary, "fetch_paper", return_value=None),
        mock.patch.object(providers, "invoke", side_effect=tr_invoke),
    ):
        adjudicate.apply(
            [c_unknown_tr, c_known_tr],
            sorghum,
            rna.WORKFLOW,
            FakeArchive(),
            adjudicate.Settings(runtime, scope="unstated"),
            log=lambda _: None,
        )
    assert c_unknown_tr.reason == "metadata review: treatment not stated"
    assert c_known_tr.reason == "" and c_known_tr.sample is not None
    assert (
        c_known_tr.sample.treatment_canonical,
        c_known_tr.sample.treatment_dose,
        c_known_tr.sample.treatment_timepoint,
        c_known_tr.sample.peak_effect,
    ) == ("salt", "150 mM", "6 h", "yes")

    # 8. Paper JATS slicing captures Results peak-response sentences and verify_glossary keeps
    # quote-backed peak_effect; recorded_decisions round-trips peak_effect cleanly.
    peak_xml = (
        "<article><front><article-meta>"
        "<title-group><article-title>Salt time course</article-title></title-group>"
        "</article-meta></front><body><sec><title>Results</title>"
        "<p>The largest number of differentially expressed genes was observed at 6 h "
        "under 150 mM NaCl.</p></sec></body></article>"
    )
    sliced = paper_glossary.slice_jats(peak_xml, codes=[])
    assert "largest number of differentially expressed genes" in sliced["text"]
    verified_peak = paper_glossary.verify_glossary(
        {
            "study_defaults": {
                "genotype": "",
                "genotype_class": "",
                "tissue": "",
                "treatment": "150 mM NaCl",
                "treatment_class": "treated",
                "peak_effect": "150 mM NaCl at 6 h",
                "quotes": [
                    "The largest number of differentially expressed genes was observed at 6 h "
                    "under 150 mM NaCl."
                ],
            },
            "entries": [],
        },
        sliced["text"],
    )
    assert verified_peak["study_defaults"]["peak_effect"] == "150 mM NaCl at 6 h"
    assert paper_glossary.has_signal(verified_peak)
    qc_peak = root / "peak-runs-qc.tsv"
    qc_peak.write_text(
        "run\treason_left_out\tgenotype_class\tgenotype_note\ttissue\ttreatment\t"
        "treatment_text\ttreatment_canonical\ttreatment_dose\ttreatment_timepoint\t"
        "peak_effect\tadjudication\tadjudication_reason\n"
        "SRR_KNOWN_TR\t\treference\t\tleaf\ttreated\t150 mM NaCl 6 h\tsalt\t150 mM\t6 h\t"
        "yes\tkeep\tpeak salt response\n"
    )
    rec_peak = adjudicate.recorded_decisions(qc_peak)
    assert rec_peak["SRR_KNOWN_TR"][-1] == "yes"


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="paper-glossary-") as tmp:
        root = Path(tmp)
        check_pmids_and_originating()
        check_codes_and_slicing()
        check_fetch_paper(root)
        check_verify_and_cache(root)
        check_escalation_and_cli(root)
        check_tissue_treatment_refinement(root)
        check_cross_modal_adjudicate(root)
    print("paper glossary: ok")


if __name__ == "__main__":
    main()
