"""docgen.py - build real PDF / Word / Excel / PowerPoint files from a small JSON spec.

The AI never writes binary files. It writes a JSON "spec" inside a [FILE: name.pdf] block,
and this module turns that spec into the real file. Images are optional: any "image" field
is a short text prompt, fetched from Pollinations (free, no key) with a fixed seed so the
chat preview (which loads the same URL in the browser) and the downloaded file match.

Spec shapes (the AI is told these in the system prompt):

  pptx: {"title","subtitle","theme","slides":[{"title","bullets":[..],"image":"prompt","notes",
          "layout":"title|section|content|image|table","table":{"columns":[..],"rows":[[..]]}}]}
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
    p = prompt.strip()[:300]
    return ("https://image.pollinations.ai/prompt/" + urllib.parse.quote(p, safe="")
            + f"?width={IMG_W}&height={IMG_H}&seed={image_seed(p)}&nologo=true")


def _looks_real(im):
    """Pollinations answers busy/queued requests with a picture of a notice ("please wait N seconds ...
    enter.pollinations.ai"). That picture is not the 16:9 size we asked for, so reject anything that isn't."""
    if im.width < 300 or im.height < 150:
        return False
    return abs((im.width / im.height) - (IMG_W / IMG_H)) < 0.12


def fetch_image(prompt, timeout=30):
    """Returns JPEG bytes or None. Never raises. Never returns the Pollinations 'busy' notice."""
    import time
    try:
        from PIL import Image
        key = os.getenv("POLLINATIONS_API_KEY")
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        for attempt in range(3):
            if attempt:
                time.sleep(4 * attempt)
            r = requests.get(image_url(prompt), timeout=timeout, headers=headers)
            if r.status_code != 200 or len(r.content) < 2000:
                continue
            if "image" not in (r.headers.get("content-type") or "image"):
                continue
            im = Image.open(io.BytesIO(r.content))
            im.load()
            if not _looks_real(im):
                print("docgen: pollinations returned a busy notice, retrying")
                continue
            im = im.convert("RGB")
            if im.width > 1000:
                im = im.resize((1000, int(im.height * 1000 / im.width)))
            out = io.BytesIO()
            im.save(out, "JPEG", quality=82, optimize=True)
            return out.getvalue()
    except Exception as e:
        print("docgen fetch_image failed:", repr(e))
    return None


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
    ex = ThreadPoolExecutor(max_workers=1)  # free Pollinations allows one request at a time; more = 'busy' images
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
# PowerPoint (python-pptx)
# --------------------------------------------------------------------------------------

def build_pptx(spec, images):
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
    from pptx.oxml.ns import qn
    from pptx.util import Emu, Inches, Pt

    th = _theme(spec)
    rgb = lambda h: RGBColor.from_string(h)  # noqa: E731
    prs = Presentation()
    prs.slide_width, prs.slide_height = Inches(13.333), Inches(7.5)
    W, H = 13.333, 7.5
    blank = prs.slide_layouts[6]
    deck_title = _s(spec.get("title"))

    def rect(slide, x, y, w, h, color, alpha=None):
        shp = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(x), Inches(y), Inches(w), Inches(h))
        shp.fill.solid()
        shp.fill.fore_color.rgb = rgb(color)
        shp.line.fill.background()
        shp.shadow.inherit = False
        if alpha is not None:
            clr = shp.fill._xPr.find(qn("a:solidFill")).find(qn("a:srgbClr"))
            a = clr.makeelement(qn("a:alpha"), {"val": str(int(alpha * 100000))})
            clr.append(a)
        return shp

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
        slide.shapes.add_picture(io.BytesIO(_cover(data, w, h)), Inches(x), Inches(y), Inches(w), Inches(h))

    def footer(slide, n, dark=False):
        c = "A9B4C7" if dark else "94A3B8"
        if deck_title:
            text(slide, 0.6, 7.0, 8, 0.35, deck_title, 10, c)
        text(slide, W - 1.6, 7.0, 1.0, 0.35, str(n), 10, c, align=PP_ALIGN.RIGHT)

    def fit_size(lines, base_big=28):
        total = sum(len(_s(l)) for l in lines)
        if len(lines) <= 4 and total < 260:
            return base_big
        if len(lines) <= 6 and total < 420:
            return 22
        return 18 if len(lines) <= 9 else 15

    slides = [s for s in (spec.get("slides") or []) if isinstance(s, dict)][:MAX_SLIDES]
    if not slides:
        slides = [{"title": deck_title or "Presentation"}]

    for n, sd in enumerate(slides, 1):
        s = prs.slides.add_slide(blank)
        title = _s(sd.get("title"))
        bullets = _items(sd.get("bullets") or sd.get("points") or [])
        data = _img(images, sd.get("image"))
        layout = _s(sd.get("layout")).lower() or ("title" if n == 1 and not bullets else "section" if sd.get("section") else
                                                  "table" if sd.get("table") else "content")

        if layout == "title":
            rect(s, 0, 0, W, H, th["dark"])
            rect(s, 0.8, 2.6, 1.2, 0.09, th["accent"])
            tw = 6.4 if data else 11.5
            text(s, 0.75, 2.8, tw, 2.0, title or deck_title, 46 if len(title) < 40 else 36, "FFFFFF", bold=True, anchor=MSO_ANCHOR.TOP)
            sub = _s(sd.get("subtitle") or spec.get("subtitle") or (bullets[0] if bullets else ""))
            if sub:
                text(s, 0.75, 5.0, tw, 1.2, sub, 20, th["accent"])
            if data:
                picture(s, data, 7.6, 0, 5.733, 7.5)
        elif layout == "section":
            rect(s, 0, 0, W, H, th["primary"])
            rect(s, 0.8, 3.0, 1.0, 0.08, "FFFFFF")
            text(s, 0.75, 3.2, 11.5, 1.6, title, 42, "FFFFFF", bold=True)
            if bullets:
                text(s, 0.75, 4.8, 11.5, 1.0, bullets[0], 20, "E2E8F0")
        elif layout == "image" and data:
            picture(s, data, 0, 0, W, H)
            rect(s, 0, 5.9, W, 1.6, "000000", alpha=0.55)
            text(s, 0.7, 6.1, 11.9, 1.2, title or _s(sd.get("caption")), 32, "FFFFFF", bold=True, anchor=MSO_ANCHOR.MIDDLE)
        else:
            rect(s, 0, 0, W, H, "FFFFFF")
            rect(s, 0, 0, 0.25, H, th["primary"])
            text(s, 0.75, 0.45, 11.8, 1.0, title, 34 if len(title) < 50 else 28, th["primary"], bold=True, anchor=MSO_ANCHOR.MIDDLE)
            rect(s, 0.8, 1.5, 1.2, 0.06, th["accent"])
            if layout == "table" or sd.get("table"):
                cols, rows = _table_of({"v": sd.get("table"), "raw": sd})
                ncols = max(len(cols), max((len(r) for r in rows), default=0))
                if ncols:
                    nrows = len(rows) + (1 if cols else 0)
                    gs = s.shapes.add_table(nrows, ncols, Inches(0.8), Inches(1.9), Inches(11.7), Inches(min(4.8, 0.5 * nrows)))
                    tbl = gs.table
                    allrows = ([cols] if cols else []) + rows
                    for ri, r in enumerate(allrows):
                        for ci in range(ncols):
                            cell = tbl.cell(ri, ci)
                            cell.text = _s(r[ci]) if ci < len(r) else ""
                            hdr = cols and ri == 0
                            cell.fill.solid()
                            cell.fill.fore_color.rgb = rgb(th["primary"] if hdr else (th["light"] if ri % 2 == 0 else "FFFFFF"))
                            for par in cell.text_frame.paragraphs:
                                for run in par.runs:
                                    run.font.size = Pt(16 if nrows < 8 else 12)
                                    run.font.bold = bool(hdr)
                                    run.font.color.rgb = rgb("FFFFFF" if hdr else th["text"])
            else:
                lines = bullets or ([_s(sd.get("text"))] if sd.get("text") else [])
                size = fit_size(lines)
                bw = 7.3 if data else 11.7
                if lines:
                    text(s, 0.8, 1.9, bw, 4.9, lines, size, th["text"], bullets=bool(bullets), gap=12)
                if data:
                    rect(s, 8.35, 1.95, 4.4, 4.6, th["light"])
                    picture(s, data, 8.2, 1.8, 4.4, 4.6)
            footer(s, n)

        if layout in ("title", "section"):
            footer(s, n, dark=True)
        if sd.get("notes"):
            s.notes_slide.notes_text_frame.text = _s(sd["notes"])

    prs.core_properties.title = deck_title
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()



# --------------------------------------------------------------------------------------
# Presenton (designed slides with real stock photos). Used for .pptx when PRESENTON_API_KEY is set.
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


def build_document(ext, spec, images=None, fetcher=fetch_image, meta=None):
    """Returns (bytes, mimetype). `images` can be passed in (tests); otherwise they are downloaded."""
    ext = (ext or "").lower().lstrip(".")
    if ext not in _BUILDERS:
        raise ValueError(f"Unsupported document type: {ext}")
    if ext == "pptx" and images is None and os.environ.get("PRESENTON_API_KEY"):
        # No built-in fallback: the deck always comes from Presenton, so what the user previews
        # and downloads is the same file. If Presenton fails the caller gets a PresentonError.
        try:
            return presenton_pptx(spec, meta=meta), MIME["pptx"]
        except Exception as exc:
            print("presenton failed:", repr(exc)[:300])
            raise PresentonError(str(exc)[:300]) from exc
    if images is None:
        images = prefetch_images(collect_image_prompts(spec), fetcher)
    return _BUILDERS[ext](spec, images), MIME[ext]
