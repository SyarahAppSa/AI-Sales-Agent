"""مركز الرقابة والأمن الرقمي — المحرّك الخلفي.

- تتبّع الأجهزة والجلسات لكل موظف (نظام التشغيل، المتصفح، نوع الجهاز، عنوان الشبكة المُقنّع).
- اعتماد الأجهزة الجديدة من الإدارة فقط (الموظف لا يعتمد جهازه بنفسه).
- إلغاء جلسة جهاز محدّد أو كل الجلسات فورًا (إلغاء حقيقي من الخادم، لا منع مستقبلي فقط).
- سجل أمني مركزي بأربع مستويات خطورة + تنبيه فوري للإدارة.
- رصد سلوك مشبوه: جهاز جديد، جلسات متعددة من شبكات مختلفة، استخدام جلسة ملغاة، تكرار محاولات التنزيل،
  محاولة دخول من جهاز محظور، الوصول لصفحات غير مصرّح بها.

خصوصية: لا يُسجَّل أي رمز دخول أو كلمة مرور أو محتوى عميل. عنوان IP يُخزَّن مُقنّعًا فقط.
الموقع الجغرافي لا يُستخرج من خدمات خارجية (حمايةً لخصوصية الموظف وبيانات المنصة)؛ يُعرض «تقريبي: الشبكة» من العنوان المُقنّع.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import time
from datetime import timedelta

from sqlalchemy import func, select

from .db import session_scope
from .models import KnownDevice, LoginSession, Notification, SecurityEvent, User
from .timeutil import now_utc

# ---------------------------------------------------------------- السياسة الأمنية (قابلة للضبط من الإدارة)

POLICY_KEY = "security_policy"
DEFAULT_POLICY = {
    "device_mode": "moderate",   # moderate (أول جهاز تلقائي، الجديد يُعلَّق) / strict / monitor
    "auto_action": "off",        # off / critical / high  — الإيقاف التلقائي عند المخالفة
    "watermark": True,           # علامة مائية متغيّرة على الشاشات
    "blur_on_blur": True,        # تعتيم الشاشة عند مغادرة النافذة
    "hints": True,               # تسجيل مؤشرات التصوير/النسخ (ردع، بلا إيقاف تلقائي)
}


def policy(s) -> dict:
    from .models import Setting
    row = s.get(Setting, POLICY_KEY)
    return {**DEFAULT_POLICY, **((row.value or {}) if row else {})}


def set_policy(s, patch: dict, by: str = "") -> dict:
    from .models import Setting
    row = s.get(Setting, POLICY_KEY)
    cur = {**DEFAULT_POLICY, **((row.value or {}) if row else {})}
    for k, v in patch.items():
        if k in DEFAULT_POLICY:
            cur[k] = v
    if row is None:
        s.add(Setting(key=POLICY_KEY, value=cur))
    else:
        row.value = cur
    return cur


# ---------------------------------------------------------------- تحليل بصمة الجهاز والمتصفح

SEV_RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}
SEV_AR = {"low": "منخفض", "medium": "متوسط", "high": "مرتفع", "critical": "حرج"}

_BROWSERS = [
    ("Edg", "Edge"), ("OPR", "Opera"), ("YaBrowser", "Yandex"), ("SamsungBrowser", "Samsung Internet"),
    ("CriOS", "Chrome"), ("FxiOS", "Firefox"), ("Firefox", "Firefox"), ("Chrome", "Chrome"),
    ("Safari", "Safari"),
]


def parse_ua(ua: str) -> dict:
    """تحليل مبسّط موثوق لنظام التشغيل والمتصفح ونوع الجهاز من ترويسة User-Agent (بلا مكتبات خارجية)."""
    ua = ua or ""
    low = ua.lower()
    # نظام التشغيل
    os_name, os_ver = "غير معروف", ""
    if "windows nt" in low:
        m = re.search(r"windows nt ([\d.]+)", low)
        ver = {"10.0": "10/11", "6.3": "8.1", "6.2": "8", "6.1": "7"}.get(m.group(1) if m else "", "")
        os_name, os_ver = "Windows", ver
    elif "iphone" in low or "ipad" in low:
        m = re.search(r"os ([\d_]+)", low)
        os_name, os_ver = "iOS", (m.group(1).replace("_", ".") if m else "")
    elif "mac os x" in low:
        m = re.search(r"mac os x ([\d_]+)", low)
        os_name, os_ver = "macOS", (m.group(1).replace("_", ".") if m else "")
    elif "android" in low:
        m = re.search(r"android ([\d.]+)", low)
        os_name, os_ver = "Android", (m.group(1) if m else "")
    elif "linux" in low:
        os_name = "Linux"
    # المتصفح
    browser = "غير معروف"
    for token, name in _BROWSERS:
        if token.lower() in low:
            browser = name
            break
    # نوع الجهاز والعلامة
    if "ipad" in low or ("tablet" in low):
        dtype = "tablet"
    elif "mobi" in low or "iphone" in low or "android" in low:
        dtype = "mobile"
    else:
        dtype = "desktop"
    brand = ""
    for key, label in (("iphone", "Apple"), ("ipad", "Apple"), ("macintosh", "Apple"), ("samsung", "Samsung"),
                       ("pixel", "Google"), ("huawei", "Huawei"), ("xiaomi", "Xiaomi"), ("windows", "PC")):
        if key in low:
            brand = label
            break
    label = f"{browser} على {os_name}" + (f" {os_ver}" if os_ver else "")
    return {"os": os_name, "os_ver": os_ver, "browser": browser, "device_type": dtype, "brand": brand,
            "os_full": (os_name + (f" {os_ver}" if os_ver else "")), "label": label}


DEVICE_COOKIE = "did"


def device_token(request) -> tuple[str, bool]:
    """يعيد (الرمز، هل هو جديد). رمز عشوائي معتم لكل متصفح؛ تزويره يُنشئ جهازًا غير موثوق فقط (آمن)."""
    tok = request.cookies.get(DEVICE_COOKIE)
    if tok and re.fullmatch(r"[A-Za-z0-9_-]{16,64}", tok):
        return tok, False
    return secrets.token_urlsafe(24), True


def fingerprint(user_id: int, token: str) -> str:
    return hashlib.sha256(f"dev:{user_id}:{token}".encode()).hexdigest()


def _ua_of(request) -> str:
    return (request.headers.get("user-agent", "") or "")[:300]


def ip_masked_of(request) -> str:
    from .emergency import client_ip, mask_ip
    return mask_ip(client_ip(request.scope))


def net_label(ip_masked: str) -> str:
    """وصف تقريبي للموقع: نطاق الشبكة فقط (لا يوجد استخراج جغرافي من خدمات خارجية)."""
    return f"الشبكة {ip_masked}" if ip_masked and ip_masked != "؟" else "غير معروف"


# ---------------------------------------------------------------- تسجيل الأحداث الأمنية

KIND_AR = {
    "login": "تسجيل دخول",
    "login_first_device": "اعتماد تلقائي لأول جهاز",
    "login_new_device_held": "دخول من جهاز جديد — معلّق للموافقة",
    "login_blocked_device": "محاولة دخول من جهاز محظور",
    "device_approved": "اعتماد جهاز",
    "device_rejected": "رفض جهاز",
    "device_blocked": "حظر جهاز",
    "multi_device": "جلسات نشطة من شبكات مختلفة",
    "revoked_session_use": "استخدام جلسة ملغاة",
    "repeated_download": "تكرار محاولات تنزيل محظورة",
    "unauthorized_page": "محاولة وصول لصفحة غير مصرّح بها",
    "screenshot_hint": "مؤشّر محاولة تصوير شاشة",
    "copy_hint": "مؤشّر نسخ بيانات",
    "forced_logout": "إنهاء كل الجلسات",
    "session_ended": "إنهاء جلسة جهاز",
    "suspend": "إيقاف حساب",
    "reactivate": "إعادة تفعيل حساب",
    "policy_change": "تغيير السياسة الأمنية",
    "download_blocked": "منع تنزيل ملف",
}


def record(s, kind: str, severity: str = "low", *, user=None, request=None, page: str = "",
           detail: str = "", action_taken: str = "", actor_name: str = "", notify: bool = True) -> SecurityEvent:
    """يسجّل حدثًا أمنيًا، وينبّه أصحاب الصلاحية الأمنية (للمتوسط فأعلى)."""
    dev = parse_ua(_ua_of(request)) if request is not None else {}
    ev = SecurityEvent(
        kind=kind, severity=severity if severity in SEV_RANK else "low",
        user_id=getattr(user, "id", None), user_name=getattr(user, "name", "") or "",
        actor_name=actor_name or "", ip_masked=ip_masked_of(request) if request is not None else "",
        os=dev.get("os_full", ""), browser=dev.get("browser", ""), device_type=dev.get("device_type", ""),
        page=(page or (request.url.path if request is not None else ""))[:300],
        detail=_clean(detail)[:500], action_taken=action_taken[:200],
    )
    s.add(ev)
    s.flush()
    if ev.kind in VIOLATION_KINDS:   # الإيقاف التلقائي (إن فُعّل) يسري على المخالفات فقط، لا على إجراءات الإدارة
        maybe_auto_action(s, ev)
    if notify and SEV_RANK.get(ev.severity, 0) >= SEV_RANK["medium"]:
        _notify(s, ev)
    return ev


# مخالفات فعلية يصحّ عليها الإيقاف التلقائي (إن فُعّل) — تستبعد الأحداث الإدارية مثل الإيقاف/إنهاء الجلسات
VIOLATION_KINDS = {"login_blocked_device", "revoked_session_use", "repeated_download", "unauthorized_page", "multi_device"}


SECRET_RX = re.compile(r"(?i)(code|password|passwd|token|secret|api[_-]?key|authorization)[\"'=:\s]+[^\s,\"'}]+")


def _clean(t: str) -> str:
    return SECRET_RX.sub(lambda m: m.group(1) + "=•••", str(t or ""))


def can_security_perm(user, perm: str) -> bool:
    """صلاحية أمنية: المالك (admin) دائمًا، وغيره فقط إن مُنحت له صراحةً — لا تُمنح للمديرين تلقائيًا
    (بخلاف بقية الصلاحيات التي يملكها كل مدير)، لأن الأمن حسّاس ويبدأ مغلقًا تمامًا."""
    return getattr(user, "role", None) == "admin" or bool((getattr(user, "perms", None) or {}).get(perm))


def _guardians(s) -> list[User]:
    """من يملك صلاحية مركز الرقابة الأمنية (المالك دائمًا، ومن مُنح الصلاحية صراحةً)."""
    return [u for u in s.scalars(select(User).where(User.active.is_(True))) if can_security_perm(u, "security_center")]


def _notify(s, ev: SecurityEvent) -> None:
    icon = {"medium": "🟠", "high": "🔴", "critical": "🚨"}.get(ev.severity, "🔵")
    who = f" — {ev.user_name}" if ev.user_name else ""
    title = f"{icon} [{SEV_AR[ev.severity]}] {KIND_AR.get(ev.kind, ev.kind)}{who}"
    body = "مركز الرقابة والأمن الرقمي ← السجل الأمني"
    for u in _guardians(s):
        s.add(Notification(user_id=u.id, title=title[:300], body=body))
    if ev.severity == "critical":  # مخالفة حرجة: تنبيه بريدي فوري للإدارة
        try:
            from .emergency import alert_admins
            alert_admins(title, f"{KIND_AR.get(ev.kind, ev.kind)}\nالموظف: {ev.user_name}\nالشبكة: {ev.ip_masked}\n"
                                f"الصفحة: {ev.page}\nالتفاصيل: {ev.detail}", service="", throttle=False)
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- تسجيل الدخول واعتماد الأجهزة

def register_login(s, request, user: User, portal: str) -> tuple[str, str | None, str, bool]:
    """يُستدعى بعد التحقق الناجح من الهوية. يقرّر قبول الجلسة حسب سياسة الأجهزة.

    يعيد (result, sid, device_token, set_cookie):
      result = "ok"      → الجلسة مقبولة؛ ضع sid في جلسة الكوكي.
      result = "pending" → جهاز جديد معلّق بانتظار موافقة الإدارة؛ لا تُنشئ جلسة.
      result = "blocked" → الجهاز محظور؛ لا تُنشئ جلسة.
    set_cookie يعني أن المتصفح لا يملك كوكي did بعد (يجب ضبطه على الاستجابة).
    """
    from .permissions import is_admin
    tok, is_new_tok = device_token(request)
    fp = fingerprint(user.id, tok)
    dev_info = parse_ua(_ua_of(request))
    ipm = ip_masked_of(request)
    # مفتاح تجاوز تشغيلي اختياري (SECURITY_DEVICE_MODE): يتقدّم على السياسة المحفوظة.
    # يُستخدم في الاختبارات بقيمة trust_all؛ لا يُضبط في الإنتاج (تبقى سياسة قاعدة البيانات = moderate).
    mode = os.environ.get("SECURITY_DEVICE_MODE") or policy(s).get("device_mode", "moderate")

    kd = s.scalar(select(KnownDevice).where(KnownDevice.user_id == user.id, KnownDevice.fingerprint == fp))
    owner = is_admin(user)  # المالك/المديرون معفَون — لا يُحظرون ولا يُعلَّقون أبدًا

    # جهاز محظور صراحةً
    if kd is not None and kd.blocked and not owner:
        record(s, "login_blocked_device", "high", user=user, request=request,
               detail=f"الجهاز {kd.label} محظور. العنوان {ipm}.", action_taken="مُنع الدخول")
        return "blocked", None, tok, is_new_tok

    has_trusted = bool(s.scalar(select(func.count(KnownDevice.id)).where(
        KnownDevice.user_id == user.id, KnownDevice.trusted.is_(True), KnownDevice.blocked.is_(False))))
    first_ever = not has_trusted and kd is None

    # إنشاء/تحديث سجل الجهاز
    if kd is None:
        kd = KnownDevice(user_id=user.id, fingerprint=fp, label=dev_info["label"], os=dev_info["os_full"],
                         browser=dev_info["browser"], device_type=dev_info["device_type"], brand=dev_info["brand"],
                         first_ip_masked=ipm, last_ip_masked=ipm)
        s.add(kd)
        s.flush()
    kd.last_ip_masked, kd.last_seen = ipm, now_utc()

    def _trust(reason_kind: str, sev: str, detail: str):
        kd.trusted = True
        if owner and not kd.approved_by:
            kd.approved_by_name = "اعتماد تلقائي (المالك)"
            kd.approved_at = now_utc()
        kd.login_count += 1
        sid = _open_session(s, request, user, portal, kd, dev_info, ipm)
        record(s, reason_kind, sev, user=user, request=request, detail=detail,
               action_taken="قُبلت الجلسة", notify=False)
        _anomaly_on_login(s, request, user, sid, ipm)
        return "ok", sid, tok, is_new_tok

    if owner:
        return _trust("login", "low", f"دخول المالك/الإدارة من {dev_info['label']} ({ipm}).")
    if kd.trusted:
        return _trust("login", "low", f"دخول من جهاز معتمد: {dev_info['label']} ({ipm}).")
    if mode == "trust_all":  # تجاوز تشغيلي/اختباري: قبول صامت بلا تعليق
        return _trust("login", "low", f"دخول (وضع trust_all): {dev_info['label']} ({ipm}).")
    if mode == "monitor":
        return _trust("login_new_device_held", "medium",
                      f"مراقبة فقط: دخول من جهاز جديد غير معتمد {dev_info['label']} ({ipm}).")
    if first_ever and mode == "moderate":
        return _trust("login_first_device", "low",
                      f"اعتماد تلقائي لأول جهاز للموظف: {dev_info['label']} ({ipm}).")
    # جهاز جديد يُعلَّق بانتظار الموافقة (moderate مع وجود جهاز سابق، أو strict)
    record(s, "login_new_device_held", "high", user=user, request=request,
           detail=f"جهاز جديد غير معتمد: {dev_info['label']} ({ipm}). بانتظار موافقة الإدارة.",
           action_taken="عُلّق الدخول — يحتاج اعتماد الإدارة")
    return "pending", None, tok, is_new_tok


def _open_session(s, request, user: User, portal: str, kd: KnownDevice, dev_info: dict, ipm: str) -> str:
    sid = secrets.token_urlsafe(24)
    s.add(LoginSession(sid=sid, user_id=user.id, user_name=user.name, device_id=kd.id, portal=portal,
                       status="active", ip_masked=ipm, ua=_ua_of(request), os=dev_info["os_full"],
                       browser=dev_info["browser"], device_type=dev_info["device_type"], brand=dev_info["brand"]))
    return sid


def _anomaly_on_login(s, request, user: User, sid: str, ipm: str) -> None:
    """جلسات نشطة متزامنة من شبكات مختلفة خلال فترة قصيرة = سلوك يستحق المراجعة."""
    since = now_utc() - timedelta(minutes=15)
    others = list(s.scalars(select(LoginSession).where(
        LoginSession.user_id == user.id, LoginSession.status == "active", LoginSession.sid != sid,
        LoginSession.last_seen >= since)))
    nets = {o.ip_masked for o in others if o.ip_masked} | ({ipm} if ipm else set())
    if others and len(nets) > 1:
        record(s, "multi_device", "medium", user=user, request=request,
               detail=f"{len(others) + 1} جلسة نشطة من شبكات مختلفة ({'، '.join(sorted(nets))}) خلال ١٥ دقيقة.")


# ---------------------------------------------------------------- التحقق من الجلسة في كل طلب

_SEEN: dict[str, float] = {}


def check_session(s, sid: str, request=None) -> str:
    """يعيد حالة الجلسة: active / revoked / missing. يُحدِّث آخر ظهور (مُقنَّن لتفادي الكتابة المتكررة)."""
    if not sid:
        return "missing"
    ls = s.scalar(select(LoginSession).where(LoginSession.sid == sid))
    if ls is None:
        return "missing"
    if ls.status != "active":
        return "revoked"
    now = time.time()
    if now - _SEEN.get(sid, 0) > 90:
        _SEEN[sid] = now
        ls.last_seen = now_utc()
        if request is not None:
            ipm = ip_masked_of(request)
            if ipm and ipm != "؟":
                ls.ip_masked = ipm
    return "active"


def note_revoked_use(s, sid: str, request, user=None) -> None:
    once_key = f"revuse:{sid}"
    if time.time() - _SEEN.get(once_key, 0) < 600:
        return
    _SEEN[once_key] = time.time()
    record(s, "revoked_session_use", "high", user=user, request=request,
           detail="استُخدمت جلسة سبق إلغاؤها من الإدارة.", action_taken="رُفض الطلب وأُغلقت الجلسة")


# ---------------------------------------------------------------- الإجراءات الإدارية

def approve_device(s, device_id: int, actor: User) -> KnownDevice | None:
    kd = s.get(KnownDevice, device_id)
    if kd is None:
        return None
    kd.trusted, kd.blocked = True, False
    kd.approved_by, kd.approved_by_name, kd.approved_at = actor.id, actor.name, now_utc()
    u = s.get(User, kd.user_id)
    record(s, "device_approved", "low", user=u, actor_name=actor.name,
           detail=f"اعتُمد الجهاز {kd.label} للموظف {u.name if u else kd.user_id}.", notify=False)
    return kd


def reject_device(s, device_id: int, actor: User) -> KnownDevice | None:
    kd = s.get(KnownDevice, device_id)
    if kd is None:
        return None
    kd.trusted, kd.blocked = False, True
    u = s.get(User, kd.user_id)
    _revoke_device_sessions(s, kd, "device_rejected")
    record(s, "device_rejected", "medium", user=u, actor_name=actor.name,
           detail=f"رُفض الجهاز {kd.label} للموظف {u.name if u else kd.user_id} وأُغلقت جلساته.")
    return kd


def block_device(s, device_id: int, actor: User) -> KnownDevice | None:
    kd = s.get(KnownDevice, device_id)
    if kd is None:
        return None
    kd.trusted, kd.blocked = False, True
    u = s.get(User, kd.user_id)
    _revoke_device_sessions(s, kd, "device_blocked")
    record(s, "device_blocked", "medium", user=u, actor_name=actor.name,
           detail=f"حُظر الجهاز {kd.label} للموظف {u.name if u else kd.user_id}.")
    return kd


def _revoke_device_sessions(s, kd: KnownDevice, reason: str) -> int:
    n = 0
    for ls in s.scalars(select(LoginSession).where(LoginSession.device_id == kd.id, LoginSession.status == "active")):
        ls.status, ls.ended_at, ls.ended_reason = "revoked", now_utc(), reason
        n += 1
    return n


def end_session(s, sid: str, actor: User) -> bool:
    ls = s.scalar(select(LoginSession).where(LoginSession.sid == sid, LoginSession.status == "active"))
    if ls is None:
        return False
    ls.status, ls.ended_at, ls.ended_reason = "revoked", now_utc(), "admin_end_session"
    u = s.get(User, ls.user_id)
    record(s, "session_ended", "low", user=u, actor_name=actor.name,
           detail=f"أُنهيت جلسة جهاز ({ls.os} / {ls.browser} — {ls.ip_masked}) للموظف {u.name if u else ls.user_id}.",
           notify=False)
    return True


def logout_all(s, target: User, actor: User, reason: str = "admin_forced") -> int:
    """إنهاء كل جلسات الموظف فورًا: رفع session_version (يُبطل كل كوكيز الجلسة) + إغلاق سجلات الجلسات."""
    target.session_version = (target.session_version or 1) + 1
    n = 0
    for ls in s.scalars(select(LoginSession).where(LoginSession.user_id == target.id, LoginSession.status == "active")):
        ls.status, ls.ended_at, ls.ended_reason = "ended", now_utc(), reason
        n += 1
    record(s, "forced_logout", "medium", user=target, actor_name=actor.name,
           detail=f"أُنهيت كل جلسات {target.name} ({n} جلسة) من كل الأجهزة.")
    return n


def suspend(s, target: User, actor: User) -> None:
    from .models import LoginCode
    target.active = False
    target.session_version = (target.session_version or 1) + 1
    for ls in s.scalars(select(LoginSession).where(LoginSession.user_id == target.id, LoginSession.status == "active")):
        ls.status, ls.ended_at, ls.ended_reason = "ended", now_utc(), "suspended"
    for lc in s.scalars(select(LoginCode).where(LoginCode.user_id == target.id, LoginCode.used.is_(False))):
        lc.revoked = True
    record(s, "suspend", "high", user=target, actor_name=actor.name,
           detail=f"أُوقف حساب {target.name} فورًا وأُلغيت كل جلساته ورموزه.", action_taken="إيقاف فوري")


def reactivate(s, target: User, actor: User) -> None:
    target.active = True
    record(s, "reactivate", "low", user=target, actor_name=actor.name,
           detail=f"أُعيد تفعيل حساب {target.name}.", notify=False)


def maybe_auto_action(s, ev: SecurityEvent) -> None:
    """الإيقاف التلقائي عند المخالفة — مُعطّل افتراضيًا (القرار بيد الإدارة)."""
    mode = policy(s).get("auto_action", "off")
    if mode == "off" or ev.user_id is None:
        return
    threshold = "critical" if mode == "critical" else "high"
    if SEV_RANK.get(ev.severity, 0) < SEV_RANK[threshold]:
        return
    u = s.get(User, ev.user_id)
    if u is None or not u.active:
        return
    from .permissions import is_admin
    if is_admin(u):  # لا يُوقف المالك/الإدارة تلقائيًا أبدًا
        return
    u.active = False
    u.session_version = (u.session_version or 1) + 1
    for ls in s.scalars(select(LoginSession).where(LoginSession.user_id == u.id, LoginSession.status == "active")):
        ls.status, ls.ended_at, ls.ended_reason = "ended", now_utc(), "auto_suspend"
    ev.action_taken = (ev.action_taken + " + إيقاف تلقائي للحساب").strip(" +")


# ---------------------------------------------------------------- القراءات للوحة الرقابة

def active_sessions(s) -> list[dict]:
    since = now_utc() - timedelta(minutes=10)
    rows = s.scalars(select(LoginSession).where(LoginSession.status == "active", LoginSession.last_seen >= since)
                     .order_by(LoginSession.last_seen.desc())).all()
    out = []
    for ls in rows:
        out.append({"sid": ls.sid, "user": ls.user_name, "user_id": ls.user_id, "portal": ls.portal,
                    "os": ls.os, "browser": ls.browser, "device_type": ls.device_type, "net": net_label(ls.ip_masked),
                    "ip": ls.ip_masked, "since": ls.created_at, "last": ls.last_seen})
    return out


def pending_devices(s) -> list[dict]:
    rows = s.scalars(select(KnownDevice).where(KnownDevice.trusted.is_(False), KnownDevice.blocked.is_(False))
                     .order_by(KnownDevice.last_seen.desc())).all()
    out = []
    for kd in rows:
        u = s.get(User, kd.user_id)
        out.append({"id": kd.id, "user": u.name if u else kd.user_id, "user_id": kd.user_id, "label": kd.label,
                    "os": kd.os, "browser": kd.browser, "device_type": kd.device_type, "net": net_label(kd.last_ip_masked),
                    "seen": kd.last_seen})
    return out


def devices_of(s, user_id: int) -> list[dict]:
    rows = s.scalars(select(KnownDevice).where(KnownDevice.user_id == user_id)
                     .order_by(KnownDevice.last_seen.desc())).all()
    active_fp = {ls.device_id for ls in s.scalars(select(LoginSession).where(
        LoginSession.user_id == user_id, LoginSession.status == "active"))}
    return [{"id": kd.id, "label": kd.label, "os": kd.os, "browser": kd.browser, "device_type": kd.device_type,
             "trusted": kd.trusted, "blocked": kd.blocked, "net": net_label(kd.last_ip_masked),
             "approved_by": kd.approved_by_name, "approved_at": kd.approved_at, "logins": kd.login_count,
             "online": kd.id in active_fp, "first_seen": kd.first_seen, "last_seen": kd.last_seen} for kd in rows]


def events(s, severity: str = "", kind: str = "", user_q: str = "", limit: int = 200) -> list[dict]:
    q = select(SecurityEvent).order_by(SecurityEvent.id.desc())
    if severity in SEV_RANK:
        q = q.where(SecurityEvent.severity == severity)
    if kind:
        q = q.where(SecurityEvent.kind == kind)
    rows = s.scalars(q.limit(600)).all()
    out = []
    for e in rows:
        if user_q and user_q.strip().lower() not in (e.user_name or "").lower():
            continue
        out.append({"id": e.id, "at": e.at, "kind": e.kind, "kind_ar": KIND_AR.get(e.kind, e.kind),
                    "severity": e.severity, "sev_ar": SEV_AR[e.severity], "user": e.user_name, "user_id": e.user_id,
                    "actor": e.actor_name, "net": net_label(e.ip_masked), "ip": e.ip_masked, "os": e.os,
                    "browser": e.browser, "device_type": e.device_type, "page": e.page, "detail": e.detail,
                    "action": e.action_taken})
        if len(out) >= limit:
            break
    return out


def counts(s) -> dict:
    day = now_utc() - timedelta(hours=24)
    ten = now_utc() - timedelta(minutes=10)
    cnt = lambda q: s.scalar(q) or 0  # noqa: E731
    online = cnt(select(func.count(LoginSession.id)).where(LoginSession.status == "active", LoginSession.last_seen >= ten))
    pend = cnt(select(func.count(KnownDevice.id)).where(KnownDevice.trusted.is_(False), KnownDevice.blocked.is_(False)))
    crit = cnt(select(func.count(SecurityEvent.id)).where(SecurityEvent.severity == "critical", SecurityEvent.at >= day))
    high = cnt(select(func.count(SecurityEvent.id)).where(SecurityEvent.severity == "high", SecurityEvent.at >= day))
    unread = cnt(select(func.count(SecurityEvent.id)).where(SecurityEvent.read.is_(False),
                 SecurityEvent.severity.in_(("high", "critical"))))
    suspended = cnt(select(func.count(User.id)).where(User.active.is_(False)))
    blocked = cnt(select(func.count(KnownDevice.id)).where(KnownDevice.blocked.is_(True)))
    return {"online": online, "pending": pend, "critical_24h": crit, "high_24h": high, "unread": unread,
            "suspended": suspended, "blocked_devices": blocked}


def mark_read(s) -> None:
    for e in s.scalars(select(SecurityEvent).where(SecurityEvent.read.is_(False))):
        e.read = True


