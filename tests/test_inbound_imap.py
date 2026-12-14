"""قراءة الردود: تحليل رسالة IMAP، وربط ردّ الحملة التسويقية بالشركة بلا رسالة صادرة."""
from email.utils import parseaddr, parsedate_to_datetime

from sqlalchemy import delete, select

from mandoob.db import init_db, session_scope
from mandoob.models import Company, Contact, InboundMessage, Task, Activity, Suppression
from mandoob.normalize import normalize_name
from mandoob.mail.smtp import _to_inbound
from mandoob.mail.base import InboundEmail
from mandoob.inbox import process_inbound
from mandoob.timeutil import now_utc

_cids: list[int] = []
DOM = "imaptest.example"

RAW_REPLY = (
    "From: Ahmad <ahmad@%s>\r\n"
    "To: offers@send.mandoob.live\r\n"
    "Subject: =?UTF-8?B?2LHYrw==?= Re: عرض\r\n"
    "Message-ID: <reply-1@%s>\r\n"
    "In-Reply-To: <camp-9@send.mandoob.live>\r\n"
    "Date: Mon, 14 Dec 2026 10:10:00 +0300\r\n"
    "Content-Type: text/plain; charset=utf-8\r\n"
    "\r\n"
    "نعم مهتم، أرسلوا لي عرض السعر من فضلكم.\r\n"
) % (DOM, DOM)

RAW_AUTO = (
    "From: boss@%s\r\n"
    "Subject: Out of office\r\n"
    "Message-ID: <ooo-1@%s>\r\n"
    "Auto-Submitted: auto-replied\r\n"
    "Date: Mon, 14 Dec 2026 10:11:00 +0300\r\n"
    "Content-Type: text/plain; charset=utf-8\r\n"
    "\r\n"
    "أنا خارج المكتب حتى الأحد.\r\n"
) % (DOM, DOM)


def setup_module():
    init_db()
    with session_scope() as s:
        c = Company(name="إمب-عميل", name_norm=normalize_name("إمب-عميل")[:300], is_test=False, stage="new")
        s.add(c)
        s.flush()
        _cids.append(c.id)
        s.add(Contact(company_id=c.id, kind="email", value=f"ahmad@{DOM}",
                      source_url=f"https://{DOM}", verified=True))


def teardown_module():
    from mandoob.db import engine
    with engine.begin() as cx:
        cx.exec_driver_sql("PRAGMA foreign_keys=OFF")
        if _cids:
            for t in (Task, Activity, InboundMessage, Suppression, Contact, Company):
                col = t.company_id if hasattr(t, "company_id") else None
                if col is not None:
                    cx.execute(delete(t).where(col.in_(_cids)))
            cx.execute(delete(Company).where(Company.id.in_(_cids)))


def _parse(raw: str):
    import email as _email
    msg = _email.message_from_bytes(raw.encode())
    return _to_inbound("42", msg, parseaddr, parsedate_to_datetime)


def test_parse_reply_message():
    item = _parse(RAW_REPLY)
    assert item.from_addr == f"ahmad@{DOM}"
    assert "عرض" in item.subject
    assert "مهتم" in item.text
    assert item.in_reply_to == "<camp-9@send.mandoob.live>"
    assert item.auto_reply is False
    assert item.report_type is None


def test_parse_auto_reply_detected():
    item = _parse(RAW_AUTO)
    assert item.auto_reply is True


def test_marketing_reply_links_company_without_outbound():
    """ردّ على حملة تسويقية (لا OutboundMessage) يُربَط بالشركة ويُنشئ مهمة متابعة."""
    item = _parse(RAW_REPLY)
    with session_scope() as s:
        res = process_inbound(s, item)
        assert res == "replies"
    with session_scope() as s:
        c = s.get(Company, _cids[0])
        assert c.stage in ("interested", "replied")
        inb = s.scalar(select(InboundMessage).where(InboundMessage.company_id == c.id))
        assert inb is not None and inb.message_type == "reply"
        task = s.scalar(select(Task).where(Task.company_id == c.id))
        assert task is not None
        act = s.scalar(select(Activity).where(Activity.company_id == c.id, Activity.kind == "reply"))
        assert act is not None


def test_duplicate_inbound_ignored():
    item = _parse(RAW_REPLY)
    with session_scope() as s:
        assert process_inbound(s, item) == "duplicate"
