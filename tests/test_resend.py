"""اختبارات مزوّد Resend — نحاكي استدعاء الـ HTTP API دون إرسال فعلي."""
from __future__ import annotations

import json

import pytest

from mandoob.config import settings
from mandoob.mail.base import OutgoingEmail
from mandoob.mail.resend import API_URL, ResendProvider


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
        return box.get("resp") or _FakeResp(200, {"id": "msg-123"})

    monkeypatch.setattr("mandoob.mail.resend.httpx.post", fake_post)
    monkeypatch.setattr(settings, "resend_api_key", "RESENDKEY", raising=False)
    return box


def _msg(**kw):
    base = dict(from_addr="offers@send.mandoob.live", from_name="سيارة آب", to="info@acme.sa",
                subject="عرض", text="نص", html="<p>مرحبا <img src='cid:offerimg@syarahapp'></p>",
                reply_to="dheya@mandoob.live")
    base.update(kw)
    return OutgoingEmail(**base)


def test_send_success_builds_payload(captured):
    res = ResendProvider("offers@send.mandoob.live").send(_msg())
    assert res.accepted is True
    assert res.provider_message_id == "msg-123"
    assert captured["url"] == API_URL
    assert captured["headers"]["Authorization"] == "Bearer RESENDKEY"
    p = captured["payload"]
    assert p["from"] == "سيارة آب <offers@send.mandoob.live>"
    assert p["to"] == ["info@acme.sa"]
    assert p["reply_to"] == "dheya@mandoob.live"


def test_inline_image_embedded_via_content_id(captured):
    """الصورة المدمجة (CID) تُرسَل كمرفق بـ content_id مطابق لـ src=cid: فتظهر داخل الرسالة."""
    res = ResendProvider("x@send.mandoob.live").send(
        _msg(inline_image_bytes=b"\xff\xd8\xff", inline_image_mime="image/jpeg",
             inline_image_cid="offerimg@syarahapp"))
    assert res.accepted is True
    atts = captured["payload"]["attachments"]
    inline = [a for a in atts if a.get("content_id") == "offerimg@syarahapp"]
    assert len(inline) == 1
    assert inline[0]["content_type"] == "image/jpeg"
    assert inline[0]["content"]  # base64 غير فارغ
    assert inline[0]["filename"].endswith(".jpeg")


def test_regular_attachment_and_inline_coexist(captured):
    res = ResendProvider("x@send.mandoob.live").send(
        _msg(attachment_name="list.pdf", attachment_bytes=b"%PDF-1.4",
             inline_image_bytes=b"\xff\xd8\xff", inline_image_mime="image/jpeg",
             inline_image_cid="offerimg@syarahapp"))
    assert res.accepted is True
    atts = captured["payload"]["attachments"]
    assert any(a.get("filename") == "list.pdf" and "content_id" not in a for a in atts)
    assert any(a.get("content_id") == "offerimg@syarahapp" for a in atts)


def test_no_attachments_key_when_none(captured):
    ResendProvider("x@send.mandoob.live").send(_msg())
    assert "attachments" not in captured["payload"]


def test_missing_key_fails_clean(monkeypatch):
    monkeypatch.setattr(settings, "resend_api_key", "", raising=False)
    res = ResendProvider("x@send.mandoob.live").send(_msg())
    assert res.accepted is False
    assert "RESEND_API_KEY" in res.detail


def test_api_error_surfaces_detail(captured):
    captured["resp"] = _FakeResp(403, {"message": "The domain is not verified."})
    res = ResendProvider("x@send.mandoob.live").send(_msg())
    assert res.accepted is False
    assert "Resend 403" in res.detail
    assert "not verified" in res.detail
