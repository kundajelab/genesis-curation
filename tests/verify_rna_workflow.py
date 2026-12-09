"""RNA metadata, exact paper bindings and restart-safe study enrichment."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

from genesis_curation.contracts.records import canonical, fingerprint
from genesis_curation.curation import harmonize
from genesis_curation.llm import providers
from genesis_curation.web import (
    campaigns,
    catalog,
    constraints,
    intake,
    mining,
    papers,
    preparation,
    research_search,
    runtime,
    studies,
    taxonomy,
    workflow,
    workspace,
)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="rna-evidence-") as folder:
        root = Path(folder)
        runtime.initialize(root, "tester", "synthetic-rna-password")
        ids = catalog.import_rows(
            root / "catalog",
            canonical(
                [
                    {
                        "id": "SRR1234",
                        "run_accession": "SRR1234",
                        "sample_name": "leaf_01",
                        "organism": "Sorghum bicolor",
                        "assay": "RNA-seq",
                        "library_selection": "polyA",
                        "cell_resolution": "bulk",
                        "age": "14",
                        "age_unit": "days after germination",
                    },
                    {
                        "id": "SRR12345",
                        "run_accession": "SRR12345",
                        "sample_name": "leaf_02",
                        "organism": "Sorghum bicolor",
                        "assay": "RNA-seq",
                    },
                ]
            ),
            "synthetic.json",
            "synthetic",
            "id",
            "public",
            "tester",
        )
        key = studies.link(root / "catalog", ids, "SRP123456", "tester", accession="SRP123456")
        rows = studies.get(root / "catalog", key)["records"]
        by_name = {r["name"]: r for r in rows}
        one, two = by_name["SRR1234"], by_name["SRR12345"]
        matches = papers.bind(
            rows,
            "SRR12345 is from roots.\nSRR1234 and SRR12345 were sequenced.\n"
            "leaf_01: leaf tissue.\nGSE123456 used leaves.\nSRR123456789 unrelated.",
        )
        assert len(matches[one["id"]]) == len(matches[two["id"]]) == 1
        assert matches[one["id"]][0]["alias"] == "leaf_01"
        fields = {f["field"]: f for f in one["fields"]}
        assert fields["age_unit"]["value"] == "days after germination"
        assert fields["library_selection"]["value"] == "polyA"
        assert preparation.select_skill(root / "skills", one)["id"] == "plant-rna-metadata"
        cell = {
            **one,
            "original": {**one["original"], "_modality": "RNA-seq"},
            "fields": [
                {**f, "value": "single-cell RNA-seq"} if f["field"] == "assay" else f
                for f in one["fields"]
            ],
        }
        assert preparation.select_skill(root / "skills", cell)["id"] == "plant-celltype-metadata"
        requested = {"library_selection": "polyA", "tissue": "root"}
        checks = constraints.assess(one, requested)
        assert checks["library_selection"]["status"] == "supported"
        assert checks["tissue"]["status"] == "unresolved"
        searches = research_search.recipes(["Sorghum bicolor"], ["RNA-seq"], "RNA pilot", requested)
        assert any(q.get("terms") == ["polyA", "root"] for q in searches)
        assert any(not q.get("terms") for q in searches)  # Preserve broad coverage.
        config_path = Path(__file__).parents[1] / "examples/curation/providers.mock.json"
        config = providers.select(config_path, "mock") | {"mode": "live"}
        task = {
            "id": "synthetic-job",
            "actor": "tester",
            "payload": {
                "study": key,
                "provider": "mock",
                "provider_hash": fingerprint(config),
                "constraints": requested,
            },
        }
        calls = []

        def annotate(*args: object, **kwargs: object) -> dict[str, Any]:
            calls.append("annotate")
            studies.preparation(root / "catalog", key, {"status": "COMPLETED"})
            return {"study": key}

        def enrich(*args: object, **kwargs: object) -> dict[str, Any]:
            intake.attach(
                root / "catalog",
                one["id"],
                "tissue: leaf\nSRR1234",
                "https://www.ebi.ac.uk/europepmc/test",
                "sample",
                "tester",
            )
            return {"status": "retrieved", "changed": [one["id"]]}

        with (
            patch.object(providers, "select", return_value=config),
            patch.object(preparation, "annotate", side_effect=annotate),
            patch.object(papers, "enrich", side_effect=enrich),
            patch.object(taxonomy, "resolve", return_value={}) as resolver,
        ):
            result = workflow.run(root, config_path, task)
            assert result["workflow_stage"] == "paper-retrieval" and result["pending"]
            assert studies.get(root / "catalog", key)["preparation"]["status"] == "RUNNING"
            # Simulate evidence attachment before a lost checkpoint. An idempotent retry must
            # still annotate the attached paper evidence.
            enrich()
            with patch.object(
                papers, "enrich", return_value={"status": "retrieved", "changed": []}
            ):
                assert workflow.run(root, config_path, task)["workflow_stage"] == "paper-annotation"
            assert workflow.run(root, config_path, task)["workflow_stage"] == "validation"
            assert not workflow.run(root, config_path, task)["pending"]
            assert len(calls) == 2 and resolver.call_count == 1
            state = studies.get(root / "catalog", key)
            flow = state["preparation"]["workflow"]
            assert flow["final"]["supported"] > flow["initial"]["supported"]
            assert flow["constraints"][one["id"]]["tissue"]["status"] == "contradicted"
            assert any("Requested root" in t["reason"] for t in state["tasks"])
            workflow.run(root, config_path, task)
            assert len(calls) == 2  # Completed checkpoint does not re-invoke the model.
        xml = (
            "<TaxaSet><Taxon><ScientificName>Sorghum bicolor</ScientificName><LineageEx>"
            "<Taxon><TaxId>33090</TaxId></Taxon></LineageEx></Taxon></TaxaSet>"
        )
        with (
            patch.object(intake, "fetch", return_value={"text": xml, "retrieved_at": "fixture"}),
            patch.object(taxonomy.mining_sources, "taxon", return_value=4558),
        ):
            resolved = taxonomy.resolve(
                root, studies.get(root / "catalog", key)["records"], "tester"
            )
        assert resolved["Sorghum bicolor"]["id"] == "NCBITaxon:4558"
        assert catalog.get(root / "catalog", one["id"])["taxonomy"]["status"] == "verified"

        # Short sample codes (CK, X0), JATS tables + <notes notes-type="data-availability">,
        # GEO-supplementary-only status == "retrieved", and verified glossary: scope grounding.
        code_ids = catalog.import_rows(
            root / "catalog",
            canonical(
                [
                    {
                        "id": "SRR9001",
                        "run_accession": "SRR9001",
                        "sample_name": "CK",
                        "organism": "Sorghum bicolor",
                        "assay": "RNA-seq",
                    },
                    {
                        "id": "SRR9002",
                        "run_accession": "SRR9002",
                        "sample_name": "X0",
                        "organism": "Sorghum bicolor",
                        "assay": "RNA-seq",
                    },
                ]
            ),
            "codes.json",
            "synthetic",
            "id",
            "public",
            "tester",
        )
        code_key = studies.link(
            root / "catalog", code_ids, "PRJNA777001", "tester", accession="PRJNA777001"
        )
        code_study = studies.get(root / "catalog", code_key)
        code_aliases = papers.aliases(code_study["records"])
        assert "CK" in code_aliases and "X0" in code_aliases, code_aliases

        jats = (
            "<article><body><table-wrap><label>Table 1</label><table>"
            "<tr><th>Code</th><th>Genotype</th></tr>"
            "<tr><td>CK</td><td>BTx623 wild type</td></tr>"
            "<tr><td>X0</td><td>SbDREB1 knockout mutant</td></tr>"
            "</table></table-wrap></body>"
            '<back><notes notes-type="data-availability">'
            "<title><bold>Data Availability</bold></title>"
            "<p>Reads were deposited under PRJNA777001.</p></notes></back></article>"
        )

        def fake_enrich_fetch(
            _root: Path, url: str, _cancel: object = None, **_kwargs: object
        ) -> dict[str, Any]:
            if "ena/browser/api/xml" in url:
                return {"url": url, "text": "<STUDY/>"}
            if "europepmc/webservices/rest/search" in url:
                return {
                    "url": url,
                    "text": '{"resultList":{"result":[{"pmid":"1","pmcid":"PMC777001"}]}}',
                }
            if "PMC777001/fullTextXML" in url:
                return {"url": url, "text": jats}
            raise ValueError("unexpected url: " + url)

        with patch.object(intake, "fetch", side_effect=fake_enrich_fetch):
            enriched = papers.enrich(root, code_study, "tester")
        assert enriched["status"] == "retrieved" and len(enriched["changed"]) == 2, enriched

        # GEO study where no paper is found but GEO supplementary metadata attaches evidence
        geo_ids = catalog.import_rows(
            root / "catalog",
            canonical(
                [
                    {
                        "id": "SRR9003",
                        "run_accession": "SRR9003",
                        "sample_name": "PAW100",
                        "organism": "Sorghum bicolor",
                        "assay": "RNA-seq",
                    }
                ]
            ),
            "geo.json",
            "synthetic",
            "id",
            "public",
            "tester",
        )
        geo_key = studies.link(
            root / "catalog", geo_ids, "GSE777002", "tester", accession="GSE777002"
        )
        geo_study = studies.get(root / "catalog", geo_key)

        def fake_gather(
            _root: Path, _cand: object, needs: list[dict[str, Any]], actor: str, _cancel: object
        ) -> list[dict[str, Any]]:
            intake.attach(
                root / "catalog",
                needs[0]["id"],
                "PAW100: overexpression line",
                "https://ftp.ncbi.nlm.nih.gov/geo/series/GSE777nnn/GSE777002/suppl/meta.tsv",
                "sample",
                actor,
            )
            return [{"status": "attached"}]

        with (
            patch.object(intake, "fetch", side_effect=ValueError("no paper")),
            patch.object(papers.mining_documents, "gather", side_effect=fake_gather),
        ):
            geo_res = papers.enrich(root, geo_study, "tester")
        assert geo_res["status"] == "retrieved" and geo_res["changed"] == [geo_ids[0]], geo_res

        # verify_scope allows study_context only when locator is glossary: & quote has own code
        code_record = catalog.get(root / "catalog", code_ids[1])
        intake.attach(
            root / "catalog",
            code_record["id"],
            "X0: SbDREB1 knockout mutant; CK: BTx623 wild type",
            "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC777001/fullTextXML",
            "study_context",
            "tester",
        )
        code_record = catalog.get(root / "catalog", code_ids[1])
        study_ver = [
            s["version"]
            for s in code_record["sources"]
            if code_record["source_scopes"].get(s["version"]) == "study_context"
        ][0]
        preparation.verify_scope(
            code_record,
            [
                {
                    "field": "genotype",
                    "status": "known",
                    "evidence": [
                        {
                            "source_version": study_ver,
                            "locator": "glossary:body:p4",
                            "quote": "X0: SbDREB1 knockout mutant",
                        }
                    ],
                }
            ],
        )
        for bad_citation in (
            {
                "source_version": study_ver,
                "locator": "body:p4",  # not glossary:
                "quote": "X0: SbDREB1 knockout mutant",
            },
            {
                "source_version": study_ver,
                "locator": "glossary:table:1",
                "quote": "CK: BTx623 wild type",  # does not match this sample's code (X0)
            },
        ):
            try:
                preparation.verify_scope(
                    code_record,
                    [{"field": "genotype", "status": "known", "evidence": [bad_citation]}],
                )
            except ValueError as error:
                assert "Study context needs explicit sample attribution" in str(error)
            else:
                raise AssertionError(f"Expected verify_scope to reject {bad_citation}")

        # Point-12 edge cases:
        # 1. papers.enrich skips partially reviewed records upfront without network calls
        rev_ids = catalog.import_rows(
            root / "catalog",
            canonical([{"id": "SRR9010", "organism": "Sorghum bicolor", "assay": "RNA-seq"}]),
            "rev.json",
            "synthetic",
            "id",
            "public",
            "tester",
        )
        rev_state = catalog.get(root / "catalog", rev_ids[0])
        catalog.decide(
            root / "catalog",
            rev_ids[0],
            rev_state["version"],
            "organism",
            "approve",
            "Checked",
            "tester",
        )
        rev_key = studies.link(
            root / "catalog", rev_ids, "PRJNA777099", "tester", accession="PRJNA777099"
        )
        with patch.object(intake, "fetch", side_effect=AssertionError("should not fetch")):
            rev_res = papers.enrich(root, studies.get(root / "catalog", rev_key), "tester")
        assert rev_res["status"] == "not-needed" and rev_res["skipped_reviewed"] == 1, rev_res

        # 2. intake.geo_row preserves 3+ distinct duplicate values instead of overwriting
        geo_text = (
            "!Sample_relation = BioSample: http://www.ncbi.nlm.nih.gov/biosample/SAMN111\n"
            "!Sample_relation = SRA: http://www.ncbi.nlm.nih.gov/sra?term=SRX222\n"
            "!Sample_relation = Reanalyzed by: GSE999999\n"
        )
        parsed = intake.geo_row(geo_text, "GSM1")
        assert "SAMN111" in parsed["relations"]
        assert "SRX222" in parsed["additional_relations"]
        assert "GSE999999" in parsed["additional_relations"]

        # 3. harmonize parses http:// !Sample_relation and raises ValueError on invalid pointers
        src_geo = harmonize.source_record(geo_text, "geo:GSM1", "text/plain")
        extracted = {
            f["field"]: f["value"]
            for f in harmonize.extract({"data": {"sources": [src_geo]}}, {})
            if f["status"] == "known"
        }
        assert extracted["biosample_accession"] == "SAMN111", extracted
        assert extracted["experiment_accession"] == "SRX222", extracted
        src_json = harmonize.source_record(
            '{"items": ["a"], "name": "x"}', "row.json", "application/json"
        )
        for bad_loc in ("/missing", "/items/99", "/items/-1", "/items/abc", "/name/sub", "line:x"):
            try:
                harmonize.locate(src_json, bad_loc)
            except ValueError:
                pass
            else:
                raise AssertionError(f"Expected ValueError for locator {bad_loc}")

        # 4. mining.assess tracks round-1 truncation accurately when extra text is appended
        mining_run: dict[str, Any] = {
            "species": ["Sorghum bicolor"],
            "plan": {"terms": []},
            "candidates": [],
            "usage": {},
            "ledger": [],
        }
        cand: dict[str, Any] = {
            "id": "c1",
            "accession": "PRJNA888001",
            "aliases": ["PRJNA888001"],
            "relations": [],
            "query": {"assay": "RNA-seq", "species": "Sorghum bicolor"},
            "title": "Long study",
            "species": "Sorghum bicolor",
            "status": "investigating",
            "assessment_round": 1,
            "evidence": [],
        }
        long_inspect = {
            "accession": "PRJNA888001",
            "aliases": ["PRJNA888001"],
            "relations": [],
            "title": "Long study",
            "species": "Sorghum bicolor",
            "text": "A" * 12000,
            "sources": [],
            "ledger": [],
        }
        extra_invest = {"text": "B" * 10000, "ledger": []}
        mock_cfg = {
            **config,
            "mode": "mock",
            "mock_response": {
                "decision": "match",
                "reason": "matched",
                "quotes": ["A" * 20],
            },
        }
        with (
            patch.object(mining.sources, "inspect", return_value=long_inspect),
            patch.object(mining.sources, "investigate", return_value=extra_invest),
        ):
            mining.assess(root, mining_run, cand, mock_cfg, None)
        assert cand["evidence_truncated"] is True and cand["status"] == "uncertain", cand

        # 5. campaigns._create with empty selection binds 0 SQL parameters cleanly
        with patch.object(
            workspace,
            "selection",
            return_value={"ids": [], "records": 0, "studies": 0, "scope_token": "tok"},
        ):
            created = campaigns._create(
                root,
                config,
                {"mode": "curate", "goal": "test empty selection"},
                "tester",
            )
        assert created["mode"] == "curate"

        # Speedup verification:
        # 1. intake.import_accession batches ENA sample XML fetches (SAMN1,SAMN2 in one request)
        ena_urls: list[str] = []
        ena_runs = canonical(
            [
                {
                    "run_accession": "SRR81001",
                    "experiment_accession": "SRX81001",
                    "sample_accession": "SAMN81001",
                    "study_accession": "PRJNA81000",
                    "scientific_name": "Arabidopsis thaliana",
                    "library_strategy": "ATAC-seq",
                },
                {
                    "run_accession": "SRR81002",
                    "experiment_accession": "SRX81002",
                    "sample_accession": "SAMN81002",
                    "study_accession": "PRJNA81000",
                    "scientific_name": "Arabidopsis thaliana",
                    "library_strategy": "ATAC-seq",
                },
            ]
        )
        batch_sample_xml = (
            "<SAMPLE_SET>"
            '<SAMPLE accession="SRS81001"><IDENTIFIERS><PRIMARY_ID>SRS81001</PRIMARY_ID>'
            '<EXTERNAL_ID namespace="BioSample">SAMN81001</EXTERNAL_ID></IDENTIFIERS>'
            "<SAMPLE_ATTRIBUTES><SAMPLE_ATTRIBUTE><TAG>tissue</TAG><VALUE>leaf</VALUE>"
            "</SAMPLE_ATTRIBUTE></SAMPLE_ATTRIBUTES></SAMPLE>"
            '<SAMPLE accession="SRS81002"><IDENTIFIERS><PRIMARY_ID>SRS81002</PRIMARY_ID>'
            '<EXTERNAL_ID namespace="BioSample">SAMN81002</EXTERNAL_ID></IDENTIFIERS>'
            "<SAMPLE_ATTRIBUTES><SAMPLE_ATTRIBUTE><TAG>tissue</TAG><VALUE>root</VALUE>"
            "</SAMPLE_ATTRIBUTE></SAMPLE_ATTRIBUTES></SAMPLE>"
            "</SAMPLE_SET>"
        )

        def fake_ena_batch(
            _root: Path, url: str, _cancel: object = None, **_kw: object
        ) -> dict[str, Any]:
            ena_urls.append(url)
            if "filereport" in url:
                return {"url": url, "text": ena_runs}
            if "SAMN81001,SAMN81002" in url:
                return {"url": url, "text": batch_sample_xml}
            raise ValueError("unexpected url: " + url)

        with patch.object(intake, "fetch", side_effect=fake_ena_batch):
            imported_key = intake.import_accession(root, "PRJNA81000", "tester")
        imported_study = studies.get(root / "catalog", imported_key)
        assert len(imported_study["records"]) == 2
        tissues = {
            r["name"]: next(f["value"] for f in r["fields"] if f["field"] == "tissue")
            for r in imported_study["records"]
        }
        assert tissues == {"SRR81001": "leaf", "SRR81002": "root"}, tissues
        assert any("SAMN81001,SAMN81002" in u for u in ena_urls), ena_urls
        assert not any(u.endswith("/SAMN81001") or u.endswith("/SAMN81002") for u in ena_urls)

        # 2. catalog.examples() reuses a single SQLite connection (no nested catalog.get)
        with patch.object(catalog, "get", side_effect=AssertionError("nested get")):
            assert isinstance(catalog.examples(root / "catalog", one), list)

        # 3. studies.approve() syncs projections once per record rather than once per field
        sign_ids = catalog.import_rows(
            root / "catalog",
            canonical(
                [
                    {
                        "id": "SRR82001",
                        "organism": "Arabidopsis thaliana",
                        "tissue": "leaf",
                        "assay": "RNA-seq",
                        "genotype": "Col-0",
                    }
                ]
            ),
            "sign.json",
            "synthetic",
            "id",
            "public",
            "tester",
        )
        sign_key = studies.link(
            root / "catalog", sign_ids, "PRJNA82000", "tester", accession="PRJNA82000"
        )
        studies.preparation(root / "catalog", sign_key, {"status": "COMPLETED"})
        sign_version = studies.get(root / "catalog", sign_key)["version"]
        with patch.object(catalog, "sync_projections", wraps=catalog.sync_projections) as sync_spy:
            studies.approve(root / "catalog", sign_key, sign_version, "tester")
        assert sync_spy.call_count == 1, f"expected 1 sync per record, got {sync_spy.call_count}"
    print("PASS RNA workflow: exact sample binding, constraints, checkpoints, enrichment, taxonomy")


if __name__ == "__main__":
    main()
