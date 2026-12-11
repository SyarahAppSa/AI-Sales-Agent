"""تصنيف النشاط آليًا من البيانات الموجودة — بلا أي اتصال بالشبكة وبلا تكلفة.

يبني جدول «كلمة مفتاحية ← نشاط» بتعدين عبارات البحث العربية في ``activities._DIR`` (فيبقى الجدول متزامنًا
مع الدليل) مع كلمات إضافية مختارة (نقل، نقليات، شحن، مقاولات، مصنع، مياه معبأة…). عند التصنيف نختار المطابقة
الأكثر تحديدًا (الكلمة الأطول)، ونفضّل الكلمات المختارة يدويًا عند تساوي الطول؛ وإن لم تُطابق أي كلمة بثقة
نعيد ``(None, None, None)`` — إلا أن يكون للمنشأة ``sector_key`` حقيقي (غير فارغ وغير ``vehicle_users``) فنعتمده
احتياطيًا ونعيد أول نشاط في قطاعه.
"""
from __future__ import annotations

import re

from sqlalchemy import or_
from sqlalchemy.orm import Session

from . import companies
from .activities import ACTIVITIES, SECTORS, _DIR
from .models import Company
from .normalize import normalize_arabic

# القيم التي تُعدّ «نشاطًا فارغًا» بحاجة إلى تصنيف
_EMPTY = ("", "—")

# قطاع افتراضي لا يُعتدّ به في الاحتياط عبر sector_key
_DEFAULT_SECTOR = "vehicle_users"


def _norm(text: str) -> str:
    """توحيد عربي + أحرف صغيرة + استبدال الترقيم بمسافة وضغط المسافات (للمطابقة بالاحتواء)."""
    t = normalize_arabic(text or "").lower()
    t = re.sub(r"[^\w\s]", " ", t)
    t = re.sub(r"\s+", " ", t)
    return t.strip()


# كلمات مفتاحية مختارة: (الكلمة، الهدف) — الهدف مفتاح نشاط (industry.water_factories) أو مفتاح قطاع (transport).
# مفتاح القطاع يُحلّ إلى أول نشاط فيه، فنتعامل مع «نعرف القطاع فقط» بنفس منطق الاحتياط.
_CURATED: list[tuple[str, str]] = [
    # النقل والشحن
    ("نقليات", "transport.freight"),
    ("شحن", "transport.freight"),
    ("نقل", "transport"),                       # عام ← أول نشاط في قطاع النقل (النقليات والشحن)
    ("transport", "transport"),
    ("لوجستية", "logistics"), ("لوجستيه", "logistics"), ("لوجستي", "logistics"), ("لوجستك", "logistics"),
    ("logistics", "logistics"),
    # الشاحنات والنقل الثقيل
    ("شاحنات", "land_freight.trucking"), ("شاحنة", "land_freight.trucking"), ("شاحنه", "land_freight.trucking"),
    ("تريلا", "land_freight.heavy"), ("تريله", "land_freight.heavy"), ("تريلات", "land_freight.heavy"),
    ("مقطورة", "land_freight.heavy"), ("مقطوره", "land_freight.heavy"), ("مقطور", "land_freight.heavy"),
    ("نقل ثقيل", "land_freight.heavy"),
    ("قلابات", "land_freight.tippers"), ("قلاب", "land_freight.tippers"),
    ("سطحات", "land_freight.flatbeds"), ("سطحه", "land_freight.flatbeds"), ("سطحة", "land_freight.flatbeds"),
    ("حاويات", "land_freight.containers"),
    # التوصيل والطرود
    ("طرود", "logistics.express"),
    ("توصيل طرود", "logistics.express"),
    ("توصيل", "transport.parcels"),
    # النقل المبرد
    ("مبرد", "transport.cold_chain"), ("مبرده", "transport.cold_chain"), ("تبريد", "transport.cold_chain"),
    ("مجمد", "transport.cold_chain"), ("مجمده", "transport.cold_chain"),
    ("نقل مبرد", "cold_transport.reefer_operators"),
    # النقل المدرسي والجامعي
    ("نقل مدرسي", "education.school_transport"), ("مدرسي", "education.school_transport"),
    ("نقل مدارس", "education.school_transport"),
    ("نقل طلاب", "school_transport.bus_contractors"), ("نقل طالبات", "school_transport.bus_contractors"),
    # نقل الركاب والموظفين
    ("باص", "passenger_transport.bus_operation"), ("باصات", "passenger_transport.bus_operation"),
    ("حافلات", "passenger_transport.bus_operation"), ("حافله", "passenger_transport.bus_operation"),
    ("حافلة", "passenger_transport.bus_operation"),
    ("نقل موظفين", "passenger_transport.staff"), ("نقل موظفات", "passenger_transport.staff"),
    ("نقل عمال", "passenger_transport.workers"), ("نقل العمال", "passenger_transport.workers"),
    ("نقل ركاب", "passenger_transport.bus_operation"),
    # الصهاريج والمياه
    ("صهاريج", "water.tankers"), ("صهريج", "water.tankers"), ("وايتات", "water.tankers"), ("وايت", "water.tankers"),
    # نقل الأثاث
    ("نقل عفش", "transport.movers"), ("نقل اثاث", "transport.movers"), ("عفش", "transport.movers"),
    # الصناعة والمصانع
    ("مياه معبأة", "industry.water_factories"), ("مصنع مياه", "industry.water_factories"),
    ("مياه صحية", "industry.water_factories"), ("مياه الشرب", "industry.water_factories"),
    ("bottled water", "industry.water_factories"), ("drinking water", "industry.water_factories"),
    ("مصنع", "industry"), ("مصانع", "industry"),
    ("صناعية", "industry"), ("صناعيه", "industry"), ("صناعة", "industry"), ("صناعه", "industry"),
    ("industrial", "industry"), ("factory", "industry"),
    ("اغذية", "industry.food_factories"), ("اغذيه", "industry.food_factories"), ("مواد غذائية", "industry.food_factories"),
    ("خرسانة", "industry.building_material_factories"), ("خرسانه", "industry.building_material_factories"),
    ("بلوك", "industry.building_material_factories"), ("مصنع حديد", "industry.building_material_factories"),
    ("بلاستيك", "industry.plastic_factories"), ("تغليف وكرتون", "industry.plastic_factories"),
    ("ادوية", "industry.pharma_factories"),
    # المقاولات والإنشاء
    ("مقاولات", "construction.contractors"), ("مقاولة", "construction.contractors"), ("مقاوله", "construction.contractors"),
    ("مقاول", "construction.contractors"),
    ("انشاء", "construction.contractors"), ("انشاءات", "construction.contractors"),
    ("للبناء", "construction.contractors"), ("مباني", "construction.contractors"),
    ("تعمير", "construction.contractors"), ("اعمار", "construction.contractors"),
    ("مقاولات طرق", "construction.contractors"),
    ("تطوير عقاري", "construction.developers"),
    ("مكتب هندسي", "construction.engineering_offices"),
]


def _resolve(target: str | None) -> str | None:
    """يحوّل الهدف إلى مفتاح نشاط: نشاط كما هو، أو أول نشاط في القطاع، أو لا شيء."""
    if not target:
        return None
    if target in ACTIVITIES:
        return target
    sec = SECTORS.get(target)
    if sec and sec["activities"]:
        return sec["activities"][0]
    return None


def _build_keywords() -> list[tuple[str, str, int]]:
    """جدول (كلمة مُوحّدة، مفتاح نشاط، الطبقة): 0 = مختارة يدويًا، 1 = مُعدّنة من عبارات الدليل."""
    out: list[tuple[str, str, int]] = []
    seen: set[str] = set()
    # الطبقة ٠: الكلمات المختارة
    for kw, target in _CURATED:
        ak = _resolve(target)
        nkw = _norm(kw)
        if ak and nkw and (nkw, ak) not in seen:
            seen.add((nkw, ak))
            out.append((nkw, ak, 0))
    # الطبقة ١: عبارات البحث في الدليل (كاملةً، فتبقى متزامنة وتبقى المطابقة محافِظة)
    for _k, _label, _isic, _acts in _DIR:
        for _ak, _al, phrases, _v in _acts:
            key = f"{_k}.{_ak}"
            for ph in phrases:
                nph = _norm(ph)
                if nph and (nph, key) not in seen:
                    seen.add((nph, key))
                    out.append((nph, key, 1))
    return out


_KEYWORDS = _build_keywords()


def guess_activity(name: str, sector_key: str | None = None) -> tuple[str | None, str | None, str | None]:
    """يخمّن (مفتاح النشاط، اسم النشاط، مفتاح القطاع) من الاسم، أو (None, None, None) عند عدم الثقة.

    يختار المطابقة الأكثر تحديدًا (أطول كلمة؛ الكلمات المختارة تتقدّم عند تساوي الطول). فإن لم تُطابق كلمة،
    ولدى المنشأة ``sector_key`` حقيقي، أعاد أول نشاط في ذلك القطاع.
    """
    nm = _norm(name)
    best_key: str | None = None
    best_spec = -1
    best_tier = 99
    if nm:
        for kw, ak, tier in _KEYWORDS:
            if kw not in nm:
                continue
            spec = len(kw)
            if spec > best_spec or (spec == best_spec and tier < best_tier):
                best_key, best_spec, best_tier = ak, spec, tier
    if best_key is None and sector_key and sector_key != _DEFAULT_SECTOR:
        best_key = _resolve(sector_key)
    if best_key is None:
        return (None, None, None)
    a = ACTIVITIES[best_key]
    return (best_key, a["label"], a["sector"])


def backfill_missing_activities(s: Session, apply: bool = False, limit: int | None = None) -> dict:
    """يمرّ على المنشآت التي نشاطها فارغ/«—» ويصنّفها من البيانات الموجودة (بلا شبكة وبلا تكلفة).

    apply=False (الافتراضي): لا يغيّر شيئًا، إحصاء فقط. apply=True: يكتب اسم النشاط على كل صف قابل للتصنيف
    ما زال فارغًا، ويضبط ``sector_key`` فقط إن كان فارغًا، ويسجّل العملية في سجل المنشأة — وهو فعل متكرر آمن
    (التشغيل مرتين يطبّق صفرًا في الثانية) ولا يستبدل أبدًا نشاطًا حقيقيًا قائمًا.
    """
    q = s.query(Company).filter(
        or_(Company.activity.is_(None), Company.activity == "", Company.activity == "—")
    ).order_by(Company.id)
    if limit is not None:
        q = q.limit(limit)

    scanned = classifiable = unclassified = applied = 0
    by_activity: dict[str, int] = {}
    for c in q:
        scanned += 1
        ak, label, sk = guess_activity(c.name, c.sector_key)
        if ak is None:
            unclassified += 1
            continue
        classifiable += 1
        by_activity[label] = by_activity.get(label, 0) + 1
        if apply and (c.activity or "") in _EMPTY:
            c.activity = label
            if not c.sector_key:
                c.sector_key = sk
            companies.log_activity(
                s, c.id, "data", "تصنيف آلي للنشاط",
                details="صُنِّف النشاط آليًا من البيانات الموجودة (بلا تكلفة)",
            )
            applied += 1

    return {
        "scanned": scanned,
        "classifiable": classifiable,
        "unclassified": unclassified,
        "by_activity": by_activity,
        "applied": applied,
    }
