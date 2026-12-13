"""هوية المُرسِل الرسمية للمنصة: «سيارة آب <syarahapp@mandoob.live>».

كل بريد يصل إلى العميل (حملات جماعية، رسائل فردية، عروض، متابعات، رسائل تجربة)
يجب أن يظهر منه هذا الاسم وهذا العنوان، وأن تصل ردود العميل إلى العنوان نفسه.
هذه الوحدة مرجعٌ واحد للعنوان المعتمد وفحوص السلامة، دون أي سرّ (كلمة مرور SMTP
تُدخَل من المالك عبر نموذج الإعدادات الآمن وتُحفظ مشفّرة، لا هنا)."""
from __future__ import annotations

APPROVED_NAME = "سيارة آب"
APPROVED_ADDR = "syarahapp@mandoob.live"
# العناوين الرسمية المعتمدة للإرسال للعملاء. يضاف إليها نطاق التسويق الموثّق على Resend
# (send.mandoob.live) الذي اعتمده المالك للحملات؛ أي عنوان خارجها يبقى ممنوعًا بالبوّابة.
APPROVED_ADDRS = {APPROVED_ADDR, "offers@send.mandoob.live"}


def norm(addr: str | None) -> str:
    return (addr or "").strip().lower()


def is_approved(acct) -> bool:
    """هل هوية حساب البريد ضمن المُرسِلين الرسميين المعتمدين؟"""
    return bool(acct) and norm(getattr(acct, "sender_address", "")) in APPROVED_ADDRS


def customer_send_block(acct) -> str | None:
    """سبب منع الإرسال للعملاء من هذا الحساب (None = مسموح).
    يُستخدم كبوّابة قبل أي حملة/عرض حتى لا يخرج بريد من عنوان غير معتمد."""
    if acct is None:
        return "لا يوجد حساب بريد معتمد."
    if getattr(acct, "provider", "") == "sandbox":
        return None                       # صندوق تجربة محلي: لا بريد حقيقي للعملاء، فلا تُطبّق البوّابة
    if not is_approved(acct):
        cur = norm(getattr(acct, "sender_address", "")) or "غير مضبوط"
        return (f"عنوان المُرسِل الحالي ({cur}) ليس العنوان الرسمي المعتمد "
                f"«{APPROVED_NAME} <{APPROVED_ADDR}>». اعتمده من صفحة البريد قبل الإرسال للعملاء.")
    return None


# دلائل فشل الإرسال بسبب المصادقة/رفض العنوان (لا بسبب العميل) — عندها نوقف وننبّه
_AUTH_FAIL_HINTS = ("535", "553", "554", "authentication", "auth failed", "not allowed",
                    "relay", "sender address rejected", "not verified", "domain", "forbidden",
                    "unauthorized", "401", "403", "smtpauth")


def looks_like_send_auth_failure(detail: str | None) -> bool:
    d = (detail or "").lower()
    return any(h in d for h in _AUTH_FAIL_HINTS)


def alert_admins(s, title: str, body: str, *, throttle_key: str = "", min_gap_s: int = 3600) -> bool:
    """ينشئ تنبيهًا في لوحة الإدارة (إشعار لكل مدير) مع تقييد التكرار. يعيد True إن أُرسِل الآن."""
    from sqlalchemy import select
    from .models import Notification, Setting, User
    from .timeutil import now_utc
    now = now_utc()
    if throttle_key:
        row = s.get(Setting, throttle_key)
        if row and (row.value or {}).get("at"):
            try:
                from datetime import datetime
                last = datetime.fromisoformat((row.value or {})["at"])
                if (now - last).total_seconds() < min_gap_s:
                    return False
            except Exception:  # noqa: BLE001
                pass
        if row is None:
            s.add(Setting(key=throttle_key, value={"at": now.isoformat()}))
        else:
            row.value = {"at": now.isoformat()}
    for u in s.scalars(select(User).where(User.role.in_(("admin", "manager")), User.active.is_(True))):
        s.add(Notification(user_id=u.id, title=title[:300], body=body[:2000]))
    return True
