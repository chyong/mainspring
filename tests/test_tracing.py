"""T1-7:TracingSink / ConsoleSink / 事件脱敏。"""

import io
import json
from typing import get_args

from mainspring.tracing import ConsoleSink, TracingSink, redact_event, redact_payload
from mainspring.types import RunEvent, RunEventType
from pydantic import SecretStr


def _event(event_type: str, payload: dict[str, object] | None = None) -> RunEvent:
    return RunEvent(
        run_id="run-1",
        step_id=3,
        seq=7,
        type=event_type,  # type: ignore[arg-type]
        payload=payload or {},
    )


async def test_console_sink_covers_every_event_type() -> None:
    stream = io.StringIO()
    sink = ConsoleSink(stream=stream)

    event_types = get_args(RunEventType)
    for index, event_type in enumerate(event_types):
        await sink.emit(
            RunEvent(
                run_id="run-1",
                parent_run_id="run-0",
                step_id=index,
                seq=index,
                type=event_type,
                payload={"index": index},
            )
        )

    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert len(lines) == len(event_types)
    assert {line["type"] for line in lines} == set(event_types)
    for line in lines:
        assert set(line) == {
            "run_id",
            "parent_run_id",
            "step_id",
            "seq",
            "type",
            "payload",
            "ts",
        }
        assert line["run_id"] == "run-1"


async def test_console_sink_redacts_secrets_by_default() -> None:
    stream = io.StringIO()
    sink = ConsoleSink(stream=stream)
    await sink.emit(_event("llm_call", {"api_key": "sk-secret", "model": "gpt-4o-mini"}))

    line = json.loads(stream.getvalue())
    assert line["payload"]["api_key"] == "***"
    assert line["payload"]["model"] == "gpt-4o-mini"
    assert "sk-secret" not in stream.getvalue()


async def test_console_sink_accepts_custom_redactor() -> None:
    stream = io.StringIO()
    sink = ConsoleSink(stream=stream, redactor=lambda payload: {"custom": True})
    await sink.emit(_event("tool_call", {"call_id": "c1"}))

    line = json.loads(stream.getvalue())
    assert line["payload"] == {"custom": True}


async def test_console_sink_serializes_non_json_values() -> None:
    stream = io.StringIO()
    sink = ConsoleSink(stream=stream)
    marker = object()
    await sink.emit(_event("run_failed", {"exception": marker}))

    line = json.loads(stream.getvalue())
    assert isinstance(line["payload"]["exception"], str)


def test_redact_payload_recurses_and_spares_usage_tokens() -> None:
    payload = {
        "api-key": "sk-1",
        "Authorization": "Bearer token",
        "client_secret": "s",
        "token": "t",
        "nested": {"password": "p", "output_tokens": 12},
        "items": [{"access_token": "a"}, {"ok": 1}],
        "tuple": ("x", {"refresh_token": "r"}),
        "secret_value": SecretStr("raw"),
        "plain": "visible",
    }
    redacted = redact_payload(payload)

    assert redacted["api-key"] == "***"
    assert redacted["Authorization"] == "***"
    assert redacted["client_secret"] == "***"
    assert redacted["token"] == "***"
    assert redacted["nested"] == {"password": "***", "output_tokens": 12}
    assert redacted["items"] == [{"access_token": "***"}, {"ok": 1}]
    assert redacted["tuple"] == ["x", {"refresh_token": "***"}]
    assert redacted["secret_value"] == "***"
    assert redacted["plain"] == "visible"
    # 原 payload 不被修改
    assert payload["api-key"] == "sk-1"
    assert isinstance(payload["secret_value"], SecretStr)


def test_redact_event_returns_new_event() -> None:
    event = _event("llm_call", {"api_key": "sk-1", "attempts": 1})
    safe = redact_event(event)

    assert safe.payload == {"api_key": "***", "attempts": 1}
    assert event.payload["api_key"] == "sk-1"
    assert safe.run_id == event.run_id
    assert safe.ts == event.ts
    assert safe.type == event.type


def test_tracing_sink_protocol_shape() -> None:
    sink: TracingSink = ConsoleSink(stream=io.StringIO())
    assert hasattr(sink, "emit")
