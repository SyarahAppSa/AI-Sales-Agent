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

# قالب العرض الافتراضي لسيارة آب — تحية باسم الشركة ({اسم_الشركة})، عربي/إنجليزي، يتبع الحملة
# في نسبة الخصم ونص العرض (النص قابل للتعديل لكل حملة). يُستعمل في المعاينة والتجربة والإرسال الفعلي.
DEFAULT_OFFER_SUBJECT = "🎉 يا فريق {اسم_الشركة}: خصم ٥٠٪ عند الاشتراك في سيارة آب · 50% OFF"
DEFAULT_OFFER_BODY = (
    "مبروك يا فريق {اسم_الشركة}! 🎉 لكم خصم ٥٠٪ عند الاشتراك في سيارة آب — "
    "عرض العام الجديد ٢٠٢٧ لإدارة وقود أسطولكم\n\n"
    "EN: Congratulations, {company} team! 🎉 Get 50% off when you subscribe to Syarah App — "
    "New Year 2027 offer for your fleet.\n\n"
    "تحكّم كامل في وقود أسطولك مع سيارة آب: فواتير فورية، تقارير لحظية، "
    "وشبكة محطات تغطّي المملكة — بلا هدر.\n\n"
    "EN: Full control of your fleet fuel — instant invoices, live reports, nationwide stations.\n\n"
    "تواصل معنا على الواتساب أو زوروا موقعنا ونجهّز حسابكم خلال دقائق.\n\n"
    "EN: Message us on WhatsApp or visit our website — setup in minutes.")

# مفاتيح إعدادات التشغيل الذاتي (تُحفظ ضمن إعدادات مركز التسويق — JSON، بلا ترحيل)
AP_DEFAULTS = {
    "auto_mode": False,            # التشغيل الذاتي — مُطفأ حتى اعتماد المالك
    "daily_target": 0,             # هدف يومي لعدد العملاء الجدد المستهدفين (0 = لا تنسيق ذاتي)
    "grant_published_basis": True, # فتح أهلية البريد التجاري المنشور تلقائيًا
    # قالب العرض الذاتي (رسالة Syarah) — يُستعمل لبناء الحملة اليومية (افتراضي جاهز قابل للتعديل)
    "auto_subject": DEFAULT_OFFER_SUBJECT,
    "auto_body": DEFAULT_OFFER_BODY,
    "auto_image_attachment_id": 0,
    "auto_batch_cap": 1000,        # حدّ ما يُضاف للحملة اليومية في كل دورة (أمان)
}
# المفاتيح التي يملك الوكيل المشرف حفظها (إضافةً إلى مفاتيح مركز التسويق)
_AP_KEYS = set(AP_DEFAULTS)


def settings(s) -> dict:
    st = MK.settings(s)
    return {**AP_DEFAULTS, **{k: st.get(k, AP_DEFAULTS[k]) for k in AP_DEFAULTS}, **st}


def set_settings(s, patch: dict, by: str = "") -> dict:
    clean = {k: v for k, v in patch.items() if k in AP_DEFAULTS or k in MK.DEFAULT_SETTINGS}
    return MK.set_settings(s, clean, by, allow=_AP_KEYS)


def offer_template(s) -> dict:
    st = settings(s)
    return {"subject": st.get("auto_subject") or "", "body": st.get("auto_body") or "",
            "image_attachment_id": int(st.get("auto_image_attachment_id") or 0)}


def set_offer_template(s, subject: str, body: str, image_attachment_id: int = 0, by: str = "") -> dict:
    return set_settings(s, {"auto_subject": (subject or "")[:300], "auto_body": body or "",
                            "auto_image_attachment_id": int(image_attachment_id or 0)}, by)


def template_ready(s) -> bool:
    t = offer_template(s)
    return bool(t["subject"].strip() and (t["body"].strip() or t["image_attachment_id"]))


# ---------------------------------------------------------------- التنسيق الذاتي للحملة اليومية

def _system_user(s):
    """مستخدم النظام لنسب الحملة الذاتية (أول مدير، وإلا أول مستخدم)."""
    from .models import User
    from .permissions import ADMIN_ROLES
    u = s.scalar(select(User).where(User.role.in_(ADMIN_ROLES)).order_by(User.id)) \
        or s.scalar(select(User).order_by(User.id))
    return u


def _auto_name(day=None) -> str:
    return f"حملة Syarah الذاتية — {day or riyadh_today()}"


def todays_auto_campaign(s):
    """حملة اليوم الذاتية إن وُجدت (بالاسم المميّز لليوم)."""
    return s.scalar(select(MarketingCampaign).where(MarketingCampaign.name == _auto_name())
                    .order_by(MarketingCampaign.id.desc()))


def _apply_template(s, camp) -> None:
    """ينسخ قالب العرض الحالي إلى الحملة (عنوان/نص/صورة)، ويعلّمها كعرض."""
    t = offer_template(s)
    camp.subject = (t["subject"] or camp.subject or "")[:300]
    camp.body = t["body"] or camp.body or ""
    camp.mark_as_offer = True
    if t["image_attachment_id"]:
        camp.image_attachment_id = t["image_attachment_id"]
        if camp.image_mode in (None, "none"):
            camp.image_mode = "inline"


def ensure_auto_campaign(s):
    """يعيد حملة اليوم الذاتية، منشئًا مسودّة جديدة من القالب عند الحاجة."""
    from . import campaigns as CP
    camp = todays_auto_campaign(s)
    if camp is None:
        user = _system_user(s)
        if user is None:
            return None
        t = offer_template(s)
        camp = CP.create_campaign(s, user, _auto_name(), [], subject=t["subject"], body=t["body"])
        bs = dict(camp.build_summary or {})
        bs["auto"] = True
        bs["day"] = str(riyadh_today())
        camp.build_summary = bs
        _apply_template(s, camp)
        s.flush()
    elif camp.status == "draft":
        _apply_template(s, camp)  # يبقى القالب محدّثًا ما دامت مسودّة
    return camp


def _auto_candidate_ids(s, need: int) -> list[int]:
    """معرّفات أفضل الشركات الجديدة المؤهّلة (بريد موثّق + موافقة ممنوحة + بلا عرض سابق)،
    مرتّبة بالأولوية — رافعة «أكبر عدد عملاء جدد»."""
    granted = select(Consent.company_id).where(Consent.channel == "email", Consent.granted.is_(True))
    denied = select(Consent.company_id).where(Consent.channel == "email", Consent.granted.is_(False))
    with_email = select(Contact.company_id).where(Contact.kind == "email", Contact.verified.is_(True))
    q = (select(Company.id).where(
            Company.is_test.is_(False), Company.is_existing_customer.is_(False),
            Company.do_not_contact.is_(False), Company.stage != "do_not_contact",
            Company.offer_sent_at.is_(None),
            Company.id.in_(with_email), Company.id.in_(granted), Company.id.notin_(denied))
         .order_by(Company.priority.desc(), Company.id).limit(max(0, need)))
    return [r for r in s.scalars(q)]


def orchestrate(s, by: str = "الوكيل المشرف") -> dict:
    """يبني حملة اليوم الذاتية حتى الهدف اليومي ويطلقها عبر المحرّك المُشرَف (بكل بوّابات الأمان).
    لا يُرسل بنفسه: الإرسال الفعلي يتولّاه عامل الحملات ضمن السقف اليومي، ولا يبدأ إلا إذا رفع
    المالك المحرّك والسقف. آمن للتكرار."""
    from . import campaigns as CP
    out = {"attached": 0, "launched": False, "blocker": "", "total": 0}
    st = settings(s)
    target = int(st.get("daily_target") or 0)
    if target <= 0 or not template_ready(s):
        out["blocker"] = "لا هدف يومي أو قالب العرض غير جاهز"
        return out
    camp = ensure_auto_campaign(s)
    if camp is None:
        out["blocker"] = "لا مستخدم نظام"
        return out
    out["total"] = camp.total
    if camp.status == "draft":
        need = min(int(st.get("auto_batch_cap") or 1000), max(0, target - camp.total))
        if need > 0:
            ids = _auto_candidate_ids(s, need)
            if ids:
                out["attached"] = CP.attach_recipients(s, camp, ids)
                out["total"] = camp.total
        # محاولة الإطلاق — تمرّ فقط إن رفع المالك المحرّك والسقف ووُجد مستلمون
        ok, msg = CP.launch(s, camp, _system_user(s))
        out["launched"], out["blocker"] = ok, ("" if ok else msg)
    else:
        out["launched"] = camp.status == "sending"
    return out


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


# ---------------------------------------------------------------- نموذج الاشتراك العام (موافقة صريحة)

_EMAIL_RE = __import__("re").compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def subscribe(s, email: str, company_name: str = "", activity: str = "", city: str = "",
              source_url: str = "") -> tuple[bool, str]:
    """يسجّل موافقة صريحة من نموذج الموقع. إن كان البريد معروفًا رفع أساسه إلى «صريح» ممنوح
    ورفع أي إيقاف سابق؛ وإلا أنشأ سجلًّا جديدًا يدخل مجمّع المؤهّلين — رافعة اكتساب واردة."""
    from .companies import log_activity
    from .normalize import normalize_name
    from .models import Activity
    email = (email or "").strip().lower()
    if not _EMAIL_RE.match(email):
        return False, "البريد الإلكتروني غير صحيح."
    name = (company_name or "").strip() or email.split("@")[0]
    existing = s.scalar(select(Contact).where(Contact.kind == "email", Contact.value == email))
    if existing is not None:
        c = s.get(Company, existing.company_id)
        if c is None:
            return False, "تعذّر العثور على المنشأة."
        existing.verified = True
        # رفع أي إيقاف بريد سابق (طلب عودة الاشتراك)
        for sup in s.scalars(select(Suppression).where(Suppression.kind == "email", Suppression.value == email)):
            s.delete(sup)
        c.do_not_contact = False
        _grant_explicit(s, c.id, email)
        log_activity(s, c.id, "subscribe", "اشتراك عبر نموذج الموقع", f"موافقة صريحة: {email}")
        s.flush()
        return True, "تم تسجيل اشتراكك. شكرًا لك."
    # سجلّ جديد من اشتراك وارد
    c = Company(name=name[:300], name_norm=normalize_name(name)[:300], activity=(activity or "")[:120],
                city=(city or "")[:80], data_status="complete", stage="new", is_test=False,
                lead_source="website_subscribe", fit_reason="اشتراك وارد عبر نموذج الموقع")
    s.add(c)
    s.flush()
    src = source_url or f"{_public_base()}/subscribe"
    c.contacts.append(Contact(kind="email", value=email, raw_value=email, source_url=src,
                              source_type="website_subscribe", verified=True, preferred=True, label="اشتراك"))
    s.add(Activity(company_id=c.id, kind="subscribe", title="اشتراك وارد عبر نموذج الموقع",
                   details=f"موافقة صريحة: {email}"))
    s.flush()
    _grant_explicit(s, c.id, email)
    s.flush()
    return True, "تم تسجيل اشتراكك. شكرًا لك."


def _grant_explicit(s, company_id: int, email: str) -> None:
    """يضبط موافقة البريد على «صريحة وممنوحة»: يحدّث سجلًّا قائمًا أو ينشئ جديدًا."""
    row = s.scalar(select(Consent).where(Consent.company_id == company_id, Consent.channel == "email")
                   .order_by(Consent.id.desc()))
    if row is not None:
        row.basis, row.granted = "explicit", True
        row.evidence = f"موافقة صريحة عبر نموذج الموقع: {email}"
    else:
        s.add(Consent(company_id=company_id, channel="email", basis="explicit", granted=True,
                      evidence=f"موافقة صريحة عبر نموذج الموقع: {email}"))


def _public_base() -> str:
    from .config import settings as _cfg
    return _cfg.public_base_url.rstrip("/")


# ---------------------------------------------------------------- قمع النتائج (تقرير الوكيل المشرف)

def _today_bounds():
    return riyadh_day_bounds_utc(riyadh_today())


def _by_dim(s, dim, where_ids, top=8):
    """توزيع عدد الشركات على بُعد (activity/city) لمجموعة معرّفات، مع أعلى القيم."""
    col = getattr(Company, dim)
    rows = s.execute(select(col, func.count(Company.id)).where(Company.id.in_(where_ids))
                     .group_by(col).order_by(func.count(Company.id).desc()).limit(top)).all()
    return [{"label": (r[0] or "—"), "count": r[1]} for r in rows]


def breakdown(s, bucket: str = "marketable", limit: int = 300) -> dict:
    """الشركات خلف كل رقم في التقرير مع سبب الإدراج/الاستبعاد والأساس — شفافية الأهلية.

    buckets: marketable | verified_email | eligible | customers | no_activity
    """
    from sqlalchemy import or_ as _or
    from . import marketing as MK
    with_email_ids = select(Contact.company_id).where(Contact.kind == "email", Contact.verified.is_(True))
    base = select(Company).where(Company.is_test.is_(False))
    labels = {"marketable": "قابل للتسويق (بريد موثّق، ليس عميلًا حاليًا)",
              "verified_email": "لديه بريد موثّق (يشمل العملاء الحاليين)",
              "eligible": "مؤهّل الآن (أساس موافقة ممنوح)",
              "customers": "عملاء حاليون لديهم بريد موثّق",
              "no_activity": "بلا نشاط مصنّف (—)"}
    if bucket == "verified_email":
        q = base.where(Company.id.in_(with_email_ids))
    elif bucket == "eligible":
        granted = select(Consent.company_id).where(Consent.channel == "email", Consent.granted.is_(True))
        denied = select(Consent.company_id).where(Consent.channel == "email", Consent.granted.is_(False))
        q = base.where(Company.is_existing_customer.is_(False), Company.do_not_contact.is_(False),
                       Company.stage != "do_not_contact", Company.id.in_(with_email_ids),
                       Company.id.in_(granted), Company.id.notin_(denied))
    elif bucket == "customers":
        q = base.where(Company.is_existing_customer.is_(True), Company.id.in_(with_email_ids))
    elif bucket == "no_activity":
        q = base.where(_or(Company.activity == "", Company.activity.is_(None)))
    else:
        bucket = "marketable"
        q = base.where(Company.is_existing_customer.is_(False), Company.do_not_contact.is_(False),
                       Company.stage != "do_not_contact", Company.id.in_(with_email_ids))
    total = s.scalar(select(func.count()).select_from(q.subquery())) or 0
    rows = []
    for c in s.scalars(q.order_by(Company.priority.desc(), Company.id).limit(limit)):
        ok, why = MK.marketable(s, c, "email")
        bases = sorted({r.basis for r in s.scalars(
            select(Consent).where(Consent.company_id == c.id, Consent.channel == "email"))})
        em = c.primary("email")
        rows.append({"id": c.id, "name": c.name, "activity": c.activity or "—", "city": c.city or "—",
                     "email": (em.value if em else "—"), "eligible": ok, "reason": why,
                     "basis": "، ".join(bases) or "—"})
    return {"bucket": bucket, "label": labels.get(bucket, bucket), "total": total, "shown": len(rows), "rows": rows}


def metrics(s) -> dict:
    """أرقام القمع للتقرير: اكتشاف، تحقّق، أهلية، إرسال، تسليم، ردود، طلبات عرض، إيقاف، تكلفة."""
    start, end = _today_bounds()
    with_email_ids = select(Contact.company_id).where(Contact.kind == "email", Contact.verified.is_(True))
    discovered_today = s.scalar(select(func.count(Company.id)).where(
        Company.is_test.is_(False), Company.first_found_at >= start, Company.first_found_at < end)) or 0
    verified_email = s.scalar(select(func.count(Company.id)).where(
        Company.is_test.is_(False), Company.id.in_(with_email_ids))) or 0
    # القابل للتسويق فعلًا: بريد موثّق مع استبعاد العملاء الحاليين والموقوفين (الرقم الحقيقي للقمع)
    marketable = s.scalar(select(func.count(Company.id)).where(
        Company.is_test.is_(False), Company.is_existing_customer.is_(False),
        Company.do_not_contact.is_(False), Company.stage != "do_not_contact",
        Company.id.in_(with_email_ids))) or 0
    customers_with_email = max(0, verified_email - marketable)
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
    return {"discovered_today": discovered_today, "verified_email": verified_email,
            "marketable": marketable, "customers_with_email": customers_with_email, "pending": pending,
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
    out = {"granted": 0, "attached": 0, "launched": False}
    with session_scope() as s:
        st = settings(s)
        if not st.get("auto_mode"):
            return out
        if st.get("grant_published_basis", True):
            out["granted"] = grant_published_bases(s, 300)
        o = orchestrate(s)
        out["attached"], out["launched"] = o["attached"], o["launched"]
    return out


# ---------------------------------------------------------------- تقرير نصّي للتواتر (3 ساعات/يومي)

def report_text(s, period: str = "3h") -> str | None:
    """ملخّص عربي موجز لتقرير الوكيل المشرف. يعيد None إذا كان التشغيل الذاتي موقوفًا
    (احترامًا لطلب «التقارير فقط بعد التفعيل»)."""
    st = settings(s)
    if not st.get("auto_mode"):
        return None
    m = metrics(s)
    gate = "يُرسل" if (st.get("master_on") and (st.get("email_daily_cap") or 0) > 0) else "تحضير فقط (المحرّك/السقف غير مفعّل)"
    head = "تقرير الوكيل المشرف — ملخّص يومي" if period == "daily" else "تقرير الوكيل المشرف — كل ٣ ساعات"
    lines = [
        f"🛰️ {head}",
        f"الحالة: تشغيل ذاتي مُفعّل — {gate} — هدف يومي {st.get('daily_target', 0)}",
        f"مؤهّلون (موافقة ممنوحة): {m['eligible']:,} | قابل للتسويق: {m.get('marketable', 0):,} | بريد موثّق إجمالًا: {m['verified_email']:,} (منها عملاء حاليون: {m.get('customers_with_email', 0):,}) | اكتُشف اليوم: {m['discovered_today']:,}",
        f"أُرسل اليوم: {m['sent_today']:,} (إجمالي {m['sent_total']:,}) | تعذّر: {m['failed_total']:,} | ألغوا الاشتراك اليوم: {m['opt_outs_today']:,}",
        f"ردود اليوم: {m['replies_today']:,} | طلبات عرض: {m['quote_requests_today']:,} | تكلفة الذكاء اليوم: ${m['cost_today_usd']}",
    ]
    if m.get("by_activity"):
        top = "، ".join(f"{r['label']} ({r['count']:,})" for r in m["by_activity"][:3])
        lines.append(f"أعلى الأنشطة: {top}")
    return "\n".join(lines)


def _main() -> None:
    import sys
    period = sys.argv[1] if len(sys.argv) > 1 else "3h"
    with session_scope() as s:
        txt = report_text(s, period)
    print(txt if txt else "SUPERVISOR_IDLE")


if __name__ == "__main__":
    _main()
