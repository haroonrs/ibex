import base64
import os
from io import BytesIO

from fastapi.testclient import TestClient
from PIL import Image

import ibex_api.modules.ad_studio.backend.main as main
from ibex_api.modules.ad_studio.agents import flyer_agent


def _png_b64():
    buf = BytesIO()
    Image.new("RGB", (20, 20), (10, 20, 30)).save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode()


def _fake_image(*_args, **_kwargs):
    return Image.new("RGB", (1024, 1280), (240, 120, 30))


def _setup(monkeypatch, tmp_path, calls):
    monkeypatch.setattr(main, "_STATIC_DIR", str(tmp_path))
    monkeypatch.setattr(main, "_image_models", lambda: {"models": [{"id": "gpt-image-1"}], "default": "gpt-image-1"})

    def fake_edit(prompt, images, model, aspect=None):
        calls.append(("edit", prompt, [n for n, _ in images], model))
        return _fake_image()

    def fake_generate(prompt, model, aspect=None):
        calls.append(("generate", prompt, [], model))
        return _fake_image()

    monkeypatch.setattr(flyer_agent, "edit_with_model", fake_edit)
    monkeypatch.setattr(flyer_agent, "generate_with_model", fake_generate)
    return TestClient(main.app)


def test_prompt_only_uses_text_to_image_word_for_word(monkeypatch, tmp_path):
    calls = []
    client = _setup(monkeypatch, tmp_path, calls)
    r = client.post("/generate-from-prompt", json={"prompt": "A calm beach at dawn", "image_model": "gpt-image-1"})
    body = r.json()
    assert r.status_code == 200 and body["success"] and body["template"] == "generic"
    assert calls == [("generate", "A calm beach at dawn", [], "gpt-image-1")]
    saved = tmp_path / os.path.basename(body["clean_image_url"])
    assert Image.open(saved).size == (1080, 1350)
    assert body["references"] == []


def test_attachments_go_to_the_edits_endpoint_listed_after_the_prompt(monkeypatch, tmp_path):
    calls = []
    client = _setup(monkeypatch, tmp_path, calls)
    r = client.post("/generate-from-prompt", json={
        "prompt": "Put the logo top-left and the QR bottom-right",
        "attachments": [{"name": "logo.png", "data": _png_b64()}, {"name": "qr.png", "data": _png_b64()}],
        "image_model": "gpt-image-1",
    })
    body = r.json()
    assert r.status_code == 200 and body["success"]
    kind, prompt, names, model = calls[0]
    assert kind == "edit" and names == ["logo.png", "qr.png"] and model == "gpt-image-1"
    assert prompt.startswith("Put the logo top-left and the QR bottom-right\n\nAttached reference images")
    assert "1. logo.png" in prompt and "2. qr.png" in prompt
    assert body["references"] == ["logo.png", "qr.png"]


def test_empty_prompt_and_bad_attachment_are_400(monkeypatch, tmp_path):
    client = _setup(monkeypatch, tmp_path, [])
    assert client.post("/generate-from-prompt", json={"prompt": "  "}).status_code == 400
    r = client.post("/generate-from-prompt", json={"prompt": "x", "attachments": [{"name": "a.png", "data": "!!"}]})
    assert r.status_code == 400 and "could not be read" in r.json()["error"]


def test_unknown_model_is_rejected(monkeypatch, tmp_path):
    client = _setup(monkeypatch, tmp_path, [])
    r = client.post("/generate-from-prompt", json={"prompt": "x", "image_model": "nope"})
    assert r.status_code == 400 and "not available" in r.json()["error"]
