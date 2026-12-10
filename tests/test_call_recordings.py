"""Tests for `download_call_recording` and the binary-body guard in `_request`.

Regression: `servicetitan_api_call` on `/telecom/v2/.../calls/{id}/recording`
crashed with `UnicodeDecodeError` because `_request` ran `resp.json()` on an
`audio/mpeg` body. Live, that endpoint answers 200 with the MP3 directly.
"""

from __future__ import annotations

import json

import httpx
import pytest

from servicetitan_mcp import auth, server
from servicetitan_mcp.attachment_export import (
    build_call_audio_filename,
    ext_from_content_type,
    resolve_call_audio_dir,
)
from servicetitan_mcp.client import RetryConfig, ServiceTitanClient, TokenBucket

MP3 = b"\xff\xfb\x90\x64fake-mp3"

# 2026-12-10T03:15Z is still 2026-12-09 in America/Chicago.
_CALLS = {
    125686737: {"id": 125686737, "receivedOn": "2026-12-10T03:15:12.0064631Z",
                "direction": "Inbound"},
    125648620: {"id": 125648620, "receivedOn": "2026-12-09T22:23:05.7950054Z",
                "direction": "Outbound"},
}


@pytest.fixture(autouse=True)
def _stub_token(monkeypatch):
    async def fake_get_token(*_a, **_kw):
        return "fake-token"

    monkeypatch.setattr(auth.token_manager, "get_token", fake_get_token)
    yield


def _wire_client(monkeypatch, handler) -> ServiceTitanClient:
    c = ServiceTitanClient(
        app_key="k",
        client_id="ci",
        client_secret="cs",
        tenant_id="123",
        transport=httpx.MockTransport(handler),
        retry=RetryConfig(max_retries=0, base_backoff=0.01),
        main_limiter=TokenBucket(rate=1000, capacity=1000),
        reporting_limiter=TokenBucket(rate=1000, capacity=1000),
    )
    monkeypatch.setattr(server, "_get_client", lambda _tenant: c)
    return c


def _make_handler(seen: list[httpx.Request], *, missing: set[int] = frozenset(),
                  wrap: bool = False):
    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        parts = req.url.path.split("/")
        # /telecom/v2/tenant/123/calls/{id}[/recording|/voicemail]
        call_id = int(parts[6])
        if len(parts) == 7:
            body = _CALLS[call_id]
            return httpx.Response(200, json={"leadCall": body} if wrap else body)
        if call_id in missing:
            return httpx.Response(404, json={"title": "Recording not found"})
        return httpx.Response(
            200, content=MP3 + parts[7].encode(),
            headers={"content-type": "audio/mpeg"},
        )

    return handler


_INBOUND = "acme__call__125686737__2026-12-09__Inbound__recording.mp3"
_OUTBOUND = "acme__call__125648620__2026-12-09__Outbound__recording.mp3"


# ── pure helpers ──────────────────────────────────────────────────────


def test_build_call_audio_filename():
    assert build_call_audio_filename(
        "acme", 1, "2026-12-09", None, "voicemail", "mp3"
    ) == "acme__call__1__2026-12-09__unknown__voicemail.mp3"


def test_audio_content_types():
    assert ext_from_content_type("audio/mpeg") == "mp3"
    assert ext_from_content_type("audio/x-wav; charset=binary") == "wav"


def test_resolve_call_audio_dir_uses_outputs_env(tmp_path, monkeypatch):
    monkeypatch.setenv("ST_OUTPUTS_DIR", str(tmp_path))
    assert resolve_call_audio_dir(None) == tmp_path / "call_recordings"
    assert (tmp_path / "call_recordings").is_dir()


# ── download_call_recording ───────────────────────────────────────────


@pytest.mark.parametrize("wrap", [False, True])
async def test_writes_named_mp3_files(monkeypatch, tmp_path, wrap):
    seen: list[httpx.Request] = []
    _wire_client(monkeypatch, _make_handler(seen, wrap=wrap))

    out = json.loads(await server.download_call_recording(
        tenant="acme", call_ids=[125686737, 125648620], output_dir=str(tmp_path),
    ))

    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([_INBOUND, _OUTBOUND])
    assert (tmp_path / _INBOUND).read_bytes() == MP3 + b"recording"
    assert out["files_written"] == 2 and out["errors"] == [] and out["skipped"] == []
    assert out["files"][0]["content_type"] == "audio/mpeg"
    assert "/telecom/v2/tenant/123/calls/125686737/recording" in [
        r.url.path for r in seen
    ]


async def test_voicemail_kind_hits_voicemail_path(monkeypatch, tmp_path):
    seen: list[httpx.Request] = []
    _wire_client(monkeypatch, _make_handler(seen))

    await server.download_call_recording(
        tenant="acme", call_ids=[125648620], kind="voicemail", output_dir=str(tmp_path),
    )

    assert seen[-1].url.path.endswith("/calls/125648620/voicemail")
    assert [p.name for p in tmp_path.iterdir()] == [
        "acme__call__125648620__2026-12-09__Outbound__voicemail.mp3"
    ]


async def test_rerun_skips_unless_overwrite(monkeypatch, tmp_path):
    seen: list[httpx.Request] = []
    _wire_client(monkeypatch, _make_handler(seen))
    kwargs = dict(tenant="acme", call_ids=[125686737], output_dir=str(tmp_path))

    await server.download_call_recording(**kwargs)
    again = json.loads(await server.download_call_recording(**kwargs))
    assert again["files_written"] == 0
    assert again["skipped"][0]["path"].endswith(_INBOUND)
    assert not any(r.url.path.endswith("/recording") for r in seen[2:])

    forced = json.loads(await server.download_call_recording(**kwargs, overwrite=True))
    assert forced["files_written"] == 1


async def test_missing_recording_is_reported_and_others_land(monkeypatch, tmp_path):
    _wire_client(monkeypatch, _make_handler([], missing={125686737}))

    out = json.loads(await server.download_call_recording(
        tenant="acme", call_ids=[125686737, 125648620], output_dir=str(tmp_path),
    ))

    assert [p.name for p in tmp_path.iterdir()] == [_OUTBOUND]
    assert out["errors"][0]["call_id"] == 125686737
    assert "404" in out["errors"][0]["error"]


@pytest.mark.parametrize(
    "kwargs, needle",
    [
        ({"call_ids": []}, "at least one"),
        ({"call_ids": list(range(51))}, "at most 50"),
        ({"call_ids": [1], "kind": "video"}, "'kind'"),
        ({"call_ids": [1], "timezone": "Mars/Base"}, "timezone"),
    ],
)
async def test_validation_errors(monkeypatch, tmp_path, kwargs, needle):
    seen: list[httpx.Request] = []
    _wire_client(monkeypatch, _make_handler(seen))
    out = await server.download_call_recording(
        tenant="acme", output_dir=str(tmp_path), **kwargs
    )
    assert out.startswith("Error:") and needle in out
    assert seen == []


async def test_tool_schema():
    tools = {t.name: t for t in await server.mcp.list_tools()}
    schema = tools["download_call_recording"].inputSchema
    assert set(schema["properties"]) == {
        "tenant", "call_ids", "kind", "output_dir", "timezone", "overwrite",
    }
    assert schema["required"] == ["tenant", "call_ids"]


# ── binary bodies through the generic request path ────────────────────


async def test_api_call_on_audio_returns_descriptor_not_crash(monkeypatch):
    _wire_client(monkeypatch, _make_handler([]))

    out = await server.servicetitan_api_call(
        tenant="acme", method="GET",
        path="/telecom/v2/tenant/{tenant_id}/calls/125686737/recording",
    )

    data = json.loads(out)
    assert data["binaryResponse"] is True
    assert data["contentType"] == "audio/mpeg"
    assert data["bytes"] == len(MP3) + len(b"recording")
    assert "download_call_recording" in data["note"]


async def test_malformed_json_body_still_raises(monkeypatch):
    def handler(req):
        return httpx.Response(
            200, content=b"{not json", headers={"content-type": "application/json"}
        )

    client = _wire_client(monkeypatch, handler)
    with pytest.raises(ValueError):
        await client.get("/crm/v2/tenant/123/customers")
