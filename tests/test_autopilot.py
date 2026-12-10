"""الوكيل المشرف — اختبار فتح الأهلية (أساس البريد التجاري المنشور)، القمع/التقرير، الإيقاف، والصفحة.

يثبت أن تسجيل أساس التواصل يحوّل الشركات ذات البريد الموثّق إلى مؤهّلة، وأن زر «إيقاف المحرك» يطفئ كل شيء."""
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from helpers import ensure_mail, otp_login
from mandoob import autopilot as AP
from mandoob import marketing as MK
from mandoob.companies import normalize_name
from mandoob.db import init_db, session_scope
from mandoob.models import (Company, Consent, Contact, MarketingCampaign, Setting, Suppression, User)
from mandoob.web.app import app

ADMIN = "admin@sayaraup.test"
TAG = "APTEST"
DOM = "aptest.example"
_cids: list[int] = []


def _co(s, name, email):
    full = f"{TAG}-{name}"
    c = Company(name=full, name_norm=normalize_name(full)[:300], is_test=False, website=f"https://{DOM}")
    s.add(c)
    s.flush()
    _cids.append(c.id)
    s.add(Contact(company_id=c.id, kind="email", value=email, source_url=f"https://{DOM}", verified=True))
    return c


def setup_module():
    init_db()
    ensure_mail()
    from mandoob.auth import ensure_admin
    ensure_admin(ADMIN, "admin-pass-123")
    with session_scope() as s:
        _co(s, "ألف", f"a@{DOM}")
        _co(s, "باء", f"b@{DOM}")
        _co(s, "جيم", f"c@{DOM}")


def teardown_module():
    from mandoob.db import engine
    with engine.begin() as cx:
        cx.exec_driver_sql("PRAGMA foreign_keys=OFF")
        if _cids:
            cx.execute(delete(Suppression).where(Suppression.company_id.in_(_cids)))
            cx.execute(delete(Consent).where(Consent.company_id.in_(_cids)))
            cx.execute(delete(Contact).where(Contact.company_id.in_(_cids)))
            cx.execute(delete(Company).where(Company.id.in_(_cids)))
        cx.execute(delete(Setting).where(Setting.key == MK.SETTINGS_KEY))


def test_grant_published_bases_unlocks_eligibility():
    with session_scope() as s:
        # قبل: لا موافقة ⇒ غير مؤهّلين (require_explicit_consent افتراضيًا True)
        before = AP.eligible_count(s)
        c = s.scalar(select(Company).where(Company.name == f"{TAG}-ألف"))
        from mandoob import campaigns as CM
        ok0, _why, _e = CM.eligibility(s, c)
        assert ok0 is False
        n = AP.grant_published_bases(s, 1000)
        assert n >= 3
        after = AP.eligible_count(s)
        assert after >= before + 3
        ok1, _why, _e = CM.eligibility(s, s.scalar(select(Company).where(Company.name == f"{TAG}-ألف")))
        assert ok1 is True                      # صار مؤهّلًا بعد تسجيل أساس البريد المنشور


def test_grant_skips_suppressed_and_optout():
    with session_scope() as s:
        c = s.scalar(select(Company).where(Company.name == f"{TAG}-باء"))
        # نحاكي إلغاء اشتراك سابق على هذا البريد
        s.add(Suppression(kind="email", value=f"b@{DOM}", channel="email", reason="test", company_id=c.id))
        s.flush()
        from mandoob import campaigns as CM
        ok, _why, _e = CM.eligibility(s, c)
        assert ok is False                      # قائمة الإيقاف تمنعه رغم وجود أساس


def test_metrics_shapes():
    with session_scope() as s:
        AP.grant_published_bases(s, 1000)
        m = AP.metrics(s)
        for k in ("discovered_today", "verified_email", "eligible", "sent_total", "by_activity", "by_city",
                  "cost_today_usd"):
            assert k in m
        assert isinstance(m["by_activity"], list) and isinstance(m["eligible"], int)


def test_stop_engine_turns_everything_off():
    with session_scope() as s:
        MK.set_settings(s, {"auto_mode": True, "master_on": True, "email_daily_cap": 50}, by="t")
        camp = MarketingCampaign(name=f"{TAG}-c", status="sending", total=1)
        s.add(camp)
        s.flush()
        cid = camp.id
        AP.stop_engine(s, by="t")
        st = AP.settings(s)
        assert st["auto_mode"] is False and st["master_on"] is False
        assert s.get(MarketingCampaign, cid).status == "paused"
        s.delete(s.get(MarketingCampaign, cid))


def test_tick_grants_only_when_auto_on():
    with session_scope() as s:
        MK.set_settings(s, {"auto_mode": False}, by="t")
    assert AP.tick()["granted"] == 0
    with session_scope() as s:
        MK.set_settings(s, {"auto_mode": True}, by="t")
    AP.tick()  # لا يرمي؛ قد يمنح 0 إن سُجّلت كل الأسس مسبقًا
    with session_scope() as s:
        MK.set_settings(s, {"auto_mode": False}, by="t")


def test_supervisor_page_renders():
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        r = c.get("/marketing/supervisor")
        assert r.status_code == 200 and "تقرير الوكيل المشرف" in r.text
        assert c.get("/marketing/supervisor/feed.json").json().get("m") is not None
        # زر الإيقاف يعمل
        assert c.post("/marketing/engine/stop", follow_redirects=False).status_code == 303
