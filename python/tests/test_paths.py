"""A value the caller passes in may fill one path segment and never change the request."""

from __future__ import annotations

import ast
from pathlib import Path

import httpx
import pytest

from airforce import Airforce

RESOURCES = Path(__file__).parent.parent / "airforce" / "resources"


def _unescaped(source: str) -> list[str]:
    """Placeholders in f-strings that start with ``/`` and are not ``enc(...)``."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.JoinedStr) or not isinstance(node.values[0], ast.Constant):
            continue
        if not str(node.values[0].value).startswith("/"):
            continue
        for part in node.values:
            if not isinstance(part, ast.FormattedValue):
                continue
            call = part.value
            if not (isinstance(call, ast.Call) and getattr(call.func, "id", "") == "enc"):
                found.append(f"{node.lineno}: {ast.unparse(call)}")
    return found


def test_every_path_escapes_what_the_caller_passes():
    assert _unescaped('x = f"/api/things/{name}/detail"') == ["1: name"]
    found = {path.name: _unescaped(path.read_text(encoding="utf-8")) for path in RESOURCES.glob("*.py")}
    # Not a value of the caller: the two method names of the Gemini paths are written in the file.
    found["inference.py"] = [hit for hit in found["inference.py"] if not hit.endswith(": method")]
    assert len(found) > 5
    assert {name: hits for name, hits in found.items() if hits} == {}


@pytest.mark.parametrize("value", ["../../user/me", "a?b=c", "a#b", "a/b", "100%"])
def test_an_id_stays_one_segment(value):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.raw_path.decode()))
        return httpx.Response(200, json={})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = Airforce(api_key="sk-air-test", session_token="session-test", http_client=http)
    client.models.detail(value)
    client.models.allowed_params(value)
    client.oauth.delete_app(value)

    for method, path in seen:
        assert "?" not in path and "#" not in path, (method, path)
    assert [path.count("/") for _, path in seen] == [4, 4, 4]


@pytest.mark.parametrize("value", [".", ".."])
def test_a_dot_segment_is_refused_before_anything_is_sent(value):
    seen = []
    transport = httpx.MockTransport(lambda request: seen.append(request) or httpx.Response(200, json={}))
    client = Airforce(api_key="sk-air-test", http_client=httpx.Client(transport=transport))
    with pytest.raises(ValueError):
        client.keys.delete(value)
    assert seen == []
    client.keys.delete("...")
    assert seen[0].url.path == "/v1/keys/..."
