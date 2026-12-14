"""مركز التسويق الذكي — اختبار محرّك الحملات البريدية من المداخل الحقيقية.

يغطّي: الأهلية والاستبعاد والتكرار، «تحديد حتى N»، إنشاء الحملة والمستلمين، بوّابات الإطلاق (المحرّك/السقف)،
النسخة التجريبية عبر مزوّد صندوق التجربة، الإرسال الخلفي مع تسجيله في ملف الشركة واحتسابه عرضًا،
رابط إلغاء الاشتراك العام (opt-out + قائمة إيقاف)، ومنع الإرسال المزدوج. ينظّف نفسه على قاعدة الاختبار المشتركة."""
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from helpers import ensure_mail, otp_login
from mandoob import campaigns as CM
from mandoob import marketing as MK
from mandoob.companies import normalize_name
from mandoob.db import init_db, session_scope
from mandoob.models import (Activity, Company, Consent, Contact, MarketingCampaign,
                            MarketingSend, Suppression, User)
from mandoob.web.app import app

ADMIN = "admin@sayaraup.test"
TAG = "CMPTEST"
DOM = "cmptest.example"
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
        s.add(Contact(company_id=c.id, kind="email", value=email, source_url=f"https://{DOM}", verified=True))
        if consent:
            s.add(Consent(company_id=c.id, channel="email", basis="published_business_contact", granted=True))
    return c


def setup_module():
    init_db()
    ensure_mail()
    from mandoob.auth import ensure_admin
    ensure_admin(ADMIN, "admin-pass-123")
    with session_scope() as s:
        _co(s, "مؤهل-١", email=f"a@{DOM}")
        _co(s, "مؤهل-٢", email=f"b@{DOM}")
        _co(s, "مؤهل-٣", email=f"c@{DOM}")
        _co(s, "بلا-موافقة", email=f"d@{DOM}", consent=False)  # لا أساس تواصل ⇒ مستبعد
        _co(s, "عميل-حالي", email=f"e@{DOM}", is_existing_customer=True)  # مستبعد
        _co(s, "موقوف", email=f"f@{DOM}", do_not_contact=True)           # مستبعد
        _co(s, "عميل-CRM", email=f"g@{DOM}", crm_id="C-999")             # مستبعد (معنا من قبل)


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
        cx.execute(delete(Suppression).where(Suppression.value.like(f"%{DOM}%")))
        cx.execute(delete(MarketingCampaign).where(MarketingCampaign.name.like(f"{TAG}%")))


def _by(s, name):
    return s.scalar(select(Company).where(Company.name == f"{TAG}-{name}"))


def _owner(s):
    return s.scalar(select(User).where(User.email == ADMIN))


def _set_engine(on: bool, cap: int):
    with session_scope() as s:
        MK.set_settings(s, {"master_on": on, "email_daily_cap": cap}, by="test")


def test_browse_shows_eligibility_and_reasons():
    with session_scope() as s:
        rows, total, stat = CM.browse(s, page=1, per=200)
        mine = {r["name"].split("-", 1)[1]: r for r in rows if r["name"].startswith(TAG)}
        assert mine["مؤهل-١"]["eligible"] is True
        assert mine["بلا-موافقة"]["eligible"] is False and "أساس" in mine["بلا-موافقة"]["reason"]
        assert mine["عميل-حالي"]["eligible"] is False
        assert mine["موقوف"]["eligible"] is False
        assert mine["عميل-CRM"]["eligible"] is False and "CRM" in mine["عميل-CRM"]["reason"]
        assert total >= 7


def test_crm_customer_excluded_from_marketing():
    """عميل CRM (crm_id مضبوط) مستبعد دائمًا من حملات الاكتساب حتى لو لم يُعلَّم is_existing_customer."""
    with session_scope() as s:
        c = _by(s, "عميل-CRM")
        ok, why, _ = CM.eligibility(s, c)
        assert ok is False and "CRM" in why


def test_preview_excludes_and_dedupes():
    with session_scope() as s:
        m1 = _by(s, "مؤهل-١").id
        ids = [m1, m1, _by(s, "مؤهل-٢").id, _by(s, "مؤهل-٣").id,
               _by(s, "بلا-موافقة").id, _by(s, "عميل-حالي").id, _by(s, "موقوف").id]  # m1 مكرّر
        pv = CM.preview(s, ids)
        assert pv["selected"] == 7
        assert pv["eligible"] == 3           # ثلاثة مؤهّلون فقط
        assert pv["dedup_removed"] == 1      # تكرار «مؤهل-١» يُزال بالبريد
        assert pv["excluded"] == 3           # بلا-موافقة + عميل-حالي + موقوف
        assert sum(pv["reasons"].values()) == 3


def test_resolve_select_all_respects_cap():
    with session_scope() as s:
        ids = CM.resolve_ids(s, select_all=True, filters={"q": TAG}, limit=2)
        assert len(ids) == 2                 # السقف يُحترم
        for cid in ids:
            ok, _why, _e = CM.eligibility(s, s.get(Company, cid))
            assert ok is True


def test_create_campaign_builds_unique_recipients():
    with session_scope() as s:
        m1 = _by(s, "مؤهل-١").id
        ids = [m1, _by(s, "مؤهل-٢").id, _by(s, "مؤهل-٣").id, m1, _by(s, "عميل-حالي").id]  # m1 مكرّر
        camp = CM.create_campaign(s, _owner(s), f"{TAG}-حملة-أساسية", ids, subject="مرحبا {الشركة}", body="نص")
        s.flush()
        assert camp.total == 3
        n = s.scalar(select(__import__("sqlalchemy").func.count(MarketingSend.id)).where(
            MarketingSend.campaign_id == camp.id))
        assert n == 3
        emails = {r.email for r in s.scalars(select(MarketingSend).where(MarketingSend.campaign_id == camp.id))}
        assert emails == {f"a@{DOM}", f"b@{DOM}", f"c@{DOM}"}


def test_launch_blocked_until_engine_on_and_cap_set():
    _set_engine(False, 0)
    with session_scope() as s:
        ids = [_by(s, "مؤهل-١").id, _by(s, "مؤهل-٢").id]
        camp = CM.create_campaign(s, _owner(s), f"{TAG}-حملة-بوابة", ids, subject="س", body="ن")
        s.flush()
        cid = camp.id
        ok, _msg = CM.launch(s, camp, _owner(s))
        assert ok is False and camp.status == "draft"     # المحرّك موقوف + سقف ٠
    _set_engine(True, 100)
    with session_scope() as s:
        camp = s.get(MarketingCampaign, cid)
        ok, _msg = CM.launch(s, camp, _owner(s))
        assert ok is True and camp.status == "sending"
    _set_engine(False, 0)


def test_test_send_uses_sandbox():
    with session_scope() as s:
        ids = [_by(s, "مؤهل-١").id]
        camp = CM.create_campaign(s, _owner(s), f"{TAG}-تجربة", ids, subject="تجربة", body="مرحبا")
        s.flush()
        ok, msg = CM.test_send(s, camp, "owner@sayaraup.test")
        assert ok is True, msg


def test_background_send_logs_and_marks_offer():
    _set_engine(True, 100)
    with session_scope() as s:
        ids = [_by(s, "مؤهل-٢").id, _by(s, "مؤهل-٣").id]
        camp = CM.create_campaign(s, _owner(s), f"{TAG}-إرسال", ids, subject="عرض {الشركة}", body="تفاصيل العرض")
        camp.mark_as_offer = True
        s.flush()
        cid = camp.id
        CM.launch(s, camp, _owner(s))
    CM.tick()   # دورة العامل: ترسل الدفعة عبر صندوق التجربة
    with session_scope() as s:
        c = CM.counts(s, cid)
        assert c["sent"] == 2 and c["queued"] == 0
        camp = s.get(MarketingCampaign, cid)
        assert camp.status == "done"
        # احتُسبت عرضًا: offer_sent_at + نشاط مُسجّل في ملف الشركة
        co = _by(s, "مؤهل-٢")
        assert co.offer_sent_at is not None
        act = s.scalar(select(Activity).where(Activity.company_id == co.id, Activity.kind == "campaign_sent"))
        assert act is not None
    _set_engine(False, 0)


def test_double_launch_is_idempotent():
    _set_engine(True, 100)
    with session_scope() as s:
        ids = [_by(s, "مؤهل-١").id]
        camp = CM.create_campaign(s, _owner(s), f"{TAG}-تكرار", ids, subject="س", body="ن")
        s.flush()
        cid = camp.id
        CM.launch(s, camp, _owner(s))
        ok, _msg = CM.launch(s, camp, _owner(s))   # ثانية
        assert ok is True and camp.status == "sending"
    with session_scope() as s:
        n = s.scalar(select(__import__("sqlalchemy").func.count(MarketingSend.id)).where(
            MarketingSend.campaign_id == cid))
        assert n == 1                               # لا تتضاعف الصفوف
    _set_engine(False, 0)


def test_get_unsubscribe_does_not_opt_out():
    """GET يعرض صفحة تأكيد فقط ولا يُلغي — حماية من روبوتات فحص الروابط التي تفتح كل رابط عند التسليم."""
    with session_scope() as s:
        co = _by(s, "مؤهل-١")
        send = MarketingSend(campaign_id=0, company_id=co.id, email=f"a@{DOM}")
        token = CM.unsub_token(send)
        cid = co.id
    with TestClient(app) as c:
        r = c.get(f"/u/{token}")
        assert r.status_code == 200 and "تأكيد إلغاء الاشتراك" in r.text
    with session_scope() as s:
        # لا إيقاف بعد GET
        sup = s.scalar(select(Suppression).where(Suppression.company_id == cid, Suppression.channel == "email"))
        assert sup is None


def test_post_unsubscribe_opts_out():
    """الإلغاء الفعلي يتم على POST (ضغط الزر أو نقرة Gmail الواحدة)."""
    with session_scope() as s:
        co = _by(s, "مؤهل-٣")
        send = MarketingSend(campaign_id=0, company_id=co.id, email=f"c@{DOM}")
        token = CM.unsub_token(send)
    with TestClient(app) as c:
        r = c.post(f"/u/{token}")
        assert r.status_code == 200 and "تم إلغاء اشتراكك" in r.text
    with session_scope() as s:
        co = _by(s, "مؤهل-٣")
        sup = s.scalar(select(Suppression).where(Suppression.company_id == co.id, Suppression.channel == "email"))
        assert sup is not None
        ok, _why, _e = CM.eligibility(s, co)
        assert ok is False                          # لم يعد مؤهّلًا للبريد التسويقي بعد الإيقاف


def test_campaign_email_has_list_unsubscribe_headers():
    """رسالة الحملة تحمل ترويسات List-Unsubscribe + One-Click Post (RFC 8058)."""
    from mandoob.models import MailAccount
    with session_scope() as s:
        co = _by(s, "مؤهل-٢")
        send = MarketingSend(campaign_id=0, company_id=co.id, company_name="ش", email=f"b@{DOM}")
        camp = MarketingCampaign(name="h", subject="عرض", body="نص", image_mode="none")
        acct = MailAccount(provider="resend", sender_address="offers@send.mandoob.live", sender_name="سيارة آب")
        out = CM._build_email(s, camp, acct, send.email, "عرض", "نص", "<p>نص</p>",
                              unsub_url=CM.unsub_url_for(send))
        assert out.headers.get("List-Unsubscribe", "").startswith("<http")
        assert out.headers.get("List-Unsubscribe-Post") == "List-Unsubscribe=One-Click"


def test_companies_page_requires_login():
    with TestClient(app) as c:
        assert c.get("/marketing/companies", follow_redirects=False).status_code in (302, 303, 307)
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        assert c.get("/marketing/companies").status_code == 200


def test_vip_block_and_detection():
    from mandoob import campaigns as CP
    vip_html = CP.render_campaign_html("مرحبًا\n\nنص", "", "سيارة آب", "", "http://x/u/t", vip=True)
    norm_html = CP.render_campaign_html("مرحبًا\n\nنص", "", "سيارة آب", "", "http://x/u/t", vip=False)
    assert "VIP" in vip_html and "كبار العملاء" in vip_html
    assert "VIP" not in norm_html

    class Big:
        vehicles_estimate = 60
        is_test = False

    class Small:
        vehicles_estimate = 2
        is_test = False

    assert CP.is_vip_company(Big()) is True       # أسطول كبير ⇒ VIP
    assert CP.is_vip_company(Small()) is False     # أسطول صغير ⇒ عادي
    assert CP.is_vip_company(None) is False


def test_bilingual_en_blocks_render_ltr():
    from mandoob import campaigns as CP
    html = CP.render_campaign_html("عنوان عربي\n\nEN: English headline\n\nفقرة عربية\n\nEN: English line",
                                   "", "سيارة آب", "", "http://x/u/t")
    assert "English headline" in html and "dir=\"ltr\"" in html
    assert "EN:" not in html                        # تُزال البادئة من الناتج


def test_offer_greeting_uses_company_name_and_vip_signoff():
    """التحية تُظهر اسم الشركة، والتوقيع الافتراضي = «فريق علاقات كبار العملاء VIP»،
    والهوية خزامية (#66489D) في القالب نفسه (معاينة/تجربة/إرسال)."""
    from mandoob import campaigns as CP
    from mandoob import autopilot as AP
    from mandoob.models import MailAccount, MarketingCampaign, MarketingSend
    # حساب بلا توقيع ⇒ يسقط على التوقيع الافتراضي (فريق علاقات كبار العملاء)
    acct = MailAccount(provider="sandbox", sender_address="s@x.test", sender_name="سيارة آب",
                       signature_html="")
    camp = MarketingCampaign(name="t", subject=AP.DEFAULT_OFFER_SUBJECT, body=AP.DEFAULT_OFFER_BODY)
    send = MarketingSend(campaign_id=0, company_id=0, company_name="شركة النور", email="a@b.test")
    subject, text, html = CP.render_message(camp, send, acct)
    assert "مبروك يا فريق شركة النور" in html        # التحية باسم الشركة
    assert "{اسم_الشركة}" not in html and "{company}" not in html  # لا رموز متبقّية
    assert "فريق علاقات كبار العملاء" in html and "VIP" in html     # توقيع كبار العملاء
    assert "#66489D" in html                         # لون الهوية الخزامي
    assert "syarahapp.com.sa" in html                # زر/رابط زيارة الموقع
    assert "شركة النور" in text                       # النص الصريح أيضًا مُشخصَن


def test_offer_image_embedded_inline_cid():
    """صورة العرض تُضمّن داخل الرسالة (CID) لا كرابط خارجي — فتظهر في Outlook دون «تنزيل الصور»."""
    from mandoob import campaigns as CP
    from mandoob.mail.base import build_mime
    from mandoob.models import Attachment, MailAccount, MarketingCampaign
    _set_engine(True, 100)
    with session_scope() as s:
        att = Attachment(title="banner", filename="promo.jpg", data=b"\xff\xd8\xff\xe0JPEGDATA",
                         size_bytes=12, sha256="abc123", mime_type="image/jpeg")
        s.add(att); s.flush()
        acct = s.scalar(select(MailAccount)) or MailAccount(provider="sandbox", sender_address="s@x.test", sender_name="سيارة آب")
        camp = CP.create_campaign(s, _owner(s), f"{TAG}-img", [])
        camp.subject, camp.body = "عرض", "مرحبًا"
        camp.image_attachment_id, camp.image_mode = att.id, "inline"
        s.flush()
        _subj, _text, html = CP.render_message(camp, MarketingSend(campaign_id=camp.id, company_id=0,
                                               company_name="ش", email="a@b.test"), acct)
        out = CP._build_email(s, camp, acct, "a@b.test", "عرض", "t", html)
        assert out.inline_image_bytes and out.inline_image_cid == CP.INLINE_IMG_CID
        assert f"cid:{CP.INLINE_IMG_CID}" in out.html and "campaign-image/" not in out.html
        mime = build_mime(out)
        assert any(p.get_content_type() == "image/jpeg" for p in mime.walk())  # الصورة مضمّنة فعلًا


def test_draft_then_attach_and_imageonly():
    """تجهيز مسودّة فارغة، صورة فقط (بلا نص)، ثم إضافة الشركات بنفس العرض."""
    from mandoob.models import Attachment
    _set_engine(True, 100)
    with session_scope() as s:
        camp = CM.create_campaign(s, _owner(s), f"{TAG}-مسودة", [])
        s.flush()
        cid = camp.id
        assert camp.total == 0 and (camp.build_summary or {}).get("tests") == []
        att = Attachment(title="x", filename="x.png", data=b"img", size_bytes=3, sha256="x", mime_type="image/png")
        s.add(att)
        s.flush()
        camp.subject, camp.body, camp.image_attachment_id, camp.image_mode = "عرض", "", att.id, "inline"
        b = CM.launch_blockers(s, camp)
        assert any("مستلم" in x for x in b) and not any("نص" in x or "صورة" in x for x in b)  # صورة فقط تكفي
        n = CM.attach_recipients(s, camp, [_by(s, "مؤهل-١").id, _by(s, "مؤهل-٢").id])
        assert n == 2 and camp.total == 2
        assert CM.launch_blockers(s, camp) == []            # الآن يجوز الإطلاق
        # إضافة ثانية بنفس الشركات لا تضاعف
        assert CM.attach_recipients(s, camp, [_by(s, "مؤهل-١").id]) == 0 and camp.total == 2
    _set_engine(False, 0)
    from mandoob.db import engine as _eng
    with _eng.begin() as cx:
        cx.exec_driver_sql("PRAGMA foreign_keys=OFF")
        cx.execute(delete(MarketingSend).where(MarketingSend.campaign_id == cid))
        cx.execute(delete(MarketingCampaign).where(MarketingCampaign.id == cid))


def test_web_draft_prepare_test_then_attach():
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        r = c.post("/marketing/campaign/draft", data={"name": f"{TAG}-درافت"}, follow_redirects=False)
        assert r.status_code == 303
        cid = int(r.headers["location"].rsplit("/", 1)[1])
        files = {"image": ("o.png", b"\x89PNG\r\n\x1a\n", "image/png")}
        data = {"name": f"{TAG}-درافت", "subject": "عرض سيارة آب", "body": "", "image_mode": "inline"}
        assert c.post(f"/marketing/campaign/{cid}/edit", data=data, files=files, follow_redirects=False).status_code == 303
        # تجربة على بريد داخلي والعدد صفر
        assert c.post(f"/marketing/campaign/{cid}/test", data={"to": "owner@sayaraup.test"},
                      follow_redirects=False).status_code == 303
        assert c.get(f"/marketing/companies?draft={cid}").status_code == 200
        with session_scope() as s:
            ids = [str(_by(s, "مؤهل-١").id)]
        r2 = c.post("/marketing/campaign/new", data={"draft": str(cid), "pick": ids}, follow_redirects=False)
        assert r2.status_code == 303 and r2.headers["location"] == f"/marketing/campaign/{cid}"
    with session_scope() as s:
        camp = s.get(MarketingCampaign, cid)
        assert camp.total == 1 and camp.image_attachment_id and (camp.build_summary or {}).get("tests")


def test_preferred_account_prefers_verified_resend_then_smtp():
    """حساب إرسال الحملات: Resend موثّق أولًا (نطاق إرسال موثّق يسمح بالتسويق)، ثم SMTP،
    و Resend غير الموثّق (التجريبي) لا يُفضَّل على SMTP."""
    from mandoob.models import MailAccount
    from mandoob.timeutil import now_utc
    with session_scope() as s:
        made = []
        resend = MailAccount(provider="resend", sender_address="onboarding@resend.dev",
                             sender_name="سيارة آب", active=True)  # غير موثّق بعد
        smtp = MailAccount(provider="smtp", sender_address="dheya@mandoob.live",
                           sender_name="سيارة آب", active=True)
        s.add_all([resend, smtp]); made += [resend, smtp]
        s.flush()
        try:
            # Resend غير موثّق → يُختار SMTP
            acct = CM.preferred_account(s)
            assert acct is not None and acct.provider == "smtp", f"اختير {acct and acct.provider}"
            # عند توثيق Resend → يُفضَّل على SMTP (التسويق على النطاق الموثّق)
            resend.verified_at = now_utc()
            s.flush()
            assert CM.preferred_account(s).provider == "resend"
            # عند غياب SMTP و Resend موثّق يبقى الاختيار Resend
            smtp.active = False
            s.flush()
            assert CM.preferred_account(s).provider == "resend"
        finally:
            for a in made:
                s.delete(a)


def test_inline_image_url_has_cache_buster():
    """رابط الصورة المضمّنة يحمل نسخة (?v=sha) تتغيّر مع محتوى الصورة لكسر تخزين عملاء البريد."""
    from mandoob.models import MailAccount, Attachment
    att = Attachment(title="b", filename="b.jpg", data=b"x", size_bytes=1,
                     sha256="abcdef0123456789", mime_type="image/jpeg")
    camp = MarketingCampaign(name="بانر", subject="عرض", body="", image_mode="inline",
                             image_attachment_id=3)
    camp.image = att
    send = MarketingSend(campaign_id=1, company_id=7, company_name="ش", email="x@e.com")
    acct = MailAccount(provider="smtp", sender_address="d@mandoob.live", sender_name="سيارة آب")
    _subj, _text, html = CM.render_message(camp, send, acct)
    assert "/campaign-image/3?v=abcdef012345" in html


def test_web_flow_create_edit_preview():
    """تدفّق الويب الكامل: إنشاء حملة من المحدّدين، تعديلها، ثم عرض صفحتها ومعاينتها."""
    with session_scope() as s:
        ids = [str(_by(s, "مؤهل-١").id), str(_by(s, "مؤهل-٢").id)]
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        r = c.post("/marketing/campaign/new", data={"name": f"{TAG}-ويب", "pick": ids}, follow_redirects=False)
        assert r.status_code == 303
        loc = r.headers["location"]            # /marketing/campaign/{id}
        cid = int(loc.rsplit("/", 1)[1])
        assert c.post(f"/marketing/campaign/{cid}/edit",
                      data={"name": f"{TAG}-ويب", "subject": "مرحبا", "body": "نص {الشركة}",
                            "image_mode": "none"}, follow_redirects=False).status_code == 303
        assert c.get(loc).status_code == 200
        pv = c.get(f"/marketing/campaign/{cid}/preview")
        assert pv.status_code == 200 and "إلغاء" in pv.text and "نص" in pv.text
        assert c.get("/marketing").status_code == 200


def test_sent_log_lists_only_sent_with_filters():
    """سجلّ «من أرسلنا لهم» يسرد المُرسَل/المُسلَّم فقط، ويبحث بالاسم/البريد ويفلتر بالحملة."""
    with session_scope() as s:
        camp = MarketingCampaign(name=f"{TAG}-سجل", status="sending", subject="x", body="y",
                                 created_by_name="t")
        s.add(camp); s.flush()
        from mandoob.timeutil import now_utc
        s.add_all([
            MarketingSend(campaign_id=camp.id, company_id=1, company_name=f"{TAG}-شركة ألفا",
                          email="alpha@cmptest.example", status="sent", sent_at=now_utc()),
            MarketingSend(campaign_id=camp.id, company_id=2, company_name=f"{TAG}-شركة بيتا",
                          email="beta@cmptest.example", status="delivered", sent_at=now_utc()),
            MarketingSend(campaign_id=camp.id, company_id=3, company_name=f"{TAG}-شركة غاما",
                          email="gamma@cmptest.example", status="queued"),
            MarketingSend(campaign_id=camp.id, company_id=4, company_name=f"{TAG}-شركة دلتا",
                          email="delta@cmptest.example", status="failed"),
        ])
        s.flush()
        cid = camp.id
        rows, total = CM.sent_log(s, campaign_id=cid)
        emails = {r["email"] for r in rows}
        assert total == 2 and emails == {"alpha@cmptest.example", "beta@cmptest.example"}
        # بحث بالبريد
        rows_q, total_q = CM.sent_log(s, campaign_id=cid, q="beta@")
        assert total_q == 1 and rows_q[0]["company"] == f"{TAG}-شركة بيتا"
        # بحث بالاسم
        rows_n, total_n = CM.sent_log(s, campaign_id=cid, q="ألفا")
        assert total_n == 1 and rows_n[0]["email"] == "alpha@cmptest.example"
        # تصدير كامل
        assert len(CM.sent_log_all(s, campaign_id=cid)) == 2


def test_sent_log_page_and_xlsx_render():
    """صفحة «من أرسلنا لهم» وتصديرها Excel تعملان عبر الويب للمستخدم المخوّل."""
    with session_scope() as s:
        camp = MarketingCampaign(name=f"{TAG}-سجل-ويب", status="sending", subject="x", body="y",
                                 created_by_name="t")
        s.add(camp); s.flush()
        from mandoob.timeutil import now_utc
        s.add(MarketingSend(campaign_id=camp.id, company_id=9, company_name=f"{TAG}-شركة ويب",
                            email="web@cmptest.example", status="sent", sent_at=now_utc()))
        s.flush()
    with TestClient(app) as c:
        assert c.get("/marketing/sent", follow_redirects=False).status_code in (302, 303, 307)
        otp_login(c, ADMIN, "admin")
        page = c.get("/marketing/sent")
        assert page.status_code == 200 and "web@cmptest.example" in page.text and "من أرسلنا لهم" in page.text
        xl = c.get("/marketing/sent.xlsx")
        assert xl.status_code == 200
        assert xl.headers["content-type"].startswith("application/vnd.openxmlformats")
        assert xl.content[:2] == b"PK"
