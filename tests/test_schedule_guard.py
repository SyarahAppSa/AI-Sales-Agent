"""حارس الجدولة: وقت غير صالح لا يكسر المهام المجدولة ولا يُحفظ."""
from fastapi.testclient import TestClient

from helpers import otp_login
from mandoob import jobs
from mandoob.db import init_db
from mandoob.web.app import app

ADMIN = "admin@sayaraup.test"


def test_due_survives_bad_time():
    init_db()
    # وقت مخزَّن تالف لا يرفع استثناء بل يُرجِع False
    assert jobs._due("6 صباحًا", "k_bad") is False
    assert jobs._due("", "k_empty") is False
    assert jobs._due("25:99", "k_range") is False
    assert jobs._due(None, "k_none") is False  # type: ignore[arg-type]


def test_save_schedule_rejects_invalid_time():
    init_db()
    with TestClient(app) as c:
        otp_login(c, ADMIN, "admin")
        good = c.post("/schedule", data={"discovery_time": "06:30", "daily_report_time": "20:00"},
                      follow_redirects=False)
        assert good.status_code == 303
        assert jobs.get_setting("schedule").get("discovery_time") == "06:30"
        # وقت غير صالح لا يستبدل القيمة الصحيحة
        bad = c.post("/schedule", data={"discovery_time": "6 am", "daily_report_time": "20:00"},
                     follow_redirects=False)
        assert bad.status_code == 303
        assert jobs.get_setting("schedule").get("discovery_time") == "06:30"
