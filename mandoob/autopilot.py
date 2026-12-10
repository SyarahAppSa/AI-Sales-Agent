"""الوكيل المشرف (Autopilot) — طبقة إشراف فوق محرّكي الاكتشاف والحملات.

مبدأ أكبر عدد عملاء بأمان: يفتح الأهلية للمجمّع الكبير من البريد التجاري المنشور (أساس تواصل B2B
وفق نموذج المنصة نفسها)، ويجمّع «قمع» النتائج للتقرير، ويضبط التشغيل الذاتي ضمن هدف وميزانية — مُطفأ افتراضيًا.
لا يُرسل شيئًا بنفسه ما لم يُفعّل المالك المحرّك ويُضبط سقف يومي، وتبقى كل بوّابات الحملات سارية.
"""
from __future__ import annotations

from sqlalchemy import func, select

from . import marketing as MK
from .db import session_scope
from .models import (Activity, Company, Consent, Contact, InboundLead, MarketingCampaign,
                     MarketingSend, Suppression)
from .timeutil import now_utc, riyadh_day_bounds_utc, riyadh_today

# مفاتيح إعدادات التشغيل الذاتي (تُحفظ ضمن إعدادات مركز التسويق — JSON، بلا ترحيل)
AP_DEFAULTS = {"auto_mode": False, "daily_target": 0, "grant_published_basis": True}


def settings(s) -> dict:
    st = MK.settings(s)
    return {**AP_DEFAULTS, **{k: st.get(k, AP_DEFAULTS[k]) for k in AP_DEFAULTS}, **st}


def set_settings(s, patch: dict, by: str = "") -> dict:
    clean = {}
    for k, v in patch.items():
        if k in AP_DEFAULTS or k in MK.DEFAULT_SETTINGS:
            clean[k] = v
    return MK.set_settings(s, clean, by)


def stop_engine(s, by: str = "") -> None:
    """زر «إيقاف المحرك»: يطفئ التشغيل الذاتي والمحرّك الرئيسي، ويوقف الحملات الجارية مؤقتًا."""
    MK.set_settings(s, {"auto_mode": False, "master_on": False}, by)
    for camp in s.scalars(select(MarketingCampaign).where(MarketingCampaign.status == "sending")):
        camp.status = "paused"


# ---------------------------------------------------------------- فتح الأهلية (أكبر مجمّع مؤهّل)

def grant_published_bases(s, limit: int = 500) -> int:
    """يسجّل «أساس تواصل: بريد أعمال منشور» للشركات التي لها بريد موثّق يخصّها وبلا أساس بعد.
    هذا هو الرافعة الأكبر لعدد العملاء: يحوّل المجمّع القابل للتواصل إلى مؤهّل وفق نموذج المنصة."""
    from .outreach import ensure_email_basis, is_suppressed
    has_consent = select(Consent.company_id).where(Consent.channel == "email")
    q = (select(Company).where(
            Company.is_test.is_(False), Company.is_existing_customer.is_(False),
            Company.do_not_contact.is_(False), Company.stage != "do_not_contact",
            Company.id.in_(select(Contact.company_id).where(Contact.kind == "email", Contact.verified.is_(True))),
            Company.id.notin_(has_consent))
         .order_by(Company.priority.desc(), Company.id).limit(limit))
    n = 0
    for c in s.scalars(q):
        email = c.primary("email")
        if not email:
            continue
        if is_suppressed(s, c, email.value, "email"):
            continue
        ensure_email_basis(s, c, email)
        n += 1
    if n:
        s.flush()
    return n


def eligible_count(s) -> int:
    """تقدير سريع لعدد الشركات المؤهّلة للبريد التسويقي (بريد + أساس موافقة + غير مستبعدة)."""
    granted = select(Consent.company_id).where(Consent.channel == "email", Consent.granted.is_(True))
    denied = select(Consent.company_id).where(Consent.channel == "email", Consent.granted.is_(False))
    return s.scalar(select(func.count(Company.id)).where(
        Company.is_test.is_(False), Company.is_existing_customer.is_(False),
        Company.do_not_contact.is_(False), Company.stage != "do_not_contact",
        Company.id.in_(select(Contact.company_id).where(Contact.kind == "email", Contact.verified.is_(True))),
        Company.id.in_(granted), Company.id.notin_(denied))) or 0


# ---------------------------------------------------------------- قمع النتائج (تقرير الوكيل المشرف)

def _today_bounds():
    return riyadh_day_bounds_utc(riyadh_today())


def _by_dim(s, dim, where_ids, top=8):
    """توزيع عدد الشركات على بُعد (activity/city) لمجموعة معرّفات، مع أعلى القيم."""
    col = getattr(Company, dim)
    rows = s.execute(select(col, func.count(Company.id)).where(Company.id.in_(where_ids))
                     .group_by(col).order_by(func.count(Company.id).desc()).limit(top)).all()
    return [{"label": (r[0] or "—"), "count": r[1]} for r in rows]


def metrics(s) -> dict:
    """أرقام القمع للتقرير: اكتشاف، تحقّق، أهلية، إرسال، تسليم، ردود، طلبات عرض، إيقاف، تكلفة."""
    start, end = _today_bounds()
    with_email_ids = select(Contact.company_id).where(Contact.kind == "email", Contact.verified.is_(True))
    discovered_today = s.scalar(select(func.count(Company.id)).where(
        Company.is_test.is_(False), Company.first_found_at >= start, Company.first_found_at < end)) or 0
    verified_email = s.scalar(select(func.count(Company.id)).where(
        Company.is_test.is_(False), Company.id.in_(with_email_ids))) or 0
    pending = s.scalar(select(func.count(Company.id)).where(
        Company.is_test.is_(False), Company.data_status != "complete")) or 0
    eligible = eligible_count(s)
    sent_today = s.scalar(select(func.count(MarketingSend.id)).where(
        MarketingSend.status.in_(("sent", "delivered")), MarketingSend.sent_at >= start,
        MarketingSend.sent_at < end)) or 0
    sent_total = s.scalar(select(func.count(MarketingSend.id)).where(
        MarketingSend.status.in_(("sent", "delivered")))) or 0
    failed_total = s.scalar(select(func.count(MarketingSend.id)).where(MarketingSend.status == "failed")) or 0
    opt_outs_today = s.scalar(select(func.count(Suppression.id)).where(
        Suppression.channel == "email", Suppression.created_at >= start, Suppression.created_at < end)) or 0
    quote_requests_today = s.scalar(select(func.count(InboundLead.id)).where(
        InboundLead.created_at >= start, InboundLead.created_at < end)) if _has(InboundLead, "created_at") else 0
    replies_today = s.scalar(select(func.count(Activity.id)).where(
        Activity.kind.in_(("reply", "email_reply")), Activity.at >= start, Activity.at < end)) or 0
    # توزيع المؤهّلين حسب النشاط والمدينة (أعلى القيم) — أسماء الشركات خلف الأرقام عبر صفحة «الشركات التي لديها بريد»
    verified_ids = [r[0] for r in s.execute(select(Company.id).where(
        Company.is_test.is_(False), Company.id.in_(with_email_ids)).limit(20000)).all()]
    cost_today = _ai_cost_today(s)
    return {"discovered_today": discovered_today, "verified_email": verified_email, "pending": pending,
            "eligible": eligible, "sent_today": sent_today, "sent_total": sent_total,
            "failed_total": failed_total, "opt_outs_today": opt_outs_today,
            "quote_requests_today": quote_requests_today or 0, "replies_today": replies_today,
            "by_activity": _by_dim(s, "activity", verified_ids), "by_city": _by_dim(s, "city", verified_ids),
            "cost_today_usd": cost_today, "ts": now_utc().isoformat()}


def _has(model, col) -> bool:
    return hasattr(model, col)


def _ai_cost_today(s) -> float:
    """تكلفة الذكاء الاصطناعي اليوم إن توفّر تتبّعها، وإلا صفر (التكلفة الكبرى — بحث جوجل — تُعرض في صفحتها)."""
    try:
        from .models import AICost
    except Exception:  # noqa: BLE001
        return 0.0
    start, end = _today_bounds()
    try:
        return round(float(s.scalar(select(func.coalesce(func.sum(AICost.cost_usd), 0.0)).where(
            AICost.at >= start, AICost.at < end)) or 0.0), 4)
    except Exception:  # noqa: BLE001
        return 0.0


# ---------------------------------------------------------------- دورة العامل (مُطفأة افتراضيًا)

def tick() -> dict:
    """دورة الوكيل المشرف: تفتح الأهلية باستمرار عند التفعيل. الإرسال الذاتي يأتي عبر محرّك الحملات.
    لا تفعل شيئًا إذا كان التشغيل الذاتي مُطفأً."""
    out = {"granted": 0}
    with session_scope() as s:
        st = settings(s)
        if not st.get("auto_mode"):
            return out
        if st.get("grant_published_basis", True):
            out["granted"] = grant_published_bases(s, 300)
    return out
