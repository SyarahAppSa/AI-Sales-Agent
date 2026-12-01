"""«أنا لست روبوتًا»: الكود يصل بعد نجاح التحقق فقط، ويُرفض بلا تحقق أو بتحقق منتهي، وإعادة الإرسال تتطلب تحققًا جديدًا."""
from fastapi.testclient import TestClient
from helpers import ensure_mail, last_code_for
from sqlalchemy import select

from mandoob import captcha
from mandoob.auth import hash_password
from mandoob.config import settings
from mandoob.db import init_db, session_scope
from mandoob.models import LoginCode, User
from mandoob.web.app import app

REP = "captcha.rep@x.test"


def _setup(monkeypatch):
    init_db()
    ensure_mail()
    monkeypatch.setattr(settings, "recaptcha_site_key", "site-key-test")
    monkeypatch.setattr(settings, "recaptcha_secret", "secret-test")
    monkeypatch.setattr(settings, "public_base_url", "https://mandoob.live")
    with session_scope() as s:
        if not s.scalar(select(User).where(User.email == REP)):
            s.add(User(name="موظف تجريبي للتحقق", email=REP, role="rep", scope="own", active=True,
                       password_hash=hash_password("x-not-used-123")))
    used = set()

    def fake_post(data):  # يحاكي Google: رمز «ok-*» صالح لمرة واحدة، «old» منتهي
        t = data["response"]
        assert data["secret"] == "secret-test"
        if t == "old" or t in used:
            return {"success": False, "error-codes": ["timeout-or-duplicate"]}
        if t.startswith("ok-"):
            used.add(t)
            return {"success": True, "hostname": "mandoob.live"}
        return {"success": False, "error-codes": ["invalid-input-response"]}
    monkeypatch.setattr(captcha, "_post", fake_post)


def _codes(email):
    with session_scope() as s:
        u = s.scalar(select(User).where(User.email == email))
        return s.query(LoginCode).filter(LoginCode.user_id == u.id).count()


def test_login_page_shows_checkbox_between_email_and_button(monkeypatch):
    _setup(monkeypatch)
    with TestClient(app) as c:
        h = c.get("/portal/login").text
        assert h.index('name="email"') < h.index('class="g-recaptcha"') < h.index("إرسال كود الدخول")
        assert 'data-sitekey="site-key-test"' in h and "recaptcha/api.js?hl=ar" in h
        assert 'class="g-recaptcha"' in c.get("/admin/login").text


def test_server_refuses_without_or_with_expired_check_and_sends_after_success(monkeypatch):
    _setup(monkeypatch)
    n0 = _codes(REP)
    with TestClient(app) as c:
        # ١) بلا تحقق: يُرفض ولا يُنشأ كود، ويبقى البريد مكتوبًا
        h = c.post("/portal/login/request", data={"email": REP}).text
        assert "يرجى تأكيد «أنا لست روبوتًا»" in h and f'value="{REP}"' in h and _codes(REP) == n0
        # ٢) تحقق منتهي الصلاحية: الرسالة المطلوبة ولا كود
        h = c.post("/portal/login/request", data={"email": REP, "g-recaptcha-response": "old"}).text
        assert "انتهت صلاحية التحقق، يرجى المحاولة مرة أخرى" in h and f'value="{REP}"' in h and _codes(REP) == n0
        # ٣) تحقق مزوّر: يُرفض
        c.post("/portal/login/request", data={"email": REP, "g-recaptcha-response": "fake"})
        assert _codes(REP) == n0
        # ٤) تحقق ناجح: يصل الكود إلى البريد ويدخل الموظف
        c.post("/portal/login/request", data={"email": REP, "g-recaptcha-response": "ok-1"})
        assert _codes(REP) == n0 + 1
        code = last_code_for(REP)
        assert code
        # ٥) إعادة الإرسال بنفس رمز التحقق القديم: تُرفض (مرة واحدة فقط)
        with session_scope() as s:  # تجاوز مهلة إعادة الإرسال للاختبار
            u = s.scalar(select(User).where(User.email == REP))
            from datetime import timedelta
            for lc in s.scalars(select(LoginCode).where(LoginCode.user_id == u.id)):
                lc.created_at = lc.created_at - timedelta(minutes=2)
        h = c.post("/portal/login/request", data={"email": REP, "g-recaptcha-response": "ok-1"}).text
        assert "انتهت صلاحية التحقق" in h and _codes(REP) == n0 + 1
        r = c.post("/portal/login/verify", data={"code": code}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/portal"


def test_google_unreachable_fails_closed_and_disabled_without_keys(monkeypatch):
    _setup(monkeypatch)
    def boom(data):
        raise TimeoutError
    monkeypatch.setattr(captcha, "_post", boom)
    assert captcha.check("ok-x") == captcha.MSG_DOWN
    monkeypatch.setattr(settings, "recaptcha_secret", "")
    assert captcha.check("") is None  # بلا مفاتيح: الميزة غير مفعّلة والدخول كما هو
