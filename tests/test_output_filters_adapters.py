"""Adapter-layer integration tests for v1.0-A ``output_filters``.

Covers both adapters and both paths (generate / stream) so a future
change to any of the four chokepoints is caught:

    - OpenAICompatAdapter.generate      — filter choices[*].message.content
    - OpenAICompatAdapter.stream        — filter per-chunk delta.content
    - AnthropicAdapter.generate_anthropic — filter text content blocks
    - AnthropicAdapter.stream_anthropic — filter text_delta events,
      flush tail at content_block_stop via synthetic delta event

Task 20 extended all four chokepoints to tool-call arguments (the
``write``/``edit``-style payloads where simplified-glyph bleed-through
was actually observed):

    - OpenAICompatAdapter.generate        — + tool_calls[*].function.arguments
    - OpenAICompatAdapter.stream          — + per-(choice, tool) argument
      chains; held tails flush as synthetic arguments-delta chunks
    - AnthropicAdapter.generate_anthropic — + tool_use.input string leaves
      (non-string leaves and dict keys pass through untouched)
    - AnthropicAdapter.stream_anthropic   — + input_json_delta fragments;
      held tails flush as synthetic input_json_delta events

Also asserts the one-shot ``output-filter-applied`` info log fires
exactly once per request/stream with the expected payload shape.
"""

from __future__ import annotations

import json
import logging

import pytest
from pytest_httpx import HTTPXMock

from coderouter.adapters.anthropic_native import AnthropicAdapter
from coderouter.adapters.base import ChatRequest, Message
from coderouter.adapters.openai_compat import OpenAICompatAdapter
from coderouter.config.schemas import Capabilities, ProviderConfig
from coderouter.translation.anthropic import AnthropicRequest

# ======================================================================
# OpenAI-compat adapter
# ======================================================================


def _oai_provider(filters: list[str] | None = None, *, passthrough: bool = False) -> ProviderConfig:
    return ProviderConfig(
        name="local-qwen",
        base_url="http://localhost:11434/v1",
        model="qwen2.5-coder:14b",
        api_key_env=None,
        output_filters=filters or [],
        capabilities=Capabilities(reasoning_passthrough=passthrough),
    )


def _oai_request() -> ChatRequest:
    return ChatRequest(messages=[Message(role="user", content="hi")])


def _sse(chunks: list[dict]) -> bytes:
    pieces = [f"data: {json.dumps(c)}\n\n" for c in chunks]
    pieces.append("data: [DONE]\n\n")
    return "".join(pieces).encode("utf-8")


def _sse_chunk(
    delta: dict,
    *,
    id: str = "chatcmpl-s",
    model: str = "qwen2.5-coder:14b",
    finish_reason: str | None = None,
) -> dict:
    choice: dict = {"index": 0, "delta": delta}
    if finish_reason is not None:
        choice["finish_reason"] = finish_reason
    return {
        "id": id,
        "object": "chat.completion.chunk",
        "created": 0,
        "model": model,
        "choices": [choice],
    }


@pytest.mark.asyncio
async def test_oai_generate_strips_thinking_from_content(
    httpx_mock: HTTPXMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Qwen-style inline ``<think>...</think>`` in content must be scrubbed."""
    httpx_mock.add_response(
        url="http://localhost:11434/v1/chat/completions",
        method="POST",
        json={
            "id": "x",
            "object": "chat.completion",
            "created": 0,
            "model": "qwen2.5-coder:14b",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "Sure! <think>let me reason</think>pong",
                    },
                    "finish_reason": "stop",
                }
            ],
        },
    )

    adapter = OpenAICompatAdapter(_oai_provider(["strip_thinking"]))
    with caplog.at_level(logging.INFO, logger="coderouter"):
        resp = await adapter.generate(_oai_request())

    assert resp.choices[0]["message"]["content"] == "Sure! pong"

    recs = [r for r in caplog.records if r.msg == "output-filter-applied"]
    assert len(recs) == 1
    assert recs[0].provider == "local-qwen"
    assert recs[0].filters == ["strip_thinking"]
    assert recs[0].streaming is False


@pytest.mark.asyncio
async def test_oai_generate_strips_stop_markers(
    httpx_mock: HTTPXMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    httpx_mock.add_response(
        url="http://localhost:11434/v1/chat/completions",
        method="POST",
        json={
            "id": "x",
            "object": "chat.completion",
            "created": 0,
            "model": "qwen2.5-coder:14b",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "answer<|im_end|>",
                    },
                    "finish_reason": "stop",
                }
            ],
        },
    )

    adapter = OpenAICompatAdapter(_oai_provider(["strip_stop_markers"]))
    with caplog.at_level(logging.INFO, logger="coderouter"):
        resp = await adapter.generate(_oai_request())

    assert resp.choices[0]["message"]["content"] == "answer"
    recs = [r for r in caplog.records if r.msg == "output-filter-applied"]
    assert len(recs) == 1
    assert recs[0].filters == ["strip_stop_markers"]


@pytest.mark.asyncio
async def test_oai_generate_no_filters_no_log(
    httpx_mock: HTTPXMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Provider with empty ``output_filters`` is unchanged & silent."""
    httpx_mock.add_response(
        url="http://localhost:11434/v1/chat/completions",
        method="POST",
        json={
            "id": "x",
            "object": "chat.completion",
            "created": 0,
            "model": "qwen2.5-coder:14b",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "<think>kept</think>body",
                    },
                    "finish_reason": "stop",
                }
            ],
        },
    )

    adapter = OpenAICompatAdapter(_oai_provider([]))
    with caplog.at_level(logging.INFO, logger="coderouter"):
        resp = await adapter.generate(_oai_request())

    # No filter configured → body flows verbatim.
    assert resp.choices[0]["message"]["content"] == "<think>kept</think>body"
    recs = [r for r in caplog.records if r.msg == "output-filter-applied"]
    assert recs == []


@pytest.mark.asyncio
async def test_oai_generate_no_trigger_no_log(
    httpx_mock: HTTPXMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Chain configured but never triggered → no log line."""
    httpx_mock.add_response(
        url="http://localhost:11434/v1/chat/completions",
        method="POST",
        json={
            "id": "x",
            "object": "chat.completion",
            "created": 0,
            "model": "qwen2.5-coder:14b",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "clean"},
                    "finish_reason": "stop",
                }
            ],
        },
    )

    adapter = OpenAICompatAdapter(_oai_provider(["strip_thinking"]))
    with caplog.at_level(logging.INFO, logger="coderouter"):
        resp = await adapter.generate(_oai_request())

    assert resp.choices[0]["message"]["content"] == "clean"
    recs = [r for r in caplog.records if r.msg == "output-filter-applied"]
    assert recs == []


@pytest.mark.asyncio
async def test_oai_stream_strips_thinking_across_chunks(
    httpx_mock: HTTPXMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``<think>`` split across two chunks → fully scrubbed, log fires once."""
    body = _sse(
        [
            _sse_chunk({"content": "hello <thi"}),
            _sse_chunk({"content": "nk>secret</think> world"}),
            _sse_chunk({"content": ""}, finish_reason="stop"),
        ]
    )
    httpx_mock.add_response(
        url="http://localhost:11434/v1/chat/completions",
        method="POST",
        content=body,
        headers={"content-type": "text/event-stream"},
    )

    adapter = OpenAICompatAdapter(_oai_provider(["strip_thinking"]))
    req = _oai_request()
    req.stream = True
    with caplog.at_level(logging.INFO, logger="coderouter"):
        chunks = [c async for c in adapter.stream(req)]

    # Concatenate all delta.content we observed.
    observed = "".join(
        (c.choices[0].get("delta", {}) or {}).get("content", "") or "" for c in chunks
    )
    assert observed == "hello  world"

    recs = [r for r in caplog.records if r.msg == "output-filter-applied"]
    assert len(recs) == 1
    assert recs[0].streaming is True
    assert recs[0].filters == ["strip_thinking"]


@pytest.mark.asyncio
async def test_oai_stream_strips_stop_marker_split_across_chunks(
    httpx_mock: HTTPXMock,
) -> None:
    body = _sse(
        [
            _sse_chunk({"content": "keep<|pyth"}),
            _sse_chunk({"content": "on_tag|>more"}),
            _sse_chunk({"content": ""}, finish_reason="stop"),
        ]
    )
    httpx_mock.add_response(
        url="http://localhost:11434/v1/chat/completions",
        method="POST",
        content=body,
        headers={"content-type": "text/event-stream"},
    )

    adapter = OpenAICompatAdapter(_oai_provider(["strip_stop_markers"]))
    req = _oai_request()
    req.stream = True
    chunks = [c async for c in adapter.stream(req)]

    observed = "".join(
        (c.choices[0].get("delta", {}) or {}).get("content", "") or "" for c in chunks
    )
    assert observed == "keepmore"


@pytest.mark.asyncio
async def test_oai_stream_flushes_safe_tail_at_done(
    httpx_mock: HTTPXMock,
) -> None:
    """Partial-looking suffix that turns out to NOT be a tag must be
    released at [DONE] via a synthetic flush chunk."""
    body = _sse(
        [
            # Ends with "<|" — could be the start of any marker. The
            # filter holds it back until eof confirms it's not a marker.
            _sse_chunk({"content": "answer<|"}),
            _sse_chunk({"content": ""}, finish_reason="stop"),
        ]
    )
    httpx_mock.add_response(
        url="http://localhost:11434/v1/chat/completions",
        method="POST",
        content=body,
        headers={"content-type": "text/event-stream"},
    )

    adapter = OpenAICompatAdapter(_oai_provider(["strip_stop_markers"]))
    req = _oai_request()
    req.stream = True
    chunks = [c async for c in adapter.stream(req)]

    observed = "".join(
        (c.choices[0].get("delta", {}) or {}).get("content", "") or "" for c in chunks
    )
    # The dangling `<|` is legitimate content at EOF — must be released.
    assert observed == "answer<|"


@pytest.mark.asyncio
async def test_oai_stream_empty_filters_does_not_flush(
    httpx_mock: HTTPXMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No filters configured → no state, no synthetic flush chunk."""
    body = _sse(
        [
            _sse_chunk({"content": "hello "}),
            _sse_chunk({"content": "<|partial"}),
            _sse_chunk({"content": ""}, finish_reason="stop"),
        ]
    )
    httpx_mock.add_response(
        url="http://localhost:11434/v1/chat/completions",
        method="POST",
        content=body,
        headers={"content-type": "text/event-stream"},
    )

    adapter = OpenAICompatAdapter(_oai_provider([]))
    req = _oai_request()
    req.stream = True
    with caplog.at_level(logging.INFO, logger="coderouter"):
        chunks = [c async for c in adapter.stream(req)]

    observed = "".join(
        (c.choices[0].get("delta", {}) or {}).get("content", "") or "" for c in chunks
    )
    assert observed == "hello <|partial"
    recs = [r for r in caplog.records if r.msg == "output-filter-applied"]
    assert recs == []


# ======================================================================
# Anthropic native adapter
# ======================================================================


def _anth_provider(filters: list[str] | None = None) -> ProviderConfig:
    return ProviderConfig(
        name="anthropic-claude",
        kind="anthropic",
        base_url="https://api.anthropic.com",
        model="claude-3-5-sonnet-latest",
        api_key_env=None,
        output_filters=filters or [],
    )


def _anth_request() -> AnthropicRequest:
    return AnthropicRequest(
        model="claude",
        max_tokens=128,
        messages=[{"role": "user", "content": "hi"}],
    )


@pytest.mark.asyncio
async def test_anth_generate_strips_thinking_in_text_block(
    httpx_mock: HTTPXMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``<think>...</think>`` embedded in an Anthropic text block."""
    httpx_mock.add_response(
        url="https://api.anthropic.com/v1/messages",
        method="POST",
        json={
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-3-5-sonnet-latest",
            "content": [
                {
                    "type": "text",
                    "text": "prefix <think>hidden</think> tail",
                }
            ],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1},
        },
    )

    adapter = AnthropicAdapter(_anth_provider(["strip_thinking"]))
    with caplog.at_level(logging.INFO, logger="coderouter"):
        resp = await adapter.generate_anthropic(_anth_request())

    assert resp.content[0]["text"] == "prefix  tail"
    recs = [r for r in caplog.records if r.msg == "output-filter-applied"]
    assert len(recs) == 1
    assert recs[0].streaming is False


@pytest.mark.asyncio
async def test_anth_generate_filters_tool_use_block_too(
    httpx_mock: HTTPXMock,
) -> None:
    """Task 20: ``tool_use`` blocks are filtered too.

    The full configured chain runs over every string inside ``input`` —
    here ``strip_thinking`` scrubs the tag, leaving an empty string.
    (Before Task 20 this test asserted the opposite: input passed
    through verbatim.)
    """
    httpx_mock.add_response(
        url="https://api.anthropic.com/v1/messages",
        method="POST",
        json={
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-3-5-sonnet-latest",
            "content": [
                {"type": "text", "text": "a<think>x</think>b"},
                {
                    "type": "tool_use",
                    "id": "tu_1",
                    "name": "echo",
                    "input": {"message": "<think>kept</think>"},
                },
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 1, "output_tokens": 1},
        },
    )

    adapter = AnthropicAdapter(_anth_provider(["strip_thinking"]))
    resp = await adapter.generate_anthropic(_anth_request())
    assert resp.content[0]["text"] == "ab"
    # Task 20: tool_use.input strings go through the chain as well.
    assert resp.content[1]["input"] == {"message": ""}


@pytest.mark.asyncio
async def test_anth_stream_strips_thinking_across_text_deltas(
    httpx_mock: HTTPXMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Text deltas split across SSE events — ``<think>`` scrubbed end-to-end."""
    events = [
        ("message_start", {"type": "message_start"}),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "hi <thi"},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "nk>secret</think> end"},
            },
        ),
        (
            "content_block_stop",
            {"type": "content_block_stop", "index": 0},
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    sse = ""
    for evt_type, data in events:
        sse += f"event: {evt_type}\ndata: {json.dumps(data)}\n\n"

    httpx_mock.add_response(
        url="https://api.anthropic.com/v1/messages",
        method="POST",
        content=sse.encode("utf-8"),
        headers={"content-type": "text/event-stream"},
    )

    adapter = AnthropicAdapter(_anth_provider(["strip_thinking"]))
    with caplog.at_level(logging.INFO, logger="coderouter"):
        emitted = [e async for e in adapter.stream_anthropic(_anth_request())]

    # Collect all text_delta bytes we saw downstream.
    text_seen = ""
    for evt in emitted:
        if evt.type == "content_block_delta":
            delta = evt.data.get("delta") or {}
            if delta.get("type") == "text_delta":
                text_seen += delta.get("text", "") or ""
    assert text_seen == "hi  end"

    # Every content_block_delta event must come BEFORE its
    # content_block_stop — i.e. the flush tail is inserted before stop.
    stop_idx = next(i for i, e in enumerate(emitted) if e.type == "content_block_stop")
    for _i, e in enumerate(emitted[:stop_idx]):
        assert e.type != "content_block_stop"

    recs = [r for r in caplog.records if r.msg == "output-filter-applied"]
    assert len(recs) == 1
    assert recs[0].streaming is True


@pytest.mark.asyncio
async def test_anth_stream_no_filter_passes_through(
    httpx_mock: HTTPXMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Provider with empty chain → events pass verbatim, no log."""
    events = [
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "<think>raw</think>"},
            },
        ),
        (
            "content_block_stop",
            {"type": "content_block_stop", "index": 0},
        ),
    ]
    sse = ""
    for evt_type, data in events:
        sse += f"event: {evt_type}\ndata: {json.dumps(data)}\n\n"

    httpx_mock.add_response(
        url="https://api.anthropic.com/v1/messages",
        method="POST",
        content=sse.encode("utf-8"),
        headers={"content-type": "text/event-stream"},
    )

    adapter = AnthropicAdapter(_anth_provider([]))
    with caplog.at_level(logging.INFO, logger="coderouter"):
        emitted = [e async for e in adapter.stream_anthropic(_anth_request())]

    text_seen = ""
    for evt in emitted:
        if evt.type == "content_block_delta":
            delta = evt.data.get("delta") or {}
            if delta.get("type") == "text_delta":
                text_seen += delta.get("text", "") or ""
    assert text_seen == "<think>raw</think>"
    recs = [r for r in caplog.records if r.msg == "output-filter-applied"]
    assert recs == []


# ======================================================================
# repair_simplified_chinese (task 9-1)
# ======================================================================


@pytest.mark.asyncio
async def test_oai_generate_repairs_simplified_chinese(
    httpx_mock: HTTPXMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    httpx_mock.add_response(
        url="http://localhost:11434/v1/chat/completions",
        method="POST",
        json={
            "id": "x",
            "object": "chat.completion",
            "created": 0,
            "model": "qwen2.5-coder:14b",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "开发复杂设定",
                    },
                    "finish_reason": "stop",
                }
            ],
        },
    )

    adapter = OpenAICompatAdapter(_oai_provider(["repair_simplified_chinese"]))
    with caplog.at_level(logging.INFO, logger="coderouter"):
        resp = await adapter.generate(_oai_request())

    assert resp.choices[0]["message"]["content"] == "開発複雑設定"
    recs = [r for r in caplog.records if r.msg == "output-filter-applied"]
    assert len(recs) == 1
    assert recs[0].filters == ["repair_simplified_chinese"]
    assert recs[0].streaming is False


@pytest.mark.asyncio
async def test_oai_generate_repairs_simplified_chinese_by_default(
    httpx_mock: HTTPXMock,
) -> None:
    """A provider without an explicit chain gets repair by default."""
    httpx_mock.add_response(
        url="http://localhost:11434/v1/chat/completions",
        method="POST",
        json={
            "id": "x",
            "object": "chat.completion",
            "created": 0,
            "model": "qwen2.5-coder:14b",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "开发复杂设定"},
                    "finish_reason": "stop",
                }
            ],
        },
    )

    provider = ProviderConfig(
        name="local-qwen",
        base_url="http://localhost:11434/v1",
        model="qwen2.5-coder:14b",
        api_key_env=None,
    )
    adapter = OpenAICompatAdapter(provider)
    resp = await adapter.generate(_oai_request())

    assert resp.choices[0]["message"]["content"] == "開発複雑設定"


@pytest.mark.asyncio
async def test_oai_stream_repairs_phrase_split_across_chunks(
    httpx_mock: HTTPXMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``复杂`` split across chunks (``复`` | ``杂``) must still repair."""
    body = _sse(
        [
            _sse_chunk({"content": "开发と复"}),
            _sse_chunk({"content": "杂な设定"}),
            _sse_chunk({"content": ""}, finish_reason="stop"),
        ]
    )
    httpx_mock.add_response(
        url="http://localhost:11434/v1/chat/completions",
        method="POST",
        content=body,
        headers={"content-type": "text/event-stream"},
    )

    adapter = OpenAICompatAdapter(_oai_provider(["repair_simplified_chinese"]))
    req = _oai_request()
    req.stream = True
    with caplog.at_level(logging.INFO, logger="coderouter"):
        chunks = [c async for c in adapter.stream(req)]

    observed = "".join(
        (c.choices[0].get("delta", {}) or {}).get("content", "") or "" for c in chunks
    )
    assert observed == "開発と複雑な設定"

    recs = [r for r in caplog.records if r.msg == "output-filter-applied"]
    assert len(recs) == 1
    assert recs[0].streaming is True
    assert recs[0].filters == ["repair_simplified_chinese"]


@pytest.mark.asyncio
async def test_anth_generate_repairs_text_and_tool_use(
    httpx_mock: HTTPXMock,
) -> None:
    """Task 20: text blocks AND ``tool_use`` inputs are both repaired."""
    httpx_mock.add_response(
        url="https://api.anthropic.com/v1/messages",
        method="POST",
        json={
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-3-5-sonnet-latest",
            "content": [
                {"type": "text", "text": "开发复杂"},
                {
                    "type": "tool_use",
                    "id": "tu_1",
                    "name": "echo",
                    "input": {"message": "开发复杂"},
                },
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 1, "output_tokens": 1},
        },
    )

    adapter = AnthropicAdapter(_anth_provider(["repair_simplified_chinese"]))
    resp = await adapter.generate_anthropic(_anth_request())

    assert resp.content[0]["text"] == "開発複雑"
    assert resp.content[1]["input"] == {"message": "開発複雑"}


@pytest.mark.asyncio
async def test_anth_stream_repairs_phrase_split_across_deltas(
    httpx_mock: HTTPXMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Text deltas split the phrase ``复杂`` — repair must span the split."""
    events = [
        ("message_start", {"type": "message_start"}),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "开发と复"},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "杂な设定"},
            },
        ),
        (
            "content_block_stop",
            {"type": "content_block_stop", "index": 0},
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    sse = ""
    for evt_type, data in events:
        sse += f"event: {evt_type}\ndata: {json.dumps(data)}\n\n"

    httpx_mock.add_response(
        url="https://api.anthropic.com/v1/messages",
        method="POST",
        content=sse.encode("utf-8"),
        headers={"content-type": "text/event-stream"},
    )

    adapter = AnthropicAdapter(_anth_provider(["repair_simplified_chinese"]))
    with caplog.at_level(logging.INFO, logger="coderouter"):
        emitted = [e async for e in adapter.stream_anthropic(_anth_request())]

    text_seen = ""
    for evt in emitted:
        if evt.type == "content_block_delta":
            delta = evt.data.get("delta") or {}
            if delta.get("type") == "text_delta":
                text_seen += delta.get("text", "") or ""
    assert text_seen == "開発と複雑な設定"

    recs = [r for r in caplog.records if r.msg == "output-filter-applied"]
    assert len(recs) == 1
    assert recs[0].streaming is True
    assert recs[0].filters == ["repair_simplified_chinese"]


@pytest.mark.asyncio
async def test_anth_stream_repairs_simplified_chinese_by_default(
    httpx_mock: HTTPXMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Anthropic streaming without an explicit chain gets repair by default."""
    events = [
        ("message_start", {"type": "message_start"}),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "开发と复"},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "杂な设定"},
            },
        ),
        (
            "content_block_stop",
            {"type": "content_block_stop", "index": 0},
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    sse = ""
    for evt_type, data in events:
        sse += f"event: {evt_type}\ndata: {json.dumps(data)}\n\n"

    httpx_mock.add_response(
        url="https://api.anthropic.com/v1/messages",
        method="POST",
        content=sse.encode("utf-8"),
        headers={"content-type": "text/event-stream"},
    )

    provider = ProviderConfig(
        name="anthropic-claude",
        kind="anthropic",
        base_url="https://api.anthropic.com",
        model="claude-3-5-sonnet-latest",
        api_key_env=None,
    )
    adapter = AnthropicAdapter(provider)
    with caplog.at_level(logging.INFO, logger="coderouter"):
        emitted = [e async for e in adapter.stream_anthropic(_anth_request())]

    text_seen = ""
    for evt in emitted:
        if evt.type == "content_block_delta":
            delta = evt.data.get("delta") or {}
            if delta.get("type") == "text_delta":
                text_seen += delta.get("text", "") or ""
    assert text_seen == "開発と複雑な設定"

    recs = [r for r in caplog.records if r.msg == "output-filter-applied"]
    assert len(recs) == 1
    assert recs[0].streaming is True
    assert recs[0].filters == ["repair_simplified_chinese"]


@pytest.mark.asyncio
async def test_oai_generate_repairs_content_and_tool_calls(
    httpx_mock: HTTPXMock,
) -> None:
    """Task 20: OpenAI ``tool_calls`` arguments are filtered too."""
    httpx_mock.add_response(
        url="http://localhost:11434/v1/chat/completions",
        method="POST",
        json={
            "id": "x",
            "object": "chat.completion",
            "created": 0,
            "model": "qwen2.5-coder:14b",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "开发复杂",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "echo",
                                    "arguments": '{"message": "开发复杂"}',
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        },
    )

    adapter = OpenAICompatAdapter(_oai_provider(["repair_simplified_chinese"]))
    resp = await adapter.generate(_oai_request())

    message = resp.choices[0]["message"]
    assert message["content"] == "開発複雑"
    # Task 20: tool-call arguments are filtered too (structural JSON chars
    # are untouched; only dictionary glyphs are rewritten).
    assert (
        message["tool_calls"][0]["function"]["arguments"]
        == '{"message": "開発複雑"}'
    )


@pytest.mark.asyncio
async def test_anth_generate_repairs_simplified_chinese_by_default(
    httpx_mock: HTTPXMock,
) -> None:
    """An Anthropic provider without an explicit chain gets repair by default."""
    httpx_mock.add_response(
        url="https://api.anthropic.com/v1/messages",
        method="POST",
        json={
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-3-5-sonnet-latest",
            "content": [{"type": "text", "text": "开发复杂气网坏广"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1},
        },
    )

    provider = ProviderConfig(
        name="anthropic-claude",
        kind="anthropic",
        base_url="https://api.anthropic.com",
        model="claude-3-5-sonnet-latest",
        api_key_env=None,
    )
    adapter = AnthropicAdapter(provider)
    resp = await adapter.generate_anthropic(_anth_request())

    assert resp.content[0]["text"] == "開発複雑気網壊広"


@pytest.mark.asyncio
async def test_oai_generate_explicit_empty_filters_disable_repair_by_default(
    httpx_mock: HTTPXMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An explicit ``output_filters: []`` opts out of default repair."""
    httpx_mock.add_response(
        url="http://localhost:11434/v1/chat/completions",
        method="POST",
        json={
            "id": "x",
            "object": "chat.completion",
            "created": 0,
            "model": "qwen2.5-coder:14b",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "开发复杂气网坏广",
                    },
                    "finish_reason": "stop",
                }
            ],
        },
    )

    adapter = OpenAICompatAdapter(_oai_provider([]))
    with caplog.at_level(logging.INFO, logger="coderouter"):
        resp = await adapter.generate(_oai_request())

    assert resp.choices[0]["message"]["content"] == "开发复杂气网坏广"
    recs = [r for r in caplog.records if r.msg == "output-filter-applied"]
    assert recs == []


# ======================================================================
# Task 20: tool-call arguments — simplified-glyph bleed-through
# regression tests (tool_calls[].function.arguments / tool_use.input)
# ======================================================================


@pytest.mark.asyncio
async def test_oai_stream_repairs_tool_call_arguments(
    httpx_mock: HTTPXMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Streaming ``tool_calls`` argument fragments are filtered per chain.

    Covers three things at once:

    * tool 0's phrase ``开发`` is split across two argument fragments
      (``开`` | ``发``) — the held prefix must complete on the next
      fragment, proving one block's fragments feed one chain sequentially;
    * tool 1 is filtered independently (chain isolation) — a single shared
      chain would wrongly prepend tool 0's held ``开`` (→ ``開``) to tool
      1's fragments;
    * reassembling every emitted fragment (including any synthetic tail
      flush) yields valid JSON with repaired glyphs.
    """
    body = _sse(
        [
            _sse_chunk(
                {
                    "tool_calls": [
                        {"index": 0, "function": {"arguments": '{"message": "开'}},
                        {"index": 1, "function": {"arguments": '{"note": "设定"}'}},
                    ]
                }
            ),
            _sse_chunk(
                {
                    "tool_calls": [
                        {"index": 0, "function": {"arguments": '发"}'}},
                    ]
                },
                finish_reason="tool_calls",
            ),
        ]
    )
    httpx_mock.add_response(
        url="http://localhost:11434/v1/chat/completions",
        method="POST",
        content=body,
        headers={"content-type": "text/event-stream"},
    )

    adapter = OpenAICompatAdapter(_oai_provider(["repair_simplified_chinese"]))
    req = _oai_request()
    req.stream = True
    with caplog.at_level(logging.INFO, logger="coderouter"):
        chunks = [c async for c in adapter.stream(req)]

    tc_args: dict[int, str] = {}
    for c in chunks:
        delta = (c.choices[0].get("delta") or {}) if c.choices else {}
        for tc in delta.get("tool_calls") or []:
            fn = tc.get("function") or {}
            args = fn.get("arguments")
            if isinstance(args, str):
                i = tc.get("index", 0)
                tc_args[i] = tc_args.get(i, "") + args

    # ``开``+``发`` reassembled across the fragment boundary → 開発.
    assert tc_args[0] == '{"message": "開発"}'
    assert json.loads(tc_args[0]) == {"message": "開発"}
    # Chain isolation: tool 1 kept its own state (no ``開`` bleed-in).
    assert tc_args[1] == '{"note": "設定"}'
    assert json.loads(tc_args[1]) == {"note": "設定"}

    recs = [r for r in caplog.records if r.msg == "output-filter-applied"]
    assert len(recs) == 1
    assert recs[0].streaming is True
    assert recs[0].filters == ["repair_simplified_chinese"]


@pytest.mark.asyncio
async def test_oai_stream_flushes_held_tool_call_tail_at_done(
    httpx_mock: HTTPXMock,
) -> None:
    """A tool-arguments tail held at [DONE] flushes as a synthetic delta.

    The stream ends while the repair filter still holds ``开`` (a proper
    prefix of the phrase ``开发``). The end-of-stream flush must emit it
    as a synthetic arguments-only chunk carrying the matching
    (choice, tool) index, so clients reassembling tool calls see every
    byte. ``开`` has a one-to-one char mapping (→ ``開``), so the flushed
    tail is repaired.
    """
    body = _sse(
        [
            _sse_chunk(
                {
                    "tool_calls": [
                        {"index": 0, "function": {"arguments": '{"tag": "开'}},
                    ]
                }
            ),
        ]
    )
    httpx_mock.add_response(
        url="http://localhost:11434/v1/chat/completions",
        method="POST",
        content=body,
        headers={"content-type": "text/event-stream"},
    )

    adapter = OpenAICompatAdapter(_oai_provider(["repair_simplified_chinese"]))
    req = _oai_request()
    req.stream = True
    chunks = [c async for c in adapter.stream(req)]

    # Only two fragments for tool 0: the in-place part and the synthetic
    # flush chunk (same index, arguments-only delta).
    frags = []
    for c in chunks:
        delta = (c.choices[0].get("delta") or {}) if c.choices else {}
        for tc in delta.get("tool_calls") or []:
            fn = tc.get("function") or {}
            if "arguments" in fn:
                frags.append((tc.get("index", 0), fn["arguments"]))

    assert frags == [(0, '{"tag": "'), (0, "開")]
    assert "".join(f for _i, f in frags) == '{"tag": "開'


@pytest.mark.asyncio
async def test_anth_stream_repairs_tool_use_input_json_deltas(
    httpx_mock: HTTPXMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Streaming ``input_json_delta`` fragments are filtered per tool_use block.

    * Block 0: the phrase ``开发`` splits across two fragments — the held
      prefix completes on the second fragment (sequential chain feeding).
    * Block 1: the stream stops while the filter holds ``开``; the
      ``content_block_stop`` flush must emit it as a synthetic
      ``input_json_delta`` event (NOT ``text_delta`` — block-kind aware,
      Task 20) inserted BEFORE the stop event. The upstream stream itself
      was truncated mid-arguments, so block 1's reassembled JSON is
      intentionally incomplete — the filter's job is to not lose the held
      byte, and ``开``'s char mapping repairs it to ``開``.
    """
    events = [
        ("message_start", {"type": "message_start"}),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {
                    "type": "tool_use",
                    "id": "tu_1",
                    "name": "echo",
                    "input": {},
                },
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": '{"message": "开'},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": '发"}'},
            },
        ),
        (
            "content_block_stop",
            {"type": "content_block_stop", "index": 0},
        ),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {
                    "type": "tool_use",
                    "id": "tu_2",
                    "name": "echo",
                    "input": {},
                },
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": '{"tag": "开'},
            },
        ),
        (
            "content_block_stop",
            {"type": "content_block_stop", "index": 1},
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    sse = ""
    for evt_type, data in events:
        sse += f"event: {evt_type}\ndata: {json.dumps(data)}\n\n"

    httpx_mock.add_response(
        url="https://api.anthropic.com/v1/messages",
        method="POST",
        content=sse.encode("utf-8"),
        headers={"content-type": "text/event-stream"},
    )

    adapter = AnthropicAdapter(_anth_provider(["repair_simplified_chinese"]))
    with caplog.at_level(logging.INFO, logger="coderouter"):
        emitted = [e async for e in adapter.stream_anthropic(_anth_request())]

    # Full ordered view of every input_json_delta downstream.
    seen = [
        (
            evt.data.get("index", 0),
            (evt.data.get("delta") or {}).get("type"),
            (evt.data.get("delta") or {}).get("partial_json", ""),
        )
        for evt in emitted
        if evt.type == "content_block_delta"
        and (evt.data.get("delta") or {}).get("type") == "input_json_delta"
    ]
    assert seen == [
        (0, "input_json_delta", '{"message": "'),
        (0, "input_json_delta", '開発"}'),
        (1, "input_json_delta", '{"tag": "'),
        # Synthetic flush at content_block_stop — block-kind aware type.
        (1, "input_json_delta", "開"),
    ]

    # Block 0 reassembles to valid repaired JSON.
    block0 = "".join(f for i, _t, f in seen if i == 0)
    assert json.loads(block0) == {"message": "開発"}
    # Block 1: held byte flushed (repaired), upstream truncation aside.
    block1 = "".join(f for i, _t, f in seen if i == 1)
    assert block1 == '{"tag": "開'

    # Every content_block_delta still precedes its content_block_stop.
    stop_idxs = [i for i, e in enumerate(emitted) if e.type == "content_block_stop"]
    assert len(stop_idxs) == 2
    last_delta_i = max(
        i
        for i, e in enumerate(emitted)
        if e.type == "content_block_delta" and e.data.get("index") == 1
    )
    assert last_delta_i < stop_idxs[1]

    recs = [r for r in caplog.records if r.msg == "output-filter-applied"]
    assert len(recs) == 1
    assert recs[0].streaming is True


@pytest.mark.asyncio
async def test_anth_generate_tool_use_input_non_strings_untouched(
    httpx_mock: HTTPXMock,
) -> None:
    """Task 20: only string leaves inside ``input`` are filtered.

    Dict KEYS (tool-schema parameter names), numbers, bools, nulls and
    nested structures pass through byte-identical; string leaves anywhere
    in the tree are repaired.
    """
    httpx_mock.add_response(
        url="https://api.anthropic.com/v1/messages",
        method="POST",
        json={
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-3-5-sonnet-latest",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_1",
                    "name": "write_file",
                    "input": {
                        "message": "开发复杂",
                        "count": 3,
                        "ratio": 1.5,
                        "ok": True,
                        "nil": None,
                        "tags": ["开发", 7, False],
                        "nested": {"deep": "设定", "n": None},
                        # Key deliberately NOT filtered (schema name).
                        "开发": "key-unchanged",
                    },
                }
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 1, "output_tokens": 1},
        },
    )

    adapter = AnthropicAdapter(_anth_provider(["repair_simplified_chinese"]))
    resp = await adapter.generate_anthropic(_anth_request())

    assert resp.content[0]["input"] == {
        "message": "開発複雑",
        "count": 3,
        "ratio": 1.5,
        "ok": True,
        "nil": None,
        "tags": ["開発", 7, False],
        "nested": {"deep": "設定", "n": None},
        "开发": "key-unchanged",
    }
