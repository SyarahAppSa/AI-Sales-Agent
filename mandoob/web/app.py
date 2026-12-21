"""الواجهة العربية (من اليمين لليسار) — FastAPI + Jinja2."""
from __future__ import annotations

import hashlib
import os
import json
import logging
import secrets
import threading
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import String, func, select
from starlette.middleware.sessions import SessionMiddleware

from .. import jobs
from ..auth import ROLE_LABELS, authenticate, ensure_admin, hash_password
from ..companies import OPERATOR_LABELS, SOURCE_LABELS, log_activity
from ..config import settings
from ..db import SessionLocal, init_db, session_scope
from ..discovery.sources import DirectoryImportSource
from ..models import (LoginCode, Attachment, Call, Campaign, Category, Company, Consent, DiscoveryRun, ExistingCustomer,
                      InboundMessage, MailAccount, Meeting, Notification, Offer, OutboundMessage, Setting,
                      Suppression, Task, User)
from ..normalize import domain_of, format_phone_display, normalize_email, normalize_name, normalize_phone
from ..reports import (STAGE_LABELS, STATUS_LABELS, OfferFilters, company_timeline, daily_report, dashboard,
                       export_offers_xlsx, needs_followup_today, offers_report, scope_companies)
from ..replyparse import INTENT_LABELS
from ..segments import REGIONS
from ..targeting import CITIES, SECTORS, parse_request
from ..timeutil import fmt, fmt_date, now_utc, riyadh_to_utc, riyadh_today, to_riyadh

log = logging.getLogger(__name__)
HERE = Path(__file__).parent

from contextlib import asynccontextmanager


@asynccontextmanager
async def _lifespan(_app):
    _startup()
    yield


app = FastAPI(title="المندوب الذكي لسيارة اب", docs_url=None, redoc_url=None, lifespan=_lifespan)


@app.middleware("http")
async def _server_timing(request: Request, call_next):
    """زمن معالجة الخادم لكل طلب في ترويسة Server-Timing (لقياس الأداء محليًا وعلى الإنتاج)."""
    import time as _t
    t0 = _t.perf_counter()
    resp = await call_next(request)
    try:
        resp.headers["Server-Timing"] = f"app;dur={(_t.perf_counter() - t0) * 1000:.1f}"
    except Exception:  # noqa: BLE001
        pass
    # ترويسات أمان على كل استجابة (تصلّب ضد MIME-sniffing وClickjacking وتسريب المرجع).
    try:
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        resp.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
        # HSTS فقط على https (الإنتاج) حتى لا يكسر التطوير المحلي على http.
        if request.url.scheme == "https" or (settings.public_base_url or "").startswith("https://"):
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    except Exception:  # noqa: BLE001
        pass
    return resp


@app.middleware("http")
async def _enforce_sections(request: Request, call_next):
    """فرض صلاحيات الأقسام على مدراء الأقسام مركزيًا: المالك يمرّ دائمًا؛ المدير لا يصل قسمًا
    لم يُمنح صلاحيته (يُعاد للوحة التحكم برسالة). لا يمسّ تسجيل الدخول ولا اللوحة ولا المندوبين."""
    try:
        sess = request.session
    except Exception:  # noqa: BLE001 — قبل تحميل جلسة (مسارات ثابتة مثلًا)
        return await call_next(request)
    if request.method in ("GET", "POST") and sess.get("portal") == "admin" and sess.get("uid"):
        from .. import sections as SECT
        perm = SECT.section_for_path(request.url.path)
        if perm:
            with session_scope() as s:
                u = _session_user(request, s, "admin")
                if u is not None and u.role == "manager" and not SECT.allowed(u, perm):
                    sess["flash"] = {"kind": "err",
                                     "msg": "ليس لديك صلاحية لهذا القسم — راجع مدير المنصة لمنحك إياه."}
                    return RedirectResponse("/", status_code=303)
    return await call_next(request)


class LangMiddleware:
    """لغة الطلب (الجلسة ← ملف تعريف الارتباط ← العربية) + ترجمة صفحات HTML إلى الإنجليزية عند اختيارها."""

    def __init__(self, app_):
        self.app = app_

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        from http.cookies import SimpleCookie
        from ..i18n import LANGS, reset_lang, set_lang, translate_html
        lang = (scope.get("session") or {}).get("lang")
        if lang not in LANGS:
            ck = SimpleCookie()
            for k, v in scope.get("headers") or []:
                if k == b"cookie":
                    ck.load(v.decode("latin-1"))
            lang = ck["lang"].value if "lang" in ck and ck["lang"].value in LANGS else "ar"
        token = set_lang(lang)
        if lang == "ar":
            try:
                return await self.app(scope, receive, send)
            finally:
                reset_lang(token)
        start, chunks = {}, []

        async def _send(msg):
            if msg["type"] == "http.response.start":
                start.update(msg)
                ctype = dict(msg.get("headers") or []).get(b"content-type", b"")
                start["_html"] = ctype.startswith(b"text/html")
                if not start["_html"]:
                    await send(msg)
                return
            if msg["type"] == "http.response.body" and start.get("_html"):
                chunks.append(msg.get("body", b""))
                if msg.get("more_body"):
                    return
                body = translate_html(b"".join(chunks).decode("utf-8")).encode("utf-8")
                hdrs = [(k, v) for k, v in start.get("headers", []) if k != b"content-length"]
                hdrs.append((b"content-length", str(len(body)).encode()))
                await send({"type": "http.response.start", "status": start["status"], "headers": hdrs})
                await send({"type": "http.response.body", "body": body})
                return
            await send(msg)
        try:
            await self.app(scope, receive, _send)
        finally:
            reset_lang(token)


app.add_middleware(LangMiddleware)  # داخل الجلسة: يقرأ لغة المستخدم المحفوظة فيها
from ..emergency import DownloadGuard  # noqa: E402
app.add_middleware(DownloadGuard)  # منع كل تنزيل وتسجيل المحاولة (يحتاج الجلسة لمعرفة المستخدم)
app.add_middleware(SessionMiddleware, secret_key=settings.secret_key, max_age=60 * 60 * 12, same_site="lax",
                   https_only=settings.public_base_url.startswith("https"))
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.globals.update(fmt=fmt, fmt_date=fmt_date, STATUS_LABELS=STATUS_LABELS, STAGE_LABELS=STAGE_LABELS,
                             SECTORS=SECTORS, CITIES=list(CITIES), REGIONS=REGIONS, OPERATOR_LABELS=OPERATOR_LABELS, ROLE_LABELS=ROLE_LABELS,
                             INTENT_LABELS=INTENT_LABELS, SOURCE_LABELS=SOURCE_LABELS, phone=format_phone_display)
from ..activities import ENTITY_TYPES, VEHICLE_INDICATOR  # noqa: E402
templates.env.globals.update(ENTITY_TYPES=ENTITY_TYPES, VEHICLE_INDICATOR=VEHICLE_INDICATOR)
from ..i18n import current_lang as _cur_lang  # noqa: E402
templates.env.globals.update(cur_lang=_cur_lang)
from ..companies import owned_phones as _owned_phones  # noqa: E402
templates.env.globals.update(owned_phones=_owned_phones)


def _startup() -> None:
    init_db()
    _cap_threadpool()
    ensure_admin(settings.admin_email, settings.admin_password)
    from ..permissions import backfill_default_perms
    with session_scope() as s:
        backfill_default_perms(s)
    if settings.run_scheduler_in_web:
        from ..worker import start_background
        start_background()
    elif not os.environ.get("PYTEST_CURRENT_TEST") and settings.database_url.startswith("postgres"):
        _start_watchdog()


def _cap_threadpool() -> None:
    """حدّ عدد خيوط تنفيذ المسارات المتزامنة بحيث لا يتجاوز سعة تجمّع قاعدة البيانات.

    المسارات المتزامنة (SQLAlchemy المتزامن) تعمل في تجمّع خيوط Starlette (الافتراضي ٤٠)، وكل طلب يحجز
    اتصالًا طوال معالجته. سعة التجمّع ٣٠ (١٠ + ٢٠ فائض). لو سُمح بأكثر من ٣٠ خيطًا متزامنًا لفَرغ التجمّع
    فيفشل الطلب بخطأ «QueuePool timeout» بعد ٣٠ ثانية تحت ضغط عالٍ. نضبط الحدّ دون سعة التجمّع، فتنتظر
    الطلبات الزائدة في طابور داخل الذاكرة (رخيص) بدل أن تفشل — تدهور لطيف تحت ضغط ٦٠ مستخدمًا متزامنًا.
    """
    try:
        import anyio.to_thread
        cap = int(os.environ.get("WEB_THREAD_LIMIT", "24"))
        anyio.to_thread.current_default_thread_limiter().total_tokens = max(4, cap)
    except Exception as e:  # noqa: BLE001 — لا يجب أن يمنع الإقلاع
        log.warning("thread limiter cap skipped: %s", type(e).__name__)


def _start_watchdog() -> None:
    """مراقبة العامل من خدمة الموقع: يصل تنبيه للمالك إن توقف البحث المجدول."""
    import threading
    import time as _t
    from ..emergency import watchdog

    def loop():
        while True:
            _t.sleep(300)
            watchdog()
    threading.Thread(target=loop, name="worker-watchdog", daemon=True).start()


# ---------------------------------------------------------------- أدوات

class LoginRequired(Exception):
    def __init__(self, to: str = "/admin/login"):
        self.to = to


@app.exception_handler(LoginRequired)
async def _login_redirect(request, exc):
    return RedirectResponse(exc.to, status_code=303)


def get_db():
    s = SessionLocal()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def _session_user(request: Request, s, portal: str) -> User | None:
    """يعيد المستخدم فقط إن كانت جلسته لهذه البوابة، وحسابه نشط، ولم تُغلق جلساته (إيقاف/تغيير)."""
    uid, sv, p = request.session.get("uid"), request.session.get("sv"), request.session.get("portal")
    if not uid or p != portal:
        return None
    user = s.get(User, uid)
    if not user or not user.active or user.session_version != sv:
        request.session.clear()
        return None
    from ..auth import portal_of
    if portal_of(user) != portal:
        request.session.clear()
        return None
    sid = request.session.get("sid")
    if sid:  # الجلسات المنشأة بعد تفعيل مركز الأمن تحمل sid؛ القديمة بلا sid تبقى صالحة حتى انتهائها
        from .. import security as SEC
        st = SEC.check_session(s, sid, request)
        if st != "active":
            if st == "revoked":
                SEC.note_revoked_use(s, sid, request, user)
            request.session.clear()
            return None
    return user


def current_user(request: Request, s=Depends(get_db, scope="function")) -> User:
    """بوابة الإدارة."""
    user = _session_user(request, s, "admin")
    if user is None:
        raise LoginRequired("/portal" if request.session.get("portal") == "staff" else "/admin/login")
    return user


def staff_user(request: Request, s=Depends(get_db, scope="function")) -> User:
    """بوابة الموظفين."""
    user = _session_user(request, s, "staff")
    if user is None:
        raise LoginRequired("/portal/login")
    return user


def require_manager(user: User = Depends(current_user)) -> User:
    if user.role not in ("admin", "manager"):
        raise HTTPException(403, "هذه الصفحة لمدير المبيعات فقط")
    return user


def require_admin(user: User = Depends(current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(403, "هذه الصفحة لمدير المنصة فقط")
    return user


def render(request: Request, name: str, user: User | None, s=None, **ctx):
    unread = 0
    if user is not None and s is not None:
        unread = s.scalar(select(func.count(Notification.id)).where(Notification.user_id == user.id,
                                                                    Notification.read.is_(False))) or 0
    flash = request.session.pop("flash", None)
    demo = False
    if user is not None and s is not None:
        from ..reports import demo_view
        demo = demo_view(s)
    emerg = 0
    if user is not None and s is not None:
        from ..emergency import can_access
        from ..models import DownloadAttempt
        if can_access(user):
            emerg = s.scalar(select(func.count(DownloadAttempt.id)).where(DownloadAttempt.read.is_(False))) or 0
    cm_unread = 0
    if user is not None and s is not None and user.role in ("admin", "manager"):
        from ..customer_mail import unread_count
        cm_unread = unread_count(s)
    secp = _sec_policy_flags(s, user)
    sec_unread = 0
    if user is not None and s is not None and _can_security(user):
        from ..models import SecurityEvent as _SE
        sec_unread = s.scalar(select(func.count(_SE.id)).where(_SE.read.is_(False),
                     _SE.severity.in_(("high", "critical")))) or 0
    show_wm = user is not None and user.role != "admin" and secp.get("watermark", True)
    sender_warn = ""
    if user is not None and s is not None and user.role in ("admin", "manager"):
        from ..outreach import active_account
        from ..sender import APPROVED_ADDR, APPROVED_NAME, is_approved
        if not is_approved(active_account(s)):
            sender_warn = f"عنوان المُرسِل الرسمي «{APPROVED_NAME} <{APPROVED_ADDR}>» غير مُعتمد بعد — الإرسال للعملاء موقوف حتى اعتماده من صفحة البريد."
    return templates.TemplateResponse(request, name, {"user": user, "unread": unread, "flash": flash, "demo_on": demo,
                                                      "emerg_unread": emerg, "cm_unread": cm_unread,
                                                      "can_team_report": _can_team_report(s, user), "can_emergency": _can_emerg(user),
                                                      "can_security": _can_security(user), "sec_policy": secp, "sec_unread": sec_unread,
                                                      "can_marketing": _can_marketing(user),
                                                      # العلامة المائية لكل الحسابات عدا مدير المنصة (المالك)، ما لم تُعطّل من السياسة
                                                      "wm": _watermark(user) if show_wm else "",
                                                      "voice_on": settings.voice_calls_enabled,
                                                      "outreach_on": settings.auto_outreach_enabled,
                                                      "can_contract_view": _can_doc_view(user, "contract"),
                                                      "can_quote_view": _can_doc_view(user, "quote"),
                                                      "sender_warn": sender_warn,
                                                      "sec_nav": _sec_nav(user),
                                                      "path": request.url.path, **ctx})


def _sec_nav(user) -> dict:
    if user is None:
        return {}
    from .. import sections as SECT
    return SECT.nav_flags(user)


def _can_doc_view(user, kind) -> bool:
    if user is None:
        return False
    from ..docs import can_doc
    return can_doc(user, kind, "view")


def _can_team_report(s, user) -> bool:
    if user is None or s is None:
        return False
    from ..team_report import can_view
    return can_view(s, user)


def _can_emerg(user) -> bool:
    from ..emergency import can_access
    return can_access(user)


def _can_security(user) -> bool:
    if user is None:
        return False
    from .. import security as SEC
    return SEC.can_security_perm(user, "security_center")


def _can_marketing(user) -> bool:
    if user is None:
        return False
    from .. import sections as SECT
    return SECT.allowed(user, "marketing_center")


def _sec_policy_flags(s, user) -> dict:
    """ما يحتاجه المتصفح: تفعيل العلامة المائية/التعتيم/المؤشرات، ومعرفة أن المستخدم ليس المالك."""
    if user is None or s is None:
        return {}
    try:
        from .. import security as SEC
        p = SEC.policy(s)
        return {"watermark": bool(p.get("watermark")), "blur": bool(p.get("blur_on_blur")),
                "hints": bool(p.get("hints")), "owner": user.role == "admin"}
    except Exception:  # noqa: BLE001
        return {}


def _watermark(user) -> str:
    """علامة مائية متكررة: اسم المستخدم ومعرّفه ووقت العرض (بتوقيت الرياض) — صورة SVG خفيفة خلف المحتوى."""
    from html import escape
    from urllib.parse import quote
    t = escape(f"{user.name} · #{user.id} · {fmt(now_utc())}")
    svg = (f"<svg xmlns='http://www.w3.org/2000/svg' width='380' height='190'><text x='16' y='105' "
           f"transform='rotate(-20 190 95)' font-family='Tahoma,Arial' font-size='14' font-weight='700' fill='%23292431' "
           f"fill-opacity='0.13'>{t}</text></svg>")
    return "url(\"data:image/svg+xml;utf8," + quote(svg, safe="/:=' %,.()") + "\")"


def flash(request: Request, msg: str, kind: str = "ok") -> None:
    request.session["flash"] = {"msg": msg, "kind": kind}


def back(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def _safe_referer(request: Request, default: str = "/discover") -> str:
    """مسار داخلي فقط من ترويسة Referer (نمنع أي إعادة توجيه لموقع خارجي)."""
    ref = request.headers.get("referer") or ""
    try:
        from urllib.parse import urlparse
        p = urlparse(ref)
        path = p.path + (("?" + p.query) if p.query else "")
        if path.startswith("/") and not path.startswith("//"):
            return path
    except Exception:
        pass
    return default


def _company_visible(user: User, c: Company) -> bool:
    return user.role != "rep" or c.owner_id == user.id


def _bg(fn, *args, **kwargs) -> None:
    threading.Thread(target=lambda: _safe(fn, *args, **kwargs), daemon=True).start()


def _safe(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception:
        log.exception("background job failed")


# ---------------------------------------------------------------- الدخول

@app.get("/login")
def login_legacy():
    return back("/admin/login")


def _ip(request: Request) -> str:
    from ..leads import hash_ip
    return hash_ip(request.client.host if request.client else None, settings.secret_key)


def _login_page(request: Request, portal: str, s):
    import time as _t
    from ..auth import RESEND_AFTER_SECONDS, mail_ready
    sent = int(request.session.get(f"otp_{portal}_at") or 0)
    wait = max(0, RESEND_AFTER_SECONDS - (int(_t.time()) - sent)) if sent else 0
    from .. import captcha as _cap
    return render(request, "otp_login.html", None, portal=portal, step=request.session.get(f"otp_{portal}"),
                  wait=wait, bootstrap=(portal == "admin" and not mail_ready(s)),
                  captcha_key=settings.recaptcha_site_key if _cap.enabled() else "",
                  last_email=request.session.get(f"login_email_{portal}", ""))


@app.get("/admin/login", response_class=HTMLResponse)
def admin_login_page(request: Request, s=Depends(get_db, scope="function")):
    return _login_page(request, "admin", s)


@app.get("/portal/login", response_class=HTMLResponse)
def staff_login_page(request: Request, s=Depends(get_db, scope="function")):
    return _login_page(request, "staff", s)


def _request_code(request: Request, portal: str, email: str, s, captcha: str = ""):
    from ..auth import OTPError, account_problem, request_code, send_code_email
    from .. import captcha as _cap
    request.session[f"login_email_{portal}"] = (email or "").strip()[:200]  # يبقى البريد مكتوبًا إن فشل التحقق
    err = _cap.check(captcha, _client_ip(request))
    if err:
        flash(request, err, "err")
        return
    problem = account_problem(s, email, portal)
    if problem:
        flash(request, problem, "err")
        return
    try:
        user, code = request_code(s, email, portal, _ip(request))
    except OTPError as e:
        flash(request, str(e), "err")
        return
    if user is not None and not send_code_email(s, user, code, portal):
        log.error("login code email failed for user %s", user.id)
        s.rollback()
        from ..auth import LAST_SEND_FAIL
        flash(request, ("تعذّر إرسال الكود: خادم البريد رفض كلمة سر بريد المنصة (تغيّرت في Zoho). "
                        "مدير المنصة يستطيع الدخول الآن بكلمة المرور من هذه الصفحة، ثم تحديث كلمة سر البريد." if LAST_SEND_FAIL.get("detail") == "auth" else
                        "تعذر إرسال الكود لأن بريد الشركة غير مربوط بالمنصة بعد. تواصل مع الإدارة."), "err")
        return
    import time as _t
    request.session[f"otp_{portal}"] = email.strip().lower()
    request.session[f"otp_{portal}_at"] = int(_t.time())
    flash(request, "أُرسل كود الدخول إلى بريدك من بريد الشركة. صالح لمدة ٥ دقائق ولمرة واحدة.")


def _client_ip(request: Request) -> str | None:
    from ..emergency import client_ip
    return client_ip(request.scope) or None


def _establish_session(request: Request, s, user: User, portal: str, ok_url: str, fail_url: str):
    """ينشئ جلسة مُتتبَّعة عبر محرّك الأمن ويضبط كوكي الجهاز. يعيد (المستخدم أو None، الاستجابة)."""
    from .. import security as SEC
    result, sid, tok, set_cookie = SEC.register_login(s, request, user, portal)
    if result == "ok":
        request.session.clear()
        request.session.update({"uid": user.id, "sv": user.session_version, "portal": portal,
                                "sid": sid, "lang": _remember_lang(request, user)})
        resp = back(ok_url)
        ok_user = user
    else:
        request.session.clear()
        if result == "pending":
            flash(request, "هذا جهاز جديد غير معتمد. أُرسل طلب اعتماد إلى الإدارة — تقدر تدخل بعد الموافقة.", "err")
        else:
            flash(request, "هذا الجهاز محظور من الدخول. تواصل مع الإدارة.", "err")
        resp, ok_user = back(fail_url), None
    if set_cookie:
        resp.set_cookie(SEC.DEVICE_COOKIE, tok, max_age=60 * 60 * 24 * 365, httponly=True, samesite="lax",
                        secure=settings.public_base_url.startswith("https"))
    return ok_user, resp


def _verify_code(request: Request, portal: str, code: str, s):
    from ..auth import OTPError, verify_code
    email = request.session.get(f"otp_{portal}")
    try:
        user = verify_code(s, email or "", code, portal)
    except OTPError as e:
        s.commit()  # حفظ عدّاد المحاولات
        flash(request, str(e), "err")
        return None, back("/admin/login" if portal == "admin" else "/portal/login")
    return _establish_session(request, s, user, portal, "/" if portal == "admin" else "/portal",
                              "/admin/login" if portal == "admin" else "/portal/login")


@app.post("/admin/login/request")
def admin_request_code(request: Request, email: str = Form(...), g_recaptcha_response: str = Form("", alias="g-recaptcha-response"),
                       s=Depends(get_db, scope="function")):
    _request_code(request, "admin", email, s, g_recaptcha_response)
    return back("/admin/login")


@app.post("/portal/login/request")
def staff_request_code(request: Request, email: str = Form(...), g_recaptcha_response: str = Form("", alias="g-recaptcha-response"),
                       s=Depends(get_db, scope="function")):
    _request_code(request, "staff", email, s, g_recaptcha_response)
    return back("/portal/login")


@app.post("/admin/login/verify")
def admin_verify(request: Request, code: str = Form(...), s=Depends(get_db, scope="function")):
    return _verify_code(request, "admin", code, s)[1]


@app.post("/portal/login/verify")
def staff_verify(request: Request, code: str = Form(...), s=Depends(get_db, scope="function")):
    return _verify_code(request, "staff", code, s)[1]


@app.post("/admin/login/restart")
def admin_restart(request: Request):
    request.session.pop("otp_admin", None)
    return back("/admin/login")


@app.post("/portal/login/restart")
def staff_restart(request: Request):
    request.session.pop("otp_staff", None)
    return back("/portal/login")


@app.get("/admin/login/link")
def admin_owner_link(request: Request, t: str = "", s=Depends(get_db, scope="function")):
    """رابط دخول طارئ للمالك: مرة واحدة، صالح 15 دقيقة، يُنشأ من خادم المنصة فقط."""
    from ..auth import audit, use_owner_link
    u = use_owner_link(s, t)
    if not u:
        flash(request, "الرابط غير صالح أو انتهت صلاحيته أو استُخدم من قبل.", "err")
        return back("/admin/login")
    audit(s, u, "login", u, portal="admin", method="owner_link")
    _, resp = _establish_session(request, s, u, "admin", "/", "/admin/login")
    flash(request, "دخلت برابط الطوارئ. حدّث كلمة سر بريد المنصة من «ربط بريد الشركة» حتى تعود أكواد الدخول.")
    return resp


@app.post("/admin/login/password")
def admin_bootstrap_password(request: Request, email: str = Form(...), password: str = Form(...), s=Depends(get_db, scope="function")):
    """دخول تأسيسي بكلمة المرور لحساب ADMIN_EMAIL فقط، ويُعطَّل تلقائيًا بعد ربط بريد الشركة."""
    from ..auth import audit, mail_ready
    if mail_ready(s) or email.strip().lower() != settings.admin_email.lower():
        flash(request, "الدخول بكلمة المرور غير متاح. استخدم رمز البريد.", "err")
        return back("/admin/login")
    u = authenticate(email, password)
    if not u:
        flash(request, "البريد أو كلمة المرور غير صحيحة", "err")
        return back("/admin/login")
    audit(s, u, "login", u, portal="admin", method="bootstrap_password")
    return _establish_session(request, s, u, "admin", "/", "/admin/login")[1]


def _remember_lang(request: Request, user: User) -> str:
    """لغة المستخدم المحفوظة في حسابه تتقدّم؛ وإن لم يختر بعد فاختيار شاشة الدخول يُحفظ له."""
    from ..i18n import LANGS, current_lang
    if user.lang not in LANGS:
        user.lang = current_lang()
    return user.lang


@app.get("/lang")
def switch_lang(request: Request, to: str = "ar", next: str = "/", s=Depends(get_db, scope="function")):
    """«العربية | English»: يحفظ الاختيار (الحساب + الجلسة + المتصفح) ويعيد الصفحة نفسها بفلاترها."""
    from ..i18n import LANGS
    to = to if to in LANGS else "ar"
    if not next.startswith("/") or next.startswith("//"):
        next = "/"
    if request.session.get("uid"):
        request.session["lang"] = to
        u = s.get(User, request.session["uid"])
        if u is not None:
            u.lang = to
    else:
        request.session.pop("lang", None)
    r = back(next)
    r.set_cookie("lang", to, max_age=60 * 60 * 24 * 365, samesite="lax", httponly=True,
                 secure=settings.public_base_url.startswith("https"))
    return r


@app.get("/logout")
def logout(request: Request, s=Depends(get_db, scope="function")):
    portal = request.session.get("portal")
    uid = request.session.get("uid")
    u = s.get(User, uid) if uid else None
    if u is not None:  # الخروج يُسجَّل كالدخول (لتقرير المتابعة)
        from ..auth import audit
        audit(s, u, "logout", u, portal="staff" if portal == "staff" else "admin")
    request.session.clear()
    return back("/portal/login" if portal == "staff" else "/admin/login")


def require_emergency(user: User = Depends(current_user)) -> User:
    if not _can_emerg(user):
        raise HTTPException(403, "لوحة الطوارئ للمالك ومن يمنحه صلاحية الطوارئ فقط")
    return user


@app.get("/emergency", response_class=HTMLResponse)
def emergency_page(request: Request, who: str = "", day_from: str = "", day_to: str = "", etype: str = "",
                   user: User = Depends(require_emergency), s=Depends(get_db, scope="function")):
    from .. import emergency as E
    from ..config import settings as _st
    from ..models import DownloadAttempt
    # محاولات الغرباء على ملفات غير موجودة (بوتات فحص قديمة) تُعرض مجمّعة في «الفحص الآلي» لا هنا
    bot_q = (DownloadAttempt.user_id.is_(None)) & DownloadAttempt.label.like("ملف «%")
    attempts = list(s.scalars(select(DownloadAttempt).where(~bot_q).order_by(DownloadAttempt.id.desc()).limit(100)))
    old_bots = s.scalar(select(func.count(DownloadAttempt.id)).where(bot_q)) or 0
    repeats = {(u, t): n for u, t, n in s.execute(select(DownloadAttempt.user_id, DownloadAttempt.target,
                                                         func.count(DownloadAttempt.id))
                                                  .group_by(DownloadAttempt.user_id, DownloadAttempt.target))}
    unread_ids = [a.id for a in attempts if not a.read]
    def _d(v):
        try:
            return date.fromisoformat(v) if v else None
        except ValueError:
            return None
    svcs = E.services(s)
    page = render(request, "emergency.html", user, s, attempts=attempts, repeats=repeats, unread_ids=set(unread_ids),
                  svcs=svcs, mon=E.monitor(s, svcs), tl=E.timeline(s, who, _d(day_from), _d(day_to), etype), EVENT_TYPES=E.EVENT_TYPES,
                  who=who, day_from=day_from, day_to=day_to, etype=etype, blocked=_st.downloads_blocked,
                  render_key=bool(_st.render_api_key), now=now_utc(), dt=E._dt,
                  scans=E.scan_summary(s), bans=E.bans(s), old_bots=old_bots, mask_ip=E.mask_ip)
    # فتح اللوحة = قراءة التنبيهات (تبقى غير مقروءة حتى تُفتح)
    for n in s.scalars(select(Notification).where(Notification.user_id == user.id, Notification.read.is_(False),
                                                  Notification.title.like("🛡️ حُظر جهاز%"))):
        n.read = True
    for a in s.scalars(select(DownloadAttempt).where(DownloadAttempt.read.is_(False))):
        a.read = True
    for n in s.scalars(select(Notification).where(Notification.user_id == user.id, Notification.read.is_(False),
                                                  Notification.title.like("مُنع تنزيل%"))):
        n.read = True
    return page


@app.post("/emergency/unban")
def emergency_unban(request: Request, ip: str = Form(...), user: User = Depends(require_emergency),
                    s=Depends(get_db, scope="function")):
    from .. import emergency as E
    if E.unban(s, ip):
        flash(request, f"رُفع الحظر عن الجهاز {E.mask_ip(ip)}")
    return back("/emergency#scan")


# ---------------------------------------------------------------- مركز الرقابة والأمن الرقمي

def require_security(user: User = Depends(current_user)) -> User:
    from .. import security as SEC
    if not SEC.can_security_perm(user, "security_center"):
        raise HTTPException(403, "مركز الرقابة والأمن الرقمي لمن يملك الصلاحية الأمنية فقط")
    return user


def _sec_need(user: User, perm: str) -> None:
    from .. import security as SEC
    if not SEC.can_security_perm(user, perm):
        raise HTTPException(403, "لا تملك هذه الصلاحية الأمنية")


@app.get("/security", response_class=HTMLResponse)
def security_page(request: Request, sev: str = "", kind: str = "", who: str = "",
                  user: User = Depends(require_security), s=Depends(get_db, scope="function")):
    from .. import security as SEC
    cs = SEC.can_security_perm
    staff = list(s.scalars(select(User).where(User.role == "rep").order_by(User.active.desc(), User.name)))
    devmap = {u.id: SEC.devices_of(s, u.id) for u in staff}
    page = render(request, "security.html", user, s,
                  counts=SEC.counts(s), online=SEC.active_sessions(s), pending=SEC.pending_devices(s),
                  evs=SEC.events(s, sev, kind, who, limit=250), KIND_AR=SEC.KIND_AR, SEV_AR=SEC.SEV_AR,
                  policy=SEC.policy(s), staff=staff, devmap=devmap, suspended=[u for u in staff if not u.active],
                  sev=sev, kind=kind, who=who,
                  can_approve=cs(user, "approve_devices"), can_suspend=cs(user, "suspend_accounts"),
                  can_policy=cs(user, "manage_security_policy"), can_log=cs(user, "view_security_log"))
    SEC.mark_read(s)
    return page


@app.get("/security/feed.json")
def security_feed(user: User = Depends(require_security), s=Depends(get_db, scope="function")):
    """تحديث لحظي بالاستطلاع: الأرقام، أحدث حدث حرج/مرتفع، وعدد المتصلين — بلا بيانات حساسة."""
    from .. import security as SEC
    c = SEC.counts(s)
    latest = SEC.events(s, limit=8)
    top = next((e for e in latest if e["severity"] in ("high", "critical")), None)
    return {"counts": c, "online": c["online"],
            "alert": ({"id": top["id"], "sev": top["severity"], "text": f"{top['sev_ar']} — {top['kind_ar']}"
                       + (f" ({top['user']})" if top["user"] else ""), "critical": top["severity"] == "critical"}
                      if top else None),
            "recent": [{"id": e["id"], "sev": e["severity"], "kind": e["kind_ar"], "user": e["user"],
                        "at": fmt(e["at"], False)} for e in latest]}


@app.post("/security/device/{did}/{action}")
def security_device_action(did: int, action: str, request: Request,
                           user: User = Depends(require_security), s=Depends(get_db, scope="function")):
    from .. import security as SEC
    _sec_need(user, "approve_devices")
    fn = {"approve": SEC.approve_device, "reject": SEC.reject_device, "block": SEC.block_device}.get(action)
    if fn is None:
        raise HTTPException(404)
    kd = fn(s, did, user)
    if kd is None:
        raise HTTPException(404)
    flash(request, {"approve": "اعتُمد الجهاز — يقدر الموظف يدخل منه.",
                    "reject": "رُفض الجهاز وأُغلقت جلساته.",
                    "block": "حُظر الجهاز وأُغلقت جلساته."}[action])
    return back(request.headers.get("referer") or "/security")


@app.post("/security/session/end")
def security_end_session(request: Request, sid: str = Form(...),
                         user: User = Depends(require_security), s=Depends(get_db, scope="function")):
    from .. import security as SEC
    _sec_need(user, "suspend_accounts")
    flash(request, "أُنهيت جلسة الجهاز فورًا." if SEC.end_session(s, sid, user) else "الجلسة غير نشطة.", )
    return back(request.headers.get("referer") or "/security")


@app.post("/security/user/{uid}/{action}")
def security_user_action(uid: int, action: str, request: Request,
                         user: User = Depends(require_security), s=Depends(get_db, scope="function")):
    from .. import security as SEC
    from ..permissions import is_admin
    target = s.get(User, uid) or _404()
    if is_admin(target) and target.id != user.id and user.role != "admin":
        raise HTTPException(403, "لا يمكن تنفيذ هذا الإجراء على هذا الحساب")
    if action == "logout-all":
        _sec_need(user, "suspend_accounts")
        n = SEC.logout_all(s, target, user)
        flash(request, f"أُنهيت كل جلسات {target.name} ({n}) من كل الأجهزة.")
    elif action == "suspend":
        _sec_need(user, "suspend_accounts")
        if target.id == user.id:
            raise HTTPException(403, "لا يمكنك إيقاف حسابك")
        SEC.suspend(s, target, user)
        flash(request, f"أُوقف حساب {target.name} فورًا وأُلغيت جلساته ورموزه.")
    elif action == "reactivate":
        _sec_need(user, "suspend_accounts")
        SEC.reactivate(s, target, user)
        flash(request, f"أُعيد تفعيل حساب {target.name}.")
    else:
        raise HTTPException(404)
    return back(request.headers.get("referer") or "/security")


@app.post("/security/policy")
async def security_policy(request: Request, user: User = Depends(require_security), s=Depends(get_db, scope="function")):
    from .. import security as SEC
    _sec_need(user, "manage_security_policy")
    form = await request.form()
    patch = {"device_mode": form.get("device_mode") or "moderate",
             "auto_action": form.get("auto_action") or "off",
             "watermark": form.get("watermark") == "on", "blur_on_blur": form.get("blur_on_blur") == "on",
             "hints": form.get("hints") == "on"}
    cur = SEC.set_policy(s, patch, by=user.name)
    SEC.record(s, "policy_change", "medium", user=None, actor_name=user.name,
               detail=f"تحديث السياسة: أجهزة={cur['device_mode']}، إيقاف تلقائي={cur['auto_action']}.", notify=False)
    flash(request, "حُفظت السياسة الأمنية.")
    return back("/security#policy")


@app.post("/security/hint")
async def security_hint(request: Request, s=Depends(get_db, scope="function")):
    """مؤشّر تصوير/نسخ من المتصفح — تسجيل فقط (ردع)، بلا إيقاف تلقائي. يعمل من أي بوابة."""
    from .. import security as SEC
    uid, sid = request.session.get("uid"), request.session.get("sid")
    if not uid:
        return {"ok": False}
    import time as _t
    form = await request.form()
    kind = "screenshot_hint" if (form.get("kind") == "screenshot") else "copy_hint"
    throttle = f"{kind}:{sid}"
    if _t.time() - SEC._SEEN.get(throttle, 0) < 20:  # لا يُسجَّل أكثر من مرة كل 20 ثانية
        return {"ok": True}
    SEC._SEEN[throttle] = _t.time()
    u = s.get(User, uid)
    if u is not None and not (u.role == "admin"):  # المالك مُستثنى من مؤشرات التصوير
        SEC.record(s, kind, "low", user=u, request=request, page=(form.get("page") or "")[:300],
                   detail="مؤشّر من المتصفح (غير مؤكد تقنيًا على الويب).", notify=False)
    return {"ok": True}


@app.post("/security/enrich")
async def security_enrich(request: Request, s=Depends(get_db, scope="function")):
    """إثراء بيانات الجلسة الحالية من المتصفح (المقاس، المنطقة الزمنية) — لا بيانات حساسة."""
    from ..models import LoginSession
    sid = request.session.get("sid")
    if not sid:
        return {"ok": False}
    form = await request.form()
    ls = s.scalar(select(LoginSession).where(LoginSession.sid == sid, LoginSession.status == "active"))
    if ls is not None:
        ls.screen = (form.get("screen") or "")[:40]
        ls.tz = (form.get("tz") or "")[:60]
    return {"ok": True}


# ---------------------------------------------------------------- مركز التسويق الذكي (AI Marketing Center)

def require_marketing(user: User = Depends(current_user)) -> User:
    from .. import sections as SECT
    if not SECT.allowed(user, "marketing_center"):
        raise HTTPException(403, "مركز التسويق الذكي لمن يملك صلاحية التسويق فقط")
    return user


@app.get("/marketing", response_class=HTMLResponse)
def marketing_page(request: Request, seg: str = "", page: int = 1,
                   user: User = Depends(require_marketing), s=Depends(get_db, scope="function")):
    from .. import campaigns as CM
    from .. import marketing as MK
    from ..permissions import can as _can
    rows, total = MK.intelligence(s, seg, page=max(1, page), per=50)
    pages = max(1, (total + 49) // 50)
    return render(request, "marketing.html", user, s, ov=MK.overview(s), segcounts=MK.segment_counts(s),
                  SEGMENTS=MK.SEGMENTS, SEGMENT_ORDER=MK.SEGMENT_ORDER, rows=rows, total=total,
                  seg=seg, page=max(1, page), pages=pages, settings=MK.settings(s),
                  campaigns=CM.list_campaigns(s, 30), campaign_counts=lambda c: CM.counts(s, c),
                  with_email_total=CM.with_email_total(s),
                  can_manage=_can(user, "manage_marketing_campaigns"),
                  can_settings=_can(user, "manage_marketing_settings"))


@app.post("/marketing/settings")
async def marketing_settings(request: Request, user: User = Depends(require_marketing), s=Depends(get_db, scope="function")):
    from .. import marketing as MK
    from ..permissions import can as _can
    if not _can(user, "manage_marketing_settings"):
        raise HTTPException(403, "لا تملك صلاحية إعدادات التسويق")
    form = await request.form()
    def _num(k, default, cast):
        try:
            return cast(form.get(k))
        except (TypeError, ValueError):
            return default
    cur = MK.settings(s)
    patch = {"master_on": form.get("master_on") == "on",
             "require_explicit_consent": form.get("require_explicit_consent") == "on",
             "ai_daily_cap_usd": max(0.0, _num("ai_daily_cap_usd", cur["ai_daily_cap_usd"], float)),
             "email_daily_cap": max(0, _num("email_daily_cap", cur["email_daily_cap"], int)),
             "holdout_pct": min(50, max(0, _num("holdout_pct", cur["holdout_pct"], int)))}
    MK.set_settings(s, patch, by=user.name)
    from ..auth import audit
    audit(s, user, "marketing_settings", user, master_on=patch["master_on"], email_cap=patch["email_daily_cap"],
          ai_cap=patch["ai_daily_cap_usd"])
    flash(request, "حُفظت إعدادات مركز التسويق.")
    return back("/marketing#settings")


@app.get("/marketing/supervisor", response_class=HTMLResponse)
def marketing_supervisor(request: Request, user: User = Depends(require_marketing), s=Depends(get_db, scope="function")):
    from .. import autopilot as AP
    from ..permissions import can as _can
    camp = AP.todays_auto_campaign(s)
    return render(request, "supervisor.html", user, s, m=AP.metrics(s), ap=AP.settings(s),
                  tmpl=AP.offer_template(s), tmpl_ready=AP.template_ready(s),
                  auto_camp=camp, eligible=AP.eligible_count(s),
                  can_settings=_can(user, "manage_marketing_settings"),
                  can_launch=_can(user, "launch_marketing_sends"))


@app.get("/marketing/supervisor/feed.json")
def marketing_supervisor_feed(user: User = Depends(require_marketing), s=Depends(get_db, scope="function")):
    from .. import autopilot as AP
    return {"m": AP.metrics(s), "auto_mode": bool(AP.settings(s).get("auto_mode"))}


@app.get("/marketing/supervisor/breakdown", response_class=HTMLResponse)
def marketing_supervisor_breakdown(request: Request, bucket: str = "marketable",
                                   user: User = Depends(require_marketing), s=Depends(get_db, scope="function")):
    from .. import autopilot as AP
    data = AP.breakdown(s, bucket)
    return render(request, "supervisor_breakdown.html", user, s, **data)


@app.post("/marketing/supervisor/settings")
async def marketing_supervisor_settings(request: Request, user: User = Depends(require_marketing),
                                        s=Depends(get_db, scope="function")):
    _mk_need(user, "manage_marketing_settings")
    from .. import autopilot as AP
    form = await request.form()
    try:
        target = max(0, int(form.get("daily_target") or 0))
    except (TypeError, ValueError):
        target = 0
    AP.set_settings(s, {"auto_mode": form.get("auto_mode") == "on", "daily_target": target,
                        "grant_published_basis": form.get("grant_published_basis") == "on"}, by=user.name)
    from ..auth import audit
    audit(s, user, "autopilot_settings", user, auto_mode=form.get("auto_mode") == "on", daily_target=target)
    flash(request, "حُفظت إعدادات الوكيل المشرف.")
    return back("/marketing/supervisor")


@app.post("/marketing/engine/stop")
async def marketing_engine_stop(request: Request, user: User = Depends(require_marketing),
                                s=Depends(get_db, scope="function")):
    _mk_need(user, "manage_marketing_settings")
    from .. import autopilot as AP
    AP.stop_engine(s, by=user.name)
    from ..auth import audit
    audit(s, user, "autopilot_stop", user)
    flash(request, "أُوقف المحرك: التشغيل الذاتي والمحرّك الرئيسي مُطفآن والحملات الجارية مُوقَفة مؤقتًا.", "warn")
    return back("/marketing/supervisor")


@app.post("/marketing/supervisor/template")
async def marketing_supervisor_template(request: Request, user: User = Depends(require_marketing),
                                        s=Depends(get_db, scope="function")):
    _mk_need(user, "manage_marketing_settings")
    from .. import autopilot as AP
    from ..models import Attachment
    form = await request.form()
    subject = (form.get("subject") or "").strip()
    body = form.get("body") or ""
    cur = AP.offer_template(s)
    image_id = cur["image_attachment_id"]
    up = form.get("image")
    if up is not None and getattr(up, "filename", ""):
        data = await up.read()
        if len(data) > 3 * 1024 * 1024:
            flash(request, "حجم الصورة يتجاوز ٣ ميجابايت.", "warn")
            return back("/marketing/supervisor")
        name = (up.filename or "offer")[:200]
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        mime = up.content_type or {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
                                   "gif": "image/gif", "webp": "image/webp"}.get(ext, "application/octet-stream")
        att = Attachment(title=name, filename=name, data=data, size_bytes=len(data),
                         sha256=hashlib.sha256(data).hexdigest(), mime_type=mime)
        s.add(att)
        s.flush()
        image_id = att.id
    if form.get("clear_image") == "on":
        image_id = 0
    AP.set_offer_template(s, subject, body, image_id, by=user.name)
    from ..auth import audit
    audit(s, user, "autopilot_template", user)
    flash(request, "حُفظ قالب العرض الذاتي.")
    return back("/marketing/supervisor")


def _mk_need(user: User, perm: str) -> None:
    from ..permissions import can as _can
    if not _can(user, perm):
        raise HTTPException(403, "لا تملك هذه الصلاحية في مركز التسويق")


def _mk_filters(q: str, activity: str, city: str, seg: str, no_prior: str) -> dict:
    return {"q": q.strip(), "activity": activity.strip(), "city": city.strip(), "seg": seg.strip(),
            "no_prior_offer": no_prior in ("on", "1", "true")}


@app.get("/marketing/companies", response_class=HTMLResponse)
def marketing_companies(request: Request, q: str = "", activity: str = "", city: str = "", seg: str = "",
                        no_prior: str = "", page: int = 1, draft: str = "", user: User = Depends(require_marketing),
                        s=Depends(get_db, scope="function")):
    from .. import campaigns as CM
    from ..models import MarketingCampaign
    f = _mk_filters(q, activity, city, seg, no_prior)
    rows, total, stat = CM.browse(s, q=f["q"], activity=f["activity"], city=f["city"], seg=f["seg"],
                                  no_prior_offer=f["no_prior_offer"], page=max(1, page), per=50)
    pages = max(1, (total + 49) // 50)
    draft_camp = None
    if draft and str(draft).isdigit():
        dc = s.get(MarketingCampaign, int(draft))
        if dc is not None and dc.status == "draft":
            draft_camp = dc
    from ..permissions import can as _can
    return render(request, "marketing_companies.html", user, s, rows=rows, total=total, stat=stat,
                  with_email_total=CM.with_email_total(s), SEGMENTS=MK_SEGMENTS(), seg=seg, q=q,
                  activity=activity, city=city, no_prior=("on" if f["no_prior_offer"] else ""),
                  page=max(1, page), pages=pages, max_recipients=CM.MAX_RECIPIENTS, draft_camp=draft_camp,
                  can_manage=_can(user, "manage_marketing_campaigns"))


def MK_SEGMENTS():
    from .. import marketing as MK
    return MK.SEGMENTS


@app.get("/marketing/sent", response_class=HTMLResponse)
def marketing_sent(request: Request, q: str = "", campaign: int = 0, page: int = 1,
                   user: User = Depends(require_marketing), s=Depends(get_db, scope="function")):
    """تقرير «من أرسلنا لهم»: أسماء الشركات والإيميلات التي أُرسلت لها الحملات فعلًا."""
    from .. import campaigns as CM
    rows, total = CM.sent_log(s, campaign_id=campaign, q=q, page=max(1, page), per=50)
    pages = max(1, (total + 49) // 50)
    return render(request, "marketing_sent.html", user, s, rows=rows, total=total, q=q,
                  campaign=campaign, page=max(1, page), pages=pages, campaigns=CM.list_campaigns(s, 100))


@app.get("/marketing/sent.xlsx")
def marketing_sent_xlsx(request: Request, q: str = "", campaign: int = 0,
                        user: User = Depends(require_marketing), s=Depends(get_db, scope="function")):
    from .. import campaigns as CM
    from ..timeutil import fmt as _fmt
    from ..xlsx import response, workbook
    data = CM.sent_log_all(s, campaign_id=campaign, q=q)
    headers = ["الشركة", "البريد الإلكتروني", "الحالة", "تاريخ الإرسال", "الحملة"]
    st_ar = {"sent": "أُرسلت", "delivered": "سُلّمت"}
    rows = [[r["company"], r["email"], st_ar.get(r["status"], r["status"]),
             _fmt(r["sent_at"]) if r["sent_at"] else "", r["campaign"]] for r in data]
    return response(workbook([("من أرسلنا لهم", headers, rows)]), "marketing-sent.xlsx")


@app.get("/marketing/engagement", response_class=HTMLResponse)
def marketing_engagement(request: Request, campaign: int = 0, kind: str = "opened", page: int = 1,
                         user: User = Depends(require_marketing), s=Depends(get_db, scope="function")):
    """لوحة التفاعل: تسليم/فتح/نقر/ارتداد/شكوى لكل حملة (من أحداث Resend)، وقائمة المتفاعلين."""
    from .. import campaigns as CM
    cid = campaign or None
    overall = CM.engagement(s, cid)
    per_campaign = []
    for c in CM.list_campaigns(s, 100):
        e = CM.engagement(s, c.id)
        if e["sent"]:
            per_campaign.append({"id": c.id, "name": c.name, **e})
    kind = kind if kind in ("opened", "clicked", "bounced", "complained") else "opened"
    rows, total = CM.engaged_recipients(s, cid, kind=kind, page=max(1, page), per=50)
    pages = max(1, (total + 49) // 50)
    return render(request, "marketing_engagement.html", user, s, overall=overall,
                  per_campaign=per_campaign, rows=rows, total=total, kind=kind,
                  campaign=campaign, page=max(1, page), pages=pages,
                  campaigns=CM.list_campaigns(s, 100))


@app.post("/marketing/campaign/draft")
async def marketing_campaign_draft(request: Request, user: User = Depends(require_marketing),
                                   s=Depends(get_db, scope="function")):
    """تجهيز إيميل وتجربته قبل اختيار أي شركة: ينشئ مسودّة فارغة ويذهب إلى محرّرها."""
    _mk_need(user, "manage_marketing_campaigns")
    from .. import campaigns as CM
    form = await request.form()
    name = (form.get("name") or "عرض بريدي (مسودة)").strip()
    camp = CM.create_campaign(s, user, name, [])
    return back(f"/marketing/campaign/{camp.id}")


@app.post("/marketing/campaign/new")
async def marketing_campaign_new(request: Request, user: User = Depends(require_marketing),
                                 s=Depends(get_db, scope="function")):
    _mk_need(user, "manage_marketing_campaigns")
    from .. import campaigns as CM
    from ..models import MarketingCampaign
    form = await request.form()
    name = (form.get("name") or "حملة بريدية").strip()
    select_all = form.get("select_all") in ("on", "1", "true")
    picks = [int(x) for x in form.getlist("pick") if str(x).isdigit()]
    f = _mk_filters(form.get("q", ""), form.get("activity", ""), form.get("city", ""),
                    form.get("seg", ""), form.get("no_prior", ""))
    ids = CM.resolve_ids(s, ids=picks, select_all=select_all, filters=f, limit=CM.MAX_RECIPIENTS)
    if not ids:
        flash(request, "لم تُحدَّد أي شركة مؤهّلة.", "warn")
        return back("/marketing/companies" + (f"?draft={form.get('draft')}" if form.get("draft") else ""))
    # إضافة المحدّدين إلى مسودّة قائمة (نفس العرض/الصورة) أو إنشاء حملة جديدة
    draft_id = form.get("draft")
    if draft_id and str(draft_id).isdigit():
        camp = s.get(MarketingCampaign, int(draft_id))
        if camp is not None and camp.status == "draft":
            n = CM.attach_recipients(s, camp, ids)
            from ..auth import audit
            audit(s, user, "marketing_campaign_attach", user, campaign=camp.id, added=n, total=camp.total)
            flash(request, f"أُضيفت {n} شركة إلى المسودّة.")
            return back(f"/marketing/campaign/{camp.id}")
    camp = CM.create_campaign(s, user, name, ids)
    from ..auth import audit
    audit(s, user, "marketing_campaign_new", user, campaign=camp.id, selected=len(ids), eligible=camp.total)
    return back(f"/marketing/campaign/{camp.id}")


@app.get("/marketing/campaign/{cid}", response_class=HTMLResponse)
def marketing_campaign_page(cid: int, request: Request, rpage: int = 1, rstatus: str = "",
                            user: User = Depends(require_marketing), s=Depends(get_db, scope="function")):
    from .. import campaigns as CM
    from ..models import MarketingCampaign
    camp = s.get(MarketingCampaign, cid) or _404()
    from ..permissions import can as _can
    recs, rtotal = CM.recipients(s, cid, status=rstatus, page=max(1, rpage), per=100)
    rpages = max(1, (rtotal + 99) // 100)
    return render(request, "campaign_compose.html", user, s, camp=camp, counts=CM.counts(s, cid),
                  summary=camp.build_summary or {}, recs=recs, rtotal=rtotal, rstatus=rstatus,
                  rpage=max(1, rpage), rpages=rpages, blockers=CM.launch_blockers(s, camp),
                  can_manage=_can(user, "manage_marketing_campaigns"),
                  can_launch=_can(user, "launch_marketing_sends"), my_email=user.email)


@app.post("/marketing/campaign/{cid}/edit")
async def marketing_campaign_edit(cid: int, request: Request, user: User = Depends(require_marketing),
                                  s=Depends(get_db, scope="function")):
    _mk_need(user, "manage_marketing_campaigns")
    from .. import campaigns as CM
    from ..models import Attachment, MarketingCampaign
    camp = s.get(MarketingCampaign, cid) or _404()
    if camp.status in ("sending", "done", "canceled"):
        flash(request, "لا يمكن تعديل حملة بعد إطلاقها.", "warn")
        return back(f"/marketing/campaign/{cid}")
    form = await request.form()
    camp.name = (form.get("name") or camp.name).strip()[:200]
    camp.subject = (form.get("subject") or "").strip()[:300]
    camp.body = form.get("body") or ""
    camp.mark_as_offer = form.get("mark_as_offer") == "on"
    camp.image_mode = form.get("image_mode") if form.get("image_mode") in ("none", "inline", "attach") else "none"
    up = form.get("image")
    if up is not None and getattr(up, "filename", ""):
        data = await up.read()
        if len(data) > 3 * 1024 * 1024:
            flash(request, "حجم الصورة يتجاوز ٣ ميجابايت.", "warn")
            return back(f"/marketing/campaign/{cid}")
        name = (up.filename or "image")[:200]
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        mime = up.content_type or {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
                                   "gif": "image/gif", "webp": "image/webp"}.get(ext, "application/octet-stream")
        att = Attachment(title=name, filename=name, data=data, size_bytes=len(data),
                         sha256=hashlib.sha256(data).hexdigest(), mime_type=mime)
        s.add(att)
        s.flush()
        camp.image_attachment_id = att.id
        if camp.image_mode == "none":
            camp.image_mode = "inline"
    flash(request, "حُفظت الحملة.")
    return back(f"/marketing/campaign/{cid}")


@app.post("/marketing/campaign/{cid}/test")
async def marketing_campaign_test(cid: int, request: Request, user: User = Depends(require_marketing),
                                  s=Depends(get_db, scope="function")):
    _mk_need(user, "manage_marketing_campaigns")
    from .. import campaigns as CM
    from ..models import MarketingCampaign
    camp = s.get(MarketingCampaign, cid) or _404()
    form = await request.form()
    to = (form.get("to") or user.email).strip()
    ok, msg = CM.test_send(s, camp, to)
    flash(request, msg, "ok" if ok else "warn")
    return back(f"/marketing/campaign/{cid}")


@app.post("/marketing/campaign/{cid}/launch")
async def marketing_campaign_launch(cid: int, request: Request, user: User = Depends(require_marketing),
                                    s=Depends(get_db, scope="function")):
    _mk_need(user, "launch_marketing_sends")
    from .. import campaigns as CM
    from ..models import MarketingCampaign
    camp = s.get(MarketingCampaign, cid) or _404()
    ok, msg = CM.launch(s, camp, user)
    if ok:
        from ..auth import audit
        audit(s, user, "marketing_campaign_launch", user, campaign=camp.id, total=camp.total)
    flash(request, msg, "ok" if ok else "warn")
    return back(f"/marketing/campaign/{cid}")


@app.post("/marketing/campaign/{cid}/pause")
async def marketing_campaign_pause(cid: int, request: Request, user: User = Depends(require_marketing),
                                   s=Depends(get_db, scope="function")):
    _mk_need(user, "launch_marketing_sends")
    from .. import campaigns as CM
    from ..models import MarketingCampaign
    camp = s.get(MarketingCampaign, cid) or _404()
    if camp.status == "sending":
        CM.set_status(s, camp, "paused")
        flash(request, "أُوقفت الحملة مؤقتًا.")
    elif camp.status == "paused":
        ok, msg = CM.launch(s, camp, user)
        flash(request, msg, "ok" if ok else "warn")
    return back(f"/marketing/campaign/{cid}")


@app.get("/marketing/campaign/{cid}/preview", response_class=HTMLResponse)
def marketing_campaign_preview(cid: int, vip: int = 0, user: User = Depends(require_marketing),
                               s=Depends(get_db, scope="function")):
    from .. import campaigns as CM
    from ..models import MailAccount, MarketingCampaign, MarketingSend
    camp = s.get(MarketingCampaign, cid) or _404()
    acct = (s.get(MailAccount, camp.mail_account_id) if camp.mail_account_id else None)
    from ..outreach import active_account
    acct = acct or active_account(s) or MailAccount(sender_address="sales@sayaraup.test", sender_name="سيارة آب")
    fake = MarketingSend(campaign_id=camp.id, company_id=0, company_name="شركة العميل", email="preview@example.com")
    _subject, _text, html_body = CM.render_message(camp, fake, acct, vip=bool(vip))
    return HTMLResponse(html_body)


@app.get("/marketing/campaign/{cid}/feed.json")
def marketing_campaign_feed(cid: int, user: User = Depends(require_marketing), s=Depends(get_db, scope="function")):
    from .. import campaigns as CM
    from ..models import MarketingCampaign
    camp = s.get(MarketingCampaign, cid) or _404()
    return {"status": camp.status, "counts": CM.counts(s, cid)}


# ---------------------------------------------------------------- حملة بريدية من ملف Excel

@app.get("/marketing/excel", response_class=HTMLResponse)
def marketing_excel(cid: int = 0, request: Request = None, user: User = Depends(require_marketing),
                    s=Depends(get_db, scope="function")):
    """صفحة الحملة من ملف Excel: نموذج الرفع والكتابة، أو (مع cid) مراجعة الصفوف والمعاينة والإطلاق."""
    from .. import campaigns as CM
    from .. import excel_campaign as XL
    from ..models import MarketingCampaign
    from ..permissions import can as _can
    camp = s.get(MarketingCampaign, int(cid)) if cid else None
    if cid and camp is None:
        _404()
    rows = (camp.build_summary or {}).get("excel_rows", []) if camp else []
    return render(request, "marketing_excel.html", user, s, camp=camp, rows=rows,
                  summary=(camp.build_summary or {}) if camp else {},
                  counts=CM.counts(s, camp.id) if camp else {},
                  token=XL.COMPANY_TOKEN, blockers=CM.launch_blockers(s, camp) if camp else [],
                  recs=(CM.recipients(s, camp.id, per=1000)[0] if camp else []),
                  can_manage=_can(user, "manage_marketing_campaigns"),
                  can_launch=_can(user, "launch_marketing_sends"), my_email=user.email)


@app.get("/marketing/excel/template")
def marketing_excel_template(user: User = Depends(require_marketing), s=Depends(get_db, scope="function")):
    from .. import excel_campaign as XL
    from ..xlsx import response
    return response(XL.template_bytes(), "excel-campaign-template.xlsx")


@app.post("/marketing/excel/upload")
async def marketing_excel_upload(request: Request, file: UploadFile = File(...), user: User = Depends(require_marketing),
                                 s=Depends(get_db, scope="function")):
    _mk_need(user, "manage_marketing_campaigns")
    from .. import excel_campaign as XL
    from ..auth import audit
    form = await request.form()
    name = (form.get("name") or "حملة بريدية من ملف Excel").strip()
    subject = (form.get("subject") or "").strip()
    body = form.get("body") or ""
    mark = form.get("mark_as_offer") == "on"
    data = await file.read()
    if len(data) > 10 * 1024 * 1024:
        flash(request, "الملف أكبر من ١٠ ميجابايت.", "err")
        return back("/marketing/excel")
    try:
        raw = XL.parse_rows(data)
    except XL.UploadError as e:
        flash(request, str(e), "err")
        return back("/marketing/excel")
    rev = XL.review(s, raw)
    camp = XL.build_campaign(s, user, name, subject, body, rev, mark_as_offer=mark)
    audit(s, user, "marketing_excel_upload", user, campaign=camp.id, rows=rev["total"], eligible=rev["eligible"])
    flash(request, f"قُرئ الملف: {rev['total']} صفًا، منها {rev['eligible']} مؤهّلة للإرسال.")
    return back(f"/marketing/excel?cid={camp.id}")


@app.get("/marketing/excel/{cid}/preview/{send_id}", response_class=HTMLResponse)
def marketing_excel_preview(cid: int, send_id: int, user: User = Depends(require_marketing),
                            s=Depends(get_db, scope="function")):
    """معاينة رسالة صف بعينه باسمه الحقيقي؛ تنبّه إذا احتاج الصف تصحيحًا (اسم فارغ/رمز باقٍ)."""
    from .. import campaigns as CM
    from .. import excel_campaign as XL
    from ..models import MailAccount, MarketingCampaign, MarketingSend
    camp = s.get(MarketingCampaign, cid) or _404()
    send = s.get(MarketingSend, send_id)
    if send is None or send.campaign_id != camp.id:
        _404()
    acct = (s.get(MailAccount, camp.mail_account_id) if camp.mail_account_id else None)
    from ..outreach import active_account
    acct = acct or active_account(s) or MailAccount(sender_address="sales@sayaraup.test", sender_name="سيارة آب")
    _subject, _text, html_body = CM.render_message(camp, send, acct)
    if XL.row_needs_correction(send.company_name, camp.subject, camp.body):
        warn = ("<div style='background:#fde8e8;color:#9b1c1c;padding:10px;border-radius:8px;"
                "font-family:Tahoma,Arial;direction:rtl'>⚠ هذا الصف يحتاج تصحيحًا قبل الإرسال "
                "(اسم الشركة فارغ أو بقي رمز {اسم_الشركة}).</div>")
        html_body = warn + html_body
    return HTMLResponse(html_body)


# ---- عام (بلا تسجيل دخول): إلغاء الاشتراك + صورة الحملة في البريد ----

def _unsub_html(body_inner: str) -> str:
    return ("<!doctype html><html lang='ar' dir='rtl'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'><title>إلغاء الاشتراك</title>"
            "<style>body{font-family:Tahoma,Arial,sans-serif;background:#f6f7f9;color:#1f2937;text-align:center;padding:60px 20px}"
            ".card{max-width:440px;margin:0 auto;background:#fff;border-radius:14px;padding:32px;box-shadow:0 2px 14px rgba(0,0,0,.06)}"
            "h1{font-size:20px;margin:0 0 10px}p{line-height:1.8;color:#374151}"
            "button{margin-top:16px;background:#66489D;color:#fff;border:0;border-radius:10px;"
            "padding:12px 22px;font-size:15px;font-weight:700;cursor:pointer}</style></head>"
            f"<body><div class='card'><h1>سيارة آب</h1>{body_inner}</div></body></html>")


@app.get("/u/{token}", response_class=HTMLResponse)
def public_unsubscribe_page(token: str, request: Request, s=Depends(get_db, scope="function")):
    """صفحة تأكيد إلغاء الاشتراك فقط — لا تنفّذ الإلغاء على GET حتى لا تُلغيه روبوتات فحص
    الروابط في خوادم البريد (التي تفتح كل الروابط آليًا عند التسليم). الإلغاء يتم على POST."""
    from .. import campaigns as CM
    parsed = CM.verify_unsub(token)
    if not parsed:
        return HTMLResponse(_unsub_html("<p>تعذّر التحقق من الرابط.</p>"))
    inner = ("<p>هل تريد إلغاء اشتراكك في الرسائل التسويقية من سيارة آب؟</p>"
             f"<form method='post' action='/u/{token}'><button type='submit'>تأكيد إلغاء الاشتراك</button></form>")
    return HTMLResponse(_unsub_html(inner))


@app.post("/u/{token}", response_class=HTMLResponse)
async def public_unsubscribe_confirm(token: str, request: Request, s=Depends(get_db, scope="function")):
    """تنفيذ إلغاء الاشتراك فعليًا. يقبل ضغط زر التأكيد، وكذلك الإلغاء بنقرة واحدة من
    Gmail/Outlook (RFC 8058: POST بجسم List-Unsubscribe=One-Click). الروبوتات تفتح الروابط
    بـ GET فقط ولا ترسل هذا الطلب، فلا تُلغي الاشتراك بالخطأ."""
    from .. import campaigns as CM
    from ..inbox import apply_opt_out
    parsed = CM.verify_unsub(token)
    if not parsed:
        return HTMLResponse(_unsub_html("<p>تعذّر التحقق من الرابط.</p>"))
    _cid, company_id, email = parsed
    c = s.get(Company, company_id)
    if c is not None:
        apply_opt_out(s, c, source="unsubscribe_link", detail=f"إلغاء اشتراك عبر الرابط ({email})", channel="email")
    return HTMLResponse(_unsub_html("<p>تم إلغاء اشتراكك في الرسائل التسويقية. لن تصلك رسائل تسويقية بعد الآن.</p>"))


@app.get("/campaign-image/{aid}")
def campaign_image(aid: int, s=Depends(get_db, scope="function")):
    from ..models import Attachment, MarketingCampaign
    from .. import autopilot as AP
    used = s.scalar(select(MarketingCampaign.id).where(MarketingCampaign.image_attachment_id == aid))
    if not used and AP.offer_template(s).get("image_attachment_id") != aid:
        raise HTTPException(404)
    att = s.get(Attachment, aid) or _404()
    return Response(att.read_bytes(), media_type=att.mime_type or "application/octet-stream",
                    headers={"Cache-Control": "public, max-age=86400"})


def _public_page(title: str, inner: str) -> HTMLResponse:
    return HTMLResponse(
        "<!doctype html><html lang='ar' dir='rtl'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{title}</title>"
        "<style>body{font-family:Tahoma,Arial,sans-serif;background:#f6f7f9;color:#1f2937;padding:48px 16px}"
        ".card{max-width:480px;margin:0 auto;background:#fff;border-radius:14px;padding:30px;box-shadow:0 2px 14px rgba(0,0,0,.06)}"
        "h1{font-size:20px;margin:0 0 8px}p{line-height:1.8;color:#374151}"
        "label{display:block;margin:12px 0 4px;font-size:14px;font-weight:600}"
        "input{width:100%;box-sizing:border-box;padding:10px 12px;border:1px solid #d1d5db;border-radius:9px;font-size:15px}"
        "button{margin-top:18px;width:100%;padding:12px;border:0;border-radius:9px;background:#0ea5e9;color:#fff;font-size:16px;font-weight:700;cursor:pointer}"
        ".muted{font-size:12px;color:#6b7280;margin-top:14px}</style></head>"
        f"<body><div class='card'><h1>سيارة آب</h1>{inner}</div></body></html>")


@app.get("/subscribe", response_class=HTMLResponse)
def public_subscribe_form(request: Request):
    inner = (
        "<p>اشترك لتصلك عروض وخدمات سيارة آب لقطاع الأعمال. يمكنك إلغاء الاشتراك في أي وقت.</p>"
        "<form method='post' action='/subscribe'>"
        "<label>البريد الإلكتروني للعمل *</label><input name='email' type='email' required placeholder='name@company.com'>"
        "<label>اسم المنشأة</label><input name='company_name' placeholder='اسم شركتك'>"
        "<label>النشاط</label><input name='activity' placeholder='مثال: تأجير سيارات'>"
        "<label>المدينة</label><input name='city' placeholder='مثال: الرياض'>"
        "<button type='submit'>اشتراك</button>"
        "<p class='muted'>بالاشتراك فأنت توافق على تلقّي رسائل تسويقية من سيارة آب على هذا البريد.</p>"
        "</form>")
    return _public_page("الاشتراك في عروض سيارة آب", inner)


@app.post("/subscribe", response_class=HTMLResponse)
async def public_subscribe(request: Request, s=Depends(get_db, scope="function")):
    from .. import autopilot as AP
    form = await request.form()
    ok, msg = AP.subscribe(s, str(form.get("email") or ""), str(form.get("company_name") or ""),
                           str(form.get("activity") or ""), str(form.get("city") or ""),
                           source_url=str(request.url))
    if not ok:
        inner = (f"<p style='color:#b91c1c'>{msg}</p>"
                 "<p><a href='/subscribe'>العودة للنموذج</a></p>")
        return _public_page("الاشتراك في عروض سيارة آب", inner)
    return _public_page("تم الاشتراك", f"<p>{msg}</p>")


@app.get("/healthz")
def healthz():
    return {"ok": True}


# ---------------------------------------------------------------- الرئيسية

@app.get("/", response_class=HTMLResponse)
def home(request: Request, period: str = "7d", lb: str = "day", user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    from urllib.parse import parse_qsl
    from ..health import search_status
    from ..reports import (PERIODS, card_links, daily_target, period_bounds, recent_customers,
                           sales_performance)
    if user.role not in ("admin", "manager"):
        return back("/portal")
    links = card_links()

    def count(link):  # الرقم = عدد القائمة نفسها التي تفتحها البطاقة
        if link == "/followups":
            return len(needs_followup_today(s, user))
        p = dict(parse_qsl(link.split("?", 1)[1]))
        qq = _companies_query(user, p.get("status", "complete"), "", "", "", "", "", "", p.get("kind", ""),
                              p.get("owner", ""), "", p.get("found", ""))
        return s.scalar(select(func.count()).select_from(qq.subquery())) or 0
    cards = {k: count(v) for k, v in links.items()}
    period = period if period in PERIODS else "7d"
    t0, t1 = period_bounds("today")
    p0, p1 = period_bounds(period)
    perf_today = sales_performance(s, user, t0, t1)
    perf = sales_performance(s, user, p0, p1)
    from ..models import AdminList, AdminListContact
    lists_ = list(s.execute(select(AdminList.id, AdminList.rows)))
    adm = {"lists": len(lists_), "rows": sum(len(r or []) for _, r in lists_),
           "done": s.scalar(select(func.count(AdminListContact.id))) or 0,
           "replied": s.scalar(select(func.count(AdminListContact.id)).where(AdminListContact.status == "replied")) or 0,
           "first": lists_[-1][0] if lists_ else None}
    adm["none"] = max(adm["rows"] - adm["done"], 0)
    from ..goal import achieved as _ach, shortfall_reason as _why
    goal_n = _ach(s)
    return render(request, "dashboard.html", user, s, adm=adm, cards=cards, links=links, target=daily_target(s),
                  goal_n=goal_n, goal_why=_why(s) if goal_n < daily_target(s) else "",
                  today=riyadh_today(), recent=recent_customers(s, user), follow=needs_followup_today(s, user)[:8],
                  health=search_status(s), perf=perf, perf_today=perf_today, period=period, PERIODS=PERIODS,
                  lb=_lb_board(s, user, lb), auto_assign_on=__import__("mandoob.assignment", fromlist=["x"]).auto_enabled(s),
                  welcome=_welcome(request, user, s))


@app.post("/assign/auto")
def assign_auto_toggle(request: Request, enabled: str = Form(""), user: User = Depends(current_user),
                       s=Depends(get_db, scope="function")):
    from ..assignment import set_auto
    if user.role != "admin":
        raise HTTPException(403)
    set_auto(s, enabled == "1", user.name)
    flash(request, "تم تفعيل الإسناد التلقائي" if enabled == "1" else
          "أُوقف الإسناد التلقائي — المنشآت الجديدة تبقى «جاهزة للإسناد» لتوزيعها يدويًا")
    return back("/")


@app.post("/leaderboard/bravo")
def leaderboard_bravo(request: Request, uid: int = Form(...), lb: str = Form("day"), user: User = Depends(current_user),
                      s=Depends(get_db, scope="function")):
    from ..leaderboard import send_bravo
    from ..team_report import can_view
    if not can_view(s, user):
        raise HTTPException(403)
    if send_bravo(s, user, uid):
        flash(request, "👏 وصلت «برافو» للموظف — تظهر له في بطاقته وإشعاراته")
    return back(f"/?lb={lb if lb in ('day', 'week', 'month') else 'day'}#lb")


def _lb_board(s, user, key):
    from ..leaderboard import board
    from ..team_report import can_view
    return board(s, user, key) if can_view(s, user) else None


# ---------------------------------------------------------------- العقود وعروض الأسعار

def doc_user(request: Request, s=Depends(get_db, scope="function")) -> User:
    """العقود/العروض متاحة من بوابتي الإدارة والموظفين حسب الصلاحيات."""
    user = _session_user(request, s, "admin") or _session_user(request, s, "staff")
    if user is None:
        raise LoginRequired("/portal/login" if request.session.get("portal") == "staff" else "/admin/login")
    return user


def _need(user, kind, action):
    from ..docs import KINDS, can_doc
    if not can_doc(user, kind, action):
        raise HTTPException(403, f"لا تملك صلاحية «{action}» على {KINDS.get(kind, kind)}")


def _doc_log(s, doc, user, action, detail=""):
    from ..models import DocLog
    s.add(DocLog(doc_id=doc.id, action=action, user_id=user.id, user_name=user.name, detail=detail[:300]))


def _doc_or_404(s, kind, did):
    from ..models import Doc
    d = s.get(Doc, did)
    if d is None or d.kind != kind:
        raise HTTPException(404)
    return d


@app.get("/contracts", response_class=HTMLResponse)
@app.get("/quotes", response_class=HTMLResponse)
def docs_list(request: Request, status: str = "all", q: str = "", user: User = Depends(doc_user),
              s=Depends(get_db, scope="function")):
    from ..docs import KINDS, STATUS, can_doc
    from ..models import Doc
    kind = "contract" if request.url.path.startswith("/contracts") else "quote"
    _need(user, kind, "view")
    status = status if status in ("draft", "issued") else "all"
    qq = select(Doc).where(Doc.kind == kind)
    if status != "all":
        qq = qq.where(Doc.status == status)
    q = (q or "").strip()
    if q:
        like = f"%{q}%"
        qq = qq.where(Doc.party["name_ar"].as_string().like(like) | Doc.party["name_en"].as_string().like(like)
                      | func.cast(Doc.number, String).like(like))
    rows = list(s.scalars(qq.order_by(Doc.created_at.desc()).limit(300)))
    counts = {k: s.scalar(select(func.count(Doc.id)).where(Doc.kind == kind, *([Doc.status == k] if k != "all" else [])))
              for k in ("all", "draft", "issued")}
    return render(request, "docs_list.html", user, s, kind=kind, klabel=KINDS[kind], rows=rows, STATUS=STATUS,
                  can=lambda a: can_doc(user, kind, a), docfmt=_docfmt, status=status, q=q, counts=counts)


def _docfmt(d) -> dict:
    from ..docs import quote_totals
    out = {"amount": None}
    if d.kind == "quote":
        t = (d.snapshot or {}).get("totals") if d.status == "issued" else quote_totals([i.data for i in d.items])
        out["amount"] = (t or {}).get("total")
    return out


@app.get("/contracts/new", response_class=HTMLResponse)
@app.get("/quotes/new", response_class=HTMLResponse)
def docs_new(request: Request, company: int = 0, from_quote: int = 0, user: User = Depends(doc_user),
             s=Depends(get_db, scope="function")):
    from ..docs import KINDS, PACKAGES, PRICEBOOK, company_to_party, empty_party
    kind = "contract" if request.url.path.startswith("/contracts") else "quote"
    _need(user, kind, "issue")
    picked = None
    if company:
        c = s.get(Company, company)
        if c is not None and can_view_company(s, user, c):
            picked = company_to_party(c)
    # قائمة العملاء المسموح بها لهذا الموظف للاختيار منها
    from ..permissions import visible_owner_ids
    ids = visible_owner_ids(s, user)
    cq = select(Company.id, Company.name, Company.city).where(Company.is_test.is_(False))
    if ids is not None:
        cq = cq.where(Company.owner_id.in_(ids))
    companies = s.execute(cq.order_by(Company.name).limit(1000)).all()
    return render(request, "doc_form.html", user, s, kind=kind, klabel=KINDS[kind], doc=None,
                  party=picked or empty_party(), companies=companies, PACKAGES=PACKAGES, PRICEBOOK=PRICEBOOK,
                  from_quote=from_quote)


@app.post("/contracts/new")
@app.post("/quotes/new")
async def docs_create(request: Request, user: User = Depends(doc_user), s=Depends(get_db, scope="function")):
    from ..docs import PACKAGES, contract_value, empty_party
    from ..models import Doc, DocItem
    kind = "contract" if request.url.path.startswith("/contracts") else "quote"
    _need(user, kind, "issue")
    form = await request.form()
    party = empty_party()
    for k in party:
        if k != "company_id":
            party[k] = (form.get(k) or "").strip()
    cid = form.get("company_id")
    party["company_id"] = int(cid) if cid and cid.isdigit() else None
    lang = "en" if form.get("lang") == "en" else "ar"
    d = Doc(kind=kind, status="draft", lang=lang, company_id=party["company_id"], party=party,
            created_by=user.id, created_by_name=user.name, fields={})
    if kind == "contract":
        veh = int(form.get("vehicles") or 0)
        pkg = form.get("package") if form.get("package") in PACKAGES else "silver"
        d.fields = {"effective_date": (form.get("effective_date") or "").strip(),
                    "value": contract_value(veh, pkg)}
        s.add(d)
        s.flush()
        _seed_contract_items(s, d)
        fq = form.get("from_quote")
        if fq and fq.isdigit():
            q = s.get(Doc, int(fq))
            if q is not None and q.kind == "quote" and q.status == "issued":
                d.linked_quote_id = q.id
    else:
        s.add(d)
        s.flush()  # عرض السعر يبدأ بلا بنود؛ يضيفها الموظف
    _doc_log(s, d, user, "create", f"إنشاء مسودة {kind}")
    return back(f"/{'contracts' if kind == 'contract' else 'quotes'}/{d.id}")


def _seed_contract_items(s, d):
    from ..docs import CONTRACT_CLAUSES
    from ..models import DocItem
    for i, cl in enumerate(CONTRACT_CLAUSES):
        s.add(DocItem(doc_id=d.id, position=i, data={"title_ar": cl["title_ar"], "title_en": cl["title_en"],
                                                     "ar": list(cl["ar"]), "en": list(cl["en"])}))


@app.get("/contracts/{did}", response_class=HTMLResponse)
@app.get("/quotes/{did}", response_class=HTMLResponse)
def doc_view(did: int, request: Request, user: User = Depends(doc_user), s=Depends(get_db, scope="function")):
    from ..docs import (FIRST_PARTY, KINDS, PACKAGES, PRICEBOOK, STATUS, TEMPLATE_DISCREPANCIES,
                        can_doc, quote_totals)
    from ..models import DocLog
    kind = "contract" if request.url.path.startswith("/contracts") else "quote"
    _need(user, kind, "view")
    d = _doc_or_404(s, kind, did)
    totals = quote_totals([i.data for i in d.items]) if kind == "quote" else None
    logs = list(s.scalars(select(DocLog).where(DocLog.doc_id == d.id).order_by(DocLog.id.desc()).limit(40)))
    return render(request, "doc_view.html", user, s, kind=kind, klabel=KINDS[kind], doc=d, totals=totals,
                  STATUS=STATUS, FIRST_PARTY=FIRST_PARTY, PACKAGES=PACKAGES, PRICEBOOK=PRICEBOOK, logs=logs,
                  discrepancies=TEMPLATE_DISCREPANCIES, can=lambda a: can_doc(user, kind, a))


@app.post("/docs/{did}/item/add")
async def doc_item_add(did: int, request: Request, user: User = Depends(doc_user), s=Depends(get_db, scope="function")):
    from ..models import Doc, DocItem
    d = s.get(Doc, did)
    if d is None:
        raise HTTPException(404)
    _need(user, d.kind, "item_add")
    if d.status != "draft":
        raise HTTPException(400, "لا يمكن تعديل مستند صادر")
    form = await request.form()
    pos = (max([i.position for i in d.items]) + 1) if d.items else 0
    if d.kind == "quote":
        data = {"product": (form.get("product") or "").strip(), "qty": float(form.get("qty") or 0),
                "unit_price": float(form.get("unit_price") or 0)}
    else:
        data = {"title_ar": (form.get("title_ar") or "بند جديد").strip(), "title_en": (form.get("title_en") or "New clause").strip(),
                "ar": [x.strip() for x in (form.get("body_ar") or "").split("\n") if x.strip()],
                "en": [x.strip() for x in (form.get("body_en") or "").split("\n") if x.strip()]}
    s.add(DocItem(doc_id=d.id, position=pos, data=data))
    _doc_log(s, d, user, "add_item", data.get("product") or data.get("title_ar", ""))
    return back(f"/{'contracts' if d.kind == 'contract' else 'quotes'}/{d.id}")


@app.post("/docs/{did}/item/{iid}/edit")
async def doc_item_edit(did: int, iid: int, request: Request, user: User = Depends(doc_user),
                        s=Depends(get_db, scope="function")):
    from ..models import Doc, DocItem
    d = s.get(Doc, did)
    it = s.get(DocItem, iid)
    if d is None or it is None or it.doc_id != d.id:
        raise HTTPException(404)
    _need(user, d.kind, "item_edit")
    if d.status != "draft":
        raise HTTPException(400, "لا يمكن تعديل مستند صادر")
    form = await request.form()
    data = dict(it.data or {})
    if d.kind == "quote":
        for k in ("product",):
            if form.get(k) is not None:
                data[k] = form.get(k).strip()
        for k in ("qty", "unit_price"):
            if form.get(k) is not None:
                data[k] = float(form.get(k) or 0)
    else:
        if form.get("title_ar") is not None:
            data["title_ar"] = form.get("title_ar").strip()
        if form.get("title_en") is not None:
            data["title_en"] = form.get("title_en").strip()
        if form.get("body_ar") is not None:
            data["ar"] = [x.strip() for x in form.get("body_ar").split("\n") if x.strip()]
        if form.get("body_en") is not None:
            data["en"] = [x.strip() for x in form.get("body_en").split("\n") if x.strip()]
    it.data = data
    _doc_log(s, d, user, "edit_item", data.get("product") or data.get("title_ar", ""))
    return back(f"/{'contracts' if d.kind == 'contract' else 'quotes'}/{d.id}")


@app.post("/docs/{did}/item/{iid}/delete")
def doc_item_delete(did: int, iid: int, request: Request, user: User = Depends(doc_user),
                    s=Depends(get_db, scope="function")):
    from ..models import Doc, DocItem
    d = s.get(Doc, did)
    it = s.get(DocItem, iid)
    if d is None or it is None or it.doc_id != d.id:
        raise HTTPException(404)
    _need(user, d.kind, "item_delete")
    if d.status != "draft":
        raise HTTPException(400, "لا يمكن تعديل مستند صادر")
    lbl = (it.data or {}).get("product") or (it.data or {}).get("title_ar", "")
    s.delete(it)
    _doc_log(s, d, user, "delete_item", lbl)
    return back(f"/{'contracts' if d.kind == 'contract' else 'quotes'}/{d.id}")


@app.post("/docs/{did}/fields")
async def doc_fields(did: int, request: Request, user: User = Depends(doc_user), s=Depends(get_db, scope="function")):
    from ..docs import PACKAGES, contract_value, empty_party
    from ..models import Doc
    d = s.get(Doc, did)
    if d is None:
        raise HTTPException(404)
    _need(user, d.kind, "issue")
    if d.status != "draft":
        raise HTTPException(400, "لا يمكن تعديل مستند صادر")
    form = await request.form()
    party = dict(d.party or empty_party())
    for k in party:
        if k != "company_id" and form.get(k) is not None:
            party[k] = form.get(k).strip()
    d.party = party
    if form.get("lang") in ("ar", "en"):
        d.lang = form.get("lang")
    if d.kind == "contract":
        f = dict(d.fields or {})
        if form.get("effective_date") is not None:
            f["effective_date"] = form.get("effective_date").strip()
        veh = int(form.get("vehicles") or (f.get("value") or {}).get("vehicles") or 0)
        pkg = form.get("package") if form.get("package") in PACKAGES else (f.get("value") or {}).get("package", "silver")
        f["value"] = contract_value(veh, pkg)
        d.fields = f
    flash(request, "حُفظت البيانات")
    return back(f"/{'contracts' if d.kind == 'contract' else 'quotes'}/{d.id}")


@app.post("/docs/{did}/issue")
def doc_issue(did: int, request: Request, user: User = Depends(doc_user), s=Depends(get_db, scope="function")):
    from ..docs import next_number
    from ..models import Doc
    d = s.get(Doc, did)
    if d is None:
        raise HTTPException(404)
    _need(user, d.kind, "issue")
    if d.status == "issued":
        return back(f"/{'contracts' if d.kind == 'contract' else 'quotes'}/{d.id}")
    from ..docs import missing_required
    miss = missing_required(d)
    if miss:
        flash(request, "لا يمكن الإصدار — أكمل الحقول الإجبارية: " + "، ".join(miss), "err")
        return back(f"/{'contracts' if d.kind == 'contract' else 'quotes'}/{d.id}")
    d.number = next_number(s, d.kind)
    d.status = "issued"
    d.issued_at = now_utc()
    d.issued_by_name = user.name
    d.snapshot = _build_snapshot(s, d)
    _doc_log(s, d, user, "issue", f"رقم {d.number}")
    flash(request, f"صدر {('العقد' if d.kind == 'contract' else 'عرض السعر')} رقم {d.number}")
    return back(f"/{'contracts' if d.kind == 'contract' else 'quotes'}/{d.id}")


def _build_snapshot(s, d):
    """تجميد النص الكامل وقت الإصدار: بيانات + HTML الرسمي الذي يُطبع لاحقًا."""
    from ..docs import quote_totals
    ctx = _print_context(s, d)
    html = templates.get_template(f"print_{d.kind}.html").render(ctx)
    snap = {"html": html, "party": d.party, "fields": d.fields, "number": d.number,
            "issued_at": now_utc().isoformat(), "items": [i.data for i in d.items]}
    if d.kind == "quote":
        snap["totals"] = quote_totals([i.data for i in d.items])
    return snap


def _print_context(s, d):
    from ..docs import (CONTRACT_ANNEXES, FIRST_PARTY, QUOTE_FEATURES, VAT_RATE, quote_totals)
    from ..timeutil import to_riyadh
    base = {"d": d, "fp": FIRST_PARTY, "party": d.party, "fields": d.fields, "lang": d.lang,
            "items": [i.data for i in d.items], "number": d.number, "VAT_RATE": VAT_RATE,
            "issued": to_riyadh(d.issued_at) if d.issued_at else None, "static_base": ""}
    if d.kind == "contract":
        base["annexes"] = CONTRACT_ANNEXES
    else:
        base["totals"] = quote_totals([i.data for i in d.items])
        base["features"] = QUOTE_FEATURES
    return base


@app.get("/docs/{did}/print", response_class=HTMLResponse)
def doc_print(did: int, request: Request, user: User = Depends(doc_user), s=Depends(get_db, scope="function")):
    from ..models import Doc
    d = s.get(Doc, did)
    if d is None:
        raise HTTPException(404)
    _need(user, d.kind, "print")  # التحقق في الخادم حتى عند فتح الرابط مباشرة
    _doc_log(s, d, user, "print", f"رقم {d.number or '—'}")
    if d.status == "issued" and d.snapshot and d.snapshot.get("html"):
        html = d.snapshot["html"]  # النسخة المجمّدة كما صدرت
    else:
        html = templates.get_template(f"print_{d.kind}.html").render(_print_context(s, d))
    return HTMLResponse(html)


# ---------------------------------------------------------------- إرسال عرض السعر بالبريد

def _quote_pdf(s, d) -> tuple[str, bytes]:
    """يبني ملف PDF لعرض السعر من النسخة المجمّدة (إن صدر) أو من البيانات الحيّة."""
    from ..quote_pdf import quote_pdf_bytes
    snap = d.snapshot or {}
    if d.status == "issued" and snap.get("items") is not None:
        party, items, totals = snap.get("party") or d.party, snap.get("items") or [], snap.get("totals")
        issued_at, number = snap.get("issued_at"), snap.get("number") or d.number
    else:
        party, items, totals, issued_at, number = d.party, [i.data for i in d.items], None, None, d.number
    data = quote_pdf_bytes(number=number, party=party or {}, items=items, totals=totals,
                           issued_at=issued_at, lang=d.lang or "ar")
    return (f"عرض-سعر-{number or d.id}.pdf", data)


@app.get("/quotes/{did}/pdf")
def quote_pdf(did: int, request: Request, user: User = Depends(doc_user), s=Depends(get_db, scope="function")):
    from fastapi import Response
    from urllib.parse import quote
    d = _doc_or_404(s, "quote", did)
    _need(user, "quote", "print")
    name, data = _quote_pdf(s, d)
    return Response(data, media_type="application/pdf",
                    headers={"Content-Disposition": f"inline; filename*=UTF-8''{quote(name)}", "Cache-Control": "no-store"})


def _quote_send_ctx(s, d, user):
    """بيانات شاشة الإرسال: بريد العميل المعبّأ، ملفات «طلبات العملاء» المنشورة، اسم المرسِل الوظيفي."""
    from .. import customer_mail as CM
    from ..models import Contact, KitItem
    cfg = CM.get_cfg(s)
    to = ""
    if (d.party or {}).get("email"):
        to = d.party["email"]
    elif d.company_id:
        to = s.scalar(select(Contact.value).where(Contact.company_id == d.company_id, Contact.kind == "email")
                      .order_by(Contact.preferred.desc())) or ""
    kit = list(s.scalars(select(KitItem).where(KitItem.kind == "file", KitItem.published.is_(True),
                                               KitItem.file_data.isnot(None)).order_by(KitItem.position, KitItem.id)))
    return {"cfg": cfg, "configured": CM.configured(cfg), "to": to, "kit": kit,
            "from_name": user.name, "from_addr": cfg.get("address") or ""}


@app.get("/quotes/{did}/send", response_class=HTMLResponse)
def quote_send_form(did: int, request: Request, user: User = Depends(doc_user), s=Depends(get_db, scope="function")):
    from ..docs import FIRST_PARTY
    d = _doc_or_404(s, "quote", did)
    _need(user, "quote", "send")
    if d.status != "issued":
        flash(request, "أصدر عرض السعر أولًا قبل إرساله بالبريد", "err")
        return back(f"/quotes/{d.id}")
    ctx = _quote_send_ctx(s, d, user)
    cust = (d.party or {}).get("name_ar") or (d.party or {}).get("name_en") or "العميل"
    subject = f"عرض سعر من {FIRST_PARTY['name_ar']} — رقم {d.number}"
    body = (f"عزيزنا {cust}،\n\nيسعدنا في {FIRST_PARTY['name_ar']} أن نرفق لكم عرض السعر رقم {d.number}.\n"
            "نبقى في خدمتكم لأي استفسار، ويسرّنا تلقّي ملاحظاتكم.\n\n"
            f"مع التحية،\n{user.name}")
    return render(request, "quote_send.html", user, s, doc=d, preview=False,
                  to=ctx["to"], cc="", subject=subject, body=body, sel_kit=[],
                  configured=ctx["configured"], cfg=ctx["cfg"], kit=ctx["kit"],
                  from_name=ctx["from_name"], from_addr=ctx["from_addr"], max_mb=20)


@app.post("/quotes/{did}/send", response_class=HTMLResponse)
async def quote_send(did: int, request: Request, user: User = Depends(doc_user), s=Depends(get_db, scope="function")):
    from .. import customer_mail as CM
    from ..models import KitItem
    d = _doc_or_404(s, "quote", did)
    _need(user, "quote", "send")
    if d.status != "issued":
        flash(request, "أصدر عرض السعر أولًا قبل إرساله بالبريد", "err")
        return back(f"/quotes/{d.id}")
    form = await request.form()
    to, cc = (form.get("to") or "").strip(), (form.get("cc") or "").strip()
    subject, body = (form.get("subject") or "").strip(), (form.get("body") or "")
    sel_kit = [int(x) for x in form.getlist("kit") if str(x).isdigit()]
    ctx = _quote_send_ctx(s, d, user)
    kit_items = [it for it in ctx["kit"] if it.id in sel_kit]
    # معاينة قبل الإرسال
    if form.get("confirm") != "1":
        return render(request, "quote_send.html", user, s, doc=d, preview=True,
                      to=to, cc=cc, subject=subject, body=body, sel_kit=sel_kit,
                      configured=ctx["configured"], cfg=ctx["cfg"], kit=ctx["kit"],
                      from_name=ctx["from_name"], from_addr=ctx["from_addr"], max_mb=20,
                      kit_items=kit_items)
    # الإرسال الفعلي
    if not ctx["configured"]:
        flash(request, "بريد العملاء غير مربوط بعد — اربطه من «بريد العملاء»", "err")
        return back(f"/quotes/{d.id}/send")
    pdf_name, pdf_data = _quote_pdf(s, d)
    blobs: list[tuple[str, bytes, str]] = [(pdf_name, pdf_data, "application/pdf")]
    for it in kit_items:
        if it.file_data:
            blobs.append((it.file_name or f"{it.title}.pdf", it.file_data, it.mime_type or "application/octet-stream"))
    try:
        row = CM.send(s, user, to, cc, subject, body, blobs, company_id=d.company_id or None,
                      doc_id=d.id, from_name=user.name)
    except ValueError as e:
        flash(request, str(e), "err")
        return back(f"/quotes/{d.id}/send")
    if row.status == "sent":
        _doc_log(s, d, user, "send", f"إلى {row.to_addr} ({len(blobs)} مرفق)")
        flash(request, f"أُرسل عرض السعر رقم {d.number} إلى {row.to_addr}")
        return back(f"/customer-mail?m={row.id}")
    flash(request, row.detail or "تعذّر الإرسال", "err")
    return back(f"/quotes/{d.id}/send")


# ---------------------------------------------------------------- العملاء المحتملون

def _prospect_args(day: str):
    try:
        return date.fromisoformat(day) if day else riyadh_today()
    except ValueError:
        return riyadh_today()


@app.get("/prospects", response_class=HTMLResponse)
def prospects_page(request: Request, day: str = "", city: str = "", sector: str = "", level: str = "", state: str = "ready",
                   q: str = "", owner: str = "", all: int = 0, user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    from .. import prospects as P
    from ..activities import SECTORS as ASECTORS
    from ..models import ProspectRun
    d = _prospect_args(day)
    qq = P.query(s, d, city, sector, level, state, q, owner)
    if user.role == "rep":
        qq = qq.where(Company.owner_id == user.id)
    total = s.scalar(select(func.count()).select_from(qq.subquery())) or 0
    rows = list(s.scalars(qq.limit(500 if all else 50)))
    cities = [c for (c,) in s.execute(select(Company.city).where(Company.prospect_on == d).distinct()) if c]
    last = s.scalar(select(ProspectRun).order_by(ProspectRun.id.desc()))
    parents = {c.id: s.get(Company, c.parent_id) for c in rows if c.parent_id}
    from ..models import ProspectPool
    pool = {st_: s.scalar(select(func.count(ProspectPool.id)).where(ProspectPool.status == st_)) or 0 for st_ in ("queued", "done")}
    with_key = bool(settings.google_places_api_key)
    return render(request, "prospects.html", user, s, sm=P.summary(s, d), rows=rows, parents=parents, pool=pool,
                  purchases=P.purchases_report(s),
                  gkey=with_key, gspent=round(P.google_spent_today(s), 2), auto=P.get_auto(s), SOURCE_LABEL=P.SOURCE_LABEL, total=total, d=d, city=city,
                  sector=sector, level=level, state=state, q=q, owner=owner, all=all, cities=sorted(cities),
                  ASECTORS=ASECTORS, LEVELS=P.LEVELS, CONTACT_LEVELS=P.CONTACT_LEVELS, last=last,
                  csum=_csum(s, rows), qs=str(request.query_params),
                  staff=list(s.scalars(select(User).where(User.role == "rep", User.active.is_(True)).order_by(User.name))))


@app.get("/prospects.xlsx")
def prospects_xlsx(request: Request, day: str = "", city: str = "", sector: str = "", level: str = "", state: str = "ready",
                   q: str = "", owner: str = "", user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    from .. import prospects as P
    from ..activities import SECTORS as ASECTORS
    from ..xlsx import CONTACT_HEADERS, contact_cells, response, workbook
    d = _prospect_args(day)
    qq = P.query(s, d, city, sector, level, state, q, owner)
    if user.role == "rep":
        qq = qq.where(Company.owner_id == user.id)
    rows = []
    for c in s.scalars(qq):
        ph, em = c.primary("phone"), c.primary("email")
        rows.append([c.priority, P.LEVELS.get(c.priority_level or "", ""), c.name, c.name_en or "",
                     ASECTORS.get(c.sector_key or "", {}).get("label", ""), c.activity, c.city, c.website or "",
                     format_phone_display(ph.value) if ph else "", ph.source_url if ph else "",
                     em.value if em else "", em.source_url if em else "",
                     P.CONTACT_LEVELS.get(c.contact_level or "", "لا توجد وسيلة بعد"), fmt(c.channels_verified_at),
                     c.priority_reason or "", c.priority_url or "", c.vehicles_estimate or "", c.unified_number or "",
                     (s.get(Company, c.parent_id).name if c.parent_id else ""),
                     next((x.url for x in c.sources if x.source_type == "directory"), "")] + contact_cells(s, c))
    head = ["الأولوية (٠–١٠٠)", "مستوى الأولوية", "الاسم التجاري", "الاسم بالإنجليزية", "القطاع", "النشاط", "المدينة",
            "الموقع الإلكتروني", "هاتف الأعمال", "مصدر الهاتف", "البريد الرسمي", "مصدر البريد", "مستوى التحقق",
            "تاريخ التحقق", "سبب الأولوية", "رابط سبب الأولوية", "عدد المركبات المنشور", "الرقم الوطني الموحد",
            "الشركة الأم", "رابط المصدر"] + CONTACT_HEADERS
    return response(workbook([("العملاء المحتملون", head, rows)],
                             {"العملاء المحتملون": [[f"العملاء المحتملون — {d.isoformat()} — {len(rows)} منشأة"]]}),
                    f"prospects-{d.isoformat()}.xlsx")


@app.post("/prospects/run")
def prospects_run(request: Request, target: int = Form(100), user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from .. import prospects as P
    r = P.request_run(s, user, target, P.get_auto(s)["sources"])
    from ..auth import audit
    audit(s, user, "prospects_run", None, batch=r.id, target=r.target)
    flash(request, f"بدأت دفعة «العملاء المحتملون» #{r.id} على الخادم — الهدف {r.target} منشأة قابلة للتواصل. "
                   "تتحدث الصفحة تلقائيًا.")
    return back("/prospects")


@app.post("/prospects/import")
async def prospects_import(request: Request, file: UploadFile = File(...), license_note: str = Form(""),
                           src_kind: str = Form("device"), src_url: str = Form(""), provider: str = Form(""),
                           data_updated_on: str = Form(""), sample_cost: str = Form(""),
                           user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    """ملف مزوّد بيانات مرخّص (CSV أو Excel): يُضاف إلى طابور المعالجة اليومية."""
    from .. import prospects as P
    from ..auth import audit
    license_note = _source_note(user, src_kind, src_url, license_note)
    data = await file.read()
    if len(data) > 30 * 1024 * 1024:
        flash(request, "الملف أكبر من ٣٠ ميغابايت — قسّمه إلى ملفات أصغر.", "err")
        return back("/prospects")
    purchase = None
    if provider.strip():  # عيّنة بيانات مشتراة: المزوّد وتاريخ تحديث البيانات وتكلفتها
        from ..models import DataPurchase
        try:
            upd = date.fromisoformat(data_updated_on) if data_updated_on else None
        except ValueError:
            upd = None
        try:
            cost = max(0.0, float(re.sub(r"[^\d.]", "", sample_cost) or 0))
        except ValueError:
            cost = 0.0
        purchase = DataPurchase(provider=provider.strip()[:200], data_updated_on=upd, cost_usd=cost,
                                file_name=(file.filename or "")[:200], license_note=license_note.strip()[:500],
                                uploaded_by=user.id)
        s.add(purchase)
        s.flush()
        if cost:
            from ..costs import record_cost
            record_cost("data_purchase", 1, cost, note=f"purchase:{purchase.id}", session=s)
    n, cols = P.queue_upload(s, user, file.filename or "upload.csv", data, license_note.strip(),
                             purchase_id=purchase.id if purchase else None)
    audit(s, user, "import", user, kind="prospects", rows=n, file=(file.filename or "")[:100])
    if purchase is not None and n:
        r = P.request_run(s, user, target=n, sources="import")  # تُعالج العيّنة فورًا
        flash(request, f"عيّنة «{purchase.provider}»: {purchase.rows} سجلًا — {n} في طابور المعالجة و"
                       f"{purchase.duplicate_in_file} مكرر داخل الملف أو لدينا. بدأت معالجتها (دفعة #{r.id}).")
        return back("/prospects#purchases")
    if not n:
        flash(request, "لم أجد عمود «الاسم» في الصف الأول. الأعمدة المقبولة: الاسم، النشاط، المدينة، الموقع، الهاتف، البريد، "
                       "الرقم الموحد، السجل التجاري، رابط المصدر (بالعربية أو الإنجليزية).", "err")
    else:
        flash(request, f"أُضيف {n} سجلًا إلى طابور المعالجة. الأعمدة المعروفة: {', '.join(cols)}. "
                       "تُعالج ضمن الدفعة اليومية أو عند «تشغيل دفعة».")
    return back("/prospects")


# ---------------------------------------------------------------- قائمة عملاء إدارية (ملف Excel كما هو)

def _split_table(rows: list[list[str]]) -> tuple[list[str], list[list[str]]]:
    """صف العناوين = أول صف فيه ٢ خلايا أو أكثر غير فارغة (بعد أسطر العنوان)، وما بعده البيانات."""
    rows = [r for r in rows if any(str(c).strip() for c in r)]
    for i, r in enumerate(rows[:15]):
        if sum(1 for c in r if str(c).strip()) >= 2:
            width = max(len(x) for x in rows)
            head = [str(c).strip() or f"عمود {j + 1}" for j, c in enumerate(list(r) + [""] * (width - len(r)))]
            body = [[str(c).strip() for c in list(x) + [""] * (width - len(x))] for x in rows[i + 1:]]
            return head, body
    return [], []


def _cell(v):
    """تنظيف عرض الخلية: 567775573.0 ← 567775573، و2018-08-25 00:00:00 ← 2018-08-25."""
    v = str(v or "").strip()
    if re.fullmatch(r"\d+\.0", v):
        v = v[:-2]
    if re.fullmatch(r"\d{4}-\d{2}-\d{2} 00:00:00", v):
        v = v[:10]
    return v


def _col_kinds(headers, rows) -> dict[int, str]:
    """نوع كل عمود للعرض: phone / email / url / date / num / long (نص طويل) / text."""
    from ..prospects import normalize_arabic_digits
    out = {}
    width = len(headers)
    sample = rows[:300]
    for j in range(width):
        vals = [_cell(r[j]) for r in sample if j < len(r) and _cell(r[j])]
        h = str(headers[j])
        if not vals:
            out[j] = "text"
            continue
        def share(fn):
            return sum(1 for v in vals if fn(v)) / len(vals)
        digits = lambda v: re.sub(r"[\s\-+()]", "", normalize_arabic_digits(v))  # noqa: E731
        if share(lambda v: "@" in v and "." in v) > .5:
            out[j] = "email"
        elif share(lambda v: v.lower().startswith(("http://", "https://", "www."))) > .5:
            out[j] = "url"
        elif any(w in h for w in ("جوال", "هاتف", "تلفون", "phone", "mobile", "واتس")) or \
                share(lambda v: re.fullmatch(r"(?:00966|966|0)?5\d{8}|(?:00966|966|0)?1\d{8}|9200\d{5}", digits(v)) is not None) > .6:
            out[j] = "phone"
        elif share(lambda v: re.fullmatch(r"\d{4}[/-]\d{1,2}[/-]\d{1,2}|\d{1,2}[/-]\d{1,2}[/-]\d{4}", v) is not None) > .6:
            out[j] = "date"
        elif share(lambda v: re.fullmatch(r"[\d.,]+", v) is not None) > .8:
            out[j] = "num"
        elif sum(len(v) for v in vals) / len(vals) > 28:
            out[j] = "long"
        else:
            out[j] = "text"
    return out


def _phone_full(v: str) -> str:
    """الرقم كاملًا برمز الدولة: 567775573 ← +966567775573، و0551234567 ← +966551234567."""
    from ..normalize import normalize_phone
    from ..prospects import normalize_arabic_digits
    d = re.sub(r"[\s\-()]", "", normalize_arabic_digits(_cell(v)))
    if re.fullmatch(r"[15]\d{8}", d):
        d = "0" + d
    return normalize_phone(d) or _cell(v)


templates.env.globals.update(phone_full=_phone_full)
templates.env.filters["textdir"] = lambda v: "rtl" if re.search(r"[\u0600-\u06FF]", str(v or "")) else "ltr"
# رقم إصدار ملف التنسيق: يتغير مع كل نشر يعدّله، فلا يبقى المتصفح على نسخة قديمة محفوظة
templates.env.filters["isodt"] = lambda v: datetime.fromisoformat(v) if v else None
templates.env.globals["css_v"] = hashlib.sha256((HERE / "static" / "app.css").read_bytes()).hexdigest()[:10]


def _scope_label(sc) -> str:
    from mandoob import geo as _g
    sc = sc or {}
    if not isinstance(sc, dict) or sc.get("all") or not (sc.get("places") or sc.get("regions")):
        return "جميع مناطق المملكة"
    parts = [_g.REGIONS[r]["ar"] for r in sc.get("regions") or [] if r in _g.REGIONS]
    parts += [_g.PLACES[p]["ar"] for p in sc.get("places") or [] if p in _g.PLACES]
    return "، ".join(parts) or "—"


templates.env.filters["scope_label"] = _scope_label
templates.env.filters["todt"] = lambda v: datetime.fromisoformat(v) if isinstance(v, str) and v else v


LIST_STATUS = {"replied": "تم التواصل — رد", "no_answer": "تم التواصل — لم يرد", "wrong_number": "رقم خاطئ",
               "do_not_contact": "طلب عدم التواصل"}


def _admin_lists_view(request, user, s, lid, q, page, cstate, base, owner=""):
    """الإدارة: كل القوائم مع الإسناد. الموظف: ما أُسند إليه فقط (القوائم التي فيها صفوف مسندة إليه)."""
    from ..models import AdminList, AdminListAssignment, AdminListContact
    staff = base.startswith("/portal")
    if staff:
        mine = list(s.execute(select(AdminListAssignment.list_id, AdminListAssignment.row_idx)
                              .where(AdminListAssignment.owner_id == user.id)))
        my_lists = {l_ for l_, _ in mine}
        lists = [x for x in s.execute(select(AdminList.id, AdminList.name, AdminList.sheet, AdminList.created_at, AdminList.note)
                                      .order_by(AdminList.id.desc())) if x[0] in my_lists]
        if lid not in my_lists:
            lid = lists[0][0] if lists else None
    else:
        lists = list(s.execute(select(AdminList.id, AdminList.name, AdminList.sheet, AdminList.created_at, AdminList.note)
                               .order_by(AdminList.id.desc())))
    cur = s.get(AdminList, lid) if lid else (s.get(AdminList, lists[0][0]) if lists else None)
    rows, total, kinds, cmap, amap = [], 0, {}, {}, {}
    counts = {"all": 0, "none": 0, "done": 0, "replied": 0, "unassigned": 0, "assigned": 0}
    if cur is not None:
        kinds = _col_kinds(cur.headers or [], cur.rows or [])
        cmap = {x.row_idx: x for x in s.scalars(select(AdminListContact).where(AdminListContact.list_id == cur.id))}
        amap = {x.row_idx: x for x in s.scalars(select(AdminListAssignment).where(AdminListAssignment.list_id == cur.id))}
        data = list(enumerate(cur.rows or []))
        if staff:
            data = [(i, r) for i, r in data if i in amap and amap[i].owner_id == user.id]
        idxs = {i for i, _ in data}
        counts = {"all": len(data), "done": sum(1 for i in idxs if i in cmap), "none": sum(1 for i in idxs if i not in cmap),
                  "replied": sum(1 for i in idxs if i in cmap and cmap[i].status == "replied"),
                  "unassigned": sum(1 for i in idxs if i not in amap), "assigned": sum(1 for i in idxs if i in amap)}
        if q:
            ql = q.strip().lower()
            data = [(i, r) for i, r in data if any(ql in str(c).lower() for c in r)]
        if cstate == "none":
            data = [(i, r) for i, r in data if i not in cmap]
        elif cstate == "done":
            data = [(i, r) for i, r in data if i in cmap]
        elif cstate == "unassigned":
            data = [(i, r) for i, r in data if i not in amap]
        elif cstate == "assigned":
            data = [(i, r) for i, r in data if i in amap]
        elif cstate in LIST_STATUS:
            data = [(i, r) for i, r in data if i in cmap and cmap[i].status == cstate]
        if owner.isdigit():
            data = [(i, r) for i, r in data if i in amap and amap[i].owner_id == int(owner)]
        total = len(data)
        rows = data[(page - 1) * 200: page * 200]
    if staff:
        sizes = {}
        for i, *_ in lists:
            sizes[i] = s.scalar(select(func.count(AdminListAssignment.id)).where(AdminListAssignment.list_id == i,
                                                                                  AdminListAssignment.owner_id == user.id)) or 0
    else:
        sizes = {i: len(s.get(AdminList, i).rows or []) for i, *_ in lists}
    skip_first = bool(cur and cur.headers and str(cur.headers[0]).strip() in ("م", "#", "No", "no", "رقم", "ت", "مسلسل"))
    staff_users = list(s.scalars(select(User).where(User.active.is_(True), User.role == "rep").order_by(User.name))) if not staff else []
    lstats: dict = {}
    aq = select(AdminListAssignment.list_id, func.count(AdminListAssignment.id))
    cq = select(AdminListContact.list_id, func.count(AdminListContact.id))
    if staff:
        aq = aq.where(AdminListAssignment.owner_id == user.id)
        cq = cq.join(AdminListAssignment, (AdminListAssignment.list_id == AdminListContact.list_id)
                     & (AdminListAssignment.row_idx == AdminListContact.row_idx)).where(AdminListAssignment.owner_id == user.id)
    for l_, n_ in s.execute(aq.group_by(AdminListAssignment.list_id)):
        lstats.setdefault(l_, {})["assigned"] = n_
    for l_, n_ in s.execute(cq.group_by(AdminListContact.list_id)):
        lstats.setdefault(l_, {})["done"] = n_
    names = {u.id: u.name for u in s.scalars(select(User))}
    elsewhere = {}
    if cur is not None and not staff and rows:
        other = _assigned_elsewhere(s, exclude_list=cur.id)
        if other:
            for idx, r in rows:
                if idx in amap:
                    continue
                ps, _ = _row_keys(cur.headers or [], r, kinds)
                hit = next((other[p] for p in ps if p in other), None)
                if hit:
                    elsewhere[idx] = hit
    return render(request, "admin_lists.html", user, s, elsewhere=elsewhere, lists=lists, cur=cur, rows=rows, total=total, q=q, page=page,
                  sizes=sizes, kinds=kinds, cell=_cell, skip_first=skip_first, cmap=cmap, amap=amap, cstate=cstate,
                  counts=counts, LIST_STATUS=LIST_STATUS, base=base, can_manage=user.role in ("admin", "manager") and not staff,
                  staff_users=staff_users, names=names, owner=owner, staff_view=staff, lstats=lstats)


@app.get("/admin-lists", response_class=HTMLResponse)
def admin_lists(request: Request, lid: Optional[int] = None, q: str = "", page: int = 1, cstate: str = "", owner: str = "",
                user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    return _admin_lists_view(request, user, s, lid, q, page, cstate, "/admin-lists", owner)


@app.post("/admin-lists/{lid}/assign")
async def admin_lists_assign(lid: int, request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    """إسناد عملاء من القائمة لموظف: عدد (١٠/٥٠/١٠٠) من غير المسندين بالترتيب ضمن البحث/الفلتر الحالي، أو المحدد يدويًا.
    المسند لموظف آخر لا يُنقل إلا بتأكيد «نقل المسند لموظف آخر»."""
    from ..auth import audit
    from ..models import AdminList, AdminListAssignment, AdminListContact
    form = await request.form()
    al = s.get(AdminList, lid) or _404()
    owner_id = int(form.get("owner_id") or 0)
    u = s.get(User, owner_id) if owner_id else None
    ret = _safe_back(request, f"/admin-lists?lid={lid}")
    if not u or not u.active:
        flash(request, "اختر موظفًا نشطًا.", "err")
        return back(ret)
    reassign = bool(form.get("reassign"))
    amap = {x.row_idx: x for x in s.scalars(select(AdminListAssignment).where(AdminListAssignment.list_id == lid))}
    kinds = _col_kinds(al.headers or [], al.rows or [])
    other = _assigned_elsewhere(s, exclude_list=lid)  # رقم ← (الموظف، القائمة، التاريخ) في القوائم الأخرى
    names = {x.id: x.name for x in s.scalars(select(User))}

    def prior(i):
        """إسناد سابق لهذا العميل لموظف آخر: في هذه القائمة أو برقمه نفسه في قائمة أخرى."""
        x = amap.get(i)
        if x is not None and x.owner_id != u.id:
            return names.get(x.owner_id, "موظف"), x.assigned_at, None
        ps, _ = _row_keys(al.headers or [], al.rows[i], kinds)
        for p in ps:
            o = other.get(p)
            if o and o[0] != u.id:
                return names.get(o[0], "موظف"), o[2], o[1]
        return None
    picked = [int(x) for x in form.getlist("rows") if str(x).isdigit()]
    auto_skipped = []
    if not picked:
        n = int(form.get("count") or 0)
        if n not in (10, 50, 100):
            flash(request, "اختر العدد: ١٠ أو ٥٠ أو ١٠٠، أو حدّد عملاء من الجدول.", "err")
            return back(ret)
        q, cstate = (form.get("q") or "").strip().lower(), form.get("cstate") or ""
        cmap = {x.row_idx for x in s.scalars(select(AdminListContact).where(AdminListContact.list_id == lid))}
        for i, r in enumerate(al.rows or []):
            if len(picked) >= n:
                break
            if i in amap or (q and not any(q in str(c).lower() for c in r)):
                continue
            if cstate == "none" and i in cmap:
                continue
            if prior(i):  # مسند من قبل برقمه في قائمة أخرى ← يُتخطّى ويُذكر
                auto_skipped.append(i)
                continue
            picked.append(i)
    done, skipped = 0, []
    for i in picked:
        if not (0 <= i < len(al.rows or [])):
            continue
        pr = prior(i)
        if pr and not reassign:
            skipped.append((i, pr))
            continue
        x = amap.get(i)
        if x is None:
            s.add(AdminListAssignment(list_id=lid, row_idx=i, owner_id=u.id, assigned_by=user.id))
        else:
            x.owner_id, x.assigned_by, x.assigned_at = u.id, user.id, now_utc()
        done += 1
    skipped += [(i, prior(i)) for i in auto_skipped]
    audit(s, user, "assign_customers", u, source="admin_list", list=lid, count=done, already_assigned=len(skipped))
    name_j = next((j for j, k in kinds.items() if k in ("text", "long")), 0)
    lines = []
    for i, (who, at, lst) in skipped[:5]:
        cname = _cell(al.rows[i][name_j]) if name_j < len(al.rows[i]) else f"صف {i + 1}"
        lines.append(f"«{cname}» مسند من قبل إلى {who} منذ {fmt(at, False)}" + (f" (في قائمة «{lst}»)" if lst else ""))
    msg = f"أُسند {done} عميل إلى {u.name}." if done else "لم يُسند أي عميل."
    if skipped:
        msg += (f" هذا العميل مسند من قبل: " if len(skipped) == 1 else f" {len(skipped)} عميل مسندون من قبل لموظفين آخرين: ") + \
            "؛ ".join(lines) + ("…" if len(skipped) > 5 else "") + ". لنقلهم فعّل «نقل المسند لموظف آخر»."
    elif not done:
        msg = "لا يوجد عملاء غير مسندين مطابقون."
    flash(request, msg, "ok" if done and not skipped else "err")
    return back(ret)


def _assigned_elsewhere(s, exclude_list: int | None = None) -> dict:
    """رقم الهاتف ← (معرّف الموظف، اسم القائمة، تاريخ الإسناد) لكل عميل مسند في القوائم الإدارية."""
    from ..models import AdminList, AdminListAssignment
    out: dict = {}
    by_list: dict = {}
    for a in s.scalars(select(AdminListAssignment).where(AdminListAssignment.list_id != (exclude_list or 0))):
        by_list.setdefault(a.list_id, []).append(a)
    for lid_, items in by_list.items():
        al = s.get(AdminList, lid_)
        if al is None:
            continue
        kinds = _col_kinds(al.headers or [], al.rows or [])
        for a in items:
            if 0 <= a.row_idx < len(al.rows or []):
                ps, _ = _row_keys(al.headers or [], al.rows[a.row_idx], kinds)
                for p in ps:
                    out.setdefault(p, (a.owner_id, al.name, a.assigned_at))
    return out


@app.get("/portal/lists", response_class=HTMLResponse)
def portal_lists(request: Request, lid: Optional[int] = None, q: str = "", page: int = 1, cstate: str = "",
                 user: User = Depends(staff_user), s=Depends(get_db, scope="function")):
    """بوابة الموظفين: نفس القائمة الإدارية مع تسجيل التواصل (بلا رفع أو حذف)."""
    return _admin_lists_view(request, user, s, lid, q, page, cstate, "/portal/lists")


def _list_contact(request, s, user, lid, idx, status, note, confirm, base):
    from ..models import AdminList, AdminListContact
    al = s.get(AdminList, lid)
    if al is None or not (0 <= idx < len(al.rows or [])):
        raise HTTPException(404)
    ret = _safe_back(request, f"{base}?lid={lid}")
    x = s.scalar(select(AdminListContact).where(AdminListContact.list_id == lid, AdminListContact.row_idx == idx))
    name_col = next((j for j, k in enumerate(al.headers or []) if "اسم" in str(k) or "name" in str(k).lower()), 1 if len(al.rows[idx]) > 1 else 0)
    who = _cell(al.rows[idx][name_col]) if name_col < len(al.rows[idx]) else f"صف {idx + 1}"
    if status == "reset":
        if x is not None:
            s.delete(x)
            flash(request, f"أُلغيت حالة التواصل لـ «{who}».")
        return back(ret)
    if status not in LIST_STATUS:
        flash(request, "اختر نتيجة التواصل.", "err")
        return back(ret)
    if x is not None and x.by_id != user.id and not confirm:
        flash(request, f"تم التواصل مع «{who}» بواسطة {x.by_name} في {fmt(x.at)} ({LIST_STATUS.get(x.status)}). "
                       "لا تكرر الاتصال — وإن كان لديك تحديث جديد فاضغط «حفظ» مرة أخرى مع تأكيد.", "err")
        return back(ret)
    if x is None:
        x = AdminListContact(list_id=lid, row_idx=idx, history=[])
        s.add(x)
    hist = list(x.history or [])
    if x.status:
        hist.append({"status": x.status, "note": x.note, "by": x.by_name, "at": x.at.isoformat(timespec="minutes") if x.at else ""})
    x.status, x.note, x.by_id, x.by_name, x.at, x.history = status, (note or "").strip()[:500], user.id, user.name, now_utc(), hist[-20:]
    flash(request, f"سُجّل «{LIST_STATUS[status]}» لـ «{who}» — يظهر لكل الموظفين الآن.")
    return back(ret)


@app.post("/admin-lists/{lid}/row/{idx}/contact")
def admin_list_contact(lid: int, idx: int, request: Request, status: str = Form(""), note: str = Form(""),
                       confirm: str = Form(""), user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    return _list_contact(request, s, user, lid, idx, status, note, bool(confirm), "/admin-lists")


@app.post("/portal/lists/{lid}/row/{idx}/contact")
def portal_list_contact(lid: int, idx: int, request: Request, status: str = Form(""), note: str = Form(""),
                        confirm: str = Form(""), user: User = Depends(staff_user), s=Depends(get_db, scope="function")):
    from ..models import AdminListAssignment
    if not s.scalar(select(AdminListAssignment.id).where(AdminListAssignment.list_id == lid, AdminListAssignment.row_idx == idx,
                                                          AdminListAssignment.owner_id == user.id)):
        raise HTTPException(403, "هذا العميل غير مسند إليك")
    return _list_contact(request, s, user, lid, idx, status, note, bool(confirm), "/portal/lists")


# ---------------------------------------------------------------- منع التكرار في القوائم الإدارية

def _row_keys(headers, row, kinds) -> tuple[set[str], str]:
    """(أرقام الصف بصيغة موحّدة، مفتاح الاسم الموحّد) — للمقارنة بين الملفات."""
    phones = set()
    for j, k in kinds.items():
        if k == "phone" and j < len(row) and _cell(row[j]):
            p = _phone_full(row[j])
            if p and p.startswith("+"):
                phones.add(p)
    name_j = next((j for j, h in enumerate(headers) if any(w in str(h) for w in ("اسم", "الشركة", "المنشأة", "المؤسسة", "name", "Name"))
                   and kinds.get(j) not in ("phone", "email", "url", "num", "date")), None)
    if name_j is None:
        name_j = next((j for j, k in kinds.items() if k in ("text", "long")), None)
    nm = normalize_name(_cell(row[name_j])) if name_j is not None and name_j < len(row) else ""
    return phones, nm


def _known_keys(s, exclude_list: int | None = None) -> tuple[set[str], set[str]]:
    """كل الأرقام والأسماء الموجودة: القوائم الإدارية، وعملاء المنصة، و«عملاء عشوائيون»."""
    from ..models import AdminList, Contact, ProspectPool
    from ..prospects import normalize_arabic_digits
    phones, names = set(), set()
    for al in s.scalars(select(AdminList).where(AdminList.id != (exclude_list or 0))):
        kinds = _col_kinds(al.headers or [], al.rows or [])
        for r in al.rows or []:
            ps, nm = _row_keys(al.headers or [], r, kinds)
            phones |= ps
            if nm and not ps:
                names.add(nm)
    phones |= {v for (v,) in s.execute(select(Contact.value).where(Contact.kind == "phone"))}
    for (row,) in s.execute(select(ProspectPool.row)):
        for p in str((row or {}).get("phone") or "").split(";"):
            if p.strip():
                pp = _phone_full(normalize_arabic_digits(p))
                if pp.startswith("+"):
                    phones.add(pp)
    return phones, names


def _dedupe_rows(head, body, known_phones, known_names):
    """يعيد (الصفوف الجديدة، مكرر داخل الملف، مكرر موجود سابقًا)."""
    kinds = _col_kinds(head, body)
    seen_p, seen_n, out = set(), set(), []
    inside = before = 0
    for r in body:
        ps, nm = _row_keys(head, r, kinds)
        if ps:
            if ps & known_phones:
                before += 1
                continue
            if ps & seen_p:
                inside += 1
                continue
            seen_p |= ps
        elif nm:
            if nm in known_names:
                before += 1
                continue
            if nm in seen_n:
                inside += 1
                continue
            seen_n.add(nm)
        else:
            key = "|".join(_cell(c) for c in r)
            if key in seen_n:
                inside += 1
                continue
            seen_n.add(key)
        out.append(r)
    return out, inside, before


@app.post("/admin-lists/dedupe")
def admin_lists_dedupe(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    """إزالة المكرر من القوائم الحالية: يبقى أول ظهور (الأقدم رفعًا)، ولا يُحذف صف مسند أو مسجّل عليه تواصل."""
    from ..auth import audit
    from ..models import AdminList, AdminListAssignment, AdminListContact
    seen_p, seen_n = set(), set()
    removed = 0
    for al in s.scalars(select(AdminList).order_by(AdminList.id)):
        kinds = _col_kinds(al.headers or [], al.rows or [])
        keep_idx = {x.row_idx for x in s.scalars(select(AdminListAssignment).where(AdminListAssignment.list_id == al.id))} | \
            {x.row_idx for x in s.scalars(select(AdminListContact).where(AdminListContact.list_id == al.id))}
        new_rows, remap = [], {}
        for i, r in enumerate(al.rows or []):
            ps, nm = _row_keys(al.headers or [], r, kinds)
            dup = bool(ps & seen_p) if ps else bool(nm and nm in seen_n)
            if dup and i not in keep_idx:
                removed += 1
                continue
            seen_p |= ps
            if nm and not ps:
                seen_n.add(nm)
            remap[i] = len(new_rows)
            new_rows.append(r)
        if len(new_rows) != len(al.rows or []):
            for model in (AdminListAssignment, AdminListContact):
                for x in s.scalars(select(model).where(model.list_id == al.id)):
                    x.row_idx = -1 - remap[x.row_idx]  # مؤقتًا لتجنّب تعارض القيد الفريد
            s.flush()
            for model in (AdminListAssignment, AdminListContact):
                for x in s.scalars(select(model).where(model.list_id == al.id)):
                    x.row_idx = -1 - x.row_idx
            al.rows = new_rows
    audit(s, user, "admin_list_dedupe", None, removed=removed)
    flash(request, f"أُزيل {removed} صف مكرر من القوائم الحالية (بقي أول ظهور لكل عميل، ولم يُمس أي عميل مسند أو مسجّل عليه تواصل)."
          if removed else "لا توجد صفوف مكررة في القوائم الحالية.")
    return back("/admin-lists")


@app.post("/admin-lists/upload")
async def admin_lists_upload(request: Request, file: UploadFile = File(...), note: str = Form(""),
                             user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from .. import prospects as P
    from ..auth import audit
    from ..models import AdminList
    fname = file.filename or "list.xlsx"
    data = await file.read()
    if len(data) > 40 * 1024 * 1024:
        flash(request, "الملف أكبر من ٤٠ ميغابايت — قسّمه.", "err")
        return back("/admin-lists")
    try:
        sheets = P._sheets(fname, data)
    except P.UploadError as e:
        flash(request, f"«{fname}»: {e}", "err")
        return back("/admin-lists")
    except Exception as e:  # noqa: BLE001
        flash(request, f"«{fname}»: تعذّرت قراءة الملف ({type(e).__name__}). احفظه بصيغة xlsx وأعد رفعه.", "err")
        return back("/admin-lists")
    made, first = 0, None
    names = []
    if fname.lower().endswith((".xlsx", ".xlsm")) or data[:2] == b"PK":
        import io
        from openpyxl import load_workbook
        names = [ws.title for ws in load_workbook(io.BytesIO(data), read_only=True).worksheets]
    known_p, known_n = _known_keys(s)
    added = inside = before = 0
    for i, rows in enumerate(sheets):
        head, body = _split_table(rows)
        if not body:
            continue
        body, d_in, d_before = _dedupe_rows(head, body, known_p, known_n)
        inside, before = inside + d_in, before + d_before
        if not body:
            continue
        kinds_ = _col_kinds(head, body)
        for r in body:  # الأوراق التالية في الملف نفسه تقارن بما أُضيف من الأوراق السابقة
            ps, nm = _row_keys(head, r, kinds_)
            known_p |= ps
            if nm and not ps:
                known_n.add(nm)
        added += len(body)
        al = AdminList(name=fname[:200], sheet=(names[i] if i < len(names) else "")[:100], headers=head, rows=body,
                       note=(note or "").strip()[:500], uploaded_by=user.id)
        s.add(al)
        s.flush()
        first = first or al.id
        made += 1
    audit(s, user, "import", user, kind="admin_list", file=fname[:100], sheets=made, added=added,
          dup_inside=inside, dup_existing=before)
    dup_msg = (f" وتُرك {inside + before} صف مكرر ({before} موجود سابقًا في القوائم أو عملاء المنصة، و{inside} مكرر داخل الملف)."
               if inside or before else " لا يوجد تكرار.")
    if not made:
        flash(request, f"«{fname}»: لم يُضف شيء — كل الصفوف مكررة أو الملف فارغ." + (dup_msg if inside or before else ""), "err")
        return back("/admin-lists")
    flash(request, f"«{fname}»: أُضيف {added} عميل جديد في {made} {'ورقة' if made == 1 else 'أوراق'}." + dup_msg)
    return back(f"/admin-lists?lid={first}")


@app.post("/admin-lists/{lid}/delete")
def admin_lists_delete(lid: int, request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..auth import audit
    from ..models import AdminList, AdminListAssignment, AdminListContact
    al = s.get(AdminList, lid)
    if al:
        n = len(al.rows or [])
        for model in (AdminListContact, AdminListAssignment):
            for x in s.scalars(select(model).where(model.list_id == lid)):
                s.delete(x)
        s.flush()
        s.delete(al)
        audit(s, user, "admin_list_delete", None, file=al.name[:100], rows=n)
        flash(request, f"حُذفت القائمة «{al.name}» ({n} صف) مع إسناداتها وحالات التواصل.")
    return back("/admin-lists")


@app.post("/admin-lists/{lid}/verify")
def admin_lists_verify(lid: int, request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    """اختياري: إرسال صفوف القائمة إلى «عملاء عشوائيون» ثم التحقق — القائمة الأصلية تبقى كما هي."""
    from .. import prospects as P
    from ..models import AdminList, ProspectPool
    al = s.get(AdminList, lid)
    if al is None:
        raise HTTPException(404)
    m = P._map_headers(al.headers or [])
    if "name" not in m:
        m = P._guess_columns(al.rows or [])
    n = 0
    for r in al.rows or []:
        get = lambda k: (r[m[k]] if k in m and m[k] < len(r) else "")  # noqa: E731
        if not get("name"):
            continue
        s.add(ProspectPool(file_name=al.name[:200], license_note=f"قائمة عملاء إدارية #{al.id}", kind="random",
                           status="queued", row={k: get(k) for k in P.COLS}, uploaded_by=user.id))
        n += 1
    al.sent_to_verify_at = now_utc()
    flash(request, f"أُرسل {n} صفًا للتحقق — تظهر نتيجتها في «العملاء المحتملون». القائمة الإدارية بقيت كما هي."
          if n else "لم أتعرف على عمود الاسم في هذه القائمة.", "ok" if n else "err")
    return back(f"/admin-lists?lid={lid}")


@app.get("/portal/lists/{lid}.xlsx")
def portal_lists_xlsx(lid: int, user: User = Depends(staff_user), s=Depends(get_db, scope="function")):
    _require(user, "export")
    return admin_lists_xlsx(lid, user, s)


@app.get("/admin-lists/{lid}.xlsx")
def admin_lists_xlsx(lid: int, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..models import AdminList
    from ..xlsx import response, workbook
    from ..models import AdminListContact
    al = s.get(AdminList, lid)
    if al is None:
        raise HTTPException(404)
    cmap = {x.row_idx: x for x in s.scalars(select(AdminListContact).where(AdminListContact.list_id == lid))}
    rows = []
    for i, r in enumerate(al.rows or []):
        x = cmap.get(i)
        rows.append([_cell(c) for c in r] + (["نعم", "رد" if x.status == "replied" else ("لم يرد" if x.status == "no_answer" else LIST_STATUS.get(x.status, "")),
                                              x.by_name, fmt(x.at), x.note] if x else ["لا", "", "", "", ""]))
    head = list(al.headers or []) + ["تم التواصل؟", "هل رد؟", "الموظف", "وقت التواصل", "ملاحظة"]
    return response(workbook([((al.sheet or "القائمة")[:31], head, rows)]), f"admin-list-{lid}.xlsx")


# ---------------------------------------------------------------- عملاء عشوائيون (قوائم غير متحقق منها)

def _source_note(user, kind: str, url: str, note: str) -> str:
    """مصدر الملف اختياري: «من جهازي» افتراضيًا، أو رابط، مع ملاحظة إن كُتبت."""
    url, note = (url or "").strip(), (note or "").strip()
    if kind == "url" and url:
        base = url
    else:
        base = f"ملف من جهاز {user.name}"
    return (base + (f" — {note}" if note else ""))[:500]

def _random_q(q: str, status: str):
    from ..models import ProspectPool
    qq = select(ProspectPool).where(ProspectPool.kind == "random")
    if status:
        qq = qq.where(ProspectPool.status == status)
    if q:
        from sqlalchemy import cast, String as _S
        qq = qq.where(cast(ProspectPool.row, _S).like(f"%{q}%") | ProspectPool.file_name.like(f"%{q}%"))
    return qq


@app.get("/random-leads", response_class=HTMLResponse)
def random_leads(request: Request, q: str = "", status: str = "random", page: int = 1,
                 user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..models import ProspectPool
    qq = _random_q(q, status)
    total = s.scalar(select(func.count()).select_from(qq.subquery())) or 0
    rows = list(s.scalars(qq.order_by(ProspectPool.id).offset((page - 1) * 100).limit(100)))
    counts = {k: s.scalar(select(func.count(ProspectPool.id)).where(ProspectPool.kind == "random", ProspectPool.status == k)) or 0
              for k in ("random", "queued", "done")}
    files = list(s.execute(select(ProspectPool.file_name, ProspectPool.license_note, func.count(ProspectPool.id))
                           .where(ProspectPool.kind == "random").group_by(ProspectPool.file_name, ProspectPool.license_note)))
    return render(request, "random_leads.html", user, s, rows=rows, total=total, q=q, status=status, page=page,
                  counts=counts, files=files, qs=str(request.query_params))


@app.post("/random-leads/upload")
async def random_leads_upload(request: Request, file: UploadFile = File(...), source_note: str = Form(""),
                              src_kind: str = Form("device"), src_url: str = Form(""),
                              user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from .. import prospects as P
    from ..auth import audit
    data = await file.read()
    if len(data) > 40 * 1024 * 1024:
        flash(request, "الملف أكبر من ٤٠ ميغابايت — قسّمه.", "err")
        return back("/random-leads")
    fname = file.filename or "list.csv"
    try:
        n, cols = P.queue_upload(s, user, fname, data, _source_note(user, src_kind, src_url, source_note), kind="random")
    except P.UploadError as e:
        flash(request, f"«{fname}»: {e}", "err")
        return back("/random-leads")
    except Exception as e:  # noqa: BLE001
        log.warning("random upload failed: %s", type(e).__name__)
        flash(request, f"«{fname}»: تعذّرت قراءة الملف ({type(e).__name__}). احفظه بصيغة xlsx أو CSV وأعد رفعه.", "err")
        return back("/random-leads")
    if not n:
        flash(request, f"«{fname}»: قُرئ الملف لكن لم أجد أسطرًا فيها اسم منشأة مع هاتف أو بريد. تأكد أن فيه عمودًا للاسم "
                       "(مثل «الاسم» أو «اسم الشركة») وعمودًا للهاتف أو البريد.", "err")
        return back("/random-leads")
    audit(s, user, "import", user, kind="random_leads", rows=n, file=(file.filename or "")[:100])
    flash(request, f"«{fname}»: أُضيف {n} سجلًا إلى «عملاء عشوائيون». لم يُتحقق منها بعد — انقلها للتحقق لتدخل «العملاء المحتملون».")
    return back("/random-leads")


@app.post("/random-leads/verify")
async def random_leads_verify(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    """نقل السجلات المحددة (أو كل نتائج البحث) إلى طابور التحقق: تكرار ← موقع المنشأة ← أولوية."""
    from ..models import ProspectPool
    form = await request.form()
    ids = [int(x) for x in form.getlist("ids") if str(x).isdigit()]
    if form.get("all"):
        ids = [p.id for p in s.scalars(_random_q(form.get("q") or "", "random"))]
    n = 0
    for p in s.scalars(select(ProspectPool).where(ProspectPool.id.in_(ids or [0]), ProspectPool.status == "random")):
        p.status, n = "queued", n + 1
    flash(request, f"نُقل {n} سجلًا للتحقق. تُعالج في الدفعة التالية من «العملاء المحتملون» (أو اضغط «تشغيل دفعة» هناك).")
    return back("/random-leads")


@app.get("/random-leads.xlsx")
def random_leads_xlsx(request: Request, q: str = "", status: str = "", user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..xlsx import response, workbook
    st = {"random": "لم يُتحقق منها", "queued": "في طابور التحقق", "done": "عولجت"}
    rows = [[p.row.get("name", ""), p.row.get("phone", ""), p.row.get("email", ""), p.row.get("city", ""), p.row.get("activity", ""),
             p.row.get("website", ""), p.file_name, p.license_note, st.get(p.status, p.status), p.result or ""]
            for p in s.scalars(_random_q(q, status))]
    head = ["الاسم", "الهاتف", "البريد", "المدينة", "النشاط", "الموقع", "الملف", "مصدر القائمة", "الحالة", "نتيجة التحقق"]
    return response(workbook([("عملاء عشوائيون", head, rows)]), "random-leads.xlsx")


@app.post("/prospects/auto")
def prospects_auto(request: Request, enabled: str = Form(""), time_: str = Form("05:30", alias="time"),
                   target: int = Form(1000), google_budget_usd: float = Form(10.0),
                   user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from .. import prospects as P
    if not re.fullmatch(r"\d{2}:\d{2}", time_ or ""):
        time_ = "05:30"
    P.set_auto(s, enabled=bool(enabled), time=time_, target=max(10, min(int(target), 5000)),
               google_budget_usd=max(0.0, min(float(google_budget_usd), 500.0)))
    from ..goal import set_goal
    set_goal(s, max(1, min(int(target), 5000)))
    cfg = P.get_auto(s)
    flash(request, (f"التشغيل اليومي مفعّل الساعة {cfg['time']} بتوقيت الرياض — الهدف {cfg['target']} منشأة، "
                    f"وميزانية خرائط Google ${cfg['google_budget_usd']:.2f} يوميًا.") if cfg["enabled"] else "التشغيل اليومي متوقف.")
    return back("/prospects")


@app.post("/prospects/stop")
def prospects_stop(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..models import ProspectRun
    from ..auth import audit
    for r in s.scalars(select(ProspectRun).where(ProspectRun.status.in_(["pending", "running"]))):
        r.status = "stopped"
        audit(s, user, "prospects_stop", None, batch=r.id)
    flash(request, "أُوقفت الدفعة. ما جُمع يبقى في القائمة.")
    return back("/prospects")


@app.post("/companies/{cid}/enrich")
def company_enrich_now(cid: int, request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    """يقدّم العميل في طابور إعادة البحث عن الهاتف/البريد (ينفذه العامل خلال ١٠ دقائق)."""
    c = s.get(Company, cid)
    if c is None:
        raise HTTPException(404)
    if c.data_status == "incomplete":
        c.retry_enrich_at, c.enrich_attempts = None, 0
        flash(request, "سيبحث الخادم عن الهاتف والبريد لهذا العميل خلال ١٠ دقائق؛ حدّث الصفحة بعدها.")
    return back(f"/companies/{cid}")


# ---------------------------------------------------------------- الفئات المستهدفة

@app.get("/targets", response_class=HTMLResponse)
def targets(request: Request, user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    camps = list(s.scalars(select(Campaign).where(func.coalesce(Campaign.kind, "") != "social")
                           .order_by(Campaign.id.desc())))
    today = riyadh_today()
    progress = {}
    for c in camps:
        for cat in c.categories:
            progress[cat.id] = s.scalar(select(func.count(Company.id)).where(
                Company.category_id == cat.id, Company.counted_on == today, Company.data_status == "complete")) or 0
    return render(request, "targets.html", user, s, camps=camps, progress=progress,
                  sched=jobs.get_setting("schedule", jobs.DEFAULT_SCHEDULE))


@app.post("/targets/parse", response_class=HTMLResponse)
def targets_parse(request: Request, text: str = Form(...), daily_target: int = Form(400),
                  user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    parsed = parse_request(text, daily_target)
    offers = list(s.scalars(select(Offer).order_by(Offer.id)))
    return render(request, "target_review.html", user, s, parsed=parsed, text=text, offers=offers, camp=None,
                  **_social_ctx(s, None, user))


def _split(v: str) -> list[str]:
    return [x.strip() for x in (v or "").replace("،", ",").replace("\n", ",").split(",") if x.strip()]


def _save_categories(s, camp: Campaign, form) -> None:
    n = int(form.get("cat_count", 0))
    keep_ids = set()
    for i in range(n):
        if form.get(f"cat_{i}_delete"):
            continue
        if not form.get(f"cat_{i}_id") and not (form.get(f"cat_{i}_label") or "").strip():
            continue  # خانة «إضافة فئة جديدة» فارغة
        cid = form.get(f"cat_{i}_id")
        cat = s.get(Category, int(cid)) if cid else None
        if cat is None:
            cat = Category(campaign_id=camp.id, sector_key=form.get(f"cat_{i}_sector_key") or "custom")
            s.add(cat)
        cat.label = form.get(f"cat_{i}_label") or cat.sector_key
        cat.sector_key = form.get(f"cat_{i}_sector_key") or cat.sector_key
        cat.cities = _split(form.get(f"cat_{i}_cities", ""))
        cat.keywords_ar = _split(form.get(f"cat_{i}_keywords_ar", ""))
        cat.keywords_en = _split(form.get(f"cat_{i}_keywords_en", ""))
        cat.priority_signals = _split(form.get(f"cat_{i}_signals", ""))
        cat.priority = int(form.get(f"cat_{i}_priority") or i + 1)
        cat.quota = max(int(form.get(f"cat_{i}_quota") or 0), 0)
        cat.active = form.get(f"cat_{i}_active") == "on"
        cat.is_experiment = form.get(f"cat_{i}_experiment") == "on"
        oid = form.get(f"cat_{i}_offer_id")
        cat.offer_id = int(oid) if oid else None
        s.flush()
        keep_ids.add(cat.id)
    for cat in list(camp.categories):
        if cat.id not in keep_ids:
            s.delete(cat)
    s.flush()
    s.refresh(camp)
    camp.daily_target = sum(c.quota for c in camp.categories if c.active)


def _save_campaign_fields(camp: Campaign, form) -> None:
    camp.name = form.get("name") or camp.name
    camp.exclusions = _split(form.get("exclusions", ""))
    camp.exclude_existing_customers = form.get("exclude_existing_customers") == "on"
    camp.allow_backfill = form.get("allow_backfill") == "on"
    camp.send_enabled = form.get("send_enabled") == "on"
    camp.send_days = [int(x) for x in form.getlist("send_days")] if hasattr(form, "getlist") else camp.send_days
    camp.send_start_hour = int(form.get("send_start_hour") or 9)
    camp.send_end_hour = int(form.get("send_end_hour") or 16)
    camp.daily_send_cap = int(form.get("daily_send_cap") or 150)
    camp.followup_days = int(form.get("followup_days") or 0)
    camp.test_recipient = normalize_email(form.get("test_recipient")) or None
    if "target_place" in form:
        camp.target_place = (form.get("target_place") or "").strip()[:200] or None
    if form.get("social_present"):
        from ..campaign_sources import SOCIAL_SOURCES
        picked = form.getlist("social_sources") if hasattr(form, "getlist") else []
        camp.social_sources = [k for k in SOCIAL_SOURCES if k in picked]


@app.post("/targets/save")
async def targets_save(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    form = await request.form()
    camp = Campaign(name=form.get("name") or "حملة جديدة", request_text=form.get("request_text", ""),
                    created_by=user.id, status="draft")
    s.add(camp)
    s.flush()
    _save_campaign_fields(camp, form)
    _save_categories(s, camp, form)
    flash(request, "حُفظت الحملة كمسودة. راجع العروض ثم اعتمدها لتبدأ العمل اليومي.")
    return back(f"/targets/{camp.id}")


@app.get("/targets/{cid}", response_class=HTMLResponse)
def target_edit(cid: int, request: Request, user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    camp = s.get(Campaign, cid) or _404()
    offers = list(s.scalars(select(Offer).order_by(Offer.id)))
    parsed = {"name": camp.name, "exclusions": camp.exclusions, "categories": [
        {"id": c.id, "sector_key": c.sector_key, "label": c.label, "cities": c.cities, "keywords_ar": c.keywords_ar,
         "keywords_en": c.keywords_en, "priority": c.priority, "priority_signals": c.priority_signals,
         "quota": c.quota, "active": c.active, "offer_id": c.offer_id, "is_experiment": c.is_experiment}
        for c in camp.categories],
        "exclude_existing_customers": camp.exclude_existing_customers}
    runs = list(s.scalars(select(DiscoveryRun).where(DiscoveryRun.campaign_id == cid)
                          .order_by(DiscoveryRun.id.desc()).limit(10)))
    return render(request, "target_review.html", user, s, parsed=parsed, text=camp.request_text, offers=offers,
                  camp=camp, runs=runs, **_social_ctx(s, camp, user, request.query_params.get("src", "")))


def _social_ctx(s, camp, user, src: str = "") -> dict:
    """قسم «مواقع التواصل الاجتماعي»: ملفات كل مصدر ومعاينتها، وعملاء الحملة مع فلتر «مصدر العميل»."""
    from ..campaign_sources import SOCIAL_SOURCES, campaign_leads, mark_counts, marks_for, view
    from ..models import CampaignSourceFile
    can = user.role in ("admin", "manager")
    files: dict[str, list] = {}
    if camp is not None and can:
        for f in s.scalars(select(CampaignSourceFile).where(CampaignSourceFile.campaign_id == camp.id)
                           .order_by(CampaignSourceFile.id)):
            files.setdefault(f.source_key, []).append({"f": f, "v": view(f, limit=200, marks=marks_for(s, f.id)),
                                                       "mc": mark_counts(s, f.id)})
    leads = campaign_leads(s, camp.id, src if src in SOCIAL_SOURCES else "") if camp is not None and can else []
    all_n = len(campaign_leads(s, camp.id)) if camp is not None and can else 0
    owners = {u.id: u.name for u in s.scalars(select(User))} if leads else {}
    return {"SOCIAL": SOCIAL_SOURCES, "social_files": files, "lead_owners": owners, "social_can": can, "leads": leads, "leads_all": all_n,
            "lead_src": src if src in SOCIAL_SOURCES else "", "place_options": list(CITIES),
            "staged_n": sum(1 for v in files.values() for x in v if x["f"].status == "staged")}


def _social_home(s) -> Campaign:
    """الحاوية المستقلة لصفحة «مواقع التواصل الاجتماعي» (لا تظهر في الحملات ولا تعمل يوميًا)."""
    camp = s.scalar(select(Campaign).where(Campaign.kind == "social").order_by(Campaign.id).limit(1))
    if camp is None:
        camp = Campaign(name="مواقع التواصل الاجتماعي", kind="social", status="draft", daily_target=0)
        s.add(camp)
        s.flush()
    return camp


@app.get("/social", response_class=HTMLResponse)
def social_page(request: Request, c: int = 0, src: str = "", user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    home = _social_home(s)
    camp = s.get(Campaign, c) if c else home
    camp = camp or home
    camps = list(s.scalars(select(Campaign).where(func.coalesce(Campaign.kind, "") != "social")
                           .order_by(Campaign.id.desc())))
    return render(request, "social.html", user, s, camp=camp, home=home, camps=camps, **_social_ctx(s, camp, user, src))


@app.post("/social/settings")
async def social_settings(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..campaign_sources import SOCIAL_SOURCES
    form = await request.form()
    camp = s.get(Campaign, int(form.get("cid") or 0)) or _social_home(s)
    camp.target_place = (form.get("target_place") or "").strip()[:200] or None
    picked = form.getlist("social_sources")
    camp.social_sources = [k for k in SOCIAL_SOURCES if k in picked]
    flash(request, "حُفظ المكان المستهدف والمصادر المختارة")
    return back(f"/social?c={camp.id}")


@app.post("/targets/{cid}/social/upload")
async def social_upload(cid: int, request: Request, source: str = Form(...), file: UploadFile = File(...),
                        replace_id: int = Form(0), target_place: str = Form(""),
                        user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..campaign_sources import SOCIAL_SOURCES, parse_file
    from ..models import CampaignSourceFile
    from ..prospects import UploadError
    camp = s.get(Campaign, cid) or _404()
    if source not in SOCIAL_SOURCES:
        raise HTTPException(400)
    data = await file.read()
    name = (file.filename or "ملف").strip()[:200]
    if not data:
        flash(request, "اختر ملف Excel أولًا", "err")
        return back(f"/social?c={cid}#src-{source}")
    try:
        headers, rows, cols = parse_file(name, data)
    except UploadError as e:
        flash(request, f"تعذّر قراءة «{name}»: {e}", "err")
        return back(f"/social?c={cid}#src-{source}")
    if target_place.strip():
        camp.target_place = target_place.strip()[:200]
    picked = list(camp.social_sources or [])
    if source not in picked:
        camp.social_sources = [k for k in SOCIAL_SOURCES if k in picked + [source]]
    old = s.get(CampaignSourceFile, replace_id) if replace_id else None
    if old is not None and old.campaign_id == cid and old.status == "staged":
        from ..models import CampaignSourceMark
        for m in s.scalars(select(CampaignSourceMark).where(CampaignSourceMark.file_id == old.id)):
            s.delete(m)
        s.flush()
        s.delete(old)
    s.add(CampaignSourceFile(campaign_id=cid, source_key=source, place=camp.target_place or "", file_name=name,
                             headers=headers, rows=rows, cols=cols, uploaded_by=user.id))
    flash(request, f"رُفع «{name}» أمام {SOCIAL_SOURCES[source]}: {len(rows)} عميل للمعاينة. راجع الأسماء والأرقام "
                   "ثم اضغط «اعتماد واستيراد العملاء».")
    return back(f"/social?c={cid}&open={source}#src-{source}")


@app.post("/targets/{cid}/social/{fid}/delete")
def social_delete(cid: int, fid: int, request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..models import CampaignSourceFile
    f = s.get(CampaignSourceFile, fid)
    if f is None or f.campaign_id != cid:
        _404()
    from ..models import CampaignLead, CampaignSourceMark
    for m in s.scalars(select(CampaignSourceMark).where(CampaignSourceMark.file_id == f.id)):
        s.delete(m)
    removed = 0
    for lead in s.scalars(select(CampaignLead).where(CampaignLead.file_id == f.id)):
        s.delete(lead)
        removed += 1
    s.flush()
    name, key = f.file_name, f.source_key
    s.delete(f)
    flash(request, f"حُذف «{name}»" + (f" وأُزيل ربط {removed} عميل بمصدره في هذه الصفحة (سجلات العملاء وتواصلهم باقية في المنصة)"
                                      if removed else ""))
    return back(f"/social?c={cid}#src-{key}")


@app.post("/targets/{cid}/social/import")
def social_import(cid: int, request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..campaign_sources import SOCIAL_SOURCES, import_campaign
    camp = s.get(Campaign, cid) or _404()
    done = import_campaign(s, camp, user.id)
    if not done:
        flash(request, "لا توجد ملفات بانتظار الاستيراد", "err")
    else:
        flash(request, "استُورد العملاء: " + " — ".join(
            f"{SOCIAL_SOURCES.get(f.source_key, f.source_key)} «{f.file_name}»: {st['new']} جديد، {st['duplicate']} مكرر، "
            f"{st['failed']} فشل" for f, st in done))
    return back(f"/social?c={cid}#social")


@app.post("/targets/{cid}/social/{fid}/mark")
def social_mark(cid: int, fid: int, request: Request, row: int = Form(...), field: str = Form(...), value: str = Form(""),
                user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    """«تم التواصل؟» و«مهتم؟» أمام كل عميل في الملف."""
    from ..campaign_sources import CONTACT_CHOICES, INTEREST_CHOICES
    from ..models import CampaignSourceFile, CampaignSourceMark
    f = s.get(CampaignSourceFile, fid)
    if f is None or f.campaign_id != cid or not (0 <= row < len(f.rows or [])):
        _404()
    choices = {"contacted": CONTACT_CHOICES, "interest": INTEREST_CHOICES}.get(field)
    if choices is None or (value and value not in choices):
        raise HTTPException(400)
    m = s.scalar(select(CampaignSourceMark).where(CampaignSourceMark.file_id == fid, CampaignSourceMark.row_idx == row))
    if m is None:
        m = CampaignSourceMark(file_id=fid, row_idx=row)
        s.add(m)
    setattr(m, field, value or None)
    if field == "interest" and value and not m.contacted:
        m.contacted = "yes"  # من عُرف اهتمامه فقد تُوصل معه
    m.by_id, m.by_name, m.at = user.id, user.name, now_utc()
    s.flush()
    if request.headers.get("x-requested-with") == "fetch":
        return JSONResponse({"ok": True, "contacted": m.contacted or "", "interest": m.interest or "", "by": user.name})
    return back(f"/social?c={cid}&open={f.source_key}#src-{f.source_key}")


@app.get("/targets/{cid}/social/{fid}", response_class=HTMLResponse)
def social_file(cid: int, fid: int, request: Request, page: int = 1, user: User = Depends(require_manager),
                s=Depends(get_db, scope="function")):
    from ..campaign_sources import SOCIAL_SOURCES, view
    from ..models import CampaignSourceFile
    camp = s.get(Campaign, cid) or _404()
    f = s.get(CampaignSourceFile, fid)
    if f is None or f.campaign_id != cid:
        _404()
    per = 200
    page = max(1, page)
    from ..campaign_sources import marks_for
    v = view(f, limit=per, offset=(page - 1) * per, marks=marks_for(s, f.id))
    return render(request, "social_file.html", user, s, camp=camp, f=f, v=v, page=page,
                  pages=max(1, -(-v["total"] // per)), SOCIAL=SOCIAL_SOURCES)


@app.post("/targets/{cid}")
async def target_update(cid: int, request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    camp = s.get(Campaign, cid) or _404()
    form = await request.form()
    _save_campaign_fields(camp, form)
    _save_categories(s, camp, form)
    flash(request, "حُفظت التعديلات")
    return back(f"/targets/{cid}")


@app.post("/targets/{cid}/status")
def target_status(cid: int, request: Request, action: str = Form(...), user: User = Depends(require_manager),
                  s=Depends(get_db, scope="function")):
    camp = s.get(Campaign, cid) or _404()
    if action == "activate":
        missing = [c.label for c in camp.categories if c.active and c.offer_id and not c.offer.approved] \
            if settings.auto_outreach_enabled else []
        if missing:
            flash(request, "اعتمد العروض المرتبطة أولًا: " + "، ".join(missing), "err")
            return back(f"/targets/{cid}")
        camp.status, camp.approved_at = "active", now_utc()
        from ..campaign_sources import import_campaign
        done = import_campaign(s, camp, user.id)
        extra = (" واستُورد عملاء الملفات: " + "، ".join(f"«{f.file_name}» {st['new']} جديد/{st['duplicate']} مكرر/"
                                                       f"{st['failed']} فشل" for f, st in done)) if done else ""
        flash(request, "اعتُمدت الحملة وأصبحت نشطة. ستعمل يوميًا في الوقت المحدد." + extra)
    elif action == "pause":
        camp.status = "paused"
        flash(request, "أُوقفت الحملة مؤقتًا")
    return back(f"/targets/{cid}")


@app.post("/targets/{cid}/run")
def target_run(cid: int, request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    camp = s.get(Campaign, cid) or _404()
    if camp.status != "active":
        flash(request, "فعّل الحملة أولًا", "err")
        return back(f"/targets/{cid}")
    from ..discovery.runner import run_campaign_discovery
    _bg(run_campaign_discovery, cid)
    flash(request, "بدأ التشغيل في الخلفية على الخادم. تابع التقدم من سجل التشغيل.")
    return back("/runs")


@app.post("/schedule")
def save_schedule(request: Request, discovery_time: str = Form(...), daily_report_time: str = Form(...),
                  user: User = Depends(require_manager)):
    import re as _re
    ok = lambda t: bool(_re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", (t or "").strip()))
    if not (ok(discovery_time) and ok(daily_report_time)):
        flash(request, "صيغة الوقت غير صحيحة. استخدم HH:MM بنظام ٢٤ ساعة (مثل 06:30).")
        return back("/targets")
    jobs.put_setting("schedule", {"discovery_time": discovery_time.strip(), "daily_report_time": daily_report_time.strip()})
    flash(request, f"سيعمل الاكتشاف يوميًا الساعة {discovery_time} بتوقيت الرياض")
    return back("/targets")


# ---------------------------------------------------------------- البحث عن العملاء (الأداة الرئيسية للمرحلة الحالية)

@app.get("/prospecting", response_class=HTMLResponse)
def prospecting_page(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from .. import prospecting as P
    st = P.status(s)
    from .. import geo
    from ..health import search_status
    return render(request, "prospecting.html", user, s, st=st, ACTIVITIES=P.ACTIVITIES, DIR_SECTORS=P.SECTORS,
                  health=search_status(s),
                  GEO=geo, GEO_REGIONS=geo.REGIONS, GEO_PLACES=geo.PLACES,
                  MAIN_CITIES=P.MAIN_CITIES,
                  REGIONS=list(P.REGIONS.keys()), ai_ready=settings.ai_enabled,
                  sources={"وكيل البحث (Claude: بحث الويب وقراءة الصفحات)": settings.ai_enabled,
                           "خرائط Google (GOOGLE_PLACES_API_KEY)": bool(settings.google_places_api_key),
                           "بحث Brave (BRAVE_SEARCH_API_KEY)": bool(settings.brave_search_api_key)})


def _scope_from_form(form) -> dict:
    """النطاق من النموذج: «جميع مناطق المملكة»، أو مناطق كاملة (مع استثناءات) + مدن محددة + أسماء مكتوبة من الدليل."""
    from .. import geo
    from ..prospecting import ScopeError
    if form.get("scope_mode") == "all":
        return {"all": True, "regions": [], "places": [], "exclude": []}
    regions = [r for r in form.getlist("regions") if r in geo.REGIONS]
    checked = {p for p in form.getlist("places") if p in geo.PLACES}
    # منطقة محددة كاملة؛ وإن أُرسلت بعض مدنها فقط فالبقية استثناء («اختيار جزئي»)
    exclude = [p for r in regions if any(x in checked for x in geo.REGIONS[r]["places"])
               for p in geo.REGIONS[r]["places"] if p not in checked]
    places = [p for p in checked if geo.PLACES[p]["region"] not in regions]
    for raw in (form.get("extra_cities") or "").replace("،", ",").split(","):
        raw = raw.strip()
        if not raw:
            continue
        name, _, reg = raw.partition(" — ")
        hits = geo.matches(name)
        if reg:
            hits = [h for h in hits if geo.REGIONS[geo.PLACES[h]["region"]]["ar"] == reg.strip()]
        if not hits:
            raise ScopeError(f"«{raw}» غير موجود في دليل الأماكن — اختره من القائمة المقترحة")
        if len(set(hits)) > 1:
            raise ScopeError(f"«{name}» يطابق أكثر من مكان: " + "، ".join(geo.label(h, True) for h in hits) +
                             " — اختر المقصود من القائمة")
        if hits[0] not in places and geo.PLACES[hits[0]]["region"] not in regions:
            places.append(hits[0])
        if hits[0] in exclude:
            exclude.remove(hits[0])
    return {"all": False, "regions": regions, "places": places, "exclude": exclude}


@app.post("/prospecting")
async def prospecting_save(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from .. import prospecting as P
    from ..auth import audit
    form = await request.form()
    try:
        scope = _scope_from_form(form)
        camp = P.save_config(s, scope=scope, activities=list(form.getlist("activities")),
                             all_activities=bool(form.get("all_activities")),
                             daily_target=int(form.get("daily_target") or 400), scheduled=bool(form.get("scheduled")),
                             time=(form.get("time") or "06:00")[:5], user_id=user.id)
    except P.ScopeError as e:
        flash(request, str(e), "err")
        return back("/prospecting")
    audit(s, user, "prospecting_config", user, after=P.get_config(s))
    msg = f"حُفظ الإعداد: الهدف {camp.daily_target} منشأة يوميًا. "
    msg += (f"التشغيل اليومي مفعّل الساعة {P.get_config(s)['time']} بتوقيت الرياض ويعمل على الخادم ولو أُغلقت اللوحة."
            if camp.status == "active" else "التشغيل اليومي متوقف؛ يمكنك البحث الآن يدويًا.")
    if form.get("run_now"):
        s.flush()
        n = int(form.get("batch") or 0) or None
        P.request_run(s, camp.id, n, user.id)
        msg += " وبدأ البحث الآن على الخادم (يلتقطه خلال دقيقة)."
    flash(request, msg)
    return back("/prospecting")


@app.post("/prospecting/run")
def prospecting_run(request: Request, batch: int = Form(0), user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from .. import prospecting as P
    from ..goal import set_stopped
    cfg = P.get_config(s)
    if not cfg.get("campaign_id"):
        flash(request, "احفظ الإعداد أولًا", "err")
        return back("/prospecting")
    set_stopped(s, False, by=user.email)  # «ابحث الآن» يرفع الإيقاف اليدوي السابق
    req = P.request_run(s, cfg["campaign_id"], batch or None, user.id)
    flash(request, "بدأ البحث على الخادم؛ تظهر النتائج تباعًا في «عملاء اليوم»." if req.get("by") == user.id and
          req.get("state") == "pending" else "يوجد بحث قيد التشغيل بالفعل.")
    return back("/prospecting")


# ---------------------------------------------------------------- الشركات

def _companies_query(user, status, q, city, sector, source, operator, signals, kind, owner, contact="", found=""):
    """استعلام قائمة الشركات بالفلاتر — نفسه للصفحة ولملف Excel ولأرقام بطاقات لوحة التحكم."""
    from ..models import CompanySignal
    qq = scope_companies(select(Company), user).where(Company.data_status == status)
    if found == "today":  # عملاء جدد اليوم = تعريف الهدف الموحّد (جوال سعودي + بريد برابط إثبات، بلا عملاء حاليين ولا تجريبي)
        from ..goal import counted_filter
        qq = qq.where(*counted_filter(riyadh_today()))
    if contact:
        qq = qq.where(Company.contact_status == contact)
    if kind == "test":
        qq = qq.where(Company.is_test.is_(True))
    elif kind == "real":
        qq = qq.where(Company.is_test.is_(False))
    if owner == "none":
        qq = qq.where(Company.owner_id.is_(None))
    elif owner.isdigit():
        qq = qq.where(Company.owner_id == int(owner))
    if source:
        qq = qq.where(Company.lead_source.like(f"{source}%"))
    if operator:
        qq = qq.where(Company.operator_status == operator)
    if signals:
        qq = qq.where(Company.id.in_(select(CompanySignal.company_id)))
    if q:
        from ..models import Contact as _Ct
        qq = qq.where(Company.name.like(f"%{q}%") | Company.domain.like(f"%{q}%") | Company.activity.like(f"%{q}%") |
                      Company.id.in_(select(_Ct.company_id).where(_Ct.value.like(f"%{q.strip().lower()}%"))))
    if city:
        qq = qq.where(Company.city == city)
    if sector:
        qq = qq.where(Company.sector_key == sector)
    return qq


@app.get("/companies", response_class=HTMLResponse)
def companies(request: Request, status: str = "complete", q: str = "", city: str = "", sector: str = "",
              page: int = 1, source: str = "", operator: str = "", signals: str = "", kind: str = "",
              owner: str = "", contact: str = "", found: str = "", user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    from ..models import CompanySignal
    from sqlalchemy.orm import selectinload, joinedload
    qq = _companies_query(user, status, q, city, sector, source, operator, signals, kind, owner, contact, found)
    total = s.scalar(select(func.count()).select_from(qq.subquery())) or 0
    # تحميل مُسبق للعلاقات لإلغاء استعلامات N+1 (كانت ~300-400 استعلام/صفحة)
    qq = qq.options(selectinload(Company.contacts), selectinload(Company.sources),
                    joinedload(Company.owner), joinedload(Company.campaign), joinedload(Company.category))
    rows = list(s.scalars(qq.order_by(Company.first_found_at.desc()).offset((page - 1) * 50).limit(50)))
    counts = {st: s.scalar(scope_companies(select(func.count(Company.id)), user).where(Company.data_status == st)) or 0
              for st in ("complete", "incomplete")}
    from ..companies import missing_fields
    from ..leads import source_label
    sig = {cid: n for cid, n in s.execute(select(CompanySignal.company_id, func.count(CompanySignal.id))
                                          .where(CompanySignal.company_id.in_([r.id for r in rows]))
                                          .group_by(CompanySignal.company_id))}
    return render(request, "companies.html", user, s, rows=rows, status=status, q=q, city=city, sector=sector,
                  total=total, page=page, counts=counts, missing_fields=missing_fields, source=source,
                  operator=operator, signals=signals, sig=sig, source_label=source_label, kind=kind, owner=owner,
                  contact=contact, found=found, qs=str(request.query_params), csum=_csum(s, rows),
                  staff=list(s.scalars(select(User).where(User.role == "rep").order_by(User.name))),
                  test_total=s.scalar(select(func.count(Company.id)).where(Company.is_test.is_(True))) or 0)


def _contact_ctx(s, c):
    from ..contact import STATUSES, UPDATE_CHOICES, history, summary
    from ..followup_log import RESULT_CHOICES, company_prefill
    return {"cs": summary(s, c), "chist": history(s, c.id), "STATUSES": STATUSES, "UPDATE_CHOICES": UPDATE_CHOICES,
            "owners": list(s.scalars(select(User).where(User.active.is_(True)).order_by(User.name))),
            "base": f"/companies/{c.id}", "fl_prefill": company_prefill(s, c), "FL_RESULTS": RESULT_CHOICES,
            "fl_token": secrets.token_hex(8)}


def _csum(s, companies_):
    from ..contact import summary
    return {c.id: summary(s, c) for c in companies_}


def _customer_row(s, c):
    """أعمدة العميل الأساسية + أعمدة التواصل الموحدة (لكل تقارير العملاء)."""
    from ..reports import STAGE_LABELS as _SL
    from ..xlsx import contact_cells
    ph, em = c.primary("phone"), c.primary("email")
    return ([c.name, c.activity, c.city, format_phone_display(ph.value) if ph else "", ph.source_url if ph else "",
             em.value if em else "", em.source_url if em else "", c.decision_unit or "", c.website or "",
             "مكتمل" if c.data_status == "complete" else "قيد الاستكمال", fmt(c.first_found_at)]
            + contact_cells(s, c))


CUSTOMER_HEADERS = ["المنشأة", "النشاط", "المدينة", "الهاتف", "مصدر الهاتف", "البريد", "مصدر البريد",
                    "جهة القرار (مسؤول الشركة)", "الموقع", "اكتمال البيانات", "تاريخ الجمع"]


def _contact_start(request, s, user, c, back_to):
    from ..contact import ContactBlocked, start_contact
    try:
        start_contact(s, c, user)
        flash(request, f"بدأت التواصل مع {c.name}. يظهر للزملاء «جارٍ التواصل بواسطة {user.name}». حدّث المتابعة بعد الاتصال.")
    except ContactBlocked as e:
        flash(request, str(e), "err")
    return back(back_to)


def _contact_update(request, s, user, c, form, back_to, owner_choices):
    from ..contact import ContactBlocked, update_followup
    status = form.get("status") or ""
    nxt = None
    if form.get("next_at"):
        try:
            nxt = riyadh_to_utc(datetime.fromisoformat(form.get("next_at")))
        except ValueError:
            flash(request, "موعد المتابعة غير صحيح", "err")
            return back(back_to)
    owner_id = int(form.get("next_owner") or 0) or None
    if owner_id and owner_id not in owner_choices:
        raise HTTPException(403, "لا يمكنك إسناد المتابعة لهذا الموظف")
    try:
        update_followup(s, c, user, status, form.get("note") or "", nxt, owner_id, bool(form.get("reached_dm")))
        flash(request, "حُفظت المتابعة وظهرت لكل الزملاء فورًا.")
    except (ContactBlocked, ValueError) as e:
        flash(request, str(e), "err")
    return back(back_to)


def _safe_back(request, default):
    from urllib.parse import urlparse as _up
    ref = request.headers.get("referer") or ""
    p = _up(ref)
    return (p.path + ("?" + p.query if p.query else "")) if p.path.startswith("/") and not p.path.startswith("//") else default


@app.post("/companies/{cid}/contact/start")
def company_contact_start(cid: int, request: Request, user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    c = s.get(Company, cid) or _404()
    return _contact_start(request, s, user, c, _safe_back(request, f"/companies/{cid}"))


@app.post("/companies/{cid}/contact/update")
async def company_contact_update(cid: int, request: Request, user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    c = s.get(Company, cid) or _404()
    form = await request.form()
    owners = {u.id for u in s.scalars(select(User).where(User.active.is_(True)))}
    return _contact_update(request, s, user, c, form, _safe_back(request, f"/companies/{cid}"), owners)


# ---------------------------------------------------------------- اكتشاف عملاء جدد (أدلة النقل والمقاولين والمصانع)

DISCOVER_DEFAULT = ["transport.freight", "transport.parcels", "transport.cold_chain", "construction.contractors",
                    "industry.food_factories", "industry.water_factories", "industry.building_material_factories"]


@app.get("/discover", response_class=HTMLResponse)
def discover_page(request: Request, run: Optional[int] = None, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from .. import directory as D, geo
    from ..activities import ACTIVITIES, SECTORS
    from ..models import DirectoryRun, LeadStub
    runs = list(s.scalars(select(DirectoryRun).order_by(DirectoryRun.id.desc()).limit(10)))
    cur = s.get(DirectoryRun, run) if run else (runs[0] if runs else None)
    stubs = list(s.scalars(select(LeadStub).where(LeadStub.run_id == cur.id).order_by(LeadStub.id))) if cur else []
    busy = any(r.status in ("pending", "running") for r in runs)
    rv = {}
    for r in runs:
        st = {k: v for k, v in (r.stats or {}).items() if not k.startswith("_") and isinstance(v, dict)}
        rv[r.id] = {"labels": "، ".join(D.SOURCES.get(x, {}).get("label", x) for x in (r.sources or [])),
                    **{f: sum(v.get(f, 0) for v in st.values()) for f in ("discovered", "complete", "incomplete",
                                                                        "duplicate", "existing_customer")},
                    "spent": (r.stats or {}).get("_spent", 0), "minutes": (r.stats or {}).get("_minutes")}
        rv[r.id]["new"] = rv[r.id]["discovered"] - rv[r.id]["duplicate"] - rv[r.id]["existing_customer"]
    from datetime import date as _date
    today_rows = D.daily_by_source(s)
    auto = D.get_auto(s)
    return render(request, "discover.html", user, s, sources=D.source_status(s), runs=runs, cur=cur, stubs=stubs, rv=rv,
                  today_rows=today_rows, auto=auto, google_key=bool(settings.google_places_api_key),
                  google_status=__import__("mandoob.google_live", fromlist=["x"]).get_status(s),
                  today_new_complete=sum(x["complete"] for x in today_rows if x["key"] != "prospecting"),
                  busy=busy, ACTIVITIES=ACTIVITIES, DIR_SECTORS=SECTORS, GEO_REGIONS=geo.REGIONS, GEO_PLACES=geo.PLACES,
                  stopped=__import__("mandoob.goal", fromlist=["x"]).is_stopped(s),
                  defaults=DISCOVER_DEFAULT, KIND={"works": ("ok", "يعمل"), "needs_key": ("warn", "يحتاج ربطًا (مفتاح)"),
                                                   "needs_file": ("warn", "ينتظر ملفًا"),
                                                   "blocked": ("err", "غير متاح آليًا من الخادم")})


@app.post("/discover/auto")
def discover_auto(request: Request, enabled: str = Form(""), time: str = Form("05:30"), target: int = Form(400),
                  budget: float = Form(20), region: str = Form(""), place: str = Form(""), activity: str = Form(""),
                  user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from .. import directory as D, geo
    from ..auth import audit
    # نطاق البحث المجدول: مدينة محددة > منطقة كاملة > كل المملكة (الافتراضي)
    if place and place in geo.PLACES:
        scope = {"all": False, "regions": [], "places": [place], "exclude": []}
        scope_label = geo.PLACES[place]["ar"]
    elif region and region in geo.REGIONS:
        scope = {"all": False, "regions": [region], "places": [], "exclude": []}
        scope_label = geo.REGIONS[region]["ar"] + " (كل المنطقة)"
    else:
        scope = {"all": True, "regions": [], "places": [], "exclude": []}
        scope_label = "كل مناطق المملكة"
    activities = [activity] if (activity and activity != "__all__") else "__all__"
    act_label = activity if activities != "__all__" else "كل الأنشطة"
    D.set_auto(s, enabled=bool(enabled), time=(time or "05:30")[:5], target_complete=max(1, min(target, 5000)),
               budget_usd=max(1.0, min(budget, 2000.0)), scope=scope, activities=activities)
    from ..goal import set_goal
    set_goal(s, max(1, min(target, 5000)), cost_cap_usd=max(1.0, min(budget, 2000.0)))  # الهدف وحد التكلفة الموحّدان
    v = D.get_auto(s)
    audit(s, user, "directory_auto", None, scope=scope_label, activity=act_label,
          **{k: v[k] for k in ("enabled", "time", "target_complete", "budget_usd")})
    flash(request, f"البحث اليومي التلقائي {'مفعّل' if v['enabled'] else 'متوقف'}: {v['time']} — "
                   f"النطاق: {scope_label} — النشاط: {act_label} — هدف {v['target_complete']} — ميزانية ${v['budget_usd']:.0f}")
    return back("/discover")


@app.post("/discover/probe")
def discover_probe(request: Request, user: User = Depends(require_manager)):
    from .. import directory as D
    _bg(D.probe_sources)
    flash(request, "بدأ فحص الوصول للمصادر من الخادم — حدّث الصفحة بعد نصف دقيقة.")
    return back("/discover")


def _scope_regions(form) -> dict:
    from .. import geo
    regs = [r for r in form.getlist("regions") if r in geo.REGIONS]
    if form.get("all_regions") or not regs:
        return {"all": True} if form.get("all_regions") else {"places": ["SA-01/riyadh", "SA-02/jeddah", "SA-04/dammam"]}
    return {"regions": regs}


@app.post("/discover/run")
async def discover_run(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from .. import directory as D
    from ..auth import audit
    from ..goal import set_stopped
    form = await request.form()
    set_stopped(s, False, by=user.email)  # «بدء البحث» يرفع الإيقاف اليدوي السابق
    halt_reason = getattr(__import__("mandoob.prospecting", fromlist=["x"]), "halt_reason", lambda: None)
    if halt_reason():
        flash(request, "البحث موقوف أو بلغ سقف الإنفاق اليومي: " + halt_reason(), "err")
        return back("/discover")
    sources = [x for x in form.getlist("sources") if x in D.SOURCES] or list(D.AUTO_SOURCES)
    budget = max(0.5, min(float(form.get("budget") or 5), 500))
    params = {"activities": list(form.getlist("activities")) or DISCOVER_DEFAULT, "scope": _scope_regions(form),
              "stage1_limit": max(5, min(int(form.get("limit") or 30), 2000))}
    r = D.request(s, sources=sources, params=params, budget=budget, user_id=user.id)
    audit(s, user, "directory_run", None, run=r.id, sources=sources, budget=budget, limit=params["stage1_limit"])
    flash(request, f"بدأت الدفعة #{r.id} على الخادم (يلتقطها العامل خلال دقيقة) — الميزانية ${budget:.2f}.")
    return back(f"/discover?run={r.id}")


@app.post("/search/stop")
def search_stop(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    """«إيقاف البحث» الموحّد: يوقف الاكتشاف والتنقيب الجاري والمجدول فورًا (قبل أي خطوة جمع)."""
    from ..goal import set_stopped
    from ..auth import audit
    from ..models import ProspectRun, DirectoryRun
    set_stopped(s, True, by=user.email)
    n = 0
    for r in s.scalars(select(ProspectRun).where(ProspectRun.status.in_(["pending", "running"]))):
        r.status = "stopped"; n += 1
    for r in s.scalars(select(DirectoryRun).where(DirectoryRun.status.in_(["pending", "running"]))):
        r.status = "stopped"; n += 1
    audit(s, user, "search_stop", None, stopped_runs=n)
    flash(request, f"أُوقف البحث. لن تبدأ دفعات جديدة ولن تكمل الجارية ({n} دفعة). اضغط «بدء البحث» لاستئنافه.")
    return back(_safe_referer(request))


@app.post("/search/resume")
def search_resume(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    """رفع «إيقاف البحث» اليدوي (لا يبدأ دفعة؛ استخدم «ابحث الآن» للبدء)."""
    from ..goal import set_stopped
    from ..auth import audit
    set_stopped(s, False, by=user.email)
    audit(s, user, "search_resume", None)
    flash(request, "رُفع الإيقاف اليدوي. ابدأ دفعة من «ابحث الآن» أو فعّل البحث المجدول.")
    return back(_safe_referer(request))


@app.get("/admin/classify-activities", response_class=HTMLResponse)
def classify_activities_page(request: Request, user: User = Depends(require_admin), s=Depends(get_db, scope="function")):
    """معاينة تصنيف النشاط آليًا من البيانات الموجودة (لا تغيّر شيئًا — إحصاء فقط)."""
    from .. import classify
    r = classify.backfill_missing_activities(s, apply=False)
    by = sorted(r["by_activity"].items(), key=lambda kv: kv[1], reverse=True)
    return render(request, "classify_activities.html", user, s, r=r, by_activity=by, applied=None)


@app.post("/admin/classify-activities", response_class=HTMLResponse)
def classify_activities_apply(request: Request, confirm: str = Form(""), user: User = Depends(require_admin),
                              s=Depends(get_db, scope="function")):
    """تطبيق التصنيف فعليًا (يتطلب تأكيدًا صريحًا من مدير المنصة)؛ فعل تصنيفي فقط، بلا شبكة وبلا تكلفة."""
    from .. import classify
    from ..auth import audit
    if confirm != "1":
        flash(request, "لم يُؤكَّد التطبيق.", "err")
        return back("/admin/classify-activities")
    r = classify.backfill_missing_activities(s, apply=True)
    audit(s, user, "classify_activities_apply", None, applied=r["applied"], classifiable=r["classifiable"])
    by = sorted(r["by_activity"].items(), key=lambda kv: kv[1], reverse=True)
    flash(request, f"طُبِّق التصنيف على {r['applied']} منشأة (بلا تكلفة). تبقّى بلا تصنيف {r['unclassified']}.")
    return render(request, "classify_activities.html", user, s, r=r, by_activity=by, applied=r["applied"])


@app.post("/discover/import")
async def discover_import(request: Request, file: UploadFile = File(...), label: str = Form("ملف"),
                          user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    """المرحلة ١ من ملف رسمي: تُحفظ المنشآت وتُطابق مع القاعدة فورًا (بلا تكلفة)، ثم تُستكمل في دفعة «ملف بيانات»."""
    from .. import directory as D
    from ..auth import audit
    from ..models import LeadStub
    raw = (await file.read())[:10_000_000].decode("utf-8-sig", errors="replace")
    rows = D.parse_file(raw)
    counts = {"new": 0, "duplicate": 0, "existing_customer": 0}
    key = "file:" + re.sub(r"[^\w\u0600-\u06FF-]+", "-", label.strip())[:30]
    for it in rows:
        st = LeadStub(source=key, name=it["name"][:300], name_norm=normalize_name(it["name"]), city=it["city"][:120],
                      activity=it["activity"][:200], website=it["website"] or None, phone_hint=it["phone"] or None,
                      source_url=it["listing_url"][:500], vehicle_hint=it["vehicle_hint"] or None)
        s.add(st)
        s.flush()
        st.status, st.duplicate_of = D.dedupe(s, st)
        counts[st.status] = counts.get(st.status, 0) + 1
    audit(s, user, "directory_import", None, label=label, rows=len(rows), **counts)
    flash(request, f"استُورد {len(rows)} سجلًا: جديد {counts['new']}، مكرر {counts['duplicate']}، "
                   f"من عملائنا {counts['existing_customer']}. شغّل دفعة بمصدر «ملف بيانات» لاستكمال الجديد.")
    return back("/discover")


@app.post("/companies/{cid}/similar")
async def company_similar(cid: int, request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    """«ابحث عن شركات مشابهة»: النشاط وطريقة استخدام المركبات، في المناطق المختارة — دفعة بميزانية محددة."""
    from .. import directory as D
    from ..auth import audit
    c = s.get(Company, cid) or _404()
    form = await request.form()
    how = (c.fit_phrase or c.fit_reason or "")[:120]
    queries = [c.activity or c.name]
    if how:
        queries.append(f"{c.activity} — {how}")
    budget = max(0.5, min(float(form.get("budget") or 3), 100))
    params = {"queries": queries, "sector": c.sector_key or "vehicle_users", "sector_label": f"مشابهة لـ {c.name}"[:60],
              "scope": _scope_regions(form), "stage1_limit": max(5, min(int(form.get("limit") or 15), 300)),
              "similar_to": cid}
    r = D.request(s, sources=["claude_directory"], params=params, budget=budget, user_id=user.id)
    audit(s, user, "directory_similar", None, company=cid, run=r.id)
    flash(request, f"بدأ البحث عن شركات مشابهة لـ {c.name} (الدفعة #{r.id}، الميزانية ${budget:.2f}).")
    return back(f"/discover?run={r.id}")


@app.post("/companies/{cid}/reasons/find")
def company_reasons_find(cid: int, request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from .. import directory as D
    halt_reason = getattr(__import__("mandoob.prospecting", fromlist=["x"]), "halt_reason", lambda: None)
    s.get(Company, cid) or _404()
    if halt_reason():
        flash(request, halt_reason(), "err")
        return back(f"/companies/{cid}")
    _bg(D.find_reasons, cid)
    flash(request, "يبحث الآن عن دليل محدد (توظيف، افتتاح، عقد…) — حدّث الصفحة بعد دقيقة.")
    return back(f"/companies/{cid}#reasons")


@app.post("/companies/{cid}/reasons/add")
def company_reasons_add(cid: int, request: Request, kind: str = Form("other"), title: str = Form(...),
                        when: str = Form(""), url: str = Form(""), user: User = Depends(current_user),
                        s=Depends(get_db, scope="function")):
    from .. import directory as D
    from ..models import CompanySignal
    c = s.get(Company, cid) or _404()
    if not _company_visible(user, c):
        raise HTTPException(403)
    if url and not url.startswith(("http://", "https://")):
        flash(request, "الرابط يجب أن يبدأ بـ https://", "err")
        return back(f"/companies/{cid}#reasons")
    try:
        d = date.fromisoformat(when) if when else None
    except ValueError:
        d = None
    s.add(CompanySignal(company_id=cid, kind=kind if kind in D.REASON_KINDS else "other",
                        label=D.REASON_KINDS.get(kind, D.REASON_KINDS["other"]), title=f"{title[:300]} — أضافه {user.name}",
                        announced_on=d, url=url[:500]))
    flash(request, "أُضيف سبب الترشيح.")
    return back(f"/companies/{cid}#reasons")


@app.get("/companies.xlsx")
def companies_xlsx(request: Request, status: str = "complete", q: str = "", city: str = "", sector: str = "",
                   source: str = "", operator: str = "", signals: str = "", kind: str = "", owner: str = "",
                   contact: str = "", found: str = "", user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    from ..auth import audit
    from ..xlsx import CONTACT_HEADERS, response, workbook
    qq = _companies_query(user, status, q, city, sector, source, operator, signals, kind, owner, contact, found)
    rows = [_customer_row(s, c) for c in s.scalars(qq.order_by(Company.first_found_at.desc()))]
    audit(s, user, "export_download", user, kind="companies", rows=len(rows))
    return response(workbook([("الشركات", CUSTOMER_HEADERS + CONTACT_HEADERS, rows)],
                             {"الشركات": [["الشركات المسندة وغير المسندة حسب الفلاتر", f"{len(rows)} سجل"]]}),
                    "companies.xlsx")


@app.get("/followups.xlsx")
def followups_xlsx(request: Request, user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    from ..xlsx import CONTACT_HEADERS, response, workbook
    items = needs_followup_today(s, user)
    rows = [[it["task"].title, fmt(it["task"].due_at), "متأخرة" if it["overdue"] else "اليوم", it["owner"]]
            + _customer_row(s, it["company"]) for it in items]
    return response(workbook([("تحتاج متابعة", ["المهمة", "موعدها", "الحالة", "مسؤول المهمة"] + CUSTOMER_HEADERS
                               + CONTACT_HEADERS, rows)]), "followups.xlsx")


def _aic_args(period: str, d_from: str, d_to: str):
    def _d(v):
        try:
            return date.fromisoformat(v) if v else None
        except ValueError:
            return None
    return (period or "today"), _d(d_from), _d(d_to)


# ---------------------------------------------------------------- بريد العملاء

@app.get("/customer-mail", response_class=HTMLResponse)
def customer_mail_page(request: Request, m: int = 0, q: str = "", company: int = 0, to: str = "", new: int = 0,
                       user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from .. import customer_mail as CM
    from ..models import Contact, CustomerMail, CustomerMailFile
    cfg = CM.get_cfg(s)
    thread, files = [], {}
    if m:
        root = s.get(CustomerMail, m) or _404()
        thread = list(s.scalars(select(CustomerMail).where(CustomerMail.thread_key == root.thread_key).order_by(CustomerMail.at)))
        for f in s.scalars(select(CustomerMailFile).where(CustomerMailFile.mail_id.in_([x.id for x in thread]))):
            files.setdefault(f.mail_id, []).append(f)
        for x in thread:
            if x.direction == "in" and not x.read:
                x.read = True
    co = s.get(Company, company) if company else None
    pre_to = to
    if co and not pre_to:
        em = s.scalar(select(Contact.value).where(Contact.company_id == co.id, Contact.kind == "email").order_by(Contact.preferred.desc()))
        pre_to = em or ""
    senders = {u.id: u.name for u in s.scalars(select(User))}
    return render(request, "customer_mail.html", user, s, cfg=cfg, configured=CM.configured(cfg), threads=CM.threads(s, q),
                  thread=thread, files=files, q=q, co=co, pre_to=pre_to, senders=senders, compose=bool(new or co or to or not m),
                  max_mb=CM.MAX_TOTAL // 1048576)


@app.post("/customer-mail/connect")
def customer_mail_connect(request: Request, address: str = Form(...), name: str = Form(""), password: str = Form(...),
                          user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from .. import customer_mail as CM
    from ..auth import audit
    addr = (normalize_email(address) or "").lower()
    if not addr:
        flash(request, "اكتب عنوان بريد صحيح", "err")
        return back("/customer-mail")
    ok, why = CM.save_connection(s, addr, name.strip(), password, user)
    if not ok:
        flash(request, f"لم يُحفظ شيء: {why}.", "err")
        return back("/customer-mail")
    audit(s, user, "mail_secret", user, provider="customer_mail")
    flash(request, f"رُبط {addr} وحُفظت كلمة السر مشفّرة." + (f" تنبيه: {why}." if why else " الإرسال وقراءة الردود يعملان."),
          "err" if why else "ok")
    return back("/customer-mail")


@app.post("/customer-mail/settings")
def customer_mail_settings(request: Request, name: str = Form(""), signature: str = Form(""),
                           user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from .. import customer_mail as CM
    cfg = CM.get_cfg(s)
    cfg.update(name=name.strip()[:120] or cfg.get("name") or "سيارة آب", signature=signature.strip()[:4000])
    CM.put_cfg(s, cfg)
    flash(request, "حُفظ اسم المرسل والتوقيع")
    return back("/customer-mail")


@app.post("/customer-mail/send")
async def customer_mail_send(request: Request, to: str = Form(""), cc: str = Form(""), subject: str = Form(""),
                             body: str = Form(""), company_id: int = Form(0), reply_to_id: int = Form(0),
                             files: list[UploadFile] = File(default=[]),
                             user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from .. import customer_mail as CM
    blobs = []
    for f in files or []:
        if f and f.filename:
            data = await f.read()
            if data:
                blobs.append((f.filename, data, f.content_type or ""))
    try:
        row = CM.send(s, user, to, cc, subject, body, blobs, company_id or None, reply_to_id or None)
    except ValueError as e:
        flash(request, str(e), "err")
        return back(f"/customer-mail?m={reply_to_id}" if reply_to_id else "/customer-mail?new=1")
    if row.status == "sent":
        flash(request, f"أُرسل البريد إلى {row.to_addr}" + (f" مع {len(blobs)} مرفق" if blobs else ""))
    else:
        flash(request, row.detail or "تعذّر الإرسال", "err")
    return back(f"/customer-mail?m={row.id}")


@app.post("/customer-mail/sync")
def customer_mail_sync(request: Request, user: User = Depends(require_manager)):
    from .. import customer_mail as CM
    r = CM.sync()
    if r.get("skipped"):
        flash(request, "قراءة الردود غير مفعّلة: اربط البريد أولًا (ويلزم تفعيل IMAP في Zoho)", "err")
    elif "error" in r:
        flash(request, f"تعذّرت قراءة الردود ({r['error']})", "err")
    else:
        flash(request, f"تمت المزامنة: {r.get('new', 0)} رسالة جديدة")
    return back(request.headers.get("referer") or "/customer-mail")


@app.get("/customer-mail/attachment/{fid}")
def customer_mail_attachment(fid: int, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from fastapi import Response
    from urllib.parse import quote
    from ..models import CustomerMailFile
    f = s.get(CustomerMailFile, fid) or _404()
    return Response(f.data or b"", media_type=f.mime or "application/octet-stream",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(f.name)}", "Cache-Control": "no-store"})


@app.get("/ai-costs", response_class=HTMLResponse)
def ai_costs_page(request: Request, period: str = "today", d_from: str = "", d_to: str = "",
                  user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from .. import ai_costs as A
    k, a, b = _aic_args(period, d_from, d_to)
    from ..ai import paid_enabled
    return render(request, "ai_costs.html", user, s, r=A.report(s, k, a, b), PERIODS=A.PERIODS, paid_on=paid_enabled(s))


@app.post("/ai-costs/paid")
def ai_costs_paid(request: Request, enabled: str = Form(""), user: User = Depends(require_admin), s=Depends(get_db, scope="function")):
    from ..ai import set_paid
    from ..auth import audit
    set_paid(s, bool(enabled), user.name)
    audit(s, user, "paid_search", None, enabled=bool(enabled))
    flash(request, "فُعّل البحث المدفوع" if enabled else "أُوقف البحث المدفوع — يعمل البحث المجاني فقط")
    return back("/ai-costs")


@app.post("/ai-costs/caps")
async def ai_costs_caps(request: Request, user: User = Depends(require_admin), s=Depends(get_db, scope="function")):
    from ..ai import CAPS_KEY, DEFAULT_CAPS
    from ..models import Setting as _S
    form = await request.form()
    v = {}
    for k in DEFAULT_CAPS:
        try:
            v[k] = max(0.0, min(float(re.sub(r"[^\d.]", "", form.get(k) or "") or 0), 1000.0))
        except ValueError:
            v[k] = DEFAULT_CAPS[k]
    row = s.get(_S, CAPS_KEY)
    if row is None:
        s.add(_S(key=CAPS_KEY, value=v))
    else:
        row.value = v
    flash(request, "حُفظت سقوف العمليات المكلفة")
    return back("/ai-costs")


@app.get("/ai-costs.xlsx")
def ai_costs_xlsx(request: Request, period: str = "today", d_from: str = "", d_to: str = "",
                  user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from .. import ai_costs as A
    from ..xlsx import response, workbook
    k, a, b = _aic_args(period, d_from, d_to)
    r = A.report(s, k, a, b)
    return response(workbook([("تكلفة الذكاء الاصطناعي", ["البند", "القيمة", "", ""], A.rows_for_export(r))]),
                    f"ai-costs-{r['from']}-{r['to']}.xlsx")


def _safe_day(day: str):
    """تاريخ غير صالح في ?day= لا يكسر التقرير — يعود ليوم الرياض الحالي."""
    try:
        return date.fromisoformat(day) if day else riyadh_today()
    except ValueError:
        return riyadh_today()


@app.get("/daily-report.xlsx")
def daily_report_xlsx(request: Request, day: str = "", user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..xlsx import response, workbook
    d = _safe_day(day)
    r = daily_report(s, d)
    summary_rows = [["اليوم", str(r["day"])], ["شركات مكتملة جديدة", r["complete"]],
                    ["التكلفة التقديرية ($)", r["total_cost"]], ["تكلفة العميل المكتمل ($)", r["cost_per_lead"] or ""]]
    sectors = [[k, v["contacted"], v["replied"], v["meetings"], v["won"]] for k, v in r["by_sector"].items()]
    offers = [[k, v["sent"], v["replies"], v["meetings"], v["won"]] for k, v in r["by_offer"].items()]
    actions = [[t.company.name if t.company else "", t.title, fmt(t.due_at), t.owner.name if t.owner else ""]
               for t in r["actions"]]
    sources = [[k, v["candidates"], v["complete_count"], v["incomplete_count"], v["duplicate_count"], v["rejected_count"]]
               for k, v in r["by_source"].items()]
    return response(workbook([("الملخص", ["البند", "القيمة"], summary_rows),
                              ("القطاعات", ["القطاع", "تم التواصل", "ردود", "اجتماعات", "صفقات"], sectors),
                              ("العروض", ["العرض", "أُرسل", "ردود", "اجتماعات", "صفقات"], offers),
                              ("المصادر", ["المصدر", "مرشحون", "مكتملة", "قيد الاستكمال", "مكررة", "مرفوضة"], sources),
                              ("اكتشاف حسب المصدر", ["المصدر", "المكتشفة", "الجديدة بعد استبعاد التكرار", "المكررة",
                                                     "المكتملة (هاتف + بريد)", "قيد الاستكمال", "التكلفة ($)",
                                                     "تكلفة المنشأة المكتملة ($)", "وصل الفريق إلى المسؤول"],
                               [[x["source"], x["discovered"], x["new"], x["duplicates"], x["complete"], x["incomplete"],
                                 x["cost"], x["cost_per_complete"] or "", x["reached_dm"]]
                                for x in __import__("mandoob.directory", fromlist=["x"]).daily_by_source(s, d)]),
                              ("مهام الغد والمتأخرة", ["المنشأة", "المهمة", "الموعد", "المسؤول"], actions)]),
                    f"daily-report-{d.isoformat()}.xlsx")


@app.get("/weekly-report.xlsx")
def weekly_report_xlsx(request: Request, day: str = "", user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..reports import weekly_segments
    from ..xlsx import response, workbook
    d = _safe_day(day)
    w = weekly_segments(s, d)
    rows = [[r["label"], "اختبار" if r["experiment"] else "", r["contacted"], r["interested"], r["interested_per_100"],
             r["meetings"], r["meetings_per_100"], r["won"]] for _, r in w["rows"]]
    rows.append(["الإجمالي", "", w["totals"]["contacted"], w["totals"]["interested"], "", w["totals"]["meetings"],
                 w["totals"]["meetings_per_100"], w["totals"]["won"]])
    return response(workbook([("الشرائح", ["الشريحة", "", "تم التواصل", "مهتمة", "مهتمة/١٠٠", "اجتماعات", "اجتماعات/١٠٠",
                                            "صفقات"], rows)], {"الشرائح": [[f"أسبوع {w['start']} — {w['end']}"]]}),
                    f"weekly-report-{w['start']}.xlsx")


@app.get("/leads.xlsx")
def leads_xlsx(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..leads import source_label
    from ..models import InboundLead
    from ..xlsx import response, workbook
    rows = []
    for r in s.scalars(select(InboundLead).order_by(InboundLead.id.desc())):
        rows.append([fmt(r.created_at), r.company_name, r.contact_name, r.phone or "", r.email or "", r.city,
                     r.vehicles or "", r.service_text, source_label(r.source or ""), r.notes])
    return response(workbook([("طلبات العروض", ["التاريخ", "المنشأة", "الاسم", "الهاتف", "البريد", "المدينة",
                                                "عدد المركبات", "الخدمة", "المصدر", "ملاحظات"], rows)]), "leads.xlsx")


@app.post("/companies/assign")
async def companies_bulk_assign(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    """إسناد مجموعة منشآت لموظف مبيعات. المنشأة المسندة لموظف آخر لا تُنقل إلا بتأكيد صريح،
    حتى لا يتواصل موظفان مع المنشأة نفسها."""
    from ..auth import audit
    form = await request.form()
    rep_id = int(form.get("owner_id") or 0)
    u = s.get(User, rep_id) if rep_id else None
    if not u or not u.active:
        flash(request, "اختر موظفًا نشطًا", "err")
        return back(request.headers.get("referer") or "/companies")
    reassign = bool(form.get("reassign"))
    ids = [int(x) for x in form.getlist("company_ids") if str(x).isdigit()]
    done, skipped, moved = 0, [], 0
    from sqlalchemy import update as _upd
    for c in s.scalars(select(Company).where(Company.id.in_(ids))):
        if c.owner_id == u.id:
            continue
        if c.owner_id and not reassign:
            skipped.append(f"{c.name} (لدى {c.owner.name})")
            continue
        prev = c.owner.name if c.owner else None
        # إسناد ذري: يُكتب فقط إن لم يتغير المسؤول منذ قراءته — إسنادان متزامنان لا يكتب أحدهما فوق الآخر
        res = s.execute(_upd(Company).where(Company.id == c.id, (Company.owner_id == c.owner_id) if c.owner_id
                                            else Company.owner_id.is_(None))
                        .values(owner_id=u.id, assigned_at=now_utc()).execution_options(synchronize_session=False))
        if res.rowcount != 1:
            s.expire(c)
            skipped.append(f"{c.name} (أُسندت للتو من مدير آخر)")
            continue
        s.expire(c, ["owner_id", "assigned_at"])
        moved += 1 if prev else 0
        for t in s.scalars(select(Task).where(Task.company_id == c.id, Task.status == "open")):
            t.owner_id = u.id
        if c.next_followup_at is not None:  # المتابعة المعلّقة تنتقل مع المسؤول الجديد
            c.next_followup_owner_id = u.id
        log_activity(s, c.id, "assigned", f"أُسندت المنشأة إلى {u.name}",
                     f"بواسطة {user.name}" + (f" (نُقلت من {prev})" if prev else ""), user_id=user.id)
        done += 1
    audit(s, user, "bulk_assign", u, rows=done, moved=moved, skipped=len(skipped))
    msg = f"أُسندت {done} منشأة إلى {u.name}."
    if skipped:
        msg += f" تُركت {len(skipped)} لأنها مسندة لموظف آخر: " + "، ".join(skipped[:5]) + \
               ("…" if len(skipped) > 5 else "") + " — فعّل «نقل المسند لموظف آخر» إن أردت نقلها."
    flash(request, msg, "ok" if done else "err")
    return back(request.headers.get("referer") or "/companies")


@app.get("/companies/{cid}", response_class=HTMLResponse)
def company_detail(cid: int, request: Request, user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    c = s.get(Company, cid) or _404()
    if not _company_visible(user, c):
        raise HTTPException(403)
    timeline = company_timeline(s, cid)
    msgs = list(s.scalars(select(OutboundMessage).where(OutboundMessage.company_id == cid)
                          .order_by(OutboundMessage.id.desc())))
    replies = list(s.scalars(select(InboundMessage).where(InboundMessage.company_id == cid,
                                                          InboundMessage.message_type == "reply")
                             .order_by(InboundMessage.received_at.desc())))
    tasks = list(s.scalars(select(Task).where(Task.company_id == cid).order_by(Task.due_at)))
    calls = list(s.scalars(select(Call).where(Call.company_id == cid).order_by(Call.id.desc())))
    meetings = list(s.scalars(select(Meeting).where(Meeting.company_id == cid).order_by(Meeting.starts_at)))
    consents = list(s.scalars(select(Consent).where(Consent.company_id == cid).order_by(Consent.id.desc())))
    reps = list(s.scalars(select(User).where(User.active.is_(True)).order_by(User.name)))
    from ..models import CompanyRelation, CompanySignal
    from ..leads import source_label
    relations = list(s.scalars(select(CompanyRelation).where(
        (CompanyRelation.company_id == cid) | (CompanyRelation.related_id == cid))))
    signals = list(s.scalars(select(CompanySignal).where(CompanySignal.company_id == cid)
                             .order_by(CompanySignal.announced_on.desc())))
    from ..voice import check_call_eligibility
    call_ok, call_why = check_call_eligibility(s, c)
    return render(request, "company.html", user, s, c=c, timeline=timeline, msgs=msgs, replies=replies, tasks=tasks,
                  calls=calls, meetings=meetings, consents=consents, reps=reps, call_ok=call_ok, call_why=call_why,
                  relations=relations, signals=signals, source_label=source_label, **_contact_ctx(s, c),
                  REASON_KINDS=__import__("mandoob.directory", fromlist=["REASON_KINDS"]).REASON_KINDS,
                  GEO_REGIONS=__import__("mandoob.geo", fromlist=["REGIONS"]).REGIONS)


@app.post("/companies/{cid}/action")
def company_action(cid: int, request: Request, action: str = Form(...), note: str = Form(""),
                   owner_id: Optional[int] = Form(None), when: str = Form(""), value: Optional[float] = Form(None),
                   user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    c = s.get(Company, cid) or _404()
    if not _company_visible(user, c):
        raise HTTPException(403)
    from ..inbox import apply_opt_out
    if action == "assign" and user.role in ("admin", "manager") and owner_id:
        from ..assignment import assign_owner
        c.owner_id = None
        assign_owner(s, c, force_user_id=owner_id)
        for t in s.scalars(select(Task).where(Task.company_id == cid, Task.status == "open")):
            t.owner_id = owner_id
        flash(request, "تم تغيير المندوب المسؤول")
    elif action == "note" and note:
        c.last_action, c.last_action_at = note[:300], now_utc()
        log_activity(s, cid, "note", f"ملاحظة من {user.name}", note, user_id=user.id)
        flash(request, "أُضيفت الملاحظة")
    elif action == "task" and when:
        due = riyadh_to_utc(datetime.fromisoformat(when))
        s.add(Task(company_id=cid, owner_id=c.owner_id or user.id, kind="call", title=note or f"متابعة {c.name}",
                   due_at=due))
        c.next_action, c.next_action_at = note or "متابعة", due
        log_activity(s, cid, "task", f"أُنشئت مهمة: {note or 'متابعة'}", f"الموعد: {fmt(due)}", user_id=user.id)
        flash(request, "أُنشئت المهمة")
    elif action == "meeting" and when:
        from ..meetings import SlotUnavailable, book_meeting
        owner = c.owner or user
        try:
            book_meeting(s, c, owner, riyadh_to_utc(datetime.fromisoformat(when)), booked_by=user)
            flash(request, "حُجز الاجتماع في تقويم المندوب وسيُرسل التأكيد للعميل")
            _bg(jobs.outreach_tick)
        except SlotUnavailable as e:
            flash(request, "الموعد غير متاح في تقويم المندوب. مواعيد مقترحة: " +
                  "، ".join(fmt(x) for x in e.suggestions), "err")
        except RuntimeError as e:
            flash(request, str(e), "err")
    elif action == "unlink_branch" and user.role in ("admin", "manager"):
        from ..models import CompanyRelation
        for r in s.scalars(select(CompanyRelation).where(CompanyRelation.company_id == cid,
                                                         CompanyRelation.kind == "branch")):
            s.delete(r)
        c.parent_id = None
        log_activity(s, cid, "branch", "فُك ربط الشركة بالمقر الرئيسي", note, user_id=user.id)
        flash(request, "أصبحت الشركة سجلًا مستقلًا")
    elif action == "set_parent" and user.role in ("admin", "manager") and owner_id:
        from ..models import CompanyRelation
        hq = s.get(Company, owner_id)
        if hq and hq.id != cid:
            c.parent_id = hq.parent_id or hq.id
            s.add(CompanyRelation(company_id=cid, related_id=c.parent_id, kind="branch", evidence=f"ربط يدوي بواسطة {user.name}"))
            log_activity(s, cid, "branch", f"رُبطت كفرع لـ {hq.name}", user_id=user.id)
            flash(request, "رُبطت الشركة بالمقر الرئيسي")
    elif action == "won":
        c.stage, c.deal_value = "won", value
        log_activity(s, cid, "won", "صفقة رابحة", f"القيمة: {value or '—'}", user_id=user.id)
        flash(request, "سُجلت الصفقة الرابحة")
    elif action == "lost":
        c.stage = "lost"
        log_activity(s, cid, "lost", "أُغلقت الفرصة", note, user_id=user.id)
    elif action == "opt_out":
        apply_opt_out(s, c, source="manual", detail=note or f"سجّله {user.name}")
        flash(request, "سُجل طلب إيقاف التواصل واستُبعدت الشركة من الحملات اللاحقة")
    elif action in ("call_consent", "ai_call") and not settings.voice_calls_enabled:
        flash(request, "الاتصال الآلي معطّل في هذه المرحلة", "err")
    elif action == "call_consent":
        s.add(Consent(company_id=cid, channel="call", basis="explicit", granted=True, recorded_by=user.id,
                      evidence=note or f"سجّلها {user.name}"))
        log_activity(s, cid, "consent", "سُجلت موافقة على الاتصال الآلي", note, user_id=user.id)
        flash(request, "سُجلت الموافقة")
    elif action == "ai_call":
        from ..voice import start_call
        offer = c.category.offer if c.category and c.category.offer else None
        try:
            start_call(s, c, service_name=offer.service_name if offer else "خدمات سيارة آب",
                       offer_points=offer.value_points if offer else "", rep_name=c.owner.name if c.owner else "")
            flash(request, "بدأت المكالمة. ستظهر النتيجة في السجل عند انتهائها.")
        except (PermissionError, RuntimeError) as e:
            flash(request, str(e), "err")
    return back(f"/companies/{cid}")


@app.get("/messages/{mid}", response_class=HTMLResponse)
def message_view(mid: int, request: Request, user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    m = s.get(OutboundMessage, mid) or _404()
    if not _company_visible(user, m.company):
        raise HTTPException(403)
    return render(request, "message.html", user, s, m=m)


@app.get("/messages/{mid}/attachment")
def message_attachment(mid: int, user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    m = s.get(OutboundMessage, mid) or _404()
    if not _company_visible(user, m.company) or not m.attachment_id:
        raise HTTPException(404)
    att = s.get(Attachment, m.attachment_id)
    return Response(att.read_bytes(), media_type=att.mime_type,
                    headers={"Content-Disposition": f"inline; filename*=UTF-8''{_q(m.attachment_name)}"})


def _q(name):
    from urllib.parse import quote
    return quote(name or "file.pdf")


# ---------------------------------------------------------------- تقرير العروض

def _filters(request: Request) -> OfferFilters:
    p = request.query_params
    def d(k):  # تاريخ غير صالح لا يكسر الصفحة — يُتجاهل كما في بقية مسارات المدى
        try:
            return date.fromisoformat(p[k]) if p.get(k) else None
        except ValueError:
            return None
    def i(k):
        try:
            return int(p[k]) if p.get(k) else None
        except ValueError:
            return None
    return OfferFilters(date_from=d("from"), date_to=d("to"), city=p.get("city") or None,
                        sector=p.get("sector") or None, campaign_id=i("campaign"), owner_id=i("owner"),
                        offer_id=i("offer"), status=p.get("status") or None, reply=p.get("reply") or None,
                        q=p.get("q") or None, source=p.get("source") or None)


@app.get("/offers-report", response_class=HTMLResponse)
def offers_report_page(request: Request, user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    f = _filters(request)
    rep = offers_report(s, user, f)
    return render(request, "offers_report.html", user, s, rep=rep, f=f, qs=str(request.query_params),
                  camps=list(s.scalars(select(Campaign).where(func.coalesce(Campaign.kind, "") != "social"))), offers=list(s.scalars(select(Offer))),
                  reps=list(s.scalars(select(User).where(User.role == "rep"))))


@app.get("/offers-report.xlsx")
def offers_report_xlsx(request: Request, user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    rep = offers_report(s, user, _filters(request))
    data = export_offers_xlsx(rep)
    fname = f"offers-report-{riyadh_today().isoformat()}.xlsx"
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename={fname}"})


@app.get("/team-activity", response_class=HTMLResponse)
def team_activity_page(request: Request, d_from: str = "", d_to: str = "", user: User = Depends(require_manager),
                       s=Depends(get_db, scope="function")):
    from ..reports import team_activity
    from .. import team_report as _TR
    if not _TR.can_view(s, user):
        raise HTTPException(403, "هذا التقرير للمالك ومن يحدده فقط")
    def _d(v, dflt):
        try:
            return date.fromisoformat(v) if v else dflt
        except ValueError:
            return dflt
    t = riyadh_today()
    a, b = _d(d_from, t), _d(d_to, t)
    a, b = min(a, b), max(a, b)
    from .. import team_report as TR
    from ..reports import data_quality
    return render(request, "team_activity.html", user, s, r=team_activity(s, user, a, b), d_from=a, d_to=b, today=t,
                  timedelta=timedelta, q=data_quality(s, user), tr=TR.get_cfg(s),
                  tr_to=[u.email for u in TR.recipients(s)])


@app.post("/team-activity/email")
async def team_activity_email(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    """إرسال تقرير اليوم الآن لبريد المدراء، أو حفظ وقت الإرسال اليومي (المالك)."""
    from .. import team_report as TR
    if not TR.can_view(s, user):
        raise HTTPException(403, "هذا التقرير للمالك ومن يحدده فقط")
    form = await request.form()
    if form.get("save") and user.role == "admin":
        tm = (form.get("time") or "18:00").strip()
        if not re.fullmatch(r"\d{2}:\d{2}", tm):
            tm = "18:00"
        viewers = [e.strip().lower() for e in re.split(r"[,\s،]+", form.get("viewers") or "") if "@" in e]
        TR.put_cfg(s, enabled=bool(form.get("enabled")), time=tm, viewers=viewers)
        flash(request, f"حُفظ: يُرسل تقرير الفريق يوميًا الساعة {tm}" if form.get("enabled") else "أُوقف الإرسال اليومي")
        return back("/team-activity")
    s.commit()
    out = TR.send()
    flash(request, (f"أُرسل التقرير إلى: {', '.join(out['sent'])}" if out["sent"] else "لم يُرسل التقرير")
          + (f" — تعذّر: {', '.join(out['failed'])}" if out["failed"] else ""), "ok" if out["sent"] else "err")
    return back("/team-activity")


@app.get("/followups", response_class=HTMLResponse)
def followups(request: Request, user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    return render(request, "followups.html", user, s, items=needs_followup_today(s, user))


@app.get("/sales-daily", response_class=HTMLResponse)
def sales_daily_page(request: Request, day: str = "", owner: str = "", user: User = Depends(require_manager),
                     s=Depends(get_db, scope="function")):
    """تقرير فريق المبيعات اليومي: عروض/ردود/متابعات متأخرة لكل موظف، مع منتقي اليوم ومرشّح الموظف."""
    from ..reports import sales_daily, sales_team_members
    d = _prospect_args(day)
    oid = int(owner) if owner and owner.isdigit() else None
    rep = sales_daily(s, user, d, oid)
    roster = sales_team_members(s, user)
    return render(request, "sales_daily.html", user, s, rep=rep, day=d, today=riyadh_today(),
                  owner=oid, roster=roster)


@app.post("/sales-daily/remind")
def sales_daily_remind(request: Request, employee_id: int = Form(...), company_id: int = Form(0),
                       user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    """تذكير داخلي للموظف بمتابعة متأخرة — يفتح ملف العميل عند النقر على الإشعار."""
    from ..models import Notification
    emp = s.get(User, employee_id) or _404()
    co = s.get(Company, company_id) if company_id else None
    s.add(Notification(user_id=emp.id, company_id=company_id or None,
                       title=f"تذكير من {user.name}: متابعة متأخرة" + (f" — {co.name}" if co else ""),
                       body="لديك متابعة متأخرة. افتح ملف العميل وسجّل النتيجة أو أعد جدولة المتابعة."))
    flash(request, f"أُرسل تذكير إلى {emp.name}")
    return back(request.headers.get("referer") or "/sales-daily")


@app.post("/tasks/{tid}/done")
def task_done(tid: int, request: Request, note: str = Form(""), user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    t = s.get(Task, tid) or _404()
    if user.role == "rep" and t.owner_id != user.id:
        raise HTTPException(403)
    t.status, t.done_at = "done", now_utc()
    c = t.company
    c.last_action, c.last_action_at = f"{t.title}" + (f" — {note}" if note else ""), now_utc()
    nxt = s.scalar(select(Task).where(Task.company_id == c.id, Task.status == "open").order_by(Task.due_at))
    c.next_action, c.next_action_at = (nxt.title, nxt.due_at) if nxt else (None, None)
    log_activity(s, c.id, "task_done", f"أُنجزت المهمة: {t.title}", note, user_id=user.id)
    flash(request, "أُنجزت المهمة")
    return back(request.headers.get("referer") or "/followups")


# ---------------------------------------------------------------- سجل المتابعة وسجل المركبات

def _fl_date(v: str | None) -> Optional[date]:
    try:
        return date.fromisoformat(v) if v else None
    except ValueError:
        return None


def _fl_float(v: str | None) -> Optional[float]:
    v = (v or "").strip().replace(",", "")
    if not v:
        return None
    try:
        return float(v)
    except ValueError:
        return None


def _fl_next(v: str | None) -> Optional[datetime]:
    if not v:
        return None
    try:
        return riyadh_to_utc(datetime.fromisoformat(v))
    except ValueError:
        return None


def _fl_range(period: str, start: str, end: str) -> tuple[str, str]:
    """يحوّل الفترة السريعة (today/week/month) إلى تاريخَي بداية ونهاية. التاريخ الصريح يتقدّم على الفترة."""
    if start or end:
        return start, end
    today = riyadh_today()
    if period == "today":
        return today.isoformat(), today.isoformat()
    if period == "week":
        return (today - timedelta(days=6)).isoformat(), today.isoformat()
    if period == "month":
        return today.replace(day=1).isoformat(), today.isoformat()
    return start, end


def _render_followup_log(request: Request, s, user: User, *, portal: bool, view: str = "log",
                         q: str = "", owner: str = "", result: str = "", start: str = "", end: str = "",
                         period: str = ""):
    """تقرير المبيعات الموحّد: المتابعات + متابعات اليوم/المتأخرة + المركبات + الملخص (كملف Excel المرجعي)."""
    from ..followup_log import (RESULT_CHOICES, VEHICLE_TYPES, OPERATION_TYPES, SUBSCRIPTION_TYPES,
                                list_entries, pending_followups, list_vehicles, summary as fl_summary)
    from ..contact import STATUSES
    from ..reports import sales_team_members
    start, end = _fl_range(period, start, end)
    oid = int(owner) if owner and owner.isdigit() else None
    d_start, d_end = _fl_date(start), _fl_date(end)
    entries, total = list_entries(s, user, q=q, owner_id=oid, result=result, start=d_start, end=d_end)
    today_list = pending_followups(s, user)
    overdue_list = pending_followups(s, user, overdue_only=True)
    # المركبات والملخص على نفس الفترة (الشهر الحالي افتراضًا)
    v_start = d_start or riyadh_today().replace(day=1)
    v_end = d_end or riyadh_today()
    records = list_vehicles(s, user, start=v_start, end=v_end, owner_id=oid)
    summ = fl_summary(s, user, v_start, v_end, owner_id=oid)
    roster = sales_team_members(s, user)
    base_url = "/portal/followup-log" if portal else "/followup-log"
    return render(request, "sales_log.html", user, s, portal=portal, view=view, entries=entries,
                  total=total, today_list=today_list, overdue_list=overdue_list, roster=roster,
                  records=records, summary=summ, VEHICLE_TYPES=VEHICLE_TYPES, OPERATION_TYPES=OPERATION_TYPES,
                  SUBSCRIPTION_TYPES=SUBSCRIPTION_TYPES, vehicles_post=("/portal/vehicles/add" if portal else "/vehicles/add"),
                  RESULTS=RESULT_CHOICES, STATUSES=STATUSES, base_url=base_url, token=secrets.token_hex(8),
                  period_label={"today": "يومي", "week": "أسبوعي", "month": "شهري"}.get(period, ""),
                  filters={"q": q, "owner": owner, "result": result, "start": start, "end": end, "period": period,
                           "v_start": v_start.isoformat(), "v_end": v_end.isoformat()})


def _do_add_entry(request: Request, s, user: User, form, *, source: str, back_to: str):
    from ..followup_log import add_entry
    cid = form.get("company_id")
    cid = int(cid) if cid and str(cid).isdigit() else None
    result = form.get("result") or "contacted"
    try:
        add_entry(s, user, company_id=cid, company_name=form.get("company_name") or "",
                  contact_person=form.get("contact_person") or "", title=form.get("title") or "",
                  phone=form.get("phone") or "", email=(form.get("email") or None),
                  notes=form.get("note") or form.get("notes") or "",
                  deal_size=_fl_float(form.get("deal_size")), result=result,
                  next_at=_fl_next(form.get("next_at")), source=source,
                  dedupe_token=form.get("token") or "")
        flash(request, "حُفظت المتابعة وظهرت في سجل المتابعة والسجل الزمني للعميل.")
    except Exception as e:  # noqa: BLE001
        flash(request, f"تعذّر حفظ المتابعة: {e}", "err")
    return back(back_to)


@app.get("/followup-log", response_class=HTMLResponse)
def followup_log_page(request: Request, view: str = "log", q: str = "", owner: str = "", result: str = "",
                      start: str = "", end: str = "", period: str = "", user: User = Depends(current_user),
                      s=Depends(get_db, scope="function")):
    return _render_followup_log(request, s, user, portal=False, view=view, q=q, owner=owner,
                                result=result, start=start, end=end, period=period)


@app.post("/followup-log/add")
async def followup_log_add(request: Request, user: User = Depends(current_user),
                           s=Depends(get_db, scope="function")):
    form = await request.form()
    return _do_add_entry(request, s, user, form, source="manual", back_to="/followup-log")


@app.get("/followup-log/match")
def followup_log_match(q: str = "", user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    from ..followup_log import match_companies
    return JSONResponse({"items": match_companies(s, q)})


@app.get("/portal/followup-log", response_class=HTMLResponse)
def portal_followup_log(request: Request, view: str = "log", q: str = "", result: str = "",
                        start: str = "", end: str = "", period: str = "", user: User = Depends(staff_user),
                        s=Depends(get_db, scope="function")):
    return _render_followup_log(request, s, user, portal=True, view=view, q=q, result=result,
                                start=start, end=end, period=period)


@app.post("/portal/followup-log/add")
async def portal_followup_log_add(request: Request, user: User = Depends(staff_user),
                                  s=Depends(get_db, scope="function")):
    form = await request.form()
    return _do_add_entry(request, s, user, form, source="manual", back_to="/portal/followup-log")


@app.get("/portal/followup-log/match")
def portal_followup_log_match(q: str = "", user: User = Depends(staff_user), s=Depends(get_db, scope="function")):
    from ..followup_log import match_companies
    return JSONResponse({"items": match_companies(s, q)})


def _followup_xlsx(s, user: User, q="", owner="", result="", start="", end="", period=""):
    """ملف Excel واحد كامل كملف المرجع: الملخص، سجل المركبات، متابعة العملاء، القوائم."""
    from ..followup_log import sales_workbook
    from ..xlsx import response, workbook
    start, end = _fl_range(period, start, end)
    oid = int(owner) if owner and owner.isdigit() else None
    v_start = _fl_date(start) or riyadh_today().replace(day=1)
    v_end = _fl_date(end) or riyadh_today()
    sheets, title_rows = sales_workbook(s, user, v_start, v_end, owner_id=oid, q=q, result=result)
    return response(workbook(sheets, title_rows=title_rows), "تقرير-المبيعات.xlsx")


@app.get("/followup-log.xlsx")
def followup_log_xlsx(request: Request, q: str = "", owner: str = "", result: str = "", start: str = "",
                      end: str = "", period: str = "", user: User = Depends(current_user),
                      s=Depends(get_db, scope="function")):
    return _followup_xlsx(s, user, q=q, owner=owner, result=result, start=start, end=end, period=period)


@app.get("/portal/followup-log.xlsx")
def portal_followup_log_xlsx(request: Request, q: str = "", result: str = "", start: str = "", end: str = "",
                             period: str = "", user: User = Depends(staff_user),
                             s=Depends(get_db, scope="function")):
    return _followup_xlsx(s, user, q=q, result=result, start=start, end=end, period=period)


@app.get("/vehicles.xlsx")
def vehicles_xlsx(request: Request, start: str = "", end: str = "", owner: str = "", period: str = "",
                  user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    # اسم قديم — يعيد الملف الموحّد الكامل نفسه
    return _followup_xlsx(s, user, owner=owner, start=start, end=end, period=period)


@app.get("/portal/vehicles.xlsx")
def portal_vehicles_xlsx(request: Request, start: str = "", end: str = "", period: str = "",
                         user: User = Depends(staff_user), s=Depends(get_db, scope="function")):
    return _followup_xlsx(s, user, start=start, end=end, period=period)


def _to_followup_log(request: Request, s, user: User, c: Company, form, back_to: str):
    from ..followup_log import add_entry
    try:
        add_entry(s, user, company_id=c.id, company_name=c.name,
                  contact_person=form.get("contact_person") or "", title=form.get("title") or "",
                  phone=form.get("phone") or "", email=(form.get("email") or None),
                  notes=form.get("note") or "", deal_size=_fl_float(form.get("deal_size")),
                  result=form.get("result") or "contacted", next_at=_fl_next(form.get("next_at")),
                  source="company", dedupe_token=form.get("token") or "")
        flash(request, "حُفظت المتابعة في «سجل المتابعة» وظهرت في السجل الزمني للعميل.")
    except Exception as e:  # noqa: BLE001
        flash(request, f"تعذّر التحويل: {e}", "err")
    return back(back_to)


@app.post("/companies/{cid}/to-followup-log")
async def company_to_followup_log(cid: int, request: Request, user: User = Depends(current_user),
                                  s=Depends(get_db, scope="function")):
    c = s.get(Company, cid) or _404()
    form = await request.form()
    return _to_followup_log(request, s, user, c, form, _safe_back(request, f"/companies/{cid}"))


@app.post("/portal/companies/{cid}/to-followup-log")
async def portal_company_to_followup_log(cid: int, request: Request, user: User = Depends(staff_user),
                                         s=Depends(get_db, scope="function")):
    c = s.get(Company, cid) or _404()
    form = await request.form()
    return _to_followup_log(request, s, user, c, form, _safe_back(request, f"/portal/companies/{cid}"))


def _do_add_vehicle(request: Request, s, user: User, form, *, back_to: str):
    from ..followup_log import add_vehicle
    cid = form.get("company_id")
    cid = int(cid) if cid and str(cid).isdigit() else None
    try:
        count = int(form.get("vehicle_count") or 0)
    except ValueError:
        count = 0
    try:
        add_vehicle(s, user, company_id=cid, company_name=form.get("company_name") or "",
                    vehicle_count=count, vehicle_type=form.get("vehicle_type") or "",
                    operation_type=form.get("operation_type") or "",
                    subscription_type=form.get("subscription_type") or "",
                    activation_date=_fl_date(form.get("activation_date")), notes=form.get("notes") or "")
        flash(request, "سُجّلت المركبات في «سجل المركبات» واحتُسبت في الملخص.")
    except Exception as e:  # noqa: BLE001
        flash(request, f"تعذّر حفظ سجل المركبات: {e}", "err")
    return back(back_to)


@app.get("/vehicles")
def vehicles_page(request: Request, user: User = Depends(current_user)):
    return RedirectResponse("/followup-log?view=vehicles", status_code=307)


@app.post("/vehicles/add")
async def vehicles_add(request: Request, user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    form = await request.form()
    return _do_add_vehicle(request, s, user, form, back_to="/followup-log?view=vehicles")


@app.get("/portal/vehicles")
def portal_vehicles_page(request: Request, user: User = Depends(staff_user)):
    return RedirectResponse("/portal/followup-log?view=vehicles", status_code=307)


@app.post("/portal/vehicles/add")
async def portal_vehicles_add(request: Request, user: User = Depends(staff_user),
                              s=Depends(get_db, scope="function")):
    form = await request.form()
    return _do_add_vehicle(request, s, user, form, back_to="/portal/followup-log?view=vehicles")


# ---------------------------------------------------------------- العروض والمرفقات

@app.get("/offers", response_class=HTMLResponse)
def offers_page(request: Request, user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    return render(request, "offers.html", user, s, offers=list(s.scalars(select(Offer).order_by(Offer.id))),
                  attachments=list(s.scalars(select(Attachment).order_by(Attachment.id.desc()))))


@app.post("/offers")
async def offers_save(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    form = await request.form()
    oid = form.get("id")
    o = s.get(Offer, int(oid)) if oid else None
    if o is None:
        key = (form.get("key") or "").strip() or f"offer-{int(now_utc().timestamp())}"
        o = Offer(key=key, service_name="", subject_template="")
        s.add(o)
    o.service_name = form.get("service_name", "")
    o.subject_template = form.get("subject_template") or "{service} لشركة {company}"
    o.value_points = form.get("value_points", "")
    o.approved_body = form.get("approved_body", "")
    o.pricing_text = form.get("pricing_text", "")
    o.call_to_action = form.get("call_to_action") or o.call_to_action
    o.coverage = _split(form.get("coverage", ""))
    o.segments = form.getlist("segments")
    o.audience = form.get("audience") or "customer"
    att = form.get("attachment_id")
    o.attachment_id = int(att) if att else None
    upload = form.get("attachment")
    if upload is not None and getattr(upload, "filename", ""):
        o.attachment_id = _store_attachment(s, upload.filename, await upload.read(), form.get("attachment_title")).id
    o.approved = False  # أي تعديل يتطلب اعتمادًا جديدًا
    o.approved_at = None
    s.flush()
    flash(request, "حُفظ العرض. اعتمده ليصبح قابلًا للإرسال.")
    return back("/offers")


def _store_attachment(s, filename: str, data: bytes, title: str | None = None) -> Attachment:
    sha = hashlib.sha256(data).hexdigest()
    if len(data) > 3 * 1024 * 1024:
        raise HTTPException(400, "حجم المرفق يتجاوز 3 ميجابايت (حد الإرسال المباشر في Microsoft Graph)")
    a = Attachment(title=title or filename, filename=filename, data=data, size_bytes=len(data), sha256=sha,
                   mime_type="application/pdf" if filename.lower().endswith(".pdf") else "application/octet-stream")
    s.add(a)
    s.flush()
    return a


@app.post("/offers/{oid}/approve")
def offer_approve(oid: int, request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    o = s.get(Offer, oid) or _404()
    o.approved, o.approved_by, o.approved_at = True, user.id, now_utc()
    flash(request, f"اعتُمد العرض «{o.service_name}»")
    return back("/offers")


@app.get("/offers/{oid}/preview", response_class=HTMLResponse)
def offer_preview(oid: int, request: Request, company_id: Optional[int] = None, user: User = Depends(current_user),
                  s=Depends(get_db, scope="function")):
    from ..outreach import active_account, compose, render_html
    o = s.get(Offer, oid) or _404()
    c = s.get(Company, company_id) if company_id else s.scalar(
        select(Company).where(Company.data_status == "complete").limit(1))
    if c is None:
        c = Company(name="شركة المثال للنقل", activity="نقل وخدمات لوجستية", city="الرياض", name_norm="", fit_reason="")
    acct = active_account(s)
    subject, body = compose(c, o, acct.sender_name if acct else "سيارة آب")
    html = render_html(body, acct.signature_html if acct else "")
    return render(request, "offer_preview.html", user, s, o=o, c=c, subject=subject, html=html)


# ---------------------------------------------------------------- ربط بريد الشركة

@app.get("/mail", response_class=HTMLResponse)
def mail_page(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    accounts = list(s.scalars(select(MailAccount).order_by(MailAccount.id)))
    status = {"microsoft365": bool(settings.ms_tenant_id and settings.ms_client_id and settings.ms_client_secret),
              "google": bool(settings.google_client_id and settings.google_refresh_token)}
    return render(request, "mail.html", user, s, accounts=accounts, status=status)


@app.post("/mail")
def mail_save(request: Request, provider: str = Form(...), sender_address: str = Form(...),
              sender_name: str = Form("سيارة آب"), signature_html: str = Form(""), reply_mailbox: str = Form(""),
              user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    for a in s.scalars(select(MailAccount)):
        a.active = False
    s.add(MailAccount(provider=provider, sender_address=sender_address.strip().lower(), sender_name=sender_name,
                      signature_html=signature_html, reply_mailbox=reply_mailbox.strip().lower(), active=True))
    flash(request, "رُبط بريد الشركة. أرسل رسالة تجربة للتأكد.")
    return back("/mail")


@app.post("/mail/smtp")
def mail_smtp(request: Request, password: str = Form(...), smtp_user: str = Form(""), smtp_host: str = Form(""),
              user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    """كلمة سر بريد SMTP (مثل Zoho) من الصفحة: تُختبر بالدخول دون إرسال، ثم تُحفظ مشفّرة ولا تُعرض أبدًا."""
    from ..auth import audit
    from ..mail.smtp import check_login
    from ..outreach import active_account
    from ..secretbox import seal
    acct = active_account(s)
    if acct is None or acct.provider != "smtp":
        flash(request, "اربط أولًا بريد SMTP (مثل Zoho) من «ربط / تغيير البريد».", "err")
        return back("/mail")
    login = (normalize_email(smtp_user) or acct.sender_address).strip().lower()
    host, why = check_login(login, password, smtp_host.strip().lower() or None)
    if not host:
        flash(request, f"لم يُحفظ شيء: {why}.", "err")
        return back("/mail")
    acct.smtp_host, acct.smtp_port, acct.smtp_user, acct.smtp_password_enc = host, 465, login, seal(password)
    audit(s, user, "mail_secret", user, provider="smtp", host=host)
    flash(request, f"نجح الاتصال بخادم البريد ({host}) وحُفظت كلمة السر مشفّرة. أرسل الآن «رسالة تجربة» للتأكيد النهائي.")
    return back("/mail")


@app.post("/mail/zeptomail")
def mail_zeptomail(request: Request, token: str = Form(...), user: User = Depends(require_admin),
                   s=Depends(get_db, scope="function")):
    """رمز إرسال Zoho ZeptoMail: يُختم مشفّرًا على حساب zeptomail، ثم تُرسَل رسالة تحقق لبريد المدير.
    لا يُفعّل المُرسِل الجديد (ولا يُعطّل الحالي) إلا بعد نجاح الإرسال فعليًا — فلا ينقطع إرسال رموز الدخول."""
    from ..auth import audit
    from ..mail.base import OutgoingEmail
    from ..mail.zeptomail import ZeptoMailProvider
    from ..secretbox import seal
    from ..sender import APPROVED_ADDR, APPROVED_NAME
    tok = (token or "").strip()
    if not tok:
        flash(request, "لم يُحفظ شيء: الرمز فارغ.", "err")
        return back("/mail")
    acct = s.scalar(select(MailAccount).where(MailAccount.provider == "zeptomail").order_by(MailAccount.id))
    if acct is None:
        acct = MailAccount(provider="zeptomail", sender_address=APPROVED_ADDR, sender_name=APPROVED_NAME,
                           reply_mailbox=APPROVED_ADDR, active=False)
        s.add(acct)
        s.flush()
    acct.smtp_password_enc = seal(tok)  # الرمز سرّ: يُختم ولا يُعرض أبدًا
    acct.sender_address, acct.sender_name, acct.reply_mailbox = APPROVED_ADDR, APPROVED_NAME, APPROVED_ADDR
    out = OutgoingEmail(to=user.email, from_addr=APPROVED_ADDR, from_name=APPROVED_NAME,
                        subject="[تجربة ZeptoMail] سيارة آب",
                        text="رسالة تحقق من منصة سيارة آب عبر ZeptoMail. إن وصلتك فالإرسال يعمل.",
                        html="<p dir=\"rtl\">رسالة تحقق من منصة <b>سيارة آب</b> عبر ZeptoMail — إن وصلتك فالإرسال يعمل ✅</p>",
                        reply_to=APPROVED_ADDR)
    res = ZeptoMailProvider(APPROVED_ADDR, acct).send(out)
    if not (res and res.accepted):
        audit(s, user, "mail_secret", user, provider="zeptomail", ok=False)
        flash(request, f"حُفظ الرمز مشفّرًا، لكن رسالة التحقق لم تُقبل: {res.detail if res else 'تعذّر الإرسال'}. "
                       "تأكد من توثيق النطاق في ZeptoMail وصحّة الرمز. لم يتغيّر المُرسِل الحالي.", "err")
        return back("/mail")
    for a in s.scalars(select(MailAccount)):   # لا نُفعّل الجديد إلا بعد نجاح الإرسال أعلاه
        a.active = (a.id == acct.id)
    acct.verified_at = now_utc()
    for camp in s.scalars(select(MarketingCampaign).where(MarketingCampaign.status.in_(("draft", "sending")))):
        camp.mail_account_id = acct.id
    audit(s, user, "mail_adopt", user, provider="zeptomail", addr=APPROVED_ADDR, ok=True)
    flash(request, f"نجحت رسالة التحقق عبر ZeptoMail إلى {user.email} وحُفظ الرمز مشفّرًا. اعتُمد ZeptoMail مُرسِلًا "
                   f"رسميًا لـ«{APPROVED_NAME} <{APPROVED_ADDR}>» وطُبِّق على الحملات. راجع بريدك للتأكيد النهائي.")
    return back("/mail")


@app.post("/mail/adopt-syarah")
def mail_adopt_syarah(request: Request, password: str = Form(...), user: User = Depends(require_admin),
                      s=Depends(get_db, scope="function")):
    """اعتماد «سيارة آب <syarahapp@mandoob.live>» مُرسِلًا رسميًا بخطوة واحدة آمنة:
    تُختبر كلمة سر صندوق Zoho بالدخول أولًا، ولا يُفعّل العنوان الجديد (ولا يُعطّل الحالي)
    إلا بعد نجاح الدخول — فلا ينقطع إرسال رموز الدخول ولا يُقفَل النظام إن فشلت كلمة السر."""
    from ..auth import audit
    from ..mail.smtp import check_login
    from ..secretbox import seal
    from ..sender import APPROVED_ADDR, APPROVED_NAME
    host, why = check_login(APPROVED_ADDR, password, "smtp.zoho.com")
    if not host:
        flash(request, f"لم يُعتمد العنوان ولم يتغيّر شيء: تعذّر الدخول إلى صندوق {APPROVED_ADDR} — {why}.", "err")
        return back("/mail")
    acct = s.scalar(select(MailAccount).where(MailAccount.provider == "smtp",
                    func.lower(MailAccount.sender_address) == APPROVED_ADDR).order_by(MailAccount.id))
    if acct is None:
        acct = MailAccount(provider="smtp", sender_address=APPROVED_ADDR)
        s.add(acct)
        s.flush()
    for a in s.scalars(select(MailAccount)):     # لا نُفعّل الجديد إلا بعد نجاح الدخول أعلاه
        a.active = (a.id == acct.id)
    acct.sender_name = APPROVED_NAME
    acct.reply_mailbox = APPROVED_ADDR           # تصل ردود العملاء إلى العنوان نفسه
    acct.smtp_host, acct.smtp_port, acct.smtp_user = host, 465, APPROVED_ADDR
    acct.smtp_password_enc = seal(password)
    acct.verified_at = None                      # يُثبَّت نهائيًا بأول رسالة تجربة ناجحة
    audit(s, user, "mail_adopt", user, provider="smtp", host=host, addr=APPROVED_ADDR)
    flash(request, f"نجح الدخول وحُفظت كلمة السر مشفّرة. اعتُمد «{APPROVED_NAME} <{APPROVED_ADDR}>» "
                   "مُرسِلًا رسميًا ولاستقبال الردود، وطُبِّق على كل الحملات المنتظرة. "
                   "أرسل الآن «رسالة تجربة» إلى بريدك للمراجعة النهائية.")
    return back("/mail")


@app.post("/mail/test")
def mail_test(request: Request, to: str = Form(""), message: str = Form(""), user: User = Depends(require_manager),
              s=Depends(get_db, scope="function")):
    from ..auth import provider_configured
    from ..mail import get_provider
    from ..mail.base import OutgoingEmail
    from ..outreach import active_account, render_html, render_text
    acct = active_account(s) or _404()
    to = (normalize_email(to) or user.email or "").strip()
    if not normalize_email(to):
        flash(request, "اكتب بريدًا صحيحًا في خانة «إلى»", "err")
        return back("/mail")
    if not provider_configured(acct):
        need = {"microsoft365": "MS_TENANT_ID و MS_CLIENT_ID و MS_CLIENT_SECRET",
                "smtp": "SMTP_HOST و SMTP_USER و SMTP_PASSWORD",
                "google": "GOOGLE_CLIENT_ID و GOOGLE_CLIENT_SECRET و GOOGLE_REFRESH_TOKEN"}.get(acct.provider, "")
        flash(request, ("اكتب كلمة سر البريد في خانة «كلمة سر البريد» بهذه الصفحة واضغط «حفظ واختبار الاتصال»، ثم أعد التجربة."
                        if acct.provider == "smtp" else
                        f"مفاتيح المزود غير مضبوطة على الخادم بعد ({need}). أضفها في مجموعة mandoob-secrets ثم أعد المحاولة."),
              "err")
        return back("/mail")
    body = message.strip() or "هذه رسالة تجربة من منصة «المندوب الذكي لسيارة اب» للتأكد من ربط البريد والتوقيع."
    try:
        res = get_provider(acct).send(OutgoingEmail(acct.sender_address, acct.sender_name, to,
                                                    "رسالة تجربة — المندوب الذكي لسيارة اب",
                                                    render_text(body, acct.signature_html),
                                                    render_html(body, acct.signature_html),
                                                    reply_to=acct.reply_mailbox or None))
        if res.accepted:
            first = acct.verified_at is None
            acct.verified_at = acct.verified_at or now_utc()
            flash(request, f"نجح الإرسال إلى {to}. " + ("البريد جاهز الآن: صار الدخول للجميع بكود البريد، "
                                                      "وأُوقف الدخول بكلمة المرور." if first else ""))
        else:
            flash(request, "فشل الإرسال: " + res.detail, "err")
    except Exception as e:
        flash(request, f"فشل الإرسال: {e}", "err")
    return back("/mail")


@app.post("/mail/sync")
def mail_sync(request: Request, user: User = Depends(current_user)):
    st = jobs.inbox_tick()
    flash(request, f"تمت المزامنة: {st.get('replies', 0)} رد، {st.get('delivered', 0)} تأكيد تسليم، "
                   f"{st.get('bounced', 0)} ارتداد")
    return back(request.headers.get("referer") or "/")


@app.post("/outreach/run")
def outreach_run(request: Request, ignore_window: str = Form(""), user: User = Depends(require_manager)):
    if not settings.auto_outreach_enabled:
        raise HTTPException(403, "الإرسال التلقائي معطّل في هذه المرحلة")
    from ..outreach import queue_offers, send_due
    with session_scope() as s:
        ids = [c.id for c in s.scalars(select(Campaign).where(Campaign.status == "active",
                                                              Campaign.send_enabled.is_(True)))]
    q = sum(queue_offers(cid)["queued"] for cid in ids)
    st = send_due(ignore_window=bool(ignore_window))
    flash(request, f"جُهزت {q} رسالة، أُرسلت {st['sent']}، فشلت {st['failed']}، مؤجلة (خارج النافذة/الحد) {st['held']}")
    return back(request.headers.get("referer") or "/")


# ---------------------------------------------------------------- صندوق التجربة

@app.get("/sandbox", response_class=HTMLResponse)
def sandbox_page(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    msgs = list(s.scalars(select(OutboundMessage).join(MailAccount, MailAccount.id == OutboundMessage.mail_account_id)
                          .where(MailAccount.provider == "sandbox", OutboundMessage.status.in_(["sent", "delivered", "bounced"]))
                          .order_by(OutboundMessage.id.desc()).limit(50)))
    return render(request, "sandbox.html", user, s, msgs=msgs)


@app.post("/sandbox/reply")
def sandbox_reply(request: Request, message_id: int = Form(...), text: str = Form(...),
                  user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..mail.sandbox import SandboxProvider
    m = s.get(OutboundMessage, message_id) or _404()
    SandboxProvider.inject_reply(from_addr=m.to_address, original_message_id=m.internet_message_id,
                                 thread_id=m.thread_id, subject=m.subject, text=text)
    jobs.inbox_tick()
    flash(request, "وصل الرد وعولج. افتح سجل الشركة لرؤية النتيجة.")
    return back(f"/companies/{m.company_id}")


# ---------------------------------------------------------------- الفريق

@app.get("/team", response_class=HTMLResponse)
def team(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    users = list(s.scalars(select(User).order_by(User.role, User.name)))
    perf = {}
    for u in users:
        perf[u.id] = {
            "open": s.scalar(select(func.count(Company.id)).where(Company.owner_id == u.id,
                                                                  Company.stage.in_(["contacted", "offer_sent", "needs_followup", "replied", "interested", "meeting"]))) or 0,
            "tasks": s.scalar(select(func.count(Task.id)).where(Task.owner_id == u.id, Task.status == "open")) or 0,
            "overdue": s.scalar(select(func.count(Task.id)).where(Task.owner_id == u.id, Task.status == "open",
                                                                  Task.due_at < now_utc())) or 0,
            "meetings": s.scalar(select(func.count(Meeting.id)).where(Meeting.owner_id == u.id)) or 0,
            "won": s.scalar(select(func.count(Company.id)).where(Company.owner_id == u.id, Company.stage == "won")) or 0,
        }
    return render(request, "team.html", user, s, users=users, perf=perf)


@app.post("/team")
async def team_save(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    form = await request.form()
    uid = form.get("id")
    u = s.get(User, int(uid)) if uid else None
    role = form.get("role", "rep")
    if role == "admin" and user.role != "admin":
        raise HTTPException(403)
    if u is None:
        email = (form.get("email") or "").strip().lower()
        if s.scalar(select(User.id).where(User.email == email)):
            flash(request, "البريد مستخدم مسبقًا", "err")
            return back("/team")
        from ..permissions import PROFILES
        u = User(email=email, name="", password_hash=hash_password(form.get("password") or os.urandom(16).hex()),
                 profile="sales_rep", scope="own", perms=dict(PROFILES["sales_rep"]["perms"]), created_by=user.id)
        s.add(u)
    u.name = form.get("name") or u.name
    u.phone = form.get("phone") or None
    u.role = role
    u.sectors = form.getlist("sectors")
    u.cities = form.getlist("cities")
    u.max_open_leads = int(form.get("max_open_leads") or 60)
    u.calendar_email = (form.get("calendar_email") or "").strip().lower() or None
    u.active = form.get("active") == "on"
    if form.get("password") and uid:
        u.password_hash = hash_password(form.get("password"))
    flash(request, "حُفظ المستخدم")
    return back("/team")


# ---------------------------------------------------------------- الإعدادات والاستيراد

@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    voice = jobs.get_setting("voice", {"enabled": False})
    integrations = {
        "Claude (الذكاء الاصطناعي)": settings.ai_enabled,
        "Google Places API": bool(settings.google_places_api_key),
        "Brave Search API": bool(settings.brave_search_api_key),
        "Microsoft 365": bool(settings.ms_client_id),
        "Google Workspace": bool(settings.google_client_id),
        "ElevenLabs (المكالمات)": bool(settings.elevenlabs_api_key),
    }
    from ..seed_test import verify as _verify_test
    return render(request, "settings.html", user, s, voice=voice, integrations=integrations, test_check=_verify_test(s),
                  customers=s.scalar(select(func.count(ExistingCustomer.id))),
                  suppressions=list(s.scalars(select(Suppression).order_by(Suppression.id.desc()).limit(50))))


@app.post("/settings/voice")
def settings_voice(request: Request, enabled: str = Form(""), user: User = Depends(require_manager)):
    if not settings.voice_calls_enabled:
        raise HTTPException(403, "الاتصال الآلي معطّل في هذه المرحلة")
    jobs.put_setting("voice", {"enabled": bool(enabled)})
    flash(request, "حُفظت إعدادات قناة الاتصال")
    return back("/settings")


@app.post("/settings/customers")
async def import_customers(request: Request, file: UploadFile = File(...), user: User = Depends(require_manager),
                           s=Depends(get_db, scope="function")):
    import csv
    import io
    text = (await file.read()).decode("utf-8-sig")
    n = 0
    for row in csv.DictReader(io.StringIO(text)):
        name = (row.get("name") or row.get("الاسم") or "").strip()
        if not name:
            continue
        s.add(ExistingCustomer(name=name, name_norm=normalize_name(name),
                               domain=domain_of(row.get("website") or row.get("email") or "") or None,
                               phone=normalize_phone(row.get("phone")), email=normalize_email(row.get("email"))))
        n += 1
    flash(request, f"استُورد {n} عميل حالي للاستبعاد")
    return back("/settings")


@app.post("/settings/directory")
async def import_directory(request: Request, file: UploadFile = File(...), campaign_id: int = Form(...),
                           directory_name: str = Form("directory"), user: User = Depends(require_manager)):
    from ..discovery.runner import _handle_candidate
    text = (await file.read()).decode("utf-8-sig")
    cands = DirectoryImportSource.parse_csv(text, directory_name)
    with session_scope() as s:
        camp = s.get(Campaign, campaign_id) or _404()
        cats = [(c.id, c.sector_key, c.label) for c in camp.categories]
        run = s.scalar(select(DiscoveryRun).where(DiscoveryRun.campaign_id == campaign_id,
                                                  DiscoveryRun.run_date == riyadh_today()))
        if run is None:
            run = DiscoveryRun(run_date=riyadh_today(), campaign_id=campaign_id, target=camp.daily_target,
                               status="partial", checkpoint={}, per_category={}, per_source={}, source_errors={}, log=[])
            s.add(run)
            s.flush()
        run_id = run.id
    from ..discovery.crawler import Crawler
    crawler = Crawler()
    outcomes = {}
    for cand in cands:
        cat_id = next((cid for cid, key, label in cats if key in (cand.activity or "") or label in (cand.activity or "")),
                      cats[0][0])
        o = _safe(_handle_candidate, run_id, cat_id, cand, crawler) or "error"
        outcomes[o] = outcomes.get(o, 0) + 1
    flash(request, "نتيجة الاستيراد: " + "، ".join(f"{k}: {v}" for k, v in outcomes.items()))
    return back("/companies")


@app.post("/settings/seed-test")
def settings_seed_test(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..auth import audit
    from ..seed_test import seed, verify
    res = seed(s)
    v = verify(s)
    audit(s, user, "seed_test_data", None, added=res["added"], total=v["test_customers"])
    flash(request, f"أُضيف {res['added']} سجل تجريبي — الإجمالي {v['test_customers']} (مسند {v['assigned']}، بانتظار التوزيع {v['unassigned']}"
                   + ("، لا يوجد موظفون بعد — أضفهم ثم اضغط الزر مرة أخرى لإسناد جزء منها" if not res["staff"] else "")
                   + f"). رسائل مرسلة: {v['messages_sent']}، "
                   f"مجدولة: {v['messages_queued']}، مكالمات: {v['calls']}.")
    return back("/companies?kind=test")


@app.post("/demo-view")
def toggle_demo_view(request: Request, on: str = Form(""), user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..auth import audit
    from ..training_demo import _set_demo_view
    _set_demo_view(s, bool(on))
    audit(s, user, "demo_view", None, on=bool(on))
    flash(request, "وضع العرض التدريبي مفعّل: تظهر البيانات التجريبية في الإحصائيات والتقارير." if on else
          "أُطفئ وضع العرض التدريبي: الإحصائيات للبيانات الحقيقية فقط.")
    return back(request.headers.get("referer") or "/")


@app.post("/settings/training")
def settings_training(request: Request, action: str = Form("create"), user: User = Depends(require_manager),
                      s=Depends(get_db, scope="function")):
    from ..auth import audit
    from ..training_demo import create, remove
    if action == "remove":
        n = remove(s)
        audit(s, user, "training_remove", None, removed=n)
        flash(request, f"حُذفت البيانات التدريبية ({n} شركة) وأُطفئ وضع العرض التدريبي.")
        return back("/settings")
    res = create(s)
    audit(s, user, "training_create", None, **{k: v for k, v in res.items() if isinstance(v, int)})
    flash(request, "البيانات التدريبية موجودة مسبقًا." if not res.get("offers") else
          f"أُنشئت بيانات تدريبية: {res['created']} شركة، {res['offers']} عرضًا (لم يُرسل أي منها)، {res['replies']} ردًا، "
          f"{res['tasks']} مهمة، {res['meetings']} اجتماعًا، {res['won']} صفقات، {res['calls']} مكالمات مسجلة. "
          "وضع العرض التدريبي مفعّل.")
    return back("/")


@app.post("/settings/suppress")
def add_suppression(request: Request, value: str = Form(...), user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    v = value.strip().lower()
    kind = "email" if "@" in v else ("phone" if normalize_phone(v) else "domain")
    v = normalize_phone(v) if kind == "phone" else v
    s.add(Suppression(kind=kind, value=v, channel="all", reason="أضيف يدويًا", source="manual"))
    flash(request, "أضيف إلى قائمة إيقاف التواصل")
    return back("/settings")


# ---------------------------------------------------------------- سجل التشغيل والتقارير

@app.get("/runs", response_class=HTMLResponse)
def runs(request: Request, user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    from ..directory import SOURCES as DSRC
    from ..health import classify, search_status
    from ..models import DirectoryRun
    rows = list(s.scalars(select(DiscoveryRun).order_by(DiscoveryRun.id.desc()).limit(30)))
    drows = list(s.scalars(select(DirectoryRun).order_by(DirectoryRun.id.desc()).limit(15)))
    return render(request, "runs.html", user, s, rows=rows, drows=drows, DSRC=DSRC, classify=classify,
                  health=search_status(s))


@app.get("/daily-report", response_class=HTMLResponse)
def daily_report_page(request: Request, day: str = "", user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    d = _safe_day(day)
    from ..directory import daily_by_source
    from ..goal import achieved as _ach, shortfall_reason as _why, target as _goal
    g_n, g_t = _ach(s, d), _goal(s)
    return render(request, "daily_report.html", user, s, r=daily_report(s, d), by_src=daily_by_source(s, d),
                  goal_n=g_n, goal_t=g_t, goal_why=_why(s, d) if g_n < g_t else "")


@app.get("/notifications", response_class=HTMLResponse)
def notifications(request: Request, user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    rows = list(s.scalars(select(Notification).where(Notification.user_id == user.id)
                          .order_by(Notification.id.desc()).limit(100)))
    page = render(request, "notifications.html", user, s, rows=rows)
    for n in rows:
        n.read = True
    return page


# ---------------------------------------------------------------- البحث الآلي عن العملاء

AUTO_EXAMPLE = ("ابحث لي يوميًا في الرياض وجدة والدمام عن المنشآت وأصحاب الأنشطة الذين يستخدمون سيارات في عملهم. "
                "اجمع لي اسم كل عميل، ورقم التواصل، والبريد الإلكتروني، والمدينة، والدليل الذي وجدت منه أنه يستخدم مركبات.")


@app.get("/auto-search", response_class=HTMLResponse)
def auto_search_page(request: Request, user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    camps = list(s.scalars(select(Campaign).where(Campaign.name.like("البحث الآلي%")).order_by(Campaign.id.desc())))
    runs = {c.id: s.scalar(select(DiscoveryRun).where(DiscoveryRun.campaign_id == c.id)
                           .order_by(DiscoveryRun.id.desc())) for c in camps}
    return render(request, "auto_search.html", user, s, camps=camps, runs=runs, example=AUTO_EXAMPLE,
                  ai_ready=settings.ai_enabled)


@app.post("/auto-search")
def auto_search_create(request: Request, text: str = Form(...), daily_target: int = Form(400),
                       user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..discovery.agent import plan_queries
    parsed = parse_request(text, daily_target)
    cities = list(dict.fromkeys(c for cat in parsed["categories"] for c in cat["cities"]))
    camp = Campaign(name="البحث الآلي — " + "، ".join(cities[:4]), request_text=text, status="active",
                    daily_target=parsed["daily_target"], exclusions=parsed["exclusions"],
                    exclude_existing_customers=parsed["exclude_existing_customers"], send_enabled=False,
                    created_by=user.id, approved_at=now_utc())
    s.add(camp)
    s.flush()
    for c in parsed["categories"]:
        queries = plan_queries(text if len(parsed["categories"]) == 1 else c["label"], c["cities"])
        if len(parsed["categories"]) > 1:
            queries = list(dict.fromkeys(c["keywords_ar"] + queries))
        s.add(Category(campaign_id=camp.id, sector_key=c["sector_key"], label=c["label"], cities=c["cities"],
                       keywords_ar=queries, keywords_en=[q for q in c["keywords_en"] if q not in queries],
                       priority=c["priority"], priority_signals=c["priority_signals"], quota=c["quota"],
                       is_experiment=c.get("is_experiment", False)))
    flash(request, "جُهّز البحث الآلي. اضغط «ابحث الآن» لأول دفعة، وسيعمل يوميًا في وقت الاكتشاف المحدد.")
    return back(f"/auto-search#camp-{camp.id}")


@app.post("/auto-search/{cid}/run")
def auto_search_run(cid: int, request: Request, batch: int = Form(20), user: User = Depends(require_manager),
                    s=Depends(get_db, scope="function")):
    from ..discovery.runner import run_campaign_discovery
    camp = s.get(Campaign, cid) or _404()
    if camp.status != "active":
        flash(request, "الحملة موقوفة", "err")
        return back("/auto-search")
    _bg(run_campaign_discovery, cid, max_new=max(1, min(batch, 400)))
    flash(request, f"بدأ البحث الآلي على الخادم (دفعة حتى {batch} عميل مكتمل جديد). تظهر النتائج هنا تباعًا.")
    return back(f"/today?campaign={cid}")


def _period(mode: str, day: str, date_from: str, date_to: str):
    """(من، إلى، رسالة خطأ). يومي: يوم واحد (اليوم افتراضيًا). فترة: من/إلى شاملين يومي البداية والنهاية."""
    def d(x):
        try:
            return date.fromisoformat(x) if x else None
        except ValueError:
            return None
    today = riyadh_today()
    if mode == "range":
        a, b = d(date_from) or today, d(date_to) or today
        if b < a:
            return a, b, "تاريخ النهاية قبل تاريخ البداية — عدّل الفترة ثم اضغط «عرض»."
        if (b - a).days > 366:
            return a, b, "الفترة أطول من سنة — اختر فترة أقصر."
        return a, b, None
    x = d(day) or today
    return x, x, None


@app.get("/today", response_class=HTMLResponse)
def today_page(request: Request, mode: str = "day", day: str = "", date_from: str = Query("", alias="from"),
               date_to: str = Query("", alias="to"), campaign: Optional[int] = None,
               user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    """استعراض العملاء حسب تاريخ الجمع (يوم أو فترة) — قراءة فقط: لا بحث جديد ولا تكلفة إضافية."""
    from ..reports import customers_in_period
    mode = "range" if mode == "range" else "day"
    a, b, err = _period(mode, day, date_from, date_to)
    t = customers_in_period(s, user, a, b, campaign) if not err else None
    return render(request, "today.html", user, s, t=t, err=err, mode=mode, a=a, b=b, campaign=campaign,
                  csum=_csum(s, [r["c"] for r in t["rows"]]) if t else {},
                  qs=str(request.query_params), camps=list(s.scalars(select(Campaign).where(
                      func.coalesce(Campaign.kind, "") != "social").order_by(Campaign.id.desc()))))


@app.get("/today.xlsx")
def today_xlsx(request: Request, mode: str = "day", day: str = "", date_from: str = Query("", alias="from"),
               date_to: str = Query("", alias="to"), campaign: Optional[int] = None,
               user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    from ..reports import customers_in_period, export_today_xlsx
    a, b, err = _period("range" if mode == "range" else "day", day, date_from, date_to)
    if err:
        raise HTTPException(400, err)
    data = export_today_xlsx(customers_in_period(s, user, a, b, campaign), s)
    name = a.isoformat() if a == b else f"{a.isoformat()}_to_{b.isoformat()}"
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename=customers-{name}.xlsx"})


# ---------------------------------------------------------------- اطلب عرضًا لأسطولك (صفحة عامة)

@app.get("/request-quote", response_class=HTMLResponse)
def request_quote_page(request: Request, s=Depends(get_db, scope="function")):
    p = request.query_params
    offers = list(s.scalars(select(Offer).where(Offer.approved.is_(True), Offer.audience != "partner")))
    return templates.TemplateResponse(request, "request_quote.html", {
        "user": None, "flash": request.session.pop("flash", None), "path": request.url.path, "offers": offers,
        "src": p.get("src", ""), "ref": p.get("ref", ""), "utm": p.get("utm_campaign", ""), "done": p.get("done")})


@app.post("/request-quote")
def request_quote_submit(request: Request, company_name: str = Form(...), city: str = Form(...),
                         vehicles: str = Form(""), activity: str = Form(""), offer_id: str = Form(""),
                         service_text: str = Form(""), contact_name: str = Form(...), phone: str = Form(""),
                         email: str = Form(""), preferred_channel: str = Form("phone"), consent: str = Form(""),
                         notes: str = Form(""), src: str = Form(""), ref: str = Form(""), utm: str = Form(""),
                         website_url: str = Form(""), s=Depends(get_db, scope="function")):
    from ..leads import create_lead, hash_ip, normalize_source, too_many
    if website_url:  # حقل مخفي لاصطياد البرامج الآلية
        return back("/request-quote?done=1")
    if not consent or not (normalize_phone(phone) or normalize_email(email)):
        flash(request, "يرجى إدخال رقم جوال أو بريد صحيح والموافقة على التواصل", "err")
        return back(f"/request-quote?src={src}&ref={ref}&utm_campaign={utm}")
    ip = hash_ip(request.client.host if request.client else None, settings.secret_key)
    if too_many(s, ip):
        flash(request, "تم استلام عدة طلبات من هذا الجهاز. سنتواصل معكم قريبًا.", "err")
        return back("/request-quote")
    try:
        nveh = max(0, min(int(vehicles), 100000)) if vehicles.strip() else None
    except ValueError:
        nveh = None
    create_lead(s, company_name=company_name, city=city, vehicles=nveh,
                activity=activity if activity in SECTORS else None,
                offer_id=int(offer_id) if offer_id.isdigit() else None, service_text=service_text,
                contact_name=contact_name, phone=phone, email=email,
                preferred_channel=preferred_channel if preferred_channel in ("phone", "email", "whatsapp") else "phone",
                source=normalize_source(src, ref, utm), notes=notes, ip_hash=ip)
    return back("/request-quote?done=1")


@app.get("/leads", response_class=HTMLResponse)
def leads_page(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..leads import source_label
    from ..models import InboundLead
    rows = list(s.scalars(select(InboundLead).order_by(InboundLead.id.desc()).limit(200)))
    companies_ = {c.id: c for c in s.scalars(select(Company).where(Company.id.in_([r.company_id for r in rows if r.company_id])))}
    base = settings.public_base_url.rstrip("/")
    return render(request, "leads.html", user, s, rows=rows, companies=companies_, source_label=source_label,
                  link=f"{base}/request-quote")


@app.get("/weekly-report", response_class=HTMLResponse)
def weekly_report_page(request: Request, day: str = "", user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..reports import weekly_by_source, weekly_segments
    d = _safe_day(day)
    w = weekly_segments(s, d)
    return render(request, "weekly_report.html", user, s, w=w, by_source=weekly_by_source(s, d), prev=(w["start"] - timedelta(days=7)).isoformat(),
                  next=(w["start"] + timedelta(days=7)).isoformat())


# ---------------------------------------------------------------- الموظفون والصلاحيات (بوابة الإدارة)

def _perm_form(form) -> tuple[str, str, dict]:
    from ..docs import doc_perms
    from ..permissions import ACTION_PERMS, DATA_PERMS, MARKETING_PERMS, PROFILES, SECURITY_PERMS
    # صلاحيات العقود والعروض والأمن والتسويق مستقلة عن إعداد المبيعات: تُقرأ دائمًا من النموذج (تبدأ مغلقة)
    indep = {k: form.get(k) == "on" for k in list(doc_perms()) + list(SECURITY_PERMS) + list(MARKETING_PERMS)}
    profile = form.get("profile") or "sales_rep"
    if profile in PROFILES and profile != "custom" and not form.get("customize"):
        return profile, PROFILES[profile]["scope"], {**dict(PROFILES[profile]["perms"]), **indep}
    perms = {k: form.get(k) == "on" for k in list(DATA_PERMS) + list(ACTION_PERMS)}
    perms.update(indep)
    scope = form.get("scope") if form.get("scope") in ("own", "team", "all") else "own"
    return "custom" if form.get("customize") else profile, scope, perms


def _manager_perm_form(form) -> dict:
    """صلاحيات مدير القسم: أقسام القائمة + الطوارئ + مراكز التسويق/الأمن + العقود — تبدأ مغلقة.
    يرى كل العملاء في الأقسام الممنوحة (scope=all)، فلا نقرأ صلاحيات المندوب التفصيلية."""
    from ..docs import doc_perms
    from ..permissions import MARKETING_PERMS, SECURITY_PERMS
    from .. import sections as SECT
    keys = list(SECT.MANAGER_SECTION_KEYS) + ["emergency"] + list(MARKETING_PERMS) + list(SECURITY_PERMS) + list(doc_perms())
    return {k: form.get(k) == "on" for k in keys}


@app.get("/staff", response_class=HTMLResponse)
def staff_page(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..models import AuditLog
    from ..permissions import ACTION_PERMS, DATA_PERMS, PROFILES, SCOPES, describe
    users = list(s.scalars(select(User).order_by(User.active.desc(), User.role, User.name)))
    counts = {u.id: s.scalar(select(func.count(Company.id)).where(Company.owner_id == u.id)) or 0 for u in users}
    audit_rows = list(s.scalars(select(AuditLog).where(AuditLog.action != "login").order_by(AuditLog.id.desc()).limit(60)))
    from ..auth import mail_ready
    from ..permissions import MARKETING_PERMS, SECURITY_PERMS
    return render(request, "staff.html", user, s, users=users, counts=counts, audit_rows=audit_rows, describe=describe,
                  PROFILES=PROFILES, SCOPES=SCOPES, DATA_PERMS=DATA_PERMS, ACTION_PERMS=ACTION_PERMS,
                  DOC_PERMS=__import__('mandoob.docs', fromlist=['x']).doc_perms(), SECURITY_PERMS=SECURITY_PERMS,
                  MARKETING_PERMS=MARKETING_PERMS,
                  portal_link=settings.public_base_url.rstrip("/") + "/portal/login", mail_ok=mail_ready(s))


@app.post("/staff/add")
async def staff_add(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..auth import audit, send_invite_email
    form = await request.form()
    email = (form.get("email") or "").strip().lower()
    name = (form.get("name") or "").strip()
    if not email or "@" not in email or not name:
        flash(request, "أدخل الاسم والبريد الوظيفي", "err")
        return back("/staff")
    if s.scalar(select(User.id).where(User.email == email)):
        flash(request, "هذا البريد مسجل مسبقًا", "err")
        return back("/staff")
    role = "manager" if form.get("portal") == "admin" and user.role == "admin" else "rep"
    if role == "manager":
        # مدير جديد يبدأ مغلقًا تمامًا — المالك يمنحه الأقسام من صفحته
        profile, scope, perms = "custom", "all", {}
    else:
        profile, scope, perms = _perm_form(form)
    u = User(name=name, email=email, team=(form.get("team") or "").strip() or None, role=role, profile=profile,
             scope=scope, perms=perms, password_hash=hash_password(os.urandom(16).hex()), created_by=user.id)
    s.add(u)
    s.flush()
    audit(s, user, "add_user", u, email=email, team=u.team, role=role, profile=profile, scope=scope, perms=perms)
    sent = send_invite_email(s, u) if role == "rep" else False
    flash(request, f"أُضيف {name}. " + ("أُرسل له رابط بوابة الموظفين على بريده." if sent else
                                         "لم يُرسل البريد (بريد الشركة غير مربوط) — أرسل له رابط البوابة يدويًا."))
    return back(f"/staff/{u.id}")


@app.get("/staff/{uid}", response_class=HTMLResponse)
def staff_edit(uid: int, request: Request, q: str = "", user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..models import AuditLog
    from ..permissions import ACTION_PERMS, DATA_PERMS, PROFILES, SCOPES
    u = s.get(User, uid) or _404()
    assigned = list(s.scalars(select(Company).where(Company.owner_id == uid).order_by(Company.name).limit(300)))
    found = []
    if q:
        found = list(s.scalars(select(Company).where(Company.name.like(f"%{q}%") | Company.domain.like(f"%{q}%"))
                               .order_by(Company.name).limit(50)))
    colleagues = list(s.scalars(select(User).where(User.active.is_(True), User.id != uid).order_by(User.name)))
    audit_rows = list(s.scalars(select(AuditLog).where(AuditLog.target_user_id == uid).order_by(AuditLog.id.desc()).limit(40)))
    open_tasks = s.scalar(select(func.count(Task.id)).where(Task.owner_id == uid, Task.status == "open")) or 0
    from ..permissions import MARKETING_PERMS, SECURITY_PERMS
    from .. import security as SEC
    from .. import sections as SECT
    return render(request, "staff_edit.html", user, s, u=u, assigned=assigned, found=found, q=q, colleagues=colleagues,
                  audit_rows=audit_rows, open_tasks=open_tasks, PROFILES=PROFILES, SCOPES=SCOPES,
                  DATA_PERMS=DATA_PERMS, ACTION_PERMS=ACTION_PERMS,
                  DOC_PERMS=__import__('mandoob.docs', fromlist=['x']).doc_perms(), SECURITY_PERMS=SECURITY_PERMS,
                  MARKETING_PERMS=MARKETING_PERMS, SECTION_PERMS=SECT.SECTION_PERMS, MANAGER_SECTION_KEYS=SECT.MANAGER_SECTION_KEYS,
                  sec_devices=SEC.devices_of(s, uid), sec_sessions=[x for x in SEC.active_sessions(s) if x["user_id"] == uid])


@app.post("/staff/{uid}/update")
async def staff_update(uid: int, request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..auth import audit
    u = s.get(User, uid) or _404()
    if u.role == "admin" and user.role != "admin":
        raise HTTPException(403)
    form = await request.form()
    before = {"team": u.team, "profile": u.profile, "scope": u.scope, "perms": dict(u.perms or {}), "name": u.name}
    u.name = (form.get("name") or u.name).strip()
    u.team = (form.get("team") or "").strip() or None
    if u.role == "manager":
        # مدير القسم: صلاحيات الأقسام فقط، ويرى كل العملاء في الأقسام الممنوحة
        u.profile, u.scope, u.perms = "custom", "all", _manager_perm_form(form)
    else:
        profile, scope, perms = _perm_form(form)
        u.profile, u.scope, u.perms = profile, scope, perms
    after = {"team": u.team, "profile": u.profile, "scope": u.scope, "perms": dict(u.perms or {}), "name": u.name}
    audit(s, user, "update_permissions", u, before=before, after=after)
    flash(request, "حُفظت الصلاحيات، وتسري فورًا على أي طلب جديد من الموظف.")
    return back(f"/staff/{uid}")


@app.post("/staff/{uid}/assign")
async def staff_assign(uid: int, request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..auth import audit
    u = s.get(User, uid) or _404()
    form = await request.form()
    ids = [int(x) for x in form.getlist("company_ids") if str(x).isdigit()]
    names = []
    for c in s.scalars(select(Company).where(Company.id.in_(ids))):
        prev = c.owner.name if c.owner else None
        c.owner_id = u.id
        for t in s.scalars(select(Task).where(Task.company_id == c.id, Task.status == "open")):
            t.owner_id = u.id
        if c.next_followup_at is not None:  # المتابعة المعلّقة تنتقل مع المسؤول الجديد
            c.next_followup_owner_id = u.id
        log_activity(s, c.id, "assigned", f"أُسندت الشركة إلى {u.name}", f"بواسطة {user.name}" + (f" (كانت لدى {prev})" if prev else ""),
                     user_id=user.id)
        names.append(c.name)
    if names:
        audit(s, user, "assign_customers", u, companies=names)
    flash(request, f"أُسند {len(names)} عميل إلى {u.name}")
    return back(f"/staff/{uid}")


@app.post("/staff/{uid}/deactivate")
def staff_deactivate(uid: int, request: Request, transfer_to: Optional[int] = Form(None),
                     user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..auth import audit
    u = s.get(User, uid) or _404()
    if u.id == user.id or (u.role == "admin" and user.role != "admin"):
        raise HTTPException(403, "لا يمكن إيقاف هذا الحساب")
    u.active = False
    u.session_version = (u.session_version or 1) + 1  # يغلق جلساته المفتوحة فورًا
    for lc in s.scalars(select(LoginCode).where(LoginCode.user_id == uid, LoginCode.used.is_(False))):
        lc.revoked = True
    moved = 0
    target = s.get(User, transfer_to) if transfer_to else None
    if target is not None and target.active:
        for c in s.scalars(select(Company).where(Company.owner_id == uid)):
            c.owner_id = target.id
            if c.next_followup_owner_id == uid or (c.next_followup_at is not None and not c.next_followup_owner_id):
                c.next_followup_owner_id = target.id  # المتابعة المعلّقة تنتقل مع العميل
            log_activity(s, c.id, "assigned", f"نُقلت الشركة من {u.name} إلى {target.name}",
                         "إيقاف حساب الموظف — سجل العروض والمحادثات محفوظ", user_id=user.id)
            moved += 1
        # متابعات معلّقة لعملاء لم يَعُد يملكهم الموظف لكنها مسجّلة باسمه
        for c in s.scalars(select(Company).where(Company.next_followup_owner_id == uid)):
            c.next_followup_owner_id = target.id
        for t in s.scalars(select(Task).where(Task.owner_id == uid, Task.status == "open")):
            t.owner_id = target.id
    audit(s, user, "deactivate", u, transferred_to=target.name if target else None, customers_moved=moved)
    flash(request, f"أُوقف حساب {u.name} وأُغلقت جلساته" + (f"، ونُقل {moved} عميل ومتابعاتهم إلى {target.name}" if target else ""))
    return back(f"/staff/{uid}")


@app.post("/staff/{uid}/activate")
def staff_activate(uid: int, request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..auth import audit
    u = s.get(User, uid) or _404()
    u.active = True
    audit(s, user, "activate", u)
    flash(request, f"أُعيد تفعيل {u.name}")
    return back(f"/staff/{uid}")


@app.post("/staff/{uid}/invite")
def staff_invite(uid: int, request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from ..auth import audit, send_invite_email
    u = s.get(User, uid) or _404()
    ok = send_invite_email(s, u)
    if ok:
        audit(s, user, "invite", u)
    flash(request, "أُرسلت الدعوة" if ok else "تعذر الإرسال: اربط بريد الشركة أولًا", "ok" if ok else "err")
    return back(f"/staff/{uid}")


# ---------------------------------------------------------------- بوابة الموظفين

_PHONE_RX = None


def mask_text(u: User, text: str | None) -> str:
    """يحجب الأرقام والإيميلات من النصوص الحرة إن لم يكن للموظف حق رؤيتها."""
    import re
    from ..permissions import can
    t = text or ""
    if not can(u, "see_phone"):
        t = re.sub(r"(?:\+|00)?[\d٠-٩][\d٠-٩\s\-()]{7,}[\d٠-٩]", "••• مخفي •••", t)
    if not can(u, "see_email"):
        t = re.sub(r"[\w.+\-]+@[\w\-]+\.[\w.\-]+", "••• مخفي •••", t)
    return t


def _portal_base_query(s, u: User, q: str = ""):
    from ..permissions import can, scoped
    qq = scoped(select(Company), s, u).where(Company.data_status.in_(["complete", "incomplete"]))
    if q:
        conds = [Company.name.like(f"%{q}%"), Company.activity.like(f"%{q}%"), Company.city.like(f"%{q}%")]
        from ..models import Contact
        digits = "".join(ch for ch in q if ch.isdigit())
        if can(u, "see_phone") and len(digits) >= 5:
            conds.append(Company.id.in_(select(Contact.company_id).where(Contact.kind == "phone", Contact.value.like(f"%{digits}%"))))
        if can(u, "see_email") and "@" in q or (can(u, "see_email") and "." in q):
            conds.append(Company.id.in_(select(Contact.company_id).where(Contact.kind == "email", Contact.value.like(f"%{q.lower()}%"))))
        from sqlalchemy import or_
        qq = qq.where(or_(*conds))
    return qq


def _portal_rows(s, u: User, q: str = "", page: int = 1, per: int | None = None):
    """صفوف صفحة «عملائي»: تحميل جهات الاتصال دفعة واحدة، وتجميع العروض والردود والمتابعات القادمة
    باستعلام واحد لكل نوع (بدل استعلام لكل عميل). per=None يجلب الكل (للتصدير)، وإلا صفحة واحدة فقط."""
    from sqlalchemy.orm import selectinload

    from ..permissions import can
    qq = _portal_base_query(s, u, q).options(selectinload(Company.contacts)) \
        .order_by(Company.next_action_at.is_(None), Company.next_action_at, Company.name)
    if per is not None:
        qq = qq.offset((page - 1) * per).limit(per)
    page_companies = list(s.scalars(qq))
    ids = [c.id for c in page_companies]
    offers, replies, nexts = {}, {}, {}
    if ids:
        if can(u, "see_offers"):
            for o in s.scalars(select(OutboundMessage).where(OutboundMessage.company_id.in_(ids), OutboundMessage.kind == "offer",
                                                             OutboundMessage.sent_at.isnot(None)).order_by(OutboundMessage.id.desc())):
                offers.setdefault(o.company_id, o)        # الأحدث أولًا (id تنازلي)
        if can(u, "see_replies"):
            for r in s.scalars(select(InboundMessage).where(InboundMessage.company_id.in_(ids), InboundMessage.message_type == "reply")
                               .order_by(InboundMessage.received_at.desc())):
                replies.setdefault(r.company_id, r)
        for t in s.scalars(select(Task).where(Task.company_id.in_(ids), Task.status == "open").order_by(Task.due_at)):
            nexts.setdefault(t.company_id, t)             # الأقرب موعدًا أولًا
    rows = []
    for c in page_companies:
        ph, em = c.primary("phone"), c.primary("email")
        rows.append({"c": c, "phone": format_phone_display(ph.value) if ph and can(u, "see_phone") else None,
                     "email": em.value if em and can(u, "see_email") else None,
                     "phone_src": ph.source_url if ph and can(u, "see_phone") else None,
                     "phones": [(format_phone_display(x.value), x.source_url) for x in _owned_phones(c)] if can(u, "see_phone") else [],
                     "email_src": em.source_url if em and can(u, "see_email") else None,
                     "offer": offers.get(c.id), "reply": replies.get(c.id), "next": nexts.get(c.id)})
    return rows


# ================================================================ «🎁 هدية الفريق»
# ملف فرص مبيعات يومي ترفعه الإدارة مرة واحدة، فيراه كل الفريق مع «استلام العميل» وتسجيل التواصل.

def _tg_view(request, s, user, *, base: str, is_admin: bool, bid: int = 0,
             q: str = "", city: str = "", sector: str = "", page: int = 1,
             tab: str = "available", owner: str = ""):
    from .. import team_gift as TG
    from ..permissions import can
    batches = TG.list_batches(s, include_drafts=is_admin)
    batch = None
    if bid:
        batch = s.get(TG.TeamGiftBatch, bid)
        if batch is not None and not is_admin and batch.status != "published":
            batch = None
    if batch is None:
        batch = TG.latest_batch(s)
    if batch is None and is_admin:
        batch = s.scalar(select(TG.TeamGiftBatch).order_by(TG.TeamGiftBatch.id.desc()).limit(1))
    # التبويبات: المتاحة (افتراضي) · عملائي · الكل/حسب الموظف (للمدير فقط)
    if tab not in ("available", "mine", "all"):
        tab = "available"
    if tab == "all" and not is_admin:
        tab = "available"
    scope = tab
    owner_id = None
    if tab == "mine":
        owner_id = user.id
    elif tab == "all" and owner and owner.isdigit():
        owner_id = int(owner)
    leads, total, filters = ([], 0, {"cities": [], "sectors": []})
    counts = {"available": 0, "mine": 0, "claimed": 0}
    owners = []
    breakdown = []
    if batch is not None:
        leads, total, filters = TG.batch_leads(s, batch.id, q=q, city=city, sector=sector,
                                               scope=scope, owner_id=owner_id, page=page)
        counts = TG.scope_counts(s, batch.id, user.id)
        if is_admin:
            owners = TG.claimed_owners(s, batch.id)
            if tab == "all":
                breakdown = TG.owner_breakdown(s, batch.id)
    per = 60
    pages = max(1, (total + per - 1) // per)
    return render(request, "team_gift.html", user, s, base=base, is_admin_view=is_admin,
                  batch=batch, batches=batches, leads=leads, total=total,
                  filters=filters, q=q, city=city, sector=sector, page=max(1, page), pages=pages,
                  tab=tab, owner=owner, counts=counts, owners=owners, breakdown=breakdown,
                  touch_status=TG.TOUCH_STATUS, can_claim=(can(user, "update_status") or _is_admin(user)))


def _tg_claim(request, s, user, base: str, lead_id: int):
    from .. import team_gift as TG
    lead = s.get(TG.TeamGiftLead, lead_id)
    if lead is None:
        raise HTTPException(404)
    batch = s.get(TG.TeamGiftBatch, lead.batch_id)
    if batch is None or (batch.status != "published" and not _is_admin(user)):
        raise HTTPException(404)
    ok, msg = TG.claim(s, lead, user)
    flash(request, msg, "ok" if ok else "err")
    return back(_safe_back(request, f"{base}?bid={lead.batch_id}"))


def _tg_touch(request, s, user, base: str, lead_id: int, status: str, note: str, next_at: str, confirm: str):
    from .. import team_gift as TG
    lead = s.get(TG.TeamGiftLead, lead_id)
    if lead is None:
        raise HTTPException(404)
    batch = s.get(TG.TeamGiftBatch, lead.batch_id)
    if batch is None or (batch.status != "published" and not _is_admin(user)):
        raise HTTPException(404)
    due = None
    if next_at:
        try:
            due = riyadh_to_utc(datetime.fromisoformat(next_at))
        except ValueError:
            due = None
    ok, msg = TG.touch(s, lead, user, status, note, due, confirm=bool(confirm))
    flash(request, msg, "ok" if ok else "err")
    return back(_safe_back(request, f"{base}?bid={lead.batch_id}"))


def _is_admin(user) -> bool:
    from ..permissions import is_admin
    return is_admin(user)


# -------- بوابة الإدارة: الرفع والمعاينة والنشر
@app.get("/team-gift", response_class=HTMLResponse)
def team_gift_admin(request: Request, bid: int = 0, q: str = "", city: str = "", sector: str = "", page: int = 1,
                    tab: str = "available", owner: str = "",
                    user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    return _tg_view(request, s, user, base="/team-gift", is_admin=True, bid=bid, q=q, city=city,
                    sector=sector, page=page, tab=tab, owner=owner)


@app.get("/team-gift/upload", response_class=HTMLResponse)
def team_gift_upload_form(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    return render(request, "team_gift_upload.html", user, s, batch=None, parsed_ok=False)


@app.post("/team-gift/upload")
async def team_gift_upload(request: Request, file: UploadFile = File(...),
                           user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from .. import team_gift as TG
    from ..auth import audit
    data = await file.read()
    if len(data) > 15 * 1024 * 1024:
        flash(request, "الملف أكبر من الحدّ المسموح (15 ميجابايت). استخدم ملف Excel أصغر.", "err")
        return back("/team-gift/upload")
    try:
        r = TG.ingest_file(s, user, data, file.filename or "leads.xlsx")
    except TG.UploadError as e:
        flash(request, str(e), "err")
        return back("/team-gift/upload")
    batch, c = r["batch"], r["counts"] or {}
    if r["dup_file"]:
        flash(request, f"هذا الملف مرفوع سابقًا في «{batch.title}» — حُفظت كل الملاحظات والإسنادات ولم يتكرر شيء.", "ok")
    elif r["created"]:
        flash(request, f"بدأت «{batch.title}»: أُضيفت {r['added']} منشأة"
                       + (f" (تجاوزت {r['skipped']} مكررة)" if r['skipped'] else "")
                       + f" — الإجمالي {c.get('total',0)} (جديدة {c.get('new',0)}، تحتاج مراجعة {c.get('needs_review',0)}).")
    else:
        extra = f" وأُشعِر {r['notified']} من الفريق بالإضافة." if r.get("notified") else ""
        flash(request, f"دُمج الملف في «{batch.title}»: أُضيفت {r['added']} منشأة جديدة"
                       + (f" (تجاوزت {r['skipped']} موجودة مسبقًا)" if r['skipped'] else "")
                       + f" — الإجمالي الآن {c.get('total',0)}.{extra}")
    audit(s, user, "team_gift_upload", user, batch=batch.id, created=r["created"], added=r["added"],
          skipped=r["skipped"], total=c.get("total", 0))
    return back(f"/team-gift/{batch.id}")


@app.get("/team-gift/{bid}", response_class=HTMLResponse)
def team_gift_batch(bid: int, request: Request, q: str = "", city: str = "", sector: str = "", page: int = 1,
                    tab: str = "available", owner: str = "",
                    user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    return _tg_view(request, s, user, base="/team-gift", is_admin=True, bid=bid, q=q, city=city,
                    sector=sector, page=page, tab=tab, owner=owner)


@app.post("/team-gift/{bid}/publish")
def team_gift_publish(bid: int, request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from .. import team_gift as TG
    from ..auth import audit
    batch = s.get(TG.TeamGiftBatch, bid)
    if batch is None:
        raise HTTPException(404)
    already = batch.status == "published"
    n = TG.publish(s, batch, user)
    audit(s, user, "team_gift_publish", user, batch=bid, notified=n)
    if already and n == 0:
        flash(request, "الدفعة منشورة سابقًا — لم يتكرر الإشعار.", "ok")
    else:
        flash(request, f"نُشرت هدية الفريق وأُشعِر {n} من الفريق. يراها الجميع الآن.")
    return back(f"/team-gift/{bid}")


@app.post("/team-gift/{bid}/lead/{lead_id}/claim")
def team_gift_claim(bid: int, lead_id: int, request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    return _tg_claim(request, s, user, "/team-gift", lead_id)


@app.post("/team-gift/{bid}/lead/{lead_id}/touch")
def team_gift_touch(bid: int, lead_id: int, request: Request, status: str = Form(""), note: str = Form(""),
                    next_at: str = Form(""), confirm: str = Form(""),
                    user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    return _tg_touch(request, s, user, "/team-gift", lead_id, status, note, next_at, confirm)


# -------- بوابة الموظفين: المشاهدة والاستلام وتسجيل التواصل
@app.get("/portal/team-gift", response_class=HTMLResponse)
def portal_team_gift(request: Request, bid: int = 0, q: str = "", city: str = "", sector: str = "", page: int = 1,
                     tab: str = "available", owner: str = "",
                     user: User = Depends(staff_user), s=Depends(get_db, scope="function")):
    return _tg_view(request, s, user, base="/portal/team-gift", is_admin=False, bid=bid, q=q, city=city,
                    sector=sector, page=page, tab=tab, owner=owner)


@app.post("/portal/team-gift/lead/{lead_id}/claim")
def portal_team_gift_claim(lead_id: int, request: Request, user: User = Depends(staff_user), s=Depends(get_db, scope="function")):
    return _tg_claim(request, s, user, "/portal/team-gift", lead_id)


@app.post("/portal/team-gift/lead/{lead_id}/touch")
def portal_team_gift_touch(lead_id: int, request: Request, status: str = Form(""), note: str = Form(""),
                           next_at: str = Form(""), confirm: str = Form(""),
                           user: User = Depends(staff_user), s=Depends(get_db, scope="function")):
    return _tg_touch(request, s, user, "/portal/team-gift", lead_id, status, note, next_at, confirm)


@app.get("/portal", response_class=HTMLResponse)
def portal_home(request: Request, q: str = "", page: int = 1, user: User = Depends(staff_user), s=Depends(get_db, scope="function")):
    from ..permissions import can, describe
    page = max(1, page)
    total = s.scalar(select(func.count()).select_from(_portal_base_query(s, user, q).subquery())) or 0
    rows = _portal_rows(s, user, q, page=page, per=50)  # يُبنى ويُرسل ما تعرضه الصفحة فقط (الـ50)
    return render(request, "portal_home.html", user, s, rows=rows, q=q, can=lambda p: can(user, p), page=page, total=total,
                  d=describe(user), mask=lambda t: mask_text(user, t), csum=_csum(s, [r["c"] for r in rows]),
                  me=(me := _my_card(s, user)), now_hour=to_riyadh(now_utc()).hour, cele=_celebration(request, me),
                  welcome=_welcome(request, user, s))


def _celebration(request, me):
    """احتفال مرة واحدة لكل مرحلة (15/30/45/60) في اليوم، يُحفظ آخر ما احتُفل به في الجلسة."""
    m = (me or {}).get("milestone")
    if not m:
        return None
    key = f"{riyadh_today().isoformat()}:{m[0]}"
    done = request.session.get("cele_done") or ""
    if done.startswith(riyadh_today().isoformat() + ":") and int(done.split(":")[1]) >= m[0]:
        return None
    request.session["cele_done"] = key
    return m


_WELCOME_PHRASES = {
    "rep": [
        "اليوم يومك يا {n}!",
        "صباح الإنجاز يا {n} 🌟",
        "خلّها بدايةً قوية يا {n}!",
        "{n}، فرصك تنتظرك اليوم.",
        "جاهز للصفقة يا {n}؟",
        "يومٌ جديد وفرص جديدة يا {n}.",
        "وريهم شطارتك يا {n}!",
    ],
    "manager": [
        "يا {n}، مين بتعطيه دفعة اليوم؟",
        "{n}، فريقك ينتظر قيادتك اليوم.",
        "مين نجم اليوم يا {n}؟",
        "يا {n}، وين نركّز اليوم؟",
        "{n}، خلّ اليوم يومهم!",
        "قرارك اليوم يا {n} يصنع الفرق.",
        "يا {n}، شوف مين يحتاج دعمك.",
    ],
}
_WELCOME_BTN = {"rep": ("خلّنا نبدأ", None), "manager": ("شوف فريقك", "/team-activity")}


def _welcome(request, user, s=None):
    """احتفال أول دخول ناجح في اليوم (بتوقيت الرياض): مرة واحدة يوميًا لكل جلسة.
    يُحسب الاسم الأول والدور والعبارة (تتبدّل خلال الأسبوع) في الخادم."""
    if user is None:
        return None
    today = riyadh_today().isoformat()
    if request.session.get("welcome_done") == today:
        return None
    request.session["welcome_done"] = today
    variant = "manager" if user.role in ("admin", "manager") else "rep"
    nm = (user.name or "").strip()
    first = nm.split()[0] if nm else "صديقنا"
    idx = to_riyadh(now_utc()).weekday() % 7            # تدوير العبارة خلال الأسبوع
    phrase = _WELCOME_PHRASES[variant][idx].replace("{n}", first)
    label, href = _WELCOME_BTN[variant]
    # زر «شوف فريقك» لا يفتح لوحة الفريق إلا لمن يملك صلاحية رؤيتها؛ غير ذلك يُغلق فقط
    if variant == "manager" and not (s is not None and _can_team_report(s, user)):
        href = None
    return {"first": first, "variant": variant, "phrase": phrase, "btn_label": label, "btn_href": href}


def _my_card(s, user):
    from ..leaderboard import personal
    try:
        me = personal(s, user)
        me["due"] = len(needs_followup_today(s, user))
        return me
    except Exception:  # البطاقة تحفيزية؛ لا تمنع فتح صفحة العملاء
        logging.getLogger(__name__).exception("my_card")
        return None


@app.get("/portal/export.xlsx")
def portal_export(request: Request, q: str = "", user: User = Depends(staff_user), s=Depends(get_db, scope="function")):
    from openpyxl import Workbook
    import io as _io
    from ..auth import audit
    from ..permissions import can
    if not can(user, "export"):
        raise HTTPException(403, "لا تملك صلاحية التصدير")
    wb = Workbook()
    wb.properties.title, wb.properties.creator = "المندوب الذكي لسيارة اب", "المندوب الذكي لسيارة اب"
    ws = wb.active
    ws.title = "عملائي"
    ws.sheet_view.rightToLeft = True
    head = ["الشركة", "النشاط", "المدينة", "الحالة", "تاريخ إرسال العرض (المسجّل)", "مؤشر استخدام المركبات"] + \
        (["الهاتف", "مصدر الهاتف"] if can(user, "see_phone") else []) + \
        (["البريد", "مصدر البريد"] if can(user, "see_email") else []) + (["آخر عرض", "تاريخ الإرسال"] if can(user, "see_offers") else []) + \
        (["آخر رد", "نوع الرد"] if can(user, "see_replies") else []) + ["المتابعة القادمة", "موعدها"]
    from ..xlsx import CONTACT_HEADERS, contact_cells
    head += CONTACT_HEADERS
    ws.append(head)
    for r in _portal_rows(s, user, q):
        c = r["c"]
        row = [c.name, c.activity, c.city, STAGE_LABELS.get(c.stage, c.stage), fmt(c.offer_sent_at) if c.offer_sent_at else "",
               "مؤكد" if c.vehicle_indicator == "confirmed" or (not c.vehicle_indicator and c.fit_phrase) else "غير مؤكد"] + \
            ([r["phone"] or "", r["phone_src"] or ""] if can(user, "see_phone") else []) + \
            ([r["email"] or "", r["email_src"] or ""] if can(user, "see_email") else [])
        if can(user, "see_offers"):
            row += [r["offer"].subject if r["offer"] else "", fmt(r["offer"].sent_at) if r["offer"] else ""]
        if can(user, "see_replies"):
            row += [mask_text(user, r["reply"].body_text[:500]) if r["reply"] else "", r["reply"].intent_label if r["reply"] else ""]
        row += [r["next"].title if r["next"] else "", fmt(r["next"].due_at) if r["next"] else ""]
        row += contact_cells(s, c)
        ws.append(row)
    for row_ in ws.iter_rows(min_row=2):
        for cell in row_:
            if isinstance(cell.value, str):
                cell.data_type = "s"  # نص لا صيغة
    buf = _io.BytesIO()
    from ..i18n import localize_workbook
    localize_workbook(wb)
    wb.save(buf)
    audit(s, user, "export", user, rows=ws.max_row - 1)
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename=my-customers.xlsx"})


def _portal_company(s, user: User, cid: int) -> Company:
    from ..permissions import can_view_company
    c = s.get(Company, cid)
    if not can_view_company(s, user, c):
        raise HTTPException(404, "غير موجود")  # لا نكشف وجود سجل لا يخصه
    return c


@app.get("/portal/companies/{cid}", response_class=HTMLResponse)
def portal_company(cid: int, request: Request, user: User = Depends(staff_user), s=Depends(get_db, scope="function")):
    from ..permissions import can
    c = _portal_company(s, user, cid)
    offer_kinds = {"email_sent", "email_delivered", "email_bounced"}
    reply_kinds = {"reply", "auto_reply", "opt_out"}
    timeline = []
    for a in company_timeline(s, cid):
        if a.kind in offer_kinds and not can(user, "see_offers"):
            continue
        if a.kind in reply_kinds and not can(user, "see_replies"):
            continue
        timeline.append(a)
    tasks = list(s.scalars(select(Task).where(Task.company_id == cid, Task.status == "open").order_by(Task.due_at)))
    msgs = list(s.scalars(select(OutboundMessage).where(OutboundMessage.company_id == cid).order_by(OutboundMessage.id.desc()))) \
        if can(user, "see_offers") else []
    from ..contact import STATUSES, UPDATE_CHOICES, history, summary
    from ..permissions import visible_owner_ids
    ids = visible_owner_ids(s, user)
    owners = list(s.scalars(select(User).where(User.active.is_(True), *( [User.id.in_(ids)] if ids is not None else []))))
    from ..followup_log import RESULT_CHOICES, company_prefill
    fl_prefill = company_prefill(s, c)
    # لا نكشف للموظف ما لا تسمح له صلاحيته برؤيته (الهاتف/البريد) في نموذج التحويل
    if not can(user, "see_phone"):
        fl_prefill["phone"] = ""
    if not can(user, "see_email"):
        fl_prefill["email"] = ""
    return render(request, "portal_company.html", user, s, c=c, timeline=timeline, tasks=tasks, msgs=msgs,
                  can=lambda p: can(user, p), mask=lambda t: mask_text(user, t), cs=summary(s, c),
                  chist=history(s, c.id), STATUSES=STATUSES, UPDATE_CHOICES=UPDATE_CHOICES, owners=owners,
                  base=f"/portal/companies/{c.id}", fl_prefill=fl_prefill, FL_RESULTS=RESULT_CHOICES,
                  fl_token=secrets.token_hex(8))


def _require(user: User, perm: str):
    from ..permissions import can
    if not can(user, perm):
        raise HTTPException(403, "لا تملك صلاحية هذا الإجراء")


@app.post("/portal/companies/{cid}/note")
def portal_note(cid: int, request: Request, note: str = Form(...), user: User = Depends(staff_user), s=Depends(get_db, scope="function")):
    _require(user, "add_note")
    c = _portal_company(s, user, cid)
    c.last_action, c.last_action_at = note[:300], now_utc()
    log_activity(s, cid, "note", f"ملاحظة من {user.name}", note, user_id=user.id)
    flash(request, "أُضيفت الملاحظة")
    return back(f"/portal/companies/{cid}")


@app.post("/portal/companies/{cid}/status")
def portal_status(cid: int, request: Request, stage: str = Form(""), next_title: str = Form(""), next_at: str = Form(""),
                  done_task: Optional[int] = Form(None), offer_at: str = Form(""), offer_note: str = Form(""),
                  user: User = Depends(staff_user), s=Depends(get_db, scope="function")):
    _require(user, "update_status")
    c = _portal_company(s, user, cid)
    changes = []
    if stage in ("contacted", "offer_sent", "needs_followup", "replied", "interested", "meeting", "won", "lost") \
            and stage != c.stage:
        changes.append(f"الحالة: {STAGE_LABELS.get(c.stage)} ← {STAGE_LABELS.get(stage)}")
        c.stage = stage
        if stage == "won":
            c.won_at = now_utc()
    if stage in ("contacted", "offer_sent", "needs_followup") and not c.contacted_at:
        c.contacted_at, c.contacted_by_id = now_utc(), user.id
    if stage == "offer_sent":
        # تاريخ الإرسال كما سجّله الموظف (تواصل بنفسه من بريده أو هاتفه)
        when = now_utc()
        if offer_at:
            try:
                when = riyadh_to_utc(datetime.fromisoformat(offer_at))
            except ValueError:
                pass
        c.offer_sent_at, c.offer_sent_by_id = when, user.id
        c.offer_note = (offer_note or "").strip()[:300] or c.offer_note
        changes.append(f"أُرسل عرض بتاريخ {fmt(when)}" + (f" — {c.offer_note}" if c.offer_note else ""))
    if done_task:
        t = s.get(Task, done_task)
        if t and t.company_id == cid and t.status == "open":
            t.status, t.done_at = "done", now_utc()
            changes.append(f"أُنجزت: {t.title}")
    if next_at:
        try:
            due = riyadh_to_utc(datetime.fromisoformat(next_at))
        except ValueError:
            due = None
        if due:
            s.add(Task(company_id=cid, owner_id=c.owner_id or user.id, kind="call", title=next_title or f"متابعة {c.name}", due_at=due))
            c.next_action, c.next_action_at = next_title or "متابعة", due
            changes.append(f"المتابعة القادمة: {fmt(due)}")
    if changes:
        c.last_action, c.last_action_at = "؛ ".join(changes)[:300], now_utc()
        log_activity(s, cid, "status", f"تحديث من {user.name}", "\n".join(changes), user_id=user.id)
        flash(request, "حُدّثت المتابعة")
    return back(f"/portal/companies/{cid}")


@app.post("/portal/companies/{cid}/send-offer")
def portal_send_offer(cid: int, request: Request, user: User = Depends(staff_user), s=Depends(get_db, scope="function")):
    from ..outreach import active_account, check_eligibility, compose, dedupe_key, ensure_email_basis, offer_for, \
        render_html, render_text, send_due
    _require(user, "send_offer")
    if not settings.auto_outreach_enabled:
        raise HTTPException(403, "الإرسال من المنصة معطّل؛ أرسل العرض بنفسك ثم سجّل «أُرسل عرض»")
    c = _portal_company(s, user, cid)
    offer = offer_for(c, s)
    acct = active_account(s)
    if offer is None or acct is None:
        flash(request, "لا يوجد عرض معتمد مناسب أو بريد الشركة غير مربوط", "err")
        return back(f"/portal/companies/{cid}")
    ok, why = check_eligibility(s, c, offer)
    if not ok:
        flash(request, f"لا يمكن الإرسال: {why}", "err")
        return back(f"/portal/companies/{cid}")
    em = c.primary("email")
    ensure_email_basis(s, c, em)
    subject, body = compose(c, offer, acct.sender_name)
    camp = c.campaign
    s.add(OutboundMessage(company_id=c.id, campaign_id=c.campaign_id, category_id=c.category_id, offer_id=offer.id,
                          dedupe_key=dedupe_key(c.id, offer.key), mail_account_id=acct.id, from_address=acct.sender_address,
                          to_address=(camp.test_recipient if camp and camp.test_recipient else em.value), intended_to=em.value,
                          subject=subject, body_text=render_text(body, acct.signature_html),
                          body_html=render_html(body, acct.signature_html),
                          attachment_name=offer.attachment.filename if offer.attachment else None))
    s.commit()
    send_due(c.campaign_id, ignore_window=True, max_batch=5)
    log_activity(s, cid, "note", f"أرسل {user.name} العرض يدويًا", offer.service_name, user_id=user.id)
    flash(request, "أُرسل العرض")
    return back(f"/portal/companies/{cid}")


@app.post("/portal/companies/{cid}/contact/start")
def portal_contact_start(cid: int, request: Request, user: User = Depends(staff_user), s=Depends(get_db, scope="function")):
    _require(user, "update_status")
    c = _portal_company(s, user, cid)
    return _contact_start(request, s, user, c, _safe_back(request, f"/portal/companies/{cid}"))


@app.post("/portal/companies/{cid}/contact/update")
async def portal_contact_update(cid: int, request: Request, user: User = Depends(staff_user), s=Depends(get_db, scope="function")):
    from ..permissions import visible_owner_ids
    _require(user, "update_status")
    c = _portal_company(s, user, cid)
    form = await request.form()
    ids = visible_owner_ids(s, user)
    owners = set(ids) if ids is not None else {u.id for u in s.scalars(select(User).where(User.active.is_(True)))}
    return _contact_update(request, s, user, c, form, _safe_back(request, f"/portal/companies/{cid}"), owners)


@app.get("/portal/officials", response_class=HTMLResponse)
def portal_officials(request: Request, user: User = Depends(staff_user), s=Depends(get_db, scope="function")):
    """تقرير مسؤولي الشركات: جهة القرار ووسائل التواصل وحالة التواصل للمنشآت المسندة للموظف فقط."""
    from ..permissions import can
    rows = _portal_rows(s, user, "")
    return render(request, "portal_officials.html", user, s, rows=rows, can=lambda p: can(user, p),
                  csum=_csum(s, [r["c"] for r in rows]), offs=_officials_map(s, [r["c"].id for r in rows]),
                  **_official_ctx())


def _officials_map(s, ids):
    from ..models import CompanyOfficial
    out: dict = {}
    for o in s.scalars(select(CompanyOfficial).where(CompanyOfficial.company_id.in_(ids or [0]))
                       .order_by(CompanyOfficial.is_primary.desc(), CompanyOfficial.id)):
        out.setdefault(o.company_id, []).append(o)
    return out


def _official_ctx():
    from .. import officials as O
    return {"OSTATUS": O.STATUS, "OSOURCES": O.SOURCE_TYPES}


OFFICIAL_HEADERS = ["المسؤول الموثّق", "المنصب", "نبذة عن دوره", "حالة التحقق", "رابط الدليل", "نوع المصدر", "تاريخ آخر تحقق",
                    "بريد المسؤول المهني", "هاتف المسؤول المهني"]


def _official_cells(c, os_):
    from .. import officials as O
    o = next((x for x in os_ if x.is_primary), os_[0] if os_ else None)
    if o is None:
        return ["لم يُعثر على مسؤول موثّق" if c.officials_checked_at else "لم يُبحث بعد"] + [""] * 8
    return [o.name, o.title, o.summary, O.STATUS.get(o.status, o.status) + (f" ({o.status_reason})" if o.status_reason else ""),
            o.evidence_url, O.SOURCE_TYPES.get(o.source_type, o.source_type), fmt(o.verified_at), o.email or "", o.phone or ""]


@app.get("/officials", response_class=HTMLResponse)
def admin_officials(request: Request, ostatus: str = "", user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    """«موظفو الشركات» في بوابة الإدارة: جهة القرار المقترحة + المسؤول الموثّق + وسائل التواصل وحالة التواصل."""
    from .. import officials as O
    rows = _portal_rows(s, user, "")
    all_n = len(rows)
    if ostatus == "pending":
        rows = [r for r in rows if r["c"].officials_checked_at is None]
    elif ostatus in ("verified", "needs_check", "none"):
        rows = [r for r in rows if r["c"].official_status == ostatus and r["c"].officials_checked_at is not None]
    cfg = O.get_auto(s)
    cnt = lambda st: s.scalar(select(func.count(Company.id)).where(Company.official_status == st)) or 0  # noqa: E731
    ostats = {"verified": cnt("verified"), "needs": cnt("needs_check"), "none": cnt("none"), "total": all_n,
              "pending": s.scalar(select(func.count(Company.id)).where(
                  Company.is_test.is_(False), Company.officials_checked_at.is_(None),
                  (Company.data_status == "complete") | Company.contactable.is_(True))) or 0,
              "spent": round(O.spent_today(s), 2),
              "last": fmt(datetime.fromisoformat(cfg["last_cycle_at"])) if cfg.get("last_cycle_at") else None}
    return render(request, "portal_officials.html", user, s, rows=rows, can=lambda p: True, cbase="/companies",
                  xlsx_url="/officials.xlsx", csum=_csum(s, [r["c"] for r in rows]),
                  offs=_officials_map(s, [r["c"].id for r in rows]), ocfg=cfg, ostats=ostats, ostatus=ostatus,
                  all_n=all_n, **_official_ctx())


@app.post("/officials/control")
def officials_control(request: Request, action: str = Form(...), user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from .. import officials as O
    from ..auth import audit
    audit(s, user, "officials_control", None, op=action)
    if action == "pause":
        O.set_auto(s, paused=True)
        flash(request, "أُوقف البحث عن أصحاب القرار. ما وُجد يبقى كما هو.")
    elif action == "resume":
        O.set_auto(s, paused=False)
        flash(request, "استُؤنف البحث عن أصحاب القرار — الدورة التالية خلال دقائق.")
    elif action == "run":
        O.set_auto(s, paused=False, last_cycle_at=None)
        flash(request, "طُلبت دورة بحث الآن — تبدأ على الخادم خلال ٥ دقائق، ابتداءً بالمنشآت التي لم يُحدَّد مسؤولها.")
    return back("/officials")


@app.get("/officials.xlsx")
def admin_officials_xlsx(request: Request, user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    from ..xlsx import CONTACT_HEADERS, contact_cells, response, workbook
    prs = _portal_rows(s, user, "")
    offs = _officials_map(s, [r["c"].id for r in prs])
    rows = [[r["c"].name, r["c"].activity, r["c"].city, r["c"].decision_unit or ""] + _official_cells(r["c"], offs.get(r["c"].id, []))
            + [r["phone"] or "", r["email"] or ""] + contact_cells(s, r["c"]) for r in prs]
    head = ["المنشأة", "النشاط", "المدينة", "جهة القرار المقترحة"] + OFFICIAL_HEADERS + \
        ["هاتف الشركة العام", "بريد الشركة العام"] + CONTACT_HEADERS
    return response(workbook([("موظفو الشركات", head, rows)]), "company-officials.xlsx")


@app.get("/portal/officials.xlsx")
def portal_officials_xlsx(request: Request, user: User = Depends(staff_user), s=Depends(get_db, scope="function")):
    from ..auth import audit
    from ..permissions import can
    from ..xlsx import CONTACT_HEADERS, contact_cells, response, workbook
    _require(user, "export")
    rows = []
    for r in _portal_rows(s, user, ""):
        c = r["c"]
        rows.append([c.name, c.activity, c.city, c.decision_unit or ""]
                    + (lambda cells: cells[:7] + [cells[7] if can(user, "see_email") else "", cells[8] if can(user, "see_phone") else ""])(
                        _official_cells(c, _officials_map(s, [c.id]).get(c.id, [])))
                    + ([r["phone"] or ""] if can(user, "see_phone") else [])
                    + ([r["email"] or ""] if can(user, "see_email") else []) + contact_cells(s, c))
    head = ["المنشأة", "النشاط", "المدينة", "جهة القرار المقترحة"] + OFFICIAL_HEADERS + \
        (["هاتف الشركة العام"] if can(user, "see_phone") else []) + (["بريد الشركة العام"] if can(user, "see_email") else []) + CONTACT_HEADERS
    audit(s, user, "export", user, kind="officials", rows=len(rows))
    return response(workbook([("مسؤولو الشركات", head, rows)]), "company-officials.xlsx")


@app.get("/portal/reports.xlsx")
def portal_reports_xlsx(request: Request, user: User = Depends(staff_user), s=Depends(get_db, scope="function")):
    from ..contact import STATUSES
    from ..permissions import scoped
    from ..xlsx import response, workbook
    _require(user, "see_reports")
    _require(user, "export")
    comps = list(s.scalars(scoped(select(Company), s, user)))
    by = {}
    for c in comps:
        k = STATUSES.get(c.contact_status or "new", c.contact_status)
        by[k] = by.get(k, 0) + 1
    return response(workbook([("تقرير مبيعاتي", ["حالة التواصل", "عدد العملاء"], sorted(by.items()))]),
                    "my-sales-report.xlsx")


@app.get("/portal/messages/{mid}", response_class=HTMLResponse)
def portal_message(mid: int, request: Request, user: User = Depends(staff_user), s=Depends(get_db, scope="function")):
    _require(user, "see_offers")
    m = s.get(OutboundMessage, mid) or _404()
    _portal_company(s, user, m.company_id)
    return render(request, "portal_message.html", user, s, m=m, mask=lambda t: mask_text(user, t))


@app.get("/portal/reports", response_class=HTMLResponse)
def portal_reports(request: Request, user: User = Depends(staff_user), s=Depends(get_db, scope="function")):
    from ..permissions import scoped
    _require(user, "see_reports")
    base = scoped(select(Company), s, user).subquery()
    by_stage = dict(s.execute(select(base.c.stage, func.count()).group_by(base.c.stage)).all())
    ids = [r[0] for r in s.execute(select(base.c.id))]
    sent = s.scalar(select(func.count(OutboundMessage.id)).where(OutboundMessage.company_id.in_(ids), OutboundMessage.kind == "offer",
                                                                  OutboundMessage.sent_at.isnot(None))) or 0
    replies = s.scalar(select(func.count(InboundMessage.id)).where(InboundMessage.company_id.in_(ids),
                                                                   InboundMessage.message_type == "reply")) or 0
    meetings = s.scalar(select(func.count(Meeting.id)).where(Meeting.company_id.in_(ids))) or 0
    return render(request, "portal_reports.html", user, s, by_stage=by_stage, total=len(ids), sent=sent, replies=replies,
                  meetings=meetings)


# ---------------------------------------------------------------- Webhooks

@app.post("/webhooks/resend")
async def resend_webhook(request: Request):
    """أحداث Resend (تسليم/فتح/نقر/ارتداد/شكوى). يتحقّق من توقيع Svix ثم يطبّق الحدث على المستلم."""
    from ..mail.resend_events import verify_signature, apply_event
    body = await request.body()
    if not verify_signature(body, request.headers, settings.resend_webhook_secret):
        raise HTTPException(401, "invalid signature")
    try:
        payload = json.loads(body)
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "bad payload")
    with session_scope() as s:
        result = apply_event(s, payload)
    return JSONResponse({"ok": True, "result": result})


@app.post("/webhooks/voice")
async def voice_webhook(request: Request):
    if not settings.voice_calls_enabled:
        raise HTTPException(404)
    from ..voice import handle_post_call, verify_webhook
    body = await request.body()
    if not verify_webhook(body, request.headers.get("elevenlabs-signature"), settings.voice_webhook_secret):
        raise HTTPException(401, "invalid signature")
    payload = json.loads(body)
    with session_scope() as s:
        call = handle_post_call(s, payload)
    return JSONResponse({"ok": True, "call_id": call.id if call else None})


def _404():
    raise HTTPException(404, "غير موجود")


# ---------------------------------------------------------------- ملفات طلبات العملاء

def _kit_user(request: Request, s) -> User:
    """المستخدم من أي بوابة (الإدارة أو الموظفين)."""
    user = _session_user(request, s, "admin") or _session_user(request, s, "staff")
    if user is None:
        raise LoginRequired("/portal/login")
    return user


def _kit_manager(request: Request, s) -> User:
    user = _session_user(request, s, "admin")
    if user is None or user.role not in ("admin", "manager"):
        raise HTTPException(403, "إدارة «ملفات طلبات العملاء» للإدارة فقط")
    return user


def _kit_page(request: Request, s, user: User, base: str, company_id: int | None):
    from .. import kit
    from ..models import KitItem, KitLog
    from ..permissions import can_view_company
    kit.ensure_defaults(s)
    manage = base == "/kit" and user.role in ("admin", "manager")
    items = list(s.scalars(select(KitItem).order_by(KitItem.position, KitItem.id)))
    if not manage:
        items = [i for i in items if kit.visible_to_reps(i)]
    company, sent = None, []
    if company_id:
        company = s.get(Company, company_id)
        if company is None or (base.startswith("/portal") and not can_view_company(s, user, company)):
            raise HTTPException(404, "غير موجود")
        sent = list(s.scalars(select(KitLog).where(KitLog.company_id == company.id, KitLog.action == "sent")
                              .order_by(KitLog.id.desc()).limit(50)))
    logs = list(s.scalars(select(KitLog).order_by(KitLog.id.desc()).limit(40))) if manage else []
    view = [{"it": i, "share": kit.share_url(i), "lines": kit.message_lines(i), "copy_lbl": kit.copy_label(i),
             "ready": kit.visible_to_reps(i), "expired": kit.expired(i), "has": kit.has_content(i)} for i in items]
    return render(request, "kit.html", user, s, view=view, manage=manage, base=base, company=company, sent=sent,
                  logs=logs, KINDS=kit.KINDS, company_back=(f"/companies/{company.id}" if base == "/kit" else
                                                            f"/portal/companies/{company.id}") if company else None)


@app.get("/kit", response_class=HTMLResponse)
def kit_page(request: Request, company: int = 0, user: User = Depends(current_user), s=Depends(get_db, scope="function")):
    return _kit_page(request, s, user, "/kit", company or None)


@app.post("/report-issue")
async def report_issue(request: Request, s=Depends(get_db, scope="function")):
    """«الإبلاغ عن مشكلة» من أي بوابة: يصل للمالك تنبيهًا في المنصة وعلى بريده، ويُسجَّل في «لوحة طوارئ»."""
    from ..emergency import alert_admins
    user = _session_user(request, s, "staff") or _session_user(request, s, "admin")
    if user is None:
        raise LoginRequired("/portal/login")
    form = await request.form()
    text = (form.get("text") or "").strip()[:2000]
    page = (form.get("page") or "")[:200]
    if not text:
        flash(request, "اكتب وصف المشكلة", "err")
        return back(_safe_back(request, "/portal"))
    alert_admins(f"بلاغ من {user.name}: {text[:80]}", f"الموظف: {user.name} ({user.email})\nالصفحة: {page}\n\n{text}",
                 service="report", throttle=False)
    flash(request, "وصل بلاغك للإدارة، وسيتواصلون معك. شكرًا.")
    return back(_safe_back(request, "/portal"))


@app.get("/portal/kit", response_class=HTMLResponse)
def portal_kit_page(request: Request, company: int = 0, user: User = Depends(staff_user), s=Depends(get_db, scope="function")):
    return _kit_page(request, s, user, "/portal/kit", company or None)


def _kit_fields(it, form, user) -> None:
    from datetime import date as _date
    it.title = (form.get("title") or it.title or "عنصر جديد").strip()[:200]
    it.note = (form.get("note") or "").strip()[:300]
    if form.get("kind") in __import__("mandoob.kit", fromlist=["KINDS"]).KINDS:
        it.kind = form.get("kind")
    for f in ("value", "url", "url2"):
        v = (form.get(f) or "").strip()
        if f != "value" and v and not re.match(r"https?://", v):
            v = "https://" + v
        setattr(it, f, v[:500] or None)
    it.body = (form.get("body") or "").strip() or None
    try:
        it.expires_on = _date.fromisoformat(form.get("expires_on")) if form.get("expires_on") else None
    except ValueError:
        it.expires_on = None
    it.published = form.get("published") == "on"
    it.share_enabled = form.get("share_enabled") == "on"
    it.updated_at, it.updated_by = now_utc(), user.name


async def _kit_file(it, form) -> bool:
    up = form.get("file")
    if up is None or not getattr(up, "filename", ""):
        return False
    data = await up.read()
    if not data:
        return False
    if len(data) > 15 * 1024 * 1024:
        raise HTTPException(400, "الملف أكبر من 15 ميغابايت")
    import mimetypes
    it.file_name = up.filename[:255]
    it.file_data = data
    it.mime_type = (up.content_type if up.content_type and up.content_type != "application/octet-stream"
                    else mimetypes.guess_type(up.filename)[0]) or "application/octet-stream"
    it.size_bytes = len(data)
    it.version = (it.version or 0) + 1
    return True


@app.post("/kit/new")
async def kit_new(request: Request, s=Depends(get_db, scope="function")):
    from .. import kit
    from ..models import KitItem
    user = _kit_manager(request, s)
    form = await request.form()
    pos = (s.scalar(select(func.max(KitItem.position))) or 0) + 1
    it = KitItem(position=pos, share_token=kit.new_token(), title="عنصر جديد")
    _kit_fields(it, form, user)
    await _kit_file(it, form)
    s.add(it)
    s.flush()
    kit.log(s, "update", it, user)
    flash(request, f"أُضيف «{it.title}»" + ("" if it.published else " كمسودة — عاينه ثم انشره"))
    return back(f"/kit#item-{it.id}")


@app.post("/kit/{iid}/save")
async def kit_save(iid: int, request: Request, s=Depends(get_db, scope="function")):
    from .. import kit
    from ..models import KitItem
    user = _kit_manager(request, s)
    it = s.get(KitItem, iid) or _404()
    form = await request.form()
    was = it.published
    _kit_fields(it, form, user)
    replaced = await _kit_file(it, form)
    if form.get("remove_file") == "on" and not replaced:
        it.file_name = it.file_data = it.mime_type = None
        it.size_bytes = 0
    if it.published and not kit.has_content(it):
        it.published = False
        flash(request, f"«{it.title}» بلا محتوى بعد — حُفظ كمسودة. أضف الملف أو الرابط أو الرقم ثم انشره", "err")
    else:
        kit.log(s, "publish" if it.published and not was else "update", it, user)
        flash(request, f"حُفظ «{it.title}»" + (f" — النسخة {it.version}" if replaced else "")
              + (" ومنشور للمندوبين" if it.published else " كمسودة (لا يراه المندوبون)"))
    return back(f"/kit#item-{it.id}")


@app.post("/kit/{iid}/move")
def kit_move(iid: int, request: Request, dir: str = Form(...), s=Depends(get_db, scope="function")):
    from ..models import KitItem
    _kit_manager(request, s)
    items = list(s.scalars(select(KitItem).order_by(KitItem.position, KitItem.id)))
    i = next((k for k, x in enumerate(items) if x.id == iid), None)
    if i is None:
        _404()
    j = i - 1 if dir == "up" else i + 1
    if 0 <= j < len(items):
        items[i], items[j] = items[j], items[i]
    for k, x in enumerate(items, start=1):
        x.position = k
    return back(f"/kit#item-{iid}")


@app.post("/kit/{iid}/delete")
def kit_delete(iid: int, request: Request, s=Depends(get_db, scope="function")):
    from ..models import KitItem
    _kit_manager(request, s)
    it = s.get(KitItem, iid) or _404()
    flash(request, f"حُذف «{it.title}» وتوقف رابط مشاركته")
    s.delete(it)
    return back("/kit")


def _kit_item_for(request: Request, s, iid: int):
    from .. import kit
    from ..models import KitItem
    user = _kit_user(request, s)
    it = s.get(KitItem, iid)
    if it is None or not it.file_data:
        raise HTTPException(404, "غير موجود")
    is_mgr = request.session.get("portal") == "admin" and user.role in ("admin", "manager")
    if not kit.visible_to_reps(it) and not is_mgr:  # المسودة: معاينة الإدارة فقط
        raise HTTPException(404, "غير موجود")
    return user, it


def _kit_file_response(it, inline: bool) -> Response:
    from urllib.parse import quote
    disp = "inline" if inline else "attachment"
    ext = Path(it.file_name or "").suffix.lower()
    ascii_name = (re.sub(r"[^A-Za-z0-9._-]+", "-", Path(it.file_name or "").stem).strip("-") or "syarah-app") + ext
    return Response(it.file_data, media_type=it.mime_type or "application/octet-stream",
                    headers={"content-disposition": f"{disp}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(it.file_name or 'file')}",
                             "cache-control": "no-store", "x-robots-tag": "noindex, nofollow",
                             "x-content-type-options": "nosniff"})


@app.get("/kit/{iid}/view")
def kit_view(iid: int, request: Request, s=Depends(get_db, scope="function")):
    user, it = _kit_item_for(request, s, iid)
    return _kit_file_response(it, inline=True)


@app.get("/kit/{iid}/file")
def kit_download(iid: int, request: Request, company: int = 0, s=Depends(get_db, scope="function")):
    from .. import kit
    user, it = _kit_item_for(request, s, iid)
    kit.log(s, "download", it, user, company or None)
    return _kit_file_response(it, inline=False)


@app.get("/kit/s/{token}")
def kit_share(token: str, s=Depends(get_db, scope="function")):
    """رابط المشاركة العام: المستند المعتمد وحده، بلا حساب وبلا أي جزء آخر من المنصة."""
    from .. import kit
    from ..models import KitItem
    it = s.scalar(select(KitItem).where(KitItem.share_token == token))
    if it is None or not kit.share_url(it):
        return HTMLResponse("<!doctype html><meta charset=utf-8><title>غير متاح</title><body dir=rtl style='font-family:sans-serif;"
                            "padding:40px'>هذا الرابط غير متاح. اطلب رابطًا جديدًا من مندوب سيارة اب.</body>", status_code=404)
    kit.log(s, "share_open", it)
    if it.file_data:
        return _kit_file_response(it, inline=True)
    import html as _h
    body = "".join(f"<p>{_h.escape(p).replace(chr(10), '<br>')}</p>" for p in (it.body or "").split("\n\n"))
    return HTMLResponse(f"<!doctype html><html lang=ar dir=rtl><meta charset=utf-8><meta name=viewport content='width=device-width,"
                        f"initial-scale=1'><meta name=robots content=noindex><title>{_h.escape(it.title)} — سيارة اب</title>"
                        "<body style='font-family:Almarai,Tahoma,sans-serif;max-width:760px;margin:0 auto;padding:28px 18px;"
                        f"line-height:1.9;color:#292431;background:#FAF8FC'><h1 style='color:#6941A5'>{_h.escape(it.title)}</h1>"
                        f"{body}<p style='color:#888;font-size:13px'>سيارة اب</p></body></html>")


@app.post("/kit/sent")
async def kit_sent(request: Request, s=Depends(get_db, scope="function")):
    """«تسجيل ما تم إرساله»: اسم المستند ونسخته واسم المندوب والتاريخ في سجل العميل."""
    from .. import kit
    from ..models import KitItem
    from ..permissions import can_view_company
    user = _kit_user(request, s)
    form = await request.form()
    comp = s.get(Company, int(form.get("company_id") or 0)) or _404()
    staff = request.session.get("portal") == "staff"
    if staff and not can_view_company(s, user, comp):
        raise HTTPException(404, "غير موجود")
    ids = [int(x) for x in form.getlist("item_ids") if str(x).isdigit()]
    items = [it for it in (s.get(KitItem, i) for i in ids) if it is not None and kit.visible_to_reps(it)]
    base = "/portal/kit" if staff else "/kit"
    if not items:
        flash(request, "اختر العناصر التي أرسلتها أولًا", "err")
        return back(f"{base}?company={comp.id}")
    for it in items:
        kit.log(s, "sent", it, user, comp.id)
    names = "، ".join(f"{it.title}" + (f" (نسخة {it.version})" if it.file_data else "") for it in items)
    log_activity(s, comp.id, "note", "أُرسلت ملفات للعميل", f"{names} — بواسطة {user.name}", user_id=user.id)
    flash(request, f"سُجّل إرسال {len(items)} عنصر إلى العميل")
    return back(f"{base}?company={comp.id}")


# ---------------------------------------------------------------- عملاء CRM (نسخة للقراءة فقط من crm.syarahapp.sa)

def _crm_page(request: Request, s, user: User, base: str, q: str, page: int):
    from .. import crm
    from ..permissions import can
    stmt = crm.visible_query(s, user, q)
    total = s.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    per = 50
    page = max(1, page)
    rows = list(s.scalars(stmt.order_by(Company.name).offset((page - 1) * per).limit(per)))
    owners = {u.id: u.name for u in s.scalars(select(User))}
    manage = base == "/crm" and user.role in ("admin", "manager")
    conn, st = crm.get_conn(s), crm.get_state(s)
    all_total = s.scalar(select(func.count(Company.id)).where(Company.crm_id.isnot(None))) or 0
    return render(request, "crm.html", user, s, rows=rows, total=total, all_total=all_total, q=q, page=page,
                  pages=max(1, -(-total // per)), owners=owners, base=base, manage=manage,
                  is_admin=user.role == "admin" and base == "/crm", st=st,
                  conn={"username": conn.get("username"), "has_password": bool(conn.get("password_enc")),
                        "entity": conn.get("entity"), "daily": conn.get("daily"), "base_url": conn.get("base_url")},
                  see_phone=can(user, "see_phone") or base == "/crm", see_email=can(user, "see_email") or base == "/crm",
                  crm_num=crm.display_number)


@app.get("/crm", response_class=HTMLResponse)
def crm_page(request: Request, q: str = "", page: int = 1, user: User = Depends(current_user),
             s=Depends(get_db, scope="function")):
    return _crm_page(request, s, user, "/crm", q, page)


@app.get("/portal/crm", response_class=HTMLResponse)
def portal_crm_page(request: Request, q: str = "", page: int = 1, user: User = Depends(staff_user),
                    s=Depends(get_db, scope="function")):
    return _crm_page(request, s, user, "/portal/crm", q, page)


@app.post("/crm/settings")
async def crm_settings(request: Request, user: User = Depends(require_admin), s=Depends(get_db, scope="function")):
    """إعدادات الربط الآمنة: كلمة المرور تُشفّر ولا تُعاد للواجهة."""
    from .. import crm
    from ..auth import audit
    form = await request.form()
    crm.set_conn(s, username=(form.get("username") or "").strip()[:200] or None,
                 password=(form.get("password") or "") or None,
                 entity=form.get("entity") if form.get("entity") in ("contact", "lead") else None,
                 daily=form.get("daily") == "on")
    audit(s, user, "crm_settings", None, username=(form.get("username") or "").strip()[:200],
          password_changed=bool(form.get("password")))
    flash(request, "حُفظت إعدادات الربط (كلمة المرور مشفّرة ولا تُعرض). اضغط «اختبار الاتصال».")
    return back("/crm#settings")


@app.post("/crm/test")
def crm_test(request: Request, user: User = Depends(require_admin), s=Depends(get_db, scope="function")):
    from .. import crm
    try:
        r = crm.test_connection()
        flash(request, f"نجح الاتصال بالـCRM: {r['total']} عميل. الحقول: " + "، ".join(r["fields"][:25]))
    except crm.CrmError as e:
        flash(request, f"تعذّر الاتصال: {e}", "err")
    return back("/crm#settings")


@app.post("/crm/sync")
def crm_sync(request: Request, mode: str = Form("full"), user: User = Depends(require_manager),
             s=Depends(get_db, scope="function")):
    from .. import crm
    if not crm.has_credentials(crm.get_conn(s)):
        flash(request, "أدخل بيانات الدخول إلى الـCRM في «إعدادات الربط» أولًا، أو استورد ملف Excel", "err")
        return back("/crm")
    crm.set_state(s, requested={"limit": 20} if mode == "sample" else {"full": True}, requested_by=user.name)
    flash(request, ("سيُسحب عينة من ٢٠ عميلًا" if mode == "sample" else "سيبدأ التحديث من الـCRM") + " خلال دقيقة. حدّث الصفحة لرؤية النتيجة.")
    return back("/crm")


@app.post("/crm/import")
async def crm_import(request: Request, file: UploadFile = File(...), user: User = Depends(require_manager),
                     s=Depends(get_db, scope="function")):
    from .. import crm
    from ..prospects import UploadError
    data = await file.read()
    if len(data) > crm.BIG_FILE:
        try:
            crm.queue_file(file.filename or "crm.xlsx", data)
        except UploadError as e:
            flash(request, f"تعذّر قراءة الملف: {e}", "err")
            return back("/crm")
        flash(request, "استُلم الملف وسيبدأ استيراده في الخلفية خلال دقيقة — يظهر التقدّم في هذه الصفحة، "
                       "ويمكنك متابعة عملك.")
        return back("/crm")
    try:
        st = crm.import_file(file.filename or "crm.xlsx", data)
    except UploadError as e:
        flash(request, f"تعذّر قراءة الملف: {e}", "err")
        return back("/crm")
    flash(request, f"استُورد ملف الـCRM: {st['added']} مضاف، {st['updated']} محدّث"
                   + (f" (منها {st['linked']} رُبط بعميل موجود)" if st["linked"] else "") + f"، {st['failed']} متعذّر")
    return back("/crm")


# ---------------------------------------------------------------- بحث مباشر في خرائط Google (للعرض فقط)

def _google_cities():
    from ..geo import PLACES
    from ..overture import CITY_BBOX
    return [(pid, PLACES[pid]["ar"]) for pid in CITY_BBOX if pid in PLACES]


templates.env.globals.update(GOOGLE_CITIES=_google_cities())


@app.get("/discover/google", response_class=HTMLResponse)
def discover_google(request: Request, activity: str = "transport.freight", city: str = "SA-01/riyadh", q: str = "",
                    user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from urllib.parse import urlencode
    from .. import google_live as G
    from ..activities import ACTIVITIES
    from ..geo import PLACES
    from ..overture import CITY_BBOX
    query = q.strip() or (f"{ACTIVITIES[activity]['label']} في {PLACES[city]['ar']}"
                          if activity in ACTIVITIES and city in PLACES else "")
    results, error, map_qs = [], None, ""
    if query and request.query_params:
        bb = CITY_BBOX.get(city)
        center = ((bb[2] + bb[3]) / 2, (bb[0] + bb[1]) / 2) if bb else None
        try:
            results = G.search(query, center)
            pts = [f"{r['lat']:.6f},{r['lng']:.6f}" for r in results if r.get("lat") is not None]
            map_qs = urlencode([("p", x) for x in pts[:20]])
        except G.LiveError as e:
            error = str(e)
    from ..config import settings as _st
    return render(request, "google_live.html", user, s, ACTIVITIES=ACTIVITIES, activity=activity, city=city, q=q,
                  query=query if request.query_params else "", results=results, error=error, map_qs=map_qs,
                  cost=G.COST_PER_SEARCH, status=G.get_status(s), has_key=bool(_st.google_places_api_key), budget=G.budget(s))


@app.post("/discover/google/budget")
def discover_google_budget(request: Request, monthly_usd: str = Form(...), user: User = Depends(require_admin),
                           s=Depends(get_db, scope="function")):
    from .. import google_live as G
    try:
        v = float(re.sub(r"[^\d.]", "", monthly_usd) or 0)
    except ValueError:
        v = 0
    if v <= 0:
        flash(request, "اكتب مبلغًا صحيحًا بالدولار", "err")
        return back("/discover/google")
    G.set_budget(s, v)
    flash(request, f"سقف خرائط Google الشهري الآن ${v:,.0f}")
    return back("/discover/google")


@app.get("/discover/google/map")
def discover_google_map(request: Request, user: User = Depends(require_manager)):
    """صورة خريطة Google للنتائج — عبر الخادم (المفتاح لا يصل للمتصفح)، لا تُخزن."""
    from .. import google_live as G
    pts = []
    for v in request.query_params.getlist("p")[:20]:
        try:
            la, ln = (float(x) for x in v.split(","))
            if 15 < la < 33 and 34 < ln < 56:  # داخل المملكة فقط
                pts.append((la, ln))
        except ValueError:
            continue
    try:
        img, ct = G.static_map(pts)
    except G.LiveError as e:
        svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="640" height="80"><rect width="100%" height="100%" fill="#FAF8FC"/>'
               f'<text x="320" y="45" font-size="16" text-anchor="middle" fill="#6941A5" font-family="sans-serif">{e}</text></svg>')
        return Response(svg, media_type="image/svg+xml", headers={"cache-control": "no-store"})
    return Response(img, media_type=ct, headers={"cache-control": "private, max-age=300"})


# ---------------------------------------------------------------- «اكتشاف من خرائط جوجل»: فرص البيع بالأدلة

def _signal_runs(s):
    from .. import directory as D
    from ..models import DirectoryRun
    return [r for r in s.scalars(select(DirectoryRun).order_by(DirectoryRun.id.desc()).limit(60))
            if set(r.sources or []) & set(D.SIGNAL_TRACKS)][:12]


def _run_source_costs(s, r) -> dict:
    """تكلفة كل مصدر في الدفعة (من دفتر التكاليف: dir:<المصدر>:…)."""
    from ..models import CostEntry
    if not r.started_at:
        return {}
    end = r.finished_at or now_utc()
    out = {}
    for note, cost in s.execute(select(CostEntry.note, func.sum(CostEntry.cost_usd)).where(
            CostEntry.at >= r.started_at, CostEntry.at <= end, CostEntry.note.like("dir:%")).group_by(CostEntry.note)):
        src = (note or "").split(":")[1] if (note or "").count(":") >= 1 else ""
        out[src] = round(out.get(src, 0) + float(cost or 0), 3)
    return out


@app.get("/signals", response_class=HTMLResponse)
def signals_page(request: Request, run: int = 0, show_all: int = Query(0, alias="all"), user: User = Depends(require_manager),
                 s=Depends(get_db, scope="function")):
    from .. import directory as D, geo
    from ..activities import ACTIVITIES, SECTORS
    from ..contact import STATUSES
    from ..models import DirectoryRun, LeadStub
    from ..goal import achieved as _ach, target as _goal
    runs = _signal_runs(s)
    cur = s.get(DirectoryRun, run) if run else (runs[0] if runs else None)
    rows = []
    per_src = []
    if cur:
        stubs = list(s.scalars(select(LeadStub).where(LeadStub.run_id == cur.id).order_by(LeadStub.id)))
        cids = [x.company_id or x.duplicate_of for x in stubs if (x.company_id or x.duplicate_of)]
        comps = {c.id: c for c in s.scalars(select(Company).where(Company.id.in_(cids or [0])))}
        users = {u.id: u.name for u in s.scalars(select(User))}
        from ..models import Activity
        acts_by: dict[int, list] = {}
        for a in s.scalars(select(Activity).where(Activity.company_id.in_(list(comps) or [0]))
                           .order_by(Activity.at.desc()).limit(600)):
            if len(acts_by.setdefault(a.company_id, [])) < 6:
                acts_by[a.company_id].append(a)
        for st in stubs:
            c = comps.get(st.company_id or st.duplicate_of)
            note = st.operator_note or ""
            veh_word = "الحافلات" if any(w in (st.activity or "") for w in ("مدرس", "حافلات", "طلاب", "نقل الموظفين", "ركاب")) \
                else "المركبات"
            rows.append({"st": st, "c": c, "owner": users.get(c.owner_id) if c and c.owner_id else None,
                         "acts": acts_by.get(c.id, []) if c else [],
                         "op_short": (f"تشغيل {veh_word} غير مؤكد" if "غير مؤكد" in note else
                                      (f"تشغيل {veh_word} مؤكد" if note else "")),
                         "phones": [x for x in (c.contacts if c else []) if x.kind == "phone"],
                         "emails": [x for x in (c.contacts if c else []) if x.kind == "email"],
                         "last_by": users.get(c.last_attempt_by_id) if c and c.last_attempt_by_id else None})
        costs = _run_source_costs(s, cur)
        minutes = (cur.stats or {}).get("_minutes") or (round(((cur.finished_at or now_utc()) - cur.started_at)
                                                            .total_seconds() / 60, 1) if cur.started_at else None)
        for src in cur.sources or []:
            v = (cur.stats or {}).get(src) or {}
            comp = v.get("complete", 0)
            per_src.append({"src": src, "label": D.SOURCES.get(src, {}).get("label", src), **{k: v.get(k, 0) for k in (
                "discovered", "new", "complete", "incomplete", "duplicate", "existing_customer", "pending_verify", "rejected_name")},
                "cost": costs.get(src, 0.0), "cpc": round(costs.get(src, 0.0) / comp, 2) if comp else None})
    else:
        minutes = None
    def _reachable(x):  # هاتف أو بريد، أو منشأة لها مسؤول أو ملاحظة متابعة لدينا
        c = x["c"]
        return bool(x["phones"] or x["emails"] or (c and (c.owner_id or c.last_note)))
    no_contact = [x for x in rows if not _reachable(x)]
    if not show_all:  # بلا هاتف ولا بريد: لا يستطيع الفريق التواصل معها — تُخفى افتراضيًا
        rows = [x for x in rows if _reachable(x)]
    return render(request, "signals.html", user, s, runs=runs, cur=cur, rows=rows, per_src=per_src, minutes=minutes,
                  hidden_n=len(no_contact), show_all=bool(show_all),
                  TRACKS=D.SIGNAL_TRACKS, ACTIVITIES=ACTIVITIES, DIR_SECTORS=SECTORS, GEO_REGIONS=geo.REGIONS,
                  GEO_PLACES=geo.PLACES, STATUSES=STATUSES, goal_t=_goal(s), goal_n=_ach(s), g_cost=__import__("mandoob.google_live", fromlist=["x"]).COST_PER_SEARCH, g_max=GOOGLE_MAX_SEARCHES,
                  reps=list(s.scalars(select(User).where(User.active.is_(True)).order_by(User.name))),
                  SEARCH_GROUPS=__import__("mandoob.activities", fromlist=["x"]).SEARCH_GROUPS,
                  google_key=bool(settings.google_places_api_key),
                  google_status=__import__("mandoob.google_live", fromlist=["x"]).get_status(s),
                  busy=any(r.status in ("pending", "running") for r in s.scalars(
                      select(DirectoryRun).where(DirectoryRun.status.in_(["pending", "running"])))))


GOOGLE_MAX_SEARCHES = 10  # حد البحث الواحد من «اكتشاف من خرائط جوجل» — للتركيز في الصرف


@app.get("/signals/google", response_class=HTMLResponse)
def signals_google(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    """بحث خرائط Google بالنشاط: نشاط (أو أكثر) × مدينة (أو أكثر)، عبارة لكل زوج — للعرض فقط، لا يُحفظ شيء."""
    from .. import geo, google_live as G
    from ..activities import ACTIVITIES, normalize_selection
    from ..models import Contact
    from ..overture import CITY_BBOX
    acts = normalize_selection([a for a in request.query_params.getlist("activities") if a != "__all__"])
    places = [p for p in request.query_params.getlist("places") if p in geo.PLACES]
    plan = [(a, p) for a in acts for p in places]
    error, groups, done, seen = None, [], 0, set()
    if not acts:
        error = "اختر نشاطًا واحدًا على الأقل (لا يُبحث في Google عن «جميع الأنشطة» حتى لا يتشتت الصرف)."
    elif not places:
        error = "اختر في «النطاق» ← «مدينة بعينها» مدينة واحدة أو أكثر — البحث في Google يكون لكل مدينة على حدة."
    elif len(plan) > GOOGLE_MAX_SEARCHES:
        error = (f"اخترت {len(acts)} نشاط × {len(places)} مدينة = {len(plan)} بحثًا (≈ ${len(plan) * G.COST_PER_SEARCH:.2f}). "
                 f"الحد {GOOGLE_MAX_SEARCHES} بحوث في المرة — ضيّق الأنشطة أو المدن للتركيز في الصرف.")
    else:
        phones = {v for (v,) in s.execute(select(Contact.value).where(Contact.kind == "phone"))}
        names = {v for (v,) in s.execute(select(Company.name_norm))}
        force = request.query_params.get("repeat") == "1"
        log = G.query_log(s)
        for a, p in plan:
            q = f"{ACTIVITIES[a]['label']} في {geo.PLACES[p]['ar']}"
            if q in log and not force:  # سبق خلال 30 يومًا: Google تعيد النتائج نفسها — لا نصرف مرتين
                groups.append({"query": q, "rows": [], "error": None, "skipped": log[q], "hidden": 0})
                continue
            bb = CITY_BBOX.get(p)
            center = ((bb[2] + bb[3]) / 2, (bb[0] + bb[1]) / 2) if bb else None
            try:
                rows = G.search(q, center)
                done += 1
            except G.LiveError as e:
                groups.append({"query": q, "rows": [], "error": str(e), "skipped": None, "hidden": 0})
                break
            G.log_query(q)
            out, hidden = [], 0
            for r in rows:
                k = r.get("maps") or (r["name"], r.get("phone"))
                if k in seen:
                    continue
                seen.add(k)
                if not r.get("phone"):  # بلا رقم: لا فائدة للمبيعات (Google لا تعرض البريد)
                    hidden += 1
                    continue
                ph = normalize_phone(r.get("phone") or "")
                r["e164"] = ph
                r["exists"] = bool((ph and ph in phones) or normalize_name(r["name"]) in names)
                out.append(r)
            groups.append({"query": q, "rows": out, "error": None, "skipped": None, "hidden": hidden})
    return render(request, "signals_google.html", user, s, gresults=groups, error=error, done=done, plan=plan,
                  cost=G.COST_PER_SEARCH, budget=G.budget(s), ACTIVITIES=ACTIVITIES, GEO_PLACES=geo.PLACES,
                  acts=acts, places=places, max_n=GOOGLE_MAX_SEARCHES,
                  back_qs=str(request.url.query))


@app.post("/signals/run")
async def signals_run(request: Request, user: User = Depends(require_manager), s=Depends(get_db, scope="function")):
    from .. import directory as D, geo
    from ..activities import ACTIVITIES
    from ..auth import audit
    from ..goal import halt_reason
    form = await request.form()
    if (h := halt_reason()):
        flash(request, f"توقف الجمع لهذا اليوم: {h}", "err")
        return back("/signals")
    tracks = [x for x in form.getlist("tracks") if x in D.SIGNAL_TRACKS] or ["sig_direct"]
    acts = form.getlist("activities")
    acts = "__all__" if (not acts or "__all__" in acts) else \
        [a for a in acts if a in ACTIVITIES or a.startswith(("group:", "sector:"))]
    mode = form.get("scope_mode") or "all"
    if mode == "places":
        pl = [p for p in form.getlist("places") if p in geo.PLACES]
        scope = {"places": pl} if pl else {"all": True}
    elif mode == "regions":
        rg = [r for r in form.getlist("regions") if r in geo.REGIONS]
        scope = {"regions": rg} if rg else {"all": True}
    else:
        scope = {"all": True}
    try:
        limit = max(3, min(int(form.get("limit") or 30), 400))
        budget = max(0.5, min(float(form.get("budget") or 5), 200.0))
    except ValueError:
        limit, budget = 30, 5.0
    r = D.request(s, sources=tracks, params={"activities": acts, "scope": scope, "stage1_limit": limit,
                                             "signals": True, "force_repeat": bool(form.get("repeat"))},
                  budget=budget, user_id=user.id)
    if r.sources != tracks:
        flash(request, f"دفعة أخرى تعمل الآن (#{r.id}) — ستبدأ دفعتك بعد انتهائها؛ أعد المحاولة بعد قليل", "err")
        return back("/signals")
    audit(s, user, "signals_run", None, tracks=tracks, scope=scope, limit=limit, budget=budget)
    flash(request, f"بدأت دفعة فرص البيع #{r.id} — يلتقطها العامل خلال دقيقة. الحد {limit} اسمًا والميزانية ${budget:.2f}.")
    return back(f"/signals?run={r.id}")


# ---------------------------------------------------------------- حاسبة تكلفة وقود الأسطول (صفحة عامة)

@app.get("/fleet-calculator", response_class=HTMLResponse)
def fleet_calculator(request: Request, src: str = "", done: int = 0, s=Depends(get_db, scope="function")):
    staff = _session_user(request, s, "admin")
    return templates.TemplateResponse(request, "fleet_calculator.html", {
        "src": "".join(ch for ch in src if ch.isalnum() or ch in "-_")[:40], "done": done,
        "is_admin": bool(staff and staff.role in ("admin", "manager")),
        "flash": request.session.pop("flash", None)})


@app.post("/fleet-calculator")
def fleet_calculator_submit(request: Request, vehicles: str = Form(...), spend: str = Form(...),
                            company_name: str = Form(...), contact_name: str = Form(""), phone: str = Form(""),
                            email: str = Form(""), consent: str = Form(""), src: str = Form(""),
                            website_url: str = Form(""), s=Depends(get_db, scope="function")):
    """«أرغب في مراجعة تكلفة أسطولي مع فريق سيارة أب»: يظهر الطلب للفريق مع عدد المركبات ومصدر الطلب."""
    from ..leads import create_lead, hash_ip, too_many
    from ..models import InboundLead
    if website_url:  # حقل مخفي لاصطياد البرامج الآلية
        return back("/fleet-calculator?done=1")
    try:
        nveh = max(1, min(int(re.sub(r"\D", "", vehicles) or 0), 100000))
        per = max(0.0, min(float(re.sub(r"[^\d.]", "", spend) or 0), 1_000_000.0))
    except ValueError:
        nveh, per = 0, 0.0
    if not nveh or not company_name.strip() or not consent or not (normalize_phone(phone) or normalize_email(email)):
        flash(request, "أدخل عدد المركبات واسم المنشأة ورقم جوال أو بريدًا صحيحًا، ووافق على التواصل", "err")
        return back("/fleet-calculator")
    ip = hash_ip(request.client.host if request.client else None, settings.secret_key)
    if too_many(s, ip):
        flash(request, "تم استلام عدة طلبات من هذا الجهاز. سنتواصل معكم قريبًا.", "err")
        return back("/fleet-calculator")
    monthly, yearly = round(nveh * per), round(nveh * per * 12)
    staff = _session_user(request, s, "admin")
    is_test = bool(staff and staff.role in ("admin", "manager"))  # طلب من حساب الإدارة = تجريبي
    clean_src = "".join(ch for ch in src if ch.isalnum() or ch in "-_")[:40]
    lead = create_lead(s, company_name=company_name, city="", vehicles=nveh, activity=None, offer_id=None,
                       service_text="مراجعة تكلفة وقود الأسطول", contact_name=contact_name or company_name,
                       phone=phone, email=email, preferred_channel="phone",
                       source="fuel_calculator" + (f":{clean_src}" if clean_src else ""),
                       notes=f"حاسبة الوقود: {nveh} مركبة × {per:,.0f} ر.س شهريًا = {monthly:,} ر.س شهريًا / {yearly:,} ر.س سنويًا",
                       ip_hash=ip)
    if is_test:
        lead.is_test = True
        c = s.get(Company, lead.company_id) if lead.company_id else None
        if c is not None and c.lead_source and c.lead_source.startswith("fuel_calculator"):
            c.is_test = True  # مستبعد من أرقام المبيعات والهدف اليومي
    return back("/fleet-calculator?done=1")
