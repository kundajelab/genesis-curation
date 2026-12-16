"""LLM evaluation harness: gold cases and splits, quote checks, metrics and history, run
offline with a mock provider and a fake archive."""

from __future__ import annotations

import argparse
import json
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from unittest import mock

from verify_ai import configuration

from genesis_curation.llm import evaluation, providers, spending, wire
from genesis_curation.registry import store
from genesis_curation.sheets import adjudicate
from genesis_curation.sheets.archives import Sample
from genesis_curation.sheets.species import load

QC = "run\tsample_id\tstrandedness\tin_sheet\treason_left_out\tgenotype_class\n"


def write_gold(root: Path) -> None:
    folder = root / "Arabidopsis_thaliana"
    folder.mkdir(parents=True)
    (folder / "rna-seq-curated.runs-qc.tsv").write_text(
        QC
        + "SRR1\tPRJNA100_leaf_S1_SRR1\tunstranded\tyes\t\treference\n"
        + "SRR2\tPRJNA100_leaf_S2_SRR2\tunstranded\tno\t"
        + "tissue: cell culture (protoplasts)\tmutant / transgenic\n"
        + "SRR3\tPRJNA100_leaf_S3_SRR3\tunstranded\tno\ttoo few reads on genes\treference\n"
        + "SRR4\tPRJNA200_root_S4_SRR4\tunstranded\tno\t"
        + "not standard RNA-seq (single-cell)\treference\n"
    )
    (folder / "atac-seq-curated.runs-qc.tsv").write_text(
        "run\tstudy\tin_sheet\treason_left_out\nSRR9\tPRJNA300\tyes\t\n"
    )


def check_cases(gold: Path) -> None:
    cases = evaluation.adjudicate_cases(gold, "Arabidopsis_thaliana", "rna-seq")
    by_run = {c["run"]: c for c in cases}
    # read-level reasons are not metadata decisions
    assert set(by_run) == {"SRR1", "SRR2", "SRR4"}, by_run
    assert by_run["SRR1"]["expected"] == "keep" and by_run["SRR1"]["genotype_class"] == "reference"
    assert by_run["SRR2"]["expected"] == "leave" and by_run["SRR2"]["reason_class"] == "tissue"
    assert by_run["SRR4"]["reason_class"] == "assay"
    triage = {
        (c["study"], c["assay"]): c["expected"]
        for c in evaluation.triage_cases(gold, "Arabidopsis_thaliana")
    }
    assert triage[("PRJNA100", "RNA-seq")] == "match"
    assert triage[("PRJNA200", "RNA-seq")] == "exclude"  # all runs another assay
    assert triage[("PRJNA300", "ATAC-seq")] == "match"
    assert triage[("PRJNA300", "RNA-seq")] == "exclude"  # kept for ATAC, never an RNA study
    assert triage[("PRJNA100", "ATAC-seq")] == "exclude"
    assert {evaluation.split_of(s) for s in ("PRJNA100", "PRJNA100")} == {
        evaluation.split_of("PRJNA100")
    }
    both = evaluation.sample(cases * 1, "dev", 10, 10, 1) + evaluation.sample(
        cases, "test", 10, 10, 1
    )
    assert sorted(c["run"] for c in both) == ["SRR1", "SRR2", "SRR4"]


def check_verified(root: Path) -> None:
    table = root / "verified.tsv"
    table.write_text(
        "species\tworkflow\tstudy\trun\tdecision\treason_class\tgenotype_class\tnote\n"
        "Arabidopsis_thaliana\trna-seq\tPRJNA1\tSRR1\tkeep\t\treference\t\n"
        "Arabidopsis_thaliana\trna-seq\tPRJNA1\tSRR2\tleave\ttissue\t"
        "mutant / transgenic\tprotoplasts\n"
        "Sorghum_bicolor\trna-seq\tPRJNA2\tSRR3\tkeep\t\treference\t\n"
    )
    cases = evaluation.verified_cases(table, "Arabidopsis_thaliana", "rna-seq")
    assert [(c["run"], c["expected"], c["reason_class"], c["genotype_class"]) for c in cases] == [
        ("SRR1", "keep", "", "reference"),
        ("SRR2", "leave", "tissue", "mutant / transgenic"),
    ]
    assert cases[1]["gold_reason"] == "protoplasts"
    assert cases[0]["split"] == evaluation.split_of("PRJNA1")


def check_quotes() -> None:
    keep = {
        "run": "R",
        "decision": "keep",
        "reason_class": "",
        "genotype_class": "reference",
        "reason": "WT",
        "quotes": ["Col-0"],
    }
    ok = adjudicate.verified(keep, ["ecotype Col-0 leaf"])
    assert ok["decision"] == "keep" and ok["genotype_class"] == "reference"
    bad = adjudicate.verified(keep, ["ecotype Ler"])
    assert bad["decision"] == "uncertain" and bad["genotype_class"] == "uncertain"
    empty = adjudicate.verified({**keep, "quotes": []}, ["x"])
    assert empty["decision"] == "uncertain" and empty["genotype_class"] == "uncertain"
    # Even when decision is uncertain, an unquoted specific genotype_class is downgraded.
    uncertain_with_geno = {
        **keep,
        "decision": "uncertain",
        "genotype_class": "mutant / transgenic",
        "quotes": [],
    }
    assert adjudicate.verified(uncertain_with_geno, ["x"])["genotype_class"] == "uncertain"
    # Models quoting 'field: value' from the JSON run object pass; mismatched pairs still fail.
    ev = adjudicate.evidence_texts(
        {"library_strategy": "RNA-Seq", "attribute: cultivar": "NIP"}, "study"
    )
    kv_ok = adjudicate.verified(
        {
            **keep,
            "quotes": ["library_strategy: RNA-Seq", "attribute: cultivar: NIP", "cultivar: NIP"],
        },
        ev,
    )
    assert kv_ok["decision"] == "keep" and kv_ok["genotype_class"] == "reference"
    kv_bad = adjudicate.verified({**keep, "quotes": ["cultivar: Col-0"]}, ev)
    assert kv_bad["decision"] == "uncertain" and kv_bad["genotype_class"] == "uncertain"


def check_adjudicate_run(gold: Path, root: Path) -> None:
    runs = {
        "SRR1": {
            "run_accession": "SRR1",
            "sample_accession": "SAMN1",
            "sample_title": "Col-0 leaf rep1",
            "study_title": "Leaf study",
        },
        "SRR2": {
            "run_accession": "SRR2",
            "sample_accession": "SAMN2",
            "sample_title": "abc1 mutant leaf protoplasts",
            "study_title": "Leaf study",
        },
    }
    answer = {
        "decisions": [
            {
                "run": "SRR1",
                "decision": "keep",
                "reason_class": "",
                "genotype_class": "reference",
                "tissue": "leaf",
                "treatment": "control / untreated",
                "treatment_detail": "",
                "treatment_canonical": "control",
                "treatment_dose": "",
                "treatment_timepoint": "",
                "peak_effect": False,
                "reason": "wild type",
                "quotes": ["Col-0 leaf"],
            },
            {
                "run": "SRR2",
                "decision": "leave",
                "reason_class": "tissue",
                "genotype_class": "mutant / transgenic",
                "tissue": "cell culture",
                "treatment": "not stated",
                "treatment_detail": "",
                "treatment_canonical": "not stated",
                "treatment_dose": "",
                "treatment_timepoint": "",
                "peak_effect": False,
                "reason": "mutant protoplasts",
                "quotes": ["abc1 mutant leaf protoplasts"],
            },
        ]
    }
    config = {
        **configuration(),
        "mock_response": answer,
        "pricing": {"input_per_million": 4, "output_per_million": 20},
    }

    def fake_runs(
        self: object, accessions: Iterable[str], fields: object = None
    ) -> list[dict[str, str]]:
        return [runs[a] for a in accessions if a in runs]

    def fake_samples(self: object, accessions: Iterable[str]) -> dict[str, Sample]:
        return {a: Sample(a, attributes={"ecotype": "Col-0"}) for a in accessions}

    cases = [
        c
        for c in evaluation.adjudicate_cases(gold, "Arabidopsis_thaliana", "rna-seq")
        if c["run"] in runs
    ]
    state = root / "state"
    store.initialize(state / "catalog")
    with (
        mock.patch.object(evaluation.Archive, "runs", fake_runs),
        mock.patch.object(evaluation.Archive, "samples", fake_samples),
        mock.patch("genesis_curation.web.mining_sources.inspect", side_effect=ValueError("off")),
        mock.patch("genesis_curation.web.paper_glossary.fetch_paper", return_value=None),
    ):
        results = evaluation.run_adjudicate(state, config, cases, root / "cache")
    metrics = evaluation.adjudicate_metrics(results)
    assert (
        metrics["agreement"] == 1.0
        and metrics["genotype_agreement"] == 1.0
        and metrics["uncertain"] == 0.0
    ), metrics
    scored = evaluation.adjudicate_metrics(
        [
            {"decision": "keep", "expected": "keep", "reason_class": "", **g}
            for g in (
                {"genotype_class": "reference", "predicted_genotype": "reference"},
                {"genotype_class": "mutant / transgenic", "predicted_genotype": "uncertain"},
                {
                    "genotype_class": "uncertain (title suggests mutant)",
                    "predicted_genotype": "reference",
                },
            )
        ]
    )
    assert scored["genotype_agreement"] == 1.0 and scored["genotype_coverage"] == 0.5, scored
    # a decision for a run the model was not asked about is ignored; a missing one is uncertain
    decisions, _ = adjudicate.adjudicate_study(
        state / "catalog",
        {**config, "mock_response": {"decisions": answer["decisions"][:1]}},
        load("Arabidopsis_thaliana"),
        "rna-seq",
        {"accession": "PRJNA100", "title": "Leaf study", "text": ""},
        [(runs["SRR1"], None), (runs["SRR2"], None)],
    )
    assert [d["decision"] for d in decisions] == ["keep", "uncertain"], decisions


def check_report(gold: Path, root: Path) -> None:
    providers = root / "runtime" / "config"
    providers.mkdir(parents=True)
    (providers / "providers.json").write_text(
        json.dumps(
            {"schema_version": 1, "providers": [configuration()], "default_provider": "test"}
        )
    )
    store.initialize(root / "runtime" / "state" / "catalog")
    args = argparse.Namespace(
        task="adjudicate",
        root=root / "runtime",
        provider=None,
        gold=gold,
        verified=None,
        species=["Arabidopsis_thaliana"],
        workflow="rna-seq",
        split=evaluation.split_of("PRJNA100"),
        studies=5,
        per_study=5,
        seed=1,
        max_output=None,
        cache=root / "cache",
        out=root / "out",
        history=root / "LLM-HISTORY.md",
        label="offline",
        dry_run=False,
    )
    fake = [
        {"run_accession": r, "sample_accession": "S" + r, "sample_title": "t"}
        for r in ("SRR1", "SRR2", "SRR4")
    ]
    with (
        mock.patch.object(evaluation.Archive, "runs", lambda self, a, f=None: fake),
        mock.patch.object(evaluation.Archive, "samples", lambda self, a: {}),
        mock.patch("genesis_curation.web.mining_sources.inspect", side_effect=ValueError("off")),
        mock.patch("genesis_curation.web.paper_glossary.fetch_paper", return_value=None),
    ):
        report, status = evaluation.evaluate(args)
    assert status == 0 and report["provider_mode"] == "mock"
    assert report["metrics"]["uncertain"] == 1.0  # the default mock answers uncertain
    history = (root / "LLM-HISTORY.md").read_text()
    assert "| adjudicate |" in history and "offline" in history
    assert len((root / "out" / "cases.jsonl").read_text().splitlines()) == report["cases"]


def check_build_step(root: Path) -> None:
    from dataclasses import dataclass

    @dataclass
    class Item:
        run: dict[str, str]
        reason: str = ""
        adjudication: tuple[str, str] | None = None

    def run(accession: str, title: str) -> dict[str, str]:
        return {
            "run_accession": accession,
            "sample_accession": "S" + accession,
            "study_accession": "PRJNA9",
            "study_title": "Study",
            "sample_title": title,
        }

    items = [
        Item(run("SRR1", "Col-0 control")),
        Item(run("SRR2", "abc1 mutant protoplasts")),
        Item(run("SRR3", "Col-0 untreated"), "sample title suggests a mutant or treatment: x"),
        Item(run("SRR4", "Ler-0"), "tissue: cell culture"),
        Item(run("SRR5", "Col-0 drought"), "sample title suggests a mutant or treatment: y"),
    ]
    answer = {
        "decisions": [
            {
                "run": "SRR1",
                "decision": "keep",
                "reason_class": "",
                "genotype_class": "reference",
                "tissue": "leaf",
                "treatment": "control / untreated",
                "treatment_detail": "",
                "treatment_canonical": "control",
                "treatment_dose": "",
                "treatment_timepoint": "",
                "peak_effect": False,
                "reason": "wt",
                "quotes": ["Col-0 control"],
            },
            {
                "run": "SRR2",
                "decision": "leave",
                "reason_class": "tissue",
                "genotype_class": "mutant / transgenic",
                "tissue": "cell culture",
                "treatment": "not stated",
                "treatment_detail": "",
                "treatment_canonical": "not stated",
                "treatment_dose": "",
                "treatment_timepoint": "",
                "peak_effect": False,
                "reason": "protoplasts",
                "quotes": ["abc1 mutant protoplasts"],
            },
            {
                "run": "SRR3",
                "decision": "keep",
                "reason_class": "",
                "genotype_class": "reference",
                "tissue": "leaf",
                "treatment": "control / untreated",
                "treatment_detail": "",
                "treatment_canonical": "control",
                "treatment_dose": "",
                "treatment_timepoint": "",
                "peak_effect": False,
                "reason": "control",
                "quotes": ["Col-0 untreated"],
            },
            {
                "run": "SRR5",
                "decision": "uncertain",
                "reason_class": "",
                "genotype_class": "uncertain",
                "tissue": "uncertain",
                "treatment": "uncertain",
                "treatment_detail": "",
                "treatment_canonical": "uncertain",
                "treatment_dose": "",
                "treatment_timepoint": "",
                "peak_effect": False,
                "reason": "unclear",
                "quotes": [],
            },
        ]
    }
    runtime = root / "review"
    (runtime / "config").mkdir(parents=True)
    config = {**configuration(), "mock_response": answer}
    (runtime / "config" / "providers.json").write_text(
        json.dumps({"schema_version": 1, "providers": [config], "default_provider": "test"})
    )
    store.initialize(runtime / "state" / "catalog")

    class Archive:
        def samples(self, accessions: Iterable[str]) -> dict[str, Sample]:
            return {a: Sample(a) for a in accessions}

    with (
        mock.patch("genesis_curation.web.mining_sources.inspect", side_effect=ValueError("off")),
        mock.patch("genesis_curation.web.paper_glossary.fetch_paper", return_value=None),
    ):
        stats = adjudicate.apply(
            items,
            load("Arabidopsis_thaliana"),
            "rna-seq",
            Archive(),
            adjudicate.Settings(runtime),
            log=lambda _: None,
        )
    reasons = {i.run["run_accession"]: i.reason for i in items}
    assert reasons["SRR1"] == "" and reasons["SRR3"] == "", reasons  # kept; title rule undone
    assert reasons["SRR2"] == "metadata review: tissue"
    assert reasons["SRR4"] == "tissue: cell culture" and items[3].adjudication is None  # not sent
    assert reasons["SRR5"].startswith("sample title")  # uncertain keeps the rule's decision
    assert stats["runs"] == 4 and stats["outcomes"]["leave->keep"] == 1, stats
    try:
        adjudicate.apply(
            items,
            load("Arabidopsis_thaliana"),
            "rna-seq",
            Archive(),
            adjudicate.Settings(runtime, limit=2),
            log=lambda _: None,
        )
    except ValueError as error:
        assert "over --adjudicate-limit" in str(error)
    else:
        raise AssertionError("the run limit was not enforced")


def check_fit() -> None:
    spec = {
        "type": "object",
        "$defs": {"quote": {"type": "string", "maxLength": 3}},
        "properties": {
            "reason": {"type": "string", "maxLength": 5},
            "quotes": {"type": "array", "maxItems": 2, "items": {"$ref": "#/$defs/quote"}},
            "n": {"type": "integer"},
        },
    }
    value = {"reason": "abcdefgh", "quotes": ["wxyz", "ab", "zz"], "n": 4}
    assert providers.fit(value, spec) == {"reason": "abcde", "quotes": ["wxy", "ab"], "n": 4}


def check_wire_usage() -> None:
    def anthropic(usage: dict[str, object]) -> dict[str, object]:
        raw = json.dumps(
            {
                "model": "claude-test",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": '{"ok":true}'}],
                "usage": usage,
            }
        )
        return json.loads(wire.response("anthropic-messages", raw))["usage"]

    assert anthropic(
        {
            "input_tokens": 100,
            "cache_creation_input_tokens": 400,
            "cache_read_input_tokens": 1500,
            "output_tokens": 50,
        }
    ) == {
        "prompt_tokens": 2000,
        "completion_tokens": 50,
        "total_tokens": 2050,
        "cache_creation_input_tokens": 400,
        "cache_read_input_tokens": 1500,
    }
    assert anthropic({"input_tokens": 0, "cache_read_input_tokens": 1200, "output_tokens": 30}) == {
        "prompt_tokens": 1200,
        "completion_tokens": 30,
        "total_tokens": 1230,
        "cache_read_input_tokens": 1200,
    }
    assert anthropic({"input_tokens": 100, "output_tokens": 50}) == {
        "prompt_tokens": 100,
        "completion_tokens": 50,
        "total_tokens": 150,
    }
    assert anthropic(
        {
            "input_tokens": 100,
            "cache_creation_input_tokens": -5,
            "cache_read_input_tokens": True,
            "output_tokens": 50,
        }
    ) == {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}
    openai_raw = json.dumps(
        {
            "model": "gpt-test",
            "status": "completed",
            "output": [
                {"type": "message", "content": [{"type": "output_text", "text": '{"ok":true}'}]}
            ],
            "usage": {
                "input_tokens": 1000,
                "input_tokens_details": {"cached_tokens": 600},
                "output_tokens": 50,
            },
        }
    )
    assert json.loads(wire.response("openai-responses", openai_raw))["usage"] == {
        "prompt_tokens": 1000,
        "completion_tokens": 50,
        "total_tokens": 1050,
    }


def check_settle(root: Path) -> None:
    prices = {"input_per_million": 4, "output_per_million": 20}
    assert spending.reported_cost({"input_tokens": 1000, "output_tokens": 100}, prices) == 0.006
    assert spending.reported_cost({"prompt_tokens": 1000, "completion_tokens": 0}, prices) == 0.004
    assert spending.reported_cost({}, prices) is None
    assert spending.reported_cost({"input_tokens": True, "output_tokens": 100}, prices) is None
    assert spending.reported_cost({"input_tokens": 1000, "output_tokens": False}, prices) is None
    assert spending.reported_cost({"input_tokens": -1, "output_tokens": 100}, prices) is None
    assert (
        spending.reported_cost(
            {"input_tokens": 1000, "cache_read_input_tokens": True, "output_tokens": 100}, prices
        )
        == 0.006
    )
    assert (
        spending.reported_cost(
            {"input_tokens": 1000, "cache_read_input_tokens": -500, "output_tokens": 100}, prices
        )
        == 0.006
    )

    # Cache writes cost 1.25x the input price; reads cost the input price unless configured.
    def cost(usage: dict[str, Any], rates: dict[str, Any]) -> float:
        value = spending.reported_cost(usage, rates)
        assert value is not None
        return value

    cached = {
        "input_tokens": 100,
        "cache_creation_input_tokens": 400,
        "cache_read_input_tokens": 1500,
        "output_tokens": 50,
    }
    expected = (100 * 4 + 400 * 4 * 1.25 + 1500 * 4 + 50 * 20) / 1_000_000
    assert abs(cost(cached, prices) - expected) < 1e-12
    discounted = {**prices, "cache_read_per_million": 0.2}
    expected = (100 * 4 + 400 * 4 * 1.25 + 1500 * 0.2 + 50 * 20) / 1_000_000
    assert abs(cost(cached, discounted) - expected) < 1e-12
    normalized = {
        "prompt_tokens": 2000,
        "completion_tokens": 50,
        "cache_creation_input_tokens": 400,
        "cache_read_input_tokens": 1500,
    }
    assert abs(cost(normalized, discounted) - expected) < 1e-12
    directory = root / "ledger" / "catalog"
    directory.mkdir(parents=True)
    policy = directory.parent / "spending.json"
    policy.write_text(json.dumps({"limit_usd": 5, "reserved_usd": 0, "reservations": []}))
    config = {"id": "c", "model": "m", "external": True, "mode": "live", "pricing": prices}
    payload = {"model": "m", "messages": [], "max_tokens": 10000}
    spending.reserve(directory, config, payload)
    reserved = json.loads(policy.read_text())["reserved_usd"]
    assert reserved > 0.2
    usage = {"input_tokens": 1000, "cache_read_input_tokens": 500, "output_tokens": 100}
    spending.settle(directory, config, payload, usage)
    value = json.loads(policy.read_text())
    assert abs(value["reserved_usd"] - 0.008) < 1e-9, value
    assert value["reservations"][0]["settled_usd"] == 0.008
    spending.settle(directory, config, payload, usage)  # already settled: no change
    assert json.loads(policy.read_text())["reserved_usd"] == value["reserved_usd"]
    # Normalized Anthropic wire usage keeps the cache counts, so the write premium is billed.
    cached_payload = {
        "model": "m",
        "messages": [{"role": "user", "content": "x"}],
        "max_tokens": 100,
    }
    spending.reserve(directory, config, cached_payload)
    normalized = json.loads(
        wire.response(
            "anthropic-messages",
            json.dumps(
                {
                    "model": "m",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "{}"}],
                    "usage": {
                        "input_tokens": 1000,
                        "cache_creation_input_tokens": 500,
                        "cache_read_input_tokens": 1500,
                        "output_tokens": 100,
                    },
                }
            ),
        )
    )
    spending.settle(directory, config, cached_payload, normalized["usage"])
    value = json.loads(policy.read_text())
    assert abs(value["reservations"][1]["settled_usd"] - 0.0145) < 1e-9, value
    assert abs(value["reserved_usd"] - 0.0225) < 1e-9, value
    # Equal cost (e.g. zero pricing) still records settled_usd.
    free_config = {**config, "pricing": {"input_per_million": 0, "output_per_million": 0}}
    free_payload = {
        "model": "m",
        "messages": [{"role": "user", "content": "free"}],
        "max_tokens": 10,
    }
    spending.reserve(directory, free_config, free_payload)
    spending.settle(
        directory, free_config, free_payload, {"prompt_tokens": 10, "completion_tokens": 5}
    )
    value = json.loads(policy.read_text())
    assert value["reservations"][2]["settled_usd"] == 0.0, value
    # Reported cost above reservation still settles and raises reserved_usd.
    small_payload = {"model": "m", "messages": [{"role": "user", "content": "s"}], "max_tokens": 10}
    spending.reserve(directory, config, small_payload)
    spending.settle(
        directory, config, small_payload, {"prompt_tokens": 100_000, "completion_tokens": 10_000}
    )
    value = json.loads(policy.read_text())
    assert abs(value["reservations"][3]["settled_usd"] - 0.6) < 1e-9, value
    assert abs(value["reserved_usd"] - 0.6225) < 1e-9, value


def check_prompt_caching(root: Path) -> None:
    payload = {
        "model": "claude-opus-5-5",
        "max_tokens": 200,
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": providers.user_content('{"runs":{}}', '{"study":{}}')},
        ],
    }
    _, _, anth = wire.request({"protocol": "anthropic-messages"}, payload, "k")
    assert anth["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert anth["messages"][0]["content"] == [
        {"type": "text", "text": '{"study":{}}', "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": '{"runs":{}}'},
    ]
    for proto in ("openai-chat", "openai-responses"):
        _, _, body = wire.request({"protocol": proto}, payload, "k")
        key = "messages" if proto == "openai-chat" else "input"
        user = next(m for m in body[key] if m["role"] == "user")
        assert user["content"] == '{"study":{}}\n{"runs":{}}', (proto, user)
        assert "cache_control" not in json.dumps(body)

    # Changing cached_prefix produces a distinct inference-cache key.
    cat = root / "cache-prefix" / "catalog"
    store.initialize(cat)
    cfg = {**configuration(), "mock_response": {"ok": True}}
    spec = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
    inv1 = providers.invoke(
        cat,
        cfg,
        task="metadata",
        data={"runs": {}},
        classification="public",
        source_hashes=["0" * 64],
        specification=spec,
        cache=True,
        cached_prefix={"study": "A"},
    )
    inv2 = providers.invoke(
        cat,
        cfg,
        task="metadata",
        data={"runs": {}},
        classification="public",
        source_hashes=["0" * 64],
        specification=spec,
        cache=True,
        cached_prefix={"study": "B"},
    )
    assert inv1["data"]["request_hash"] != inv2["data"]["request_hash"]

    # Multi-batch adjudication (>25 runs) reuses identical system instruction and study prefix.
    seen: list[tuple[str, object, object]] = []

    def spy_invoke(*args: object, **kwargs: object) -> dict[str, object]:
        data = kwargs["data"]
        assert isinstance(data, dict)
        seen.append((str(kwargs.get("instruction", "")), kwargs.get("cached_prefix"), data["runs"]))
        runs = data["runs"]
        assert isinstance(runs, dict)
        return {
            "data": {
                "response": {
                    "decisions": [
                        {
                            "run": r,
                            "decision": "keep",
                            "reason_class": "",
                            "genotype_class": "reference",
                            "reason": "wt",
                            "quotes": ["Col-0 leaf"],
                        }
                        for r in runs
                    ]
                },
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }
        }

    pairs = [
        (
            {
                "run_accession": f"SRR{i}",
                "sample_accession": f"SAMN{i}",
                "sample_title": "Col-0 leaf",
                "study_title": "Big study",
            },
            Sample(f"SAMN{i}"),
        )
        for i in range(adjudicate.BATCH + 1)
    ]
    with mock.patch.object(providers, "invoke", side_effect=spy_invoke):
        decisions, _, _ = adjudicate.adjudicate_with_escalation(
            root / "cache-prefix",
            cfg,
            load("Arabidopsis_thaliana"),
            "rna-seq",
            {"accession": "PRJNA1", "title": "Big study", "text": "Shared study description"},
            pairs,
            papers=False,
        )
    assert len(decisions) == adjudicate.BATCH + 1 and len(seen) == 2
    assert seen[0][0] == seen[1][0] and "Arabidopsis thaliana" in seen[0][0]
    assert (
        seen[0][1]
        == seen[1][1]
        == {
            "study": {
                "accession": "PRJNA1",
                "title": "Big study",
                "text": "Shared study description",
            }
        }
    )
    assert seen[0][2] != seen[1][2]


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        gold = root / "gold"
        write_gold(gold)
        check_cases(gold)
        check_quotes()
        check_verified(root)
        check_adjudicate_run(gold, root)
        check_report(gold, root)
        check_wire_usage()
        check_settle(root)
        check_fit()
        check_build_step(root)
        check_prompt_caching(root)
    print("llm eval: ok")


if __name__ == "__main__":
    main()
