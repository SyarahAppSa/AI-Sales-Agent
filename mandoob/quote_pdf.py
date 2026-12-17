"""توليد PDF رسمي لعرض السعر — بايثون صِرف (fpdf2) بلا مكتبات نظام، بخط IBM Plex Arabic المضمّن.

يُستعمل عند إرسال العرض بالبريد: يبني ملف PDF من بيانات العرض (الطرف الثاني + البنود + الإجماليات)
بدل الاعتماد على طباعة المتصفح. يدعم العربية (تشكيل + اتجاه صحيح) والأرقام.
"""
from __future__ import annotations

import os

from .docs import FIRST_PARTY, QUOTE_FEATURES, VAT_RATE, quote_totals

_FONT_DIR = os.path.join(os.path.dirname(__file__), "web", "static", "fonts")
BRAND = (16, 101, 136)      # أزرق سيارة آب التقريبي
INK = (33, 37, 41)
MUTED = (110, 110, 120)
LINE = (220, 223, 228)


def _shape(txt: str) -> str:
    """تشكيل عربي + ترتيب ثنائي الاتجاه للعرض الصحيح في PDF."""
    import arabic_reshaper
    from bidi.algorithm import get_display
    return get_display(arabic_reshaper.reshape(str(txt or "")))


def _money(v) -> str:
    try:
        return f"{float(v):,.2f}"
    except (TypeError, ValueError):
        return "0.00"


def quote_pdf_bytes(*, number, party: dict, items: list[dict], totals: dict | None = None,
                    issued_at=None, lang: str = "ar") -> bytes:
    """يبني PDF لعرض السعر ويعيده بايتات. party=بيانات الطرف الثاني، items=[{product,qty,unit_price}]."""
    from fpdf import FPDF
    party = party or {}
    totals = totals or quote_totals(items or [])
    rows = totals.get("items") or []

    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=16)
    pdf.add_page()
    pdf.add_font("plex", "", os.path.join(_FONT_DIR, "ibm-plex-arabic-400.ttf"))
    pdf.add_font("plex", "B", os.path.join(_FONT_DIR, "ibm-plex-arabic-700.ttf"))
    W = pdf.w - pdf.l_margin - pdf.r_margin

    def ar(x):
        return _shape(x)

    # ترويسة
    pdf.set_fill_color(*BRAND)
    pdf.rect(0, 0, pdf.w, 26, style="F")
    pdf.set_xy(pdf.l_margin, 7)
    pdf.set_font("plex", "B", 17)
    pdf.set_text_color(255, 255, 255)
    pdf.cell(W, 7, ar(FIRST_PARTY["name_ar"]), align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_x(pdf.l_margin)
    pdf.set_font("plex", "", 10)
    pdf.cell(W, 5, ar(f"عرض سعر رقم {number or '—'}"), align="R")
    pdf.set_y(34)
    pdf.set_text_color(*INK)

    # معلومات العميل (الطرف الثاني)
    pdf.set_font("plex", "B", 12)
    pdf.cell(W, 8, ar("بيانات العميل"), align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_draw_color(*LINE)
    pdf.set_font("plex", "", 11)

    def kv(label, value):
        if not (value or "").strip():
            return
        pdf.set_x(pdf.l_margin)
        pdf.set_text_color(*MUTED)
        pdf.cell(W * 0.30, 7, ar(label), align="R", new_x="RIGHT", new_y="TOP")
        pdf.set_text_color(*INK)
        pdf.set_x(pdf.l_margin)
        pdf.cell(W * 0.70, 7, ar(value), align="R", new_x="LMARGIN", new_y="NEXT")

    kv("المنشأة", party.get("name_ar") or party.get("name_en") or "")
    kv("السجل التجاري", party.get("cr") or "")
    kv("الرقم الضريبي", party.get("vat") or "")
    kv("العنوان", party.get("address_ar") or "")
    kv("التواصل", party.get("phone") or "")
    kv("البريد", party.get("email") or "")
    pdf.ln(3)

    # جدول البنود (من اليمين: البند، الكمية، سعر الوحدة، الإجمالي)
    pdf.set_font("plex", "B", 11)
    pdf.set_fill_color(*BRAND)
    pdf.set_text_color(255, 255, 255)
    cols = [("البند", 0.46, "R"), ("الكمية", 0.14, "C"), ("سعر الوحدة", 0.20, "C"), ("الإجمالي", 0.20, "C")]
    for title, frac, _al in cols:
        pdf.cell(W * frac, 9, ar(title), border=0, align="C", fill=True)
    pdf.ln(9)
    pdf.set_text_color(*INK)
    pdf.set_font("plex", "", 11)
    fill = False
    for it in rows:
        if fill:
            pdf.set_fill_color(246, 248, 250)
        line = it.get("line_total", (it.get("qty") or 0) * (it.get("unit_price") or 0))
        cells = [(ar(it.get("product") or "—"), 0.46, "R"),
                 (_money(it.get("qty")), 0.14, "C"),
                 (_money(it.get("unit_price")), 0.20, "C"),
                 (_money(line), 0.20, "C")]
        for val, frac, al in cells:
            pdf.cell(W * frac, 8, val, border="B", align=al, fill=fill)
        pdf.ln(8)
        fill = not fill
    pdf.ln(2)

    # الإجماليات
    def tot(label, value, bold=False):
        pdf.set_x(pdf.l_margin + W * 0.46)
        pdf.set_font("plex", "B" if bold else "", 12 if bold else 11)
        pdf.cell(W * 0.34, 8, ar(label), align="R")
        pdf.cell(W * 0.20, 8, _money(value) + "  " + ar("ريال"), align="C", new_x="LMARGIN", new_y="NEXT")

    tot("الإجمالي قبل الضريبة", totals.get("subtotal"))
    tot(f"ضريبة القيمة المضافة ({int(VAT_RATE*100)}%)", totals.get("vat"))
    tot("الإجمالي شامل الضريبة", totals.get("total"), bold=True)
    pdf.ln(4)

    # المميزات
    pdf.set_font("plex", "B", 11)
    pdf.set_x(pdf.l_margin)
    pdf.cell(W, 8, ar("لماذا سيارة آب؟"), align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("plex", "", 10)
    for feat in QUOTE_FEATURES:
        pdf.set_x(pdf.l_margin)
        pdf.multi_cell(W, 6, ar("•  " + feat), align="R")
    pdf.ln(2)

    # تذييل
    pdf.set_draw_color(*LINE)
    pdf.line(pdf.l_margin, pdf.get_y(), pdf.l_margin + W, pdf.get_y())
    pdf.ln(2)
    pdf.set_font("plex", "", 9)
    pdf.set_text_color(*MUTED)
    foot = f"{FIRST_PARTY['address_ar']} · هاتف {FIRST_PARTY['phone']} · {FIRST_PARTY['email']} · الرقم الضريبي {FIRST_PARTY['vat']}"
    pdf.set_x(pdf.l_margin)
    pdf.multi_cell(W, 5, ar(foot), align="R")
    return bytes(pdf.output())
