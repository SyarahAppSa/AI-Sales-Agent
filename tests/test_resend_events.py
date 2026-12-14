"""أحداث Resend: التحقّق من توقيع Svix، تطبيق الأحداث على MarketingSend، والتجميع."""
import base64
import hashlib
import hmac
import json
import time

from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from mandoob.db import init_db, session_scope
from mandoob.models import Company, MarketingCampaign, MarketingSend, Suppression
from mandoob.normalize import normalize_name
from mandoob.timeutil import now_utc
from mandoob import campaigns as CM
from mandoob.mail.resend_events import verify_signature, apply_event
from mandoob.web.app import app

SECRET = "whsec_" + base64.b64encode(b"super-secret-key-0123456789").decode()
_cids: list[int] = []


def _sign(body: bytes, msg_id="msg_1", ts=None):
    ts = str(ts or int(time.time()))
    key = base64.b64decode(SECRET[len("whsec_"):])
    signed = b"%s.%s.%s" % (msg_id.encode(), ts.encode(), body)
    sig = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    return {"svix-id": msg_id, "svix-timestamp": ts, "svix-signature": f"v1,{sig}"}


def setup_module():
    init_db()
    with session_scope() as s:
        c = Company(name="رسند-عميل", name_norm=normalize_name("رسند-عميل")[:300], is_test=False)
        s.add(c)
        s.flush()
        _cids.append(c.id)
        camp = MarketingCampaign(name="rz-حملة", subject="عرض", body="نص", status="sending")
        s.add(camp)
        s.flush()
        send = MarketingSend(campaign_id=camp.id, company_id=c.id, company_name="رسند-عميل",
                             email="rz@example.test", status="sent", provider_message_id="re_abc123",
                             sent_at=now_utc())
        s.add(send)
        s.flush()
        globals()["_camp_id"] = camp.id


def teardown_module():
    from mandoob.db import engine
    with engine.begin() as cx:
        cx.exec_driver_sql("PRAGMA foreign_keys=OFF")
        if _cids:
            cx.execute(delete(MarketingSend).where(MarketingSend.company_id.in_(_cids)))
            cx.execute(delete(Suppression).where(Suppression.company_id.in_(_cids)))
            cx.execute(delete(Company).where(Company.id.in_(_cids)))


def _evt(etype, **data):
    return {"type": etype, "created_at": "2026-12-14T10:00:00.000Z",
            "data": {"email_id": "re_abc123", "to": ["rz@example.test"], **data}}


def test_signature_valid_invalid_and_replay():
    body = json.dumps(_evt("email.opened")).encode()
    assert verify_signature(body, _sign(body), SECRET) is True
    # توقيع خاطئ
    bad = _sign(body); bad["svix-signature"] = "v1,AAAA"
    assert verify_signature(body, bad, SECRET) is False
    # طابع زمني قديم (إعادة تشغيل)
    old = _sign(body, ts=int(time.time()) - 9999)
    assert verify_signature(body, old, SECRET) is False
    # سرّ خاطئ
    assert verify_signature(body, _sign(body), "whsec_" + base64.b64encode(b"other").decode()) is False


def test_apply_delivered_opened_clicked():
    with session_scope() as s:
        assert apply_event(s, _evt("email.delivered")) == "delivered"
        assert apply_event(s, _evt("email.opened")) == "opened"
        assert apply_event(s, _evt("email.opened")) == "opened"   # فتح ثانٍ يزيد العدّاد
        assert apply_event(s, _evt("email.clicked")) == "clicked"
    with session_scope() as s:
        send = s.scalar(select(MarketingSend).where(MarketingSend.provider_message_id == "re_abc123"))
        assert send.status == "delivered" and send.delivered_at is not None
        assert send.opened_at is not None and send.open_count == 2
        assert send.clicked_at is not None and send.click_count == 1


def test_apply_bounce_suppresses_email():
    with session_scope() as s:
        assert apply_event(s, _evt("email.bounced")) == "bounced"
    with session_scope() as s:
        send = s.scalar(select(MarketingSend).where(MarketingSend.provider_message_id == "re_abc123"))
        assert send.status == "failed" and send.bounced_at is not None
        sup = s.scalar(select(Suppression).where(Suppression.value == "rz@example.test",
                                                 Suppression.channel == "email"))
        assert sup is not None and sup.source == "bounce"


def test_unknown_event_and_no_match():
    with session_scope() as s:
        assert apply_event(s, _evt("email.scheduled")) == "ignored"
        ev = _evt("email.opened"); ev["data"]["email_id"] = "re_nope"
        assert apply_event(s, ev) == "no_match"


def test_engagement_aggregate():
    with session_scope() as s:
        e = CM.engagement(s, globals()["_camp_id"])
        assert e["sent"] >= 1 and e["opened"] >= 1 and e["clicked"] >= 1
        assert 0 <= e["open_rate"] <= 100


def test_webhook_route_rejects_bad_signature():
    with TestClient(app) as c:
        body = json.dumps(_evt("email.opened")).encode()
        r = c.post("/webhooks/resend", content=body, headers={"svix-id": "x", "svix-timestamp": "1", "svix-signature": "v1,bad"})
        assert r.status_code == 401
