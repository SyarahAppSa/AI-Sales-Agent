"""إرسال البريد عبر Resend (HTTP API) — https://resend.com

المفتاح سرّ يُقرأ من البيئة فقط (RESEND_API_KEY) ويُحفظ في Render، لا في الكود.
الإرسال الحقيقي للعملاء يتطلب «نطاقًا موثّقًا» في Resend (SPF/DKIM/DMARC) ليكون عنوان المُرسِل من نطاق سيارة آب؛
قبل توثيق النطاق يسمح Resend بالإرسال من onboarding@resend.dev إلى بريد صاحب الحساب فقط (للتجربة).
"""
from __future__ import annotations

import base64

import httpx

from ..config import settings
from .base import OutgoingEmail, SendResult

API_URL = "https://api.resend.com/emails"


class ResendProvider:
    name = "resend"

    def __init__(self, sender: str, account=None):
        self.sender = sender
        self.account = account

    def _key(self) -> str:
        return settings.resend_api_key

    def send(self, msg: OutgoingEmail) -> SendResult:
        key = self._key()
        if not key:
            return SendResult(accepted=False, detail="RESEND_API_KEY غير مضبوط على الخادم.")
        from_disp = f"{msg.from_name} <{msg.from_addr}>" if msg.from_name else msg.from_addr
        payload: dict = {"from": from_disp, "to": [msg.to], "subject": msg.subject,
                         "html": msg.html, "text": msg.text}
        if msg.reply_to:
            payload["reply_to"] = msg.reply_to
        extra = {k: v for k, v in (msg.headers or {}).items() if k and v}
        mid = msg.ensure_message_id()
        extra.setdefault("Message-ID", mid)
        if extra:
            payload["headers"] = extra
        attachments: list[dict] = []
        if msg.attachment_bytes is not None and msg.attachment_name:
            attachments.append({"filename": msg.attachment_name,
                                "content": base64.b64encode(msg.attachment_bytes).decode()})
        # صورة مضمّنة (CID): يدعمها Resend عبر content_id المطابق لـ src="cid:..." في الـ HTML،
        # فتظهر داخل الرسالة مثل SMTP/ZeptoMail بدل أن تُسقط.
        if msg.inline_image_bytes is not None and msg.inline_image_cid:
            cid = msg.inline_image_cid.strip("<>")
            mime = msg.inline_image_mime or "image/jpeg"
            ext = mime.split("/")[-1] or "jpg"
            attachments.append({"filename": f"{cid}.{ext}",
                                "content": base64.b64encode(msg.inline_image_bytes).decode(),
                                "content_id": cid, "content_type": mime})
        if attachments:
            payload["attachments"] = attachments
        try:
            r = httpx.post(API_URL, headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                           json=payload, timeout=30)
        except Exception as e:  # noqa: BLE001
            return SendResult(accepted=False, detail=f"تعذّر الاتصال بـ Resend: {str(e)[:200]}")
        if r.status_code in (200, 201):
            data = r.json() if r.content else {}
            return SendResult(accepted=True, provider_message_id=str(data.get("id") or ""),
                              internet_message_id=mid, detail="resend")
        detail = ""
        try:
            j = r.json()
            detail = j.get("message") or j.get("error") or r.text[:300]
        except Exception:  # noqa: BLE001
            detail = r.text[:300]
        return SendResult(accepted=False, detail=f"Resend {r.status_code}: {detail}")

    # غير مستخدمة للحملات (الإرسال فقط) — تُبقي التوافق مع واجهة المزوّد
    def fetch_new(self, cursor: dict):
        return [], cursor

    def busy_slots(self, user_email, start, end):
        return []

    def create_event(self, organizer, attendee, start, end, subject, body) -> str:
        raise NotImplementedError
