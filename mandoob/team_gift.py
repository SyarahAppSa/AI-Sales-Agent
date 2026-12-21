"""«🎁 هدية الفريق» — دفعة فرص مبيعات يومية من ملف Excel ترفعه الإدارة ويراها كل الفريق.

المبدأ:
- قراءة ورقة «فرص المبيعات» بالاعتماد على أسماء الأعمدة (لا مواضعها)، مع كشف تلقائي لصف العناوين.
- قبل النشر: عدّ الجديد والمكرر والذي يحتاج مراجعة.
- النشر يرسل إشعارًا داخليًا للفريق ويفتح الدفعة.
- إعادة رفع نفس الملف (بصمة sha256) تعيد الدفعة نفسها: تُحفظ الملاحظات والإسنادات ولا يتكرر الإشعار.
- «استلام العميل» أول من يضغط يملكه ويظهر للجميع (آمن ضد التزامن)، ثم يسجّل التواصل والمتابعة.
- الربط بسجل المنشأة في المنصة إن طابق الجوال/البريد، وإظهار بيانات الـCRM إن كان عميلًا حاليًا.
"""
from __future__ import annotations

import hashlib
import io
import re
from datetime import date, datetime, timedelta

from sqlalchemy import case, func, select, update

from .models import (Company, Contact, Notification, TeamGiftBatch, TeamGiftLead, User)
from .normalize import normalize_arabic, normalize_name, normalize_phone
from .timeutil import AR_MONTHS, now_utc, riyadh_today

SHEET_NAME = "فرص المبيعات"
MAX_ROWS = 5000
MAX_SCAN_HEADER = 20  # نفحص هذا العدد من الصفوف الأولى بحثًا عن صف العناوين

TOUCH_STATUS = {
    "contacted": "تم التواصل",
    "no_answer": "لم يرد",
    "requested_offer": "طلب عرضًا",
}


class UploadError(Exception):
    pass


# ---------------------------------------------------------------- مطابقة الأعمدة بالاسم

# لكل حقل: كلمات دالّة تظهر في عنوان العمود (بعد التوحيد). الترتيب مهم للجوال (الموحّد قبل «كما نُشر»).
_FIELD_HINTS: dict[str, list[str]] = {
    "name": ["المنشاه", "المنشأة", "الشركه", "الشركة", "المؤسسه", "المؤسسة", "اسم", "name", "company"],
    "sector": ["القطاع", "النشاط", "sector", "activity", "industry"],
    "city": ["المدينه", "المدينة", "city", "region", "المنطقه"],
    "mobile_display": ["كما نشر", "كما نُشر", "الجوال كما", "as published", "raw"],
    "mobile": ["الموحد", "الموحّد", "unified", "normalized", "e164"],
    "email": ["البريد", "الايميل", "ايميل", "email", "mail", "e-mail"],
    "website": ["الموقع", "website", "url", "web", "رابط"],
    "mobile_source": ["مصدر الجوال", "مصدر الرقم", "المصدر", "source"],
    "fit_reason": ["الملاءمه", "الملاءمة", "سبب", "fit", "reason", "ملاحظ"],
}
# حقول جوال عامّة (إن لم نجد عمودًا موحّدًا/كما نُشر صريحًا)
_PHONE_GENERIC = ["الجوال", "الهاتف", "جوال", "هاتف", "phone", "mobile", "tel", "رقم"]


def _norm_header(v) -> str:
    return normalize_arabic("" if v is None else str(v)).strip().lower()


def _match_field(header_norm: str) -> list[str]:
    """أي الحقول قد يمثّلها هذا العنوان (قد يطابق أكثر من حقل، نرجّح لاحقًا)."""
    out = []
    for field, hints in _FIELD_HINTS.items():
        if any(_norm_header(h) in header_norm for h in hints):
            out.append(field)
    return out


def _detect_header_row(grid: list[list]) -> int:
    """أفضل صف عناوين: الأكثر مطابقةً لحقول معروفة (ويحوي الاسم على الأقل)."""
    best_i, best_score = -1, 0
    for i, row in enumerate(grid[:MAX_SCAN_HEADER]):
        fields = set()
        has_phone = False
        for cell in row:
            hn = _norm_header(cell)
            if not hn:
                continue
            for f in _match_field(hn):
                fields.add(f)
            if any(_norm_header(h) in hn for h in _PHONE_GENERIC):
                has_phone = True
        score = len(fields) + (1 if has_phone else 0)
        if "name" in fields and score > best_score:
            best_i, best_score = i, score
    return best_i


def _build_colmap(header_row: list) -> dict[str, int]:
    """يربط كل حقل بعمود واحد. يختار الأنسب عند التعارض، ويُسقط عمود العلامة («x»)."""
    # مرشّحو كل حقل: {field: [col_idx...]}
    cands: dict[str, list[int]] = {f: [] for f in _FIELD_HINTS}
    phone_cols: list[int] = []
    for j, cell in enumerate(header_row):
        hn = _norm_header(cell)
        if not hn:
            continue
        for f in _match_field(hn):
            cands[f].append(j)
        if any(_norm_header(h) in hn for h in _PHONE_GENERIC):
            phone_cols.append(j)

    used: set[int] = set()
    colmap: dict[str, int] = {}

    def take(field: str, j: int):
        colmap[field] = j
        used.add(j)

    # 1) الحقول الصريحة غير الجوال (أول عمود غير مُستخدَم)
    for field in ("name", "sector", "city", "email", "website", "mobile_source", "fit_reason"):
        for j in cands.get(field, []):
            if j not in used:
                take(field, j)
                break
    # 2) الجوال «كما نُشر» و«الموحّد» صراحةً
    for j in cands.get("mobile_display", []):
        if j not in used:
            take("mobile_display", j)
            break
    for j in cands.get("mobile", []):
        if j not in used:
            take("mobile", j)
            break
    # 3) أعمدة جوال عامّة تملأ ما نقص
    generic = [j for j in phone_cols if j not in used]
    if "mobile" not in colmap and generic:
        take("mobile", generic.pop(0))
    if "mobile_display" not in colmap and generic:
        take("mobile_display", generic.pop(0))
    # لو عمود موحّد فقط، استعمله للعرض أيضًا والعكس
    if "mobile" not in colmap and "mobile_display" in colmap:
        colmap["mobile"] = colmap["mobile_display"]
    if "mobile_display" not in colmap and "mobile" in colmap:
        colmap["mobile_display"] = colmap["mobile"]
    return colmap


# ---------------------------------------------------------------- تاريخ الدفعة من الملف

_DATE_RE = re.compile(r"(\d{1,2})\s+([^\s\d]+)\s+(\d{4})")


def _parse_as_of(grid: list[list], header_i: int) -> date | None:
    """يحاول قراءة تاريخ الدفعة من الصفوف التمهيدية (مثل «الثلاثاء 15 ديسمبر 2026»)."""
    for row in grid[: max(header_i, 1)]:
        for cell in row:
            if not cell:
                continue
            txt = normalize_arabic(str(cell))
            m = _DATE_RE.search(txt)
            if not m:
                continue
            day, mon_raw, year = m.group(1), normalize_arabic(m.group(2)), m.group(3)
            for idx, mon in enumerate(AR_MONTHS, start=1):
                if normalize_arabic(mon) in mon_raw or mon_raw in normalize_arabic(mon):
                    try:
                        return date(int(year), idx, int(day))
                    except ValueError:
                        return None
    return None


# ---------------------------------------------------------------- قراءة الملف

def _clean(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def parse_file(data: bytes) -> dict:
    """يقرأ ورقة «فرص المبيعات» (أو أول ورقة) ويعيد الصفوف المهيّأة + تاريخ الدفعة + العناوين المطابَقة."""
    if not data or data[:2] != b"PK":
        raise UploadError("الملف ليس بصيغة .xlsx — احفظه بصيغة Excel (xlsx) وأعد الرفع.")
    try:
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as e:  # noqa: BLE001
        raise UploadError(f"تعذّرت قراءة الملف ({type(e).__name__}). احفظه بصيغة xlsx وأعد الرفع.")
    ws = None
    for cand in wb.worksheets:
        if cand.title.strip() == SHEET_NAME:
            ws = cand
            break
    if ws is None:
        ws = wb.worksheets[0] if wb.worksheets else None
    if ws is None:
        raise UploadError("الملف فارغ.")
    sheet_title = ws.title
    grid: list[list] = []
    for raw in ws.iter_rows(values_only=True):
        grid.append(list(raw) if raw else [])
        if len(grid) >= MAX_ROWS + MAX_SCAN_HEADER:
            break
    wb.close()
    if not grid:
        raise UploadError("الورقة فارغة.")

    header_i = _detect_header_row(grid)
    if header_i < 0:
        raise UploadError("لم أجد صف عناوين فيه «اسم المنشأة» على الأقل. تأكد من ورقة «فرص المبيعات».")
    colmap = _build_colmap(grid[header_i])
    if "name" not in colmap:
        raise UploadError("لم أجد عمود اسم المنشأة. أضف عمودًا باسم «المنشأة» أو «اسم الشركة».")
    as_of = _parse_as_of(grid, header_i)

    rows: list[dict] = []
    for grow in grid[header_i + 1:]:
        def cell(field: str) -> str:
            j = colmap.get(field)
            return _clean(grow[j]) if (j is not None and j < len(grow)) else ""

        name = cell("name")
        if not name and not cell("mobile") and not cell("mobile_display"):
            continue  # صف فارغ
        mobile_disp = cell("mobile_display") or cell("mobile")
        mobile_uni = cell("mobile") or cell("mobile_display")
        e164 = normalize_phone(mobile_uni) or normalize_phone(mobile_disp) or ""
        rows.append({
            "name": name,
            "sector": cell("sector"),
            "city": cell("city"),
            "mobile_display": mobile_disp,
            "mobile": mobile_uni,
            "mobile_e164": e164,
            "email": (cell("email") or "").lower() or None,
            "website": cell("website") or None,
            "mobile_source": cell("mobile_source") or None,
            "fit_reason": cell("fit_reason"),
        })
        if len(rows) >= MAX_ROWS:
            break
    if not rows:
        raise UploadError("لم أجد أي صف بيانات تحت العناوين.")
    return {"sheet": sheet_title, "as_of": as_of, "colmap": colmap, "rows": rows,
            "fields": sorted(colmap.keys())}


def file_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------- الربط بالمنصة والـCRM

def _match_company(s, lead: dict) -> Company | None:
    """يطابق الفرصة بسجل منشأة قائم عبر الجوال (E.164) ثم البريد."""
    e164 = lead.get("mobile_e164")
    if e164:
        cid = s.scalar(select(Contact.company_id).where(Contact.kind == "phone", Contact.value == e164).limit(1))
        if cid:
            return s.get(Company, cid)
    email = lead.get("email")
    if email:
        cid = s.scalar(select(Contact.company_id).where(
            Contact.kind == "email", Contact.value == email.lower()).limit(1))
        if cid:
            return s.get(Company, cid)
    return None


def _crm_summary(c: Company) -> str | None:
    """لقطة قصيرة لعرضها إن كان عميلًا حاليًا في الـCRM."""
    if not c or not c.crm_id:
        return None
    from .timeutil import fmt
    bits = []
    if c.crm_owner_name:
        bits.append(f"المسؤول في الـCRM: {c.crm_owner_name}")
    if c.crm_status:
        bits.append(f"الحالة: {c.crm_status}")
    last = c.contact_status_at or c.last_note_at or c.contacted_at or c.crm_synced_at
    if last:
        bits.append(f"آخر تواصل: {fmt(last)}")
    if c.crm_notes:
        bits.append(f"ملاحظات الـCRM: {c.crm_notes[:200]}")
    return " · ".join(bits) if bits else "عميل حالي في الـCRM"


# ---------------------------------------------------------------- إنشاء/إيجاد الدفعة (idempotent)

def _find_batch_for_file(s, data: bytes) -> TeamGiftBatch | None:
    """الدفعة التي سبق أن استُوعب فيها هذا الملف بالضبط (بصمة sha) — للرفع المتكرر."""
    sha = file_sha256(data)
    for b in s.scalars(select(TeamGiftBatch).order_by(TeamGiftBatch.id.desc())):
        if b.file_sha256 == sha or any((x or {}).get("sha") == sha for x in (b.sources or [])):
            return b
    return None


def ingest_file(s, user: User, data: bytes, source_filename: str) -> dict:
    """يستوعب ملفًا في «هدية الفريق» الواحدة التراكمية: كل رفع يُضاف لنفس الهدية الجارية.

    - إعادة رفع نفس الملف (بصمة sha) = لا شيء (بلا تكرار ولا إشعار).
    - عميل موجود سلفًا في الهدية = يُتجاوز (لا يُحذف ولا يُكرَّر).
    - عميل جديد = يُضاف؛ الإجمالي = السابق + الجديد، يراه كل الموظفين في قائمة واحدة.
    يعيد: {batch, created, dup_file, added, skipped, counts, notified}.
    """
    # 1) رفع متكرر لنفس الملف
    dup_b = _find_batch_for_file(s, data)
    if dup_b is not None:
        return {"batch": dup_b, "created": False, "dup_file": True, "added": 0, "skipped": 0,
                "counts": dup_b.counts or {}, "notified": 0}

    sha = file_sha256(data)
    parsed = parse_file(data)
    today = riyadh_today()

    # 2) الهدية الجارية الواحدة (أحدث دفعة غير مدموجة) أو إنشاؤها — تراكمية، لا تنقسم حسب التاريخ
    batch = s.scalar(select(TeamGiftBatch).where(TeamGiftBatch.status != "merged").order_by(TeamGiftBatch.id.desc()))
    created = batch is None
    if created:
        batch = TeamGiftBatch(
            title="هدية الفريق", as_of=today, source_filename=source_filename[:300], file_sha256=sha,
            sheet=parsed["sheet"], status="draft",
            uploaded_by=user.id, uploaded_by_name=user.name, sources=[])
        s.add(batch)
        s.flush()
    else:
        batch.as_of = today   # تاريخ آخر إضافة (نضارة العرض فقط، لا يؤثر على التجميع)

    # مفاتيح الهدية الحالية لمنع التكرار: العميل الموجود يُتجاوز، لا يُحذف ولا يُكرَّر
    this_keys = {k for (k,) in s.execute(
        select(TeamGiftLead.dedupe_key).where(TeamGiftLead.batch_id == batch.id, TeamGiftLead.dedupe_key != ""))}
    start_idx = (s.scalar(select(func.max(TeamGiftLead.row_idx)).where(TeamGiftLead.batch_id == batch.id)) or -1) + 1

    # مطابقة مجمّعة بالمنصة/الـCRM: استعلامان (مُجزّآن) بدل استعلام لكل صف — يقضي على N+1
    # ويستخدم الفهرس (البريد مخزَّن بأحرف صغيرة فلا حاجة لـ func.lower).
    def _chunked(seq, n=900):
        seq = list(seq)
        for i in range(0, len(seq), n):
            yield seq[i:i + n]

    want_phones = {r["mobile_e164"] for r in parsed["rows"] if r.get("mobile_e164")}
    want_emails = {(r["email"] or "").lower() for r in parsed["rows"] if r.get("email")}
    phone_to_cid: dict[str, int] = {}
    for part in _chunked(want_phones):
        for cid, val in s.execute(select(Contact.company_id, Contact.value).where(
                Contact.kind == "phone", Contact.value.in_(part))):
            phone_to_cid.setdefault(val, cid)
    email_to_cid: dict[str, int] = {}
    for part in _chunked(want_emails):
        for cid, val in s.execute(select(Contact.company_id, Contact.value).where(
                Contact.kind == "email", Contact.value.in_(part))):
            email_to_cid.setdefault(val, cid)
    need_ids = set(phone_to_cid.values()) | set(email_to_cid.values())
    comp_by_id: dict[int, Company] = {}
    for part in _chunked(need_ids):
        for c in s.scalars(select(Company).where(Company.id.in_(part))):
            comp_by_id[c.id] = c

    def _resolve(r) -> Company | None:
        e164 = r.get("mobile_e164")
        if e164 and e164 in phone_to_cid:
            return comp_by_id.get(phone_to_cid[e164])
        em = (r.get("email") or "").lower()
        if em and em in email_to_cid:
            return comp_by_id.get(email_to_cid[em])
        return None

    added = skipped = 0
    for r in parsed["rows"]:
        has_contact = bool(r["mobile_e164"] or r["mobile"])
        key = r["mobile_e164"] or ("name:" + normalize_name(r["name"]))
        if not r["name"] and not has_contact:
            continue  # صف فارغ تمامًا
        if key in this_keys:
            skipped += 1  # نفس العميل موجود في الدفعة (ملف آخر اليوم) — لا يُكرّر
            continue
        if not r["name"] or not has_contact:
            flag = "review"
        else:
            flag = "new"
        this_keys.add(key)
        company = _resolve(r)
        s.add(TeamGiftLead(
            batch_id=batch.id, row_idx=start_idx + added, dedupe_key=key,
            name=r["name"][:300], sector=r["sector"][:200], city=r["city"][:120],
            mobile_display=r["mobile_display"][:80], mobile=r["mobile"][:40], mobile_e164=r["mobile_e164"][:40],
            email=(r["email"] or None), website=(r["website"] or None),
            mobile_source=(r["mobile_source"] or None), fit_reason=r["fit_reason"],
            company_id=(company.id if company else None),
            crm_id=(company.crm_id if company and company.crm_id else None),
            crm_summary=_crm_summary(company) if company else None,
            is_duplicate=False, flag=flag))
        added += 1

    srcs = list(batch.sources or [])
    srcs.append({"name": source_filename[:200], "sha": sha, "rows": len(parsed["rows"]),
                 "added": added, "skipped": skipped, "at": now_utc().isoformat(timespec="minutes")})
    batch.sources = srcs
    if not batch.file_sha256:
        batch.file_sha256 = sha
    s.flush()
    batch.counts = _counts(s, batch.id)

    # إن كانت الدفعة منشورة سلفًا، أبلغ الفريق بالإضافة فقط
    notified = 0
    if batch.status == "published" and added:
        notified = _notify_added(s, batch, added)
    return {"batch": batch, "created": created, "dup_file": False, "added": added,
            "skipped": skipped, "counts": batch.counts, "notified": notified}


def get_or_create_batch(s, user: User, data: bytes, source_filename: str) -> tuple[TeamGiftBatch, bool]:
    """غلاف توافقي: يستوعب الملف في دفعة اليوم ويعيد (الدفعة، أُنشئت الآن؟)."""
    r = ingest_file(s, user, data, source_filename)
    return r["batch"], r["created"]


def _notify_added(s, batch: TeamGiftBatch, added: int) -> int:
    n = 0
    title = f"🎁 هدية الفريق: أُضيفت {added} فرصة"
    body = (f"أُضيفت {added} فرصة جديدة إلى «{batch.title}» (الإجمالي {batch.counts.get('total', 0)}). "
            "افتح «🎁 هدية الفريق» لعرضها.")
    for (uid,) in s.execute(select(User.id).where(User.active.is_(True), User.role.in_(("admin", "manager", "rep")))):
        s.add(Notification(user_id=uid, title=title, body=body))
        n += 1
    return n


def _counts(s, batch_id: int) -> dict:
    rows = list(s.scalars(select(TeamGiftLead).where(TeamGiftLead.batch_id == batch_id)))
    b = s.get(TeamGiftBatch, batch_id)
    return {
        "total": len(rows),
        "new": sum(1 for r in rows if r.flag == "new"),
        "duplicate": sum(1 for r in rows if r.flag == "duplicate"),
        "needs_review": sum(1 for r in rows if r.flag == "review"),
        "with_email": sum(1 for r in rows if r.email),
        "files": len(b.sources or []) if b else 1,
    }


# ---------------------------------------------------------------- النشر + الإشعار الداخلي

def publish(s, batch: TeamGiftBatch, user: User) -> int:
    """ينشر الدفعة ويرسل إشعارًا داخليًا للفريق مرة واحدة. يعيد عدد المُشعَرين (0 إن سبق النشر)."""
    if batch.status == "published" and batch.notified:
        return 0
    batch.status = "published"
    if batch.published_at is None:
        batch.published_at = now_utc()
        batch.published_by_name = user.name
    batch.counts = _counts(s, batch.id)
    n = 0
    if not batch.notified:
        c = batch.counts
        title = f"🎁 هدية الفريق: {c.get('new', 0)} فرصة جديدة"
        body = (f"نُشرت دفعة «{batch.title}» ({c.get('total', 0)} منشأة، منها {c.get('new', 0)} جديدة). "
                "افتح «🎁 هدية الفريق» لعرض عملاء اليوم واستلامهم.")
        for (uid,) in s.execute(select(User.id).where(User.active.is_(True), User.role.in_(("admin", "manager", "rep")))):
            s.add(Notification(user_id=uid, title=title, body=body))
            n += 1
        batch.notified = True
    return n


# ---------------------------------------------------------------- استلام العميل (آمن ضد التزامن)

def claim(s, lead: TeamGiftLead, user: User) -> tuple[bool, str]:
    """أول من يستلم يملكه. يعيد (نجح؟، رسالة). محمي بتحديث شرطي ذرّي على claimed_by_id IS NULL."""
    if lead.claimed_by_id:
        if lead.claimed_by_id == user.id:
            return True, "هذا العميل مُستلَم باسمك."
        return False, f"استلمه {lead.claimed_by_name} قبلك."
    res = s.execute(
        update(TeamGiftLead)
        .where(TeamGiftLead.id == lead.id, TeamGiftLead.claimed_by_id.is_(None))
        .values(claimed_by_id=user.id, claimed_by_name=user.name, claimed_at=now_utc()))
    if res.rowcount == 1:
        s.expire(lead)
        return True, "تم استلام العميل باسمك — يظهر لبقية الفريق الآن."
    s.expire(lead)
    other = lead.claimed_by_name or "موظف آخر"
    return False, f"استلمه {other} في اللحظة نفسها."


def touch(s, lead: TeamGiftLead, user: User, status: str, note: str, followup_at: datetime | None,
          confirm: bool = False) -> tuple[bool, str]:
    """يسجّل نتيجة التواصل + ملاحظة + موعد متابعة. من استلم العميل (أو الإدارة) فقط."""
    from .permissions import is_admin
    if status not in TOUCH_STATUS:
        return False, "اختر نتيجة التواصل."
    if lead.claimed_by_id and lead.claimed_by_id != user.id and not is_admin(user):
        return False, f"هذا العميل مُستلَم بواسطة {lead.claimed_by_name}."
    # إن لم يكن مُستلمًا بعد، فتسجيل التواصل يستلمه تلقائيًا باسم المسجّل
    if not lead.claimed_by_id:
        lead.claimed_by_id, lead.claimed_by_name, lead.claimed_at = user.id, user.name, now_utc()
    hist = list(lead.history or [])
    if lead.contact_status:
        hist.append({"status": lead.contact_status, "note": lead.note,
                     "by": lead.touched_by_name, "at": lead.touched_at.isoformat(timespec="minutes") if lead.touched_at else ""})
    lead.contact_status = status
    lead.note = (note or "").strip()[:500]
    lead.next_followup_at = followup_at
    lead.touched_by_id, lead.touched_by_name, lead.touched_at = user.id, user.name, now_utc()
    lead.history = hist[-20:]
    # تسجيل أثر على سجل المنشأة في المنصة إن كان مرتبطًا (لتوحيد السجل الزمني)
    if lead.company_id:
        _log_company_activity(s, lead, user, status)
    return True, f"سُجّل «{TOUCH_STATUS[status]}» — يظهر لكل الفريق الآن."


def _log_company_activity(s, lead: TeamGiftLead, user: User, status: str) -> None:
    from .models import Activity
    s.add(Activity(company_id=lead.company_id, kind="team_gift", user_id=user.id,
                   title=f"هدية الفريق: {TOUCH_STATUS.get(status, status)}",
                   details=(lead.note or "")[:300], ref_type="team_gift_lead", ref_id=lead.id))


# ---------------------------------------------------------------- استعلامات العرض

def latest_batch(s) -> TeamGiftBatch | None:
    return s.scalar(select(TeamGiftBatch).where(TeamGiftBatch.status == "published")
                    .order_by(TeamGiftBatch.as_of.desc(), TeamGiftBatch.id.desc()).limit(1))


def list_batches(s, include_drafts: bool = False):
    q = select(TeamGiftBatch).order_by(TeamGiftBatch.as_of.desc(), TeamGiftBatch.id.desc())
    if not include_drafts:
        q = q.where(TeamGiftBatch.status == "published")
    return list(s.scalars(q))


def batch_leads(s, batch_id: int, *, q: str = "", city: str = "", sector: str = "",
                scope: str = "available", owner_id: int | None = None,
                page: int = 1, per: int = 60) -> tuple[list[TeamGiftLead], int, dict]:
    """صفوف الدفعة مع بحث/فلاتر + ترقيم + قيم الفلاتر المتاحة.

    scope:
      available = لم يستلمها أحد (لوحة السحب — الافتراضي)
      mine      = استلمها هذا الموظف (owner_id)
      all       = كل الصفوف (عرض المدير)؛ مع owner_id = صفوف موظف محدد
    """
    base = select(TeamGiftLead).where(TeamGiftLead.batch_id == batch_id)
    if scope == "available":
        base = base.where(TeamGiftLead.claimed_by_id.is_(None))
    elif scope == "mine":
        base = base.where(TeamGiftLead.claimed_by_id == owner_id)
    elif scope == "all" and owner_id:
        base = base.where(TeamGiftLead.claimed_by_id == owner_id)
    if q:
        like = f"%{q.strip()}%"
        base = base.where(TeamGiftLead.name.ilike(like))
    if city:
        base = base.where(TeamGiftLead.city == city)
    if sector:
        base = base.where(TeamGiftLead.sector == sector)
    total = s.scalar(select(func.count()).select_from(base.subquery())) or 0
    page = max(1, page)
    # المتاحة بترتيب الملف؛ المستلَمة بالأحدث استلامًا أولًا
    order = TeamGiftLead.row_idx if scope == "available" else TeamGiftLead.claimed_at.desc()
    rows = list(s.scalars(base.order_by(order).offset((page - 1) * per).limit(per)))
    cities = [c for (c,) in s.execute(select(TeamGiftLead.city).where(
        TeamGiftLead.batch_id == batch_id, TeamGiftLead.city != "").distinct().order_by(TeamGiftLead.city))]
    sectors = [c for (c,) in s.execute(select(TeamGiftLead.sector).where(
        TeamGiftLead.batch_id == batch_id, TeamGiftLead.sector != "").distinct().order_by(TeamGiftLead.sector))]
    return rows, total, {"cities": cities, "sectors": sectors}


def scope_counts(s, batch_id: int, user_id: int | None) -> dict:
    """عدّادات التبويبات: متاح (لم يُستلَم) · استلمتُ (owner) · مستلَم إجمالًا."""
    def cnt(*conds):
        q = select(func.count()).select_from(TeamGiftLead).where(TeamGiftLead.batch_id == batch_id, *conds)
        return s.scalar(q) or 0
    return {
        "available": cnt(TeamGiftLead.claimed_by_id.is_(None)),
        "mine": cnt(TeamGiftLead.claimed_by_id == user_id) if user_id else 0,
        "claimed": cnt(TeamGiftLead.claimed_by_id.isnot(None)),
    }


def claimed_owners(s, batch_id: int) -> list[dict]:
    """الموظفون الذين استلموا من هذه الدفعة مع عدد ما استلموه (لفلتر المدير)."""
    rows = s.execute(
        select(TeamGiftLead.claimed_by_id, TeamGiftLead.claimed_by_name, func.count())
        .where(TeamGiftLead.batch_id == batch_id, TeamGiftLead.claimed_by_id.isnot(None))
        .group_by(TeamGiftLead.claimed_by_id, TeamGiftLead.claimed_by_name)
        .order_by(func.count().desc())).all()
    return [{"id": r[0], "name": r[1], "count": r[2]} for r in rows]


def owner_breakdown(s, batch_id: int) -> list[dict]:
    """ملخّص لكل موظف: كم استلم، وتوزيع نتائج التواصل (طلب عرضًا/تم التواصل/لم يرد/لم يُتابَع بعد)."""
    cs = TeamGiftLead.contact_status
    def _sum(cond):
        return func.sum(case((cond, 1), else_=0))
    rows = s.execute(
        select(
            TeamGiftLead.claimed_by_id, TeamGiftLead.claimed_by_name, func.count(),
            _sum(cs == "requested_offer"), _sum(cs == "contacted"), _sum(cs == "no_answer"),
            _sum((cs.is_(None)) | (cs == "")),
        ).where(TeamGiftLead.batch_id == batch_id, TeamGiftLead.claimed_by_id.isnot(None))
        .group_by(TeamGiftLead.claimed_by_id, TeamGiftLead.claimed_by_name)
        .order_by(func.count().desc())).all()
    return [{"id": r[0], "name": r[1], "claimed": r[2],
             "requested_offer": int(r[3] or 0), "contacted": int(r[4] or 0),
             "no_answer": int(r[5] or 0), "pending": int(r[6] or 0)} for r in rows]


RELEASE_DAYS = 3  # إرجاع عميل الهدية المستلَم بلا أي تواصل للمتاح بعد هذه المدة


def release_stale_claims(s, days: int = RELEASE_DAYS, notify: bool = True) -> list[dict]:
    """يُرجع للمتاحة كل عميل مُستلَم منذ أكثر من `days` يومًا بلا أي تواصل مسجَّل.

    لا يمسّ من سُجّل له أي نتيجة تواصل (contact_status). يُشعِر الموظف السابق اختياريًا.
    يعيد قائمة بما حُرّر: {lead_id, name, former_owner_id, former_owner_name}.
    """
    cutoff = now_utc() - timedelta(days=days)
    stale = list(s.scalars(
        select(TeamGiftLead).where(
            TeamGiftLead.claimed_by_id.isnot(None),
            (TeamGiftLead.contact_status.is_(None)) | (TeamGiftLead.contact_status == ""),
            TeamGiftLead.claimed_at.isnot(None),
            TeamGiftLead.claimed_at <= cutoff)))
    released = []
    for lead in stale:
        info = {"lead_id": lead.id, "name": lead.name,
                "former_owner_id": lead.claimed_by_id, "former_owner_name": lead.claimed_by_name}
        if notify and lead.claimed_by_id:
            s.add(Notification(user_id=lead.claimed_by_id, company_id=lead.company_id,
                               title="أُعيد عميل هدية للمتاح",
                               body=(f"«{lead.name}» أُعيد إلى العملاء المتاحين لعدم تسجيل أي تواصل خلال {days} أيام. "
                                     "يمكنك استلامه من جديد إن أردت.")[:800]))
        lead.claimed_by_id = None
        lead.claimed_by_name = ""
        lead.claimed_at = None
        released.append(info)
    return released
