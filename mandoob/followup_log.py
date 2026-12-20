"""«سجل المتابعة» و«سجل المركبات» — تسجيل الموظف للمتابعات والمركبات من داخل المنصة.

المبدأ:
- «سجل المتابعة» صفوف append-only بحقول ملف المتابعة: الموظف، الشركة، الشخص، المسمى، الجوال، البريد،
  الملاحظات، حجم الصفقة المتوقع، تاريخ التواصل، النتيجة، وموعد المتابعة القادمة.
- كل متابعة بموعد قادم تُنشئ مهمة (Task) باسم الموظف فتظهر في «متابعات اليوم» ويصل التذكير في موعده
  (reminders_tick)، وتُزامن متابعة العميل في الـCRM وتُسجَّل في سجله الزمني.
- الربط بسجل المنشأة: إمّا باختيار عميل مطابق، أو بالمطابقة بالجوال/الاسم، وإلا تُنشأ منشأة خفيفة يملكها
  الموظف («يكمل على سجله»).
- منع التكرار: الضغط مرتين على نفس التواصل (نفس الرمز) يحفظ مرة واحدة؛ أي مكالمة لاحقة صف جديد بتاريخه.
- «سجل المركبات» يسجّل تفعيل الاشتراك/إضافة المركبات ويحسب «الملخص» بالفترة، مع مقارنة المتوقع بالفعلي.
"""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .contact import STATUSES, update_followup
from .models import Company, Contact, FollowupEntry, Task, User, VehicleRecord
from .normalize import normalize_email, normalize_name, normalize_phone
from .timeutil import now_utc, riyadh_day_bounds_utc, riyadh_today

# نتائج التواصل المتاحة في «سجل المتابعة» (نفس حالات الـCRM لتوحيد السجل والمراحل)
RESULT_CHOICES = ["contacted", "no_answer", "call_later", "offer_sent", "new_request", "subscribed",
                  "not_interested", "do_not_contact"]

# قوائم «سجل المركبات» (من ورقة «القوائم» في الملف المرجعي)
VEHICLE_TYPES = ["سيارة صغيرة (ملاكي)", "نقل خفيف", "نقل متوسط", "نقل ثقيل", "باص", "معدات"]
OPERATION_TYPES = ["اشتراك جديد", "إضافات"]
SUBSCRIPTION_TYPES = ["كاش باك", "اشتراك غير مسترد"]


# ---------------------------------------------------------------- مطابقة الشركة

def match_companies(s: Session, q: str, limit: int = 8) -> list[dict]:
    """اقتراحات العملاء المطابقين عند كتابة الاسم أو الرقم — للإكمال التلقائي في النموذج."""
    q = (q or "").strip()
    if len(q) < 2:
        return []
    out: list[Company] = []
    seen: set[int] = set()
    # مطابقة بالرقم أولًا (الأدق)
    e164 = normalize_phone(q)
    if e164:
        for cid in s.scalars(select(Contact.company_id).where(Contact.kind == "phone",
                                                              Contact.value == e164).limit(limit)):
            c = s.get(Company, cid)
            if c and c.id not in seen:
                seen.add(c.id)
                out.append(c)
    # ثم مطابقة بالاسم (الموحّد والجزئي)
    if len(out) < limit:
        nn = normalize_name(q)
        like = f"%{nn}%"
        for c in s.scalars(select(Company).where(Company.name_norm.like(like), Company.is_test.is_(False))
                           .order_by(Company.name).limit(limit * 2)):
            if c.id not in seen:
                seen.add(c.id)
                out.append(c)
            if len(out) >= limit:
                break
    res = []
    for c in out[:limit]:
        ph = c.primary("phone")
        em = c.primary("email")
        res.append({"id": c.id, "name": c.name, "city": c.city or "",
                    "owner": c.crm_owner_name or "", "crm": bool(c.crm_id),
                    "phone": ph.value if ph else "", "email": em.value if em else ""})
    return res


def _resolve_or_create_company(s: Session, user: User, *, company_id: int | None, name: str,
                               phone_e164: str, email: str | None) -> Company | None:
    """يحدّد المنشأة: بالمعرّف، ثم بالجوال/البريد، ثم بالاسم الموحّد، وإلا ينشئ منشأة خفيفة يملكها الموظف."""
    if company_id:
        c = s.get(Company, company_id)
        if c:
            return c
    if phone_e164:
        cid = s.scalar(select(Contact.company_id).where(Contact.kind == "phone", Contact.value == phone_e164).limit(1))
        if cid:
            return s.get(Company, cid)
    if email:
        cid = s.scalar(select(Contact.company_id).where(Contact.kind == "email", Contact.value == email).limit(1))
        if cid:
            return s.get(Company, cid)
    nn = normalize_name(name)
    if nn:
        c = s.scalar(select(Company).where(Company.name_norm == nn, Company.is_test.is_(False)).limit(1))
        if c:
            return c
    if not name.strip():
        return None  # لا اسم ولا تطابق — متابعة حرّة بلا سجل منشأة
    # إنشاء منشأة خفيفة يملكها الموظف ليكمل على سجلها
    c = Company(name=name.strip()[:300], name_norm=nn[:300], owner_id=user.id,
                data_status="complete" if (phone_e164 or email) else "incomplete",
                stage="interested", fit_reason="أُضيفت من سجل المتابعة", lead_source="followup_log")
    s.add(c)
    s.flush()
    from .companies import log_activity
    log_activity(s, c.id, "manual", "شركة جديدة من سجل المتابعة", f"أضافها {user.name}", user_id=user.id)
    if phone_e164 and not s.scalar(select(Contact.id).where(Contact.kind == "phone", Contact.value == phone_e164)):
        c.contacts.append(Contact(kind="phone", value=phone_e164, raw_value=phone_e164, source_url="",
                                  source_type="followup_log", verified=True, preferred=True, label="من سجل المتابعة"))
    if email and not s.scalar(select(Contact.id).where(Contact.kind == "email", Contact.value == email)):
        c.contacts.append(Contact(kind="email", value=email, raw_value=email, source_url="",
                                  source_type="followup_log", verified=True, preferred=True, label="من سجل المتابعة"))
    s.flush()
    return c


# ---------------------------------------------------------------- إضافة متابعة

def add_entry(s: Session, user: User, *, company_id: int | None = None, company_name: str = "",
              contact_person: str = "", title: str = "", phone: str = "", email: str | None = None,
              notes: str = "", deal_size: float | None = None, result: str = "contacted",
              contact_date: date | None = None, next_at: datetime | None = None,
              source: str = "manual", dedupe_token: str = "") -> tuple[FollowupEntry, bool]:
    """يسجّل متابعة واحدة. يعيد (الصف، جديد؟). idempotent عبر dedupe_token (الضغط المكرر يحفظ مرة واحدة).

    - يربط/ينشئ سجل المنشأة، ويزامن متابعة العميل في الـCRM (update_followup) إن ارتبطت بمنشأة،
      فتُنشأ مهمة التذكير وتظهر في «متابعات اليوم» والتقرير اليومي والسجل الزمني.
    """
    if result not in STATUSES:
        result = "contacted"
    email_n = normalize_email(email) if email else None
    phone_e164 = normalize_phone(phone) or ""
    dedupe_key = (dedupe_token or "").strip()[:80]
    if dedupe_key:
        existing = s.scalar(select(FollowupEntry).where(FollowupEntry.dedupe_key == dedupe_key).limit(1))
        if existing is not None:
            return existing, False

    company = _resolve_or_create_company(s, user, company_id=company_id, name=company_name,
                                         phone_e164=phone_e164, email=email_n)

    entry = FollowupEntry(
        sales_user_id=user.id, sales_name=user.name,
        company_id=(company.id if company else None),
        company_name=(company.name if company else company_name.strip())[:300],
        contact_person=contact_person.strip()[:200], title=title.strip()[:200],
        phone=(phone or "").strip()[:60], phone_e164=phone_e164[:40], email=email_n,
        notes=(notes or "").strip(), deal_size=deal_size,
        contact_date=(contact_date or riyadh_today()), result=result, next_followup_at=next_at,
        source=source, dedupe_key=dedupe_key)
    s.add(entry)
    s.flush()

    # مزامنة متابعة العميل في الـCRM: تنشئ Task للتذكير/التقرير وتسجّل في السجل الزمني، وتنقل الملكية بأمان
    if company is not None:
        before_task = _latest_open_task_id(s, company.id, user.id)
        # للعميل بلا مالك CRM: يملكه المسجّل. لمن له مسؤول قائم: نُبقي الملكية ونُسند المهمة للمسجّل فقط.
        note = (notes or "").strip()
        if contact_person or title:
            who = " — ".join(x for x in [contact_person.strip(), title.strip()] if x)
            note = (f"[{who}] " + note).strip()
        from .contact import ContactBlocked
        try:
            update_followup(s, company, user, result, note=note, next_at=next_at, next_owner_id=user.id)
        except (ContactBlocked, ValueError):
            # قفل تواصل مؤقت لزميل أو حالة غير متوقّعة — لا نُفشل تسجيل المتابعة (يُحفظ الصف دون مزامنة)
            pass
        s.flush()
        new_task = _latest_open_task_id(s, company.id, user.id)
        if next_at and new_task and new_task != before_task:
            entry.task_id = new_task
        s.flush()
    return entry, True


def _latest_open_task_id(s: Session, company_id: int, owner_id: int) -> int | None:
    return s.scalar(select(Task.id).where(Task.company_id == company_id, Task.owner_id == owner_id,
                                          Task.status == "open").order_by(Task.id.desc()).limit(1))


def company_prefill(s: Session, c: Company) -> dict:
    """بيانات العميل لتعبئة نموذج «تحويل إلى سجل المتابعة» تلقائيًا."""
    ph = c.primary("phone")
    em = c.primary("email")
    phone = ph.value if ph else ""
    email = em.value if em else ""
    person = title = ""
    from .models import CompanyOfficial
    off = s.scalar(select(CompanyOfficial).where(CompanyOfficial.company_id == c.id)
                   .order_by(CompanyOfficial.is_primary.desc(), CompanyOfficial.id).limit(1))
    if off is not None:
        person = off.name or ""
        title = off.title or ""
        phone = phone or (off.phone or "")
        email = email or (off.email or "")
    return {"company_id": c.id, "company_name": c.name, "contact_person": person, "title": title,
            "phone": phone, "email": email}


# ---------------------------------------------------------------- استعلامات العرض (سجل المتابعة)

def _visible_owner_ids(s: Session, user: User) -> list[int] | None:
    """الموظفون الذين يرى متابعاتهم: المندوب نفسه فقط؛ المدير فريقه (أو الكل إن لم يكن له فريق)."""
    if user.role == "rep":
        return [user.id]
    if getattr(user, "team", None):
        return [uid for (uid,) in s.execute(select(User.id).where(
            User.team == user.team, User.role.in_(("rep", "manager"))))]
    return None  # الكل


def list_entries(s: Session, user: User, *, q: str = "", owner_id: int | None = None,
                 result: str = "", start: date | None = None, end: date | None = None,
                 page: int = 1, per: int = 50) -> tuple[list[FollowupEntry], int]:
    base = select(FollowupEntry)
    vis = _visible_owner_ids(s, user)
    if vis is not None:
        base = base.where(FollowupEntry.sales_user_id.in_(vis))
    if owner_id:
        base = base.where(FollowupEntry.sales_user_id == owner_id)
    if q.strip():
        like = f"%{q.strip()}%"
        base = base.where(or_(FollowupEntry.company_name.ilike(like), FollowupEntry.contact_person.ilike(like)))
    if result:
        base = base.where(FollowupEntry.result == result)
    if start:
        s0, _ = riyadh_day_bounds_utc(start)
        base = base.where(FollowupEntry.created_at >= s0)
    if end:
        _, e1 = riyadh_day_bounds_utc(end)
        base = base.where(FollowupEntry.created_at < e1)
    total = s.scalar(select(func.count()).select_from(base.subquery())) or 0
    page = max(1, page)
    rows = list(s.scalars(base.order_by(FollowupEntry.created_at.desc())
                          .offset((page - 1) * per).limit(per)))
    return rows, total


def pending_followups(s: Session, user: User, *, overdue_only: bool = False) -> list[FollowupEntry]:
    """المتابعات المعلّقة (لها موعد قادم) لهذا الموظف/الفريق: «متابعات اليوم» أو «المتأخرة».

    نعتمد على الصف الأحدث لكل شركة الذي له موعد، ولم تُنجَز مهمته بعد (Task مفتوحة)."""
    today = riyadh_today()
    _, end_today = riyadh_day_bounds_utc(today)
    start_today, _ = riyadh_day_bounds_utc(today)
    vis = _visible_owner_ids(s, user)
    base = select(FollowupEntry).where(FollowupEntry.next_followup_at.isnot(None))
    if vis is not None:
        base = base.where(FollowupEntry.sales_user_id.in_(vis))
    if overdue_only:
        base = base.where(FollowupEntry.next_followup_at < start_today)
    else:
        base = base.where(FollowupEntry.next_followup_at < end_today)
    rows = list(s.scalars(base.order_by(FollowupEntry.next_followup_at)))
    # استبعاد ما أُنجزت مهمته (إن ارتبط بمهمة) حتى لا تبقى متابعة منتهية ظاهرة
    out = []
    for e in rows:
        if e.task_id:
            t = s.get(Task, e.task_id)
            if t and t.status != "open":
                continue
        out.append(e)
    return out


# ---------------------------------------------------------------- سجل المركبات + الملخص

def add_vehicle(s: Session, user: User, *, company_id: int | None = None, company_name: str = "",
                vehicle_count: int = 0, vehicle_type: str = "", operation_type: str = "",
                subscription_type: str = "", activation_date: date | None = None,
                notes: str = "") -> VehicleRecord:
    company = None
    if company_id:
        company = s.get(Company, company_id)
    elif company_name.strip():
        nn = normalize_name(company_name)
        if nn:
            company = s.scalar(select(Company).where(Company.name_norm == nn, Company.is_test.is_(False)).limit(1))
    rec = VehicleRecord(
        company_id=(company.id if company else None),
        company_name=(company.name if company else company_name.strip())[:300],
        vehicle_count=max(0, int(vehicle_count or 0)),
        vehicle_type=vehicle_type if vehicle_type in VEHICLE_TYPES else "",
        operation_type=operation_type if operation_type in OPERATION_TYPES else "",
        subscription_type=subscription_type if subscription_type in SUBSCRIPTION_TYPES else "",
        activation_date=(activation_date or riyadh_today()), notes=(notes or "").strip(),
        sales_user_id=user.id, sales_name=user.name)
    s.add(rec)
    s.flush()
    if company is not None:
        from .companies import log_activity
        log_activity(s, company.id, "vehicles",
                     f"سجل المركبات: {rec.operation_type or 'عملية'} — {rec.vehicle_count} {rec.vehicle_type}".strip(),
                     rec.notes, user_id=user.id, ref_type="vehicle_record", ref_id=rec.id)
        s.flush()
    return rec


def list_vehicles(s: Session, user: User, *, start: date | None = None, end: date | None = None,
                  owner_id: int | None = None) -> list[VehicleRecord]:
    base = select(VehicleRecord)
    vis = _visible_owner_ids(s, user)
    if vis is not None:
        base = base.where(VehicleRecord.sales_user_id.in_(vis))
    if owner_id:
        base = base.where(VehicleRecord.sales_user_id == owner_id)
    if start:
        base = base.where(VehicleRecord.activation_date >= start)
    if end:
        base = base.where(VehicleRecord.activation_date <= end)
    return list(s.scalars(base.order_by(VehicleRecord.activation_date.desc(), VehicleRecord.id.desc())))


def summary(s: Session, user: User, start: date, end: date, owner_id: int | None = None) -> dict:
    """ملخص «سجل المركبات» للفترة: إجمالي العمليات/المركبات، وتفصيل حسب العملية والاشتراك والنوع،
    ومقارنة المتوقع (مجموع حجم الصفقة في سجل المتابعة بالفترة) بالفعلي (مركبات مفعّلة)."""
    recs = list_vehicles(s, user, start=start, end=end, owner_id=owner_id)
    out = {
        "ops": len(recs), "vehicles": sum(r.vehicle_count for r in recs),
        "by_operation": {k: {"ops": 0, "vehicles": 0} for k in OPERATION_TYPES},
        "by_subscription": {k: {"ops": 0, "vehicles": 0} for k in SUBSCRIPTION_TYPES},
        "by_vehicle": {k: {"ops": 0, "vehicles": 0} for k in VEHICLE_TYPES},
    }
    for r in recs:
        for dim, key in (("by_operation", r.operation_type), ("by_subscription", r.subscription_type),
                         ("by_vehicle", r.vehicle_type)):
            if key and key in out[dim]:
                out[dim][key]["ops"] += 1
                out[dim][key]["vehicles"] += r.vehicle_count
    # المتوقع من سجل المتابعة (حجم الصفقة) مقابل الفعلي (مركبات مفعّلة)
    fbase = select(func.coalesce(func.sum(FollowupEntry.deal_size), 0.0))
    vis = _visible_owner_ids(s, user)
    if vis is not None:
        fbase = fbase.where(FollowupEntry.sales_user_id.in_(vis))
    if owner_id:
        fbase = fbase.where(FollowupEntry.sales_user_id == owner_id)
    s0, _ = riyadh_day_bounds_utc(start)
    _, e1 = riyadh_day_bounds_utc(end)
    fbase = fbase.where(FollowupEntry.created_at >= s0, FollowupEntry.created_at < e1)
    out["expected_deal_size"] = float(s.scalar(fbase) or 0.0)
    out["actual_vehicles"] = out["vehicles"]
    return out


# ---------------------------------------------------------------- تصدير Excel

FOLLOWUP_HEADERS = ["موظف المبيعات", "الشركة", "الشخص الذي تم التواصل معه", "المسمى الوظيفي",
                    "رقم التواصل", "البريد الإلكتروني", "الملاحظات", "حجم الصفقة المتوقع",
                    "تاريخ التواصل", "النتيجة", "موعد المتابعة القادمة"]


def followup_sheet(s: Session, user: User, **filters) -> tuple:
    """ورقة «متابعة العملاء» للتصدير (بنفس حقول الملف المرجعي + التاريخ والنتيجة والموعد)."""
    from .timeutil import fmt, fmt_date
    rows_q, _ = list_entries(s, user, per=100000, **filters)
    rows = [[e.sales_name, e.company_name, e.contact_person, e.title, e.phone, e.email or "",
             e.notes, (e.deal_size if e.deal_size is not None else ""),
             fmt_date(e.contact_date) if e.contact_date else "",
             STATUSES.get(e.result, e.result), fmt(e.next_followup_at) if e.next_followup_at else ""]
            for e in rows_q]
    return ("متابعة العملاء", FOLLOWUP_HEADERS, rows)


def vehicles_sheets(s: Session, user: User, start: date, end: date, owner_id: int | None = None) -> tuple:
    """ورقتا «الملخص» و«سجل المركبات» للتصدير، مع سطر الفترة أعلى الملخص."""
    from .timeutil import fmt_date
    recs = list_vehicles(s, user, start=start, end=end, owner_id=owner_id)
    summ = summary(s, user, start, end, owner_id=owner_id)
    sum_rows = [["الإجمالي", summ["ops"], summ["vehicles"]], ["حسب نوع العملية", "", ""]]
    for k, v in summ["by_operation"].items():
        sum_rows.append([k, v["ops"], v["vehicles"]])
    sum_rows.append(["حسب نوع الاشتراك", "", ""])
    for k, v in summ["by_subscription"].items():
        sum_rows.append([k, v["ops"], v["vehicles"]])
    sum_rows.append(["حسب نوع المركبات", "", ""])
    for k, v in summ["by_vehicle"].items():
        sum_rows.append([k, v["ops"], v["vehicles"]])
    sum_rows.append(["حجم الصفقات المتوقع (من سجل المتابعة)", summ["expected_deal_size"], ""])
    summary_sheet = ("الملخص", ["البند", "عدد العمليات", "عدد المركبات"], sum_rows)
    veh_rows = [[i, r.company_name, r.vehicle_count, r.vehicle_type, r.operation_type, r.subscription_type,
                 fmt_date(r.activation_date) if r.activation_date else "", r.notes, r.sales_name]
                for i, r in enumerate(recs, start=1)]
    veh_sheet = ("سجل المركبات", ["م", "اسم الشركة", "عدد المركبات", "نوع المركبات", "نوع العملية",
                                   "نوع الاشتراك", "تاريخ التفعيل", "ملاحظات", "موظف المبيعات"], veh_rows)
    title_rows = {"الملخص": [["ملخص المبيعات"], ["من تاريخ", start.isoformat(), "إلى تاريخ", end.isoformat()]]}
    return [summary_sheet, veh_sheet], title_rows


def sales_workbook(s: Session, user: User, start: date, end: date, owner_id: int | None = None,
                   **followup_filters) -> tuple:
    """المصنّف الكامل كملف المرجع: الملخص ← سجل المركبات ← متابعة العملاء ← القوائم. يعيد (الأوراق، سطور العنوان)."""
    (summary_sheet, veh_sheet), title_rows = vehicles_sheets(s, user, start, end, owner_id=owner_id)
    fu_sheet = followup_sheet(s, user, start=start, end=end, owner_id=owner_id, **followup_filters)
    # ورقة «القوائم» المرجعية (القيم الثابتة للقوائم المنسدلة)
    n = max(len(VEHICLE_TYPES), len(OPERATION_TYPES), len(SUBSCRIPTION_TYPES))
    list_rows = [[VEHICLE_TYPES[i] if i < len(VEHICLE_TYPES) else "",
                  OPERATION_TYPES[i] if i < len(OPERATION_TYPES) else "",
                  SUBSCRIPTION_TYPES[i] if i < len(SUBSCRIPTION_TYPES) else ""] for i in range(n)]
    lists_sheet = ("القوائم", ["نوع المركبات", "نوع العملية", "نوع الاشتراك"], list_rows)
    return [summary_sheet, veh_sheet, fu_sheet, lists_sheet], title_rows
