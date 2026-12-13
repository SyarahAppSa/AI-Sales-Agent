"""المُرسِل الرسمي «سيارة آب <syarahapp@mandoob.live>»: الاعتماد الآمن (اختبار الدخول قبل التفعيل)،
بوّابة منع الإرسال من عنوان غير معتمد، وتنبيه لوحة الإدارة."""
import smtplib
import types

from fastapi.testclient import TestClient

from helpers import otp_login
from mandoob.db import init_db, session_scope
from mandoob.models import MailAccount, Notification, User
from mandoob.sender import (APPROVED_ADDR, APPROVED_NAME, customer_send_block,
                            is_approved, looks_like_send_auth_failure)
from mandoob.web.app import app

ADMIN = "admin@sayaraup.test"


def teardown_module():
    """إعادة البريد إلى صندوق التجربة حتى لا يحاول بقية الاختبارات الإرسال عبر SMTP حقيقي."""
    with session_scope() as s:
        for a in s.query(MailAccount).all():
            s.delete(a)
        s.add(MailAccount(provider="sandbox", sender_address="sales@sayaraup.test",
                          sender_name="سيارة آب", active=True))


def _fake_smtp(ok_pass):
    class FakeSMTP:
        def __init__(self, host, port, context=None, timeout=None):
            if host != "smtp.zoho.com":
                raise OSError("unreachable")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def login(self, u, p):
            if p != ok_pass:
                raise smtplib.SMTPAuthenticationError(535, b"bad")
    return FakeSMTP


# ---------------------------------------------------------------- وحدات

def test_is_approved_and_block_reason():
    good = types.SimpleNamespace(sender_address="SyarahApp@Mandoob.Live")
    bad = types.SimpleNamespace(sender_address="dheya@mandoob.live")
    assert is_approved(good) and not is_approved(bad)
    assert customer_send_block(good) is None
    assert customer_send_block(None)
    assert APPROVED_ADDR in customer_send_block(bad)
    # نطاق التسويق الموثّق على Resend معتمد أيضًا؛ عنوان عشوائي يبقى ممنوعًا
    resend = types.SimpleNamespace(sender_address="Offers@Send.Mandoob.Live")
    assert is_approved(resend) and customer_send_block(resend) is None
    other = types.SimpleNamespace(sender_address="random@elsewhere.com")
    assert not is_approved(other) and customer_send_block(other)


def test_auth_failure_detection():
    assert looks_like_send_auth_failure("Resend 403: domain not verified")
    assert looks_like_send_auth_failure("535 authentication failed")
    assert not looks_like_send_auth_failure("رفض العميل الاستلام")


# ---------------------------------------------------------------- الاعتماد الآمن عبر الصفحة

def test_adopt_activates_only_after_successful_login(monkeypatch):
    from mandoob.mail import smtp as M
    init_db()
    with session_scope() as s:                       # حساب حالي نشط بعنوان غير معتمد (مثل الوضع الحقيقي)
        for a in s.query(MailAccount).all():
            s.delete(a)
        s.add(MailAccount(provider="sandbox", sender_address="dheya@mandoob.live", sender_name="سيارة آب", active=True))
    monkeypatch.setattr(M.smtplib, "SMTP_SSL", _fake_smtp("Zoho-App-Pass"))
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        # كلمة سر خاطئة: لا يتغيّر شيء، ويبقى الحساب القديم نشطًا (لا قفل للدخول)
        r = c.post("/mail/adopt-syarah", data={"password": "wrong"}, follow_redirects=True)
        assert "لم يُعتمد العنوان ولم يتغيّر شيء" in r.text
        with session_scope() as s:
            act = s.query(MailAccount).filter_by(active=True).one()
            assert act.sender_address == "dheya@mandoob.live"
        # كلمة سر صحيحة: يُعتمد العنوان الرسمي ويُعطّل غيره، وتُضبط الردود، ولا تظهر كلمة السر
        r = c.post("/mail/adopt-syarah", data={"password": "Zoho-App-Pass"}, follow_redirects=True)
        assert APPROVED_ADDR in r.text and "Zoho-App-Pass" not in r.text
        with session_scope() as s:
            act = s.query(MailAccount).filter_by(active=True).one()
            assert is_approved(act) and act.sender_name == APPROVED_NAME
            assert act.reply_mailbox == APPROVED_ADDR and act.smtp_host == "smtp.zoho.com"
            assert "Zoho-App-Pass" not in (act.smtp_password_enc or "")
            assert s.query(MailAccount).filter_by(active=True).count() == 1


def test_dashboard_banner_until_approved(monkeypatch):
    from mandoob.mail import smtp as M
    init_db()
    with session_scope() as s:
        for a in s.query(MailAccount).all():
            s.delete(a)
        s.add(MailAccount(provider="sandbox", sender_address="dheya@mandoob.live", sender_name="سيارة آب", active=True))
    monkeypatch.setattr(M.smtplib, "SMTP_SSL", _fake_smtp("Zoho-App-Pass"))
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        assert "غير مُعتمد بعد" in c.get("/").text               # تنبيه ظاهر في لوحة الإدارة
        c.post("/mail/adopt-syarah", data={"password": "Zoho-App-Pass"}, follow_redirects=True)
        assert "غير مُعتمد بعد" not in c.get("/").text           # اختفى بعد الاعتماد
