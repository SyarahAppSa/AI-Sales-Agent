"""إرسال عبر SMTP (مثل بريد Zoho على الدومين): يكفي لأكواد الدخول. لا مزامنة صندوق ولا تقويم.

الإعداد على الخادم (لا في الكود): SMTP_HOST (مثل smtppro.zoho.com أو smtp.zoho.com)، SMTP_PORT (465)،
SMTP_USER (عنوان البريد)، SMTP_PASSWORD («كلمة مرور التطبيق» من إعدادات Zoho — سرّ يُحفظ في Render فقط).
"""
from __future__ import annotations

import smtplib
import ssl

from ..config import settings
from .base import OutgoingEmail, SendResult, build_mime


ZOHO_HOSTS = ["smtp.zoho.sa", "smtppro.zoho.sa", "smtppro.zoho.com", "smtp.zoho.com", "smtppro.zoho.eu", "smtp.zoho.eu"]


def _connect(host: str, port: int):
    ctx = ssl.create_default_context()
    if port == 465:
        return smtplib.SMTP_SSL(host, 465, context=ctx, timeout=20)
    srv = smtplib.SMTP(host, port, timeout=20)
    srv.starttls(context=ctx)
    return srv


def check_login(user: str, password: str, host: str | None = None) -> tuple[str | None, str]:
    """يجرّب الدخول (دون إرسال) على الخادم المحدد أو خوادم Zoho المعروفة. يعيد (الخادم الناجح، سبب الفشل)."""
    hosts = [host] if host else ZOHO_HOSTS
    reason = "تعذّر الوصول إلى خادم البريد"
    for h in hosts:
        try:
            with _connect(h, 465) as srv:
                srv.login(user, password)
            return h, ""
        except smtplib.SMTPAuthenticationError:
            reason = "كلمة السر أو البريد غير صحيح (إن كان التحقق بخطوتين مفعّلًا فاستخدم «كلمة مرور التطبيق» من Zoho)"
        except (smtplib.SMTPException, OSError):
            continue
    return None, reason


def _decode_hdr(raw: str | None) -> str:
    from email.header import decode_header
    if not raw:
        return ""
    out = []
    for part, enc in decode_header(raw):
        if isinstance(part, bytes):
            try:
                out.append(part.decode(enc or "utf-8", errors="replace"))
            except Exception:  # noqa: BLE001
                out.append(part.decode("utf-8", errors="replace"))
        else:
            out.append(part)
    return "".join(out)


def _plain_text(msg) -> str:
    """نصّ الرسالة: يفضّل text/plain؛ وإلا يجرّد وسوم HTML."""
    import re as _re
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition", "")):
                try:
                    return part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", errors="replace")
                except Exception:  # noqa: BLE001
                    continue
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                try:
                    html = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", errors="replace")
                    return _re.sub(r"<[^>]+>", " ", _re.sub(r"(?is)<br\s*/?>", "\n", html))
                except Exception:  # noqa: BLE001
                    continue
        return ""
    try:
        body = msg.get_payload(decode=True)
        txt = body.decode(msg.get_content_charset() or "utf-8", errors="replace") if body else ""
    except Exception:  # noqa: BLE001
        txt = ""
    if msg.get_content_type() == "text/html":
        txt = _re.sub(r"<[^>]+>", " ", _re.sub(r"(?is)<br\s*/?>", "\n", txt))
    return txt


def _to_inbound(uid: str, msg, parseaddr, parsedate_to_datetime):
    from datetime import datetime, timezone
    from .base import InboundEmail
    from_addr = (parseaddr(msg.get("From", ""))[1] or "").lower()
    subject = _decode_hdr(msg.get("Subject"))
    try:
        dt = parsedate_to_datetime(msg.get("Date"))
        received = dt.astimezone(timezone.utc).replace(tzinfo=None) if dt else datetime.utcnow()
    except Exception:  # noqa: BLE001
        received = datetime.utcnow()
    refs = (msg.get("References") or "").split()
    # رد تلقائي؟ (خارج المكتب)
    auto = (str(msg.get("Auto-Submitted", "")).lower() not in ("", "no")) or \
        bool(msg.get("X-Autoreply") or msg.get("X-Autorespond")) or \
        str(msg.get("Precedence", "")).lower() in ("auto_reply", "bulk", "junk")
    # ارتداد؟ (من mailer-daemon/postmaster أو تقرير حالة التسليم)
    is_bounce = any(k in from_addr for k in ("mailer-daemon", "postmaster")) or \
        "report-type=delivery-status" in str(msg.get("Content-Type", "")).lower()
    report_type = "bounced" if is_bounce else None
    failed_rcpt = msg.get("X-Failed-Recipients")
    return InboundEmail(
        provider_id=f"imap:{uid}", from_addr=from_addr, subject=subject,
        text=_plain_text(msg), received_at=received,
        internet_message_id=msg.get("Message-ID"), in_reply_to=msg.get("In-Reply-To"),
        references=refs, report_type=report_type,
        report_original_message_id=(refs[0] if (is_bounce and refs) else msg.get("In-Reply-To")),
        report_recipient=(failed_rcpt or None), auto_reply=auto)


class SMTPProvider:
    name = "smtp"

    def __init__(self, sender: str, account=None):
        self.sender = sender
        self.account = account

    def _creds(self):
        a = self.account
        if a is not None and a.smtp_password_enc:
            from ..secretbox import unseal
            return a.smtp_host, int(a.smtp_port or 465), a.smtp_user or self.sender, unseal(a.smtp_password_enc)
        return settings.smtp_host, int(settings.smtp_port), settings.smtp_user, settings.smtp_password

    def send(self, msg: OutgoingEmail) -> SendResult:
        mime = build_mime(msg)
        tries = [self._creds()]
        env = (settings.smtp_host, int(settings.smtp_port or 465), settings.smtp_user, settings.smtp_password)
        if settings.smtp_password and settings.smtp_user and env[3] != tries[0][3]:
            tries.append(env)  # احتياطي: كلمة السر في Render إن رُفضت المحفوظة (مثل تغيير كلمة السر في Zoho)
        detail = ""
        for host, port, user, password in tries:
            try:
                srv = _connect(host or "smtp.zoho.com", port)
                with srv:
                    srv.login(user, password)
                    srv.send_message(mime)
                mid = msg.ensure_message_id()
                return SendResult(accepted=True, provider_message_id=mid, internet_message_id=mid)
            except smtplib.SMTPAuthenticationError:
                detail = "auth"  # كلمة السر مرفوضة — يُجرّب الاحتياطي إن وُجد
            except smtplib.SMTPResponseException as e:
                # ردّ الخادم (رمز + رسالة) لا يحوي بيانات دخول — نلتقطه ليُشخَّص الرفض (حدود/حظر/إلخ)
                se = e.smtp_error
                if isinstance(se, bytes):
                    se = se.decode(errors="replace")
                detail = f"{e.smtp_code} {se}"[:300]
            except (smtplib.SMTPException, OSError) as e:
                detail = type(e).__name__  # بلا تفاصيل قد تحوي بيانات الدخول
        return SendResult(accepted=False, detail=detail)

    def _imap_hosts(self, smtp_host: str | None) -> list[str]:
        base = ["imappro.zoho.sa", "imap.zoho.sa", "imappro.zoho.com", "imap.zoho.com",
                "imappro.zoho.eu", "imap.zoho.eu"]
        if smtp_host:
            h = smtp_host.replace("smtppro.", "imappro.").replace("smtp.", "imap.")
            return [h] + [x for x in base if x != h]
        return base

    def fetch_new(self, cursor: dict):
        """يقرأ ردود العملاء من صندوق Zoho عبر IMAP. المؤشّر يحفظ آخر UID.
        أول تشغيل: يجلب ردود آخر 14 يومًا فقط (بحد 30) ثم يضبط المؤشّر على الأحدث —
        كي يلتقط الحديث دون إغراق تاريخ الصندوق أو تسجيل إيقافات قديمة بالخطأ."""
        import email as _email
        import imaplib
        from email.utils import parseaddr, parsedate_to_datetime

        host0, port, user, password = self._creds()
        if not (user and password):
            return [], cursor
        cursor = dict(cursor or {})
        last_uid = int(cursor.get("imap_uid") or 0)
        for host in self._imap_hosts(host0):
            try:
                M = imaplib.IMAP4_SSL(host, 993, timeout=25)
            except Exception:  # noqa: BLE001
                continue
            try:
                M.login(user, password)
                M.select("INBOX")
                typ, data = M.uid("search", None, "ALL")
                uids = (data[0] or b"").split()
                if not uids:
                    cursor["imap_uid"] = str(last_uid)
                    return [], cursor
                newest_uid = int(uids[-1])
                if last_uid == 0:
                    # أول تشغيل: نجلب ردود آخر 14 يومًا فقط (بحد 30) كي نلتقط الحديث
                    # دون إغراق تاريخ الصندوق أو تسجيل إيقافات قديمة؛ ثم نضبط المؤشّر على الأحدث.
                    from datetime import datetime, timedelta
                    since = (datetime.utcnow() - timedelta(days=14)).strftime("%d-%b-%Y")
                    typ, data = M.uid("search", None, "SINCE", since)
                    recent = (data[0] or b"").split()[-30:]
                    items = []
                    for u in recent:
                        typ, md = M.uid("fetch", u, "(RFC822)")
                        if md and md[0]:
                            items.append(_to_inbound(u.decode(), _email.message_from_bytes(md[0][1]),
                                                     parseaddr, parsedate_to_datetime))
                    cursor["imap_uid"] = str(newest_uid)
                    return items, cursor
                # تشغيل لاحق: الرسائل الأحدث من آخر UID معالَج
                typ, data = M.uid("search", None, f"UID {last_uid + 1}:*")
                new_uids = [u for u in (data[0] or b"").split() if int(u) > last_uid][:50]
                items = []
                for u in new_uids:
                    typ, md = M.uid("fetch", u, "(RFC822)")
                    if not md or not md[0]:
                        last_uid = max(last_uid, int(u))
                        continue
                    msg = _email.message_from_bytes(md[0][1])
                    items.append(_to_inbound(u.decode(), msg, parseaddr, parsedate_to_datetime))
                    last_uid = max(last_uid, int(u))
                cursor["imap_uid"] = str(last_uid)
                return items, cursor
            except imaplib.IMAP4.error:
                return [], cursor   # رفض الدخول/IMAP غير مفعّل: لا تكرّر على مضيفين آخرين
            except Exception:  # noqa: BLE001
                continue
            finally:
                try:
                    M.logout()
                except Exception:  # noqa: BLE001
                    pass
        return [], cursor

    def busy_slots(self, user_email, start, end):
        return []

    def create_event(self, organizer, attendee, start, end, subject, body):
        raise RuntimeError("التقويم غير مدعوم عبر SMTP")
