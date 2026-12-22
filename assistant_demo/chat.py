"""إدارة المحادثة لكل القنوات: حفظ الرسائل، والتحويل للموظف، وتسجيل الأسئلة التي بلا جواب."""
import asyncio
import re
import time
from collections import OrderedDict, defaultdict, deque
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

import brain
from db import Conv, Gap, Msg, S, now, setting

locks: OrderedDict[int, asyncio.Lock] = OrderedDict()


AI_PER_CONV = 60  # أسئلة لكل محادثة في 24 ساعة تصل للنموذج، ثم مطابقة محلية حتى لا يستهلك شخص حصة الجميع
STAFF_IDLE = timedelta(hours=12)  # بعدها يعود مفتاح للرد إذا نُسيت المحادثة مع موظف
hits: dict[str, deque] = defaultdict(deque)


def allow(key, n):
    t = time.time()
    if len(hits) > 5000:
        hits.clear()
    h = hits[key]
    while h and t - h[0] > 60:
        h.popleft()
    h.append(t)
    return len(h) <= n


def open_conv(key, channel, **who):
    with S() as s:
        c = s.scalar(select(Conv).where(Conv.key == key))
        if not c:
            c = Conv(key=key, channel=channel)
            s.add(c)
        for k, v in who.items():
            if v:
                setattr(c, k, v)
        try:
            s.commit()
        except IntegrityError:
            s.rollback()
            c = s.scalar(select(Conv).where(Conv.key == key))
        return c.id


def add(s, conv_id, role, text, **k):
    m = Msg(conv_id=conv_id, role=role, text=text, **k)
    s.add(m)
    s.get(Conv, conv_id).updated = now()
    s.flush()
    return m


def gap(s, text, conv_id=None):
    text = re.sub(r"(?:[+\d٠-٩][\s-]?){7,}", " *** ", text)  # جوال أو هوية أو حساب
    text = re.sub(r"\S+@\S+", "***", text).strip()
    k = brain.norm(text)
    if len(k) < 4:
        return
    for g in s.scalars(select(Gap).where(Gap.status != "answered").order_by(Gap.id.desc()).limit(500)):
        if k in {brain.norm(x) for x in [g.q, *g.samples]}:
            g.n += 1
            return
    s.add(Gap(q=text[:300], conv_id=conv_id))


async def handle(conv_id, text, ext=None, again=False):
    """يعيد (الرد، رقم رسالته). الرد None إذا كانت الرسالة مكررة أو كان موظف يتولى المحادثة."""
    lock = locks.setdefault(conv_id, asyncio.Lock())
    while len(locks) > 2000:
        locks.popitem(last=False)
    async with lock:
        with S() as s:
            c = s.get(Conv, conv_id)
            hist = [("user" if m.role == "user" else "assistant", m.text[:900]) for m in
                    s.scalars(select(Msg).where(Msg.conv_id == conv_id, Msg.role != "system").order_by(Msg.id.desc()).limit(7)) if not ext or m.ext != ext][:6][::-1]
            if c.status == "human":
                last = s.scalar(select(func.max(Msg.at)).where(Msg.conv_id == conv_id, Msg.role != "user"))
                if last and now() - last > STAFF_IDLE:
                    c.status, c.owner = "bot", ""
                    add(s, conv_id, "system", "عاد مفتاح للرد لأن الموظف لم يكتب منذ 12 ساعة")
            c.last_in = now()
            if c.status == "closed":
                c.status, c.owner = "bot", ""
            try:
                add(s, conv_id, "user", text, ext=ext)
                s.commit()
            except IntegrityError:
                s.rollback()
                x = s.scalar(select(Msg.id).where(Msg.ext == ext))
                if not again or s.scalar(select(Msg.id).where(Msg.conv_id == conv_id, Msg.id > x, Msg.role != "user").limit(1)):
                    return None, None
                c = s.get(Conv, conv_id)
            if c.status == "human":
                return None, None
            used = s.scalar(select(func.count()).where(Msg.conv_id == conv_id, Msg.engine == "claude", Msg.at > now() - timedelta(days=1)))
        r = await brain.answer(text, hist, ai=used < AI_PER_CONV) if setting("bot_on") == "1" else {**brain.out(brain.live, "human"), "ms": 0}
        with S() as s:
            c = s.get(Conv, conv_id)
            if c.status == "human":  # تولى موظف المحادثة أثناء التفكير
                return None, None
            m = add(s, conv_id, "bot", r["text"], kind=r["kind"], item_id=r["id"], engine=r["engine"], ms=r["ms"], cost=r["cost"])
            if r["kind"] == "human":
                c.status, c.handoff, c.reason = "waiting", True, r["reason"] or "طلب موظفًا"
            elif r["kind"] == "unknown" and r["on_topic"]:
                gap(s, text, conv_id)
            s.commit()
            return r, m.id
