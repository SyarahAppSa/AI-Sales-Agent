"""مركز التسويق الذكي — محرّك الحملات البريدية (اختيار حتى ١٠٠٠ شركة، رسالة + صورة، إرسال خلفي آمن).

يعيد استخدام بنية البريد القائمة بالكامل (MailAccount + مزوّد الإرسال + OutgoingEmail) وقوائم الإيقاف
والأهلية (is_suppressed + marketable) وسجل نشاط الشركة (log_activity) وطلب إيقاف الاشتراك (apply_opt_out)،
فلا يمسّ منظومة العروض القائمة. كل مستلم رسالة مستقلة تحفظ خصوصية العناوين. الإرسال يتوقّف على:
المحرّك مُفعّل + سقف بريد يومي > ٠ + صلاحية «إرسال حملات بريدية» — والاختبار (نسخة تجريبية) متاح دائمًا.
"""
from __future__ import annotations

import hashlib
import hmac
import html as _html
import re
import time

from sqlalchemy import func, or_, select

from . import marketing as MK
from .brand import hexcolor as _hx
from .config import settings
from .db import session_scope
from .mail import get_provider
from .mail.base import OutgoingEmail
from .models import (Attachment, Company, Contact, MailAccount, MarketingCampaign,
                     MarketingSend, User)
from .outreach import OPT_OUT_LINE, active_account, is_suppressed
from .timeutil import now_utc

MAX_RECIPIENTS = 1000        # الحد الأقصى للمستلمين في الحملة الواحدة
SCAN_CAP = 12000             # حدّ فحص المرشّحين عند «تحديد حتى ١٠٠٠» (أمان أداء)
SEND_BATCH = 40              # دفعة الإرسال في كل دورة عامل (مراعاة حدود المزوّد)


# ---------------------------------------------------------------- الأهلية وبريد الشركة

def company_email(c: Company) -> str | None:
    e = c.primary("email")
    return e.value.strip().lower() if e and e.value else None


def eligibility(s, c: Company) -> tuple[bool, str, str | None]:
    """(مؤهّل؟، السبب، البريد المعتمد) — يعيد استخدام قواعد الأهلية المُمتثِلة في مركز التسويق."""
    ok, why = MK.marketable(s, c, "email")
    return ok, why, company_email(c)


# ---------------------------------------------------------------- تصفّح الشركات التي لديها بريد

def _email_subq():
    return select(Contact.company_id).where(Contact.kind == "email", Contact.verified.is_(True))


def browse(s, *, q: str = "", activity: str = "", city: str = "", seg: str = "",
           no_prior_offer: bool = False, page: int = 1, per: int = 50) -> tuple[list[dict], int, dict]:
    """صفوف الشركات التي لديها بريد موثّق، مع الأهلية والسبب وآخر عرض. يعيد (الصفوف، الإجمالي، إحصاء)."""
    base = select(Company).where(Company.is_test.is_(False), Company.id.in_(_email_subq()))
    if q:
        like = f"%{q.strip()}%"
        base = base.where(Company.name.like(like) | Company.domain.like(like))
    if activity:
        base = base.where(Company.activity.like(f"%{activity.strip()}%"))
    if city:
        base = base.where(Company.city.like(f"%{city.strip()}%"))
    if no_prior_offer:
        base = base.where(Company.offer_sent_at.is_(None))
    total = s.scalar(select(func.count()).select_from(base.subquery())) or 0
    q2 = base.order_by(Company.priority.desc(), Company.id.desc()).limit(per).offset(max(0, (page - 1) * per))
    rows, eligible_on_page = [], 0
    for c in s.scalars(q2):
        if seg and MK.segment(c) != seg:
            continue
        ok, why, email = eligibility(s, c)
        if ok:
            eligible_on_page += 1
        rows.append({"id": c.id, "name": c.name, "email": email or "—", "activity": c.activity,
                     "city": c.city, "segment_ar": MK.SEGMENTS[MK.segment(c)], "offer_at": c.offer_sent_at,
                     "eligible": ok, "reason": why})
    return rows, total, {"with_email": total, "eligible_on_page": eligible_on_page}


def with_email_total(s) -> int:
    return s.scalar(select(func.count()).select_from(
        select(Company.id).where(Company.is_test.is_(False), Company.id.in_(_email_subq())).subquery())) or 0


# ---------------------------------------------------------------- حلّ قائمة المستلمين (اختيار + تحديد الكل)

def resolve_ids(s, *, ids: list[int] | None = None, select_all: bool = False, filters: dict | None = None,
                limit: int = MAX_RECIPIENTS) -> list[int]:
    """يعيد معرّفات الشركات المختارة (صريحة أو «تحديد حتى ١٠٠٠» على نتائج الفلترة)، بحدّ أقصى."""
    if not select_all:
        return list(dict.fromkeys(ids or []))[:limit]
    f = filters or {}
    base = select(Company.id).where(Company.is_test.is_(False), Company.id.in_(_email_subq()))
    if f.get("q"):
        like = f"%{f['q'].strip()}%"
        base = base.where(Company.name.like(like) | Company.domain.like(like))
    if f.get("activity"):
        base = base.where(Company.activity.like(f"%{f['activity'].strip()}%"))
    if f.get("city"):
        base = base.where(Company.city.like(f"%{f['city'].strip()}%"))
    if f.get("no_prior_offer"):
        base = base.where(Company.offer_sent_at.is_(None))
    out, scanned, seg = [], 0, f.get("seg") or ""
    for cid in s.scalars(base.order_by(Company.priority.desc(), Company.id.desc()).limit(SCAN_CAP)):
        scanned += 1
        c = s.get(Company, cid)
        if seg and MK.segment(c) != seg:
            continue
        ok, _why, _email = eligibility(s, c)
        if ok:
            out.append(cid)
            if len(out) >= limit:
                break
    return out


def preview(s, ids: list[int]) -> dict:
    """ملخّص قبل الإنشاء: المختار، المؤهّل، المستبعد بالأسباب، وإزالة البريد المكرر."""
    selected = len(ids)
    seen_emails: set[str] = set()
    eligible, excluded, reasons, dedup = [], [], {}, 0
    for cid in ids:
        c = s.get(Company, cid)
        if c is None:
            continue
        ok, why, email = eligibility(s, c)
        if not ok or not email:
            excluded.append({"name": c.name, "reason": why})
            reasons[why] = reasons.get(why, 0) + 1
            continue
        if email in seen_emails:
            dedup += 1
            continue
        seen_emails.add(email)
        eligible.append((cid, c.name, email))
    return {"selected": selected, "eligible": len(eligible), "excluded": len(excluded),
            "dedup_removed": dedup, "reasons": reasons, "recipients": eligible}


# ---------------------------------------------------------------- إنشاء الحملة (مسودّة + مستلمون)

def create_campaign(s, user: User, name: str, ids: list[int], *, subject: str = "", body: str = "") -> MarketingCampaign:
    """ينشئ مسودّة حملة. يقبل قائمة فارغة لتجهيز العرض وتجربته قبل اختيار أي شركة."""
    pv = preview(s, ids)
    acct = preferred_account(s)
    camp = MarketingCampaign(name=name[:200] or "حملة بريدية", status="draft", subject=subject[:300], body=body,
                             created_by=user.id, created_by_name=user.name,
                             mail_account_id=(acct.id if acct else None),
                             build_summary={**{k: pv[k] for k in ("selected", "eligible", "excluded", "dedup_removed", "reasons")},
                                            "tests": []},
                             total=pv["eligible"])
    s.add(camp)
    s.flush()
    for cid, cname, email in pv["recipients"]:
        s.add(MarketingSend(campaign_id=camp.id, company_id=cid, company_name=cname[:300], email=email, status="queued"))
    return camp


def attach_recipients(s, camp: MarketingCampaign, ids: list[int]) -> int:
    """يضيف شركات مختارة إلى مسودّة قائمة (يعيد استخدام نفس العرض/الصورة)، مع إزالة التكرار بالبريد."""
    if camp.status != "draft":
        return 0
    existing = set(s.scalars(select(MarketingSend.email).where(MarketingSend.campaign_id == camp.id)))
    pv = preview(s, ids)
    added = 0
    for cid, cname, email in pv["recipients"]:
        if email in existing:
            continue
        s.add(MarketingSend(campaign_id=camp.id, company_id=cid, company_name=cname[:300], email=email, status="queued"))
        existing.add(email)
        added += 1
    s.flush()
    camp.total = s.scalar(select(func.count(MarketingSend.id)).where(MarketingSend.campaign_id == camp.id)) or 0
    bs = dict(camp.build_summary or {})
    bs["selected"] = (bs.get("selected") or 0) + pv["selected"]
    bs["eligible"] = camp.total
    bs["excluded"] = (bs.get("excluded") or 0) + pv["excluded"]
    bs["dedup_removed"] = (bs.get("dedup_removed") or 0) + pv["dedup_removed"]
    reasons = dict(bs.get("reasons") or {})
    for k, v in pv["reasons"].items():
        reasons[k] = reasons.get(k, 0) + v
    bs["reasons"] = reasons
    camp.build_summary = bs
    return added


# ---------------------------------------------------------------- رابط إلغاء الاشتراك (موقّع، بلا تسجيل دخول)

def unsub_token(send: MarketingSend) -> str:
    raw = f"{send.campaign_id}:{send.company_id}:{send.email}"
    sig = hmac.new(settings.secret_key.encode(), raw.encode(), hashlib.sha256).hexdigest()[:24]
    import base64
    b = base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
    return f"{b}.{sig}"


def verify_unsub(token: str) -> tuple[int, int, str] | None:
    try:
        b, sig = token.split(".", 1)
        import base64
        raw = base64.urlsafe_b64decode(b + "=" * (-len(b) % 4)).decode()
        good = hmac.new(settings.secret_key.encode(), raw.encode(), hashlib.sha256).hexdigest()[:24]
        if not hmac.compare_digest(sig, good):
            return None
        cid, coid, email = raw.split(":", 2)
        return int(cid), int(coid), email
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------- تركيب الرسالة

# رموز اسم الشركة المدعومة في العنوان والنص — تُستبدل باسم الشركة لكل مستلم على حدة.
# {اسم_الشركة} هو الرمز المعتمد في «حملة بريدية من ملف Excel»؛ والبقية مرادفات متوافقة مع ما سبق.
COMPANY_TOKEN = "{اسم_الشركة}"
_COMPANY_TOKENS = (COMPANY_TOKEN, "{الشركة}", "{company}")


def _apply_placeholders(text: str, company_name: str) -> str:
    out = text or ""
    for tok in _COMPANY_TOKENS:
        out = out.replace(tok, company_name)
    return out


def has_unresolved_company_token(text: str) -> bool:
    """هل بقي رمز اسم الشركة حرفيًا في النص؟ (يُستعمل للتحقق قبل الإرسال)."""
    return any(tok in (text or "") for tok in _COMPANY_TOKENS)


# خط رسمي قريب من خط البروفايل (Tajawal من جوجل — يُحمّل في عملاء البريد الداعمة مثل Apple Mail،
# ويعود إلى Tahoma في غيرها)
_FONT = "'Tajawal','Segoe UI','Dubai',Tahoma,Arial,sans-serif"
_FONT_IMPORT = ("<style>@import url('https://fonts.googleapis.com/css2?"
                "family=Tajawal:wght@400;500;700;800&display=swap');</style>")
# هوية سيارة آب (الملف التعريفي): خزامي #66489D + بنفسجي داكن/عميق + خزامي فاتح — ثنائي اللغة.
# كل الألوان من المرجع المركزي mandoob/brand.py (نفس هوية الواجهة والتقارير).
_L = _hx("66489D")       # الخزامي الرئيسي (أزرار/روابط/عناوين بارزة)
_DK = _hx("161124")      # البنفسجي الداكن (النص الأساسي + بداية التدرّج)
_DP = _hx("271F59")      # البنفسجي العميق (نهاية التدرّج)
_PL = _hx("C0B1D7")      # الخزامي الفاتح (تفاصيل فوق الداكن)
_BG = _hx("F4F4FA")      # خلفية الصفحة
_SOFT = _hx("EDE8F5")    # خزامي فاتح جدًا (خلفيات هادئة)
_LINE = _hx("E7E1F0")    # حدود فاتحة
_GREY = _hx("5E5871")    # رمادي بنفسجي (نص مساند/تواريخ)

# توقيع «فريق علاقات كبار العملاء» الافتراضي — يظهر في ختام رسالة العرض (VIP بخط أصغر خزامي).
DEFAULT_SIGNATURE_HTML = (
    "يسعدنا ترتيب عرض يناسب حجم أسطولكم وطبيعة تشغيله.<br>"
    f"<b style=\"color:{_DK};\">فريق علاقات كبار العملاء</b> "
    f"<span style=\"color:{_L};font-size:12px;font-weight:800;letter-spacing:1px;\">VIP</span><br>"
    "سيارة آب")

_BRAND_TAGLINE = "الحل الأمثل لإدارة أسطول مركباتك · Smart fuel management for your fleet"
# الموقع الرسمي الذي يزوره العميل لمعرفة المزيد
WEBSITE_URL = "https://syarahapp.com.sa"
WEBSITE_LABEL = "syarahapp.com.sa"
_SITE = WEBSITE_LABEL
# عناصر قابلة للتعديل: عرض المناسبة + التواصل عبر واتساب والرقم الموحّد
PROMO_ON = True
PROMO_TEXT = "🎉 خصم ٥٠٪ بمناسبة العام الجديد 2027 · 50% OFF"
WA_NUMBER = "9668003030305"       # رقم واتساب (الموحّد) بصيغة دولية لرابط wa.me
UNIFIED_NUMBER = "8003030305"     # الرقم الموحّد للعرض والاتصال
INFO_EMAIL = "info@syarahapp.sa"  # بريد المعلومات — يظهر في كل رسالة


# عرض كبار العملاء VIP — يظهر تلقائيًا للأساطيل الكبيرة (بطاقة فاخرة بنفسجي غامق + ذهبي)
VIP_MIN_VEHICLES = 30             # حدّ اعتبار المنشأة من كبار العملاء (عدد المركبات)
VIP_TITLE = "⭐ عرض كبار العملاء VIP · VIP Offer"
VIP_AR = "مدير حساب مخصّص · أسعار خاصة للأساطيل الكبيرة · دعم أولوية ٢٤/٧ · تقارير تنفيذية شهرية"
VIP_EN = "Dedicated account manager · Custom fleet pricing · 24/7 priority support · Monthly executive reports"


def is_vip_company(c) -> bool:
    """هل المنشأة من كبار العملاء؟ (أسطول كبير أو تقييم تسويقي مرتفع) — لإظهار عرض VIP."""
    if c is None:
        return False
    if (getattr(c, "vehicles_estimate", 0) or 0) >= VIP_MIN_VEHICLES:
        return True
    try:
        pts, _ = MK.score(c)
        return MK.score_band(pts) == "high"
    except Exception:  # noqa: BLE001
        return False


def _vip_html() -> str:
    return (
        f"<div style=\"margin:22px 0;background:{_DK};"
        f"background-image:linear-gradient(135deg,{_DK} 0%,{_DP} 100%);"
        f"border:1px solid {_L};border-radius:14px;padding:20px 22px;text-align:right;\">"
        f"<div style=\"color:{_PL};font-size:16px;font-weight:800;margin-bottom:8px;\">{VIP_TITLE}</div>"
        f"<div style=\"color:#f3ecff;font-size:14px;line-height:1.9;\">{VIP_AR}"
        f"<br><span dir=\"ltr\" style=\"display:inline-block;color:{_PL};font-size:13px;\">{VIP_EN}</span>"
        f"</div></div>")


def _promo_html() -> str:
    if not (PROMO_ON and PROMO_TEXT.strip()):
        return ""
    return (f"<div style=\"text-align:center;margin:0 0 22px;\">"
            f"<span style=\"display:inline-block;background:{_L};"
            f"background-image:linear-gradient(90deg,{_DP},{_L});color:#ffffff;font-weight:800;"
            f"font-size:15px;padding:11px 22px;border-radius:999px;letter-spacing:.3px;\">"
            f"{_html.escape(PROMO_TEXT)}</span></div>")


def _contact_html() -> str:
    wa = (f"<a href=\"https://wa.me/{WA_NUMBER}\" style=\"display:inline-block;background:#25d366;"
          f"color:#ffffff;text-decoration:none;padding:12px 24px;border-radius:10px;font-weight:700;"
          f"font-size:15px;\">💬 تواصل معنا عبر واتساب · Chat on WhatsApp</a>") if WA_NUMBER else ""
    site = (f"<div style=\"margin-top:12px;\"><a href=\"{WEBSITE_URL}\" "
            f"style=\"display:inline-block;background:{_L};color:#ffffff;text-decoration:none;"
            f"padding:12px 24px;border-radius:10px;font-weight:700;font-size:15px;\">"
            f"🌐 تعرّف أكثر · زيارة الموقع</a></div>") if WEBSITE_URL else ""
    num = (f"<div style=\"margin-top:12px;color:{_GREY};font-size:14px;\">الرقم الموحّد · Unified: "
           f"<a href=\"tel:{UNIFIED_NUMBER}\" style=\"color:{_L};font-weight:800;text-decoration:none;\">"
           f"{UNIFIED_NUMBER}</a></div>") if UNIFIED_NUMBER else ""
    info = (f"<div style=\"margin-top:6px;color:{_GREY};font-size:14px;\">للمعلومات · Info: "
            f"<a href=\"mailto:{INFO_EMAIL}\" style=\"color:{_L};font-weight:700;text-decoration:none;\">"
            f"{INFO_EMAIL}</a></div>") if INFO_EMAIL else ""
    if not (wa or site or num or info):
        return ""
    return (f"<div style=\"margin-top:26px;padding-top:20px;border-top:1px solid {_LINE};text-align:center;\">"
            f"{wa}{site}{num}{info}</div>")


def render_campaign_html(body: str, signature_html: str, brand: str, img_html: str, unsub_url: str,
                         vip: bool = False) -> str:
    """قالب بريد بهوية «سيارة آب» (بنفسجي متدرّج، شعار، لمسة سماوية، بطاقة فاتحة أنيقة).
    بنية جداول متوافقة مع عملاء البريد، RTL."""
    # ثنائي اللغة: الفقرة التي تبدأ بـ "EN:" تُعرض إنجليزية (LTR، أهدأ لونًا).
    # أول فقرة عربية = عنوان تشويقي بارز، وأول فقرة إنجليزية بعده = عنوان فرعي إنجليزي.
    blocks = [p for p in (body or "").split("\n\n") if p.strip()]
    parts, seen_ar_head, seen_en_head = [], False, False
    for p in blocks:
        is_en = p.lstrip().startswith("EN:")
        txt = p.lstrip()[3:].strip() if is_en else p
        esc = _html.escape(txt).replace(chr(10), "<br>")
        if not is_en and not seen_ar_head:
            seen_ar_head = True
            parts.append(f"<div style=\"font-size:22px;font-weight:800;color:{_L};line-height:1.6;"
                         f"margin:0 0 6px;\">{esc}</div>")
        elif is_en and not seen_en_head:
            seen_en_head = True
            parts.append(f"<div dir=\"ltr\" style=\"font-size:16px;font-weight:700;color:{_L};"
                         f"text-align:left;line-height:1.5;margin:0 0 16px;\">{esc}</div>")
        elif is_en:
            parts.append(f"<p dir=\"ltr\" style=\"margin:0 0 15px;text-align:left;color:{_GREY};"
                         f"font-size:14px;line-height:1.8;\">{esc}</p>")
        else:
            parts.append(f"<p style=\"margin:0 0 6px;\">{esc}</p>")
    paras = "".join(parts)
    sig_block = ""
    if (signature_html or "").strip():
        sig_block = (f"<div style=\"margin-top:26px;padding-top:18px;border-top:1px solid {_LINE};"
                     f"color:{_GREY};font-size:14px;line-height:1.9;\">{signature_html}</div>")
    wordmark = _html.escape(brand or "سيارة آب")
    return (
        f"{_FONT_IMPORT}"
        f"<div dir=\"rtl\" style=\"margin:0;padding:0;background:{_BG};\">"
        f"<table role=\"presentation\" width=\"100%\" cellpadding=\"0\" cellspacing=\"0\" "
        f"style=\"background:{_BG};padding:26px 12px;\"><tr><td align=\"center\">"
        f"<table role=\"presentation\" width=\"600\" cellpadding=\"0\" cellspacing=\"0\" "
        f"style=\"max-width:600px;width:100%;background:#ffffff;border:1px solid {_LINE};"
        f"border-radius:18px;overflow:hidden;font-family:{_FONT};"
        f"box-shadow:0 6px 22px rgba(22,17,36,.10);\">"
        # الترويسة — تدرّج بنفسجي داكن→عميق→خزامي مع الشعار (هوية سيارة آب)
        f"<tr><td style=\"background:{_DP};background-image:linear-gradient(120deg,{_DK} 0%,{_DP} 55%,{_L} 100%);"
        f"padding:22px 28px 20px;text-align:right;\">"
        f"<div style=\"color:#ffffff;font-size:26px;font-weight:800;letter-spacing:1px;\">{wordmark}</div>"
        f"<div style=\"color:{_PL};font-size:13px;letter-spacing:3px;margin-top:2px;"
        f"font-family:Arial,sans-serif;\">syarah app</div>"
        f"<div style=\"color:{_PL};font-size:12px;margin-top:8px;\">{_BRAND_TAGLINE}</div></td></tr>"
        # لمسة خزامية رفيعة
        f"<tr><td style=\"height:3px;background:{_L};background-image:linear-gradient(90deg,{_PL},{_L});"
        f"line-height:3px;font-size:0;\">&nbsp;</td></tr>"
        # المتن — شارة المناسبة، العنوان والنص، الصورة، التوقيع، ثم التواصل (واتساب/الموحّد/info)
        f"<tr><td style=\"padding:24px 28px;color:{_DK};font-size:15px;line-height:1.85;text-align:right;\">"
        f"{_promo_html()}{paras}{img_html}{(_vip_html() if vip else '')}{sig_block}{_contact_html()}</td></tr>"
        # التذييل
        f"<tr><td style=\"background:{_SOFT};padding:20px 30px;text-align:right;color:{_GREY};"
        f"font-size:12px;line-height:1.9;border-top:1px solid {_LINE};\">"
        f"<a href=\"https://{_SITE}\" style=\"color:{_L};text-decoration:none;font-weight:700;\">{_SITE}</a>"
        f"&nbsp;·&nbsp;{OPT_OUT_LINE}<br>"
        f"لإلغاء الاشتراك في الرسائل التسويقية "
        f"<a href=\"{unsub_url}\" style=\"color:{_L};text-decoration:underline;\">اضغط هنا</a>.</td></tr>"
        f"</table>"
        f"<div style=\"color:{_GREY};font-size:11px;margin-top:14px;font-family:Tahoma,Arial,sans-serif;\">"
        f"© سيارة آب · {_SITE}</div>"
        f"</td></tr></table></div>")


def unsub_url_for(send: MarketingSend) -> str:
    base = settings.public_base_url.rstrip("/")
    return f"{base}/u/{unsub_token(send)}"


def render_message(campaign: MarketingCampaign, send: MarketingSend, account: MailAccount,
                   vip: bool = False) -> tuple[str, str, str]:
    base = settings.public_base_url.rstrip("/")
    unsub_url = unsub_url_for(send)
    subject = _apply_placeholders(campaign.subject or campaign.name, send.company_name)
    body = _apply_placeholders(campaign.body, send.company_name)
    sig = (account.signature_html or "").strip() or DEFAULT_SIGNATURE_HTML
    brand = account.sender_name or "سيارة آب"
    img_html = ""
    if campaign.image_mode == "inline" and campaign.image_attachment_id:
        # نسخة مشتقّة من محتوى الصورة (sha) لكسر تخزين عملاء البريد (Outlook/Gmail) عند تبديلها
        img = getattr(campaign, "image", None)
        ver = (img.sha256[:12] if img and img.sha256 else str(campaign.image_attachment_id))
        img_html = (f"<div style=\"margin:18px 0;\"><img src=\"{base}/campaign-image/{campaign.image_attachment_id}?v={ver}\" "
                    f"alt=\"\" style=\"display:block;max-width:100%;height:auto;border-radius:12px;"
                    f"border:1px solid #eef1f4;\"></div>")
    html_body = render_campaign_html(body, sig, brand, img_html, unsub_url, vip=vip)
    # النص الصريح
    sig_text = re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>", "\n", sig)).strip()
    text = f"{body}\n\n{sig_text}\n\n{OPT_OUT_LINE}\nلإلغاء الاشتراك: {unsub_url}"
    return subject, text, html_body


def preferred_account(s) -> MailAccount | None:
    """حساب إرسال الحملات.

    يُفضّل حساب Resend نشط **وموثّق** (نطاق إرسال موثّق مثل send.mandoob.live يصل إلى
    أي عميل ويسمح بالرسائل التسويقية) لأنه الأنسب للحملات. فإن لم يوجد Resend موثّق،
    يرجع لحساب SMTP نشط (نطاق المنصة الحقيقي)، ثم لأي Resend نشط، وإلا للحساب النشط العام.
    """
    r = s.scalar(select(MailAccount).where(MailAccount.active.is_(True), MailAccount.provider == "resend",
                                           MailAccount.verified_at.is_not(None)).order_by(MailAccount.id))
    if r:
        return r
    smtp = s.scalar(select(MailAccount).where(MailAccount.active.is_(True), MailAccount.provider == "smtp")
                    .order_by(MailAccount.id))
    if smtp:
        return smtp
    r2 = s.scalar(select(MailAccount).where(MailAccount.active.is_(True), MailAccount.provider == "resend")
                  .order_by(MailAccount.id))
    return r2 or active_account(s)


def _account(s, campaign: MarketingCampaign) -> MailAccount | None:
    return (s.get(MailAccount, campaign.mail_account_id) if campaign.mail_account_id else None) or preferred_account(s)


# ---------------------------------------------------------------- نسخة تجريبية

def test_send(s, campaign: MarketingCampaign, to_email: str, vip: bool = False) -> tuple[bool, str]:
    acct = _account(s, campaign)
    if not acct:
        return False, "لا يوجد حساب بريد معتمد."
    fake = MarketingSend(campaign_id=campaign.id or 0, company_id=0, company_name="شركة تجريبية", email=to_email)
    subject, text, html_body = render_message(campaign, fake, acct, vip=vip)
    out = _build_email(s, campaign, acct, to_email, "[تجربة] " + subject, text, html_body)
    err = ""
    try:
        res = get_provider(acct).send(out)
    except Exception as e:  # noqa: BLE001
        res, err = None, str(e)[:300]
    ok = bool(res and res.accepted)
    detail = "أُرسلت النسخة التجريبية." if ok else (res.detail if res else err or "تعذّر الإرسال")
    _log_test(campaign, to_email, ok, detail)       # تُسجَّل ضمن «الرسائل التجريبية» فقط
    return ok, detail


def _log_test(campaign: MarketingCampaign, to_email: str, ok: bool, detail: str) -> None:
    bs = dict(campaign.build_summary or {})
    tests = list(bs.get("tests") or [])
    tests.append({"to": to_email, "at": now_utc().isoformat(), "ok": ok, "detail": detail[:200]})
    bs["tests"] = tests[-10:]
    campaign.build_summary = bs


INLINE_IMG_CID = "offerimg@syarahapp"  # معرّف الصورة المضمّنة داخل رسالة العرض


def _build_email(s, campaign, acct, to_email, subject, text, html_body, unsub_url: str = "") -> OutgoingEmail:
    data = name = mime = None
    inline_bytes = inline_mime = None
    if campaign.image_mode == "attach" and campaign.image_attachment_id:
        att = s.get(Attachment, campaign.image_attachment_id)
        if att:
            data, name, mime = att.read_bytes(), att.filename, att.mime_type
    elif campaign.image_mode == "inline" and campaign.image_attachment_id:
        # تضمين الصورة داخل الرسالة (CID) بدل الرابط الخارجي الذي يحجبه Outlook افتراضيًا
        att = s.get(Attachment, campaign.image_attachment_id)
        if att:
            inline_bytes = att.read_bytes()
            inline_mime = att.mime_type or "image/jpeg"
            # استبدال مصدر الصورة الخارجي في الـ HTML بمرجع CID
            html_body = re.sub(rf'src="[^"]*campaign-image/{campaign.image_attachment_id}[^"]*"',
                               f'src="cid:{INLINE_IMG_CID}"', html_body)
    return OutgoingEmail(from_addr=acct.sender_address, from_name=acct.sender_name, to=to_email, subject=subject,
                         text=text, html=html_body, reply_to=acct.reply_mailbox or None,
                         attachment_name=name, attachment_bytes=data, attachment_mime=mime or "application/octet-stream",
                         inline_image_bytes=inline_bytes, inline_image_mime=inline_mime or "image/jpeg",
                         inline_image_cid=(INLINE_IMG_CID if inline_bytes else None),
                         headers=_campaign_headers(campaign, unsub_url))


def _campaign_headers(campaign, unsub_url: str = "") -> dict:
    """ترويسات الحملة. List-Unsubscribe + List-Unsubscribe-Post تُفعّل زر «إلغاء الاشتراك»
    الرسمي في Gmail/Outlook (نقرة واحدة عبر POST وفق RFC 8058) وتحسّن سمعة الإرسال."""
    h = {"X-Mandoob-Campaign": str(campaign.id or 0)}
    if unsub_url:
        h["List-Unsubscribe"] = f"<{unsub_url}>"
        h["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    return h


# ---------------------------------------------------------------- الإطلاق (بوّابات أمان)

def launch_blockers(s, campaign: MarketingCampaign) -> list[str]:
    """أسباب منع الإطلاق الفعلي (فارغة = يجوز). الاختبار لا يمرّ من هنا."""
    st = MK.settings(s)
    out = []
    if not st.get("master_on"):
        out.append("المحرّك موقوف — فعّله من إعدادات مركز التسويق أولًا.")
    if (st.get("email_daily_cap") or 0) <= 0:
        out.append("السقف اليومي للبريد = ٠ — اضبط سقفًا يوميًا في الإعدادات قبل الإطلاق.")
    acct = _account(s, campaign)
    if not acct:
        out.append("لا يوجد حساب بريد معتمد.")
    else:
        from .sender import customer_send_block
        blk = customer_send_block(acct)
        if blk:
            out.append(blk)
    if campaign.total <= 0:
        out.append("لا يوجد مستلمون مؤهّلون في هذه الحملة.")
    if not (campaign.subject or "").strip():
        out.append("أكمل عنوان الرسالة.")
    if not (campaign.body or "").strip() and not campaign.image_attachment_id:
        out.append("أضف نص الرسالة أو صورة للعرض.")
    return out


def launch(s, campaign: MarketingCampaign, user: User) -> tuple[bool, str]:
    if campaign.status == "sending":
        return True, "الحملة قيد الإرسال بالفعل."
    if campaign.status in ("done", "canceled"):
        return False, "لا يمكن إطلاق حملة منتهية."
    blockers = launch_blockers(s, campaign)
    if blockers:
        return False, blockers[0]
    campaign.status = "sending"
    campaign.started_at = campaign.started_at or now_utc()
    campaign.launched_by_name = user.name
    return True, f"بدأ إرسال الحملة إلى {campaign.total} شركة."


def set_status(s, campaign: MarketingCampaign, status: str) -> None:
    campaign.status = status
    if status in ("done", "canceled"):
        campaign.finished_at = now_utc()


# ---------------------------------------------------------------- الإرسال الخلفي (عامل)

def sent_today_count(s) -> int:
    from .timeutil import riyadh_day_bounds_utc, riyadh_today
    start, end = riyadh_day_bounds_utc(riyadh_today())
    return s.scalar(select(func.count(MarketingSend.id)).where(
        MarketingSend.status.in_(("sent", "delivered")), MarketingSend.sent_at >= start,
        MarketingSend.sent_at < end)) or 0


def tick() -> dict:
    """دورة عامل واحدة: يرسل دفعة من رسائل الحملات الجارية ضمن السقف اليومي. آمن للتكرار."""
    stats = {"sent": 0, "failed": 0, "skipped": 0, "held": 0}
    with session_scope() as s:
        cap = int(MK.settings(s).get("email_daily_cap") or 0)
        if cap <= 0 or not MK.settings(s).get("master_on"):
            return stats
        remaining_today = max(0, cap - sent_today_count(s))
        if remaining_today <= 0:
            stats["held"] = 1
            return stats
        budget = min(SEND_BATCH, remaining_today)
        rows = list(s.execute(
            select(MarketingSend.id).join(MarketingCampaign, MarketingCampaign.id == MarketingSend.campaign_id)
            .where(MarketingSend.status == "queued", MarketingCampaign.status == "sending")
            .order_by(MarketingSend.id).limit(budget)).scalars())
    try:
        gap = float(settings.send_gap_seconds or 0)
    except (TypeError, ValueError):
        gap = 0.0
    for i, sid in enumerate(rows):
        _send_one(sid)
        if gap > 0 and i < len(rows) - 1:
            time.sleep(gap)  # تباطؤ بين الرسائل: يحمي سمعة الإرسال ويتجنّب حظر المزوّد
    with session_scope() as s:
        # إحصاء دقيق لنتائج هذه الدفعة (لا نفترض نجاح الكل)
        if rows:
            for st, n in s.execute(select(MarketingSend.status, func.count(MarketingSend.id))
                                   .where(MarketingSend.id.in_(rows)).group_by(MarketingSend.status)):
                if st in ("sent", "delivered"):
                    stats["sent"] += n
                elif st == "failed":
                    stats["failed"] += n
                elif st == "skipped":
                    stats["skipped"] += n
        # إتمام الحملات التي فرغت طوابيرها
        for camp in s.scalars(select(MarketingCampaign).where(MarketingCampaign.status == "sending")):
            left = s.scalar(select(func.count(MarketingSend.id)).where(
                MarketingSend.campaign_id == camp.id, MarketingSend.status.in_(("queued", "sending")))) or 0
            if left == 0:
                camp.status, camp.finished_at = "done", now_utc()
    return stats


def _send_one(send_id: int) -> None:
    """يرسل رسالة واحدة بأمان: يحجزها (sending) في معاملة، ثم يرسل، ثم يثبّت النتيجة — يمنع الإرسال المزدوج."""
    with session_scope() as s:
        send = s.get(MarketingSend, send_id)
        if not send or send.status != "queued":
            return
        campaign = s.get(MarketingCampaign, send.campaign_id)
        company = s.get(Company, send.company_id)
        if not campaign or campaign.status != "sending" or not company:
            return
        # إعادة تحقق لحظة الإرسال: قد يكون العميل طلب الإيقاف بعد التجهيز
        why = is_suppressed(s, company, send.email, "email")
        if company.is_test:
            why = "بيانات تجريبية"
        if company.do_not_contact or why:
            send.status, send.detail, send.updated_at = "skipped", (why or "طلب إيقاف التواصل"), now_utc()
            return
        send.status, send.updated_at = "sending", now_utc()  # حجز
    with session_scope() as s:
        send = s.get(MarketingSend, send_id)
        campaign = s.get(MarketingCampaign, send.campaign_id)
        company = s.get(Company, send.company_id)
        acct = _account(s, campaign)
        if not acct:
            send.status, send.detail = "queued", "لا يوجد حساب بريد"
            return
        subject, text, html_body = render_message(campaign, send, acct, vip=is_vip_company(company))
        out = _build_email(s, campaign, acct, send.email, subject, text, html_body, unsub_url=unsub_url_for(send))
        err = ""
        try:
            res = get_provider(acct).send(out)
        except Exception as e:  # noqa: BLE001
            res, err = None, str(e)[:300]
        if res and res.accepted:
            send.status, send.sent_at, send.updated_at = "sent", now_utc(), now_utc()
            send.provider_message_id = res.provider_message_id
            send.internet_message_id = res.internet_message_id or out.message_id
            send.detail = res.detail or ""
            _record_sent(s, campaign, send)
        else:
            detail = (res.detail if res else err)
            send.status, send.detail, send.updated_at = "failed", detail, now_utc()
            from .sender import alert_admins, looks_like_send_auth_failure
            if looks_like_send_auth_failure(detail):   # فشل مصادقة/عنوان: أوقف الحملة ونبّه الإدارة
                campaign.status = "paused"
                alert_admins(s, "تم إيقاف الحملة: تعذّر الإرسال من عنوان المُرسِل",
                             f"حملة «{campaign.subject or campaign.name}» توقّفت لأن الإرسال فشل: {detail}",
                             throttle_key="alert:send_failure")


def _record_sent(s, campaign: MarketingCampaign, send: MarketingSend) -> None:
    """يسجّل الإرسال في ملف الشركة، ويحدّث حالة العرض إن كانت الحملة عرضًا."""
    from .companies import log_activity
    c = s.get(Company, send.company_id)
    if not c:
        return
    log_activity(s, c.id, "campaign_sent", f"حملة بريدية: {campaign.subject or campaign.name}",
                 f"من {campaign.created_by_name or ''} — إلى {send.email}", ref_type="marketing_campaign", ref_id=campaign.id)
    if campaign.mark_as_offer:
        c.offer_sent_at = c.offer_sent_at or now_utc()
        if c.stage == "new":
            c.stage = "contacted"
        c.last_action, c.last_action_at = f"أُرسلت حملة/عرض: {campaign.subject or campaign.name}", now_utc()


# ---------------------------------------------------------------- تقارير

def counts(s, campaign_id: int) -> dict:
    rows = s.execute(select(MarketingSend.status, func.count(MarketingSend.id))
                     .where(MarketingSend.campaign_id == campaign_id).group_by(MarketingSend.status)).all()
    d = {k: 0 for k in ("queued", "sending", "sent", "delivered", "failed", "skipped")}
    for st, n in rows:
        d[st] = n
    d["total"] = sum(d[k] for k in ("queued", "sending", "sent", "delivered", "failed", "skipped"))
    return d


def _rate(n: int, d: int) -> float:
    return round(n / d * 100, 1) if d else 0.0


def engagement(s, campaign_id: int | None = None) -> dict:
    """ملخّص التفاعل من أحداث Resend. بلا campaign_id = كل الحملات مجتمعة.
    sent = كل ما خرج فعلًا (sent+delivered+ما ارتد/اشتكى بعد الإرسال)؛ النِّسب تُحسب عليه."""
    q = select(MarketingSend)
    if campaign_id is not None:
        q = q.where(MarketingSend.campaign_id == campaign_id)
    sent = delivered = opened = clicked = bounced = complained = 0
    for r in s.scalars(q.where(MarketingSend.status != "queued", MarketingSend.status != "skipped")):
        if r.sent_at or r.status in ("sent", "delivered"):
            sent += 1
        if r.delivered_at:
            delivered += 1
        if r.opened_at:
            opened += 1
        if r.clicked_at:
            clicked += 1
        if r.bounced_at:
            bounced += 1
        if r.complained_at:
            complained += 1
    base = delivered or sent  # النِّسب على المُسلَّم إن توفّر، وإلا على المُرسَل
    return {
        "sent": sent, "delivered": delivered, "opened": opened, "clicked": clicked,
        "bounced": bounced, "complained": complained,
        "delivery_rate": _rate(delivered, sent), "open_rate": _rate(opened, base),
        "click_rate": _rate(clicked, base), "ctr_opens": _rate(clicked, opened),
        "bounce_rate": _rate(bounced, sent), "complaint_rate": _rate(complained, sent),
    }


def engaged_recipients(s, campaign_id: int | None = None, kind: str = "opened",
                       page: int = 1, per: int = 100) -> tuple[list[MarketingSend], int]:
    """المستلمون المتفاعلون (opened/clicked) — لتركيز متابعة المندوبين على المهتمّين."""
    col = {"opened": MarketingSend.opened_at, "clicked": MarketingSend.clicked_at,
           "bounced": MarketingSend.bounced_at, "complained": MarketingSend.complained_at}.get(
        kind, MarketingSend.opened_at)
    q = select(MarketingSend).where(col.is_not(None))
    if campaign_id is not None:
        q = q.where(MarketingSend.campaign_id == campaign_id)
    total = s.scalar(select(func.count()).select_from(q.subquery())) or 0
    rows = list(s.scalars(q.order_by(col.desc()).limit(per).offset(max(0, (page - 1) * per))))
    return rows, total


def recipients(s, campaign_id: int, status: str = "", page: int = 1, per: int = 100) -> tuple[list[MarketingSend], int]:
    q = select(MarketingSend).where(MarketingSend.campaign_id == campaign_id)
    if status:
        q = q.where(MarketingSend.status == status)
    total = s.scalar(select(func.count()).select_from(q.subquery())) or 0
    rows = list(s.scalars(q.order_by(MarketingSend.id).limit(per).offset(max(0, (page - 1) * per))))
    return rows, total


def list_campaigns(s, limit: int = 50) -> list[MarketingCampaign]:
    return list(s.scalars(select(MarketingCampaign).order_by(MarketingCampaign.id.desc()).limit(limit)))


# ---------------------------------------------------------------- سجلّ المُرسَل إليهم (أسماء الشركات والإيميلات)

SENT_STATUSES = ("sent", "delivered")


def _sent_log_query(campaign_id: int = 0, q: str = ""):
    """استعلام رسائل الحملات التي أُرسلت فعلًا (sent/delivered)، مع اسم الحملة."""
    sel = (select(MarketingSend, MarketingCampaign.name)
           .join(MarketingCampaign, MarketingCampaign.id == MarketingSend.campaign_id)
           .where(MarketingSend.status.in_(SENT_STATUSES)))
    if campaign_id:
        sel = sel.where(MarketingSend.campaign_id == campaign_id)
    if q:
        like = f"%{q.strip()}%"
        sel = sel.where(or_(MarketingSend.company_name.ilike(like), MarketingSend.email.ilike(like)))
    return sel


def sent_log(s, campaign_id: int = 0, q: str = "", page: int = 1, per: int = 50):
    """صفحة من سجلّ المُرسَل إليهم (الأحدث أولًا) + الإجمالي. للعرض في قسم المسوّق."""
    sel = _sent_log_query(campaign_id, q)
    total = s.scalar(select(func.count()).select_from(sel.subquery())) or 0
    rows = s.execute(sel.order_by(MarketingSend.sent_at.desc().nullslast(), MarketingSend.id.desc())
                     .limit(per).offset(max(0, (page - 1) * per))).all()
    return [{"company": r[0].company_name, "email": r[0].email, "status": r[0].status,
             "sent_at": r[0].sent_at, "campaign": r[1], "campaign_id": r[0].campaign_id} for r in rows], total


def sent_log_all(s, campaign_id: int = 0, q: str = "", limit: int = 50000):
    """كل سجلّ المُرسَل إليهم (للتصدير إلى Excel)."""
    sel = _sent_log_query(campaign_id, q).order_by(MarketingSend.sent_at.desc().nullslast(), MarketingSend.id.desc()).limit(limit)
    return [{"company": r[0].company_name, "email": r[0].email, "status": r[0].status,
             "sent_at": r[0].sent_at, "campaign": r[1]} for r in s.execute(sel).all()]
