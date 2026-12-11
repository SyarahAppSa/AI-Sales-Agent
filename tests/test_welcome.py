"""احتفال أول دخول يومي: يظهر مرّة واحدة لكل جلسة في اليوم (بتوقيت الرياض)،
بعبارة تتبدّل خلال الأسبوع، وزر حسب الدور، والاسم الأول فقط، دون كسر احتفال الإنجازات."""
from fastapi.testclient import TestClient

from helpers import otp_login
from mandoob.db import init_db, session_scope
from mandoob.models import User
from mandoob.timeutil import now_utc, to_riyadh
from mandoob.web.app import _WELCOME_PHRASES, app

ADMIN = "admin@sayaraup.test"
REP = "welcome.rep@syarahapp.test"


def setup_module():
    init_db()
    with session_scope() as s:
        rep = s.query(User).filter(User.email == REP).first()
        if rep is None:
            rep = User(name="سارة أحمد", email=REP, role="rep", active=True, password_hash="x")
            s.add(rep)


def _expected(variant, first):
    idx = to_riyadh(now_utc()).weekday() % 7
    return _WELCOME_PHRASES[variant][idx].replace("{n}", first)


def test_manager_sees_welcome_once_with_team_button():
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        with session_scope() as s:                                  # الأدمن يُنشأ عند الإقلاع؛ نضبط اسمه هنا
            s.query(User).filter(User.email == ADMIN).first().name = "خالد العتيبي"
        html = c.get("/").text
        assert 'id="wlc"' in html                                   # ظهر الاحتفال
        assert 'data-first="خالد"' in html                          # الاسم الأول فقط
        assert _expected("manager", "خالد") in html                 # عبارة المدير حسب اليوم
        assert "شوف فريقك" in html and 'data-href="/team-activity"' in html
        # المرة الثانية في نفس الجلسة واليوم: لا يظهر
        assert 'id="wlc"' not in c.get("/").text


def test_rep_sees_employee_welcome_once():
    with TestClient(app) as c:
        otp_login(c, REP, "staff")
        html = c.get("/portal").text
        assert 'id="wlc"' in html
        assert 'data-first="سارة"' in html
        assert _expected("rep", "سارة") in html
        assert "خلّنا نبدأ" in html and 'data-href=""' in html      # الموظف: الزر يُغلق فقط
        assert 'id="wlc"' not in c.get("/portal").text


def test_welcome_does_not_replace_milestone_celebration_class():
    # احتفال الإنجازات يستخدم id="cele"؛ احتفال الدخول يستخدم id="wlc" — لا تضارب
    with TestClient(app) as c:
        otp_login(c, REP, "staff")
        html = c.get("/portal").text
        assert 'id="wlc"' in html and 'class="wlc"' in html
