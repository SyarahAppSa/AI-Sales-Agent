"""العقود وعروض الأسعار: الإنشاء من عميل أو يدويًا، البنود، الإجماليات، الإصدار والترقيم، الطباعة، والصلاحيات في الخادم."""
from fastapi.testclient import TestClient
from helpers import otp_login
from sqlalchemy import select

from mandoob import docs
from mandoob.auth import hash_password
from mandoob.db import init_db, session_scope
from mandoob.models import Company, Doc, DocItem, DocLog, User
from mandoob.web.app import app

ADMIN = "admin@sayaraup.test"


def _mk_rep(email, perms):
    with session_scope() as s:
        u = s.scalar(select(User).where(User.email == email))
        if u is None:
            u = User(name="موظف مستندات", email=email, role="rep", scope="own", active=True,
                     password_hash=hash_password("x"))
            s.add(u)
        u.active = True
        u.perms = perms
        s.flush()
        return u.id


def test_totals_and_number_sequence():
    assert docs.quote_totals([{"qty": 9, "unit_price": 25}, {"qty": 9, "unit_price": 0}]) == \
        {"items": [{"qty": 9.0, "unit_price": 25.0, "line_total": 225.0}, {"qty": 9.0, "unit_price": 0.0, "line_total": 0.0}],
         "subtotal": 225.0, "vat": 33.75, "total": 258.75}
    v = docs.contract_value(270, "silver")
    assert v["subtotal_excl"] == 5400 and v["vat"] == 810.0 and v["total"] == 6210.0
    assert docs.doc_perms()["contracts_issue"] == "عقد: إصدار" and docs.doc_perms()["quotes_item_delete"] == "عرض سعر: حذف البنود"


def test_quote_flow_from_company_issue_and_print():
    init_db()
    with session_scope() as s:
        c = Company(name="شركة عرض السعر", name_norm="شركة عرض السعر", city="جدة", cr_number="4030121974")
        s.add(c); s.flush(); cid = c.id
    with TestClient(app, follow_redirects=False) as cl:
        otp_login(cl, ADMIN, "admin")
        # إنشاء من عميل
        r = cl.post("/quotes/new", data={"company_id": cid, "name_ar": "شركة عرض السعر", "name_en": "Ice Co", "cr": "4030121974", "vat": "300160858300003", "unified": "7001388409", "address_ar": "جدة", "phone": "055", "email": "a@b.sa", "rep_ar": "ممثل"})
        assert r.status_code == 303
        qid = int(r.headers["location"].rstrip("/").split("/")[-1])
        # إضافة بنود
        cl.post(f"/docs/{qid}/item/add", data={"product": "اشتراك الباقة — لكل مركبة", "qty": 9, "unit_price": 25})
        cl.post(f"/docs/{qid}/item/add", data={"product": "شرائح NFC", "qty": 9, "unit_price": 0})
        page = cl.get(f"/quotes/{qid}").text
        assert "258.75" in page  # 225 + 15%
        # إصدار
        cl.post(f"/docs/{qid}/issue")
        with session_scope() as s:
            d = s.get(Doc, qid)
            assert d.status == "issued" and d.number == 1001 and d.snapshot["totals"]["total"] == 258.75
        pr = cl.get(f"/docs/{qid}/print")
        assert pr.status_code == 200 and "عرض سعر" in pr.text and "258.75" in pr.text and "quote-cover.png" in pr.text
        # إصدار عرض ثانٍ: الرقم يتسلسل
        r2 = cl.post("/quotes/new", data={"name_ar": "شركة يدوية", "name_en": "Manual", "cr": "1", "vat": "2", "unified": "3", "address_ar": "الرياض", "phone": "05", "email": "m@n.sa", "rep_ar": "ر"})
        qid2 = int(r2.headers["location"].rstrip("/").split("/")[-1])
        cl.post(f"/docs/{qid2}/issue")
        with session_scope() as s:
            assert s.get(Doc, qid2).number == 1002


def test_contract_bilingual_issue_and_seed_clauses():
    init_db()
    with TestClient(app, follow_redirects=False) as cl:
        otp_login(cl, ADMIN, "admin")
        for lang in ("ar", "en"):
            r = cl.post("/contracts/new", data={"name_ar": "عميل العقد", "name_en": "Contract Co", "cr": "4030121974", "vat": "300160858300003", "unified": "7001388409", "address_ar": "جدة", "phone": "0543459564", "email": "x@kwality.com.sa", "rep_ar": "عبدالرحمن", "rep_en": "Abdulrahman",
                                                "lang": lang, "vehicles": 270, "package": "silver",
                                                "effective_date": "2026-11-24"})
            did = int(r.headers["location"].rstrip("/").split("/")[-1])
            with session_scope() as s:
                d = s.get(Doc, did)
                assert d.lang == lang and d.fields["value"]["total"] == 6210.0
                assert len(d.items) == len(docs.CONTRACT_CLAUSES)  # البنود مزروعة من القالب
            cl.post(f"/docs/{did}/issue")
            pr = cl.get(f"/docs/{did}/print").text
            assert "Service Provision Contract" in pr and "البند الأول: التعريفات" in pr
            assert "Article One: Definitions" in pr and "syarah-logo.png" in pr
            assert "الملحق رقم (4)" in pr  # ملحق عرض السعر
        with session_scope() as s:
            nums = sorted(d.number for d in s.scalars(select(Doc).where(Doc.kind == "contract")))
            assert nums == [7450, 7451]  # تسلسل مستقل يبدأ 7450


def test_server_enforces_permissions_even_on_direct_pdf():
    init_db()
    # موظف بصلاحية الإصدار والحذف فقط على العقود
    rid = _mk_rep("docs.rep@x.test", {"contracts_view": True, "contracts_issue": True, "contracts_item_delete": True})
    with TestClient(app, follow_redirects=False) as cl:
        otp_login(cl, "docs.rep@x.test", "staff")
        r = cl.post("/contracts/new", data={"name_ar": "عميل الصلاحيات", "vehicles": 10, "package": "silver"})
        assert r.status_code == 303
        did = int(r.headers["location"].rstrip("/").split("/")[-1])
        with session_scope() as s:
            first_item = s.scalars(select(DocItem).where(DocItem.doc_id == did)).first().id
        # يقدر يحذف بندًا
        assert cl.post(f"/docs/{did}/item/{first_item}/delete").status_code == 303
        # يُرفض الإضافة والتعديل والطباعة
        assert cl.post(f"/docs/{did}/item/add", data={"title_ar": "x"}).status_code == 403
        with session_scope() as s:
            it2 = s.scalars(select(DocItem).where(DocItem.doc_id == did)).first().id
        assert cl.post(f"/docs/{did}/item/{it2}/edit", data={"title_ar": "y"}).status_code == 403
        assert cl.get(f"/docs/{did}/print").status_code == 403       # الطباعة ممنوعة حتى بفتح الرابط مباشرة
        # يقدر يصدر (معه صلاحية الإصدار)
        assert cl.post(f"/docs/{did}/issue").status_code == 303
    # موظف بلا أي صلاحية: كل شيء مغلق
    _mk_rep("docs.rep2@x.test", {})
    with TestClient(app, follow_redirects=False) as cl:
        otp_login(cl, "docs.rep2@x.test", "staff")
        assert cl.get("/contracts").status_code == 403 and cl.get("/quotes").status_code == 403
        assert cl.get("/contracts/new").status_code == 403


def test_contract_from_issued_quote_links_annex():
    init_db()
    with TestClient(app, follow_redirects=False) as cl:
        otp_login(cl, ADMIN, "admin")
        rq = cl.post("/quotes/new", data={"name_ar": "عميل مرتبط", "name_en": "Linked Co", "cr": "1", "vat": "2", "unified": "3", "address_ar": "جدة", "phone": "05", "email": "a@b.sa", "rep_ar": "ر", "rep_en": "R"})
        qid = int(rq.headers["location"].rstrip("/").split("/")[-1])
        cl.post(f"/docs/{qid}/issue")
        rc = cl.post("/contracts/new", data={"name_ar": "عميل مرتبط", "name_en": "Linked Co", "cr": "1", "vat": "2", "unified": "3", "address_ar": "جدة", "phone": "05", "email": "a@b.sa", "rep_ar": "ر", "rep_en": "R", "from_quote": qid, "vehicles": 5, "package": "silver", "effective_date": "2026-12-01"})
        did = int(rc.headers["location"].rstrip("/").split("/")[-1])
        with session_scope() as s:
            assert s.get(Doc, did).linked_quote_id == qid


def test_issue_blocked_until_required_fields_filled():
    from mandoob.docs import missing_required
    init_db()
    with TestClient(app, follow_redirects=False) as cl:
        otp_login(cl, ADMIN, "admin")
        r = cl.post("/quotes/new", data={"name_ar": ""})  # اسم ناقص
        qid = int(r.headers["location"].rstrip("/").split("/")[-1])
        cl.post(f"/docs/{qid}/issue")  # لا يُصدر
        with session_scope() as s:
            d = s.get(Doc, qid)
            assert d.status == "draft" and d.number is None
            miss = missing_required(d)
            assert miss == ["اسم الشركة (عربي)"]  # عرض السعر: اسم الشركة فقط
        # عرض السعر: يكفي اسم الشركة فيُصدر
        cl.post(f"/docs/{qid}/fields", data={"name_ar": "مكتمل"})
        cl.post(f"/docs/{qid}/issue")
        with session_scope() as s:
            assert s.get(Doc, qid).status == "issued"


def test_list_filter_and_search():
    init_db()
    with TestClient(app, follow_redirects=False) as cl:
        otp_login(cl, ADMIN, "admin")
        # عرض مسودة
        r = cl.post("/quotes/new", data={"name_ar": "شركة ألفا"})
        q1 = int(r.headers["location"].rstrip("/").split("/")[-1])
        # عرض صادر
        r2 = cl.post("/quotes/new", data={"name_ar": "شركة بيتا"})
        q2 = int(r2.headers["location"].rstrip("/").split("/")[-1])
        cl.post(f"/docs/{q2}/issue")
    with session_scope() as s:
        num = s.get(Doc, q2).number
    with TestClient(app) as cl:
        otp_login(cl, ADMIN, "admin")
        issued = cl.get("/quotes?status=issued").text
        assert "شركة بيتا" in issued and "شركة ألفا" not in issued and "العروض الصادرة" in issued
        draft = cl.get("/quotes?status=draft").text
        assert "شركة ألفا" in draft and "شركة بيتا" not in draft
        allp = cl.get("/quotes?status=all").text
        assert "شركة ألفا" in allp and "شركة بيتا" in allp
        srch = cl.get("/quotes?status=all&q=بيتا").text
        assert "شركة بيتا" in srch and "شركة ألفا" not in srch
        bynum = cl.get(f"/quotes?status=all&q={num}").text  # بحث بالرقم
        assert "شركة بيتا" in bynum


def test_portal_pagination_and_batched_rows():
    """صفحة «عملائي» تجلب الصفحة المعروضة فقط (50) مع بيانات مجمّعة صحيحة، والتصدير يبقى يجلب الكل."""
    from datetime import timedelta
    from helpers import ensure_mail
    from mandoob.auth import hash_password
    from mandoob.models import Company, Contact, OutboundMessage, Task
    from mandoob.timeutil import now_utc
    from mandoob.web.app import _portal_rows
    from sqlalchemy import text
    init_db(); ensure_mail()
    with session_scope() as s:
        u = User(name="مندوب الأداء", email="perf.rep@x.test", role="rep", scope="own", active=True,
                 password_hash=hash_password("x"),
                 perms={"see_phone": True, "see_email": True, "see_offers": True, "see_replies": True})
        s.add(u); s.flush(); uid = u.id
        for i in range(120):
            c = Company(name=f"عميل أداء {i:03d}", name_norm=f"عميل أداء {i:03d}", data_status="complete", owner_id=uid, stage="contacted")
            s.add(c); s.flush()
            if i == 0:
                c.contacts.append(Contact(kind="phone", value="+966500000001", source_url="https://x.example", verified=True, preferred=True))
                s.add(OutboundMessage(company_id=c.id, kind="offer", sent_at=now_utc(), dedupe_key=f"t-{c.id}", to_address="a@b.sa", subject="عرض", body_text="x", body_html="<p>x</p>"))
                s.add(Task(company_id=c.id, owner_id=uid, title="متابعة", status="open", due_at=now_utc() + timedelta(days=1)))
    try:
        with session_scope() as s:
            u = s.get(User, uid)
            page1 = _portal_rows(s, u, "", page=1, per=50)
            assert len(page1) == 50                                   # صفحة واحدة فقط
            assert len(_portal_rows(s, u, "", page=3, per=50)) == 20   # 120 = 50+50+20
            assert len(_portal_rows(s, u, "")) == 120                 # per=None: الكل (للتصدير)
            first = next(r for r in page1 if r["c"].name == "عميل أداء 000")
            assert first["phone"] and first["offer"] is not None and first["next"] is not None  # البيانات المجمّعة صحيحة
        with TestClient(app) as cl:
            otp_login(cl, "perf.rep@x.test", "staff")
            assert "عميل أداء 000" in cl.get("/portal").text
    finally:  # تنظيف تام حتى لا تتلوّث قاعدة الاختبارات المشتركة (FK متوقف أثناء الحذف)
        with session_scope() as s:
            s.execute(text("PRAGMA foreign_keys=OFF"))
            s.execute(text("DELETE FROM outbound_messages WHERE company_id IN (SELECT id FROM companies WHERE owner_id=:u)"), {"u": uid})
            s.execute(text("DELETE FROM tasks WHERE company_id IN (SELECT id FROM companies WHERE owner_id=:u)"), {"u": uid})
            s.execute(text("DELETE FROM contacts WHERE company_id IN (SELECT id FROM companies WHERE owner_id=:u)"), {"u": uid})
            s.execute(text("DELETE FROM companies WHERE owner_id=:u"), {"u": uid})
            s.execute(text("DELETE FROM users WHERE id=:u"), {"u": uid})
