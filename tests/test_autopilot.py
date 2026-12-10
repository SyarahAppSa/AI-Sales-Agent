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
_camp_ids: list[int] = []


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
    from mandoob.models import MarketingSend
    with engine.begin() as cx:
        cx.exec_driver_sql("PRAGMA foreign_keys=OFF")
        if _camp_ids:
            cx.execute(delete(MarketingSend).where(MarketingSend.campaign_id.in_(_camp_ids)))
            cx.execute(delete(MarketingCampaign).where(MarketingCampaign.id.in_(_camp_ids)))
        if _cids:
            cx.execute(delete(MarketingSend).where(MarketingSend.company_id.in_(_cids)))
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


# ---------------------------------------------------------------- التشغيل الذاتي والقالب والاشتراك

def test_ap_settings_persist():
    """الإصلاح الجوهري: auto_mode/daily_target وقالب العرض يُحفظون فعلًا (كانوا يُسقَطون)."""
    with session_scope() as s:
        AP.set_settings(s, {"auto_mode": True, "daily_target": 25}, by="t")
    with session_scope() as s:
        st = AP.settings(s)
        assert st["auto_mode"] is True and st["daily_target"] == 25
        AP.set_settings(s, {"auto_mode": False}, by="t")


def test_offer_template_roundtrip():
    with session_scope() as s:
        AP.set_offer_template(s, "عرض سيارة آب لـ {الشركة}", "مرحبًا فريق {الشركة}، لدينا عرض.", 0, by="t")
    with session_scope() as s:
        t = AP.offer_template(s)
        assert t["subject"] and t["body"] and AP.template_ready(s) is True


def test_orchestrate_builds_draft_then_launches_when_gated_open():
    with session_scope() as s:
        _co(s, "اوركا", f"ork1@{DOM}")
        _co(s, "اوركب", f"ork2@{DOM}")
        s.flush()
        AP.grant_published_bases(s, 5000)
        AP.set_offer_template(s, "عرض سيارة آب لـ {الشركة}", "مرحبًا فريق {الشركة}، لدينا عرض مميّز.", 0, by="t")
        AP.set_settings(s, {"daily_target": 5}, by="t")
        # المحرّك موقوف + سقف صفر ⇒ تُبنى مسودّة ولا تُطلق
        MK.set_settings(s, {"master_on": False, "email_daily_cap": 0}, by="t")
        o = AP.orchestrate(s)
        camp = AP.todays_auto_campaign(s)
        assert camp is not None
        _camp_ids.append(camp.id)
        assert o["attached"] >= 2 and camp.status == "draft"
        assert o["launched"] is False and o["blocker"]
        # رفع المحرّك والسقف ⇒ تُطلق فعلًا
        MK.set_settings(s, {"master_on": True, "email_daily_cap": 50}, by="t")
        o2 = AP.orchestrate(s)
        assert o2["launched"] is True
        assert AP.todays_auto_campaign(s).status == "sending"
        MK.set_settings(s, {"master_on": False, "email_daily_cap": 0}, by="t")


def test_auto_candidates_exclude_prior_offered():
    from mandoob.timeutil import now_utc
    with session_scope() as s:
        c = _co(s, "سبقعرضه", f"prior@{DOM}")
        s.flush()
        AP.grant_published_bases(s, 5000)
        ids_before = set(AP._auto_candidate_ids(s, 5000))
        assert c.id in ids_before
        c.offer_sent_at = now_utc()
        s.flush()
        ids_after = set(AP._auto_candidate_ids(s, 5000))
        assert c.id not in ids_after        # لا يُستهدف من سبق إرسال عرض له


def test_subscribe_new_creates_eligible_record():
    from mandoob import campaigns as CM
    with session_scope() as s:
        ok, _msg = AP.subscribe(s, "newbiz@subco.example", "شركة مشتركة", "تأجير سيارات", "الرياض")
        assert ok
        c = s.scalar(select(Company).join(Contact, Contact.company_id == Company.id)
                     .where(Contact.value == "newbiz@subco.example"))
        assert c is not None
        _cids.append(c.id)
        okc, _why, email = CM.eligibility(s, c)
        assert okc is True and email == "newbiz@subco.example"


def test_subscribe_existing_flips_consent_and_lifts_suppression():
    from mandoob import campaigns as CM
    with session_scope() as s:
        c = s.scalar(select(Company).where(Company.name == f"{TAG}-جيم"))
        s.add(Consent(company_id=c.id, channel="email", basis="explicit", granted=False, evidence="سحب"))
        s.add(Suppression(kind="email", value=f"c@{DOM}", channel="email", reason="t", company_id=c.id))
        s.flush()
        ok, _ = AP.subscribe(s, f"c@{DOM}", "جيم")
        assert ok
        okc, _why, _e = CM.eligibility(s, c)
        assert okc is True                  # الموافقة أصبحت ممنوحة وأُزيل الإيقاف


def test_report_text_gated_on_auto_mode():
    with session_scope() as s:
        AP.set_settings(s, {"auto_mode": False}, by="t")
        assert AP.report_text(s) is None            # صامت ما لم يُفعّل التشغيل الذاتي
    with session_scope() as s:
        AP.set_settings(s, {"auto_mode": True}, by="t")
    with session_scope() as s:
        txt = AP.report_text(s, "daily")
        assert txt and "الوكيل المشرف" in txt
        AP.set_settings(s, {"auto_mode": False}, by="t")


def test_subscribe_route_public():
    with TestClient(app) as cl:
        assert cl.get("/subscribe").status_code == 200
        r = cl.post("/subscribe", data={"email": "routed@rt.example", "company_name": "راوت"},
                    follow_redirects=False)
        assert r.status_code == 200 and "تم" in r.text
    with session_scope() as s:
        c = s.scalar(select(Company).join(Contact, Contact.company_id == Company.id)
                     .where(Contact.value == "routed@rt.example"))
        assert c is not None
        _cids.append(c.id)


def test_metrics_marketable_and_breakdown():
    """المقاييس تميّز القابل للتسويق عن البريد الموثّق، وتفصيل الأهلية يُرجع سببًا لكل شركة."""
    with session_scope() as s:
        m = AP.metrics(s)
        assert "marketable" in m and "customers_with_email" in m
        assert m["verified_email"] >= m["marketable"] >= m["eligible"]
        # حالة السطر = حالة marketable()
        bd = AP.breakdown(s, "marketable")
        assert bd["bucket"] == "marketable" and bd["total"] >= 1
        for r in bd["rows"]:
            assert (r["reason"] == "مؤهّل") == r["eligible"]
        # شركة جديدة بلا موافقة ⇒ قابلة للتسويق لكن غير مؤهّلة بسبب غياب الأساس
        fresh = _co(s, "دال-بريك", f"brk@{DOM}")
        s.flush()
        bd2 = AP.breakdown(s, "marketable")
        row = next(r for r in bd2["rows"] if r["id"] == fresh.id)
        assert not row["eligible"] and ("أساس" in row["reason"] or "موافقة" in row["reason"])
        # منح موافقة ⇒ تظهر مؤهّلة في bucket=eligible
        s.add(Consent(company_id=fresh.id, channel="email", basis="explicit", granted=True))
        s.flush()
        elig = AP.breakdown(s, "eligible")
        assert any(r["id"] == fresh.id and r["eligible"] for r in elig["rows"])


def test_supervisor_breakdown_page_renders():
    """صفحة تفصيل الأهلية تُصيّر لكل التصنيفات بصلاحية المدير."""
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        for b in ("marketable", "verified_email", "eligible", "customers", "no_activity"):
            r = c.get(f"/marketing/supervisor/breakdown?bucket={b}")
            assert r.status_code == 200 and "الشركات خلف الرقم" in r.text
        assert "قابل للتسويق" in c.get("/marketing/supervisor").text
