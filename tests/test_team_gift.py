"""«🎁 هدية الفريق» — اختبار من المداخل الحقيقية.

يغطّي: قراءة ورقة «فرص المبيعات» بالأعمدة (عناوين في الصف السادس + عمود علامة)، عدّ الجديد/المكرر/المراجعة،
الربط بالـCRM عبر الجوال، إعادة رفع نفس الملف (idempotent: لا تكرار ولا إشعار مكرر)، النشر والإشعار الداخلي،
«استلام العميل» الآمن ضد التزامن، تسجيل التواصل والمتابعة والسجل، منع التكرار عبر الدفعات،
وصلاحيات الرفع/النشر (الإدارة) والمشاهدة (كل الموظفين) عبر HTTP، ورؤية موظفَين لنفس الدفعة واستلام أحدهما يظهر للآخر."""
import io

from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import delete, select

from helpers import ensure_mail, otp_login
from mandoob import team_gift as TG
from mandoob.auth import ensure_admin, hash_password
from mandoob.companies import normalize_name
from mandoob.db import init_db, session_scope
from mandoob.models import (Activity, Company, Contact, Notification, TeamGiftBatch,
                            TeamGiftLead, User)
from mandoob.web.app import app

ADMIN = "admin@sayaraup.test"
REP1 = "gift.rep1@sayaraup.test"
REP2 = "gift.rep2@sayaraup.test"
TAG = "GIFTTEST"
_cids: list[int] = []
_uids: list[int] = []


def _make_xlsx(rows, *, as_of="الثلاثاء 15 ديسمبر 2026", headers_at=6):
    """يبني ملفًا يحاكي الملف الحقيقي: عنوان + تاريخ + عناوين في الصف السادس + عمود علامة «x»."""
    wb = Workbook()
    ws = wb.active
    ws.title = "فرص المبيعات"
    ws["B2"] = "فرص مبيعات سيارة آب"
    ws["B3"] = "فرص المبيعات"
    ws["B5"] = as_of
    ws["D5"] = f"{len(rows)} منشأة متحقّق منها"
    hdr = ["x", "المنشأة", "القطاع", "المدينة", "الجوال كما نُشر", "الجوال الموحّد",
           "البريد المؤسسي", "الموقع الرسمي", "مصدر الجوال", "سبب الملاءمة"]
    for j, h in enumerate(hdr, start=1):
        ws.cell(row=headers_at, column=j, value=h)
    for i, r in enumerate(rows, start=headers_at + 1):
        # r = (name, sector, city, mobile_disp, mobile_uni, email, website, source, fit)
        ws.cell(row=i, column=2, value=r[0])
        ws.cell(row=i, column=3, value=r[1])
        ws.cell(row=i, column=4, value=r[2])
        ws.cell(row=i, column=5, value=r[3])
        ws.cell(row=i, column=6, value=r[4])
        ws.cell(row=i, column=7, value=r[5])
        ws.cell(row=i, column=8, value=r[6])
        ws.cell(row=i, column=9, value=r[7])
        ws.cell(row=i, column=10, value=r[8])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ملف اليوم الأول: 4 صفوف — واحد عميل CRM (جوال 0554733003)، صفّان جديدان، وصف بلا جوال (مراجعة)
FILE1 = [
    ("شركة المقاولات الحالية", "مقاولات", "الرياض", "+966 55 473 3003", "0554733003", "", "موقع المنشأة", "صفحة الرقم", "تشغيل أسطول مقاولات."),
    ("مؤسسة النقل الجديدة", "النقليات والشحن", "جدة", "0501234567", "0501234567", "info@newtrans.example", "موقع المنشأة", "دليل الهيئة", "نقل بضائع بأسطول خاص."),
    ("شركة التشييد الحديثة", "تشييد وبناء", "الدمام", "966539998877", "0539998877", "", None, "صفحة الرقم", "مشاريع إنشاء كبرى."),
    ("منشأة بلا جوال", "مقاولات", "مكة المكرمة", "", "", "", None, "دليل الهيئة", "صف يحتاج مراجعة."),
]


def _co(s, name, **kw) -> Company:
    full = f"{TAG}-{name}"
    c = Company(name=full, name_norm=normalize_name(full)[:300], is_test=False)
    for k, v in kw.items():
        setattr(c, k, v)
    s.add(c)
    s.flush()
    _cids.append(c.id)
    return c


def _user(s, email, role="rep"):
    u = s.scalar(select(User).where(User.email == email))
    if u is None:
        u = User(name=email.split("@")[0], email=email, password_hash=hash_password("x"),
                 role=role, active=True, scope="all",
                 perms={"see_phone": True, "see_email": True, "update_status": True, "add_note": True})
        s.add(u)
        s.flush()
        _uids.append(u.id)
    return u


def setup_module():
    init_db()
    ensure_mail()
    ensure_admin(ADMIN, "admin-pass-123")
    with session_scope() as s:
        # عميل CRM حالي بجوال يطابق أول صف
        crm = _co(s, "عميل-CRM", crm_id="C-777", crm_owner_name="سعد", crm_status="عميل نشط")
        s.add(Contact(company_id=crm.id, kind="phone", value="+966554733003",
                      source_url="https://crm.example", verified=True))
        _user(s, REP1)
        _user(s, REP2)


def _clear_gifts():
    with session_scope() as s:
        s.execute(delete(TeamGiftLead))
        s.execute(delete(TeamGiftBatch))


def setup_function():
    # الهدية تراكمية (دفعة واحدة جارية)؛ ننظّف قبل كل اختبار ليبدأ من هدية فارغة.
    _clear_gifts()


def teardown_module():
    with session_scope() as s:
        bids = [b.id for b in s.scalars(select(TeamGiftBatch))]
        if bids:
            s.execute(delete(TeamGiftLead).where(TeamGiftLead.batch_id.in_(bids)))
            s.execute(delete(TeamGiftBatch).where(TeamGiftBatch.id.in_(bids)))
        # نحذف الإشعارات أولًا: بعضها يشير إلى company_id (مثل إشعار إرجاع عميل الهدية)
        if _uids:
            s.execute(delete(Notification).where(Notification.user_id.in_(_uids)))
        if _cids:
            s.execute(delete(Notification).where(Notification.company_id.in_(_cids)))
            s.execute(delete(Activity).where(Activity.company_id.in_(_cids)))
            s.execute(delete(Contact).where(Contact.company_id.in_(_cids)))
            s.execute(delete(Company).where(Company.id.in_(_cids)))
        # لا نحذف المستخدمين: جداول الدخول (LoginCode/LoginSession/AuditLog) تشير إليهم؛ يُعاد استخدامهم بالبريد.


# ---------------------------------------------------------------- القراءة والمطابقة

def test_parse_reads_sheet_by_header_names():
    parsed = TG.parse_file(_make_xlsx(FILE1))
    assert parsed["sheet"] == "فرص المبيعات"
    assert parsed["as_of"] is not None and parsed["as_of"].year == 2026 and parsed["as_of"].month == 12
    assert len(parsed["rows"]) == 4
    r0 = parsed["rows"][0]
    assert r0["name"] == "شركة المقاولات الحالية"
    assert r0["sector"] == "مقاولات" and r0["city"] == "الرياض"
    assert r0["mobile_e164"] == "+966554733003"       # من «الجوال الموحّد»
    assert r0["mobile"] == "0554733003"                # معروض كما ورد
    assert parsed["rows"][1]["email"] == "info@newtrans.example"


def test_parse_header_position_independent():
    """تغيير مكان صف العناوين (الصف 3 بدل 6) لا يكسر القراءة — نعتمد الأسماء."""
    data = _make_xlsx(FILE1[:2], headers_at=3)
    parsed = TG.parse_file(data)
    assert len(parsed["rows"]) == 2
    assert parsed["rows"][0]["name"] == "شركة المقاولات الحالية"


# ---------------------------------------------------------------- الدفعة: العدّ والتكرار والـCRM

def test_batch_counts_and_crm_link():
    with session_scope() as s:
        admin = s.scalar(select(User).where(User.email == ADMIN))
        batch, created = TG.get_or_create_batch(s, admin, _make_xlsx(FILE1), "leads-day1.xlsx")
        assert created is True
        c = batch.counts
        assert c["total"] == 4
        assert c["needs_review"] == 1          # «منشأة بلا جوال»
        assert c["new"] == 3                    # الثلاثة بأرقام
        assert c["duplicate"] == 0
        assert c["with_email"] == 1
        # الربط بالـCRM عبر الجوال
        lead0 = s.scalar(select(TeamGiftLead).where(TeamGiftLead.batch_id == batch.id, TeamGiftLead.row_idx == 0))
        assert lead0.crm_id == "C-777"
        assert lead0.company_id is not None
        assert lead0.crm_summary and "سعد" in lead0.crm_summary


def test_reupload_same_file_is_idempotent():
    data = _make_xlsx(FILE1)
    with session_scope() as s:
        admin = s.scalar(select(User).where(User.email == ADMIN))
        b1, c1 = TG.get_or_create_batch(s, admin, data, "same.xlsx")
        leads_before = len(list(s.scalars(select(TeamGiftLead).where(TeamGiftLead.batch_id == b1.id))))
        b2, c2 = TG.get_or_create_batch(s, admin, data, "same-again.xlsx")
        assert b2.id == b1.id and c2 is False       # نفس الدفعة، لم تُنشأ
        leads_after = len(list(s.scalars(select(TeamGiftLead).where(TeamGiftLead.batch_id == b1.id))))
        assert leads_after == leads_before          # لا صفوف مكررة


def test_cross_file_existing_customer_is_skipped_not_duplicated():
    """الهدية تراكمية: ملف لاحق (ولو بتاريخ مختلف) يُدمج في نفس الهدية الواحدة؛
    العميل الموجود سلفًا يُتجاوز (لا يُحذف السابق ولا يتكرر)، والجديد يُضاف للإجمالي."""
    with session_scope() as s:
        admin = s.scalar(select(User).where(User.email == ADMIN))
        r1 = TG.ingest_file(s, admin, _make_xlsx(FILE1), "d1.xlsx")
        assert r1["created"] is True
        bid = r1["batch"].id
        total_before = r1["counts"]["total"]
        day2 = [
            ("مؤسسة النقل الجديدة", "النقليات والشحن", "جدة", "0501234567", "0501234567", "info@newtrans.example", "موقع المنشأة", "دليل الهيئة", "مكرر عبر الأيام."),
            ("شركة جديدة تمامًا", "مقاولات العزل", "الطائف", "0567778899", "0567778899", "", None, "صفحة الرقم", "جديدة."),
        ]
        r2 = TG.ingest_file(s, admin, _make_xlsx(day2, as_of="الأربعاء 16 ديسمبر 2026"), "d2.xlsx")
        # نفس الهدية التراكمية — لا دفعة جديدة
        assert r2["created"] is False and r2["batch"].id == bid
        # العميل المكرر (0501234567) تُجووز، والجديد أُضيف
        assert r2["added"] == 1 and r2["skipped"] == 1
        # الإجمالي = السابق + الجديد، ولا توجد علامة «مكرر» إطلاقًا
        assert r2["counts"]["total"] == total_before + 1
        assert r2["counts"]["duplicate"] == 0
        assert not any(ld.flag == "duplicate" or ld.is_duplicate
                       for ld in s.scalars(select(TeamGiftLead).where(TeamGiftLead.batch_id == bid)))
        # الصف الجديد موجود؛ المكرر لم يُنشئ صفًّا ثانيًا بنفس الجوال
        same_phone = list(s.scalars(select(TeamGiftLead).where(
            TeamGiftLead.batch_id == bid, TeamGiftLead.mobile_e164 == "+966501234567")))
        assert len(same_phone) == 1


def test_same_day_files_merge_into_one_gift():
    """رفع أكثر من ملف لنفس اليوم يُدمج في دفعة واحدة مع منع تكرار العميل بين الملفات."""
    DAY = "الأحد 10 ديسمبر 2026"
    fileA = [
        ("منشأة ألِف", "مقاولات", "الرياض", "0551110001", "0551110001", "", None, "صفحة الرقم", "أ"),
        ("منشأة باء", "مقاولات", "جدة", "0551110002", "0551110002", "", None, "صفحة الرقم", "ب"),
    ]
    fileB = [
        ("منشأة باء مكررة", "مقاولات", "جدة", "0551110002", "0551110002", "", None, "صفحة الرقم", "مكرر بين الملفين"),
        ("منشأة جيم", "مقاولات", "الدمام", "0551110003", "0551110003", "", None, "صفحة الرقم", "ج"),
    ]
    with session_scope() as s:
        admin = s.scalar(select(User).where(User.email == ADMIN))
        r1 = TG.ingest_file(s, admin, _make_xlsx(fileA, as_of=DAY), "day10-a.xlsx")
        assert r1["created"] is True and r1["added"] == 2
        bid = r1["batch"].id
        r2 = TG.ingest_file(s, admin, _make_xlsx(fileB, as_of=DAY), "day10-b.xlsx")
        assert r2["created"] is False          # دُمج في نفس الدفعة
        assert r2["batch"].id == bid
        assert r2["added"] == 1 and r2["skipped"] == 1   # جيم أُضيف، باء تُجووزت
        assert r2["counts"]["total"] == 3
        assert r2["counts"]["files"] == 2
        # رفع نفس الملف الثاني ثانيةً = لا شيء
        r3 = TG.ingest_file(s, admin, _make_xlsx(fileB, as_of=DAY), "day10-b-again.xlsx")
        assert r3["dup_file"] is True and r3["added"] == 0 and r3["batch"].id == bid


# ---------------------------------------------------------------- النشر والإشعار

def test_publish_notifies_once():
    with session_scope() as s:
        admin = s.scalar(select(User).where(User.email == ADMIN))
        batch, _ = TG.get_or_create_batch(s, admin, _make_xlsx(FILE1), "pub.xlsx")
        active = s.scalar(select(__import__("sqlalchemy").func.count(User.id)).where(User.active.is_(True),
                          User.role.in_(("admin", "manager", "rep")))) or 0
        n = TG.publish(s, batch, admin)
        assert batch.status == "published" and batch.notified is True
        assert n == active and n >= 3           # الأدمن + المندوبان على الأقل
        # إعادة النشر لا تكرر الإشعار
        n2 = TG.publish(s, batch, admin)
        assert n2 == 0


# ---------------------------------------------------------------- الاستلام والتواصل

def test_claim_is_concurrency_safe():
    with session_scope() as s:
        admin = s.scalar(select(User).where(User.email == ADMIN))
        r1 = s.scalar(select(User).where(User.email == REP1))
        r2 = s.scalar(select(User).where(User.email == REP2))
        batch, _ = TG.get_or_create_batch(s, admin, _make_xlsx(FILE1), "claim.xlsx")
        TG.publish(s, batch, admin)
        lead = s.scalar(select(TeamGiftLead).where(TeamGiftLead.batch_id == batch.id, TeamGiftLead.row_idx == 1))
        ok1, _ = TG.claim(s, lead, r1)
        assert ok1 is True and lead.claimed_by_id == r1.id
        ok2, msg2 = TG.claim(s, lead, r2)
        assert ok2 is False and r1.name in msg2     # لا يُسحب من الأول


def test_touch_records_and_autoclaims():
    from datetime import datetime
    with session_scope() as s:
        admin = s.scalar(select(User).where(User.email == ADMIN))
        r1 = s.scalar(select(User).where(User.email == REP1))
        batch, _ = TG.get_or_create_batch(s, admin, _make_xlsx(FILE1), "touch.xlsx")
        TG.publish(s, batch, admin)
        lead = s.scalar(select(TeamGiftLead).where(TeamGiftLead.batch_id == batch.id, TeamGiftLead.row_idx == 2))
        ok, _ = TG.touch(s, lead, r1, "contacted", "اتصلت وطلبوا عرضًا", datetime(2026, 12, 20, 10, 0))
        assert ok and lead.contact_status == "contacted"
        assert lead.claimed_by_id == r1.id          # التسجيل يستلم تلقائيًا
        assert lead.next_followup_at is not None
        # تحديث ثانٍ يحفظ السابق في السجل
        ok2, _ = TG.touch(s, lead, r1, "requested_offer", "أرسلت العرض", None)
        assert ok2 and lead.contact_status == "requested_offer"
        assert len(lead.history) == 1 and lead.history[0]["status"] == "contacted"
        # أثر على سجل المنشأة إن كان مرتبطًا (الصف 2 غير مرتبط؛ نختبر الربط على lead CRM)


# ---------------------------------------------------------------- الصلاحيات والمشاهدة عبر HTTP

def test_http_permissions_and_shared_view():
    data = _make_xlsx(FILE1)
    admin_c = TestClient(app)
    otp_login(admin_c, ADMIN, "admin")
    # رفع من الإدارة
    r = admin_c.post("/team-gift/upload", files={"file": ("leads.xlsx", data,
                     "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                     follow_redirects=False)
    assert r.status_code == 303
    bid = int(r.headers["location"].rsplit("/", 1)[1])
    # نشر
    r = admin_c.post(f"/team-gift/{bid}/publish", follow_redirects=False)
    assert r.status_code == 303

    rep1_c = TestClient(app)
    otp_login(rep1_c, REP1, "staff")
    rep2_c = TestClient(app)
    otp_login(rep2_c, REP2, "staff")

    # موظف لا يصل لبوابة الإدارة (يُعاد توجيهه لتسجيل دخول الإدارة، لا يرى الصفحة)
    radm = rep1_c.get("/team-gift", follow_redirects=False)
    assert radm.status_code in (303, 307, 401, 403)
    # كلا الموظفين يريان الدفعة المنشورة
    p1 = rep1_c.get(f"/portal/team-gift?bid={bid}")
    p2 = rep2_c.get(f"/portal/team-gift?bid={bid}")
    assert p1.status_code == 200 and "مؤسسة النقل الجديدة" in p1.text
    assert p2.status_code == 200 and "مؤسسة النقل الجديدة" in p2.text

    # الموظف الأول يستلم عميلًا
    with session_scope() as s:
        lead = s.scalar(select(TeamGiftLead).where(TeamGiftLead.batch_id == bid, TeamGiftLead.row_idx == 1))
        lid = lead.id
    r = rep1_c.post(f"/portal/team-gift/lead/{lid}/claim", follow_redirects=False)
    assert r.status_code == 303
    # بعد الاستلام يختفي العميل من «المتاحة» لدى الزميل (منع ازدواج الاتصال)
    p2b = rep2_c.get(f"/portal/team-gift?bid={bid}")
    assert "مؤسسة النقل الجديدة" not in p2b.text
    # ويظهر مُستلَمًا باسم الأول في عرض المدير «الكل»
    p_all = admin_c.get(f"/team-gift?bid={bid}&tab=all")
    assert "مستلم:" in p_all.text and "gift.rep1" in p_all.text


# ---------------------------------------------------------------- الأداء: مطابقة مجمّعة بلا N+1

def test_bulk_match_links_phone_and_email_without_n_plus_1():
    """المطابقة المجمّعة: تربط بالهاتف والبريد (بأحرف مختلطة) بعدد استعلامات ثابت لا يتناسب مع عدد الصفوف."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    DAY = "الخميس 17 ديسمبر 2026"
    with session_scope() as s:
        admin = s.scalar(select(User).where(User.email == ADMIN))
        # 4 منشآت تُطابَق بالهاتف + 4 بالبريد (قيم فريدة)
        rows = []
        for i in range(4):
            ph = f"+96655000{1000 + i}"
            co = _co(s, f"هاتف-{i}", crm_id=f"P-{i}")
            s.add(Contact(company_id=co.id, kind="phone", value=ph, source_url="https://x.example", verified=True))
            rows.append((f"منشأة هاتف {i}", "مقاولات", "الرياض", ph, ph, "", None, "صفحة الرقم", "ط"))
        for i in range(4):
            em = f"match{i}@corpmail.example"
            co = _co(s, f"بريد-{i}", crm_id=f"E-{i}")
            s.add(Contact(company_id=co.id, kind="email", value=em, source_url="https://x.example", verified=True))
            # في الملف: نفس البريد بأحرف مختلطة + جوال فريد غير مسجّل (يُطابَق بالبريد فقط)
            uniq = f"05566600{10 + i}"
            rows.append((f"منشأة بريد {i}", "مقاولات", "جدة", uniq, uniq, em.upper(), None, "دليل الهيئة", "ب"))
        s.flush()

        # عدّ استعلامات contacts/companies أثناء الاستيعاب
        counter = {"n": 0}

        def _count(conn, cursor, statement, params, context, executemany):
            low = statement.lower()
            if "from contacts" in low or "from companies" in low:
                counter["n"] += 1

        event.listen(Engine, "before_cursor_execute", _count)
        try:
            r = TG.ingest_file(s, admin, _make_xlsx(rows, as_of=DAY), "perf-day17.xlsx")
        finally:
            event.remove(Engine, "before_cursor_execute", _count)

        assert r["added"] == 8
        bid = r["batch"].id
        leads = {ld.name: ld for ld in s.scalars(select(TeamGiftLead).where(TeamGiftLead.batch_id == bid))}
        # الهاتف
        assert leads["منشأة هاتف 0"].company_id is not None and leads["منشأة هاتف 0"].crm_id == "P-0"
        # البريد (بأحرف مختلطة في الملف ⇒ يثبت حذف func.lower)
        assert leads["منشأة بريد 0"].company_id is not None and leads["منشأة بريد 0"].crm_id == "E-0"
        assert leads["منشأة بريد 3"].crm_id == "E-3"
        # لا N+1: عدد استعلامات contacts/companies ثابت صغير (≤6) رغم 8 صفوف مُطابَقة
        # (قديمًا كان ~16: استعلامان لكل صف). يحرس ضد عودة الانحدار.
        assert counter["n"] <= 6, f"عدد استعلامات المطابقة {counter['n']} يشير لعودة N+1"


# ---------------------------------------------------------------- التبويبات: المتاحة / عملائي / الكل

def test_scope_filters_counts_and_owners():
    """batch_leads(scope)، scope_counts، claimed_owners بعد استلام موظف لعميل."""
    with session_scope() as s:
        admin = s.scalar(select(User).where(User.email == ADMIN))
        r1, r2 = _user(s, REP1), _user(s, REP2)
        batch, _ = TG.get_or_create_batch(s, admin, _make_xlsx(FILE1), "scope.xlsx")
        TG.publish(s, batch, admin)
        bid, r1id, r2id = batch.id, r1.id, r2.id
        total_rows = len(list(s.scalars(select(TeamGiftLead).where(TeamGiftLead.batch_id == bid))))
        lead = s.scalar(select(TeamGiftLead).where(TeamGiftLead.batch_id == bid, TeamGiftLead.row_idx == 1))
        lid = lead.id
        ok, _ = TG.claim(s, lead, r1)
        assert ok
        # المتاحة تستثني المستلَم
        avail, t_av, _ = TG.batch_leads(s, bid, scope="available")
        assert all(l.id != lid for l in avail) and t_av == total_rows - 1
        # عملائي: للمستلِم فقط
        mine1, t1, _ = TG.batch_leads(s, bid, scope="mine", owner_id=r1id)
        assert t1 == 1 and mine1[0].id == lid
        _, t2, _ = TG.batch_leads(s, bid, scope="mine", owner_id=r2id)
        assert t2 == 0
        # الكل: كل الصفوف؛ ومع owner: صفوف الموظف فقط
        _, t_all, _ = TG.batch_leads(s, bid, scope="all")
        assert t_all == total_rows
        allo, t_allo, _ = TG.batch_leads(s, bid, scope="all", owner_id=r1id)
        assert t_allo == 1 and allo[0].id == lid
        # العدّادات
        cnt = TG.scope_counts(s, bid, r1id)
        assert cnt == {"available": total_rows - 1, "mine": 1, "claimed": 1}
        # الموظفون المستلِمون
        owners = TG.claimed_owners(s, bid)
        assert len(owners) == 1 and owners[0]["id"] == r1id and owners[0]["count"] == 1


def test_tabs_http_available_mine_admin():
    """عبر HTTP: المتاحة تُخفي المستلَم، عملائي تُظهره لصاحبه فقط، والمدير يراه في «الكل»."""
    data = _make_xlsx(FILE1)
    admin_c = TestClient(app)
    otp_login(admin_c, ADMIN, "admin")
    r = admin_c.post("/team-gift/upload", files={"file": ("leads.xlsx", data,
                     "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                     follow_redirects=False)
    bid = int(r.headers["location"].rsplit("/", 1)[1])
    admin_c.post(f"/team-gift/{bid}/publish", follow_redirects=False)

    rep1_c = TestClient(app)
    otp_login(rep1_c, REP1, "staff")
    rep2_c = TestClient(app)
    otp_login(rep2_c, REP2, "staff")
    with session_scope() as s:
        lead = s.scalar(select(TeamGiftLead).where(TeamGiftLead.batch_id == bid, TeamGiftLead.row_idx == 1))
        lid, name = lead.id, lead.name
        r1id = s.scalar(select(User.id).where(User.email == REP1))
    rep1_c.post(f"/portal/team-gift/lead/{lid}/claim", follow_redirects=False)

    # المتاحة: المستلَم مخفي
    av = rep1_c.get(f"/portal/team-gift?bid={bid}&tab=available")
    assert av.status_code == 200 and name not in av.text
    # عملائي (rep1): يظهر
    mine1 = rep1_c.get(f"/portal/team-gift?bid={bid}&tab=mine")
    assert mine1.status_code == 200 and name in mine1.text
    # عملائي (rep2): لا يظهر
    mine2 = rep2_c.get(f"/portal/team-gift?bid={bid}&tab=mine")
    assert mine2.status_code == 200 and name not in mine2.text
    # الموظف لا يملك تبويب «الكل» — يُجبَر على المتاحة (المستلَم مخفي)
    allrep = rep1_c.get(f"/portal/team-gift?bid={bid}&tab=all")
    assert allrep.status_code == 200 and name not in allrep.text
    # المدير في «الكل»: يرى المستلَم، ومع فلتر الموظف أيضًا
    alladm = admin_c.get(f"/team-gift?bid={bid}&tab=all")
    assert alladm.status_code == 200 and name in alladm.text
    alladm_o = admin_c.get(f"/team-gift?bid={bid}&tab=all&owner={r1id}")
    assert alladm_o.status_code == 200 and name in alladm_o.text


def test_owner_breakdown_counts_results_per_employee():
    """ملخّص الموظفين: عدد المستلَم وتوزيع النتائج لكل موظف، ويظهر الجدول في «الكل» بالمدير."""
    from datetime import datetime
    with session_scope() as s:
        admin = s.scalar(select(User).where(User.email == ADMIN))
        r1, r2 = _user(s, REP1), _user(s, REP2)
        batch, _ = TG.get_or_create_batch(s, admin, _make_xlsx(FILE1), "bd.xlsx")
        TG.publish(s, batch, admin)
        bid, r1id, r2id = batch.id, r1.id, r2.id
        leads = {l.row_idx: l for l in s.scalars(select(TeamGiftLead).where(TeamGiftLead.batch_id == bid))}
        # r1: يستلم صفّين — واحد «طلب عرضًا» وواحد بلا متابعة
        TG.claim(s, leads[0], r1)
        TG.touch(s, leads[0], r1, "requested_offer", "طلب عرض أسطول", None)
        TG.claim(s, leads[1], r1)
        # r2: يستلم صفًّا ويسجّل «لم يرد»
        TG.claim(s, leads[2], r2)
        TG.touch(s, leads[2], r2, "no_answer", "", None)
        s.flush()  # تثبيت تغييرات touch قبل الاستعلام التجميعي (الجلسة autoflush=False)
        bd = {o["id"]: o for o in TG.owner_breakdown(s, bid)}
        assert bd[r1id]["claimed"] == 2 and bd[r1id]["requested_offer"] == 1 and bd[r1id]["pending"] == 1
        assert bd[r2id]["claimed"] == 1 and bd[r2id]["no_answer"] == 1 and bd[r2id]["pending"] == 0

    # الجدول يظهر في تبويب «الكل» للمدير مع أسماء الموظفين
    admin_c = TestClient(app)
    otp_login(admin_c, ADMIN, "admin")
    r = admin_c.get(f"/team-gift?bid={bid}&tab=all")
    assert r.status_code == 200 and "ملخّص الموظفين" in r.text and "gift.rep1" in r.text


def test_release_stale_claims_returns_untouched_after_days():
    """إرجاع المستلَم بلا تواصل منذ >3 أيام للمتاح؛ دون المساس بالمتابَع أو الحديث."""
    from datetime import timedelta
    from mandoob.timeutil import now_utc
    with session_scope() as s:
        admin = s.scalar(select(User).where(User.email == ADMIN))
        r1 = _user(s, REP1)
        batch, _ = TG.get_or_create_batch(s, admin, _make_xlsx(FILE1), "stale.xlsx")
        TG.publish(s, batch, admin)
        bid, r1id = batch.id, r1.id
        leads = {l.row_idx: l for l in s.scalars(select(TeamGiftLead).where(TeamGiftLead.batch_id == bid))}
        old = now_utc() - timedelta(days=4)
        recent = now_utc() - timedelta(days=1)
        # 0: مستلَم قديم بلا تواصل → يُحرَّر
        TG.claim(s, leads[0], r1); leads[0].claimed_at = old
        # 1: مستلَم قديم لكن سُجّل له تواصل → يبقى
        TG.claim(s, leads[1], r1); leads[1].claimed_at = old
        TG.touch(s, leads[1], r1, "contacted", "رد وطلب مهلة", None)
        # 2: مستلَم حديث بلا تواصل → يبقى
        TG.claim(s, leads[2], r1); leads[2].claimed_at = recent
        lid0, lid1, lid2 = leads[0].id, leads[1].id, leads[2].id
        s.flush()

        released = TG.release_stale_claims(s, days=3)
        s.flush()
        assert [r["lead_id"] for r in released] == [lid0]
        assert released[0]["former_owner_id"] == r1id
        assert s.get(TeamGiftLead, lid0).claimed_by_id is None       # عاد للمتاح
        assert s.get(TeamGiftLead, lid1).claimed_by_id == r1id       # المتابَع ثابت
        assert s.get(TeamGiftLead, lid2).claimed_by_id == r1id       # الحديث ثابت
        # إشعار للموظف السابق
        note = s.scalar(select(Notification).where(Notification.user_id == r1id,
                        Notification.title == "أُعيد عميل هدية للمتاح"))
        assert note is not None
