"""«سجل المتابعة» و«سجل المركبات» — اختبار من المداخل الحقيقية (HTTP + منطق).

يغطّي:
- إضافة متابعة يدوية عبر الواجهة (إنشاء سجل + شركة تلقائيًا + مهمة متابعة باسم الموظف).
- منع التكرار: نفس الرمز مرتين يحفظ مرة واحدة؛ مكالمة لاحقة برمز جديد صف جديد.
- تحويل تواصل من صفحة العميل (محاكاة عميل «هدية الفريق» مرتبط بمنشأة) إلى سجل المتابعة، وظهوره
  مرة واحدة عند الموظف ومديره، وفي السجل الزمني للعميل.
- الرؤية: المندوب يرى متابعاته فقط، والمدير يرى فريقه.
- موعد المتابعة يُنشئ مهمة بتوقيت الرياض، ويصل التذكير في موعده (reminders_tick).
- سجل المركبات والملخص ومقارنة المتوقع (حجم الصفقة) بالفعلي (المركبات).
"""
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from helpers import otp_login
from mandoob import followup_log as FL
from mandoob import jobs
from mandoob.auth import hash_password
from mandoob.db import init_db, session_scope
from mandoob.models import (Activity, Company, Contact, CompanyOfficial, FollowupEntry, Notification,
                            Task, User, VehicleRecord)
from mandoob.permissions import PROFILES
from mandoob.timeutil import now_utc, riyadh_to_utc, riyadh_today
from mandoob.web.app import app
from datetime import datetime

ADMIN = "admin@sayaraup.test"
MGR = "fl.mgr@syarahapp.test"
R1 = "fl.rep1@syarahapp.test"
R2 = "fl.rep2@syarahapp.test"
TEAM = "فريق سجل المتابعة"
S: dict = {}


def _mkrep(s, name, email, team):
    u = User(name=name, email=email, role="rep", active=True, team=team, password_hash=hash_password("x-pass-123"),
             profile="sales_rep", scope="own", perms=dict(PROFILES["sales_rep"]["perms"]))
    s.add(u)
    s.flush()
    return u


def setup_module():
    init_db()
    from helpers import ensure_mail
    ensure_mail()
    with session_scope() as s:
        mgr = User(name="مدير المتابعة", email=MGR, role="manager", active=True, team=TEAM,
                   password_hash=hash_password("x-pass-123"))
        s.add(mgr)
        r1 = _mkrep(s, "مندوب ١", R1, TEAM)
        r2 = _mkrep(s, "مندوب ٢", R2, TEAM)
        # عميل يحاكي «هدية الفريق» مرتبط بمنشأة، يملكه r1
        gc = Company(name="شركة الواحة اللوجستية", name_norm="واحه لوجستيه", activity="نقل وشحن",
                     city="الرياض", data_status="complete", stage="contacted", owner_id=r1.id)
        s.add(gc)
        s.flush()
        gc.contacts.append(Contact(kind="phone", value="+966551110022", source_url="https://wahah.example"))
        gc.contacts.append(Contact(kind="email", value="ops@wahah.example", source_url="https://wahah.example"))
        s.add(CompanyOfficial(company_id=gc.id, name="سعد العتيبي", name_norm="سعد عتيبي",
                              title="مدير الأسطول", is_primary=True))
        S.update(mgr=mgr.id, r1=r1.id, r2=r2.id, gc=gc.id)


def test_1_manual_add_creates_entry_company_and_task():
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        assert c.get("/followup-log").status_code == 200
        r = c.post("/followup-log/add", data={
            "token": "tok-manual-1", "company_name": "شركة النهضة المختبرية ٧٧",
            "contact_person": "أحمد", "title": "مدير المشتريات", "phone": "0590000777",
            "email": "nahda_u77@fltest.example", "notes": "طلب عرض سعر لأسطول 20 مركبة", "deal_size": "50000",
            "result": "offer_sent", "next_at": "", "contact_date": ""}, follow_redirects=False)
        assert r.status_code == 303
        # تكرار نفس الرمز لا يُنشئ صفًا ثانيًا
        c.post("/followup-log/add", data={"token": "tok-manual-1", "company_name": "شركة النهضة المختبرية ٧٧",
                                          "result": "offer_sent"}, follow_redirects=False)
    with session_scope() as s:
        rows = list(s.scalars(select(FollowupEntry).where(FollowupEntry.dedupe_key == "tok-manual-1")))
        assert len(rows) == 1, f"توقّعنا صفًا واحدًا (منع تكرار)، وجدنا {len(rows)}"
        e = rows[0]
        assert e.result == "offer_sent" and e.deal_size == 50000
        # أُنشئت/رُبطت الشركة تلقائيًا
        assert e.company_id is not None
        assert s.get(Company, e.company_id) is not None


def test_2_next_followup_creates_task_in_riyadh_time():
    riyadh_str = "2026-12-25T10:30"
    with session_scope() as s:
        r1 = s.get(User, S["r1"])
        e, new = FL.add_entry(s, r1, company_id=S["gc"], company_name="شركة الواحة اللوجستية",
                              result="call_later", next_at=riyadh_to_utc(datetime.fromisoformat(riyadh_str)),
                              deal_size=12000, dedupe_token="tok-task-1")
        assert new and e.task_id
        t = s.get(Task, e.task_id)
        assert t.owner_id == S["r1"]
        assert t.due_at == riyadh_to_utc(datetime.fromisoformat(riyadh_str))


def test_3_reminder_fires_at_due_time():
    with session_scope() as s:
        r2 = s.get(User, S["r2"])
        # متابعة مستحقة الآن (الموعد في الماضي القريب) → يجب أن يصل تذكير للمالك
        e, _ = FL.add_entry(s, r2, company_name="مؤسسة الفجر", result="call_later",
                            next_at=now_utc() - timedelta(minutes=1), deal_size=3000, dedupe_token="tok-rem-1")
        tid = e.task_id
        uid = S["r2"]
    assert tid
    before = _count_notifs(uid)
    jobs.reminders_tick()
    after = _count_notifs(uid)
    assert after > before, "لم يصل تذكير بالمتابعة المستحقة"


def _count_notifs(uid):
    with session_scope() as s:
        return s.scalar(select(Notification).where(Notification.user_id == uid).order_by(Notification.id.desc())) \
            and len(list(s.scalars(select(Notification).where(Notification.user_id == uid)))) or 0


def test_4_convert_from_company_page_shows_once_for_rep_and_manager():
    # الموظف r1 يفتح صفحة عميله ويحوّل المكالمة إلى سجل المتابعة
    with TestClient(app) as c:
        otp_login(c, R1, "staff")
        page = c.get(f"/portal/companies/{S['gc']}")
        assert page.status_code == 200 and "تحويل إلى سجل المتابعة" in page.text
        r = c.post(f"/portal/companies/{S['gc']}/to-followup-log", data={
            "token": "tok-conv-1", "contact_person": "سعد العتيبي", "title": "مدير الأسطول",
            "phone": "+966551110022", "email": "ops@wahah.example", "result": "offer_sent",
            "next_at": "2026-12-28T09:00", "deal_size": "80000", "note": "طلب عرضًا لأسطوله"},
            follow_redirects=False)
        assert r.status_code == 303
        # ضغط مكرر بنفس الرمز = لا تكرار
        c.post(f"/portal/companies/{S['gc']}/to-followup-log", data={
            "token": "tok-conv-1", "result": "offer_sent", "note": "مكرر"}, follow_redirects=False)
    with session_scope() as s:
        rows = list(s.scalars(select(FollowupEntry).where(FollowupEntry.dedupe_key == "tok-conv-1")))
        assert len(rows) == 1
        e = rows[0]
        assert e.company_id == S["gc"] and e.source == "company" and e.sales_user_id == S["r1"]
        # ظهر في السجل الزمني للعميل (Activity)
        acts = list(s.scalars(select(Activity).where(Activity.company_id == S["gc"])))
        assert acts, "لم يُسجّل أثر على العميل"
    # يظهر في «سجل المتابعة» للموظف r1 ولمديره، ولا يظهر لزميله r2
    with TestClient(app) as c1:
        otp_login(c1, R1, "staff")
        assert "شركة الواحة اللوجستية" in c1.get("/portal/followup-log").text
    with TestClient(app) as c2:
        otp_login(c2, R2, "staff")
        assert "شركة الواحة اللوجستية" not in c2.get("/portal/followup-log").text
    with TestClient(app) as cm:
        otp_login(cm, MGR, "admin")
        body = cm.get("/followup-log").text
        assert body.count("شركة الواحة اللوجستية") >= 1


def test_5_vehicles_and_summary_expected_vs_actual():
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        today = riyadh_today().isoformat()
        c.post("/vehicles/add", data={"company_name": "شركة الواحة اللوجستية", "vehicle_count": "5",
                                      "vehicle_type": "نقل خفيف", "operation_type": "اشتراك جديد",
                                      "subscription_type": "اشتراك غير مسترد", "activation_date": today},
               follow_redirects=False)
        c.post("/vehicles/add", data={"company_name": "شركة النهضة للمقاولات", "vehicle_count": "3",
                                      "vehicle_type": "باص", "operation_type": "إضافات",
                                      "subscription_type": "كاش باك", "activation_date": today},
               follow_redirects=False)
        assert c.get(f"/vehicles?start={today}&end={today}").status_code == 200
    with session_scope() as s:
        assert len(list(s.scalars(select(VehicleRecord)))) == 2
        admin = s.scalar(select(User).where(User.email == ADMIN))
        d = riyadh_today()
        summ = FL.summary(s, admin, d, d)
        assert summ["ops"] == 2 and summ["vehicles"] == 8
        assert summ["by_operation"]["اشتراك جديد"]["vehicles"] == 5
        assert summ["by_subscription"]["كاش باك"]["vehicles"] == 3
        assert summ["by_vehicle"]["باص"]["vehicles"] == 3
        # المتوقع (حجم الصفقة في سجل المتابعة) موجب، والفعلي = المركبات
        assert summ["expected_deal_size"] > 0 and summ["actual_vehicles"] == 8


def test_6_excel_downloads_work():
    import io
    from openpyxl import load_workbook
    # الموظف يحمّل سجل متابعته
    with TestClient(app) as c:
        otp_login(c, R1, "staff")
        r = c.get("/portal/followup-log.xlsx")
        assert r.status_code == 200
        assert "spreadsheetml" in r.headers["content-type"]
        wb = load_workbook(io.BytesIO(r.content))
        assert "متابعة العملاء" in wb.sheetnames
    # الإدارة تحمّل سجل المركبات بورقتي الملخص والسجل
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        today = riyadh_today().isoformat()
        r = c.get(f"/vehicles.xlsx?start={today}&end={today}")
        assert r.status_code == 200
        wb = load_workbook(io.BytesIO(r.content))
        assert "الملخص" in wb.sheetnames and "سجل المركبات" in wb.sheetnames


def test_7_period_presets_daily_weekly_monthly():
    # الفترات السريعة تعمل على الصفحة والتصدير دون أخطاء
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        for p in ("today", "week", "month"):
            assert c.get(f"/followup-log?view=log&period={p}").status_code == 200
            assert c.get(f"/vehicles?period={p}").status_code == 200
            rx = c.get(f"/followup-log.xlsx?period={p}")
            assert rx.status_code == 200 and "spreadsheetml" in rx.headers["content-type"]
            rv = c.get(f"/vehicles.xlsx?period={p}")
            assert rv.status_code == 200 and "spreadsheetml" in rv.headers["content-type"]
