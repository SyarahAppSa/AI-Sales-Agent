"""العقود وعروض الأسعار: القوالب (عربي/إنجليزي)، بيانات الطرف الأول الثابتة، تسلسل الأرقام،
حساب الإجماليات، تجميد النسخة عند الإصدار، ومفاتيح الصلاحيات. التحقق من الصلاحيات في الخادم (web/app.py)."""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import func, select

VAT_RATE = 0.15

# الطرف الأول (سيارة آب) — ثابت من القالب. (ملاحظة: رقم السجل في المتن يختلف عن التذييل؛ القيمة المعتمدة قابلة للضبط)
FIRST_PARTY = {
    "name_ar": "شركة ميسان لتقنية المعلومات (سيارة آب)",
    "name_en": "Maysan Information Technology Company (Syarah.app)",
    "cr": "1010904777",          # المتن
    "cr_footer": "7036677990",   # التذييل (اختلاف نعرضه على المالك)
    "vat": "312456933500003",
    "unified": "8003030305",
    "address_ar": "الرياض، العليا، طريق الملك فهد",
    "address_footer_ar": "الرياض، حي العليا، خلف برج المملكة، شارع ٩٢",
    "email": "info@syarahapp.sa",
    "rep_ar": "الرئيس التنفيذي / ضياء المقبلي",
    "rep_en": "CEO Dheya Al Muqbali",
    "rep_email": "dheya.alnoman@syarahapp.sa",
    "rep_contact": "0510105010",
    "phone": "8003030305",
    "site": "syarahapp.sa",
}

# اختلافات القالب التي يحسمها المالك قبل الاعتماد
TEMPLATE_DISCREPANCIES = [
    {"key": "cr", "field": "رقم السجل التجاري للطرف الأول",
     "a": ("متن العقد", FIRST_PARTY["cr"]), "b": ("تذييل الصفحة", FIRST_PARTY["cr_footer"])},
    {"key": "annex_quote", "field": "ترقيم ملحق «عرض السعر»",
     "a": ("العنوان الإنجليزي", "Annex No. (3) — Quotation"), "b": ("العنوان العربي", "الملحق رقم (4) — عرض السعر")},
]

# بنود العقد (كل بند مستقل لتطبيق صلاحيات التعديل/الإضافة/الحذف). {ar:[], en:[]} لكل بند عنوانه ونصّه.
CONTRACT_CLAUSES = [
    {"title_ar": "البند الأول: التعريفات", "title_en": "Article One: Definitions", "ar": [
        "المعلومات السرية: أي معلومات يقدمها «الطرف المفصح» إلى «الطرف المتلقي» تتعلق بـ «الخدمات»، سواء مُيّزت على أنها سرية أم لا، وقبل أو بعد تاريخ السريان، وبأي شكل، وتكون مرتبطة بأي من الطرفين أو الشركات التابعة لهما أو من يمثلهما.",
        "الطرف المتلقي: الطرف المتلقي للمعلومات السرية.",
        "الطرف المفصح: الطرف المفصح عن المعلومات السرية.",
        "الخدمات: جميع الخدمات التقنية التي يقدمها الطرف الأول للطرف الثاني لتسهيل عمليات دفع رسوم محطات الوقود للسيارات عبر منصة أو تطبيق سيارة آب، كما هو مفصل في الملحق رقم (1).",
        "العملية أو العمليات: كل إجراء يهدف إلى تسهيل دفع الرسوم بالاستفادة من خدمات الطرف الأول.",
        "المنتجات: جميع المنتجات التي يقدمها الطرف الأول ضمن الخدمات، والمحددة حصرًا في الملحق رقم (3).",
        "الشريحة الذكية: شريحة مخصصة لكل سيارة، مزودة بتقنية NFC.",
    ], "en": [
        "Confidential Information: any information provided by the Disclosing Party to the Receiving Party relating to the Services, whether marked confidential or not, before or after the Effective Date, in any form, relating to either Party, their affiliates or representatives.",
        "Receiving Party: The Party receiving the Confidential Information.",
        "Disclosing Party: The Party disclosing the Confidential Information.",
        "Services: All technical services provided by the First Party to the Second Party to facilitate paying fuel station fees for cars, through the “Syarah App” platform or application, as detailed in Annex No. (1).",
        "Transaction(s): Every procedure aimed at facilitating the payment of fees by leveraging the First Party's services.",
        "Products: All products the First Party provides as part of the Services, specified exclusively in Annex No. (3).",
        "Smart Chip: A chip designated for each car, equipped with NFC technology.",
    ]},
    {"title_ar": "البند الثاني: العقد", "title_en": "Article Two: Contract", "ar": [
        "اتفق الطرفان على أن يلتزم الطرف الأول بتقديم خدمة تلبية احتياجات الطرف الثاني من المنتجات عبر تطبيق سيارة آب والتحويل البنكي، كما هو مفصل في الملحق رقم (1) «وصف الخدمات»، نظير مقابل يستحقه كما في البند الثالث والملحق رقم (2) «مستحقات الطرف الأول».",
    ], "en": [
        "The First Party shall provide the service of meeting the Second Party's needs for products through the Syarah App and bank transfer, as detailed in Annex No. (1) “Description of Services”, for consideration as set out in Article Three and detailed in Annex No. (2) “The First Party's Dues”.",
    ]},
    {"title_ar": "البند الثالث: قيمة العقد", "title_en": "Article Three: Value of the Contract", "ar": [
        "مدة العقد سنة، بقيمة اشتراك مدفوعة حسب الباقة المختارة من باقات الطرف الأول، وفق جدول «قيمة العقد» أدناه.",
        "يتحمل الطرف الثاني تكلفة الوقود مع إبلاغ الطرف الأول بذلك.",
        "عند تفعيل كامل العدد المتفق عليه تُحتسب القيمة حسب سعر المركبة المبيّن في جدول قيمة العقد، شاملة ضريبة القيمة المضافة.",
        "وفي حال تفعيل عدد أقل، يُطبق رسم اشتراك قدره (25) ريالًا لكل مركبة غير شامل الضريبة.",
        "تُسدد رسوم الاشتراك مقدمًا قبل التفعيل، وتبدأ المدة من تاريخ التفعيل، وتُحتسب رسوم المركبات المضافة لاحقًا بالتناسب، ولا يحق للطرف الثاني استرداد رسوم المركبات المستبعدة.",
    ], "en": [
        "The contract term is one year, with a subscription fee payable according to the selected package, as per the “Contract Value” table below.",
        "The Second Party shall bear the cost of fuel and notify the First Party accordingly.",
        "Upon activating the full agreed number, the value is calculated at the per-vehicle price shown in the Contract Value table, including VAT.",
        "If fewer vehicles are activated, a subscription fee of (25) SAR per vehicle, excluding VAT, will apply.",
        "Subscription fees are paid in advance before activation; the term starts from the activation date; fees for later-added vehicles are prorated; no refund for removed vehicles.",
    ]},
    {"title_ar": "البند الرابع: الحقوق والالتزامات", "title_en": "Article Four: Rights and Obligations", "ar": [
        "أولًا — الطرف الأول: تقديم الخدمات في الملحق (1) بدقة عالية؛ توفير شرائح NFC خلال (5) أيام من الطلب؛ إصدار شريحة لكل سيارة؛ معالجة أي توقف عاجلًا والرد خلال (4) ساعات وإعادة الخدمة خلال (24) ساعة؛ ضمان الأهلية والترخيص؛ لا رسوم خفية؛ شرح الآلية لمدير حساب الطرف الثاني؛ إصدار فواتير ضريبية إلكترونية باسم الطرف الثاني ورقمه الضريبي. وإذا تجاوز التوقف (72) ساعة يحق للطرف الثاني الفسخ واسترداد الرصيد بعد التسوية.",
        "ثانيًا — الطرف الثاني: تقديم طلب بعدد الشرائح وصحة بياناتها؛ إيداع مبلغ شهري أو حسب الاستهلاك في حساب الطرف الأول؛ تقديم أصل الإيداع مع طلب الشحن؛ استلام الشرائح خلال (5) أيام؛ المحافظة على الشرائح (ولكل سيارة شريحتان مجانًا عند التلف)؛ عدم الحصول على منتجات خارج الملحق (3)؛ ويُعد الرصيد المودع حقًا له يُرد غير المستخدم خلال (15) يوم عمل من الطلب أو انتهاء العقد.",
        "ثالثًا — على الطرفين: يشرح الطرف الثاني طريقة التعبئة لموظفيه؛ ويتحمل كل طرف ضرائبه؛ ويتبادلان المعلومات اللازمة وفق البند السادس.",
    ], "en": [
        "First — The First Party: provide the Services in Annex (1) with high accuracy; supply NFC chips within (5) days of request; issue a chip per vehicle; urgently handle any outage, respond within (4) hours and restore within (24) hours; warrant capacity and licensing; no hidden fees; explain the mechanism to the Second Party's account manager; issue e-tax invoices in the Second Party's name and tax number. If an outage exceeds (72) hours, the Second Party may terminate and recover the balance after settlement.",
        "Second — The Second Party: submit a request with the number of chips and confirm its data; deposit a monthly or consumption-based amount to the First Party's account; submit the deposit proof with the charge request; receive chips within (5) days; safeguard the chips (two free chips per vehicle if damaged); obtain no products outside Annex (3); the deposited balance is the Second Party's right, with unused balance refunded within (15) business days of request or contract end.",
        "Third — Both Parties: the Second Party explains refueling to its staff; each Party bears its own taxes; both exchange information needed, subject to Article Six.",
    ]},
    {"title_ar": "البند الخامس: المدة والإنهاء والتعويض", "title_en": "Article Five: Duration, Termination and Compensation", "ar": [
        "يسري العقد من تاريخ بدئه لمدة عام واحد، ويتجدد تلقائيًا ما لم يُشعر أحد الطرفين برغبته في الإنهاء قبل (30) يومًا من الانتهاء.",
        "أي مخالفة تستوجب الإخطار، وعلى الطرف المخالف المعالجة خلال (14) يومًا وإلا كان مسؤولًا وللطرف الآخر حق الإنهاء.",
    ], "en": [
        "This Contract is effective from its commencement for one (1) year, renewing automatically unless a Party gives notice of termination 30 days prior to expiry.",
        "Any violation requires a default notice; the violating Party must remedy within 14 days, otherwise it is liable and the other Party may terminate.",
    ]},
    {"title_ar": "البند السادس: السرية", "title_en": "Article Six: Confidentiality", "ar": [
        "يلتزم الطرفان بالحفاظ على سرية المعلومات المتبادلة وعدم إفشائها أو استخدامها لغير أغراض هذا العقد، وتبقى هذه الالتزامات سارية بعد انتهاء العقد.",
    ], "en": [
        "Both Parties shall keep exchanged information confidential, not disclose or use it for purposes other than this Contract; these obligations survive the Contract's termination.",
    ]},
    {"title_ar": "البند السابع: الإحالة والتعديل", "title_en": "Article Seven: Assignment and Amendment", "ar": [
        "لا يجوز لأي طرف إحالة أو التنازل عن حقوقه والتزاماته لطرف ثالث دون موافقة كتابية مسبقة من الطرف الآخر، وإلا فلا تسري بحقه.",
        "لا يجوز تعديل أي من أحكام العقد إلا باتفاق مكتوب بين الطرفين.",
    ], "en": [
        "Neither Party may assign, waive or delegate its rights and obligations to a third party without the other's prior written consent; otherwise it is ineffective against the other Party.",
        "No amendment to the Contract's provisions is permitted except by written agreement between the Parties.",
    ]},
    {"title_ar": "البند الثامن: استقلالية البنود", "title_en": "Article Eight: Severability", "ar": [
        "إذا أُلغي أي بند، تبقى باقي البنود سارية ونافذة ومؤثرة قانونيًا.",
    ], "en": [
        "If any provision is invalidated, the remaining provisions remain in full force and effect.",
    ]},
    {"title_ar": "البند التاسع: الاتفاق الكامل", "title_en": "Article Nine: Entire Agreement", "ar": [
        "يمثل هذا العقد الاتفاق الكامل بين الطرفين ويلغي كل اتفاق سابق شفهي أو مكتوب، ولا يُعتد بأي مراسلات أو مستندات سابقة على تاريخ السريان.",
    ], "en": [
        "This Contract is the entire agreement and supersedes all prior oral or written agreements; no prior correspondence or documents before the Effective Date are recognized.",
    ]},
    {"title_ar": "البند العاشر: نسخ العقد", "title_en": "Article Ten: Counterparts", "ar": [
        "حُرِّر العقد من نسختين أصليتين، يحتفظ كل طرف بنسخة للعمل بموجبها.",
    ], "en": [
        "This Contract is drawn up in two original copies, each Party retaining one copy to work under.",
    ]},
    {"title_ar": "البند الحادي عشر: القانون واجب التطبيق", "title_en": "Article Eleven: Governing Law", "ar": [
        "عند أي نزاع يكون الاختصاص للمحكمة المختصة في المملكة العربية السعودية وفق الأنظمة واللوائح المعمول بها.",
    ], "en": [
        "For any dispute, the competent court in the Kingdom of Saudi Arabia has jurisdiction, per all applicable Saudi laws and regulations.",
    ]},
]

CONTRACT_ANNEXES = [
    {"no": 1, "title_ar": "وصف الخدمات", "title_en": "Description of Services", "ar": [
        "تسهيل إجراءات الدفع الإلكتروني للخدمات المقدمة في محطات الوقود.",
        "الترويج للمنتجات والخدمات المتاحة في محطات الوقود.",
        "ينظّم برنامج «سيارة آب» المعاملات بين العملاء ومحطات الوقود، ويتم الدفع عبر التحويل البنكي.",
    ], "en": [
        "Facilitating electronic payment procedures for services provided at fuel stations.",
        "Promoting the products and services available at fuel stations.",
        "The “Syarah App” program organizes transactions between customers and fuel stations, with payment via bank transfer.",
    ]},
    {"no": 2, "title_ar": "مستحقات الشركة", "title_en": "The Company's Dues", "ar": [
        "تُقدَّم مقابل اشتراك مدفوع لمدة سنة، بشرط التزام الطرف الثاني بدفع قيمة مسحوبات الوقود.",
        "تشمل مسحوبات الوقود ضريبة القيمة المضافة.",
        "سعر المواد البترولية هو السعر الرسمي في المملكة دون أي تكاليف أخرى.",
    ], "en": [
        "Provided under a paid annual subscription, subject to the Second Party paying for fuel consumed.",
        "Fuel withdrawals include applicable VAT.",
        "Petroleum product prices are the official price in the Kingdom, with no added costs.",
    ]},
    {"no": 3, "title_ar": "المنتجات", "title_en": "Products", "ar": ["الوقود بأنواعه."], "en": ["Fuel of all types."]},
    {"no": 4, "title_ar": "عرض السعر", "title_en": "Quotation", "ar": [
        "يُرفق عرض السعر الصادر للعميل بنسخته الأصلية كملحق لهذا العقد.",
    ], "en": [
        "The quotation issued to the customer is attached in its original form as an annex to this Contract.",
    ]},
]

# مميزات سيارة آب (عرض السعر)
QUOTE_FEATURES = [
    "تغطية شاملة عبر أكبر شبكة محطات وقود في المملكة تضم أكثر من 3500 محطة، مع خطط توسع مستمرة.",
    "دعم فني وتقني متواصل على مدار الساعة.",
    "خدمة عملاء 24/7 لضمان سرعة الاستجابة والرضا التام.",
    "نظام توثيق محكم يمنع أي تلاعب ويضمن أعلى معايير الموثوقية.",
    "سهولة الاستخدام عبر نظام سيارة آب الذكي.",
    "تقارير دقيقة لمتابعة جميع عمليات التعبئة والتحكم بالمصروفات.",
    "بدون أي رسوم إضافية على سعر الوقود.",
]

# أسعار الوحدات المعتمدة في النظام (تُجلب منها البنود) — قابلة للضبط لاحقًا من الإعدادات
PRICEBOOK = [
    {"name": "اشتراك الباقة الفضية — لكل مركبة", "unit_price": 25.0},
    {"name": "اشتراك الباقة الذهبية — لكل مركبة", "unit_price": 20.0},
    {"name": "شرائح NFC", "unit_price": 0.0},
]

PACKAGES = {"silver": {"ar": "الفضية", "en": "Silver", "unit_excl": 20, "below": 25},
            "gold": {"ar": "الذهبية", "en": "Gold", "unit_excl": 18, "below": 22}}

KINDS = {"contract": "عقد", "quote": "عرض سعر"}
STATUS = {"draft": "مسودة", "issued": "صادر"}

# مفاتيح الصلاحيات — مستقلة لكل نوع، تبدأ مغلقة
PERM_ACTIONS = [("view", "مشاهدة"), ("issue", "إصدار"), ("item_delete", "حذف البنود"),
                ("item_add", "إضافة بنود"), ("item_edit", "تعديل البنود"), ("print", "طباعة / تنزيل PDF"),
                ("send", "إرسال بالبريد")]


def perm_key(kind: str, action: str) -> str:
    return f"{'contracts' if kind == 'contract' else 'quotes'}_{action}"


def doc_perms() -> dict:
    """كل مفاتيح صلاحيات العقود وعروض الأسعار مع أسمائها، لعرضها في إدارة الصلاحيات."""
    out = {}
    for kind, klabel in KINDS.items():
        for act, albl in PERM_ACTIONS:
            out[perm_key(kind, act)] = f"{klabel}: {albl}"
    return out


def can_doc(user, kind: str, action: str) -> bool:
    from .permissions import is_admin
    if is_admin(user):
        return True
    return bool((user.perms or {}).get(perm_key(kind, action)))


def next_number(s, kind: str) -> int:
    """تسلسل مستقل لكل نوع. العقود تبدأ من 7450 (آخر رقم بالقالب 7449)، العروض من 1001."""
    from .models import Doc
    base = 7450 if kind == "contract" else 1001
    mx = s.scalar(select(func.max(Doc.number)).where(Doc.kind == kind, Doc.number.isnot(None)))
    return max(base, (mx or 0) + 1)


# الحقول الإجبارية في المستند (ما عدا عدد المركبات والباقة). للعقد يُضاف ممثل إنجليزي وتاريخ السريان.
REQUIRED_PARTY = ["name_ar", "name_en", "cr", "vat", "unified", "address_ar", "phone", "email", "rep_ar"]
REQUIRED_LABELS = {"name_ar": "اسم الشركة (عربي)", "name_en": "اسم الشركة (إنجليزي)", "cr": "السجل التجاري",
                   "vat": "الرقم الضريبي", "unified": "الرقم الموحد", "address_ar": "العنوان", "phone": "رقم التواصل",
                   "email": "البريد الإلكتروني", "rep_ar": "ممثل الشركة في التوقيع", "rep_en": "ممثل الشركة (إنجليزي)",
                   "effective_date": "تاريخ السريان"}


def missing_required(doc) -> list[str]:
    """أسماء الحقول الإجبارية الناقصة قبل الإصدار (عدد المركبات والباقة غير إجباريين)."""
    party = doc.party or {}
    if doc.kind == "quote":
        req = ["name_ar"]  # عرض السعر: اسم الشركة فقط إجباري
    else:
        req = list(REQUIRED_PARTY) + ["rep_en"]
    out = [REQUIRED_LABELS[k] for k in req if not (party.get(k) or "").strip()]
    if doc.kind == "contract" and not ((doc.fields or {}).get("effective_date") or "").strip():
        out.append(REQUIRED_LABELS["effective_date"])
    return out


def company_to_party(c) -> dict:
    """تعبئة بيانات الطرف الثاني من عميل في القائمة؛ الحقول الناقصة تبقى فارغة ليكملها الموظف."""
    from .companies import owned_phones
    from .normalize import format_phone_display
    ph = ""
    try:
        phones = owned_phones(c)
        ph = format_phone_display(phones[0].value) if phones else ""
    except Exception:  # noqa: BLE001
        pass
    em = c.primary("email") if hasattr(c, "primary") else None
    return {"company_id": c.id, "name_ar": c.name or "", "name_en": c.name_en or "",
            "cr": c.cr_number or "", "vat": "", "unified": c.unified_number or "",
            "address_ar": c.city or "", "phone": ph, "email": (em.value if em else ""), "rep_ar": "", "rep_en": ""}


def empty_party() -> dict:
    return {"company_id": None, "name_ar": "", "name_en": "", "cr": "", "vat": "", "unified": "",
            "address_ar": "", "phone": "", "email": "", "rep_ar": "", "rep_en": ""}


def quote_totals(items: list[dict]) -> dict:
    """إجمالي قبل الضريبة + ضريبة 15% + الإجمالي النهائي، من بنود العرض."""
    sub = 0.0
    rows = []
    for it in items:
        qty = float(it.get("qty") or 0)
        up = float(it.get("unit_price") or 0)
        line = round(qty * up, 2)
        rows.append({**it, "qty": qty, "unit_price": up, "line_total": line})
        sub += line
    sub = round(sub, 2)
    vat = round(sub * VAT_RATE, 2)
    return {"items": rows, "subtotal": sub, "vat": vat, "total": round(sub + vat, 2)}


def contract_value(vehicles: int, package: str) -> dict:
    pk = PACKAGES.get(package, PACKAGES["silver"])
    unit = pk["unit_excl"]
    subtotal_excl = vehicles * unit
    vat = round(subtotal_excl * VAT_RATE, 2)
    total = round(subtotal_excl + vat, 2)
    return {"vehicles": vehicles, "package": package, "package_ar": pk["ar"], "package_en": pk["en"],
            "unit_excl": unit, "subtotal_excl": subtotal_excl, "vat": vat, "subtotal": total, "total": total}
