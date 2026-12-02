import io
import json
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from legato import hosted
from legato.env import Obs


@pytest.mark.parametrize("model", [None, "example/desktop"])
@pytest.mark.parametrize("entry", ["agent", "run"])
def test_hosted_model_is_sent_only_when_opening_a_named_session(monkeypatch, model, entry):
    requests = []
    def respond(request):
        assert request.headers["Authorization"] == "Bearer fixture"
        requests.append((request.url.path, json.loads(request.content) if request.content else None))
        if request.url.path == "/api/v1/sessions":
            return httpx.Response(200, json={"session_id": "one"})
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
        with hosted.Agent("test", "fixture", "https://example.invalid/api", 5, 120, **options) as agent:
            assert agent.step(shot).done
    else:
        env = SimpleNamespace(observe=lambda: Obs(shot, 120, 100))
        assert hosted.run("test", env=env, api_key="fixture", base_url="https://example.invalid/api",
                          max_steps=5, **options).done

    assert [path for path, _ in requests] == ["/api/v1/sessions", "/api/v1/sessions/one/step", "/api/v1/sessions/one"]
    assert requests[0][1] == {"task": "test", "screen": {"width": 120, "height": 100}, "max_steps": 5, **options}
    assert "model" not in requests[1][1]
    assert len(clients) == 1 and clients[0].is_closed
