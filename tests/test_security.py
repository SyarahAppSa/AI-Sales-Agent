"""مركز الرقابة والأمن الرقمي — اختبار المحرّك والمسارات من مداخل التطبيق الحقيقية.

يُجري تدفّق اعتماد الأجهزة المعتدل (أول جهاز تلقائي، الجديد يُعلَّق ثم يُعتمد)، وإلغاء الجلسات الفوري،
والإيقاف/إعادة التفعيل، والصلاحيات الأمنية، وتحليل بصمة المتصفح. ينظّف ما ينشئه (قاعدة الاختبار مشتركة)."""
import os

from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from helpers import ensure_mail, last_code_for, otp_login
from mandoob import security as SEC
from mandoob.db import init_db, session_scope
from mandoob.models import KnownDevice, LoginSession, Notification, SecurityEvent, User
from mandoob.web.app import app

ADMIN = "admin@sayaraup.test"
REP = "sec.rep@syarahapp.test"
OFFICER = "sec.officer@syarahapp.test"


def setup_module():
    init_db()
    ensure_mail()
    with session_scope() as s:
        from mandoob.auth import hash_password
        from mandoob.permissions import PROFILES
        for email, perms in ((REP, dict(PROFILES["sales_rep"]["perms"])),
                             (OFFICER, {"security_center": True, "approve_devices": True,
                                        "suspend_accounts": True, "view_security_log": True,
                                        "manage_security_policy": True})):
            if not s.scalar(select(User).where(User.email == email)):
                s.add(User(name=f"أمن-{email}", email=email, role="rep", profile="custom", scope="own",
                           perms=perms, password_hash=hash_password(os.urandom(8).hex())))


def teardown_module():
    from mandoob.db import engine
    from mandoob.models import LoginCode
    with session_scope() as s:
        ids = [r[0] for r in s.execute(select(User.id).where(User.email.in_((REP, OFFICER))))]
    with engine.begin() as cx:   # قاعدة الاختبار مشتركة: ننظّف بإيقاف فحص المفاتيح الأجنبية مؤقتًا
        cx.exec_driver_sql("PRAGMA foreign_keys=OFF")
        for tbl, col, vals in ((SecurityEvent, "user_id", ids), (LoginSession, "user_id", ids),
                               (KnownDevice, "user_id", ids), (Notification, "user_id", ids),
                               (LoginCode, "user_id", ids), (User, "id", ids)):
            if vals:
                cx.execute(delete(tbl).where(getattr(tbl, col).in_(vals)))
        cx.execute(delete(Notification).where(Notification.body.like("%السجل الأمني%")))
        cx.execute(delete(SecurityEvent).where(SecurityEvent.detail.like("%syarahapp.test%")))


def _verify(client, email, portal):
    """دخول يدوي يعيد استجابة التحقق (دون افتراض الوجهة) — للحالات التي قد تُعلَّق."""
    base = "/portal/login" if portal == "staff" else "/admin/login"
    client.post(f"{base}/request", data={"email": email}, follow_redirects=False)
    code = last_code_for(email)
    return client.post(f"{base}/verify", data={"code": code}, follow_redirects=False)


def test_parse_ua_matrix():
    assert SEC.parse_ua("x Windows NT 10.0 x Chrome/120 Safari")["os"] == "Windows"
    i = SEC.parse_ua("x (iPhone; CPU iPhone OS 17_0 like Mac OS X) Version/17 Mobile Safari")
    assert i["os"] == "iOS" and i["device_type"] == "mobile" and i["browser"] == "Safari"
    assert SEC.parse_ua("x (Linux; Android 14; Pixel) Chrome/120 Mobile Safari")["os"] == "Android"
    assert SEC.parse_ua("")["os"] == "غير معروف"


def test_moderate_device_approval_then_session_revocation():
    """المعتدل: أول جهاز تلقائي؛ جهاز ثانٍ يُعلَّق؛ بعد الاعتماد يدخل؛ وإلغاء الجلسة يقطع الوصول فورًا."""
    prev = os.environ.get("SECURITY_DEVICE_MODE")
    os.environ["SECURITY_DEVICE_MODE"] = "moderate"
    try:
        # الجهاز الأول (c1): أول جهاز للموظف ⇒ اعتماد تلقائي ⇒ دخول ناجح
        with TestClient(app) as c1:
            r = _verify(c1, REP, "staff")
            assert r.headers["location"] == "/portal", r.headers
            assert c1.get("/portal", follow_redirects=False).status_code == 200

            # الجهاز الثاني (c2، كوكي did مختلف): يُعلَّق بانتظار الاعتماد ⇒ لا يدخل
            with TestClient(app) as c2:
                r2 = _verify(c2, REP, "staff")
                assert r2.headers["location"] == "/portal/login"
                assert c2.get("/portal", follow_redirects=False).headers["location"] == "/portal/login"

            # جهاز معلّق مُسجَّل + حدث مرتفع
            with session_scope() as s:
                uid = s.scalar(select(User.id).where(User.email == REP))
                pend = list(s.scalars(select(KnownDevice).where(KnownDevice.user_id == uid,
                                                                KnownDevice.trusted.is_(False),
                                                                KnownDevice.blocked.is_(False))))
                assert len(pend) == 1
                ev = s.scalar(select(SecurityEvent).where(SecurityEvent.user_id == uid,
                                                          SecurityEvent.kind == "login_new_device_held")
                              .order_by(SecurityEvent.id.desc()))
                assert ev is not None and ev.severity == "high"
                officer = s.scalar(select(User).where(User.email == OFFICER))
                SEC.approve_device(s, pend[0].id, officer)   # الإدارة تعتمد الجهاز
            with session_scope() as s:                        # صار الجهاز معتمدًا
                assert s.get(KnownDevice, pend[0].id).trusted is True

            # إلغاء الجلسة الفوري على الجهاز الأول: ينقطع وصوله
            with session_scope() as s:
                uid = s.scalar(select(User.id).where(User.email == REP))
                ls = s.scalar(select(LoginSession).where(LoginSession.user_id == uid,
                                                         LoginSession.status == "active")
                              .order_by(LoginSession.id.asc()))
                officer = s.scalar(select(User).where(User.email == OFFICER))
                assert SEC.end_session(s, ls.sid, officer) is True
            assert c1.get("/portal", follow_redirects=False).headers["location"] == "/portal/login"
    finally:
        if prev is None:
            os.environ.pop("SECURITY_DEVICE_MODE", None)
        else:
            os.environ["SECURITY_DEVICE_MODE"] = prev


def test_logout_all_and_suspend_reactivate():
    with TestClient(app) as c:
        otp_login(c, REP, "staff")
        assert c.get("/portal", follow_redirects=False).status_code == 200
        with session_scope() as s:
            rep = s.scalar(select(User).where(User.email == REP))
            officer = s.scalar(select(User).where(User.email == OFFICER))
            SEC.logout_all(s, rep, officer)        # إنهاء كل الجلسات ⇒ رفع session_version
        assert c.get("/portal", follow_redirects=False).headers["location"] == "/portal/login"

    with TestClient(app) as c:
        otp_login(c, REP, "staff")
        with session_scope() as s:
            rep = s.scalar(select(User).where(User.email == REP))
            officer = s.scalar(select(User).where(User.email == OFFICER))
            SEC.suspend(s, rep, officer)           # إيقاف فوري
            assert rep.active is False
        assert c.get("/portal", follow_redirects=False).headers["location"] == "/portal/login"
    with session_scope() as s:                      # إعادة التفعيل حتى لا نلوّث بقية الاختبارات
        rep = s.scalar(select(User).where(User.email == REP))
        officer = s.scalar(select(User).where(User.email == OFFICER))
        SEC.reactivate(s, rep, officer)
        assert rep.active is True


def test_security_center_permission_gate_and_feed():
    # موظف بلا صلاحية أمنية ⇒ لا يملك حتى بوابة الإدارة: يُعاد لتسجيل دخول الإدارة (ليس 200)
    with TestClient(app) as c:
        otp_login(c, REP, "staff")
        assert c.get("/security", follow_redirects=False).status_code in (302, 303, 307)
    # المالك (admin) ⇒ يفتح المركز + feed.json يعمل
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        assert c.get("/security").status_code == 200
        j = c.get("/security/feed.json").json()
        assert "counts" in j and "online" in j


def test_hint_endpoint_records_for_staff_only():
    with TestClient(app) as c:
        otp_login(c, REP, "staff")
        before = _count_kind("screenshot_hint")
        assert c.post("/security/hint", data={"kind": "screenshot", "page": "/portal"}).json()["ok"] is True
        assert _count_kind("screenshot_hint") == before + 1
    # المالك مُستثنى من مؤشرات التصوير
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        before = _count_kind("screenshot_hint")
        c.post("/security/hint", data={"kind": "screenshot"})
        assert _count_kind("screenshot_hint") == before


def _count_kind(kind):
    with session_scope() as s:
        from sqlalchemy import func
        return s.scalar(select(func.count(SecurityEvent.id)).where(SecurityEvent.kind == kind)) or 0


def test_policy_roundtrip_and_auto_action_off_default():
    with session_scope() as s:
        p = SEC.set_policy(s, {"device_mode": "moderate", "auto_action": "off"}, by="tester")
        assert p["device_mode"] == "moderate" and p["auto_action"] == "off"
        # auto_action off ⇒ لا إيقاف تلقائي حتى على حدث حرج (نقرأ الكائن الحيّ، فالتغيير لم يُحفظ بعد)
        rep = s.scalar(select(User).where(User.email == REP))
        SEC.record(s, "revoked_session_use", "critical", user=rep, notify=False)
        assert rep.active is True
        # تفعيل الإيقاف التلقائي للحرجة ⇒ مخالفة حرجة توقف الحساب؛ وإجراء إداري لا يوقف أحدًا
        SEC.set_policy(s, {"auto_action": "critical"}, by="tester")
        SEC.record(s, "suspend", "high", user=rep, actor_name="إدارة", notify=False)  # إجراء إداري: لا يُفعّل الإيقاف
        assert rep.active is True
        SEC.record(s, "revoked_session_use", "critical", user=rep, notify=False)      # مخالفة حرجة: يُوقف
        assert rep.active is False
        SEC.set_policy(s, {"auto_action": "off"}, by="tester")
        SEC.reactivate(s, rep, rep)   # إعادة التفعيل حتى لا نلوّث بقية الاختبارات
        assert rep.active is True
