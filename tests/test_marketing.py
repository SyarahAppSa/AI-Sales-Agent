"""مركز التسويق الذكي — اختبار منطق الذكاء التجاري والأهلية والتحليلات والمسار (قراءة فقط، المحرّك موقوف).

يتحقق من: التقسيم الحتمي، التقييم، الأهلية المُمتثِلة (الموافقة/الإيقاف/العميل الحالي)، عدّادات النظرة العامة،
وبوابة الصلاحية على صفحة /marketing. قاعدة الاختبار مشتركة فينظّف كل ما يُنشئه بعلامة مميّزة في الاسم."""
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from helpers import otp_login
from mandoob import marketing as MK
from mandoob.db import init_db, session_scope
from mandoob.models import Company, Consent, Contact, Setting, User
from mandoob.timeutil import now_utc
from mandoob.web.app import app

ADMIN = "admin@sayaraup.test"
TAG = "MKTTEST"          # بادئة اسم مميّزة لتنظيف الشركات التجريبية بدقّة
_ids: list[int] = []


def _co(s, name, **kw) -> Company:
    from mandoob.companies import normalize_name
    full = f"{TAG}-{name}"
    c = Company(name=full, name_norm=normalize_name(full)[:300], is_test=False)
    for k, v in kw.items():
        setattr(c, k, v)
    s.add(c)
    s.flush()
    _ids.append(c.id)
    return c


def setup_module():
    init_db()
    with session_scope() as s:
        new = _co(s, "جديد")                                   # new
        cont = _co(s, "متواصل", attempts_count=2, stage="contacted")  # contacted
        intr = _co(s, "مهتم", stage="interested")               # interested
        offr = _co(s, "عرض", stage="prospect", offer_sent_at=now_utc())   # offer_sent
        _co(s, "فائز", stage="won")                             # won
        _co(s, "حالي", is_existing_customer=True)               # existing
        _co(s, "موقوف", do_not_contact=True)                    # dnc
        # منشأة مؤهّلة للتواصل: بريد منشور + موافقة صالحة + ليست عميلًا حاليًا
        ok = _co(s, "مؤهل", website="https://mkttest.example")
        s.add(Contact(company_id=ok.id, kind="email", value="lead@mkttest.example",
                      source_url="https://mkttest.example", verified=True))
        s.add(Consent(company_id=ok.id, channel="email", basis="consent", granted=True))
        # منشأة لها بريد لكن بلا أساس تواصل ⇒ غير مؤهّلة عند اشتراط الموافقة
        noc = _co(s, "بلا-موافقة", website="https://mkttest.example")
        s.add(Contact(company_id=noc.id, kind="email", value="x@mkttest.example",
                      source_url="https://mkttest.example", verified=True))
        _ = (new, cont, intr, offr)


def teardown_module():
    from mandoob.db import engine
    with engine.begin() as cx:
        cx.exec_driver_sql("PRAGMA foreign_keys=OFF")
        if _ids:
            cx.execute(delete(Contact).where(Contact.company_id.in_(_ids)))
            cx.execute(delete(Consent).where(Consent.company_id.in_(_ids)))
            cx.execute(delete(Company).where(Company.id.in_(_ids)))
        cx.execute(delete(Setting).where(Setting.key == MK.SETTINGS_KEY))


def _by(s, name) -> Company:
    return s.scalar(select(Company).where(Company.name == f"{TAG}-{name}"))


def test_segment_classification_is_deterministic():
    with session_scope() as s:
        assert MK.segment(_by(s, "جديد")) == "new"
        assert MK.segment(_by(s, "متواصل")) == "contacted"
        assert MK.segment(_by(s, "مهتم")) == "interested"
        assert MK.segment(_by(s, "عرض")) == "offer_sent"
        assert MK.segment(_by(s, "فائز")) == "won"
        assert MK.segment(_by(s, "حالي")) == "existing"
        assert MK.segment(_by(s, "موقوف")) == "dnc"


def test_score_bands_order_by_segment():
    with session_scope() as s:
        won, _ = MK.score(_by(s, "فائز"))
        intr, _ = MK.score(_by(s, "مهتم"))
        new, _ = MK.score(_by(s, "جديد"))
        dnc, _ = MK.score(_by(s, "موقوف"))
        assert won == 100 and MK.score_band(won) == "high"
        assert intr >= new >= dnc
        assert dnc == 0 and MK.score_band(dnc) == "low"


def test_marketable_eligibility_rules():
    with session_scope() as s:
        ok, why = MK.marketable(s, _by(s, "مؤهل"))
        assert ok is True and why == "مؤهّل"
        # عميل حالي ⇒ لا حملة اكتساب
        assert MK.marketable(s, _by(s, "حالي"))[0] is False
        # موقوف التواصل ⇒ مُستبعد
        assert MK.marketable(s, _by(s, "موقوف"))[0] is False
        # لا بريد منشور ⇒ غير مؤهّل
        assert MK.marketable(s, _by(s, "جديد"))[0] is False
        # له بريد لكن بلا أساس تواصل ⇒ يُمنع ما دام اشتراط الموافقة مفعّلًا (الافتراضي)
        ok2, why2 = MK.marketable(s, _by(s, "بلا-موافقة"))
        assert ok2 is False and "أساس" in why2


def test_overview_and_segment_counts_cover_created_rows():
    with session_scope() as s:
        ov = MK.overview(s)
        assert ov["engine_on"] is False               # المحرّك موقوف افتراضيًا (لا إرسال/صرف)
        assert ov["total"] >= 9
        assert ov["existing"] >= 1 and ov["dnc"] >= 1 and ov["won"] >= 1
        assert ov["contactable_pool"] >= 1            # «مؤهل» و«بلا-موافقة» لهما بريد وليسا عملاء
        sc = MK.segment_counts(s)
        assert sc["new"] >= 1 and sc["contacted"] >= 1 and sc["interested"] >= 1
        assert sc["won"] >= 1 and sc["existing"] >= 1 and sc["dnc"] >= 1
        assert sum(sc.values()) == ov["total"]        # كل منشأة في شريحة واحدة بالضبط


def test_marketing_page_gate_and_settings_roundtrip():
    # صفحة إدارية: المالك يفتحها
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        r = c.get("/marketing")
        assert r.status_code == 200
        assert "مركز التسويق الذكي" in r.text and "المحرّك موقوف" in r.text
        # حفظ الإعدادات: رفع سقف البريد لا يبدأ إرسالًا، لكنه يُحفظ
        c.post("/marketing/settings", data={"master_on": "on", "email_daily_cap": "25",
                                            "ai_daily_cap_usd": "2.5", "holdout_pct": "15"},
               follow_redirects=False)
    with session_scope() as s:
        st = MK.settings(s)
        assert st["master_on"] is True and st["email_daily_cap"] == 25
        assert st["ai_daily_cap_usd"] == 2.5 and st["holdout_pct"] == 15


def test_marketing_page_blocked_for_staff_only_rep():
    # موظف بوابة الموظفين لا يصل صفحة الإدارة (تعتمد على جلسة إدارة)
    from mandoob.auth import hash_password
    import os
    email = "mkt.rep@mkttest.example"
    with session_scope() as s:
        if not s.scalar(select(User).where(User.email == email)):
            s.add(User(name="مندوب-تسويق", email=email, role="rep", profile="custom", scope="own",
                       perms={}, password_hash=hash_password(os.urandom(8).hex())))
    try:
        with TestClient(app) as c:
            otp_login(c, email, "staff")
            assert c.get("/marketing", follow_redirects=False).status_code in (302, 303, 307)
    finally:
        from mandoob.db import engine
        from mandoob.models import LoginCode
        with engine.begin() as cx:
            cx.exec_driver_sql("PRAGMA foreign_keys=OFF")
            uid = cx.execute(select(User.id).where(User.email == email)).scalar()
            if uid:
                cx.execute(delete(LoginCode).where(LoginCode.user_id == uid))
                cx.execute(delete(User).where(User.id == uid))
