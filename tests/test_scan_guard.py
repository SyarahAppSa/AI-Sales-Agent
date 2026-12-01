from fastapi.testclient import TestClient
from helpers import otp_login

from mandoob import emergency as E
from mandoob.db import init_db, session_scope
from mandoob.models import DownloadAttempt, Notification
from mandoob.web.app import app

ADMIN = "admin@sayaraup.test"


def test_bot_probes_are_grouped_banned_and_unbannable():
    init_db()
    ip = {"x-forwarded-for": "1.2.3.4, 203.0.113.77"}  # آخر قيمة = ما رآه الوكيل
    with session_scope() as s:
        before = s.query(DownloadAttempt).count()
        nb = s.query(Notification).filter(Notification.title.like("🛡️ حُظر جهاز%")).count()
    with TestClient(app, follow_redirects=False) as bot:
        codes = [bot.get(f"/backup-{i}.zip", headers=ip).status_code for i in range(11)]
        assert codes[:10] == [404] * 10 and codes[10] == 403
        assert bot.get("/", headers=ip).status_code == 403          # محظور من كل الموقع
        assert bot.get("/healthz", headers=ip).status_code == 200   # فحص الصحة لا يتأثر
        assert bot.get("/", headers={"x-forwarded-for": "198.51.100.9"}).status_code != 403  # جهاز آخر طبيعي
    with session_scope() as s:
        assert s.query(DownloadAttempt).count() == before            # لا تُسجَّل كمحاولات تنزيل
        assert s.query(Notification).filter(Notification.title.like("🛡️ حُظر جهاز%")).count() > nb  # إشعار واحد للحظر
        row = next(x for x in E.scan_summary(s) if x["ip"] == "203.0.113.77")
        assert row["n"] >= 11 and row["banned"] and row["masked"] == "203.0.x.x" and "/backup-0.zip" in row["paths"]
    with TestClient(app) as adm:
        otp_login(adm, ADMIN, "admin")
        html = adm.get("/emergency").text
        assert "الفحص الآلي من الإنترنت" in html and "203.0.x.x" in html and "رفع الحظر" in html
        adm.post("/emergency/unban", data={"ip": "203.0.113.77"})
    E._load_bans(force=True)
    with TestClient(app, follow_redirects=False) as bot:
        assert bot.get("/", headers=ip).status_code != 403


def test_known_report_by_stranger_still_recorded_and_staff_never_banned(monkeypatch):
    from mandoob.config import settings
    monkeypatch.setattr(settings, "downloads_blocked", True)
    init_db()
    ip = {"x-forwarded-for": "203.0.113.88"}
    with session_scope() as s:
        before = s.query(DownloadAttempt).count()
    with TestClient(app, follow_redirects=False) as c:
        assert c.get("/companies.xlsx", headers=ip).status_code == 303   # تقرير حقيقي: يُمنع ويُسجّل كالسابق
    with session_scope() as s:
        assert s.query(DownloadAttempt).count() == before + 1
    with TestClient(app, follow_redirects=False) as adm:
        otp_login(adm, ADMIN, "admin")
        for i in range(15):
            adm.get(f"/no-such-page-{i}", headers=ip)
        assert adm.get("/", headers=ip).status_code == 200              # المسجّل لا يُحظر


def test_cloudflare_client_ip_preferred():
    sc = {"headers": [(b"x-forwarded-for", b"9.9.9.9, 172.71.1.1"), (b"cf-connecting-ip", b"203.0.113.5")]}
    assert E.client_ip(sc) == "203.0.113.5"
    assert E.client_ip({"headers": [(b"x-forwarded-for", b"9.9.9.9, 172.71.1.1")]}) == "172.71.1.1"
