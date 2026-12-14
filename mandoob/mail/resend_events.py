"""أحداث Resend (Webhooks): التحقّق من التوقيع (Svix) وتطبيق إشارات التفاعل على MarketingSend.

Resend يرسل أحداثًا موقّعة بمعيار Svix عبر ترويسات svix-id / svix-timestamp / svix-signature
(وبعض الإصدارات webhook-id / webhook-timestamp / webhook-signature). نطابق الحدث بالرسالة عبر
data.email_id == MarketingSend.provider_message_id، فنملأ delivered/opened/clicked/bounced/complained.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import time

from sqlalchemy import select

from ..models import MarketingSend, Company, Suppression
from ..timeutil import now_utc

# أحداث نطابقها (الباقي يُقبل ويُتجاهل بهدوء)
_HANDLED = {
    "email.delivered", "email.opened", "email.clicked",
    "email.bounced", "email.complained", "email.delivery_delayed",
}


def _header(headers, *names) -> str:
    for n in names:
        v = headers.get(n) or headers.get(n.lower()) or headers.get(n.title())
        if v:
            return v
    return ""


def verify_signature(body: bytes, headers, secret: str, tolerance_s: int = 300) -> bool:
    """تحقّق توقيع Svix. body = جسم الطلب الخام (bytes). يعيد True إن طابق توقيعٌ واحد."""
    if not secret:
        return False
    msg_id = _header(headers, "svix-id", "webhook-id")
    ts = _header(headers, "svix-timestamp", "webhook-timestamp")
    sig_header = _header(headers, "svix-signature", "webhook-signature")
    if not (msg_id and ts and sig_header):
        return False
    # حماية من إعادة التشغيل: رفض الطوابع البعيدة
    try:
        if abs(time.time() - int(ts)) > tolerance_s:
            return False
    except (TypeError, ValueError):
        return False
    # السرّ: whsec_<base64>  →  بايتات؛ وإلا نستخدمه كما هو
    raw = secret
    if raw.startswith("whsec_"):
        raw = raw[len("whsec_"):]
    try:
        key = base64.b64decode(raw)
    except Exception:  # noqa: BLE001
        key = secret.encode()
    signed = b"%s.%s.%s" % (msg_id.encode(), ts.encode(), body)
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    # ترويسة التوقيع قد تحمل عدة توقيعات مفصولة بمسافات، كلٌّ بصيغة "v1,<sig>"
    for part in sig_header.split():
        _, _, val = part.partition(",")
        if val and hmac.compare_digest(val, expected):
            return True
    return False


def _parse_dt(v):
    if not v:
        return now_utc()
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception:  # noqa: BLE001
        return now_utc()


def apply_event(s, payload: dict) -> str:
    """يطبّق حدث Resend على MarketingSend المطابق. يعيد وصفًا قصيرًا للنتيجة (للسجل/الاختبار)."""
    etype = (payload or {}).get("type") or ""
    if etype not in _HANDLED:
        return "ignored"
    data = payload.get("data") or {}
    email_id = data.get("email_id") or data.get("id") or ""
    if not email_id:
        return "no_email_id"
    send = s.scalar(select(MarketingSend).where(MarketingSend.provider_message_id == str(email_id)))
    if send is None:
        return "no_match"
    at = _parse_dt(payload.get("created_at") or data.get("created_at"))
    send.updated_at = now_utc()

    if etype == "email.delivered":
        send.delivered_at = send.delivered_at or at
        if send.status == "sent":
            send.status = "delivered"
        return "delivered"
    if etype == "email.opened":
        send.opened_at = send.opened_at or at
        send.open_count = (send.open_count or 0) + 1
        return "opened"
    if etype == "email.clicked":
        send.clicked_at = send.clicked_at or at
        send.click_count = (send.click_count or 0) + 1
        send.opened_at = send.opened_at or at   # النقر يعني الفتح
        return "clicked"
    if etype == "email.delivery_delayed":
        send.detail = (send.detail or "") + " | تأخّر التسليم"
        return "delayed"
    if etype == "email.bounced":
        send.bounced_at = send.bounced_at or at
        send.status = "failed"
        send.detail = "ارتداد (bounce)"
        _suppress_email(s, send, source="bounce", reason="ارتداد بريد دائم")
        return "bounced"
    if etype == "email.complained":
        send.complained_at = send.complained_at or at
        send.detail = "شكوى سبام (complaint)"
        # شكوى = أقوى إشارة سلبية: أوقف كل تسويق لهذه الشركة فورًا لحماية السمعة
        c = s.get(Company, send.company_id) if send.company_id else None
        if c is not None:
            from ..inbox import apply_opt_out
            apply_opt_out(s, c, source="complaint", detail="شكوى سبام من العميل (Resend)",
                          email=send.email, channel="email")
        else:
            _suppress_email(s, send, source="complaint", reason="شكوى سبام")
        return "complained"
    return "ignored"


def _suppress_email(s, send: MarketingSend, *, source: str, reason: str) -> None:
    """يضيف البريد لقائمة الإيقاف (قناة email) إن لم يكن موجودًا — نظافة إرسال تحمي السمعة."""
    if not send.email:
        return
    exists = s.scalar(select(Suppression.id).where(
        Suppression.kind == "email", Suppression.value == send.email, Suppression.channel == "email"))
    if not exists:
        s.add(Suppression(kind="email", value=send.email, channel="email",
                          reason=reason, source=source, company_id=send.company_id))
