"""«حملة بريدية من ملف Excel» — مركز التسويق الذكي.

يرفع المالك ملف Excel بعمودين فقط (اسم الشركة + البريد الإلكتروني)، يكتب العرض مرّة واحدة،
وكل شركة تستلم رسالتها باسمها عبر الرمز {اسم_الشركة}.

مبدأ الامتثال: رفع الملف ليس موافقة تسويقية. نُطابق كل بريد بشركة مسجّلة في المنصة ونطبّق
الأهلية القائمة (marketable + قائمة الإيقاف + الموافقة)؛ غير المؤهّل لا يُرسَل له ويظهر «محظور» بالسبب.

يعيد استخدام محرّك الحملات القائم بالكامل: MarketingCampaign + MarketingSend + مزوّد الإرسال + صندوق التجربة،
فالإرسال الفعلي يمرّ بنفس بوّابات الأمان (المحرّك مُفعّل + سقف يومي > ٠ + صلاحية الإطلاق). التخصيص لكل صف
يأتي من اسم الشركة في ملف Excel (لا من اسم الشركة في قاعدة البيانات)، حفاظًا على المطابقة التي طلبها المالك.
"""
from __future__ import annotations

import io
import re

from sqlalchemy import func, or_, select

from . import marketing as MK
from .campaigns import COMPANY_TOKEN, _apply_placeholders, has_unresolved_company_token, preferred_account
from .models import Company, Contact, MarketingCampaign, MarketingSend, Suppression, User
from .outreach import is_suppressed

# عناوين النموذج (العمودان المطلوبان) — ملاحظة: «اسم الشركة» عنوان العمود، والرمز للتخصيص هو {اسم_الشركة}
NAME_HEADER = "اسم الشركة"
EMAIL_HEADER = "البريد الإلكتروني"
TEMPLATE_HEADERS = [NAME_HEADER, EMAIL_HEADER]
MAX_ROWS = 2000  # حدّ أمان لحجم الملف المرفوع

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")

# حالات الصف في جدول المراجعة
ST_ELIGIBLE = "eligible"      # مؤهّلة — ستُرسَل
ST_INVALID = "invalid"        # بريد غير صالح — مستبعدة
ST_DUPLICATE = "duplicate"    # بريد مكرر — مستبعدة
ST_REVIEW = "review"          # للمراجعة (تعارض اسم/اسم فارغ) — تُصحَّح قبل الإرسال
ST_BLOCKED = "blocked"        # محظورة بالامتثال (أهلية/إيقاف/موافقة)

STATUS_AR = {
    ST_ELIGIBLE: "مؤهّلة — ستُرسَل",
    ST_INVALID: "بريد غير صالح",
    ST_DUPLICATE: "بريد مكرر",
    ST_REVIEW: "للمراجعة",
    ST_BLOCKED: "محظورة",
}


# ---------------------------------------------------------------- نموذج Excel (تنزيل)

def template_bytes() -> bytes:
    """نموذج .xlsx بعمودين معنونين وصفّين توضيحيين — ورقة RTL عربية."""
    from .xlsx import workbook
    rows = [["شركة المثال للتجارة", "info@example.com"],
            ["مؤسسة النموذج", "contact@example.com"]]
    title = {"الشركات": [["نموذج حملة بريدية — عمودان فقط: اسم الشركة والبريد الإلكتروني",
                          "احذف الصفّين التوضيحيين قبل الرفع"]]}
    return workbook([("الشركات", TEMPLATE_HEADERS, rows)], title)


# ---------------------------------------------------------------- قراءة الملف المرفوع

class UploadError(Exception):
    pass


def _clean(v) -> str:
    return "" if v is None else str(v).strip()


def _looks_header(name: str, email: str) -> bool:
    """هل هذا الصف عنوان الأعمدة؟ (البريد ليس بريدًا صالحًا، وأحد الحقول يطابق عنوانًا معروفًا)."""
    e = email.strip().lower()
    if _EMAIL_RE.match(e):
        return False
    hints = {NAME_HEADER, EMAIL_HEADER, "name", "company", "email", "الشركة", "بريد", "اسم"}
    return any(h in name or h in email for h in hints)


def parse_rows(data: bytes) -> list[dict]:
    """يقرأ .xlsx ويعيد صفوفًا خامًا [{row, name, email}] من العمودين الأولين (يتخطّى صف العناوين)."""
    if not data or data[:2] != b"PK":
        raise UploadError("الملف ليس بصيغة .xlsx — احفظه بصيغة Excel (xlsx) وأعد الرفع.")
    try:
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as e:  # noqa: BLE001
        raise UploadError(f"تعذّرت قراءة الملف ({type(e).__name__}). احفظه بصيغة xlsx وأعد الرفع.")
    ws = wb.worksheets[0] if wb.worksheets else None
    if ws is None:
        raise UploadError("الملف فارغ.")
    out: list[dict] = []
    started = False  # نتخطّى صفوف العنوان/التعريف في أعلى الورقة حتى أول صف بيانات
    for idx, raw in enumerate(ws.iter_rows(values_only=True)):
        cells = list(raw) if raw else []
        name = _clean(cells[0] if len(cells) > 0 else "")
        email = _clean(cells[1] if len(cells) > 1 else "")
        if not name and not email:
            continue  # صف فارغ (ولو بين العنوان والعناوين)
        if not started and _looks_header(name, email):
            continue  # سطر تعريفي أو صف العناوين
        started = True
        out.append({"row": idx + 1, "name": name, "email": email})
        if len(out) >= MAX_ROWS:
            break
    wb.close()
    if not out:
        raise UploadError("لم أجد أي صف بيانات — تأكد أن العمود الأول اسم الشركة والثاني البريد الإلكتروني.")
    return out


# ---------------------------------------------------------------- الأهلية (إعادة استخدام منطق المنصة)

def _match_company(s, email: str) -> Company | None:
    """يطابق البريد بشركة مسجّلة عبر جهة اتصال بريدية (يفضّل الموثّقة)."""
    cid = s.scalar(select(Contact.company_id).where(
        Contact.kind == "email", func.lower(Contact.value) == email)
        .order_by(Contact.verified.desc(), Contact.id))
    return s.get(Company, cid) if cid else None


def _email_suppressed(s, email: str) -> str | None:
    """فحص مباشر لقائمة الإيقاف على البريد/النطاق (لبريد لا يطابق أي شركة)."""
    from .normalize import domain_of
    dom = domain_of(email)
    conds = [(Suppression.kind == "email") & (Suppression.value == email)]
    if dom:
        conds.append((Suppression.kind == "domain") & (Suppression.value == dom))
    row = s.scalar(select(Suppression).where(or_(*conds), Suppression.channel.in_(["all", "email"])).limit(1))
    return (row.reason or "ضمن قائمة إيقاف التواصل") if row else None


def email_eligibility(s, email: str) -> tuple[bool, str, int | None]:
    """(مؤهّل؟، السبب، معرّف الشركة) لبريد مستورد — يعيد استخدام أهلية مركز التسويق.

    رفع الملف ليس موافقة: البريد الذي لا يطابق شركة مسجّلة لا أساس تواصل له فيُحظر.
    """
    c = _match_company(s, email)
    if c is not None:
        ok, why = MK.marketable(s, c, "email")
        return ok, why, c.id
    why = _email_suppressed(s, email)
    if why:
        return False, "ضمن قائمة الإيقاف", None
    if MK.settings(s).get("require_explicit_consent", True):
        return False, "لا أساس تواصل مسجّل (رفع الملف ليس موافقة)", None
    return False, "الشركة غير معروفة في المنصة", None


# ---------------------------------------------------------------- مراجعة الصفوف (جدول الحالة)

def review(s, raw_rows: list[dict]) -> dict:
    """يصنّف كل صف: مؤهّل/غير صالح/مكرر/للمراجعة/محظور، مع إعادة استخدام الأهلية.

    - البريد غير الصالح: مستبعد.
    - نفس البريد باسمين مختلفين: كل تلك الصفوف «للمراجعة» (لا نختار اسمًا تلقائيًا).
    - نفس البريد بنفس الاسم مكرّرًا: يُبقى الأول ويُستبعد الباقي كـ«مكرر».
    - الاسم فارغ: «للمراجعة» (يحتاج تصحيحًا قبل الإرسال).
    - ثم الأهلية: مؤهّل أو «محظور» بالسبب.
    """
    rows = [dict(r) for r in raw_rows]
    for r in rows:
        r["email"] = (r.get("email") or "").strip().lower()
        r["name"] = (r.get("name") or "").strip()

    # تجميع حسب البريد الصالح لاكتشاف التعارض/التكرار
    groups: dict[str, list[dict]] = {}
    for r in rows:
        if _EMAIL_RE.match(r["email"]):
            groups.setdefault(r["email"], []).append(r)

    for r in rows:
        email = r["email"]
        if not _EMAIL_RE.match(email):
            r["status"], r["reason"] = ST_INVALID, "صيغة البريد غير صحيحة"
            continue
        grp = groups[email]
        distinct_names = {g["name"].casefold() for g in grp if g["name"]}
        if len(distinct_names) > 1:
            r["status"], r["reason"] = ST_REVIEW, "نفس البريد مُسند لاسمي شركة مختلفين"
            continue
        if r is not grp[0]:
            r["status"], r["reason"] = ST_DUPLICATE, "بريد مكرر — أُبقي الصف الأول"
            continue
        if not r["name"]:
            r["status"], r["reason"] = ST_REVIEW, "اسم الشركة فارغ — صحّحه قبل الإرسال"
            continue
        ok, why, cid = email_eligibility(s, email)
        if ok:
            r["status"], r["reason"], r["company_id"] = ST_ELIGIBLE, "مؤهّلة", cid
        else:
            r["status"], r["reason"], r["company_id"] = ST_BLOCKED, why, cid

    for r in rows:
        r["label"] = STATUS_AR.get(r["status"], r["status"])

    counts = {k: 0 for k in STATUS_AR}
    reasons: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] += 1
        if r["status"] in (ST_BLOCKED, ST_INVALID, ST_REVIEW):
            reasons[r["reason"]] = reasons.get(r["reason"], 0) + 1
    return {"rows": rows, "counts": counts, "reasons": reasons,
            "eligible": counts[ST_ELIGIBLE], "total": len(rows)}


# ---------------------------------------------------------------- إنشاء الحملة من المراجعة

def build_campaign(s, user: User, name: str, subject: str, body: str, rev: dict,
                   *, mark_as_offer: bool = False) -> MarketingCampaign:
    """ينشئ مسودّة حملة من نتيجة المراجعة: مستلم لكل صف مؤهّل باسمه من ملف Excel.

    يحفظ جدول المراجعة الكامل في build_summary['excel_rows'] لعرضه، ويجهّز MarketingSend للمؤهّلين فقط.
    """
    acct = preferred_account(s)
    eligible = [r for r in rev["rows"] if r["status"] == ST_ELIGIBLE]
    c = rev["counts"]
    summary = {
        "source": "excel",
        "excel_rows": [{"row": r["row"], "name": r["name"], "email": r["email"],
                        "status": r["status"], "label": r["label"], "reason": r.get("reason", "")}
                       for r in rev["rows"]],
        "selected": rev["total"],
        "eligible": c[ST_ELIGIBLE],
        "excluded": c[ST_INVALID] + c[ST_BLOCKED],
        "dedup_removed": c[ST_DUPLICATE],
        "needs_review": c[ST_REVIEW],
        "reasons": rev["reasons"],
        "tests": [],
    }
    camp = MarketingCampaign(
        name=(name or "حملة بريدية من ملف Excel")[:200], status="draft",
        subject=subject[:300], body=body, mark_as_offer=bool(mark_as_offer),
        created_by=user.id, created_by_name=user.name,
        mail_account_id=(acct.id if acct else None),
        build_summary=summary, total=len(eligible))
    s.add(camp)
    s.flush()
    for r in eligible:
        s.add(MarketingSend(campaign_id=camp.id, company_id=r["company_id"],
                            company_name=r["name"][:300], email=r["email"], status="queued"))
    return camp


def row_needs_correction(name: str, subject: str, body: str) -> bool:
    """هل يحتاج الصف تصحيحًا؟ الاسم فارغ، أو بقي رمز {اسم_الشركة} حرفيًا بعد الاستبدال."""
    if not (name or "").strip():
        return True
    rendered = _apply_placeholders(subject or "", name) + "\n" + _apply_placeholders(body or "", name)
    return has_unresolved_company_token(rendered)
