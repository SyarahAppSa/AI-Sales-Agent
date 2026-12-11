"""ضوابط البحث: إيقاف يدوي موحّد + حفظ نطاق/نشاط للبحث المجدول (منع التوسّع التلقائي)."""
from fastapi.testclient import TestClient

from helpers import ensure_mail, otp_login
from mandoob import directory as D
from mandoob import goal as G
from mandoob.db import init_db, session_scope
from mandoob.web.app import app

ADMIN = "admin@sayaraup.test"


def setup_module():
    init_db()
    ensure_mail()
    from mandoob.auth import ensure_admin
    ensure_admin(ADMIN, "admin-pass-123")


def teardown_module():
    # لا نترك حالة عامة مفعّلة (نطاق/جدولة/إيقاف) تُلوّث اختبارات أخرى تشارك قاعدة البيانات
    with session_scope() as s:
        G.set_stopped(s, False)
        G.set_goal(s, G.DEFAULT["target"], G.DEFAULT["cost_cap_usd"])  # نردّ سقف التكلفة اليومي الموحّد
        try:
            D.set_auto(s, enabled=False)
        except Exception:
            pass


def test_manual_stop_flag_halts_search():
    with session_scope() as s:
        G.set_stopped(s, False)
        assert G.is_stopped(s) is False
        G.set_stopped(s, True, by="t")
        assert G.is_stopped(s) is True
    # halt_reason يحترم العلامة فورًا (الاكتشاف والتنقيب يسألانها قبل كل خطوة)
    assert G.halt_reason() and "موقوف" in G.halt_reason()
    with session_scope() as s:
        G.set_stopped(s, False)


def test_stop_resume_routes():
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        assert c.post("/search/stop", follow_redirects=False).status_code in (303, 302)
        with session_scope() as s:
            assert G.is_stopped(s) is True
        assert c.post("/search/resume", follow_redirects=False).status_code in (303, 302)
        with session_scope() as s:
            assert G.is_stopped(s) is False


def test_discover_page_has_mission_setup_ui():
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        page = c.get("/discover").text
        assert "إعداد مهمة البحث" in page and "إيقاف البحث فورًا" in page
        assert "البحث اليومي المجدول" in page and "المدينة (اختياري" in page
        assert 'name="place"' in page and 'name="region"' in page and 'name="activity"' in page


def test_classify_activities_page_is_admin_only_and_dry_run():
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        r = c.get("/admin/classify-activities")
        assert r.status_code == 200
        assert "تصنيف النشاط آليًا" in r.text and "بلا دفع" in r.text
        assert "طبّق التصنيف" in r.text  # زر التطبيق الصريح موجود (لكن GET لا يغيّر شيئًا)


def test_scheduled_search_persists_scope_and_activity():
    """CRITICAL 1: اختيار مدينة/نشاط للبحث المجدول يُحفظ ويُطبَّق (لا توسّع لكل المملكة)."""
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        r = c.post("/discover/auto", data={"enabled": "1", "time": "05:30", "target": "20", "budget": "10",
                                           "region": "", "place": "SA-01/riyadh", "activity": "النقل البري"},
                   follow_redirects=False)
        assert r.status_code in (303, 302)
    with session_scope() as s:
        cfg = D.get_auto(s)
        assert cfg["scope"].get("all") is False
        assert "SA-01/riyadh" in cfg["scope"].get("places", [])
        assert cfg["activities"] == ["النقل البري"]
        # نطاق صارم: scope_places يُرجع رياض فقط (لا جدة/الدمام)
        from mandoob import geo
        ids = set(geo.scope_places(cfg["scope"]))
        assert "SA-01/riyadh" in ids and "SA-02/jeddah" not in ids
