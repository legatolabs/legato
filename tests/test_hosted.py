import base64
import io
import json
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from legato import hosted
from legato.env import Obs


@pytest.mark.parametrize("fused", [False, True])
@pytest.mark.parametrize("model", [None, "example/desktop"])
@pytest.mark.parametrize("entry", ["agent", "run"])
def test_hosted_model_is_sent_only_when_opening_a_named_session(monkeypatch, model, entry, fused):
    requests = []
    def respond(request):
        assert request.headers["Authorization"] == "Bearer fixture"
        requests.append((request.url.path, json.loads(request.content) if request.content else None))
        if request.url.path == "/api/v1/sessions":
            opening = {"session_id": "one"}
            if fused:
                opening["first_step"] = {"step": 1, "action": {"type": "done"}}
            return httpx.Response(200, json=opening)
        if request.url.path.endswith("/step"):
            return httpx.Response(200, json={"step": 1, "action": {"type": "done"}})
        return httpx.Response(200, json={})

    client_cls = httpx.Client
    clients = []
    def client(**kwargs):
        limits = kwargs["limits"]
        assert (limits.max_connections, limits.max_keepalive_connections, limits.keepalive_expiry) == (100, 20, 30)
        clients.append(client_cls(transport=httpx.MockTransport(respond), **kwargs))
        return clients[-1]
    monkeypatch.setattr(hosted.httpx, "Client", client)

    image = io.BytesIO()
    Image.new("RGB", (120, 100)).save(image, "PNG")
    shot = image.getvalue()
    options = {"model": model} if model is not None else {}
    if entry == "agent":
        with hosted.Agent("test", "fixture", "https://example.invalid/api", 5, 120, first_step_on_open=True, **options) as agent:
            assert agent.step(shot).done
    else:
        env = SimpleNamespace(observe=lambda: Obs(shot, 120, 100))
        assert hosted.run("test", env=env, api_key="fixture", base_url="https://example.invalid/api",
                          max_steps=5, first_step_on_open=True, **options).done

    paths = ["/api/v1/sessions", "/api/v1/sessions/one"]
    first_step = {"screenshot": base64.b64encode(shot).decode()}
    if not fused:
        paths.insert(1, "/api/v1/sessions/one/step")
        assert requests[1][1] == first_step
    assert [path for path, _ in requests] == paths
    assert requests[0][1] == {"task": "test", "screen": {"width": 120, "height": 100}, "max_steps": 5,
                              "first_step": first_step, **options}
    assert len(clients) == 1 and clients[0].is_closed

def test_custom_base_keeps_original_open_body_and_never_duplicates_the_screenshot(monkeypatch):
    sent = []
    def respond(request):
        if request.method == "DELETE":
            return httpx.Response(200, json={"ok": True})
        sent.append(json.loads(request.content))
        if request.url.path.endswith("/sessions"):
            return httpx.Response(200, json={"session_id": "one"})
        return httpx.Response(200, json={"step": 1, "action": {"type": "done"}})
    client = httpx.Client(transport=httpx.MockTransport(respond), base_url="https://custom.invalid")
    monkeypatch.setattr(hosted, "_client", lambda *args: (client, "https://custom.invalid"))
    with hosted.Agent("test", api_key="fixture") as agent:
        assert agent.step(b"\x89PNG\r\n\x1a\n" + b"\0" * 8 + (120).to_bytes(4, "big") * 2).done
    assert "first_step" not in sent[0] and "screenshot" in sent[1]


def test_opened_session_remains_retryable_after_first_step_error(monkeypatch):
    paths = []
    def respond(request):
        paths.append(request.url.path)
        if len(paths) == 1:
            return httpx.Response(502, json={"error": {"message": "busy"}},
                                  headers={"X-Legato-Session-Id": "one"})
        return httpx.Response(200, json={"step": 1, "action": {"type": "done"}})
    client = httpx.Client(transport=httpx.MockTransport(respond), base_url=hosted.DEFAULT_BASE)
    monkeypatch.setattr(hosted, "_client", lambda *args: (client, hosted.DEFAULT_BASE))
    shot = b"\x89PNG\r\n\x1a\n" + b"\0" * 8 + (120).to_bytes(4, "big") * 2
    with hosted.Agent("test", api_key="fixture", first_step_on_open=True) as agent:
        with pytest.raises(hosted.LegatoError, match="502"):
            agent.step(shot)
        assert agent.steps == 0 and agent.session_id == "one"
        assert agent.step(shot).done
    assert paths == ["/api/v1/sessions", "/api/v1/sessions/one/step", "/api/v1/sessions/one"]


def test_uncertain_fused_response_does_not_retry_a_request_or_act(monkeypatch):
    paths = []
    def dropped(request):
        paths.append(request.url.path)
        raise httpx.ReadTimeout("simulated response loss", request=request)

    client = httpx.Client(transport=httpx.MockTransport(dropped), base_url=hosted.DEFAULT_BASE)
    monkeypatch.setattr(hosted, "_client", lambda *args: (client, hosted.DEFAULT_BASE))
    shot = b"\x89PNG\r\n\x1a\n" + b"\0" * 8 + (120).to_bytes(4, "big") * 2
    env = SimpleNamespace(observe=lambda: Obs(shot, 120, 120),
                          act=lambda _: pytest.fail("no action was delivered"))
    with pytest.raises(httpx.ReadTimeout):
        hosted.run("test", env=env, api_key="fixture", first_step_on_open=True)
    assert paths == ["/api/v1/sessions"]
