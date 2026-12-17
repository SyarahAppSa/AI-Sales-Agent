"""إرسال عرض السعر بالبريد + ربط الرد بالعرض والموظف + «تقرير فريق المبيعات اليومي».

يغطّي مطالب الاختبار الصريحة: رد اليوم على عرض قديم يظهر للمدير، إعادة إرسال العرض لا تُضاعف العدّ،
وإنجاز المتابعة يزيلها من المتأخرات — بحسابَي موظفين ومدير. ويميّز الرد الفعلي عن الآلي والمرتد."""
import email
from datetime import timedelta
from email.message import EmailMessage

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from helpers import otp_login
from mandoob import customer_mail as CM
from mandoob import reports
from mandoob.auth import hash_password
from mandoob.db import init_db, session_scope
from mandoob.models import Company, CustomerMail, Doc, DocItem, DocLog, Task, User
from mandoob.timeutil import now_utc, riyadh_today
from mandoob.web.app import app

ADMIN = "admin@sayaraup.test"
SENT: list = []


class FakeSMTP:
    def __init__(self, host):
        self.host = host

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, u, p):
        assert u == "syarahapp@mandoob.live"

    def send_message(self, m):
        SENT.append(m)


@pytest.fixture(autouse=True)
def fakes(monkeypatch):
    SENT.clear()
    monkeypatch.setattr(CM, "_smtp", lambda h: FakeSMTP(h))
    monkeypatch.setattr(CM, "connect", lambda a, p: ({"smtp_host": "smtppro.zoho.com", "imap_host": "imappro.zoho.com"}, ""))
    monkeypatch.setattr(CM, "_append_sent", lambda *a: None)


def _user(s, name, email, role="rep", team=None):
    u = s.scalar(select(User).where(User.email == email))
    if u is None:
        u = User(name=name, email=email, role=role, scope="all" if role != "rep" else "own",
                 active=True, password_hash=hash_password("x"), team=team)
        s.add(u)
    u.active = True
    s.flush()
    return u


def _company(s, name, owner_id):
    c = Company(name=name, name_norm=name, data_status="complete", owner_id=owner_id)
    s.add(c)
    s.flush()
    return c


def _issued_quote(s, company, by_user):
    d = Doc(kind="quote", status="issued", lang="ar", company_id=company.id, number=reports_next(s),
            party={"name_ar": company.name, "email": "buyer@cm.sa"}, created_by=by_user.id,
            created_by_name=by_user.name, issued_by_name=by_user.name, issued_at=now_utc(), fields={})
    s.add(d)
    s.flush()
    s.add(DocItem(doc_id=d.id, position=0, data={"product": "اشتراك الباقة", "qty": 10, "unit_price": 25}))
    s.flush()
    return d


def reports_next(s):
    from mandoob.docs import next_number
    return next_number(s, "quote")


def _reply_bytes(from_addr, subject, mid, in_reply_to, extra_headers=None):
    m = EmailMessage()
    m["From"] = from_addr
    m["To"] = "syarahapp@mandoob.live"
    m["Subject"] = subject
    m["Message-ID"] = mid
    m["In-Reply-To"] = in_reply_to
    m["Date"] = email.utils.formatdate()
    for k, v in (extra_headers or {}).items():
        m[k] = v
    m.set_content("شكرًا، نود المتابعة.")
    return m.as_bytes()


def test_auto_reply_detection():
    assert CM.is_auto_reply(email.message_from_string("Subject: Re: عرض\n\nشكرًا"))  is False
    assert CM.is_auto_reply(email.message_from_string("Subject: رد تلقائي: خارج المكتب\n\n."))
    assert CM.is_auto_reply(email.message_from_string("Auto-Submitted: auto-replied\nSubject: x\n\n."))
    assert CM.is_auto_reply(email.message_from_string("Subject: Automatic reply: Out of Office\n\n."))


def test_send_quote_flow_and_manager_daily_report(monkeypatch):
    init_db()
    today = riyadh_today()
    with session_scope() as s:
        TEAM = "فريق-الاختبار-اليومي"  # فريق فريد ليُقصر التقرير على هؤلاء الثلاثة فقط
        mgr = _user(s, "مدير المبيعات", "mgr@sayaraup.test", role="manager", team=TEAM)
        emp1 = _user(s, "موظف واحد", "emp1@sayaraup.test", team=TEAM)
        emp2 = _user(s, "موظف اثنان", "emp2@sayaraup.test", team=TEAM)
        co1 = _company(s, "عميل إمب١", emp1.id)
        co2 = _company(s, "عميل إمب٢", emp2.id)
        q1 = _issued_quote(s, co1, emp1)
        q2 = _issued_quote(s, co2, emp2)
        emp1_id, emp2_id, mgr_id = emp1.id, emp2.id, mgr.id
        co1_id, co2_id, q1_id, q2_id = co1.id, co2.id, q1.id, q2.id
        q1_num, q2_num = q1.number, q2.number
        CM.save_connection(s, "syarahapp@mandoob.live", "سيارة آب", "app-pass-123", mgr)

    # عرض q1 أُرسل قبل 3 أيام من emp1 (عرض «قديم») — ثم يرد العميل اليوم
    with session_scope() as s:
        emp1 = s.get(User, emp1_id)
        out1 = CM.send(s, emp1, "buyer@cm.sa", "", f"عرض سعر #{q1_num}", "مرفق العرض", [], company_id=co1_id,
                       doc_id=q1_id, from_name=emp1.name)
        out1.at = now_utc() - timedelta(days=3)
        q1_mid = out1.message_id
        assert out1.from_name == "موظف واحد" and out1.doc_id == q1_id

    # إعادة إرسال q2 من emp2 مرتين اليوم (نفس العرض) — يجب أن يُعدّ عرضًا واحدًا
    with session_scope() as s:
        emp2 = s.get(User, emp2_id)
        a = CM.send(s, emp2, "buyer2@cm.sa", "", f"عرض سعر #{q2_num}", "مرفق", [], company_id=co2_id, doc_id=q2_id, from_name=emp2.name)
        b = CM.send(s, emp2, "buyer2@cm.sa", "", f"عرض سعر #{q2_num} (إعادة)", "تذكير", [], company_id=co2_id, doc_id=q2_id, from_name=emp2.name)
        q2_mid_a, q2_mid_b = a.message_id, b.message_id

    # ردود اليوم: رد فعلي على العرض القديم q1، ورد آلي + رد مرتد على q2 (يُستبعدان)
    monkeypatch.setattr(CM, "_imap", lambda h: _FakeIMAP(h, {
        10: _reply_bytes("محمد <buyer@cm.sa>", f"Re: عرض سعر #{q1_num}", "<r1@cm.sa>", q1_mid),
        11: _reply_bytes("buyer2@cm.sa", "رد تلقائي: خارج المكتب", "<auto@cm.sa>", q2_mid_a,
                         {"Auto-Submitted": "auto-replied"}),
        12: _reply_bytes("mailer-daemon@cm.sa", "Undeliverable: عرض سعر", "<bounce@cm.sa>", q2_mid_b),
    }))
    assert CM.sync()["new"] == 3
    with session_scope() as s:
        r1 = s.scalar(select(CustomerMail).where(CustomerMail.message_id == "<r1@cm.sa>"))
        assert r1.direction == "in" and r1.status == "received" and r1.doc_id == q1_id and r1.company_id == co1_id
        auto = s.scalar(select(CustomerMail).where(CustomerMail.message_id == "<auto@cm.sa>"))
        assert auto.status == "auto"  # رد آلي مميّز
        bounce = s.scalar(select(CustomerMail).where(CustomerMail.message_id == "<bounce@cm.sa>"))
        assert bounce.status == "bounced"  # تعذّر التسليم مميّز

    # متابعة متأخرة لـ emp1 على co1 (قبل يومين)
    with session_scope() as s:
        s.add(Task(company_id=co1_id, owner_id=emp1_id, kind="call", title="متابعة — عميل إمب١",
                   due_at=now_utc() - timedelta(days=2), status="open"))

    # تقرير المدير اليومي
    with session_scope() as s:
        mgr = s.get(User, mgr_id)
        rep = reports.sales_daily(s, mgr, today)
        byemp = {r["emp"].id: r for r in rep["rows"]}
        assert emp1_id in byemp and emp2_id in byemp  # صف لكل موظف ولو بصفر
        # emp1: لم يرسل عرضًا اليوم، لكن وصله رد اليوم على عرض قديم + متابعة متأخرة
        assert byemp[emp1_id]["quotes_sent"] == 0
        assert byemp[emp1_id]["replies_count"] == 1
        assert byemp[emp1_id]["replies"][0]["number"] == q1_num  # الرد مربوط بالعرض القديم
        assert byemp[emp1_id]["overdue_count"] == 1
        # emp2: أعاد إرسال نفس العرض مرتين اليوم = عرض واحد، والرد الآلي/المرتد لا يُحتسبان ردًّا
        assert byemp[emp2_id]["quotes_sent"] == 1
        assert byemp[emp2_id]["quotes"][0]["count"] == 2  # يظهر في السجل أنه أُعيد
        assert byemp[emp2_id]["replies_count"] == 0
        assert rep["totals"]["quotes"] == 1 and rep["totals"]["replies"] == 1 and rep["totals"]["overdue"] == 1
        task_id = byemp[emp1_id]["overdue"][0]["task"].id

    # إنجاز المتابعة يزيلها من المتأخرات
    with TestClient(app) as cl:
        otp_login(cl, ADMIN, "admin")
        page = cl.get("/sales-daily").text
        assert "تقرير فريق المبيعات اليومي" in page and "موظف واحد" in page and "موظف اثنان" in page
        cl.post(f"/tasks/{task_id}/done", data={"note": "تم التواصل"}, follow_redirects=True)
    with session_scope() as s:
        mgr = s.get(User, mgr_id)
        rep2 = reports.sales_daily(s, mgr, today)
        byemp2 = {r["emp"].id: r for r in rep2["rows"]}
        assert byemp2[emp1_id]["overdue_count"] == 0  # أُزيلت بعد الإنجاز
        assert rep2["totals"]["overdue"] == 0


def test_send_quote_route_preview_confirm_and_log():
    init_db()
    with session_scope() as s:
        mgr = _user(s, "مدير", "mgr2@sayaraup.test", role="manager")
        co = _company(s, "عميل العرض", mgr.id)
        q = _issued_quote(s, co, mgr)
        qid, qnum = q.id, q.number
        CM.save_connection(s, "syarahapp@mandoob.live", "سيارة آب", "app-pass-123", mgr)
    with TestClient(app) as cl:
        otp_login(cl, ADMIN, "admin")
        form = cl.get(f"/quotes/{qid}/send").text
        assert "إرسال عرض السعر" in form and "buyer@cm.sa" in form and "معاينة ثم إرسال" in form
        prev = cl.post(f"/quotes/{qid}/send", data={"to": "buyer@cm.sa", "cc": "", "subject": f"عرض #{qnum}",
                                                    "body": "مرفق العرض"}, follow_redirects=True).text
        assert "معاينة قبل الإرسال" in prev and f"عرض-سعر-{qnum}.pdf" in prev and "تأكيد الإرسال الآن" in prev
        r = cl.post(f"/quotes/{qid}/send", data={"to": "buyer@cm.sa", "cc": "", "subject": f"عرض #{qnum}",
                                                 "body": "مرفق العرض", "confirm": "1"}, follow_redirects=True)
        assert "أُرسل عرض السعر" in r.text
        m = SENT[-1]
        assert "syarahapp@mandoob.live" in m["From"] and m["Reply-To"]  # اسم الموظف + Reply-To للمنصة
        names = [p.get_filename() for p in m.iter_attachments()]
        assert any(n and "عرض-سعر" in n and n.endswith(".pdf") for n in names)  # عرض PDF مرفق تلقائيًا
    with session_scope() as s:
        out = s.scalar(select(CustomerMail).where(CustomerMail.doc_id == qid, CustomerMail.direction == "out"))
        assert out and out.status == "sent"
        assert s.scalar(select(DocLog).where(DocLog.doc_id == qid, DocLog.action == "send")) is not None
        # PDF صالح
        from mandoob.web.app import _quote_pdf
        name, data = _quote_pdf(s, s.get(Doc, qid))
        assert data[:5] == b"%PDF-" and name.endswith(".pdf")


class _FakeIMAP:
    def __init__(self, host, msgs):
        self.msgs = msgs

    def login(self, u, p):
        pass

    def select(self, box, readonly=False):
        return "OK", [b"1"]

    def response(self, k):
        return k, [b"999"]

    def uid(self, cmd, *args):
        if cmd == "search":
            return "OK", [" ".join(str(u) for u in self.msgs).encode()]
        return "OK", [(b"1 (BODY[] {n}", self.msgs[int(args[0])]), b")"]

    def logout(self):
        pass
