"""Offline provider protocol and inference acceptance."""

from __future__ import annotations

import contextlib
import os
import tempfile
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

from helpers import rejects

from genesis_curation.contracts.records import (
    canonical,
    loads,
    validate,
)
from genesis_curation.llm import providers
from genesis_curation.llm.security import check, credential, redact, schema
from genesis_curation.registry import store


def configuration(mode: str = "mock") -> dict[str, Any]:
    return {
        "id": "test",
        "mode": mode,
        "endpoint": None,
        "model": "test-model",
        "model_revision": None,
        "serving_revision": None,
        "external": False,
        "credential": None,
        "allowed_tasks": ["probe", "metadata", "diagnose", "ask"],
        "allowed_classifications": ["public", "internal", "local-only"],
        "context_chars": 100000,
        "max_tokens": 512,
        "timeout_seconds": 0.1,
        "max_retries": 1,
        "concurrency": 1,
        "format_repair": True,
        "capabilities": {"json_schema": True, "tools": False, "streaming": False},
        "mock_response": None,
    }


class FakeHandler(BaseHTTPRequestHandler):
    responses: list[tuple[int, str, float]] = []
    requests: list[dict[str, Any]] = []

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        content = self.rfile.read(int(self.headers["Content-Length"]))
        self.requests.append(loads(content.decode()))
        code, response, delay = self.responses.pop(0)
        time.sleep(delay)
        self.send_response(code)
        self.end_headers()
        try:
            self.wfile.write(response.encode())
        except BrokenPipeError, ConnectionResetError:
            pass


@contextlib.contextmanager
def server() -> Iterator[str]:
    with ThreadingHTTPServer(("127.0.0.1", 0), FakeHandler) as httpd:
        httpd.daemon_threads = True
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{httpd.server_port}/v1"
        finally:
            httpd.shutdown()
            thread.join()


def wire(content: str = '{"ok":true}', finish: str = "stop", refusal: str | None = None) -> str:
    return canonical(
        {
            "model": "test-model",
            "choices": [
                {"finish_reason": finish, "message": {"content": content, "refusal": refusal}}
            ],
            "usage": {"prompt_tokens": 2, "completion_tokens": 4, "total_tokens": 6},
        }
    )


def inference(
    directory: Path,
    config: dict[str, Any],
    *,
    data: dict[str, Any] | None = None,
    classification: str = "public",
    cancellation: threading.Event | None = None,
    cache: bool = False,
) -> dict[str, Any]:
    return providers.invoke(
        directory,
        config,
        task="probe",
        data=data or {"text": "public"},
        classification=classification,
        source_hashes=[],
        specification=schema("probe-v1"),
        mock={"ok": True},
        cancellation=cancellation,
        cache=cache,
    )


def provider_checks(directory: Path) -> None:
    store.initialize(directory)
    validate(inference(directory, configuration()), "invocation")
    rejects(lambda: inference(directory, configuration("disabled")), "disabled")
    with server() as endpoint:
        config = {**configuration("live"), "endpoint": endpoint}
        FakeHandler.requests = []
        FakeHandler.responses = [(200, wire(), 0)]
        result = inference(directory, config)
        assert result["data"]["usage"]["total_tokens"] == 6
        assert result["data"]["usage"]["cost"] is None
        # Tool and streamed response probes are independently checked, without invoking tools.
        tool_wire = canonical(
            {
                "model": "test-model",
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "tool_calls": [
                                {"function": {"name": "genesis_probe", "arguments": '{"ok":true}'}}
                            ]
                        },
                    }
                ],
            }
        )
        stream_wire = (
            "data: "
            + canonical(
                {
                    "model": "test-model",
                    "choices": [
                        {"index": 0, "delta": {"content": '{"ok":true}'}, "finish_reason": "stop"}
                    ],
                }
            )
            + "\n\ndata: [DONE]\n"
        )
        FakeHandler.responses = [(200, wire(), 0), (200, tool_wire, 0), (200, stream_wire, 0)]
        probe = providers.probe(
            directory,
            {**config, "capabilities": {"json_schema": True, "tools": True, "streaming": True}},
        )
        assert probe["tools"] == probe["streaming"] == "PASS"
        assert len(FakeHandler.responses) == 0
        reasoning_wire = loads(wire())
        reasoning_wire["choices"][0]["message"]["reasoning_content"] = (
            "private-unrequested-reasoning"
        )
        FakeHandler.responses = [(200, canonical(reasoning_wire), 0)]
        assert "private-unrequested-reasoning" not in canonical(inference(directory, config))
        for code in (429, 500):
            FakeHandler.responses = [(code, "{}", 0), (200, wire(), 0)]
            assert inference(directory, config)["data"]["retry_count"] == 1
        FakeHandler.responses = [(200, wire(), 0.3), (200, wire(), 0)]
        assert inference(directory, config)["data"]["retry_count"] == 1
        FakeHandler.responses = [(200, wire("bad json"), 0), (200, wire(), 0)]
        assert inference(directory, config)["data"]["retry_count"] == 1
        repaired_messages = FakeHandler.requests[-1]["messages"]
        assert [m["role"] for m in repaired_messages] == ["system", "user", "assistant", "user"]
        assert repaired_messages[2] == {"role": "assistant", "content": "bad json"}
        # Empty content has no original answer to repair and must not trigger a retry.
        FakeHandler.responses = [(200, wire(""), 0), (200, wire(), 0)]
        rejects(lambda: inference(directory, config), "Invalid")
        assert len(FakeHandler.responses) == 1
        # Dated snapshot model IDs are accepted for unpinned aliases, including during repair.
        for snap in ("test-model-20250929", "test-model-2025-04-14"):
            FakeHandler.responses = [(200, wire().replace("test-model", snap), 0)]
            assert inference(directory, config)["data"]["response"] == {"ok": True}
        FakeHandler.responses = [
            (200, wire("bad json").replace("test-model", "test-model-20250929"), 0),
            (200, wire().replace("test-model", "test-model-20250929"), 0),
        ]
        assert inference(directory, config)["data"]["retry_count"] == 1
        # A pinned snapshot model ID still requires an exact match.
        pinned = {**config, "model": "test-model-20250929"}
        FakeHandler.responses = [(200, wire().replace("test-model", "test-model-20251001"), 0)]
        rejects(lambda: inference(directory, pinned), "Invalid")
        for raw in (
            wire(finish="length"),
            wire(refusal="No"),
            wire('{"ok":1}'),
            wire().replace("test-model", "wrong-model"),
            wire().replace("test-model", "test-model-mini"),
            wire().replace("test-model", "test-model-2"),
            '{"model":"test-model","choices":[1]}',
            '{"model":"test-model","choices":[{"finish_reason":"stop","message":[]}]}',
            wire().replace(
                '"usage":{"completion_tokens":4,"prompt_tokens":2,"total_tokens":6}',
                '"usage":"bad"',
            ),
            "{}",
            "<html>bad gateway</html>",
            '{"model":"test-model"',
            "[]",
            "null",
        ):
            FakeHandler.responses = [(200, raw, 0)] * 2
            rejects(lambda: inference(directory, config), "Invalid")
        FakeHandler.responses = [(400, '{"error":"unsupported schema"}', 0)]
        rejects(lambda: inference(directory, config), "HTTP 400")
        assert len(FakeHandler.responses) == 0
        token = "synthetic-secret-value-12345"
        with patch.dict(os.environ, GENESIS_TEST_TOKEN=token):
            keyed = {**config, "credential": {"env": "GENESIS_TEST_TOKEN", "file": None}}
            FakeHandler.responses = [(200, wire(), 0)]
            result = inference(
                directory, keyed, data={"password": token, "text": "Authorization: Bearer " + token}
            )
            assert token not in canonical(FakeHandler.requests[-1]) + canonical(result)
        external = {
            **config,
            "external": True,
            "endpoint": "https://example.invalid/v1",
            "allowed_classifications": ["public"],
        }
        before = len(FakeHandler.requests)
        rejects(lambda: inference(directory, external, classification="local-only"))
        assert len(FakeHandler.requests) == before
        event = threading.Event()
        event.set()
        rejects(lambda: inference(directory, config, cancellation=event), "CANCELLED")
        rejects(lambda: inference(directory, {**config, "context_chars": 256}), "context")
        with providers.admission(directory, config):
            rejects(lambda: inference(directory, config), "concurrency")
        FakeHandler.responses = [(200, wire(), 0)]
        first = inference(directory, config, cache=True)
        assert inference(directory, config, cache=True) == first
        changed = {**config, "model_revision": "new-version"}
        FakeHandler.responses = [(200, wire(), 0)]
        assert inference(directory, changed, cache=True)["version"] != first["version"]
    rejects(
        lambda: check({"x": True}, {"type": "object", "properties": {"x": {"type": "integer"}}})
    )
    rejects(lambda: check({}, {"$ref": "https://example.invalid/schema"}))
    secret_file = directory / "secret"
    secret_file.write_text("test")
    secret_file.chmod(0o644)
    rejects(lambda: credential({"file": str(secret_file)}), "0600")
    secret_file.chmod(0o600)
    assert credential({"file": str(secret_file)}) == "test"
    assert "abc-secret" not in redact("password=abc-secret")
    assert "abc-secret" not in redact('{"api_key":"abc-secret"}')
    print("PASS provider fake HTTP, budgets, retries, refusal, redaction, cache, cancellation")


def supported_models(directory: Path) -> None:
    """Live inference runs only on Claude Sonnet 5.5 or Opus 5.5 through a hosted API."""
    opus = {
        **configuration("live"),
        "id": "opus",
        "endpoint": "https://api.anthropic.com/v1",
        "model": "claude-opus-5-5",
        "protocol": "anthropic-messages",
        "external": True,
        "allowed_classifications": ["public"],
    }
    refused = {
        "weaker hosted model": {**opus, "model": "gemini-3.5-flash-lite"},
        "older Claude model": {**opus, "model": "claude-sonnet-4-5"},
        "Claude Haiku": {**opus, "model": "claude-haiku-5-5"},
        "locally hosted model": {
            **opus,
            "endpoint": "http://127.0.0.1:19091/v1",
            "model": "gemma-4-12b",
            "external": False,
            "protocol": "openai-chat",
        },
        "local endpoint posing as Opus": {
            **opus,
            "endpoint": "http://127.0.0.1:19091/v1",
            "external": False,
        },
    }
    path = directory / "providers.json"

    def write(*items: dict[str, Any]) -> None:
        path.write_text(canonical({"schema_version": 1, "providers": list(items)}))

    for name, item in refused.items():
        write(item)
        rejects(lambda: providers.configurations(path), "performance reasons")
        print("PASS refuses", name)
    snapshot = {**opus, "id": "snapshot", "model": "claude-opus-5-5-20261101"}
    sonnet = {**opus, "id": "sonnet", "model": "claude-sonnet-5-5"}
    chat = {
        **opus,
        "id": "chat",
        "protocol": "openai-chat",
        "endpoint": "https://gateway.example/v1",
    }
    responses = {**chat, "id": "responses", "protocol": "openai-responses"}
    disabled = {**configuration("disabled"), "id": "off"}
    write(opus, snapshot, sonnet, chat, responses, configuration(), disabled)
    assert [c["id"] for c in providers.configurations(path)] == [
        "opus",
        "snapshot",
        "sonnet",
        "chat",
        "responses",
        "test",
        "off",
    ]
    assert providers.DEFAULT_MODEL == "claude-sonnet-5-5"
    print("PASS accepts Sonnet 5.5 (default) and Opus 5.5 over both APIs, a snapshot, mock")


def main() -> None:
    with tempfile.TemporaryDirectory() as folder:
        provider_checks(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        supported_models(Path(folder))


if __name__ == "__main__":
    main()
