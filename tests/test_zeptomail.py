"""اختبارات مزوّد Zoho ZeptoMail — نحاكي استدعاء الـ HTTP API دون إرسال فعلي."""
from __future__ import annotations

import json

import pytest

from mandoob.config import settings
from mandoob.mail.base import OutgoingEmail
from mandoob.mail.zeptomail import DEFAULT_API_URL, ZeptoMailProvider


class _FakeResp:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body
        self.content = json.dumps(body).encode()
        self.text = json.dumps(body)

    def json(self):
        return self._body


@pytest.fixture
def captured(monkeypatch):
    box = {}

    def fake_post(url, headers=None, json=None, timeout=None):  # noqa: A002
        box["url"] = url
        box["headers"] = headers
        box["payload"] = json
        return box.get("resp") or _FakeResp(201, {"request_id": "req-123", "message": "OK"})

    monkeypatch.setattr("mandoob.mail.zeptomail.httpx.post", fake_post)
    return box


def _msg(**kw):
    base = dict(from_addr="offers@mandoob.live", from_name="سيارة آب", to="info@acme.sa",
                subject="عرض", text="نص", html="<p>مرحبا <img src='cid:offerimg@syarahapp'></p>",
                reply_to="syarahapp@mandoob.live")
    base.update(kw)
    return OutgoingEmail(**base)


def test_send_success_builds_payload(captured, monkeypatch):
    monkeypatch.setattr(settings, "zeptomail_token", "SECRETTOKEN", raising=False)
    monkeypatch.setattr(settings, "zeptomail_api_url", "", raising=False)
    res = ZeptoMailProvider("offers@mandoob.live").send(_msg())
    assert res.accepted is True
    assert res.provider_message_id == "req-123"
    assert captured["url"] == DEFAULT_API_URL
    assert captured["headers"]["Authorization"] == "Zoho-enczapikey SECRETTOKEN"
    p = captured["payload"]
    assert p["from"] == {"address": "offers@mandoob.live", "name": "سيارة آب"}
    assert p["to"] == [{"email_address": {"address": "info@acme.sa"}}]
    assert p["subject"] == "عرض" and p["htmlbody"].startswith("<p>")
    assert p["reply_to"] == [{"address": "syarahapp@mandoob.live"}]


def test_inline_image_included(captured, monkeypatch):
    monkeypatch.setattr(settings, "zeptomail_token", "T", raising=False)
    monkeypatch.setattr(settings, "zeptomail_api_url", "", raising=False)
    res = ZeptoMailProvider("x@mandoob.live").send(
        _msg(inline_image_bytes=b"\xff\xd8\xff", inline_image_mime="image/jpeg",
             inline_image_cid="offerimg@syarahapp"))
    assert res.accepted is True
    imgs = captured["payload"]["inline_images"]
    assert len(imgs) == 1
    assert imgs[0]["cid"] == "offerimg@syarahapp"
    assert imgs[0]["mime_type"] == "image/jpeg"
    assert imgs[0]["content"]  # base64 غير فارغ


def test_token_prefix_not_doubled(captured, monkeypatch):
    monkeypatch.setattr(settings, "zeptomail_token", "Zoho-enczapikey ALREADY", raising=False)
    monkeypatch.setattr(settings, "zeptomail_api_url", "", raising=False)
    ZeptoMailProvider("x@mandoob.live").send(_msg())
    assert captured["headers"]["Authorization"] == "Zoho-enczapikey ALREADY"


def test_custom_api_url(captured, monkeypatch):
    monkeypatch.setattr(settings, "zeptomail_token", "T", raising=False)
    monkeypatch.setattr(settings, "zeptomail_api_url", "https://api.zeptomail.sa/v1.1/email", raising=False)
    ZeptoMailProvider("x@mandoob.live").send(_msg())
    assert captured["url"] == "https://api.zeptomail.sa/v1.1/email"


def test_missing_token_fails_clean(monkeypatch):
    monkeypatch.setattr(settings, "zeptomail_token", "", raising=False)
    res = ZeptoMailProvider("x@mandoob.live").send(_msg())
    assert res.accepted is False
    assert "ZEPTOMAIL_TOKEN" in res.detail


def test_sealed_account_token_preferred_over_env(captured, monkeypatch):
    from types import SimpleNamespace

    from mandoob.secretbox import seal
    monkeypatch.setattr(settings, "zeptomail_token", "ENVTOKEN", raising=False)
    monkeypatch.setattr(settings, "zeptomail_api_url", "", raising=False)
    acct = SimpleNamespace(smtp_password_enc=seal("SEALEDTOKEN"))
    ZeptoMailProvider("x@mandoob.live", acct).send(_msg())
    assert captured["headers"]["Authorization"] == "Zoho-enczapikey SEALEDTOKEN"


def test_api_error_surfaces_detail(captured, monkeypatch):
    monkeypatch.setattr(settings, "zeptomail_token", "T", raising=False)
    monkeypatch.setattr(settings, "zeptomail_api_url", "", raising=False)
    captured["resp"] = _FakeResp(400, {"error": {"message": "domain not verified", "sub_code": "SM_101"}})
    res = ZeptoMailProvider("x@mandoob.live").send(_msg())
    assert res.accepted is False
    assert "ZeptoMail 400" in res.detail
    assert "domain not verified" in res.detail


def test_api_error_includes_detail_messages(captured, monkeypatch):
    """403 مع details متعددة (مثل تجاوز الحد التجريبي) يُظهر السبب الدقيق لا «Request Denied» وحدها."""
    monkeypatch.setattr(settings, "zeptomail_token", "T", raising=False)
    monkeypatch.setattr(settings, "zeptomail_api_url", "", raising=False)
    captured["resp"] = _FakeResp(403, {"error": {"message": "Request Denied", "details": [
        {"code": "SM_133", "message": "Trial mail sending limit exceeded"},
        {"code": "SMI_115", "message": "Per day limit exhausted, try after some time."}]}})
    res = ZeptoMailProvider("x@mandoob.live").send(_msg())
    assert res.accepted is False
    assert "ZeptoMail 403" in res.detail
    assert "Trial mail sending limit exceeded" in res.detail and "Per day limit exhausted" in res.detail
