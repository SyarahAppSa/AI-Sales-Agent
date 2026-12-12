"""أقسام بوابة الإدارة وصلاحية رؤيتها لكل «مدير قسم».

المالك (admin) يرى كل شيء دائمًا. مدير القسم (manager) لا يرى أي قسم إلا إذا منحه المالك
صلاحيته صراحةً — يبدأ مغلقًا تمامًا. المندوبون (rep) يستخدمون بوابة الموظفين (مسارات /portal)
ولا تنطبق عليهم هذه الأقسام (لهم نظام صلاحياتهم في permissions.py).

الفرض يتم على الخادم مركزيًا (وسيط في app.py) اعتمادًا على بادئة المسار، إضافةً إلى إخفاء
عناصر القائمة في القالب — فلا تكفي القائمة وحدها."""
from __future__ import annotations

# مفاتيح صلاحيات الأقسام (تُحفظ في user.perms) ووصفها كما يظهر للمالك في شاشة الصلاحيات.
# marketing_center / security_center / emergency مفاتيح قائمة مسبقًا ونعيد استخدامها كما هي.
SECTION_PERMS = {
    "sec_crm": "عملاء CRM",
    "sec_signals": "اكتشاف من خرائط جوجل",
    "sec_prospecting": "البحث عن العملاء",
    "sec_customers": "العملاء والشركات",
    "sec_sales": "المبيعات والمتابعة",
    "sec_docs": "العقود وعروض الأسعار",
    "sec_reports": "التقارير",
    "sec_social": "مواقع التواصل الاجتماعي",
    "sec_ai_costs": "تكلفة الذكاء الاصطناعي",
    "marketing_center": "مركز التسويق الذكي",
    "emergency": "لوحة الطوارئ",
    "security_center": "مركز الرقابة والأمن الرقمي",
    "sec_admin": "الإدارة والإعدادات (الموظفون والصلاحيات وربط البريد)",
}

# المفاتيح التي يُظهرها هذا النظام في شاشة تخصيص «مدير القسم» (بالترتيب).
# الأمن والطوارئ لهما قسمهما الحساس في الشاشة أصلًا، فلا نكرّرهما هنا.
MANAGER_SECTION_KEYS = [
    "sec_crm", "sec_signals", "sec_prospecting", "sec_customers", "sec_sales",
    "sec_docs", "sec_reports", "sec_social", "sec_ai_costs", "sec_admin",
]

# ربط بادئة المسار بمفتاح القسم المطلوب لرؤيته. أول تطابق يفوز.
_PREFIX_MAP = [
    ("/marketing", "marketing_center"),
    ("/security", "security_center"),
    ("/emergency", "emergency"),
    ("/ai-costs", "sec_ai_costs"),
    ("/social", "sec_social"),
    ("/crm", "sec_crm"),
    ("/signals", "sec_signals"),
    ("/prospects", "sec_prospecting"),
    ("/prospecting", "sec_prospecting"),
    ("/discover", "sec_prospecting"),
    ("/targets", "sec_prospecting"),
    ("/target-review", "sec_prospecting"),
    ("/auto-search", "sec_prospecting"),
    ("/random-leads", "sec_prospecting"),
    ("/today", "sec_customers"),
    ("/companies", "sec_customers"),
    ("/officials", "sec_customers"),
    ("/admin-lists", "sec_customers"),
    ("/customer-mail", "sec_sales"),
    ("/kit", "sec_sales"),
    ("/followups", "sec_sales"),
    ("/offers-report", "sec_sales"),
    ("/offers", "sec_sales"),
    ("/sandbox", "sec_sales"),
    ("/leads", "sec_sales"),
    ("/contracts", "sec_docs"),
    ("/quotes", "sec_docs"),
    ("/daily-report", "sec_reports"),
    ("/weekly-report", "sec_reports"),
    ("/team-activity", "sec_reports"),
    ("/staff", "sec_admin"),
    ("/team", "sec_admin"),
    ("/settings", "sec_admin"),
    ("/mail", "sec_admin"),
    ("/runs", "sec_admin"),
]


def section_for_path(path: str) -> str | None:
    """مفتاح القسم الذي يحكم هذا المسار، أو None إن كان مسارًا غير محكوم (كاللوحة والتنبيهات)."""
    for prefix, perm in _PREFIX_MAP:
        if path == prefix or path.startswith(prefix + "/"):
            return perm
    return None


def allowed(user, perm: str) -> bool:
    """هل يُسمح لهذا المستخدم برؤية القسم؟ المالك دائمًا؛ المدير بالمنح فقط؛ غيرهم تتكفّل بهم حُرّاس بواباتهم."""
    role = getattr(user, "role", None)
    if role == "admin":
        return True
    if role == "manager":
        return bool((getattr(user, "perms", None) or {}).get(perm))
    return True


def nav_flags(user) -> dict:
    """قاموس {مفتاح: مسموح} لإظهار/إخفاء عناصر القائمة في القالب."""
    return {k: allowed(user, k) for k in SECTION_PERMS}
