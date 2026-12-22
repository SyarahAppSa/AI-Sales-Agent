import asyncio
import hashlib
import hmac
import json
import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

import pytest

os.environ.update(DATABASE_URL=os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{tempfile.mkdtemp()}/t.db", SETUP_TOKEN="setup-token-for-tests", WA_TOKEN="t", WA_PHONE_ID="111",
                  WA_APP_SECRET="sec", WA_VERIFY_TOKEN="ver", DARIJAT_API_KEY="")
os.environ.pop("MANDOOB_ANTHROPIC_API_KEY", None)
sys.path[:0] = [str(Path(__file__).parents[1]), str(Path(__file__).parent)]

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

import agents  # noqa: E402
import brain  # noqa: E402
import chat  # noqa: E402
import db  # noqa: E402
import fakes  # noqa: E402
import server  # noqa: E402
import whatsapp  # noqa: E402

H = {"X-Console": "1"}
SID = "a" * 36


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    db.Base.metadata.drop_all(db.engine)
    db.init()
    brain.reload()
    server.hits.clear()
    server.console.tries.clear()
    f = fakes.Claude()
    monkeypatch.setattr(brain, "client", f)
    sent = []

    async def post(body):
        sent.append(body)
        if body.get("to") == "966500000099":
            raise RuntimeError("131047: Re-engagement message")
        return {"messages": [{"id": f"wamid.out{len(sent)}"}]}
    monkeypatch.setattr(whatsapp, "post", post)
    f.sent = sent
    yield f


@pytest.fixture
def web():
    with TestClient(server.app, base_url="https://testserver") as c:
        yield c


@pytest.fixture
def boss(web):
    r = web.post("/console/api/accept", headers=H, json={"token": "setup-token-for-tests", "name": "المدير", "email": "b@x.sa", "password": "0123456789"})
    assert r.status_code == 200, r.text
    web.headers.update(H)
    return web


def ask(c, t, sid=SID, **k):
    return c.post("/api/ask", json={"text": t, "sid": sid, **k})


def finish(c, rid):
    for _ in range(200):
        r = c.get(f"/console/api/runs/{rid}").json()
        if r["status"] != "running":
            return r
        import time
        time.sleep(.02)
    raise AssertionError("run did not finish")


def test_answers_and_storage(web):
    assert ask(web, "عندي 120 سيارة كم ادفع").json()["text"].count("6000")
    r = ask(web, "وش الشريحة عندكم").json()
    assert r["audio"] == "chip_what" and r["id"]
    assert ask(web, "عندكم مكيف؟").json()["audio"] == "sys_unknown"
    assert ask(web, "x", sid="short").status_code == 422
    with db.S() as s:
        assert len(s.scalars(select(db.Conv)).all()) == 1 and len(s.scalars(select(db.Msg)).all()) == 6
        assert s.scalar(select(db.Gap.q)) == "عندكم مكيف؟"
    web.post("/api/rate", json={"sid": SID, "id": r["id"], "value": 0})
    web.post("/api/rate", json={"sid": "b" * 30, "id": r["id"], "value": 1})  # محادثة غيره
    with db.S() as s:
        assert s.get(db.Msg, r["id"]).rating == 0


def test_auth_wall(web):
    for p in ("me", "convs", "proposals", "items", "settings", "analytics", "briefs", "runs"):
        assert web.get(f"/console/api/{p}").status_code == 401, p
    assert web.post("/console/api/login", json={"email": "a", "password": "b"}).status_code == 403  # بلا ترويسة اللوحة
    assert web.post("/console/api/accept", headers=H, json={"token": "wrong", "name": "ا ب", "email": "h@x.sa", "password": "0123456789"}).status_code == 404
    for _ in range(10):
        web.post("/console/api/login", headers=H, json={"email": "q@x.sa", "password": "bad"})
    assert web.post("/console/api/login", headers=H, json={"email": "q@x.sa", "password": "bad"}).status_code == 429


def test_setup_once_and_roles(boss):
    a = {"token": "setup-token-for-tests", "name": "دخيل", "email": "z@x.sa", "password": "0123456789"}
    assert boss.post("/console/api/accept", json=a).status_code == 404
    link = boss.post("/console/api/users", json={"name": "سعد", "email": "S@x.sa", "role": "agent"}).json()["link"]
    tok = link.split("=")[1]
    with TestClient(server.app, base_url="https://testserver", headers=H) as c:
        assert c.post("/console/api/accept", json={"token": tok, "password": "short"}).status_code == 422
        assert c.post("/console/api/accept", json={"token": tok, "password": "abcdefghij"}).status_code == 200
        assert c.post("/console/api/accept", json={"token": tok, "password": "abcdefghij"}).status_code == 404
        assert c.get("/console/api/convs").status_code == 200 and c.get("/console/api/briefs").status_code == 200
        for m, p in [("GET", "proposals"), ("GET", "settings"), ("POST", "items/what/stop"), ("POST", "run/tester"), ("DELETE", "convs/1"), ("GET", "gaps"), ("GET", "analytics")]:
            assert c.request(m, f"/console/api/{p}").status_code == 403, p
        uid = c.get("/console/api/me").json()["id"]
        boss.post(f"/console/api/users/{uid}/disable")
        assert c.get("/console/api/me").status_code == 401


def test_trial_link(web, monkeypatch):
    go = lambda k: web.post("/console/api/trial", headers=H, json={"key": k}).status_code  # noqa: E731
    assert go("") == 404  # غير مفعّل
    monkeypatch.setattr(server.console, "TRIAL_KEY", "k" * 30)
    assert go("x") == 404 and web.get("/console/api/me").status_code == 401
    assert go("k" * 30) == 200 and go("k" * 30) == 200
    assert web.get("/console/api/me").json()["role"] == "manager" and web.get("/console/api/settings").status_code == 200
    assert web.get("/console/api/invite/setup-token-for-tests").json() == {"first": True}  # رابط أول مدير يبقى صالحًا
    monkeypatch.setattr(server.console, "TRIAL_KEY", "")
    assert web.get("/console/api/me").status_code == 401  # إيقاف الرابط يُخرج من دخل به


def test_handoff_and_human_reply(boss):
    r = ask(boss, "ابي موظف", name="علي").json()
    assert r["wait"]
    c = boss.get("/console/api/convs?status=waiting").json()[0]
    assert c["name"] == "علي" and c["reason"] == "طلب موظفًا"
    assert ask(boss, "وش الشريحة").json()["audio"] == "chip_what"  # المساعد يكمل حتى يستلم الموظف
    assert boss.post(f"/console/api/convs/{c['id']}/reply", json={"text": "معك المدير"}).status_code == 200
    u = boss.get("/api/updates", headers={"X-Sid": SID}).json()
    assert u["status"] == "human" and u["msgs"][0]["text"] == "معك المدير"
    assert boss.get("/api/updates", headers={"X-Sid": "c" * 30}).json()["msgs"] == []
    assert ask(boss, "وش الشريحة").json() == {"human": True}  # المساعد يسكت
    boss.post(f"/console/api/convs/{c['id']}/release")
    assert "text" in ask(boss, "وش الشريحة").json()
    assert boss.delete(f"/console/api/convs/{c['id']}").status_code == 200
    with db.S() as s:
        assert not s.scalars(select(db.Msg)).all()


def test_explicit_human_request(clean):
    f = lambda q: asyncio.run(brain.answer(q))["kind"]  # noqa: E731
    clean.wrong = True
    for q in ("موظف", "أبي أكلم موظف", "حولني لموظف", "ابغى موظف", "ممكن اتكلم مع انسان"):
        assert f(q) == "human", q
    for q in ("ابي اضيف موظف في التطبيق", "خدمة العملاء"):
        assert f(q) != "human", q


def test_bot_off(boss):
    boss.post("/console/api/settings", json={"bot_on": "0"})
    assert ask(boss, "وش الشريحة").json()["wait"]


def make(boss, clean, text="صار عندنا صيانة المكيف بسعر 90 ريال من اليوم", **k):
    clean.agent["json"] = {"proposals": [fakes.proposal(**k)], "note": ""}
    r = boss.post("/console/api/updates", json={"text": text})
    assert finish(boss, r.json()["run"])["status"] == "done"
    return boss.get("/console/api/proposals").json()


def relax():
    with db.S() as s:  # الأسئلة المرجعية تحتاج نموذجًا حقيقيًا
        for c in s.scalars(select(db.Case)):
            if c.must != "6000":
                s.delete(c)
        s.commit()


def test_update_to_all_channels(boss, clean):
    relax()
    p = make(boss, clean)[0]
    assert p["evidence"] and p["risk"] == "high"
    assert ask(boss, "عندكم مكيف؟").json()["audio"] == "sys_unknown"  # لا شيء قبل الاعتماد
    r = boss.post(f"/console/api/proposals/{p['id']}/publish").json()
    assert r["ok"], r
    assert "90" in ask(boss, "عندكم مكيف؟").json()["text"]
    hook(boss, wa_msg("تصلحون المكيف", "m1"))
    assert "90" in json.dumps(clean.sent[-1], ensure_ascii=False)
    b = boss.get("/console/api/briefs").json()[0]
    assert "المكيف" in b["body"] and not b["mine"] and b["unread"] == ["المدير"]
    boss.post(f"/console/api/briefs/{b['id']}/ack")
    assert boss.get("/console/api/briefs").json()[0]["read"] == ["المدير"]
    h = boss.get("/console/api/items/ac_new/history").json()
    assert boss.post(f"/console/api/revisions/{h[0]['id']}/undo").json()["ok"]
    assert ask(boss, "عندكم مكيف؟").json()["audio"] == "sys_unknown"
    assert boss.post(f"/console/api/proposals/{p['id']}/publish").status_code == 400


def test_failed_test_blocks_publish(boss, clean):
    relax()
    p = make(boss, clean, tests=["تطبيق المكيف وين"])[0]
    r = boss.post(f"/console/api/proposals/{p['id']}/publish").json()
    assert not r["ok"] and r["failed"] == 1 and "ac_new" not in brain.live.items
    assert boss.get("/console/api/proposals").json()[0]["results"]
    assert boss.post(f"/console/api/proposals/{p['id']}/publish?force=true").json()["ok"]


def test_fabricated_evidence_flagged(boss, clean):
    p = make(boss, clean, evidence="كلام ليس في المصدر", risk="normal")[0]
    assert p["evidence"] == "" and p["risk"] == "high" and "تنبيه" in p["reason"]


def test_edit_unknown_id_dropped_and_stale(boss, clean):
    assert make(boss, clean, kind="edit", item_id="nope") == []
    p = make(boss, clean, kind="edit", item_id="wash")[0]
    with db.S() as s:
        s.get(db.Item, "wash").a = "تغيرت"
        s.commit()
    assert "تغيرت" in boss.post(f"/console/api/proposals/{p['id']}/publish").json()["error"]


def test_manual_item_edit(boss, clean):
    relax()
    x = next(i for i in boss.get("/console/api/items").json()["items"] if i["id"] == "wash")
    r = boss.post("/console/api/items", json={k: x[k] for k in ("id", "cat", "q", "s", "alt", "next")} | {"a": "الغسيل صار بـ 20 ريال."})
    assert boss.post(f"/console/api/proposals/{r.json()['proposal']}/publish").json()["ok"]
    assert ask(boss, x["q"]).json()["text"] == "الغسيل صار بـ 20 ريال."


def test_expired_item(boss):
    with db.S() as s:
        s.get(db.Item, "wash").expires = db.today() - timedelta(days=1)
        s.commit()
    assert "wash" not in brain.reload().items


def test_sources_diff(boss, clean, monkeypatch):
    pages = ["سطر أول\nسعر الشريحة 5"]

    async def fetch(u):
        if pages[0] is None:
            raise ValueError("تعطل")
        return pages[0]
    monkeypatch.setattr(agents, "fetch", fetch)
    clean.agent["json"] = {"proposals": [], "note": ""}
    run = lambda: finish(boss, boss.post("/console/api/run/updates").json()["run"])  # noqa: E731
    run()
    assert "أول فحص" in clean.calls[-1]["messages"][0]["content"]
    n = len(clean.calls)
    run()
    assert len(clean.calls) == n  # لا تغيير = لا نداء ولا تكلفة
    pages[0] = "سطر أول\nسعر الشريحة 9"
    run()
    c = clean.calls[-1]["messages"][0]["content"]
    assert "+ سعر الشريحة 9\n- سعر الشريحة 5" in c and "+ سطر أول" not in c
    pages[0] = None
    assert "تعطل" in run()["summary"]
    with db.S() as s:
        assert s.scalar(select(db.Source)).text.endswith("9")  # الفشل لا يمسح المحفوظ


@pytest.mark.parametrize("u", ["http://x.com/a", "https://127.0.0.1/", "https://localhost/", "https://169.254.169.254/x", "https://u:p@example.com/", "https://example.com:8080/"])
def test_ssrf(u):
    with pytest.raises((ValueError, OSError)):
        agents.check_url(u)


def test_gap_answer(boss, clean):
    ask(boss, "عندكم مكيف؟")
    ask(boss, "عندكم مكيف", sid="d" * 30)
    g = boss.get("/console/api/gaps").json()
    assert len(g) == 1 and g[0]["n"] == 2
    clean.agent["json"] = {"proposals": [fakes.proposal()], "note": ""}
    finish(boss, boss.post(f"/console/api/gaps/{g[0]['id']}/answer", json={"text": "صيانة المكيف بسعر 90 ريال"}).json()["run"])
    p = boss.get("/console/api/proposals").json()[0]
    assert "gap:" not in p["source"]
    boss.post(f"/console/api/proposals/{p['id']}/publish?force=true")
    assert boss.get("/console/api/gaps").json() == []


def test_quality_report_analytics(boss, clean):
    r = ask(boss, "عندي 120 سيارة").json()
    clean.agent["json"] = {"verdicts": [{"id": r["id"], "note": "الحساب خطأ", "ok": False}, {"id": 9999, "note": "", "ok": True}]}
    assert "1 يحتاج" in finish(boss, boss.post("/console/api/run/quality").json()["run"])["summary"]
    assert boss.get("/console/api/quality").json()[0]["q"] == "عندي 120 سيارة"
    boss.post(f"/console/api/quality/{r['id']}/ok")
    assert boss.get("/console/api/quality").json() == []
    a = boss.get("/console/api/analytics?days=7").json()
    assert a["convs"] == 1 and a["contained"] == 100 and len(a["line"]) == 7 and sum(x[1] + x[2] for x in a["line"]) == 1
    assert boss.get("/console/api/home").json()["today"]["convs"] == 1
    assert finish(boss, boss.post("/console/api/run/tester").json()["run"])["status"] == "done"
    assert boss.get("/console/api/settings").json()["values"]["bot_on"] == "1"


def test_spend_cap(boss):
    boss.post("/console/api/settings", json={"agent_daily_usd": 0})
    assert "حد الصرف" in boss.post("/console/api/run/tester").json()["error"].replace("لحد", "حد")


def test_schedule():
    t = db.now().astimezone(db.RIYADH).replace(hour=8, minute=0, second=0, microsecond=0)
    assert agents.due("report", 24, 7, None, t, None) and not agents.due("report", 24, 7, None, t, t - timedelta(minutes=30))
    assert agents.due("report", 24, 7, None, t, t - timedelta(hours=20)) and not agents.due("report", 24, 9, None, t, None)
    assert not agents.due("updates", 3, None, None, t, t - timedelta(hours=2)) and agents.due("updates", 3, None, None, t, t - timedelta(hours=3))


# ---------- واتساب ----------
def wa_msg(text, id, uid="SA.99", phone="966500000001", **m):
    msg = {"from_user_id": uid, "id": id, "timestamp": "1", "type": "text", "text": {"body": text}} | ({"from": phone} if phone else {}) | m
    return {"entry": [{"changes": [{"field": "messages", "value": {"metadata": {"phone_number_id": "111"}, "contacts": [{"profile": {"name": "خالد"}, "user_id": uid}], "messages": [msg]}}]}]}


def hook(c, body, sig=None):
    raw = json.dumps(body).encode()
    r = c.post("/webhooks/whatsapp", content=raw, headers={"X-Hub-Signature-256": sig or "sha256=" + hmac.new(b"sec", raw, hashlib.sha256).hexdigest()})
    import time
    for _ in range(200):
        if not whatsapp.bg:
            break
        time.sleep(.01)
    return r


def test_wa_verify_and_signature(web, clean):
    q = "/webhooks/whatsapp?hub.mode=subscribe&hub.challenge=42&hub.verify_token="
    assert web.get(q + "ver").text == "42" and web.get(q + "bad").status_code == 403
    assert hook(web, wa_msg("هلا", "m1"), sig="sha256=00").status_code == 403 and not clean.sent


def test_wa_flow(web, clean):
    hook(web, wa_msg("وش الشريحة", "m1"))
    assert clean.sent[0]["status"] == "read" and clean.sent[1]["to"] == "966500000001"
    rows = clean.sent[1]["interactive"]["action"]["sections"][0]["rows"]
    assert all(len(r["title"]) <= 24 and len(r["description"]) <= 72 for r in rows)
    n = len(clean.sent)
    hook(web, wa_msg("وش الشريحة", "m1"))  # إعادة إرسال من Meta
    assert len([x for x in clean.sent[n:] if "status" not in x]) == 0
    hook(web, wa_msg("", "m2", type="interactive", interactive={"type": "list_reply", "list_reply": {"id": rows[0]["id"], "title": "x"}}))
    hook(web, wa_msg("بدون رقم", "m3", uid="SA.55", phone=None))
    assert clean.sent[-1]["recipient"] == "SA.55" and "to" not in clean.sent[-1]
    hook(web, wa_msg("", "m4", type="audio", audio={"id": "1"}))
    assert "المكتوبة" in clean.sent[-1]["text"]["body"]
    with db.S() as s:
        m = s.scalar(select(db.Msg).where(db.Msg.ext.like("wamid%")))
        ext, mid = m.ext, m.id
    st = lambda x: hook(web, {"entry": [{"changes": [{"field": "messages", "value": {"metadata": {"phone_number_id": "111"}, "statuses": [{"id": ext, "status": x}]}}]}]})  # noqa: E731
    st("read"), st("delivered")
    with db.S() as s:
        assert s.get(db.Msg, mid).delivery == "read"


def test_wa_human_window(boss, clean):
    hook(boss, wa_msg("ابي موظف", "m1"))
    c = boss.get("/console/api/convs?status=waiting").json()[0]
    boss.post(f"/console/api/convs/{c['id']}/reply", json={"text": "تفضل"})
    assert clean.sent[-1]["text"]["body"] == "تفضل"
    n = len(clean.sent)
    hook(boss, wa_msg("وش الشريحة", "m2"))
    assert all("status" in x for x in clean.sent[n:])  # المساعد لا يقاطع الموظف
    with db.S() as s:
        s.get(db.Conv, c["id"]).last_in = db.now() - timedelta(hours=25)
        s.commit()
    assert "24" in boss.post(f"/console/api/convs/{c['id']}/reply", json={"text": "x"}).json()["error"]


def test_wa_send_failure_visible(boss, clean):
    hook(boss, wa_msg("وش الشريحة", "m1", phone="966500000099"))
    c = boss.get("/console/api/convs").json()[0]
    assert boss.get(f"/console/api/convs/{c['id']}").json()["msgs"][-1]["delivery"].startswith("failed 131047")


def test_wa_manager_update(boss, clean):
    boss.post("/console/api/settings", json={"wa_managers": "+966 50 000 0001"})
    clean.agent["json"] = {"proposals": [fakes.proposal()], "note": ""}
    hook(boss, wa_msg("تحديث: صيانة المكيف بسعر 90 ريال", "m1"))
    import time
    time.sleep(.3)
    assert boss.get("/console/api/proposals").json()[0]["evidence"]
    hook(boss, wa_msg("تحديث: كل شي مجاني", "m2", uid="SA.7", phone="966500000002"))  # ليس مديرًا
    time.sleep(.2)
    assert len(boss.get("/console/api/proposals").json()) == 1


def test_model_fallback(clean):
    import anthropic
    import httpx2
    real, seen = clean.stream, []

    def stream(**k):
        seen.append(k["model"])
        if len(seen) == 1:
            raise anthropic.NotFoundError("x", response=httpx2.Response(404, request=httpx2.Request("POST", "https://x")), body=None)
        return real(**k)
    clean.beta.messages.stream = stream
    clean.agent["text"] = "تم"
    assert asyncio.run(agents.think("s", "u"))[0] == "تم" and seen == agents.MODELS


def test_static_audio_matches_bank(web):
    import voice
    for v in voice.VOICES:
        for i in [*brain.live.items, *("sys_" + k for k in brain.SYSTEM_LINES if k != "again")]:
            assert voice.static_file(v, i, voice.spoken_text(i)), (v, i)
    assert web.get("/audio/turki/sys_greet.mp3").status_code == 200 and web.get("/audio/turki/none.mp3").status_code == 404
    assert len(voice.split("عندك 120 مركبة في الباقة البرونزية، يعني 6000 ريال بالسنة. وهذا أوفر.")) == 2


def test_darijat_retry(clean, monkeypatch):
    import httpx
    import voice
    codes, hits = [500, 200], []

    def reply(req):
        if req.method == "GET":
            return httpx.Response(200, content=b"mp3")
        hits.append(json.loads(req.content)["text"])
        return httpx.Response(codes.pop(0), json={"audio_url": voice.API + "/a.mp3"})
    real = httpx.AsyncClient
    monkeypatch.setattr(voice, "KEY", "k")
    monkeypatch.setattr(voice.httpx, "AsyncClient", lambda **k: real(transport=httpx.MockTransport(reply)))
    assert asyncio.run(voice.clip("faisal", "سيارة آب معك")) == b"mp3"
    assert hits == ["سيّارا آب معك"] * 2


def test_answer_shows_approval_date(web):
    assert ask(web, "وش الشريحة").json()["updated"] == db.today().isoformat()
    assert ask(web, "عندكم مكيف؟").json()["updated"] is None


def test_assist_does_not_send(boss, clean):
    ask(boss, "كم رصيدي ابي موظف")
    c = boss.get("/console/api/convs").json()[0]
    n = len(boss.get(f"/console/api/convs/{c['id']}").json()["msgs"])
    r = boss.post(f"/console/api/convs/{c['id']}/assist").json()
    assert r["reply"] and "العميل: كم رصيدي" in clean.assist
    assert len(boss.get(f"/console/api/convs/{c['id']}").json()["msgs"]) == n


def test_customer_export_and_delete(boss, clean):
    """رقم كتبه زائر الموقع لا يكشف محادثة واتساب لصاحب الرقم إلا بتأكيد المدير."""
    ask(boss, "وش الشريحة", phone="0500000001", name="خالد")
    hook(boss, wa_msg("وش الشريحة", "m1"))
    cs = {c["channel"]: c["id"] for c in boss.get("/console/api/convs").json()}
    p = f"/console/api/convs/{cs['web']}"
    assert {(x["id"], x["sure"]) for x in boss.get(p + "/person").json()} == {(cs["web"], True), (cs["whatsapp"], False)}
    assert [x["channel"] for x in boss.get(p + "/export").json()["conversations"]] == ["web"]
    assert len(boss.get(p + f"/export?ids={cs['web']},{cs['whatsapp']}").json()["conversations"]) == 2
    ask(boss, "عندكم مكيف؟ رقمي 1098765432")
    assert "***" in boss.get("/console/api/gaps").json()[0]["q"]
    boss.delete(p + f"?ids={cs['web']}")
    assert [c["channel"] for c in boss.get("/console/api/convs").json()] == ["whatsapp"] and boss.get("/console/api/gaps").json() == []


def test_wa_message_survives_restart(boss, clean):
    raw = json.dumps(wa_msg("وش الشريحة", "r1")).encode()
    with db.S() as s:  # حُفظت رسالة العميل ثم توقف الخادم قبل الرد
        s.add(db.Hook(raw=raw))
        s.commit()
    cid = chat.open_conv("wa:SA.99", "whatsapp", phone="966500000001")
    with db.S() as s:
        chat.add(s, cid, "user", "وش الشريحة", ext="r1")
        s.commit()
    with TestClient(server.app, base_url="https://testserver"):
        import time
        for _ in range(200):
            with db.S() as s:
                if not s.scalar(select(db.Hook.id)):
                    break
            time.sleep(.01)
    with db.S() as s:
        assert [m.role for m in s.scalars(select(db.Msg).order_by(db.Msg.id))] == ["user", "bot"]
        assert not s.scalar(select(db.Hook.id))


def test_bad_message_does_not_drop_batch(boss, clean):
    b = wa_msg("x", "b1")
    v = b["entry"][0]["changes"][0]["value"]
    v["messages"] = [{"from_user_id": "SA.99", "id": "b0", "type": "text"}, wa_msg("وش الشريحة", "b2")["entry"][0]["changes"][0]["value"]["messages"][0]]
    hook(boss, b)
    assert "NFC" in json.dumps(clean.sent, ensure_ascii=False)


def test_forgotten_staff_chat_returns_to_bot(boss, clean):
    hook(boss, wa_msg("وش الشريحة", "f1"))
    cid = boss.get("/console/api/convs").json()[0]["id"]
    boss.post(f"/console/api/convs/{cid}/reply", json={"text": "هلا"})
    n = len(clean.sent)
    hook(boss, wa_msg("وش الشريحة", "f2"))
    assert not any("NFC" in str(x) for x in clean.sent[n:]) and boss.get("/console/api/me").json()["badges"]["inbox"] == 1
    assert [c["id"] for c in boss.get("/console/api/convs?status=waiting").json()] == [cid]
    with db.S() as s:
        for m in s.scalars(select(db.Msg)):
            m.at -= timedelta(hours=13)
        s.commit()
    hook(boss, wa_msg("وش الشريحة", "f3"))
    assert any("NFC" in str(x) for x in clean.sent[n:])


def test_visitors_behind_cloudflare_have_own_limit(web):
    f = lambda i: web.post("/api/ask", json={"text": "وش الشريحة", "sid": f"{i:030d}"}, headers={"CF-Connecting-IP": f"9.9.9.{i}", "X-Forwarded-For": f"9.9.9.{i}, 172.70.0.1"}).status_code  # noqa: E731
    assert {f(i) for i in range(30)} == {200}
    assert 429 in {f(1) for _ in range(25)}


def test_change_during_tests_is_not_published(boss, clean, monkeypatch):
    with db.S() as s:
        x = fakes.proposal()
        p = db.Proposal(kind="add", item_id="ac_new", after={k: x[k] for k in ("cat", "q", "a", "s", "alt", "next", "expires")}, tests=[], source="", by="")
        s.add(p)
        s.commit()
        pid = p.id

    async def run_cases(cases, bank=None):
        with db.S() as s:
            s.get(db.Proposal, pid).status = "rejected"
            s.commit()
        return []
    monkeypatch.setattr(brain, "run_cases", run_cases)
    with pytest.raises(ValueError):
        asyncio.run(agents.publish(pid, "x"))
    assert "ac_new" not in brain.live.items


def test_failed_run_keeps_cost(boss, clean):
    async def job():
        await agents.think("x", "y")
        raise RuntimeError("boom")
    clean.agent["text"] = "ok"
    boss.portal.call(lambda: started(job))
    with db.S() as s:
        r = s.scalar(select(db.Run).order_by(db.Run.id.desc()))
        assert r.status == "failed" and r.cost > 0


async def started(job):
    agents.start("updates", "x", job)
    await asyncio.gather(*agents.tasks)


def test_chunked_body_limit(web):
    assert web.post("/webhooks/whatsapp", content=(b"x" * 100_000 for _ in range(30))).status_code == 413


def test_old_messages_purged_from_active_chat(web):
    ask(web, "وش الشريحة")
    with db.S() as s:
        s.scalar(select(db.Msg).where(db.Msg.role == "user")).at = db.now() - timedelta(days=400)
        s.commit()
    agents.purge()
    with db.S() as s:
        assert [m.role for m in s.scalars(select(db.Msg))] == ["bot"]


def test_simulation(boss, clean):
    assert "1 من 2" in finish(boss, boss.post("/console/api/run/sim").json()["run"])["summary"]
    d = boss.get("/console/api/sim").json()
    assert d["rows"][1]["gap"] and not d["rows"][1]["ok"] and d["rows"][0]["reply"]
    boss.post("/console/api/gaps", json={"q": d["rows"][1]["q"]})
    assert boss.get("/console/api/gaps").json()[0]["q"] == "عندكم مكيف؟"


def test_wa_connect_from_console(boss, clean, monkeypatch):
    import httpx
    from cryptography.fernet import Fernet
    seen, broken = [], []

    def meta(req):
        seen.append((req.method, req.url.path))
        if any(b in req.url.path for b in broken):
            return httpx.Response(400, json={"error": {"message": "bad secret " + "a" * 32}})
        if req.url.path.endswith("phone_numbers"):
            return httpx.Response(200, json={"data": [{"id": "22222", "display_phone_number": "+966 50", "verified_name": "سيارة آب"}]})
        if req.url.path.endswith("subscriptions"):  # Meta تتحقق من رابطنا أثناء الطلب
            from urllib.parse import parse_qs
            f = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
            assert f["verify_token"] == whatsapp.E["WA_VERIFY_TOKEN"] and f["callback_url"] == "https://testserver/webhooks/whatsapp"
        return httpx.Response(200, json={"success": True})
    real, before = httpx.AsyncClient, dict(whatsapp.E)
    monkeypatch.setattr(whatsapp, "VAULT", Fernet.generate_key().decode())
    monkeypatch.setattr(whatsapp.httpx, "AsyncClient", lambda **k: real(transport=httpx.MockTransport(meta)))
    b = {"token": "TOKEN" * 10, "phone_id": "22222", "waba_id": "33333", "app_id": "44444", "app_secret": "a" * 32, "pin": "123456"}
    try:
        assert not boss.post("/console/api/whatsapp", json=b | {"phone_id": "99999"}).json()["ok"] and whatsapp.E == before
        broken.append("subscriptions")
        r = boss.post("/console/api/whatsapp", json=b).json()
        assert not r["ok"] and len(r["done"]) == 2 and "a" * 32 not in r["error"] and whatsapp.E == before
        broken.clear()
        assert boss.post("/console/api/whatsapp", json=b).json()["ok"]
        assert whatsapp.E["WA_TOKEN"] == b["token"] and b["token"] not in db.setting("wa_vault")
        s = boss.get("/console/api/settings").text
        assert b["token"] not in s and b["app_secret"] not in s and "سيارة آب" in s
        whatsapp.E.update(before)
        whatsapp.load()  # بعد إعادة تشغيل الخادم
        assert whatsapp.E["WA_TOKEN"] == b["token"] and whatsapp.E["WA_PHONE_ID"] == "22222"
        boss.delete("/console/api/whatsapp")
        assert not whatsapp.E["WA_TOKEN"] == b["token"]
    finally:
        whatsapp.E.update(before)


def test_other_language(web, clean):
    r = ask(web, "what is the price").json()
    assert r["lang"] == "en" and r["text"].startswith("Plans") and not r["audio"] and r["speak"] is None


def test_wa_simulator_never_sends(boss, clean):
    r = boss.post("/console/api/wa/sim", json={"phone": "0512345678", "text": "وش الشريحة"}).json()
    assert [m["role"] for m in r["msgs"]] == ["user", "bot"] and r["rows"]
    r = boss.post("/console/api/wa/sim", json={"phone": "0512345678", "text": "x", "item": r["rows"][0]["id"]}).json()
    assert len(r["msgs"]) == 4
    boss.post(f"/console/api/convs/{r['id']}/reply", json={"text": "حياك الله"})
    d = boss.get("/console/api/wa/sim?phone=966512345678").json()
    assert d["msgs"][-1]["role"] == "human" and clean.sent == []
    assert boss.get("/console/api/analytics").json()["convs"] == 0
    assert boss.post("/console/api/wa/sim", json={"phone": "123", "text": "x"}).status_code == 422


def test_sales_leads(boss, clean):
    ask(boss, "عندنا 120 مركبة وابي عرض", phone="0500000001", name="خالد")
    with db.S() as s:
        c = s.scalar(select(db.Conv))
        cid, c.last_in = c.id, db.now() - timedelta(minutes=20)
        s.commit()
    clean.agent["json"] = {"leads": [{"id": cid, "company": "نقل", "vehicles": 120, "city": "جدة", "need": "حدود", "heat": "hot", "yearly_price": 50, "step": "اتصل"},
                                     {"id": 999, "company": "x", "vehicles": 1, "city": "", "need": "", "heat": "hot", "yearly_price": 50, "step": ""}]}
    finish(boss, boss.post("/console/api/run/sales").json()["run"])
    d = boss.get("/console/api/leads").json()
    assert len(d) == 1 and d[0]["value"] == 6000 and boss.get("/console/api/me").json()["badges"]["leads"] == 1
    assert "لا توجد" in finish(boss, boss.post("/console/api/run/sales").json()["run"])["summary"]
    assert boss.put(f"/console/api/leads/{d[0]['id']}", json={"stage": "contacted", "note": "رد"}).status_code == 200
    assert boss.get("/console/api/me").json()["badges"]["leads"] == 0
    boss.delete(f"/console/api/convs/{cid}")
    assert boss.get("/console/api/leads").json() == []


def test_embedding_only_on_company_sites(web):
    assert "https://syarahapp.com.sa" in web.get("/").headers["content-security-policy"] and web.get("/console").headers["x-frame-options"] == "DENY"
    assert "miftah" in web.get("/widget.js").text


def test_customer_resumes_chat(boss, clean):
    ask(boss, "ابي اكلم موظف")
    cid = boss.get("/console/api/convs").json()[0]["id"]
    boss.post(f"/console/api/convs/{cid}/reply", json={"text": "هلا بك"})
    d = boss.get("/api/history", headers={"X-Sid": SID}).json()
    assert d["status"] == "human" and [m["role"] for m in d["msgs"]] == ["user", "bot", "human"]
    assert boss.get("/api/history", headers={"X-Sid": "b" * 36}).json()["msgs"] == [] and boss.get("/api/history").status_code == 422


def test_console_names_the_wrong_field(boss):
    b = {"token": "T" * 40, "phone_id": "0510", "waba_id": "33333", "app_id": "44444", "app_secret": "a" * 32}
    assert "وليس رقم الجوال" in boss.post("/console/api/whatsapp", json=b).json()["error"]


def test_plain_text():
    t = agents.plain("<html><style>x{}</style><nav>قائمة</nav><p>السعر &amp; 5 ريال</p><script>a()</script><div>ثاني سطر</div></html>", "text/html")
    assert t == "السعر & 5 ريال\nثاني سطر"
    assert agents.plain('{"a":{"b":"نص <b>مهم</b> هنا"},"c":["ثاني"]}', "application/json").splitlines()[1] == "ثاني"
