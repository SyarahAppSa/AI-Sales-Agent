"""إرسال البريد عبر Zoho ZeptoMail (HTTP API) — خدمة الإرسال المعاملاتي بحجم كبير.

رمز الإرسال سرّ يُقرأ من البيئة فقط (ZEPTOMAIL_TOKEN) ويُحفظ في Render، لا في الكود.
الإرسال الحقيقي للعملاء يتطلب «نطاقًا موثّقًا» في ZeptoMail (SPF/DKIM) ليكون عنوان المُرسِل من نطاق سيارة آب.
مركز بيانات Zoho قد يكون عالميًا (api.zeptomail.com) أو إقليميًا (api.zeptomail.sa)؛ يُضبط عبر ZEPTOMAIL_API_URL.
"""
from __future__ import annotations

import base64

import httpx

from ..config import settings
from .base import OutgoingEmail, SendResult

DEFAULT_API_URL = "https://api.zeptomail.com/v1.1/email"


class ZeptoMailProvider:
    name = "zeptomail"

    def __init__(self, sender: str, account=None):
        self.sender = sender
        self.account = account

    def _key(self) -> str:
        # الأفضلية لرمز محفوظ مختومًا على الحساب (يُدخَل من نموذج المنصة الآمن)، ثم متغيّر البيئة
        a = self.account
        if a is not None and getattr(a, "smtp_password_enc", None):
            from ..secretbox import unseal
            try:
                tok = unseal(a.smtp_password_enc)
                if tok:
                    return tok
            except Exception:  # noqa: BLE001
                pass
        return settings.zeptomail_token

    def _url(self) -> str:
        return settings.zeptomail_api_url or DEFAULT_API_URL

    def send(self, msg: OutgoingEmail) -> SendResult:
        key = self._key()
        if not key:
            return SendResult(accepted=False, detail="ZEPTOMAIL_TOKEN غير مضبوط على الخادم.")
        # ZeptoMail يتطلب بادئة «Zoho-enczapikey» قبل الرمز؛ نقبل الرمز بالبادئة أو بدونها
        auth = key if key.lower().startswith("zoho-enczapikey") else f"Zoho-enczapikey {key}"
        payload: dict = {
            "from": {"address": msg.from_addr, "name": msg.from_name or msg.from_addr},
            "to": [{"email_address": {"address": msg.to}}],
            "subject": msg.subject,
            "htmlbody": msg.html,
            "textbody": msg.text,
        }
        if msg.reply_to:
            payload["reply_to"] = [{"address": msg.reply_to}]
        mid = msg.ensure_message_id()  # يُحتفظ به داخليًا للربط؛ ZeptoMail يولّد معرّفه الخاص
        if msg.inline_image_bytes is not None and msg.inline_image_cid:
            payload["inline_images"] = [{
                "mime_type": msg.inline_image_mime or "image/jpeg",
                "content": base64.b64encode(msg.inline_image_bytes).decode(),
                "cid": msg.inline_image_cid.strip("<>"),
            }]
        if msg.attachment_bytes is not None and msg.attachment_name:
            payload["attachments"] = [{
                "content": base64.b64encode(msg.attachment_bytes).decode(),
                "mime_type": msg.attachment_mime,
                "name": msg.attachment_name,
            }]
        try:
            r = httpx.post(self._url(), headers={"Authorization": auth, "Content-Type": "application/json",
                                                 "Accept": "application/json"}, json=payload, timeout=30)
        except Exception as e:  # noqa: BLE001
            return SendResult(accepted=False, detail=f"تعذّر الاتصال بـ ZeptoMail: {str(e)[:200]}")
        if r.status_code in (200, 201):
            data = r.json() if r.content else {}
            rid = str(data.get("request_id") or "")
            return SendResult(accepted=True, provider_message_id=rid, internet_message_id=mid, detail="zeptomail")
        detail = ""
        try:
            j = r.json()
            err = j.get("error") if isinstance(j, dict) else None
            parts: list[str] = []
            if isinstance(err, dict):
                if err.get("message"):
                    parts.append(str(err["message"]))
                for d in (err.get("details") or []):
                    if isinstance(d, dict) and d.get("message"):
                        parts.append(str(d["message"]))          # يكشف السبب الدقيق (مثل: تجاوز حد الحساب التجريبي)
                if not parts and err.get("sub_code"):
                    parts.append(str(err["sub_code"]))
            detail = " — ".join(parts) or (j.get("message") if isinstance(j, dict) else "") or r.text[:300]
        except Exception:  # noqa: BLE001
            detail = r.text[:300]
        return SendResult(accepted=False, detail=f"ZeptoMail {r.status_code}: {str(detail)[:400]}")

    # غير مستخدمة للحملات (الإرسال فقط) — تُبقي التوافق مع واجهة المزوّد
    def fetch_new(self, cursor: dict):
        return [], cursor

    def busy_slots(self, user_email, start, end):
        return []

    def create_event(self, organizer, attendee, start, end, subject, body) -> str:
        raise NotImplementedError
