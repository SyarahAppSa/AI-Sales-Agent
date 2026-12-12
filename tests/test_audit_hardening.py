"""فحص الاعتماد النهائي: مدخلات غير صالحة في فلاتر التقارير لا تُسقط الصفحة (لا 500)،
وقالب العرض يحمل رابط واتساب ورابط إلغاء الاشتراك دائمًا."""
from fastapi.testclient import TestClient

from mandoob.db import init_db
from mandoob.web.app import app
from mandoob import campaigns as CP
from tests.helpers import otp_login

ADMIN = "admin@sayaraup.test"


def test_offer_template_always_has_whatsapp_and_unsubscribe_links():
    unsub = "https://mandoob.live/u/SIGNEDTOKEN"
    for vip in (True, False):
        html = CP.render_campaign_html("مرحبًا\n\nنص العرض", "", "سيارة آب", "", unsub, vip=vip)
        assert f"wa.me/{CP.WA_NUMBER}" in html, "رابط واتساب مفقود"
        assert unsub in html and "إلغاء الاشتراك" in html, "رابط إلغاء الاشتراك مفقود"


def test_offers_report_tolerates_bad_date_and_int_filters():
    init_db()
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        for qs in ("from=abc", "from=2026-13-40", "to=not-a-date",
                   "from=2026-01-01&to=xx", "campaign=abc", "owner=--", "offer=x"):
            r = c.get(f"/offers-report?{qs}", follow_redirects=False)
            assert r.status_code == 200, (qs, r.status_code)
            x = c.get(f"/offers-report.xlsx?{qs}", follow_redirects=False)
            assert x.status_code == 200 and x.content[:2] == b"PK", (qs, x.status_code)
        # المدى السليم ما زال يعمل
        r = c.get("/offers-report?from=2026-01-01&to=2026-12-31", follow_redirects=False)
        assert r.status_code == 200


def test_daily_weekly_reports_tolerate_bad_day_param():
    init_db()
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        for path in ("/daily-report", "/weekly-report"):
            for bad in ("day=x", "day=2026-13-40", "day="):
                r = c.get(f"{path}?{bad}", follow_redirects=False)
                assert r.status_code == 200, (path, bad, r.status_code)
        for path in ("/daily-report.xlsx", "/weekly-report.xlsx"):
            for bad in ("day=x", "day=2026-99-99"):
                r = c.get(f"{path}?{bad}", follow_redirects=False)
                assert r.status_code == 200 and r.content[:2] == b"PK", (path, bad, r.status_code)
