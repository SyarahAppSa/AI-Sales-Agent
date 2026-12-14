"""مركز التسويق الذكي (AI Marketing Center) — المرحلة الأولى: الذكاء التجاري والأهلية والتحليلات.

واقع المنصة (من تدقيق قاعدة البيانات): هذه أداة مبيعات B2B على قاعدة شركات، لا متجر إلكتروني.
لذلك «العميل» = منشأة (Company)، و«التسويق» = إعادة تنشيط قاعدة الشركات بالتواصل المعتمد، لا استرداد مدفوعات.

هذه الوحدة برمجية بحتة (بلا ذكاء اصطناعي وبلا إرسال وبلا صرف) — تمثّل منطق الوكيل الأول (Customer Intelligence)
والأهلية والتحليلات. الإرسال والمحتوى الذكي يأتيان في مراحل لاحقة بعد اعتماد الموافقات ونطاق البريد.

مبادئ: الحسابات والتقسيم والأهلية بالبرمجة التقليدية (حتمية وقابلة للتفسير)؛ لا تُرسل بيانات شخصية لأي مزوّد؛
التواصل فقط مع المؤهلين (بريد منشور + أساس تواصل + غير موقوف + ليس عميلًا حاليًا ولا بيانات تجريبية).
"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, select

from .models import Company, Consent, Setting
from .timeutil import now_utc

# ---------------------------------------------------------------- الإعدادات (تبدأ آمنة: المحرّك موقوف، بلا صرف)

SETTINGS_KEY = "marketing_engine"
DEFAULT_SETTINGS = {
    "master_on": False,          # المحرّك كله موقوف حتى اعتماد الموافقات ونطاق البريد وسمعته
    "ai_daily_cap_usd": 3.0,     # سقف الذكاء الاصطناعي اليومي (منفصل عن سقف البحث)
    "email_daily_cap": 0,        # 0 = لا إرسال؛ يُرفع تدريجيًا عند الاعتماد
    "require_explicit_consent": True,   # لا إرسال تسويقي إلا بأساس تواصل/موافقة صالحة
    "holdout_pct": 10,           # مجموعة ضابطة ثابتة لقياس الأثر الإضافي
}


def settings(s) -> dict:
    row = s.get(Setting, SETTINGS_KEY)
    return {**DEFAULT_SETTINGS, **((row.value or {}) if row else {})}


def set_settings(s, patch: dict, by: str = "", allow: set | None = None) -> dict:
    """يحفظ الإعدادات. يقبل مفاتيح DEFAULT_SETTINGS، وأي مفاتيح إضافية في `allow`
    (يستعملها الوكيل المشرف لحفظ auto_mode/daily_target وقالب العرض)."""
    row = s.get(Setting, SETTINGS_KEY)
    cur = {**DEFAULT_SETTINGS, **((row.value or {}) if row else {})}
    allowed = set(DEFAULT_SETTINGS) | (allow or set())
    for k, v in patch.items():
        if k in allowed:
            cur[k] = v
    cur["at"], cur["by"] = now_utc().isoformat(), by
    if row is None:
        s.add(Setting(key=SETTINGS_KEY, value=cur))
    else:
        row.value = cur
    return cur


# ---------------------------------------------------------------- الوكيل الأول: الذكاء التجاري (حتمي وقابل للتفسير)

SEGMENTS = {
    "won": "عملاء فائزون",
    "existing": "عملاء حاليون",
    "interested": "مهتمون — متابعة مفتوحة",
    "offer_sent": "أُرسل لهم عرض بلا تفاعل",
    "contacted": "تم التواصل بلا رد",
    "new": "جدد لم يُتواصل معهم",
    "lost": "خسِرناهم",
    "dnc": "موقوف التواصل",
}
SEGMENT_ORDER = ["interested", "offer_sent", "contacted", "new", "won", "existing", "lost", "dnc"]


def segment(c: Company) -> str:
    """تصنيف المنشأة إلى شريحة تجارية — بقواعد صريحة على حالتها الفعلية."""
    if c.do_not_contact or c.stage == "do_not_contact":
        return "dnc"
    if c.stage == "won" or c.won_at is not None:
        return "won"
    if c.is_existing_customer:
        return "existing"
    if c.stage == "lost":
        return "lost"
    if c.stage in ("replied", "interested", "meeting") or (c.contact_status in ("interested", "replied", "callback")):
        return "interested"
    if c.offer_sent_at is not None:
        return "offer_sent"
    if (c.attempts_count or 0) > 0 or c.stage == "contacted" or c.contacted_at is not None:
        return "contacted"
    return "new"


def score(c: Company) -> tuple[int, list[str]]:
    """Customer Score 0..100 من مؤشرات فعلية قابلة للتفسير (ليست تخمينًا). يعيد (الدرجة، الأسباب)."""
    seg = segment(c)
    base = {"won": 100, "interested": 80, "offer_sent": 55, "contacted": 40, "new": 25,
            "existing": 60, "lost": 10, "dnc": 0}[seg]
    pts, factors = base, [f"الشريحة: {SEGMENTS[seg]} (+{base})"]
    if seg in ("won", "dnc"):
        return base, factors + (["عميل فائز بالفعل"] if seg == "won" else ["طلب إيقاف التواصل"])
    if c.reached_dm_at is not None:
        pts += 10; factors.append("وُصِل لصاحب القرار (+10)")
    lvl = c.priority_level
    if lvl == "high":
        pts += 10; factors.append("أولوية مرتفعة (+10)")
    elif lvl == "medium":
        pts += 5; factors.append("أولوية متوسطة (+5)")
    last = c.last_action_at or c.contact_status_at or c.last_attempt_at or c.offer_sent_at
    if last is not None:
        days = (now_utc() - last).days
        if days <= 14:
            pts += 10; factors.append("نشاط حديث خلال أسبوعين (+10)")
        elif days >= 90:
            pts -= 10; factors.append("راكد منذ أكثر من ٩٠ يومًا (−10)")
    if c.deal_value:
        pts += 5; factors.append("له قيمة صفقة مسجّلة (+5)")
    pts = max(0, min(100, pts))
    return pts, factors


def score_band(pts: int) -> str:
    return "high" if pts >= 70 else ("medium" if pts >= 40 else "low")


# ---------------------------------------------------------------- الأهلية التسويقية (الامتثال قبل أي إرسال)

def consent_state(s, company: Company, channel: str = "email") -> str:
    """granted / denied / none — حالة أساس التواصل/الموافقة لهذه القناة."""
    rows = list(s.scalars(select(Consent).where(Consent.company_id == company.id, Consent.channel == channel)))
    if not rows:
        return "none"
    if any(not r.granted for r in rows):
        return "denied"
    return "granted"


def marketable(s, company: Company, channel: str = "email") -> tuple[bool, str]:
    """هل يحق التواصل التسويقي مع هذه المنشأة الآن؟ (حتمي، يعيد السبب عند المنع)."""
    from .outreach import is_suppressed
    if company.is_test:
        return False, "بيانات تجريبية"
    if company.do_not_contact or company.stage == "do_not_contact":
        return False, "موقوف التواصل"
    if company.is_existing_customer or company.crm_id is not None:
        # عملاء CRM (معنا من قبل وتم التواصل معهم) خارج حملات الاكتساب التسويقي دائمًا.
        # نفحص crm_id صراحةً كتأمين مزدوج لو فصلت مزامنة مستقبلية العَلَمين.
        return False, "عميل حالي/CRM (لا حملة اكتساب)"
    email = company.primary("email")
    if not email:
        return False, "لا يوجد بريد منشور"
    st = consent_state(s, company, channel)
    if st == "denied":
        return False, "سُحبت الموافقة"
    if st == "none" and settings(s).get("require_explicit_consent", True):
        return False, "لا أساس تواصل مسجّل"
    why = is_suppressed(s, company, email.value, channel)
    if why:
        return False, "ضمن قائمة الإيقاف"
    return True, "مؤهّل"


# ---------------------------------------------------------------- التحليلات (Overview)

def _base_q():
    return select(Company).where(Company.is_test.is_(False))


def overview(s) -> dict:
    cnt = lambda q: s.scalar(q) or 0  # noqa: E731
    base = select(func.count(Company.id)).where(Company.is_test.is_(False))
    total = cnt(base)
    existing = cnt(base.where(Company.is_existing_customer.is_(True)))
    dnc = cnt(base.where((Company.do_not_contact.is_(True)) | (Company.stage == "do_not_contact")))
    won = cnt(base.where((Company.stage == "won") | (Company.won_at.is_not(None))))
    offers_sent = cnt(base.where(Company.offer_sent_at.is_not(None)))
    # مجمّع التواصل: شركات غير تجريبية، ليست عميلًا حاليًا، غير موقوفة، ولها بريد منشور
    from .models import Contact
    with_email = cnt(base.where(
        Company.is_existing_customer.is_(False), Company.do_not_contact.is_(False),
        Company.stage != "do_not_contact",
        Company.id.in_(select(Contact.company_id).where(Contact.kind == "email"))))
    st = settings(s)
    return {"total": total, "existing": existing, "dnc": dnc, "won": won, "offers_sent": offers_sent,
            "contactable_pool": with_email, "engine_on": bool(st.get("master_on")),
            "ai_cap": st.get("ai_daily_cap_usd"), "email_cap": st.get("email_daily_cap"),
            "require_consent": bool(st.get("require_explicit_consent")), "holdout_pct": st.get("holdout_pct")}


def segment_counts(s) -> dict:
    """توزيع الشركات (غير التجريبية) على الشرائح — عدّ واحد يمر على الحقول الحاسمة فقط (أداء)."""
    rows = s.execute(select(Company.stage, Company.contact_status, Company.do_not_contact,
                            Company.is_existing_customer, Company.won_at, Company.offer_sent_at,
                            Company.attempts_count, Company.contacted_at)
                     .where(Company.is_test.is_(False))).all()
    out = {k: 0 for k in SEGMENTS}
    for r in rows:
        c = _Row(*r)
        out[segment(c)] += 1
    return out


class _Row:
    """غلاف خفيف ليعمل segment() على صفوف مختارة دون تحميل كائن Company كاملًا."""
    __slots__ = ("stage", "contact_status", "do_not_contact", "is_existing_customer", "won_at",
                 "offer_sent_at", "attempts_count", "contacted_at")

    def __init__(self, stage, contact_status, do_not_contact, is_existing_customer, won_at,
                 offer_sent_at, attempts_count, contacted_at):
        self.stage, self.contact_status, self.do_not_contact = stage, contact_status, do_not_contact
        self.is_existing_customer, self.won_at = is_existing_customer, won_at
        self.offer_sent_at, self.attempts_count, self.contacted_at = offer_sent_at, attempts_count, contacted_at


def intelligence(s, seg: str = "", page: int = 1, per: int = 50) -> tuple[list[dict], int]:
    """صفوف «الذكاء التجاري»: تقييم كل منشأة وشريحتها وآخر نشاط وحالة الموافقة — صفحة واحدة (أداء)."""
    q = _base_q().order_by(Company.priority.desc(), Company.last_action_at.desc().nullslast(), Company.id.desc())
    rows = list(s.scalars(q.limit(2000)))
    scored = []
    for c in rows:
        sg = segment(c)
        if seg and sg != seg:
            continue
        pts, factors = score(c)
        scored.append((c, sg, pts, factors))
    scored.sort(key=lambda x: x[2], reverse=True)
    total = len(scored)
    start = max(0, (page - 1) * per)
    out = []
    for c, sg, pts, factors in scored[start:start + per]:
        last = c.last_action_at or c.contact_status_at or c.last_attempt_at or c.offer_sent_at
        out.append({"id": c.id, "name": c.name, "city": c.city, "activity": c.activity,
                    "segment": sg, "segment_ar": SEGMENTS[sg], "score": pts, "band": score_band(pts),
                    "factors": factors, "last": last, "consent": consent_state(s, c),
                    "has_email": c.primary("email") is not None, "owner_id": c.owner_id})
    return out, total
