"""docgen.py - build real PDF / Word / Excel / PowerPoint files from a small JSON spec.

The AI never writes binary files. It writes a JSON "spec" inside a [FILE: name.pdf] block,
and this module turns that spec into the real file. Images are optional: any "image" field
is 2-3 English keywords (or a short description: filler words are dropped), turned into a real photo from
LoremFlickr (free, no key) with a fixed ?lock= so the chat preview (which loads the same URL in the browser) and the
downloaded file match.

Slides (.pptx) are built by US first, with photos from LoremFlickr (https://loremflickr.com, free, no key).
"image" on a slide is 2-3 English Flickr keywords like "solar,panels,energy" (a long description also works: the
filler words are dropped). If Presenton is configured it is the FALLBACK, used only when our own build fails or
too few pictures could be downloaded.

Spec shapes (the AI is told these in the system prompt):

  pptx: {"title","subtitle","theme","slides":[{"title","bullets":[..],"image":"keywords","notes",
          "layout":"title|section|content|image|gallery|table","table":{"columns":[..],"rows":[[..]]}}]}
        gallery = 2-4 bullets, each with its own photo ("images":["kw","kw"] optional); "image": false = no picture
  docx / pdf: {"title","subtitle","theme","blocks":[{"h1":".."},{"h2":".."},{"p":".."},
          {"bullets":[..]},{"numbered":[..]},{"table":{"columns":[..],"rows":[[..]]}},
          {"image":"prompt","caption":".."},{"quote":".."},{"pagebreak":true}]}
  xlsx: {"title","theme","sheets":[{"name","columns":[..],"rows":[[..]],
          "chart":{"type":"bar|line|pie","title":"..","x":"col name","y":["col name"]},"image":"prompt"}]}
"""
import io
import json
import os
import re
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, wait

import requests

DOC_EXTS = ("pdf", "docx", "xlsx", "pptx")
MIME = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}

IMG_W, IMG_H = 800, 450
MAX_IMAGES = 8
MAX_SLIDES = 40
MAX_BLOCKS = 400
MAX_ROWS = 5000

THEMES = {
    "ocean":    {"primary": "1F4E79", "accent": "2E9CCA", "light": "EAF4FA", "dark": "0B2545", "text": "1B2A3A"},
    "sunset":   {"primary": "C8553D", "accent": "F28F3B", "light": "FDF0E6", "dark": "3B1F2B", "text": "2B2B2B"},
    "forest":   {"primary": "2D6A4F", "accent": "52B788", "light": "EAF6EF", "dark": "1B4332", "text": "1E2B24"},
    "midnight": {"primary": "5B4BDB", "accent": "8E7DFF", "light": "EFEDFF", "dark": "15112B", "text": "1E1B33"},
    "slate":    {"primary": "334155", "accent": "0EA5E9", "light": "F1F5F9", "dark": "0F172A", "text": "1E293B"},
    "royal":    {"primary": "1E3A8A", "accent": "F5B301", "light": "EEF2FF", "dark": "0B1437", "text": "1B2240"},
    "rose":     {"primary": "BE185D", "accent": "FB7185", "light": "FFF1F5", "dark": "3B0A24", "text": "2D1B24"},
    "emerald":  {"primary": "047857", "accent": "FBBF24", "light": "ECFDF5", "dark": "053B2E", "text": "17302A"},
    "graphite": {"primary": "27272A", "accent": "F97316", "light": "F4F4F5", "dark": "111113", "text": "232326"},
}


def _theme(spec):
    return THEMES.get(str((spec or {}).get("theme") or "").lower(), THEMES["ocean"])


# --------------------------------------------------------------------------------------
# Spec parsing helpers
# --------------------------------------------------------------------------------------

def parse_spec(text):
    """Turn the AI's text into a dict. Tolerates ``` fences and trailing commas."""
    t = (text or "").strip()
    m = re.match(r"^```[\w+-]*\s*\n(.*?)\n?```\s*$", t, re.DOTALL)
    if m:
        t = m.group(1).strip()
    try:
        data = json.loads(t)
    except ValueError:
        data = json.loads(re.sub(r",\s*([}\]])", r"\1", t))
    if not isinstance(data, dict):
        raise ValueError("The file content must be a JSON object.")
    return data


def _s(x):
    return "" if x is None else str(x)


_RTL_RE = re.compile(r"[\u0590-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")


def has_rtl(text):
    return bool(_RTL_RE.search(text or ""))


def _bold_runs(text):
    """'a **b** c' -> [('a ', False), ('b', True), (' c', False)]"""
    out, pos = [], 0
    for m in re.finditer(r"\*\*(.+?)\*\*", text or ""):
        if m.start() > pos:
            out.append((text[pos:m.start()], False))
        out.append((m.group(1), True))
        pos = m.end()
    if pos < len(text or ""):
        out.append((text[pos:], False))
    return out or [("", False)]


def _strip_md(text):
    return re.sub(r"\*\*(.+?)\*\*", r"\1", text or "")


KINDS = ("h1", "h2", "h3", "p", "bullets", "numbered", "table", "image", "quote", "pagebreak")


def _norm_blocks(spec):
    out = []
    for b in (spec.get("blocks") or spec.get("content") or [])[:MAX_BLOCKS]:
        if isinstance(b, str):
            out.append({"k": "p", "v": b, "raw": {}})
            continue
        if not isinstance(b, dict):
            continue
        k = b.get("type") if b.get("type") in KINDS else next((x for x in KINDS if x in b), None)
        if not k:
            continue
        v = b.get(k) if k in b else (b.get("text") or b.get("items") or b.get("prompt"))
        out.append({"k": k, "v": v, "raw": b})
    return out


def _table_of(block):
    t = block["v"] if isinstance(block["v"], dict) else block["raw"]
    cols = [_s(c) for c in (t.get("columns") or [])]
    rows = [[_s(c) for c in (r if isinstance(r, (list, tuple)) else [r])] for r in (t.get("rows") or [])[:MAX_ROWS]]
    return cols, rows


def _items(v):
    if isinstance(v, str):
        return [v]
    return [_s(x) for x in (v or [])]


# --------------------------------------------------------------------------------------
# Images
# --------------------------------------------------------------------------------------

def image_seed(prompt):
    """FNV-1a over UTF-8 bytes. The browser preview uses the identical function."""
    h = 0x811C9DC5
    for b in prompt.encode("utf-8"):
        h ^= b
        h = (h * 0x01000193) & 0xFFFFFFFF
    return h % 1000000


def image_url(prompt):
    """The LoremFlickr URL for a Word/PDF/Excel picture. The browser preview builds the identical URL."""
    p = prompt.strip()[:300]
    return lorem_url(image_keywords(p), image_seed(p) % 90000 + 1, require_all=True, w=IMG_W, h=IMG_H)


def fetch_image(prompt, timeout=30):
    """Word / PDF / Excel picture: JPEG bytes from LoremFlickr, or None. Never raises."""
    p = (prompt or "").strip()[:300]
    if not p:
        return None
    return fetch_lorem(image_keywords(p), image_seed(p) % 90000 + 1)


def collect_image_prompts(spec):
    found = []

    def add(p):
        if isinstance(p, str) and p.strip() and p.strip() not in found:
            found.append(p.strip()[:300])

    for s in (spec.get("slides") or [])[:MAX_SLIDES]:
        if isinstance(s, dict):
            add(s.get("image"))
    for b in _norm_blocks(spec):
        if b["k"] == "image":
            add(b["v"] if isinstance(b["v"], str) else b["raw"].get("prompt"))
    for sh in (spec.get("sheets") or []):
        if isinstance(sh, dict):
            add(sh.get("image"))
    return found[:MAX_IMAGES]


def prefetch_images(prompts, fetcher=fetch_image, budget=80):
    """Download all images in parallel. Anything that is not ready in `budget` seconds is skipped."""
    if not prompts:
        return {}
    ex = ThreadPoolExecutor(max_workers=IMAGE_WORKERS)
    futs = {ex.submit(fetcher, p): p for p in prompts}
    done, _ = wait(list(futs), timeout=budget)
    ex.shutdown(wait=False, cancel_futures=True)
    out = {}
    for f in done:
        try:
            data = f.result()
        except Exception:
            data = None
        if data:
            out[futs[f]] = data
    return out


def _img(images, prompt):
    return images.get((prompt or "").strip()[:300]) if isinstance(prompt, str) else None


def _cover(img_bytes, w_in, h_in, dpi=110):
    """Crop+resize image bytes to exactly fill a w_in x h_in box."""
    from PIL import Image
    im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    tw, th = max(1, int(w_in * dpi)), max(1, int(h_in * dpi))
    scale = max(tw / im.width, th / im.height)
    im = im.resize((max(tw, int(im.width * scale)), max(th, int(im.height * scale))))
    left, top = (im.width - tw) // 2, (im.height - th) // 2
    im = im.crop((left, top, left + tw, top + th))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=85)
    return out.getvalue()


# --------------------------------------------------------------------------------------
# PDF (reportlab)
# --------------------------------------------------------------------------------------

_PDF_FONT = None


def _pdf_rtl_font():
    """Optional: drop an Arabic-script TTF (e.g. NotoNaskhArabic-Regular.ttf) into ./fonts to get
    Urdu/Arabic PDFs. Also needs `arabic-reshaper` and `python-bidi`. Returns font name or None."""
    global _PDF_FONT
    if _PDF_FONT is not None:
        return _PDF_FONT or None
    _PDF_FONT = ""
    try:
        import arabic_reshaper  # noqa: F401
        from bidi.algorithm import get_display  # noqa: F401
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
        for fn in ("NotoNaskhArabic-Regular.ttf", "NotoSansArabic-Regular.ttf", "NotoNastaliqUrdu-Regular.ttf",
                   "Amiri-Regular.ttf"):
            p = os.path.join(base, fn)
            if os.path.exists(p):
                pdfmetrics.registerFont(TTFont("RTLFont", p))
                _PDF_FONT = "RTLFont"
                break
    except Exception as e:
        print("docgen rtl font unavailable:", repr(e))
    return _PDF_FONT or None


def _pdf_markup(text, rtl_font):
    from xml.sax.saxutils import escape
    if rtl_font and has_rtl(text):
        import arabic_reshaper
        from bidi.algorithm import get_display
        return escape(get_display(arabic_reshaper.reshape(_strip_md(text)))), True
    out = ""
    for chunk, bold in _bold_runs(text):
        chunk = escape(chunk)
        out += f"<b>{chunk}</b>" if bold else chunk
    return out, False


def build_pdf(spec, images):
    from PIL import Image as PILImage
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (Image, KeepTogether, ListFlowable, ListItem, PageBreak, Paragraph,
                                    SimpleDocTemplate, Spacer, Table, TableStyle)

    th = _theme(spec)
    primary, accent, light = colors.HexColor("#" + th["primary"]), colors.HexColor("#" + th["accent"]), colors.HexColor("#" + th["light"])
    txt = colors.HexColor("#" + th["text"])
    rtl_font = _pdf_rtl_font()

    def style(name, **kw):
        base = dict(fontName="Helvetica", fontSize=11, leading=16, textColor=txt, spaceAfter=6)
        base.update(kw)
        return ParagraphStyle(name, **base)

    S = {
        "title": style("t", fontName="Helvetica-Bold", fontSize=28, leading=34, textColor=primary, spaceAfter=4),
        "sub": style("s", fontSize=14, leading=18, textColor=colors.HexColor("#64748B"), spaceAfter=14),
        "h1": style("h1", fontName="Helvetica-Bold", fontSize=20, leading=25, textColor=primary, spaceBefore=14, spaceAfter=6),
        "h2": style("h2", fontName="Helvetica-Bold", fontSize=15, leading=20, textColor=primary, spaceBefore=10, spaceAfter=4),
        "h3": style("h3", fontName="Helvetica-Bold", fontSize=12.5, leading=17, spaceBefore=8, spaceAfter=3),
        "p": style("p"),
        "quote": style("q", fontName="Helvetica-Oblique", fontSize=12, leading=18, leftIndent=14, textColor=colors.HexColor("#475569")),
        "cap": style("c", fontName="Helvetica-Oblique", fontSize=9, leading=12, alignment=TA_CENTER, textColor=colors.HexColor("#64748B")),
        "cell": style("cell", fontSize=9.5, leading=13, spaceAfter=0),
        "cellh": style("cellh", fontName="Helvetica-Bold", fontSize=9.5, leading=13, spaceAfter=0, textColor=colors.white),
    }

    def para(text, key):
        markup, is_rtl = _pdf_markup(_s(text), rtl_font)
        st = S[key]
        if is_rtl:
            st = ParagraphStyle(key + "_rtl", parent=st, fontName=rtl_font, alignment=TA_RIGHT)
        return Paragraph(markup, st)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=20 * mm, rightMargin=20 * mm, topMargin=20 * mm,
                            bottomMargin=20 * mm, title=_s(spec.get("title")) or "Document")
    frame_w = A4[0] - 40 * mm
    story = []
    if spec.get("title"):
        story.append(para(spec["title"], "title"))
        story.append(Table([[""]], colWidths=[40 * mm], rowHeights=[2.2 * mm], style=[("BACKGROUND", (0, 0), (-1, -1), accent)], hAlign="LEFT"))
        story.append(Spacer(1, 6))
    if spec.get("subtitle"):
        story.append(para(spec["subtitle"], "sub"))

    for b in _norm_blocks(spec):
        k, v = b["k"], b["v"]
        if k in ("h1", "h2", "h3", "p", "quote"):
            story.append(para(v, k))
        elif k in ("bullets", "numbered"):
            items = [ListItem(para(i, "p"), leftIndent=14) for i in _items(v)]
            if items:
                story.append(ListFlowable(items, bulletType="bullet" if k == "bullets" else "1",
                                          start="•" if k == "bullets" else None, bulletColor=accent, leftIndent=14))
                story.append(Spacer(1, 4))
        elif k == "table":
            cols, rows = _table_of(b)
            n = max(len(cols), max((len(r) for r in rows), default=0))
            if not n:
                continue
            data = []
            if cols:
                data.append([para(c, "cellh") for c in cols + [""] * (n - len(cols))])
            for r in rows:
                data.append([para(c, "cell") for c in r + [""] * (n - len(r))])
            t = Table(data, colWidths=[frame_w / n] * n, repeatRows=1 if cols else 0)
            ts = [("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD5E1")), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                  ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                  ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]
            if cols:
                ts.append(("BACKGROUND", (0, 0), (-1, 0), primary))
            for i in range(1 if cols else 0, len(data)):
                if (i % 2) == 0:
                    ts.append(("BACKGROUND", (0, i), (-1, i), light))
            t.setStyle(TableStyle(ts))
            story += [t, Spacer(1, 10)]
        elif k == "image":
            prompt = v if isinstance(v, str) else b["raw"].get("prompt")
            data = _img(images, prompt)
            if data:
                w_px, h_px = PILImage.open(io.BytesIO(data)).size
                w = min(frame_w, 150 * mm)
                flow = [Image(io.BytesIO(data), width=w, height=w * h_px / w_px)]
                if b["raw"].get("caption"):
                    flow.append(para(b["raw"]["caption"], "cap"))
                story.append(KeepTogether(flow + [Spacer(1, 8)]))
        elif k == "pagebreak":
            story.append(PageBreak())

    if not story:
        story.append(para("(empty document)", "p"))

    def footer(canvas, d):
        canvas.saveState()
        canvas.setFont("Helvetica", 8.5)
        canvas.setFillColor(colors.HexColor("#94A3B8"))
        canvas.drawCentredString(A4[0] / 2, 10 * mm, str(d.page))
        canvas.setStrokeColor(accent)
        canvas.setLineWidth(2)
        canvas.line(20 * mm, A4[1] - 12 * mm, A4[0] - 20 * mm, A4[1] - 12 * mm)
        canvas.restoreState()

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


# --------------------------------------------------------------------------------------
# Word (python-docx)
# --------------------------------------------------------------------------------------

_PPR_AFTER_BIDI = ("w:adjustRightInd", "w:snapToGrid", "w:spacing", "w:ind", "w:contextualSpacing", "w:mirrorIndents",
                   "w:suppressOverlap", "w:jc", "w:textDirection", "w:textAlignment", "w:textboxTightWrap",
                   "w:outlineLvl", "w:divId", "w:cnfStyle", "w:rPr", "w:sectPr", "w:pPrChange")


def _docx_rtl(par):
    from docx.oxml import OxmlElement
    pPr = par._p.get_or_add_pPr()
    pPr.insert_element_before(OxmlElement("w:bidi"), *_PPR_AFTER_BIDI)
    for run in par.runs:
        run._r.get_or_add_rPr().append(OxmlElement("w:rtl"))


def build_docx(spec, images):
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Inches, Pt, RGBColor

    th = _theme(spec)
    primary = RGBColor.from_string(th["primary"])
    doc = Document()
    for sec in doc.sections:
        sec.left_margin = sec.right_margin = Inches(1)
        sec.top_margin = sec.bottom_margin = Inches(0.9)
    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(11)
    for name, size in (("Title", 28), ("Heading 1", 20), ("Heading 2", 15), ("Heading 3", 12.5)):
        st = doc.styles[name]
        st.font.name = "Calibri"
        st.font.size = Pt(size)
        st.font.color.rgb = primary
        st.font.bold = True

    def add_runs(par, text):
        for chunk, bold in _bold_runs(_s(text)):
            r = par.add_run(chunk)
            r.bold = bold or None
        if has_rtl(_s(text)):
            _docx_rtl(par)
        return par

    if spec.get("title"):
        add_runs(doc.add_heading("", 0), spec["title"])
    if spec.get("subtitle"):
        p = add_runs(doc.add_paragraph(), spec["subtitle"])
        for r in p.runs:
            r.font.size = Pt(14)
            r.font.color.rgb = RGBColor(0x64, 0x74, 0x8B)

    for b in _norm_blocks(spec):
        k, v = b["k"], b["v"]
        if k in ("h1", "h2", "h3"):
            add_runs(doc.add_heading("", int(k[1])), v)
        elif k == "p":
            add_runs(doc.add_paragraph(), v)
        elif k == "quote":
            p = add_runs(doc.add_paragraph(), v)
            p.paragraph_format.left_indent = Inches(0.4)
            for r in p.runs:
                r.italic = True
                r.font.color.rgb = RGBColor(0x47, 0x55, 0x69)
        elif k in ("bullets", "numbered"):
            for item in _items(v):
                add_runs(doc.add_paragraph(style="List Bullet" if k == "bullets" else "List Number"), item)
        elif k == "table":
            cols, rows = _table_of(b)
            n = max(len(cols), max((len(r) for r in rows), default=0))
            if not n:
                continue
            tbl = doc.add_table(rows=0, cols=n)
            tbl.style = "Table Grid"
            if cols:
                cells = tbl.add_row().cells
                for i in range(n):
                    cells[i].text = ""
                    run = cells[i].paragraphs[0].add_run(cols[i] if i < len(cols) else "")
                    run.bold = True
                    run.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
                    tcPr = cells[i]._tc.get_or_add_tcPr()
                    shd = OxmlElement("w:shd")
                    shd.set(qn("w:val"), "clear")
                    shd.set(qn("w:color"), "auto")
                    shd.set(qn("w:fill"), th["primary"])
                    tcPr.append(shd)
            for r in rows:
                cells = tbl.add_row().cells
                for i in range(n):
                    cells[i].text = r[i] if i < len(r) else ""
                    if has_rtl(cells[i].text):
                        _docx_rtl(cells[i].paragraphs[0])
            doc.add_paragraph()
        elif k == "image":
            prompt = v if isinstance(v, str) else b["raw"].get("prompt")
            data = _img(images, prompt)
            if data:
                doc.add_picture(io.BytesIO(data), width=Inches(5.8))
                doc.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER
                if b["raw"].get("caption"):
                    cp = doc.add_paragraph()
                    cp.alignment = WD_ALIGN_PARAGRAPH.CENTER
                    run = cp.add_run(_s(b["raw"]["caption"]))
                    run.italic = True
                    run.font.size = Pt(9)
                    run.font.color.rgb = RGBColor(0x64, 0x74, 0x8B)
        elif k == "pagebreak":
            doc.add_page_break()

    doc.core_properties.title = _s(spec.get("title"))
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# --------------------------------------------------------------------------------------
# Excel (openpyxl)
# --------------------------------------------------------------------------------------

def build_xlsx(spec, images):
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, LineChart, PieChart, Reference
    from openpyxl.drawing.image import Image as XLImage
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    th = _theme(spec)
    wb = Workbook()
    wb.remove(wb.active)
    sheets = [s for s in (spec.get("sheets") or []) if isinstance(s, dict)] or [{"name": "Sheet1", "columns": [], "rows": []}]
    used = set()
    thin = Side(style="thin", color="CBD5E1")
    for idx, sh in enumerate(sheets[:10]):
        name = re.sub(r"[\[\]:*?/\\]", " ", _s(sh.get("name")) or f"Sheet{idx + 1}").strip()[:31] or f"Sheet{idx + 1}"
        while name.lower() in used:
            name = (name[:28] + f"_{idx}")[:31]
        used.add(name.lower())
        ws = wb.create_sheet(name)
        cols = [_s(c) for c in (sh.get("columns") or [])]
        rows = [list(r) if isinstance(r, (list, tuple)) else [r] for r in (sh.get("rows") or [])[:MAX_ROWS]]
        n = max(len(cols), max((len(r) for r in rows), default=0))
        if cols:
            ws.append(cols + [""] * (n - len(cols)))
            for c in ws[1]:
                c.font = Font(bold=True, color="FFFFFF")
                c.fill = PatternFill("solid", fgColor=th["primary"])
                c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            ws.freeze_panes = "A2"
        for r in rows:
            ws.append([("" if v is None else v) for v in r] + [""] * (n - len(r)))
        first = 2 if cols else 1
        for ri in range(first, ws.max_row + 1):
            for ci in range(1, n + 1):
                cell = ws.cell(ri, ci)
                cell.border = Border(top=thin, bottom=thin, left=thin, right=thin)
                if (ri - first) % 2 == 1:
                    cell.fill = PatternFill("solid", fgColor=th["light"])
                if isinstance(cell.value, str) and has_rtl(cell.value):
                    cell.alignment = Alignment(horizontal="right", readingOrder=2)
        for ci in range(1, n + 1):
            longest = max([len(_s(ws.cell(r, ci).value)) for r in range(1, min(ws.max_row, 300) + 1)] or [8])
            ws.column_dimensions[get_column_letter(ci)].width = max(10, min(50, longest + 3))
        if cols and rows:
            ws.auto_filter.ref = f"A1:{get_column_letter(n)}{ws.max_row}"

        right = get_column_letter(n + 2)
        data = _img(images, sh.get("image"))
        if data:
            pic = XLImage(io.BytesIO(data))
            pic.width, pic.height = 400, 225
            ws.add_image(pic, f"{right}1")
        ch = sh.get("chart")
        if isinstance(ch, dict) and cols and rows:
            try:
                x_name = _s(ch.get("x")) or cols[0]
                x_idx = cols.index(x_name) + 1 if x_name in cols else 1
                y_names = [c for c in (ch.get("y") or []) if c in cols] or [c for c in cols[1:]]
                kind = _s(ch.get("type")).lower()
                chart = PieChart() if kind == "pie" else LineChart() if kind == "line" else BarChart()
                chart.title = _s(ch.get("title")) or None
                chart.height, chart.width = 8.5, 16
                last = ws.max_row
                for yn in y_names[:1] if kind == "pie" else y_names:
                    yi = cols.index(yn) + 1
                    chart.add_data(Reference(ws, min_col=yi, min_row=1, max_row=last), titles_from_data=True)
                chart.set_categories(Reference(ws, min_col=x_idx, min_row=2, max_row=last))
                ws.add_chart(chart, f"{right}{14 if data else 1}")
            except Exception as e:
                print("docgen chart failed:", repr(e))
    wb.properties.title = _s(spec.get("title"))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# --------------------------------------------------------------------------------------
# PowerPoint (python-pptx) - our own designed slides with LoremFlickr photos.
# This is the FIRST choice for .pptx. Presenton is only used if this fails (see build_document).
# --------------------------------------------------------------------------------------

LOREM_BASE = "https://loremflickr.com"
SLIDE_IMG_W, SLIDE_IMG_H = 1024, 576
MAX_SLIDE_IMAGES = 40       # roughly one picture per slide, 3-4 on gallery slides
IMAGE_WORKERS = 5           # LoremFlickr answers parallel requests fine
IMAGE_BUDGET = 75           # seconds to wait for all pictures; late ones are skipped
MIN_IMAGE_SHARE = 0.6       # below this share of pictures the deck is "weak" and Presenton gets a go

# Words that make poor Flickr tags (style words, filler, generic slide words).
_KW_STOP = frozenset("""
a an the of in on at to for with and or by from into over under near about as is are was were be been being this that
these those it its their your our his her you we they them i me my not no yes more most very much many some any each all
using use used key main new top best good great important introduction intro overview conclusion summary agenda slide
slides title thank thanks questions
flat vector illustration illustrations photo photos photograph photography picture pictures image images pic realistic
cartoon icon icons style styled modern beautiful nice high quality detailed close closeup up view views showing shows
show showcasing showcase concept conceptual abstract background backgrounds minimal minimalist digital art render
rendered stock professional
""".split())

_LAYOUTS = ("title", "section", "content", "image", "gallery", "table")


_EMOJI_BASE = "[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u231a\u231b\u23e9-\u23f3\u23f8-\u23fa\u00a9\u00ae\u203c\u2049\u2122\u2139\u24c2\u25b6\u25c0\u3030\u303d\u3297\u3299]"
_EMOJI_SKIN = "[\U0001F3FB-\U0001F3FF]"
_EMOJI_CLUSTER_RE = re.compile(
    "[\U0001F1E6-\U0001F1FF]{2}|" + _EMOJI_BASE + "[\ufe0f\u20e3]?" + _EMOJI_SKIN + "?(?:\u200d" + _EMOJI_BASE + "\ufe0f?" + _EMOJI_SKIN + "?)*")
_PDF_MAP = {"\u2192": "->", "\u2190": "<-", "\u2194": "<->", "\u2265": ">=", "\u2264": "<=", "\u2248": "~", "\u2260": "!=",
            "\u2212": "-", "\u2713": "", "\u2022": "\u2022"}


def slide_text(t):
    """Slide text with the odd 'special' hyphens replaced (the non-breaking hyphen shows as a black box in many
    fonts and in the preview). Emojis are kept: PowerPoint draws them, and the preview draws them as pictures."""
    t = t.replace("\u00ad", "")
    t = re.sub("[\u2010\u2011\u2012\u2043]", "-", t).replace("\u00a0", " ")
    t = re.sub(r"[ \t]{2,}", " ", t)
    return t.strip()


def _clean_deep(obj, key=""):
    if isinstance(obj, str):
        return obj if key in ("image", "images", "keywords", "theme", "layout") else slide_text(obj)
    if isinstance(obj, list):
        return [_clean_deep(x, key) for x in obj]
    if isinstance(obj, dict):
        return {k: _clean_deep(v, k) for k, v in obj.items()}
    return obj


_EMOJI_DIR = None
_EMOJI_CACHE = {}   # code -> path of a PNG, or None when it could not be downloaded
_EMOJI_URLS = (
    "https://cdn.jsdelivr.net/gh/jdecked/twemoji@15.1.0/assets/72x72/{c}.png",
    "https://raw.githubusercontent.com/jdecked/twemoji/main/assets/72x72/{c}.png",
)


def _emoji_code(cluster):
    cps = [ord(ch) for ch in cluster]
    if 0x200D not in cps:
        cps = [c for c in cps if c != 0xFE0F]
    return "-".join(f"{c:x}" for c in cps)


def _emoji_png(code):
    """Twemoji picture for one emoji (cached on disk). None if it cannot be had: the emoji is then left out."""
    global _EMOJI_DIR
    import os
    import tempfile
    if code in _EMOJI_CACHE:
        return _EMOJI_CACHE[code]
    if _EMOJI_DIR is None:
        _EMOJI_DIR = os.path.join(tempfile.gettempdir(), "ilmcore_emoji")
        os.makedirs(_EMOJI_DIR, exist_ok=True)
    path = os.path.join(_EMOJI_DIR, code + ".png")
    if os.path.exists(path):
        _EMOJI_CACHE[code] = path
        return path
    for tmpl in _EMOJI_URLS:
        try:
            r = requests.get(tmpl.format(c=code), timeout=(4, 8))
            if r.status_code == 200 and r.content[:4] == b"\x89PNG":
                with open(path, "wb") as f:
                    f.write(r.content)
                _EMOJI_CACHE[code] = path
                return path
        except Exception:
            continue
    _EMOJI_CACHE[code] = None
    return None


def _prefetch_emojis(obj):
    """Downloads every emoji used in the deck at once (parallel) before the preview PDF is drawn."""
    found = set()

    def walk(o):
        if isinstance(o, str):
            for m in _EMOJI_CLUSTER_RE.finditer(o):
                found.add(_emoji_code(m.group(0)))
        elif isinstance(o, list):
            for x in o:
                walk(x)
        elif isinstance(o, dict):
            for v in o.values():
                walk(v)
    walk(obj)
    todo = [c for c in found if c not in _EMOJI_CACHE]
    if todo:
        ex = ThreadPoolExecutor(max_workers=6)
        wait([ex.submit(_emoji_png, c) for c in todo], timeout=12)
        ex.shutdown(wait=False, cancel_futures=True)


def _pdf_latin(t):
    """The preview PDF uses a standard Latin font: keep what it can draw. Non-Latin text is left alone."""
    for a, b in _PDF_MAP.items():
        t = t.replace(a, b)
    letters = [ch for ch in t if ch.isalpha()]
    if letters and sum(1 for ch in letters if ord(ch) < 0x250) / len(letters) < 0.6:
        return t
    out = []
    for ch in t:
        try:
            ch.encode("cp1252")
            out.append(ch)
        except UnicodeEncodeError:
            pass
    return "".join(out)


def _ascii_words(text):
    return re.findall(r"[a-z][a-z'-]{2,}", _strip_md(_s(text)).lower())


def image_keywords(raw, *fallbacks, limit=3):
    """Turns what the AI wrote into 1-3 plain English Flickr tags.

    - "solar,panels,energy" or ["solar","panels"]  -> used as given (the AI already picked tags)
    - "flat vector illustration of solar panels on a hill" -> style/filler words dropped -> solar,panels,hill
    - nothing usable (e.g. Urdu text) -> tries the fallbacks (slide title, deck title), then "landscape".
    """
    def clean(w):
        return w.strip("-'")

    def from_description(text):
        out = []
        for w in _ascii_words(text):
            w = clean(w)
            if w and w not in _KW_STOP and w not in out:
                out.append(w)
        return out[:limit]

    if isinstance(raw, (list, tuple)):
        raw = ",".join(_s(x) for x in raw)
    raw = _s(raw).strip()
    if raw:
        if "," in raw and len(raw) <= 70:
            out = []
            for w in _ascii_words(raw.replace(",", " ")):
                w = clean(w)
                if w and w not in out:
                    out.append(w)
            if out:
                return out[:limit]
        out = from_description(raw)
        if out:
            return out
    for fb in fallbacks:
        out = from_description(fb)
        if out:
            return out
    return ["landscape"]


def _lock_for(kws, n, slot):
    # Same deck -> same pictures every time (LoremFlickr's ?lock= pins one photo for a tag set).
    return image_seed(f"{','.join(kws)}|{n}|{slot}") % 90000 + 1


def _split_heading(text):
    """'Fast charging: full in 20 minutes' -> ('Fast charging', 'full in 20 minutes')"""
    t = _strip_md(_s(text)).strip()
    for sep in (": ", " — ", " – ", " - "):
        if sep in t:
            a, b = t.split(sep, 1)
            if 0 < len(a) <= 40 and b.strip():
                return a.strip(), b.strip()
    return "", t


def _deck_theme(spec):
    name = _s((spec or {}).get("theme")).lower()
    if name in THEMES:
        return THEMES[name]
    # No (or unknown) theme: pick one from the title so different decks look different but the same deck is stable.
    names = sorted(THEMES)
    return THEMES[names[image_seed(_s((spec or {}).get("title")) or "deck") % len(names)]]


def plan_deck(spec):
    """Decides layout + pictures for every slide. Deterministic: build and prefetch use the same plan.

    Returns a list of {"sd", "layout", "side", "slots": [{"key","kws","lock"}], "items": [...]}.
    Pictures are added to nearly every slide on purpose (the deck should be easy to understand at a glance);
    the AI can switch a slide's picture off with "image": false.
    """
    spec = _clean_deep(spec)
    deck_title = _s(spec.get("title"))
    slides = [s for s in (spec.get("slides") or []) if isinstance(s, dict)][:MAX_SLIDES]
    if not slides:
        slides = [{"title": deck_title or "Presentation"}]
    deck_kws = [] if image_keywords(None, deck_title) == ["landscape"] else image_keywords(None, deck_title)
    plans, budget, content_n = [], MAX_SLIDE_IMAGES, 0
    for n, sd in enumerate(slides, 1):
        bullets = _items(sd.get("bullets") or sd.get("points") or [])
        layout = _s(sd.get("layout")).lower()
        if layout not in _LAYOUTS:
            layout = ""
        if not layout:
            layout = ("title" if n == 1 and not bullets else "section" if sd.get("section")
                      else "table" if sd.get("table") else "content")
        if layout == "content" and sd.get("table"):
            layout = "table"
        raw_img = sd.get("image") if "image" in sd else sd.get("keywords")
        no_pic = raw_img is False
        title = _s(sd.get("title"))
        kws = image_keywords(None if no_pic else raw_img, title, deck_title)
        items = []
        if layout == "gallery":
            items = bullets[:4]
            if len(items) < 2:
                layout = "content"
        slots, side = [], "right"
        if layout == "content":
            side = "right" if content_n % 2 == 0 else "left"
            content_n += 1
        if not no_pic and layout in ("title", "section", "content", "image"):
            slots = [{"kws": kws, "lock": _lock_for(kws, n, 0)}]
        elif layout == "gallery":
            extra = sd.get("images") if isinstance(sd.get("images"), list) else []
            for i, b in enumerate(items):
                ikw = image_keywords(extra[i] if i < len(extra) else None, _split_heading(b)[0], _split_heading(b)[1])
                if ikw == ["landscape"]:
                    ikw = kws
                slots.append({"kws": ikw, "lock": _lock_for(ikw, n, i)})
        if len(slots) > budget:
            slots = slots[:max(0, budget)]
        budget -= len(slots)
        for sl in slots:
            sl["key"] = f"{','.join(sl['kws'])}|{sl['lock']}"
            sl["more"] = [w for w in deck_kws[:1] if w not in sl["kws"]]  # last-chance tag: the deck's own topic
        plans.append({"sd": sd, "layout": layout, "side": side, "slots": slots, "items": items, "n": n})
    return plans


def lorem_url(kws, lock, require_all=False, w=SLIDE_IMG_W, h=SLIDE_IMG_H):
    tags = urllib.parse.quote(",".join(kws), safe=",")
    return f"{LOREM_BASE}/{w}/{h}/{tags}" + ("/all" if require_all and len(kws) > 1 else "") + f"?lock={lock}"


_FETCH_STATS = {}


def _note(reason):
    with _SEEN_LOCK:
        _FETCH_STATS[reason] = _FETCH_STATS.get(reason, 0) + 1


_DEFAULT_IMG = {"done": False, "hash": None}
_DEFAULT_LOCK = threading.Lock()
_UA = {"User-Agent": "Mozilla/5.0 (compatible; IlmCoreAI-docgen/1.0)"}


def _ahash(im):
    """Tiny 64-bit picture fingerprint (average hash): equal for the same picture even after re-encoding."""
    px = list(im.convert("L").resize((8, 8)).getdata())
    avg = sum(px) / 64.0
    return sum(1 << i for i, p in enumerate(px) if p > avg)


def _default_image_hash():
    """LoremFlickr answers a tag with no photos by sending its stock 'default' picture with HTTP 200 (it is
    not an error). We ask once for a tag that cannot exist, remember that picture, and then treat any
    answer that looks like it as 'no photo for these tags' so we move on to broader tags."""
    with _DEFAULT_LOCK:
        if _DEFAULT_IMG["done"]:
            return _DEFAULT_IMG["hash"]
        try:
            from PIL import Image
            r = requests.get(lorem_url(["zzqxv9nomatchtagzz"], 1), timeout=(6, 25), headers=_UA)
            if r.status_code == 200 and len(r.content) > 3000:
                _DEFAULT_IMG["hash"] = _ahash(Image.open(io.BytesIO(r.content)))
                _DEFAULT_IMG["done"] = True
        except Exception as e:
            print("docgen default-image probe failed:", repr(e)[:100])
        return _DEFAULT_IMG["hash"]


def fetch_lorem(kws, lock, seen=None, more=None, timeout=(6, 25)):
    """One LoremFlickr photo as JPEG bytes, or None. Never raises.
    Tries the tags together first, then fewer tags, then `more` (the deck topic), so a rare tag still gives a
    related picture. A timeout / server error is retried once before moving on."""
    import hashlib
    import time
    try:
        from PIL import Image
    except Exception:
        return None
    attempts = []
    if len(kws) > 1:
        attempts.append((kws, True))
        attempts.append((kws[:2], False))
    attempts.append((kws[:1], False))
    if more:
        attempts.append((list(more)[:1], False))
    headers = _UA
    for tags, need_all in attempts:
        for dup in range(2):  # a repeated photo gets another lock
            data = None
            for retry in range(2):
                try:
                    r = requests.get(lorem_url(tags, lock + dup * 977, need_all), timeout=timeout, headers=headers)
                except Exception as e:
                    print("docgen loremflickr failed:", repr(e)[:100])
                    _note("network_error:" + type(e).__name__)
                    time.sleep(1.0)
                    continue
                if r.status_code >= 500 or r.status_code == 429:
                    _note(f"http_{r.status_code}")
                    time.sleep(1.5)
                    continue
                data = r
                break
            if data is None or data.status_code != 200 or len(data.content) < 3000:
                if data is not None:
                    _note(f"http_{data.status_code}" if data.status_code != 200 else "tiny_response")
                break
            try:
                if "image" not in (data.headers.get("content-type") or "image"):
                    break
                im = Image.open(io.BytesIO(data.content))
                im.load()
                if im.width < 300 or im.height < 150:
                    break
                dh = _default_image_hash()
                if dh is not None and bin(_ahash(im) ^ dh).count("1") <= 5:
                    _note("default_picture")
                    break  # LoremFlickr's stock "nothing found" picture: try broader tags instead
                im = im.convert("RGB")
                if im.width > SLIDE_IMG_W:
                    im = im.resize((SLIDE_IMG_W, int(im.height * SLIDE_IMG_W / im.width)))
                out = io.BytesIO()
                im.save(out, "JPEG", quality=80, optimize=True)
                jpg = out.getvalue()
                if seen is not None:
                    digest = hashlib.md5(jpg).hexdigest()
                    with _SEEN_LOCK:
                        if digest in seen:
                            _note("duplicate")
                            continue
                        seen.add(digest)
                _note("ok")
                return jpg
            except Exception as e:
                print("docgen loremflickr bad image:", repr(e)[:100])
                break
    return None


_SEEN_LOCK = threading.Lock()


def prefetch_slide_images(plans, fetcher=fetch_lorem, budget=IMAGE_BUDGET):
    """Downloads every planned picture in parallel. Returns {slot key: jpeg bytes}. Late ones are skipped."""
    slots, seen_keys = [], set()
    for pl in plans:
        for sl in pl["slots"]:
            if sl["key"] not in seen_keys:
                seen_keys.add(sl["key"])
                slots.append(sl)
    if not slots:
        return {}
    seen = set()
    _FETCH_STATS.clear()
    _default_image_hash()  # once, before the parallel downloads
    ex = ThreadPoolExecutor(max_workers=IMAGE_WORKERS)
    futs = {ex.submit(fetcher, sl["kws"], sl["lock"], seen, sl.get("more")): sl["key"] for sl in slots}
    done, _ = wait(list(futs), timeout=budget)
    ex.shutdown(wait=False, cancel_futures=True)
    out = {}
    for f in done:
        try:
            data = f.result()
        except Exception:
            data = None
        if data:
            out[futs[f]] = data
    return out


def build_pptx(spec, images, plans=None):
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
    from pptx.oxml.ns import qn
    from pptx.util import Inches, Pt

    spec = _clean_deep(spec)
    th = _deck_theme(spec)
    rgb = lambda h: RGBColor.from_string(h)  # noqa: E731
    prs = Presentation()
    prs.slide_width, prs.slide_height = Inches(13.333), Inches(7.5)
    W, H = 13.333, 7.5
    blank = prs.slide_layouts[6]
    deck_title = _s(spec.get("title"))
    images = images or {}

    def shape(slide, kind, x, y, w, h, color, alpha=None):
        shp = slide.shapes.add_shape(kind, Inches(x), Inches(y), Inches(w), Inches(h))
        shp.fill.solid()
        shp.fill.fore_color.rgb = rgb(color)
        shp.line.fill.background()
        shp.shadow.inherit = False
        if alpha is not None:
            clr = shp.fill._xPr.find(qn("a:solidFill")).find(qn("a:srgbClr"))
            clr.append(clr.makeelement(qn("a:alpha"), {"val": str(int(alpha * 100000))}))
        return shp

    def rect(slide, x, y, w, h, color, alpha=None):
        return shape(slide, MSO_SHAPE.RECTANGLE, x, y, w, h, color, alpha)

    def oval(slide, x, y, w, h, color, alpha=None):
        return shape(slide, MSO_SHAPE.OVAL, x, y, w, h, color, alpha)

    def text(slide, x, y, w, h, lines, size, color, bold=False, align=None, anchor=MSO_ANCHOR.TOP, bullets=False, gap=10):
        tb = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
        tf = tb.text_frame
        tf.word_wrap = True
        tf.vertical_anchor = anchor
        tf.margin_left = tf.margin_right = Inches(0.05)
        for i, line in enumerate(lines if isinstance(lines, list) else [lines]):
            p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
            rtl = has_rtl(_s(line))
            for chunk, b in _bold_runs(_s(line)):
                r = p.add_run()
                r.text = chunk
                r.font.size = Pt(size)
                r.font.name = "Calibri"
                r.font.bold = bold or b
                r.font.color.rgb = rgb(color)
            if align is not None:
                p.alignment = align
            p.space_after = Pt(gap)
            pPr = p._p.get_or_add_pPr()
            if bullets:
                pPr.set("marL", "342900")
                pPr.set("indent", "-342900")
                bc = pPr.makeelement(qn("a:buClr"), {})
                bc.append(bc.makeelement(qn("a:srgbClr"), {"val": th["accent"]}))
                pPr.append(bc)
                pPr.append(pPr.makeelement(qn("a:buChar"), {"char": "•"}))
            if rtl:
                pPr.set("rtl", "1")
                pPr.set("algn", "r")
        return tb

    def picture(slide, data, x, y, w, h):
        slide.shapes.add_picture(io.BytesIO(_cover(data, w, h, dpi=90 if w > 10 else 110)),
                                 Inches(x), Inches(y), Inches(w), Inches(h))

    def framed_picture(slide, data, x, y, w, h):
        rect(slide, x + 0.16, y + 0.16, w, h, th["accent"])   # offset colour block behind the photo
        picture(slide, data, x, y, w, h)

    def footer(slide, n, dark=False):
        c = "A9B4C7" if dark else "94A3B8"
        if deck_title:
            text(slide, 0.6, 7.0, 8, 0.35, deck_title, 10, c)
        text(slide, W - 1.6, 7.0, 1.0, 0.35, str(n), 10, c, align=PP_ALIGN.RIGHT)

    def fit_size(lines, base_big=26):
        total = sum(len(_s(l)) for l in lines)
        if len(lines) <= 4 and total < 260:
            return base_big
        if len(lines) <= 6 and total < 420:
            return 22
        return 18 if len(lines) <= 9 else 15

    def content_header(s, title):
        rect(s, 0, 0, W, H, "FFFFFF")
        rect(s, 0, 0, 0.25, H, th["primary"])
        text(s, 0.75, 0.45, 11.8, 1.0, title, 34 if len(title) < 50 else 28, th["primary"], bold=True, anchor=MSO_ANCHOR.MIDDLE)
        rect(s, 0.8, 1.5, 1.2, 0.06, th["accent"])

    plans = plans or plan_deck(spec)
    sec_n = 0
    for pl in plans:
        sd, layout, n = pl["sd"], pl["layout"], pl["n"]
        s = prs.slides.add_slide(blank)
        title = _s(sd.get("title"))
        bullets = _items(sd.get("bullets") or sd.get("points") or [])
        pics = [images.get(sl["key"]) for sl in pl["slots"]]
        data = pics[0] if pics else None

        if layout == "title":
            if data:
                picture(s, data, 0, 0, W, H)
                rect(s, 0, 0, W, H, th["dark"], alpha=0.72)
            else:
                rect(s, 0, 0, W, H, th["dark"])
                oval(s, 8.4, -1.6, 7.2, 7.2, th["primary"], alpha=0.55)
                oval(s, 10.2, 3.6, 5.4, 5.4, th["accent"], alpha=0.25)
            rect(s, 0.8, 2.45, 1.4, 0.1, th["accent"])
            t = title or deck_title
            text(s, 0.75, 2.7, 10.8, 2.2, t, 50 if len(t) < 36 else 40 if len(t) < 70 else 32, "FFFFFF", bold=True)
            sub = _s(sd.get("subtitle") or spec.get("subtitle") or (bullets[0] if bullets else ""))
            if sub:
                text(s, 0.75, 5.0, 10.8, 1.2, sub, 22, th["accent"])
        elif layout == "section":
            sec_n += 1
            if data:
                picture(s, data, 0, 0, W, H)
                rect(s, 0, 0, W, H, th["primary"], alpha=0.85)
            else:
                rect(s, 0, 0, W, H, th["primary"])
                oval(s, 9.6, 2.2, 6.0, 6.0, th["accent"], alpha=0.22)
            text(s, 0.75, 2.1, 3, 1.0, f"{sec_n:02d}", 54, th["accent"], bold=True)
            rect(s, 0.8, 3.2, 1.0, 0.08, "FFFFFF")
            text(s, 0.75, 3.4, 11.5, 1.6, title, 42, "FFFFFF", bold=True)
            if bullets:
                text(s, 0.75, 5.0, 11.5, 1.0, bullets[0], 20, "E2E8F0")
        elif layout == "image" and data:
            picture(s, data, 0, 0, W, H)
            rect(s, 0, 5.7, W, 1.8, th["dark"], alpha=0.68)
            rect(s, 0.8, 5.9, 1.0, 0.07, th["accent"])
            text(s, 0.7, 6.05, 11.9, 1.2, title or _s(sd.get("caption")), 32, "FFFFFF", bold=True, anchor=MSO_ANCHOR.MIDDLE)
        elif layout == "image":  # picture did not download: plain headline slide
            rect(s, 0, 0, W, H, th["dark"])
            rect(s, 0.8, 3.0, 1.0, 0.08, th["accent"])
            text(s, 0.75, 3.2, 11.5, 1.8, title or _s(sd.get("caption")), 40, "FFFFFF", bold=True)
        elif layout == "gallery":
            content_header(s, title)
            cols = len(pl["items"])
            gap = 0.35
            cw = (11.7 - gap * (cols - 1)) / cols
            ph = min(2.8, cw * 0.68)
            for i, item in enumerate(pl["items"]):
                x = 0.8 + i * (cw + gap)
                if i < len(pics) and pics[i]:
                    picture(s, pics[i], x, 1.9, cw, ph)
                else:
                    rect(s, x, 1.9, cw, ph, th["light"])
                    text(s, x, 1.9, cw, ph, str(i + 1), 54, th["accent"], bold=True, align=PP_ALIGN.CENTER, anchor=MSO_ANCHOR.MIDDLE)
                rect(s, x, 1.9 + ph, cw, 0.07, th["accent"])
                head, body = _split_heading(item)
                y = 1.9 + ph + 0.2
                if head:
                    text(s, x, y, cw, 0.6, head, 20, th["primary"], bold=True)
                    y += 0.6
                text(s, x, y, cw, max(0.8, 6.8 - y), body, 16 if cols > 3 else 17, th["text"])
            footer(s, n)
        elif layout == "table":
            content_header(s, title)
            cols_, rows = _table_of({"v": sd.get("table"), "raw": sd})
            ncols = max(len(cols_), max((len(r) for r in rows), default=0))
            if ncols:
                nrows = len(rows) + (1 if cols_ else 0)
                gs = s.shapes.add_table(nrows, ncols, Inches(0.8), Inches(1.9), Inches(11.7), Inches(min(4.8, 0.5 * nrows)))
                tbl = gs.table
                allrows = ([cols_] if cols_ else []) + rows
                for ri, r in enumerate(allrows):
                    for ci in range(ncols):
                        cell = tbl.cell(ri, ci)
                        cell.text = _s(r[ci]) if ci < len(r) else ""
                        hdr = cols_ and ri == 0
                        cell.fill.solid()
                        cell.fill.fore_color.rgb = rgb(th["primary"] if hdr else (th["light"] if ri % 2 == 0 else "FFFFFF"))
                        for par in cell.text_frame.paragraphs:
                            for run in par.runs:
                                run.font.size = Pt(16 if nrows < 8 else 12)
                                run.font.bold = bool(hdr)
                                run.font.color.rgb = rgb("FFFFFF" if hdr else th["text"])
            footer(s, n)
        else:  # content: text on one side, photo on the other (sides alternate slide by slide)
            content_header(s, title)
            lines = bullets or ([_s(sd.get("text"))] if sd.get("text") else [])
            size = fit_size(lines)
            if data:
                pic_w, pic_h, pic_y = 4.6, 4.7, 1.85
                if pl["side"] == "right":
                    px, tx = 8.0, 0.8
                else:
                    px, tx = 0.85, 5.95
                tw = 6.75
                framed_picture(s, data, px, pic_y, pic_w, pic_h)
            else:
                tx, tw = 0.8, 11.7
            if lines:
                text(s, tx, 1.9, tw, 4.9, lines, size, th["text"], bullets=bool(bullets), gap=12)
            footer(s, n)

        if layout in ("title", "section"):
            footer(s, n, dark=True)
        if sd.get("notes"):
            s.notes_slide.notes_text_frame.text = _s(sd["notes"])

    prs.core_properties.title = deck_title
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()



def build_pptx_preview_pdf(spec, images, plans=None):
    """A PDF of the deck (one 16:9 page per slide) drawn from the SAME plan and photo bytes as build_pptx.
    The chat preview shows this, so what you preview is what the .pptx contains (no PowerPoint viewer needed)."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_RIGHT, TA_CENTER, TA_LEFT
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas as rl_canvas
    from reportlab.platypus import Paragraph, Table, TableStyle

    spec = _clean_deep(spec)
    th = _deck_theme(spec)
    hexc = lambda h: colors.HexColor("#" + h)  # noqa: E731
    W, H = 13.333, 7.5
    buf = io.BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=(W * 72, H * 72))
    c.setTitle(_s(spec.get("title")) or "Presentation")
    rtl_font = _pdf_rtl_font()
    deck_title = _s(spec.get("title"))
    images = images or {}

    def rect(x, y, w, h, color, alpha=1.0):
        c.saveState()
        c.setFillColor(hexc(color))
        c.setFillAlpha(alpha)
        c.rect(x * 72, (H - y - h) * 72, w * 72, h * 72, stroke=0, fill=1)
        c.restoreState()

    def oval(x, y, w, h, color, alpha=1.0):
        c.saveState()
        c.setFillColor(hexc(color))
        c.setFillAlpha(alpha)
        c.ellipse(x * 72, (H - y - h) * 72, (x + w) * 72, (H - y) * 72, stroke=0, fill=1)
        c.restoreState()

    def picture(data, x, y, w, h):
        img = ImageReader(io.BytesIO(_cover(data, w, h, dpi=72)))
        c.drawImage(img, x * 72, (H - y - h) * 72, w * 72, h * 72)

    def text(x, y, w, h, lines, size, color, bold=False, align="left", anchor="top", bullets=False, gap=10):
        paras = []
        for line in (lines if isinstance(lines, list) else [lines]):
            emo = []

            def _tok(m):
                emo.append(m.group(0))
                return f"@@E{len(emo) - 1}@@"
            raw_line = _EMOJI_CLUSTER_RE.sub(_tok, _s(line))
            markup, is_rtl = _pdf_markup(_pdf_latin(raw_line), rtl_font)
            for i, cl in enumerate(emo):
                png = _emoji_png(_emoji_code(cl))
                img = f'<img src="{png}" width="{size * 1.1:.1f}" height="{size * 1.1:.1f}" valign="{-size * 0.18:.1f}"/>' if png else ""
                markup = markup.replace(f"@@E{i}@@", img + (" " if png else ""))
            st = ParagraphStyle(
                "p", fontName=(rtl_font if is_rtl else ("Helvetica-Bold" if bold else "Helvetica")), fontSize=size,
                leading=size * 1.22, textColor=hexc(color),
                alignment=TA_RIGHT if is_rtl else {"left": TA_LEFT, "center": TA_CENTER, "right": TA_RIGHT}[align],
                leftIndent=(0 if is_rtl or not bullets else 22), bulletIndent=0, bulletFontSize=size,
                bulletColor=hexc(th["accent"]))
            p = Paragraph(markup, st, bulletText=("•" if bullets and not is_rtl else None))
            _, ph = p.wrap(w * 72, 10000)
            paras.append((p, ph))
        total = sum(ph for _, ph in paras) + gap * max(0, len(paras) - 1)
        top = (H - y) * 72
        if anchor == "middle":
            top -= max(0, (h * 72 - total) / 2)
        for p, ph in paras:
            top -= ph
            p.drawOn(c, x * 72, top)
            top -= gap

    def footer(n, dark=False):
        col = "A9B4C7" if dark else "94A3B8"
        if deck_title:
            text(0.6, 7.0, 8, 0.35, deck_title, 10, col)
        text(W - 1.6, 7.0, 1.0, 0.35, str(n), 10, col, align="right")

    def fit_size(lines, base_big=26):
        total = sum(len(_s(l)) for l in lines)
        if len(lines) <= 4 and total < 260:
            return base_big
        if len(lines) <= 6 and total < 420:
            return 22
        return 18 if len(lines) <= 9 else 15

    def content_header(title):
        rect(0, 0, W, H, "FFFFFF")
        rect(0, 0, 0.25, H, th["primary"])
        text(0.75, 0.45, 11.8, 1.0, title, 34 if len(title) < 50 else 28, th["primary"], bold=True, anchor="middle")
        rect(0.8, 1.5, 1.2, 0.06, th["accent"])

    plans = plans or plan_deck(spec)
    _prefetch_emojis([spec.get("title"), spec.get("subtitle"), [pl["sd"] for pl in plans]])
    sec_n = 0
    for pl in plans:
        sd, layout, n = pl["sd"], pl["layout"], pl["n"]
        title = _s(sd.get("title"))
        bullets = _items(sd.get("bullets") or sd.get("points") or [])
        pics = [images.get(sl["key"]) for sl in pl["slots"]]
        data = pics[0] if pics else None

        if layout == "title":
            if data:
                picture(data, 0, 0, W, H)
                rect(0, 0, W, H, th["dark"], 0.72)
            else:
                rect(0, 0, W, H, th["dark"])
                oval(8.4, -1.6, 7.2, 7.2, th["primary"], 0.55)
                oval(10.2, 3.6, 5.4, 5.4, th["accent"], 0.25)
            rect(0.8, 2.45, 1.4, 0.1, th["accent"])
            t = title or deck_title
            text(0.75, 2.7, 10.8, 2.2, t, 50 if len(t) < 36 else 40 if len(t) < 70 else 32, "FFFFFF", bold=True)
            sub = _s(sd.get("subtitle") or spec.get("subtitle") or (bullets[0] if bullets else ""))
            if sub:
                text(0.75, 5.0, 10.8, 1.2, sub, 22, th["accent"])
            footer(n, dark=True)
        elif layout == "section":
            sec_n += 1
            if data:
                picture(data, 0, 0, W, H)
                rect(0, 0, W, H, th["primary"], 0.85)
            else:
                rect(0, 0, W, H, th["primary"])
                oval(9.6, 2.2, 6.0, 6.0, th["accent"], 0.22)
            text(0.75, 2.1, 3, 1.0, f"{sec_n:02d}", 54, th["accent"], bold=True)
            rect(0.8, 3.2, 1.0, 0.08, "FFFFFF")
            text(0.75, 3.4, 11.5, 1.6, title, 42, "FFFFFF", bold=True)
            if bullets:
                text(0.75, 5.0, 11.5, 1.0, bullets[0], 20, "E2E8F0")
            footer(n, dark=True)
        elif layout == "image" and data:
            picture(data, 0, 0, W, H)
            rect(0, 5.7, W, 1.8, th["dark"], 0.68)
            rect(0.8, 5.9, 1.0, 0.07, th["accent"])
            text(0.7, 6.05, 11.9, 1.2, title or _s(sd.get("caption")), 32, "FFFFFF", bold=True, anchor="middle")
        elif layout == "image":
            rect(0, 0, W, H, th["dark"])
            rect(0.8, 3.0, 1.0, 0.08, th["accent"])
            text(0.75, 3.2, 11.5, 1.8, title or _s(sd.get("caption")), 40, "FFFFFF", bold=True)
        elif layout == "gallery":
            content_header(title)
            cols = len(pl["items"])
            gap = 0.35
            cw = (11.7 - gap * (cols - 1)) / cols
            ph = min(2.8, cw * 0.68)
            for i, item in enumerate(pl["items"]):
                x = 0.8 + i * (cw + gap)
                if i < len(pics) and pics[i]:
                    picture(pics[i], x, 1.9, cw, ph)
                else:
                    rect(x, 1.9, cw, ph, th["light"])
                    text(x, 1.9, cw, ph, str(i + 1), 54, th["accent"], bold=True, align="center", anchor="middle")
                rect(x, 1.9 + ph, cw, 0.07, th["accent"])
                head, body = _split_heading(item)
                y = 1.9 + ph + 0.2
                if head:
                    text(x, y, cw, 0.6, head, 20, th["primary"], bold=True)
                    y += 0.6
                text(x, y, cw, max(0.8, 6.8 - y), body, 16 if cols > 3 else 17, th["text"])
            footer(n)
        elif layout == "table":
            content_header(title)
            cols_, rows = _table_of({"v": sd.get("table"), "raw": sd})
            ncols = max(len(cols_), max((len(r) for r in rows), default=0))
            if ncols:
                allrows = ([cols_] if cols_ else []) + rows
                nrows = len(allrows)
                fs = 16 if nrows < 8 else 12
                cell = ParagraphStyle("cell", fontName="Helvetica", fontSize=fs, leading=fs * 1.2, textColor=hexc(th["text"]))
                cellh = ParagraphStyle("cellh", parent=cell, fontName="Helvetica-Bold", textColor=colors.white)
                data_rows = [[Paragraph(_pdf_markup(_pdf_latin(_s(r[ci])) if ci < len(r) else "", rtl_font)[0],
                                        cellh if (cols_ and ri == 0) else cell) for ci in range(ncols)]
                             for ri, r in enumerate(allrows)]
                tbl = Table(data_rows, colWidths=[11.7 * 72 / ncols] * ncols)
                style = [("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]
                for ri in range(nrows):
                    bg = th["primary"] if (cols_ and ri == 0) else (th["light"] if ri % 2 == 0 else "FFFFFF")
                    style.append(("BACKGROUND", (0, ri), (-1, ri), hexc(bg)))
                tbl.setStyle(TableStyle(style))
                tw, thh = tbl.wrap(11.7 * 72, 4.8 * 72)
                tbl.drawOn(c, 0.8 * 72, (H - 1.9) * 72 - thh)
            footer(n)
        else:  # content
            content_header(title)
            lines = bullets or ([_s(sd.get("text"))] if sd.get("text") else [])
            size = fit_size(lines)
            if data:
                pic_w, pic_h, pic_y = 4.6, 4.7, 1.85
                px, tx = (8.0, 0.8) if pl["side"] == "right" else (0.85, 5.95)
                tw = 6.75
                rect(px + 0.16, pic_y + 0.16, pic_w, pic_h, th["accent"])
                picture(data, px, pic_y, pic_w, pic_h)
            else:
                tx, tw = 0.8, 11.7
            if lines:
                text(tx, 1.9, tw, 4.9, lines, size, th["text"], bullets=bool(bullets), gap=12)
            footer(n)
        c.showPage()
    c.save()
    return buf.getvalue()


# --------------------------------------------------------------------------------------
# Presenton (designed slides with real stock photos). FALLBACK for .pptx: used only when our own build
# (build_pptx + LoremFlickr) fails or most pictures could not be downloaded, and PRESENTON_API_KEY is set.
# --------------------------------------------------------------------------------------

PRESENTON_BASE = "https://api.presenton.ai"


class PresentonError(RuntimeError):
    """Presenton could not make the presentation."""


def _presenton_outline(spec):
    """Turns the AI's slide spec into plain text Presenton can follow slide by slide."""
    lines = [f"Presentation title: {_strip_md(_s(spec.get('title')))}"]
    if spec.get("subtitle"):
        lines.append(f"Subtitle: {_strip_md(_s(spec.get('subtitle')))}")
    for n, sd in enumerate((spec.get("slides") or [])[:MAX_SLIDES], 1):
        if not isinstance(sd, dict):
            continue
        lines.append(f"\nSlide {n}: {_strip_md(_s(sd.get('title')))}")
        for b in _items(sd.get("bullets") or sd.get("points") or []):
            lines.append(f"- {_strip_md(_s(b))}")
        t = sd.get("table")
        if isinstance(t, dict):
            cols = t.get("columns") or []
            if cols:
                lines.append("Table columns: " + " | ".join(_s(c) for c in cols))
            for r in (t.get("rows") or [])[:15]:
                lines.append(" | ".join(_s(c) for c in (r if isinstance(r, list) else [r])))
        if sd.get("notes"):
            lines.append(f"Notes: {_strip_md(_s(sd.get('notes')))}")
    return "\n".join(lines)[:20000]


# Built-in Presenton template ids, tried in order if the configured one is rejected.
PRESENTON_TEMPLATES = ["neo-modern", "neo-general", "neo-standard", "neo-swift", "modern", "general", "standard", "swift"]


def _presenton_template_candidates():
    """Ids from PRESENTON_TEMPLATE (comma-separated) first, then the built-in ids, without duplicates."""
    # PRESENTON_TEMPLATE may hold one id or several separated by commas, e.g. "modern,general,swift"
    raw = os.environ.get("PRESENTON_TEMPLATE") or ""
    configured = [t.strip() for t in raw.replace(";", ",").split(",") if t.strip()]
    out = []
    for t in configured + PRESENTON_TEMPLATES:
        if t and t not in out:
            out.append(t)
    return out


def presenton_pptx(spec, timeout=240, meta=None):
    import time
    key = os.environ["PRESENTON_API_KEY"]
    h = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    slides = [x for x in (spec.get("slides") or []) if isinstance(x, dict)][:MAX_SLIDES]
    body = {
        "content": _presenton_outline(spec),
        "instructions": "Keep the slide order, titles and points from the outline. Do not invent extra slides.",
        "n_slides": max(1, len(slides)) if slides else 8,
        "language": _s(spec.get("language")) or ("Urdu" if has_rtl(json.dumps(spec, ensure_ascii=False)) else "English"),
        "tone": "professional",
        "verbosity": "standard",
        "image_type": "stock",
        "include_title_slide": False,
        "include_table_of_contents": False,
        "export_as": "pptx",
    }
    # Start the task; if Presenton says the template does not exist, try the next one.
    task, last_err = None, None
    for tpl in _presenton_template_candidates():
        body["standard_template"] = tpl
        r = requests.post(f"{PRESENTON_BASE}/api/v3/presentation/generate/async", json=body, headers=h, timeout=30)
        if r.status_code < 400:
            task = r.json()
            print("presenton template in use:", tpl)
            break
        last_err = f"start {r.status_code} (template={tpl}): {r.text[:200]}"
        if "template" not in r.text.lower():
            break  # a different error (auth, credits...): other templates will not help
    if task is None:
        raise RuntimeError(last_err or "start failed")
    deadline = time.time() + timeout
    while task.get("status") not in ("completed", "error"):
        if time.time() > deadline:
            raise TimeoutError("presenton took too long")
        time.sleep(3)
        r = requests.get(f"{PRESENTON_BASE}/api/v3/async-task/status/{task['id']}", headers=h, timeout=20)
        if r.status_code >= 400:
            raise RuntimeError(f"status {r.status_code}: {r.text[:200]}")
        task = r.json()
    if task.get("status") == "error":
        raise RuntimeError(f"task error: {str(task.get('error'))[:200]}")
    path = (task.get("data") or {}).get("path")
    if not path:
        raise RuntimeError("no file path in result")
    if meta is not None:  # lets the caller ask Presenton for a PDF of this very deck (used for the in-app preview)
        meta["presentation_id"] = str((task.get("data") or {}).get("presentation_id") or task.get("presentation_id") or "")
    url = path if path.startswith("http") else PRESENTON_BASE + ("" if path.startswith("/") else "/") + path
    f = requests.get(url, headers=h if url.startswith(PRESENTON_BASE) else None, timeout=60)
    if f.status_code >= 400 or f.content[:2] != b"PK":
        raise RuntimeError(f"download {f.status_code}")
    return f.content

_PRESENTATION_ID_RE = re.compile(r"^[0-9a-fA-F-]{8,64}$")


def presenton_pdf(presentation_id, timeout=150):
    """PDF export of a deck Presenton already made. Used so the in-app preview looks exactly like the file."""
    pid = str(presentation_id or "").strip()
    if not _PRESENTATION_ID_RE.match(pid):
        raise ValueError("bad presentation id")
    key = os.environ.get("PRESENTON_API_KEY")
    if not key:
        raise PresentonError("PRESENTON_API_KEY is not set")
    h = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    r = requests.post(f"{PRESENTON_BASE}/api/v3/presentation/export", json={"id": pid, "export_as": "pdf"}, headers=h, timeout=timeout)
    if r.status_code >= 400:
        raise PresentonError(f"export {r.status_code}: {r.text[:200]}")
    j = r.json()
    path = j.get("path") or (j.get("data") or {}).get("path")
    if not path:
        raise PresentonError("no pdf path in result")
    url = path if path.startswith("http") else PRESENTON_BASE + ("" if path.startswith("/") else "/") + path
    f = requests.get(url, headers=h if url.startswith(PRESENTON_BASE) else None, timeout=60)
    if f.status_code >= 400 or f.content[:4] != b"%PDF":
        raise PresentonError(f"pdf download {f.status_code}")
    return f.content


# --------------------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------------------

_BUILDERS = {"pdf": build_pdf, "docx": build_docx, "xlsx": build_xlsx, "pptx": build_pptx}


def _build_pptx_smart(spec, meta=None):
    """Our own deck (LoremFlickr photos) first. Presenton only if ours fails or most pictures are missing."""
    plans = plan_deck(spec)
    wanted = {sl["key"] for pl in plans for sl in pl["slots"]}
    own, own_err, got, imgs = None, None, 0, {}
    try:
        imgs = prefetch_slide_images(plans)
        got = len([k for k in wanted if k in imgs])
        own = build_pptx(spec, imgs, plans)
    except Exception as exc:
        own_err = exc
        print("own pptx build failed:", repr(exc)[:300])
    print(f"pptx pictures: {got}/{len(wanted)} | why not: {dict(_FETCH_STATS)}")
    enough = not wanted or got >= max(1, int(len(wanted) * MIN_IMAGE_SHARE + 0.999))
    if not (own and enough) and os.environ.get("PRESENTON_API_KEY"):
        try:
            print(f"falling back to presenton (own pictures {got}/{len(wanted)})")
            return presenton_pptx(spec, timeout=170, meta=meta)
        except Exception as exc:
            print("presenton fallback failed:", repr(exc)[:300])
    if not own:
        raise PresentonError(str(own_err or "could not build the presentation")[:300])
    if meta is not None:
        try:  # PDF of the very same slides + photos: this is what the in-app preview shows
            meta["preview_pdf"] = build_pptx_preview_pdf(spec, imgs, plans)
        except Exception as exc:
            print("preview pdf failed:", repr(exc)[:200])
        # Too many photos missing: it is saved so it can be previewed, but the next open tries the photos again.
        meta["degraded"] = bool(wanted) and got < int(len(wanted) * 0.8 + 0.999)
    return own


def build_document(ext, spec, images=None, fetcher=fetch_image, meta=None):
    """Returns (bytes, mimetype). `images` can be passed in (tests); otherwise they are downloaded."""
    ext = (ext or "").lower().lstrip(".")
    if ext not in _BUILDERS:
        raise ValueError(f"Unsupported document type: {ext}")
    if ext == "pptx" and images is None:
        return _build_pptx_smart(spec, meta=meta), MIME["pptx"]
    if images is None:
        images = prefetch_images(collect_image_prompts(spec), fetcher)
    return _BUILDERS[ext](spec, images), MIME[ext]


def loremflickr_selftest():
    """What the server sees when it asks LoremFlickr for one photo (opened via /loremflickr-check)."""
    import time
    out = {"url": lorem_url(["dinosaur"], 5)}
    t = time.time()
    try:
        from PIL import Image
        r = requests.get(out["url"], timeout=(6, 25), headers=_UA)
        out.update(status=r.status_code, bytes=len(r.content), content_type=r.headers.get("content-type"))
        if r.status_code == 200 and len(r.content) > 3000:
            im = Image.open(io.BytesIO(r.content))
            out["size"] = f"{im.width}x{im.height}"
            dh = _default_image_hash()
            out["default_picture_known"] = dh is not None
            out["is_default_picture"] = bool(dh is not None and bin(_ahash(im) ^ dh).count("1") <= 5)
    except Exception as e:
        out["error"] = repr(e)[:200]
    out["seconds"] = round(time.time() - t, 1)
    return out
