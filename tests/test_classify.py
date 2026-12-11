"""تصنيف النشاط آليًا من البيانات الموجودة (بلا شبكة وبلا تكلفة):

- ``guess_activity`` يخمّن النشاط من الاسم (نقل، نقل مدرسي، مصنع مياه، مقاولات) ويتحفّظ أمام الاسم الغامض.
- ``backfill_missing_activities`` يُحصي دون تغيير في الوضع الجاف (apply=False)، ويكتب ويبقى متكررًا آمنًا عند
  apply=True، ولا يستبدل نشاطًا حقيقيًا قائمًا أبدًا.
"""
from mandoob.classify import backfill_missing_activities, guess_activity
from mandoob.db import init_db, session_scope
from mandoob.models import Activity, Company
from mandoob.normalize import normalize_name

TAG = "CLSFY"
_cids: list[int] = []


def _co(s, name, activity="—", sector_key=None):
    full = f"{TAG}-{name}"
    c = Company(name=full, name_norm=normalize_name(full)[:300], activity=activity, sector_key=sector_key,
                is_test=False)
    s.add(c)
    s.flush()
    _cids.append(c.id)
    return c


def setup_module():
    init_db()


def teardown_module():
    from sqlalchemy import delete

    from mandoob.db import engine
    with engine.begin() as cx:
        cx.exec_driver_sql("PRAGMA foreign_keys=OFF")
        if _cids:
            cx.execute(delete(Activity).where(Activity.company_id.in_(_cids)))
            cx.execute(delete(Company).where(Company.id.in_(_cids)))


def test_guess_activity_from_name():
    ak, label, sector = guess_activity("شركة الرياض للنقليات والشحن")
    assert ak is not None and sector == "transport"

    ak, label, sector = guess_activity("مؤسسة النقل المدرسي")
    assert ak is not None and "school_transport" in ak

    ak, label, sector = guess_activity("مصنع مياه معبأة")
    assert ak is not None and (sector == "industry" or "water_factories" in ak)

    ak, label, sector = guess_activity("شركة المقاولات والإنشاء")
    assert ak is not None and sector in ("construction", "industry")

    assert guess_activity("مؤسسة الأفق") == (None, None, None)


def test_guess_activity_sector_fallback():
    # اسم غامض لكن له قطاع حقيقي ← أول نشاط في القطاع
    ak, label, sector = guess_activity("مؤسسة الأفق", sector_key="transport")
    assert ak is not None and sector == "transport"
    # القطاع الافتراضي لا يُعتدّ به
    assert guess_activity("مؤسسة الأفق", sector_key="vehicle_users") == (None, None, None)


def test_backfill_dry_run_changes_nothing():
    with session_scope() as s:
        _co(s, "شركة النقليات الجافة", activity="—")
    with session_scope() as s:
        res = backfill_missing_activities(s, apply=False)
    assert res["classifiable"] > 0
    assert res["applied"] == 0
    with session_scope() as s:
        c = s.query(Company).filter(Company.name == f"{TAG}-شركة النقليات الجافة").one()
        assert c.activity == "—"  # لم تتغيّر قاعدة البيانات


def test_backfill_apply_is_idempotent_and_preserves_real_activity():
    with session_scope() as s:
        tc = _co(s, "شركة النقليات المطبّقة", activity="—")
        kept = _co(s, "شركة-قائمة", activity="نشاط قائم")
        tc_id, kept_id = tc.id, kept.id

    with session_scope() as s:
        res1 = backfill_missing_activities(s, apply=True)
    assert res1["applied"] >= 1

    with session_scope() as s:
        tc = s.get(Company, tc_id)
        assert tc.activity and tc.activity not in ("", "—")
        assert tc.sector_key == "transport"
        # سُجّلت العملية في سجل المنشأة
        logs = s.query(Activity).filter(Activity.company_id == tc_id).all()
        assert any("بلا تكلفة" in (a.details or "") for a in logs)
        # النشاط القائم لم يتغيّر
        assert s.get(Company, kept_id).activity == "نشاط قائم"

    # التشغيل مرة ثانية لا يطبّق شيئًا (متكرر آمن)
    with session_scope() as s:
        res2 = backfill_missing_activities(s, apply=True)
    assert res2["applied"] == 0
