"""Native provider protocols normalized to the existing bounded inference contract."""

from __future__ import annotations

from typing import Any

from ..contracts.records import canonical, loads


def _flatten_content(content: object) -> object:
    if isinstance(content, list):
        return "\n".join(
            block["text"]
            for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        )
    return content


def request(
    config: dict[str, Any], payload: dict[str, Any], secret: str
) -> tuple[str, dict[str, str], dict[str, Any]]:
    protocol = config.get("protocol", "openai-chat")
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["Authorization"] = "Bearer " + secret
    if protocol == "openai-chat":
        if any(isinstance(m.get("content"), list) for m in payload["messages"]):
            payload = {
                **payload,
                "messages": [
                    {**m, "content": _flatten_content(m["content"])} for m in payload["messages"]
                ],
            }
        return "/chat/completions", headers, payload
    if payload.get("stream") or payload.get("tools"):
        raise ValueError(
            "Native provider tool/stream probes are not supported; disable those capabilities"
        )
    messages = payload["messages"]
    system = "\n".join(m["content"] for m in messages if m["role"] == "system")
    content = [m for m in messages if m["role"] != "system"]
    format_spec = payload.get("response_format", {}).get("json_schema")
    if protocol == "openai-responses":
        body = {
            "model": payload["model"],
            "instructions": system,
            "input": [{**m, "content": _flatten_content(m["content"])} for m in content],
            "max_output_tokens": payload["max_tokens"],
            "store": False,
        }
        if format_spec:
            body["text"] = {"format": {"type": "json_schema", **format_spec}}
        return "/responses", headers, body
    if protocol == "anthropic-messages":
        headers.pop("Authorization", None)
        headers.update({"x-api-key": secret, "anthropic-version": "2023-06-01"})
        # The system prompt is the same for every call of a task, so mark it for prompt
        # caching; a prefix shorter than the model's minimum is simply not cached.
        body = {
            "model": payload["model"],
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": content,
            "max_tokens": payload["max_tokens"],
        }
        output: dict[str, Any] = {}
        if format_spec:
            # Provider grammar supports a subset; original constraints are checked locally.
            output["format"] = {"type": "json_schema", "schema": grammar(format_spec["schema"])}
        if config.get("effort"):
            output["effort"] = config["effort"]
        if output:
            body["output_config"] = output
        return "/messages", headers, body
    raise ValueError("Unknown provider protocol")


def grammar(value: object) -> object:
    if isinstance(value, dict):
        return {
            k: {name: grammar(spec) for name, spec in v.items()}
            if k in {"properties", "$defs", "definitions"} and isinstance(v, dict)
            else grammar(v)
            for k, v in value.items()
            if k
            not in {
                "minimum",
                "maximum",
                "minLength",
                "maxLength",
                "pattern",
                "format",
                "minItems",
                "maxItems",
                "uniqueItems",
            }
        }
    if isinstance(value, list):
        return [grammar(v) for v in value]
    return value


def response(protocol: str, raw: str) -> str:
    if protocol == "openai-chat":
        return raw
    value = loads(raw)
    usage = value.get("usage") or {}
    refusal = None
    if protocol == "openai-responses":
        blocks = [
            b
            for item in value.get("output", [])
            if item.get("type") == "message"
            for b in item.get("content", [])
        ]
        texts = [b.get("text", "") for b in blocks if b.get("type") == "output_text"]
        refusal = next(
            (b.get("refusal", "Refused") for b in blocks if b.get("type") == "refusal"), None
        )
        stopped = value.get("status") == "completed"
        limited = (value.get("incomplete_details") or {}).get("reason") == "max_output_tokens"
    else:
        texts = [b.get("text", "") for b in value.get("content", []) if b.get("type") == "text"]
        stopped = value.get("stop_reason") == "end_turn"
        limited = value.get("stop_reason") == "max_tokens"
        if value.get("stop_reason") == "refusal":
            refusal = "Refused"
    incoming, outgoing = usage.get("input_tokens"), usage.get("output_tokens")
    cache: dict[str, int] = {}
    if protocol == "anthropic-messages" and type(incoming) is int and incoming >= 0:
        for key in ("cache_creation_input_tokens", "cache_read_input_tokens"):
            cached = usage.get(key)
            if type(cached) is int and cached >= 0:
                incoming += cached
                cache[key] = cached
    total = (
        incoming + outgoing
        if type(incoming) is int and incoming >= 0 and type(outgoing) is int and outgoing >= 0
        else None
    )
    return canonical(
        {
            "model": value.get("model"),
            "choices": [
                {
                    "finish_reason": "stop" if stopped else "length" if limited else "incomplete",
                    "message": {"content": "".join(texts), "refusal": refusal},
                }
            ],
            "usage": {
                "prompt_tokens": incoming,
                "completion_tokens": outgoing,
                "total_tokens": total,
                **cache,
            },
        }
    )
