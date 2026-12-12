"""صلاحيات أقسام مدير القسم: يبدأ مغلقًا، المالك يمنح ما يراه، والفرض على الخادم (ليس إخفاء القائمة فقط)."""
from starlette.testclient import TestClient

from mandoob.db import init_db, session_scope
from mandoob.models import User
from mandoob.web.app import app
from mandoob.auth import hash_password
from tests.helpers import otp_login

ADMIN = "owner.sec@x.example"
MGR = "mgr.sec@x.example"


def _user(email, role, perms=None):
    init_db()
    with session_scope() as s:
        u = s.query(User).filter_by(email=email).first()
        if u is None:
            u = User(name=email.split("@")[0], email=email, role=role, password_hash=hash_password("x"),
                     profile="custom", scope="all", active=True)
            s.add(u)
        u.role, u.active, u.perms = role, True, (perms or {})
        s.flush()


def test_owner_sees_everything():
    _user(ADMIN, "admin")
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        for path in ("/marketing", "/crm", "/signals", "/ai-costs", "/staff", "/settings"):
            assert c.get(path, follow_redirects=False).status_code == 200, path
        html = c.get("/").text
        assert 'href="/crm"' in html and "مركز التسويق الذكي" in html


def test_closed_manager_is_blocked_but_reaches_dashboard():
    _user(MGR, "manager", perms={})  # مغلق تمامًا
    with TestClient(app) as c:
        otp_login(c, MGR, "admin")
        # اللوحة متاحة دائمًا
        assert c.get("/", follow_redirects=False).status_code == 200
        # الأقسام محجوبة على الخادم: يُعاد توجيهه للوحة
        for path in ("/marketing", "/crm", "/signals", "/ai-costs", "/staff", "/settings", "/companies"):
            r = c.get(path, follow_redirects=False)
            assert r.status_code == 303 and r.headers["location"] == "/", (path, r.status_code)
        # ولا تظهر روابطها في القائمة
        html = c.get("/").text
        assert 'href="/crm"' not in html and "مركز التسويق الذكي" not in html and 'href="/staff"' not in html


def test_granted_manager_sees_only_granted_sections():
    _user(MGR, "manager", perms={"sec_crm": True, "marketing_center": True})
    with TestClient(app) as c:
        otp_login(c, MGR, "admin")
        assert c.get("/crm", follow_redirects=False).status_code == 200
        assert c.get("/marketing", follow_redirects=False).status_code == 200
        # قسم لم يُمنح يبقى محجوبًا
        assert c.get("/staff", follow_redirects=False).status_code == 303
        assert c.get("/signals", follow_redirects=False).status_code == 303
        html = c.get("/").text
        assert 'href="/crm"' in html and "مركز التسويق الذكي" in html
        assert 'href="/staff"' not in html
