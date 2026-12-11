"""«حملة بريدية من ملف Excel» — اختبار من المداخل الحقيقية.

يغطّي: قراءة الملف وتخطّي العناوين، تصنيف الصفوف (غير صالح/مكرر/تعارض اسم للمراجعة/اسم فارغ/محظور بالأهلية/مؤهّل)،
إعادة استخدام الأهلية والامتثال (الرفع ليس موافقة)، تنزيل النموذج، تدفّق الويب (رفع ← مراجعة ← معاينة)،
واختبار القبول: ملفٌ بشركتين باسمين وبريدين مختلفين (example.com) يُرسَل عبر صندوق التجربة،
ويُتحقَّق أن كل بريد استلم العرض باسم شركته من ملف Excel. ينظّف نفسه على قاعدة الاختبار المشتركة."""
import io

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import delete, select

from helpers import ensure_mail, otp_login
from mandoob import campaigns as CM
from mandoob import excel_campaign as XL
from mandoob import marketing as MK
from mandoob.companies import normalize_name
from mandoob.db import init_db, session_scope
from mandoob.mail.sandbox import ROOT
from mandoob.models import (Activity, Company, Consent, Contact, MarketingCampaign,
                            MarketingSend, Suppression, User)
from mandoob.web.app import app

ADMIN = "admin@sayaraup.test"
TAG = "XLTEST"
DOM = "example.com"
_cids: list[int] = []


def _co(s, name, *, email=None, consent=True, **kw) -> Company:
    full = f"{TAG}-{name}"
    c = Company(name=full, name_norm=normalize_name(full)[:300], is_test=False, website=f"https://{DOM}")
    for k, v in kw.items():
        setattr(c, k, v)
    s.add(c)
    s.flush()
    _cids.append(c.id)
    if email:
        s.add(Contact(company_id=c.id, kind="email", value=email.lower(), source_url=f"https://{DOM}", verified=True))
        if consent:
            s.add(Consent(company_id=c.id, channel="email", basis="published_business_contact", granted=True))
    return c


def setup_module():
    init_db()
    ensure_mail()
    from mandoob.auth import ensure_admin
    ensure_admin(ADMIN, "admin-pass-123")
    with session_scope() as s:
        # شركتان مؤهّلتان ببريدين داخليين مختلفين (أسماء قاعدة البيانات مختلفة عن أسماء Excel عمدًا)
        _co(s, "alpha-db", email=f"alpha@{DOM}")
        _co(s, "beta-db", email=f"beta@{DOM}")
        _co(s, "noconsent", email=f"noconsent@{DOM}", consent=False)  # لا أساس تواصل ⇒ محظور
        _co(s, "existing", email=f"existing@{DOM}", is_existing_customer=True)  # عميل حالي ⇒ محظور


def teardown_module():
    from mandoob.db import engine
    with engine.begin() as cx:
        cx.exec_driver_sql("PRAGMA foreign_keys=OFF")
        camp_ids = [r[0] for r in cx.execute(select(MarketingCampaign.id).where(
            MarketingCampaign.name.like(f"{TAG}%"))).all()]
        if camp_ids:
            cx.execute(delete(MarketingSend).where(MarketingSend.campaign_id.in_(camp_ids)))
            cx.execute(delete(MarketingCampaign).where(MarketingCampaign.id.in_(camp_ids)))
        if _cids:
            cx.execute(delete(MarketingSend).where(MarketingSend.company_id.in_(_cids)))
            cx.execute(delete(Activity).where(Activity.company_id.in_(_cids)))
            cx.execute(delete(Suppression).where(Suppression.company_id.in_(_cids)))
            cx.execute(delete(Consent).where(Consent.company_id.in_(_cids)))
            cx.execute(delete(Contact).where(Contact.company_id.in_(_cids)))
            cx.execute(delete(Company).where(Company.id.in_(_cids)))


def _owner(s):
    return s.scalar(select(User).where(User.email == ADMIN))


def _xlsx_bytes(rows, *, header=True) -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    if header:
        ws.append(XL.TEMPLATE_HEADERS)
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _set_engine(on: bool, cap: int):
    with session_scope() as s:
        MK.set_settings(s, {"master_on": on, "email_daily_cap": cap}, by="test")


# ---------------------------------------------------------------- النموذج والقراءة

def test_template_has_two_headed_columns():
    wb = load_workbook(io.BytesIO(XL.template_bytes()), read_only=True)
    ws = wb.worksheets[0]
    vals = [list(r) for r in ws.iter_rows(values_only=True)]
    assert XL.TEMPLATE_HEADERS[0] in str(vals) and XL.TEMPLATE_HEADERS[1] in str(vals)
    # يقرأ النموذج نفسه بنجاح ويتخطّى العناوين/السطر التعريفي
    parsed = XL.parse_rows(XL.template_bytes())
    assert len(parsed) == 2 and parsed[0]["email"] == "info@example.com"


def test_parse_skips_header_and_blank_rows():
    data = _xlsx_bytes([["شركة ١", "a@example.com"], ["", ""], ["شركة ٢", "b@example.com"]])
    rows = XL.parse_rows(data)
    assert len(rows) == 2 and rows[0]["name"] == "شركة ١" and rows[1]["email"] == "b@example.com"


def test_parse_rejects_non_xlsx():
    import pytest
    with pytest.raises(XL.UploadError):
        XL.parse_rows(b"not a zip file")


# ---------------------------------------------------------------- تصنيف المراجعة

def test_review_invalid_duplicate_conflict_and_empty_name():
    raw = [
        {"row": 2, "name": "شركة صحيحة", "email": f"alpha@{DOM}"},        # مؤهّل
        {"row": 3, "name": "بريد خاطئ", "email": "not-an-email"},         # غير صالح
        {"row": 4, "name": "شركة صحيحة", "email": f"alpha@{DOM}"},        # مكرر (نفس الاسم) ⇒ duplicate
        {"row": 5, "name": "اسم مختلف", "email": f"beta@{DOM}"},          # تعارض اسم
        {"row": 6, "name": "اسم آخر", "email": f"beta@{DOM}"},            # تعارض اسم ⇒ كلاهما review
        {"row": 7, "name": "", "email": f"noconsent@{DOM}"},             # اسم فارغ ⇒ review
    ]
    with session_scope() as s:
        rev = XL.review(s, raw)
    by_row = {r["row"]: r for r in rev["rows"]}
    assert by_row[2]["status"] == XL.ST_ELIGIBLE
    assert by_row[3]["status"] == XL.ST_INVALID
    assert by_row[4]["status"] == XL.ST_DUPLICATE
    assert by_row[5]["status"] == XL.ST_REVIEW and by_row[6]["status"] == XL.ST_REVIEW  # لا نختار اسمًا تلقائيًا
    assert by_row[7]["status"] == XL.ST_REVIEW and "فارغ" in by_row[7]["reason"]


def test_review_applies_recorded_eligibility():
    """الامتثال: رفع الملف ليس موافقة — بلا أساس تواصل/عميل حالي/بريد مجهول ⇒ محظور."""
    raw = [
        {"row": 2, "name": "شركة ألف", "email": f"alpha@{DOM}"},          # مؤهّل (موافقة مسجّلة)
        {"row": 3, "name": "بلا موافقة", "email": f"noconsent@{DOM}"},    # محظور: لا أساس تواصل
        {"row": 4, "name": "عميل حالي", "email": f"existing@{DOM}"},      # محظور: عميل حالي
        {"row": 5, "name": "مجهولة", "email": "stranger@notindb.example"},  # محظور: غير معروفة في المنصة
    ]
    with session_scope() as s:
        rev = XL.review(s, raw)
    by_row = {r["row"]: r for r in rev["rows"]}
    assert by_row[2]["status"] == XL.ST_ELIGIBLE
    assert by_row[3]["status"] == XL.ST_BLOCKED and "أساس" in by_row[3]["reason"]
    assert by_row[4]["status"] == XL.ST_BLOCKED
    assert by_row[5]["status"] == XL.ST_BLOCKED and by_row[5].get("company_id") is None
    assert rev["eligible"] == 1


def test_review_honors_suppression_for_matched_company():
    with session_scope() as s:
        co = s.scalar(select(Company).where(Company.name == f"{TAG}-alpha-db"))
        s.add(Suppression(kind="email", value=f"alpha@{DOM}", channel="email", reason="طلب إيقاف", company_id=co.id))
        s.flush()
        rev = XL.review(s, [{"row": 2, "name": "ش", "email": f"alpha@{DOM}"}])
        assert rev["rows"][0]["status"] == XL.ST_BLOCKED
        # تنظيف حتى لا يؤثر على بقية الاختبارات
        s.execute(delete(Suppression).where(Suppression.value == f"alpha@{DOM}"))


# ---------------------------------------------------------------- اختبار القبول (الأهم)

def test_acceptance_each_company_gets_its_own_name_via_sandbox():
    """ملف بشركتين باسمين وبريدين مختلفين ⇒ كل بريد يستلم العرض باسم شركته من ملف Excel."""
    name_a, name_b = f"{TAG}-شركة-ألف-العالمية", f"{TAG}-شركة-باء-المحدودة"
    email_a, email_b = f"alpha@{DOM}", f"beta@{DOM}"
    data = _xlsx_bytes([[name_a, email_a], [name_b, email_b]])
    _set_engine(True, 100)
    with session_scope() as s:
        raw = XL.parse_rows(data)
        rev = XL.review(s, raw)
        assert rev["eligible"] == 2
        camp = XL.build_campaign(s, _owner(s), f"{TAG}-قبول",
                                 subject="عرض سيارة آب | {اسم_الشركة}",
                                 body="السادة فريق {اسم_الشركة} المحترمين، نقدّم لكم عرضنا.", rev=rev)
        s.flush()
        cid = camp.id
        # الاسم المُخزَّن للمستلم يأتي من Excel لا من قاعدة البيانات
        sends = {x.email: x for x in s.scalars(select(MarketingSend).where(MarketingSend.campaign_id == cid))}
        assert sends[email_a].company_name == name_a and sends[email_b].company_name == name_b
        CM.launch(s, camp, _owner(s))
    CM.tick()   # الإرسال الخلفي عبر صندوق التجربة
    with session_scope() as s:
        c = CM.counts(s, cid)
        assert c["sent"] == 2 and c["queued"] == 0
        assert s.get(MarketingCampaign, cid).status == "done"

    # نقرأ رسائل صندوق التجربة ونتحقق أن كل بريد استلم اسمه هو
    from email import message_from_bytes, policy
    found = {}
    for f in sorted((ROOT / "outbox").glob("*.eml")):
        m = message_from_bytes(f.read_bytes(), policy=policy.default)
        to = str(m["To"]).strip().lower()
        if to in (email_a, email_b) and TAG in str(m["Subject"]):
            body = m.get_body(preferencelist=("plain",)).get_content()
            found[to] = (str(m["Subject"]), body)
    assert set(found) == {email_a, email_b}
    # كل رسالة تحمل اسم شركتها، ولا تحمل اسم الأخرى، ولا يبقى الرمز حرفيًا
    assert name_a in found[email_a][0] and name_a in found[email_a][1]
    assert name_b in found[email_b][0] and name_b in found[email_b][1]
    assert name_b not in found[email_a][1] and name_a not in found[email_b][1]
    assert "{اسم_الشركة}" not in found[email_a][1] and "{اسم_الشركة}" not in found[email_b][1]
    _set_engine(False, 0)


def test_image_only_keeps_name_in_subject():
    """إرسال صورة فقط (بلا نص): الاسم يبقى في العنوان."""
    from mandoob.models import Attachment
    with session_scope() as s:
        rev = XL.review(s, [{"row": 2, "name": "شركة الصورة", "email": f"alpha@{DOM}"}])
        camp = XL.build_campaign(s, _owner(s), f"{TAG}-صورة", subject="عرض | {اسم_الشركة}", body="", rev=rev)
        s.flush()
        att = Attachment(title="x", filename="x.png", data=b"img", size_bytes=3, sha256="z", mime_type="image/png")
        s.add(att); s.flush()
        camp.image_attachment_id, camp.image_mode = att.id, "inline"
        send = s.scalar(select(MarketingSend).where(MarketingSend.campaign_id == camp.id))
        from mandoob.models import MailAccount
        acct = MailAccount(provider="sandbox", sender_address="s@sayaraup.test", sender_name="سيارة آب")
        subject, _text, html = CM.render_message(camp, send, acct)
        assert "شركة الصورة" in subject and "/campaign-image/" in html


def test_row_needs_correction_detects_empty_and_leftover_token():
    assert XL.row_needs_correction("", "عرض {اسم_الشركة}", "نص") is True       # اسم فارغ
    assert XL.row_needs_correction("شركة", "عرض {اسم_الشركة}", "مرحبا") is False  # يُستبدل
    # لو كان الاسم نفسه يحوي الرمز يبقى حرفيًا بعد الاستبدال
    assert XL.row_needs_correction("{اسم_الشركة}", "x", "y {اسم_الشركة}") is True


# ---------------------------------------------------------------- تدفّق الويب والصلاحيات

def test_web_requires_login():
    with TestClient(app) as c:
        assert c.get("/marketing/excel", follow_redirects=False).status_code in (302, 303, 307)


def test_web_template_download_and_upload_flow():
    data = _xlsx_bytes([["شركة ويب ألف", f"alpha@{DOM}"], ["شركة ويب باء", f"beta@{DOM}"],
                        ["سيّئة", "bad-email"]])
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        r = c.get("/marketing/excel/template")
        assert r.status_code == 200 and r.headers["content-type"].startswith(
            "application/vnd.openxmlformats")
        up = c.post("/marketing/excel/upload",
                    data={"name": f"{TAG}-ويب", "subject": "عرض | {اسم_الشركة}", "body": "فريق {اسم_الشركة}"},
                    files={"file": ("list.xlsx", data, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                    follow_redirects=False)
        assert up.status_code == 303 and "/marketing/excel?cid=" in up.headers["location"]
        cid = int(up.headers["location"].rsplit("=", 1)[1])
        page = c.get(f"/marketing/excel?cid={cid}")
        assert page.status_code == 200
        assert "شركة ويب ألف" in page.text and "مؤهّلة" in page.text and "بريد غير صالح" in page.text
        # معاينة صف بعينه باسمه الحقيقي
        with session_scope() as s:
            send = s.scalar(select(MarketingSend).where(MarketingSend.campaign_id == cid,
                                                        MarketingSend.email == f"alpha@{DOM}"))
            sid = send.id
        pv = c.get(f"/marketing/excel/{cid}/preview/{sid}")
        assert pv.status_code == 200 and "شركة ويب ألف" in pv.text
