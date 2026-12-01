"""«أنا لست روبوتًا» على شاشة الدخول: Google reCAPTCHA v2 (Checkbox).
الخادم يتحقق من الرمز عند Google قبل إرسال كود الدخول، وكل رمز يصلح مرة واحدة (إعادة الإرسال تتطلب تحققًا جديدًا).
يعمل فقط إذا ضُبط RECAPTCHA_SITE_KEY وRECAPTCHA_SECRET على الخادم؛ وإلا يبقى الدخول كما هو."""
from __future__ import annotations

import logging
from urllib.parse import urlparse

import httpx

from .config import settings

log = logging.getLogger(__name__)
VERIFY_URL = "https://www.google.com/recaptcha/api/siteverify"

MSG_MISSING = "يرجى تأكيد «أنا لست روبوتًا» قبل إرسال كود الدخول"
MSG_EXPIRED = "انتهت صلاحية التحقق، يرجى المحاولة مرة أخرى"
MSG_FAILED = "تعذّر التحقق من «أنا لست روبوتًا»، يرجى المحاولة مرة أخرى"
MSG_DOWN = "خدمة التحقق من Google غير متاحة الآن، حاول بعد دقيقة"


def enabled() -> bool:
    return bool(settings.recaptcha_site_key and settings.recaptcha_secret)


def _allowed_hosts() -> set[str]:
    h = urlparse(settings.public_base_url).hostname or ""
    return {h, "localhost", "127.0.0.1"} | ({h[4:]} if h.startswith("www.") else {"www." + h})


def _post(data: dict) -> dict:
    r = httpx.post(VERIFY_URL, data=data, timeout=8)
    r.raise_for_status()
    return r.json()


def check(token: str, ip: str | None = None) -> str | None:
    """يعيد None إذا نجح التحقق، أو رسالة الخطأ بالعربية."""
    if not enabled():
        return None
    token = (token or "").strip()
    if not token:
        return MSG_MISSING
    data = {"secret": settings.recaptcha_secret, "response": token}
    if ip:
        data["remoteip"] = ip
    try:
        res = _post(data)
    except Exception as e:  # noqa: BLE001 — الرفض أسلم من السماح دون تحقق
        log.warning("recaptcha verify unreachable: %s", type(e).__name__)
        return MSG_DOWN
    if not res.get("success"):
        codes = set(res.get("error-codes") or [])
        return MSG_EXPIRED if "timeout-or-duplicate" in codes else MSG_FAILED
    host = res.get("hostname") or ""
    if host and host not in _allowed_hosts():
        log.warning("recaptcha hostname mismatch: %s", host)
        return MSG_FAILED
    return None
