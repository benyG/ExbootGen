import base64
import io
import os
import re
import json
import math
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Any, List, Optional

import fitz  # PyMuPDF
from PIL import Image
import pytesseract
from pytesseract import TesseractNotFoundError
import mysql.connector
import pdfplumber
from google.cloud import storage
from flask import Blueprint, request, jsonify
from pdf2image import convert_from_path
from config import DB_CONFIG, GCS_BUCKET_NAME, GCS_UPLOAD_FOLDER
from question_checks import encode_answer, find_question_issues, split_questions

routes_pdf = Blueprint("routes_pdf", __name__)

# Dossier d’upload partagé
UPLOAD_DIR = Path(__file__).resolve().parent / "uploads"
if UPLOAD_DIR.exists() and not UPLOAD_DIR.is_dir():
    backup_path = UPLOAD_DIR.with_suffix(UPLOAD_DIR.suffix + ".bak")
    backup_path.write_bytes(UPLOAD_DIR.read_bytes())
    UPLOAD_DIR.unlink()
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
else:
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

# ------------------------------- DB -------------------------------

def db_conn():
    """Connexion MySQL (paramètres dans config.DB_CONFIG)."""
    return mysql.connector.connect(**DB_CONFIG)


def _is_file_imported(filename: str) -> bool:
    conn = db_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT 1 FROM pdf_import_history WHERE filename = %s LIMIT 1",
            (filename,),
        )
        return cur.fetchone() is not None
    finally:
        try:
            cur.close()
        except Exception:
            pass
        conn.close()


def _record_file_imported(filename: str, module_id: int | None) -> None:
    conn = db_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO pdf_import_history (filename, module_id)
            VALUES (%s, %s)
            """,
            (filename, module_id),
        )
        conn.commit()
    finally:
        try:
            cur.close()
        except Exception:
            pass
        conn.close()

# ------------------------- Extraction du texte -------------------------

_OCR_CONFIDENCE_MIN = 40
_OCR_WORDS_MIN = 4
_TABLE_MIN_ROWS = 2
_TABLE_MIN_COLS = 2
_TABLE_COL_TOLERANCE = 40
_MIN_IMAGE_WIDTH = 24
_MIN_IMAGE_HEIGHT = 24
_MIN_IMAGE_AREA = 600
# Deux textes à moins de 3 points de hauteur sont sur la même ligne.
_ROW_TOLERANCE = 3.0
# Un en-tête ou un pied de page revient sur au moins 40 % des pages (et 2 pages).
_FURNITURE_MIN_SHARE = 0.4
# Une image ou un cadre qui couvre presque toute la page est un fond de page.
_BACKGROUND_MIN_SHARE = 0.85


@dataclass
class _TextLine:
    rect: fitz.Rect
    text: str


@dataclass
class _PageContent:
    """Ce que contient une page, avant de retirer en-têtes et pieds de page."""
    rect: fitz.Rect
    lines: list[_TextLine]
    images: list[tuple[fitz.Rect, bytes]] = field(default_factory=list)
    tables: list[fitz.Rect] = field(default_factory=list)


def _clean_extracted_text(page_txt: str) -> str:
    # Une ligne faite d'un seul nombre peut être un choix (« A. » puis « 4 ») :
    # les numéros de page sont retirés d'après leur place, voir _drop_page_furniture.
    page_txt = re.sub(r"(\w)-\n(\w)", r"\1\2", page_txt)
    page_txt = re.sub(r"\n{3,}", "\n\n", page_txt).strip()
    return page_txt


def _rows(items: list, rect_of) -> list[list]:
    """Regroupe par ligne visuelle, de haut en bas puis de gauche à droite."""
    rows: list[list] = []
    row_top = 0.0
    for item in sorted(items, key=lambda it: (rect_of(it).y0, rect_of(it).x0)):
        top = rect_of(item).y0
        if not rows or top - row_top > _ROW_TOLERANCE:
            rows.append([])
            row_top = top
        rows[-1].append(item)
    return [sorted(row, key=lambda it: rect_of(it).x0) for row in rows]


_PAGE_NUMBER_RE = re.compile(
    r"^[\s|_–—-]*(page\s*)?(\d{1,4})(?:\s*(?:/|of|sur|de)\s*\d{1,4})?[\s|_–—-]*$", re.I
)


def _is_question_content(row_text: str) -> bool:
    """Une ligne qui structure une question n'est jamais un en-tête."""
    return bool(
        _is_option(row_text)
        or _ANSWER_LINE_RE.match(row_text)
        or _EMBEDDED_Q_RE.match(row_text)
        or re.match(r"\s*(?:HOTSPOT|DRAG\s*DROP)\b", row_text, re.I)
        or row_text.rstrip().endswith("?")
    )


def _drop_page_furniture(
    pages: list[_PageContent], header_ratio: float, footer_ratio: float
) -> None:
    """
    Retire les en-têtes, pieds de page et numéros de page, et rien d'autre.

    Les marges disent seulement où les chercher. Une ligne n'est retirée que si
    elle revient à la même place d'une page à l'autre, ou si c'est un numéro de
    page. Le reste est gardé : une question peut finir tout en haut ou tout en bas.
    """
    threshold = max(2, math.ceil(len(pages) * _FURNITURE_MIN_SHARE))

    def text_of(row: list[_TextLine]) -> str:
        return " ".join(line.text for line in row).strip()

    # (page, bord, lignes de la marge du plus près du bord au plus loin, ligne suivante)
    bands: list[tuple[int, str, list[list[_TextLine]], str]] = []
    for index, page in enumerate(pages):
        top = page.rect.y0 + page.rect.height * header_ratio
        bottom = page.rect.y1 - page.rect.height * footer_ratio
        rows = _rows(page.lines, lambda line: line.rect)
        head = [r for r in rows if max(line.rect.y1 for line in r) <= top]
        foot = [r for r in rows if min(line.rect.y0 for line in r) >= bottom]
        body = rows[: len(rows) - len(foot)]
        bands.append((index, "top", head, ""))
        bands.append((index, "bottom", foot[::-1], text_of(body[-1]) if body else ""))

    repeated: dict[tuple[str, str], list[tuple[int, float]]] = {}
    number_offsets: Counter = Counter()
    for index, edge, rows, _ in bands:
        for row in rows:
            text = text_of(row)
            number = _PAGE_NUMBER_RE.match(text)
            if number:
                number_offsets[(edge, int(number.group(2)) - index)] += 1
            elif not _is_question_content(text):
                key = (edge, re.sub(r"\d+", "#", text.casefold()))
                repeated.setdefault(key, []).append((index, row[0].rect.y0))

    for index, edge, rows, beyond in bands:
        dropped: list[_TextLine] = []
        at_edge = True  # vrai tant que tout ce qui est plus près du bord est retiré
        for position, row in enumerate(rows):
            text = text_of(row)
            number = _PAGE_NUMBER_RE.match(text)
            if number:
                offset = int(number.group(2)) - index
                # Le nombre seul sous « D. » est le contenu de ce choix.
                above = text_of(rows[position + 1]) if position + 1 < len(rows) else beyond
                is_choice = edge == "bottom" and _BARE_OPT_RE.match(above)
                drop = bool(number.group(1)) or (
                    at_edge
                    and not is_choice
                    and (offset == 1 or number_offsets[(edge, offset)] >= threshold)
                )
            else:
                key = (edge, re.sub(r"\d+", "#", text.casefold()))
                same_place = {
                    other
                    for other, y0 in repeated.get(key, [])
                    if abs(y0 - row[0].rect.y0) <= _ROW_TOLERANCE
                }
                drop = len(same_place) >= threshold
            if drop:
                dropped.extend(row)
            else:
                at_edge = False
        if dropped:
            ids = {id(line) for line in dropped}
            pages[index].lines = [l for l in pages[index].lines if id(l) not in ids]


def _covers_page(rect: fitz.Rect, page_rect: fitz.Rect) -> bool:
    return (
        rect.width >= page_rect.width * _BACKGROUND_MIN_SHARE
        and rect.height >= page_rect.height * _BACKGROUND_MIN_SHARE
    )


def _drop_repeated_visuals(
    pages: list[_PageContent], header_ratio: float, footer_ratio: float
) -> None:
    """Retire les fonds de page, et les logos et cadres répétés dans les marges."""
    threshold = max(2, math.ceil(len(pages) * _FURNITURE_MIN_SHARE))

    def touches_margin(rect: fitz.Rect, page: _PageContent) -> bool:
        return (
            rect.y0 < page.rect.y0 + page.rect.height * header_ratio
            or rect.y1 > page.rect.y1 - page.rect.height * footer_ratio
        )

    images = Counter(
        key for page in pages for key in {(_rect_key(r), digest) for r, digest in page.images}
    )
    tables = Counter(key for page in pages for key in {_rect_key(r) for r in page.tables})
    for page in pages:
        page.images = [
            (rect, digest)
            for rect, digest in page.images
            if not (touches_margin(rect, page) and images[(_rect_key(rect), digest)] >= threshold)
            and not _covers_page(rect, page.rect)
        ]
        page.tables = [
            rect
            for rect in page.tables
            if not (touches_margin(rect, page) and tables[_rect_key(rect)] >= threshold)
            and not _covers_page(rect, page.rect)
        ]


def _split_glued_markers(text: str) -> str:
    """Remet « Answer: » et « NEW QUESTION n » au début de leur propre ligne."""
    text = _GLUED_QUESTION_RE.sub("\n", text)
    return _GLUED_ANSWER_RE.sub("\nAnswer: ", text)


def _strip_explanation_sections(text: str) -> str:
    """
    Retire les sections « Explanation: » / « Reference: ».

    Seul un titre en début de ligne ouvre une section : un choix qui contient
    ces mots reste entier. Une section placée avant la réponse s'arrête au choix
    suivant ou à la ligne « Answer: ».
    """
    text = _split_glued_markers(text)
    labelled = _EMBEDDED_Q_RE.search(text)
    question_start = _EMBEDDED_Q_RE if labelled else _NUMBERED_Q_RE
    segments: list[list[str]] = [[]]
    for line in text.splitlines():
        if question_start.match(line):
            segments.append([])
        segments[-1].append(line)
    kept = [line for segment in segments for line in _strip_segment_sections(segment)]
    return "\n".join(kept).strip()


def _strip_segment_sections(lines: list[str]) -> list[str]:
    """Même travail pour les lignes d'une seule question."""
    kept: list[str] = []
    next_letter = "A"
    answered = False
    i = 0
    while i < len(lines):
        line = lines[i]
        section = _SECTION_RE.match(line)
        if section:
            if answered:
                break
            resume = next(
                (
                    j for j in range(i + 1, len(lines))
                    if _option_letter(lines[j]) == next_letter or _ANSWER_LINE_RE.match(lines[j])
                ),
                None,
            )
            is_reference = section.group(1).lower().startswith("reference")
            has_colon = bool(section.group(2))
            if resume is None:
                if has_colon or i + 1 < len(lines):
                    break
            elif (is_reference and next_letter == "A") or (not has_colon and resume == i + 1):
                pass  # texte de l'énoncé, ou fin d'un choix sur sa propre ligne
            else:
                i = resume
                continue
        letter = _option_letter(line)
        if letter == next_letter:
            next_letter = chr(ord(next_letter) + 1)
        answered = answered or bool(_ANSWER_LINE_RE.match(line))
        kept.append(line)
        i += 1
    return kept


def _is_garbled_text(text: str) -> bool:
    tokens = re.findall(r"[\w’']+", text)
    if len(tokens) < 10:
        return False
    single_letters = sum(1 for tok in tokens if len(tok) == 1)
    avg_len = sum(len(tok) for tok in tokens) / len(tokens)
    return single_letters / len(tokens) > 0.45 or avg_len < 2.1


def _extract_page_ocr_text(page: fitz.Page, clip: fitz.Rect) -> str:
    pix = page.get_pixmap(clip=clip, dpi=220)
    pil_img = _pixmap_to_pil(pix)
    try:
        return pytesseract.image_to_string(pil_img, lang="fra+eng")
    except TesseractNotFoundError:
        return ""


def _pixmap_to_pil(pix: fitz.Pixmap) -> Image.Image:
    mode = "RGB" if pix.alpha == 0 else "RGBA"
    return Image.frombytes(mode, [pix.width, pix.height], pix.samples)


def _upload_pil_to_gcs(pil_img: Image.Image) -> str | None:
    buffer = io.BytesIO()
    pil_img.save(buffer, format="PNG")
    buffer.seek(0)
    object_name = f"{GCS_UPLOAD_FOLDER.rstrip('/')}/{uuid.uuid4().hex}.png"
    try:
        client = storage.Client()
        bucket = client.bucket(GCS_BUCKET_NAME)
        blob = bucket.blob(object_name)
        blob.upload_from_file(buffer, content_type="image/png")
        return blob.public_url
    except Exception:
        return None


def _image_to_data_uri(pil_img: Image.Image) -> str:
    buffer = io.BytesIO()
    pil_img.save(buffer, format="PNG")
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def _extract_ocr_words(pil_img: Image.Image) -> list[dict]:
    data = pytesseract.image_to_data(pil_img, lang="fra+eng", output_type=pytesseract.Output.DICT)
    words = []
    count = len(data.get("text", []))
    for i in range(count):
        text = (data["text"][i] or "").strip()
        if not text:
            continue
        try:
            conf = float(data.get("conf", [0])[i])
        except Exception:
            conf = 0.0
        words.append(
            {
                "text": text,
                "conf": conf,
                "left": int(data["left"][i]),
                "top": int(data["top"][i]),
                "width": int(data["width"][i]),
                "height": int(data["height"][i]),
                "line_num": int(data.get("line_num", [0])[i] or 0),
            }
        )
    return words


def _infer_table_from_words(words: list[dict]) -> bool:
    if not words:
        return False
    strong_words = [w for w in words if w["conf"] >= _OCR_CONFIDENCE_MIN]
    if len(strong_words) < _OCR_WORDS_MIN:
        return False

    lines: dict[int, list[dict]] = {}
    for w in strong_words:
        line_key = w["line_num"]
        lines.setdefault(line_key, []).append(w)
    row_candidates = [sorted(line, key=lambda w: w["left"]) for line in lines.values() if len(line) >= _TABLE_MIN_COLS]
    if len(row_candidates) < _TABLE_MIN_ROWS:
        return False

    x_centers = []
    for line in row_candidates:
        for w in line:
            x_centers.append(w["left"] + w["width"] / 2)
    x_centers.sort()
    columns = []
    for x in x_centers:
        if not columns or abs(x - columns[-1]) > _TABLE_COL_TOLERANCE:
            columns.append(x)
        else:
            columns[-1] = (columns[-1] + x) / 2
    if len(columns) < _TABLE_MIN_COLS:
        return False
    return True


def _classify_image_content(pil_img: Image.Image) -> dict:
    try:
        words = _extract_ocr_words(pil_img)
    except TesseractNotFoundError:
        words = []
    avg_conf = 0.0
    if words:
        avg_conf = sum(w["conf"] for w in words) / len(words)
    has_text = len(words) >= _OCR_WORDS_MIN and avg_conf >= _OCR_CONFIDENCE_MIN
    is_table = _infer_table_from_words(words) if has_text else False
    return {
        "has_text": has_text,
        "text": " ".join(w["text"] for w in words).strip(),
        "is_table": is_table,
    }


def _extract_visual_block(page: fitz.Page, rect: fitz.Rect) -> str:
    pix = page.get_pixmap(clip=rect, dpi=200)
    pil_img = _pixmap_to_pil(pix)
    analysis = _classify_image_content(pil_img)
    if analysis["is_table"]:
        url = _upload_pil_to_gcs(pil_img)
        if not url:
            url = _image_to_data_uri(pil_img)
        return f'<img src="{url}" alt="pdf-image" />'
    if analysis["has_text"] and analysis["text"]:
        return analysis["text"]
    url = _upload_pil_to_gcs(pil_img)
    if not url:
        url = _image_to_data_uri(pil_img)
    return f'<img src="{url}" alt="pdf-image" />'


def _rect_key(rect: fitz.Rect) -> tuple[int, int, int, int]:
    return (int(rect.x0), int(rect.y0), int(rect.x1), int(rect.y1))


def _is_small_rect(rect: fitz.Rect) -> bool:
    width = max(0.0, rect.width)
    height = max(0.0, rect.height)
    if width < _MIN_IMAGE_WIDTH or height < _MIN_IMAGE_HEIGHT:
        return True
    return width * height < _MIN_IMAGE_AREA


def _extract_tables_from_page(page: pdfplumber.page.Page) -> list[fitz.Rect]:
    tables: list[fitz.Rect] = []
    for table in page.find_tables():
        rect = fitz.Rect(*table.bbox)
        if not _is_small_rect(rect):
            tables.append(rect)
    return tables


def _line_overlaps_tables(line_rect: fitz.Rect, table_rects: list[fitz.Rect]) -> bool:
    return any(line_rect.intersects(table_rect) for table_rect in table_rects)


def _read_page(page: fitz.Page, with_images: bool) -> _PageContent:
    """Lit toutes les lignes de texte de la page, et ses images si demandé."""
    lines: list[_TextLine] = []
    for block in page.get_text("dict", clip=page.rect).get("blocks", []):
        if block.get("type", 0) != 0:
            continue
        for line in block.get("lines", []):
            if line.get("bbox") is None:
                continue
            text = " ".join(span.get("text", "") for span in line.get("spans", [])).strip()
            cleaned = _clean_extracted_text(text)
            if cleaned:
                lines.append(_TextLine(fitz.Rect(*line["bbox"]), cleaned))
    images = []
    if with_images:
        for info in page.get_image_info(hashes=True):
            rect = fitz.Rect(*info["bbox"]) & page.rect
            if not rect.is_empty and not _is_small_rect(rect):
                images.append((rect, info["digest"]))
    return _PageContent(rect=fitz.Rect(page.rect), lines=lines, images=images)


def _render_page(page: fitz.Page, content: _PageContent) -> str:
    """Texte de la page dans l'ordre de lecture, images et tableaux compris."""
    items: list[tuple[fitz.Rect, str]] = [
        (line.rect, line.text)
        for line in content.lines
        if not _line_overlaps_tables(line.rect, content.tables)
    ]
    seen_rects: set[tuple[int, int, int, int]] = set()
    for rect in [rect for rect, _ in content.images] + content.tables:
        if _rect_key(rect) in seen_rects:
            continue
        seen_rects.add(_rect_key(rect))
        items.append((rect, ""))

    parts = []
    for row in _rows(items, lambda item: item[0]):
        for rect, text in row:
            part = text or _extract_visual_block(page, rect)
            if part:
                parts.append(part)
    return "\n".join(parts).strip()


def _ocr_page_content(text: str) -> _PageContent:
    """
    Page lue par OCR, sans positions : les trois premières et les trois
    dernières lignes sont placées dans les marges, le reste au milieu.
    """
    texts = [line.strip() for line in text.splitlines() if line.strip()]
    count = len(texts)
    lines = []
    for i, line in enumerate(texts):
        if i < 3:
            y = 30.0 * i
        elif count - i <= 3:
            y = 1000.0 - 30.0 * (count - i)
        else:
            y = 100.0 + 800.0 * i / count
        lines.append(_TextLine(fitz.Rect(0, y, 100, y + 5), line))
    return _PageContent(rect=fitz.Rect(0, 0, 100, 1000), lines=lines)


def extract_text_from_pdf(pdf_path: str,
                          use_ocr: bool = False,
                          skip_first_page: bool = True,
                          header_ratio: float = 0.10,
                          footer_ratio: float = 0.10,
                          detect_visuals: bool = False,
                          detect_tables: bool = True) -> str:
    """
    Extrait le texte utile :
      - ignore la 1ère page (skip_first_page=True)
      - retire les en-têtes, pieds de page et numéros de page. ``header_ratio`` et
        ``footer_ratio`` disent dans quelle part de la page les chercher ; le reste
        du texte de ces marges est gardé.
    """
    if use_ocr:
        contents = [
            _ocr_page_content(
                _clean_extracted_text(pytesseract.image_to_string(img, lang="fra+eng"))
            )
            for img in convert_from_path(pdf_path)
        ]
        _drop_page_furniture(contents, header_ratio, footer_ratio)
        texts = [
            "\n".join(line.text for line in content.lines)
            for content in contents[1 if skip_first_page else 0:]
        ]
        return _strip_explanation_sections("\n".join(texts))

    # Extraction native via PyMuPDF
    texts = []
    with fitz.open(pdf_path) as doc:
        start_idx = 1 if skip_first_page else 0
        contents = [_read_page(page, detect_visuals) for page in doc]
        if detect_visuals and detect_tables:
            with pdfplumber.open(pdf_path) as plumber_doc:
                for i in range(start_idx, doc.page_count):
                    contents[i].tables = _extract_tables_from_page(plumber_doc.pages[i])
        _drop_page_furniture(contents, header_ratio, footer_ratio)
        _drop_repeated_visuals(contents, header_ratio, footer_ratio)

        for i in range(start_idx, doc.page_count):
            page = doc[i]
            page_txt = _render_page(page, contents[i])

            if _is_garbled_text(page_txt):
                ys = [y for line in contents[i].lines for y in (line.rect.y0, line.rect.y1)]
                clip = fitz.Rect(page.rect.x0, min(ys), page.rect.x1, max(ys)) if ys else page.rect
                page_txt = _clean_extracted_text(_extract_page_ocr_text(page, clip & page.rect))

            if page_txt:
                texts.append(page_txt)

    return _strip_explanation_sections("\n".join(texts))

# --------------------------- Parsing des questions ---------------------------

# --- Helpers: segmentation & parsing ---

_NEWQ_RE = re.compile(r'(?im)^\s*NEW\s+QUESTION\s+(\d+)\b')  # ancre prioritaire
_QUESTION_RE = re.compile(r'(?im)^\s*QUESTION\s*\d+\b')
_NUMBERED_Q_RE = re.compile(r'(?m)^\s*\d+\s*[.)]\s+\S')
# A. / B) / c. ... ; « e.g. » et « i.e. » en début de ligne ne sont pas des choix
_OPT_RE  = re.compile(r'^\s*(?!e\.\s?g\.|i\.\s?e\.)([A-Oa-o])[.)]\s*(.+)$')
_BARE_OPT_RE = re.compile(r'^\s*([A-O])[.)]\s*$')            # « A. » seul, texte à la ligne suivante
_EMBEDDED_Q_RE = re.compile(r'(?im)^\s*(?:NEW\s+QUESTION\s+\d+|QUESTION\s*\d+)\b')

# « B », « BD », « B, D », « B and D »
_LETTERS = r'[A-O](?:[ \t]*(?:[,;/&]|[aA][nN][dD]\b)?[ \t]*[A-O])*'
_ANSWER_LINE_RE = re.compile(r'^\s*(?:Correct\s+)?Answers?\s*:\s*(.*)$', re.I)
_ANSWER_LETTERS_RE = re.compile(rf'^\(?({_LETTERS})(?![A-Za-z0-9])')
_ANSWER_ONLY_LETTERS_RE = re.compile(rf'^\(?({_LETTERS})\)?\.?$', re.I)
_ANSWER_TF_RE = re.compile(r'^(True|False)\b', re.I)
# « Answer: BD » collé derrière un autre texte. La valeur doit être une vraie
# réponse, pour ne pas couper une phrase qui contient « Answer: ».
_GLUED_ANSWER_RE = re.compile(
    rf'(?<=\S)(?<!Correct)(?<!CORRECT)[ \t]*(?:(?:Correct|CORRECT)[ \t]+)?(?:Answer|ANSWER)s?[ \t]*:[ \t]*'
    rf'(?=(?:{_LETTERS}|True|False|TRUE|FALSE)[ \t]*\.?[ \t]*(?:$|(?:Explanation|Reference)s?\b))',
    re.M,
)
_GLUED_QUESTION_RE = re.compile(r'(?<=\S)[ \t]*(?=\bNEW QUESTION \d+\b)')
_SECTION_RE = re.compile(
    r'^\s*(Explanations?(?:\s*/\s*References?)?|References?)\s*(?:(:)|$)', re.I
)


def _is_option(line: str) -> bool:
    return bool(_OPT_RE.match(line) or _BARE_OPT_RE.match(line))


def _option_letter(line: str) -> str | None:
    match = _OPT_RE.match(line) or _BARE_OPT_RE.match(line)
    return match.group(1).upper() if match else None


def _parse_answer(raw: str) -> set[str]:
    """« B, D » -> {B, D} ; « B. Because dogs... » -> {B} ; « True » -> {TRUE}."""
    raw = raw.strip()
    match = _ANSWER_TF_RE.match(raw)
    if match:
        return {match.group(1).upper()}
    match = _ANSWER_LETTERS_RE.match(raw) or _ANSWER_ONLY_LETTERS_RE.match(raw)
    if not match:
        return set()
    return set(re.sub(r'(?i)and|[^A-O]', '', match.group(1)).upper())


def _take_answer(lines: list[str]) -> tuple[set[str], list[str], bool, list[str]]:
    """
    Sort la réponse des lignes d'une question.

    Renvoie (bonnes lettres, lignes de la question, réponse avant les choix,
    lignes d'une autre question). Ce qui suit la réponse est de l'explication et
    n'est pas gardé, sauf si c'est une question entière dont le titre manque.
    """
    index = next((i for i, l in enumerate(lines) if _ANSWER_LINE_RE.match(l)), None)
    if index is None:
        return set(), lines, False, []
    raw = _ANSWER_LINE_RE.match(lines[index]).group(1).strip()
    after = [l for l in lines[index + 1:] if l.strip()]
    # Valeur placée ou continuée sur la ligne suivante
    while after and (not raw or raw.endswith(",")):
        following = after[0].strip()
        if not (_ANSWER_ONLY_LETTERS_RE.match(following) or _ANSWER_TF_RE.match(following)):
            break
        raw = f"{raw} {after.pop(0).strip()}".strip()
    before = [l for l in lines[:index] if l.strip()]
    if any(_is_option(l) for l in before):
        letters = {_option_letter(l) for l in after}
        untitled = {"A", "B"} <= letters and any(_ANSWER_LINE_RE.match(l) for l in after)
        return _parse_answer(raw), before, False, after if untitled else []
    if any(_is_option(l) for l in after):
        rest = [l for l in after if not _ANSWER_LINE_RE.match(l)]
        return _parse_answer(raw), before + rest, True, []
    return _parse_answer(raw), before or after, False, []


def analyze_question_markers(text: str) -> dict:
    """Pré-analyse : compte les marqueurs de questions pour estimer le total."""
    counts = {
        "new_question": len(_NEWQ_RE.findall(text)),
        "question_label": len(_QUESTION_RE.findall(text)),
        "numbered": len(_NUMBERED_Q_RE.findall(text)),
    }
    method = "unknown"
    total_expected = 0
    for key in ("new_question", "question_label", "numbered"):
        if counts[key] > 0:
            method = key
            total_expected = counts[key]
            break
    return {"counts": counts, "method": method, "total_expected": total_expected}

def _split_blocks(text: str) -> list[tuple[str, str]]:
    """
    Segmente en priorité sur 'NEW QUESTION X'.
    Retourne une liste [(numéro_ou_none, bloc_texte_sans_en-tête), ...]
    Repli: si aucune 'NEW QUESTION', on segmente sur 'QUESTION n' ou 'n.' (moins fiable).
    """
    # 1) Split prioritaire NEW QUESTION X
    parts = re.split(r'(?i)\bNEW\s+QUESTION\s+(\d+)\b', text)
    blocks = []
    if len(parts) > 1:
        # parts = [avant, num1, bloc1, num2, bloc2, ...]
        it = iter(parts[1:])
        for num, blk in zip(it, it):
            blocks.append((num.strip(), blk.strip()))
    else:
        # 2) Repli (legacy)
        # Avec des titres « QUESTION n », une liste « 1. 2. 3. » fait partie de la
        # question ; et « 10.0.0.1 » n'est jamais un numéro de question.
        marker = r'\s*QUESTION\s*\d+' if _QUESTION_RE.search(text) else r'\d+\.(?!\d)'
        raw_blocks = re.split(rf'(?:^|\n)(?:{marker})\s*', text, flags=re.I)
        for blk in raw_blocks:
            blk = (blk or "").strip()
            if blk:
                blocks.append((None, blk))
    return blocks

def _split_embedded_blocks(block: str) -> list[str]:
    matches = list(_EMBEDDED_Q_RE.finditer(block))
    if not matches:
        return [block]
    starts = [m.start() for m in matches]
    if starts[0] != 0:
        starts.insert(0, 0)
    segments = []
    for idx, start in enumerate(starts):
        end = starts[idx + 1] if idx + 1 < len(starts) else len(block)
        seg = block[start:end].strip()
        if seg:
            segments.append(seg)
    return segments


def _strip_leading_marker(block: str) -> str:
    lines = block.splitlines()
    if lines and _EMBEDDED_Q_RE.match(lines[0]):
        cleaned = re.sub(r'(?i)^\s*(NEW\s+QUESTION\s+\d+|QUESTION\s*\d+)\b[:\s-]*', "", lines[0]).strip()
        if cleaned:
            lines[0] = cleaned
        else:
            lines = lines[1:]
    return "\n".join(lines).strip()


def _normalize_html_quotes(value: str) -> str:
    return value.replace('\\"', '"').replace("\\'", "'")


def _normalize_answer_text(value: str) -> str:
    return re.sub(r'[^a-z]+', ' ', value.lower()).strip()


def _is_mastered_not_mastered(answers: list[dict]) -> bool:
    if len(answers) != 2:
        return False
    normalized = {
        _normalize_answer_text(ans.get("value") or ans.get("text") or "")
        for ans in answers
    }
    return normalized == {"mastered", "not mastered"}

# --- Fonction principale: détecter les questions ---

def detect_questions(text: str, module_id: int, analysis: Optional[dict] = None) -> dict:
    """
    Parse le texte en questions/réponses.
    Priorités :
      - segmentation par 'NEW QUESTION X'
      - retire les sections 'Explanation' / 'Reference'
      - RÈGLE SPÉCIALE : HOTSPOT / DRAG DROP
          * nature = matching (4) / drag-n-drop (5)
          * importées SANS réponses (on ignore A./B./... et 'Answer:')
      - Pour les autres questions : au moins 2 réponses
    Une question anormale va dans ``set_aside`` avec ses raisons, jamais dans
    ``questions``.
    """
    questions = []
    set_aside = []
    text = _strip_explanation_sections(text)
    if analysis is None:
        analysis = analyze_question_markers(text)

    def add(question: dict, parsing_issues: list[str]) -> None:
        reasons = parsing_issues + find_question_issues(question)
        if reasons:
            set_aside.append({"question": question, "reasons": reasons})
        else:
            questions.append(question)

    for qnum, raw_block in _split_blocks(text):
        for embedded_block in _split_embedded_blocks(raw_block):
            block = _strip_leading_marker(embedded_block)

            # Sort la/les réponses correctes (Answer: ...) et garde les lignes utiles
            correct_tokens, lines, answer_first, untitled = _take_answer(block.splitlines())
            if untitled:
                set_aside.append({
                    "question": {"text": "\n".join(untitled), "answers": []},
                    "reasons": ["question sans titre, trouvée après la réponse d'une autre"],
                })
            lines = [l.rstrip() for l in lines if l.strip()]
            issues = ["la réponse est écrite avant les choix"] if answer_first else []
            if not lines:
                continue

            # Détection HOTSPOT / DRAG DROP
            special_nature = None
            first_line = lines[0]
            if re.match(r'^\s*HOTSPOT\b', first_line, re.I):
                special_nature = "matching"  # type 4
                # retire la ligne 'HOTSPOT ...'
                lines = lines[1:]
            elif re.match(r'^\s*DRAG\s*DROP\b', first_line, re.I):
                special_nature = "drag-n-drop"  # type 5
                # retire la ligne 'DRAG DROP ...'
                lines = lines[1:]

            # Certains dumps ont une ligne "- (Topic ...)" juste après
            if lines and re.match(r'^\s*[-–—]\s*\(.*?\)\s*$', lines[0]):
                lines = lines[1:]

            # Cherche le premier choix A./B)/... pour borner l'énoncé
            first_opt_idx = None
            for i, l in enumerate(lines):
                if _is_option(l):
                    first_opt_idx = i
                    break

            # Cas spécial HOTSPOT / DRAG DROP : on ignore toutes les réponses
            if special_nature:
                # Énoncé = tout avant les options (si présentes), sinon toutes les lignes
                if first_opt_idx is not None:
                    core_lines = lines[:first_opt_idx]
                else:
                    core_lines = lines
                question_text = " ".join(core_lines).strip()
                if not question_text:
                    continue
                add({
                    "context": "",
                    "text": question_text,
                    "scenario": "no",
                    "level": "medium",
                    "nature": special_nature,  # 'matching' ou 'drag-n-drop'
                    "answers": []              # toujours vide
                }, [])
                continue

            # --------- cas "classiques" (QCM / True-False) ----------
            answers = []
            nature = "qcm"

            if first_opt_idx is None:
                # Heuristique True/False
                has_tf_hint = any(re.search(r'\b(True|False)\b', ln, re.I) for ln in lines)
                if has_tf_hint or (correct_tokens and correct_tokens.issubset({"TRUE", "FALSE"})):
                    nature = "truefalse"
                    question_text = " ".join(lines).strip()
                    answers = [
                        {"value": "True",  "target": None, "isok": 1 if "TRUE" in correct_tokens else 0},
                        {"value": "False", "target": None, "isok": 1 if "FALSE" in correct_tokens else 0},
                    ]
                else:
                    question_text = " ".join(lines).strip()
                    answers = []
            else:
                # Énoncé
                question_text = " ".join(lines[:first_opt_idx]).strip()
                # Réponses multi-lignes : [lettre, morceaux de texte]
                choices: list[tuple[str, list[str]]] = []
                for l in lines[first_opt_idx:]:
                    letter = _option_letter(l)
                    if letter:
                        m = _OPT_RE.match(l)
                        choices.append((letter, [m.group(2).strip()] if m else []))
                    else:
                        choices[-1][1].append(l.strip())

                for letter, parts in choices:
                    value = " ".join(parts).replace("*", "").replace("(Correct)", "").strip()
                    if value:
                        answers.append({
                            "value": value,
                            "target": None,
                            "isok": 1 if letter in correct_tokens else 0,
                        })
                    else:
                        issues.append(f"choix {letter} vide")

                # Lettres manquantes ou en double : choix perdus, ou de deux questions
                letters = [letter for letter, _ in choices]
                if sorted(letters) != [chr(ord("A") + i) for i in range(len(letters))]:
                    issues.append(f"suite des choix anormale : {', '.join(letters)}")
                unknown = sorted(correct_tokens - set(letters))
                if unknown:
                    issues.append(f"bonne réponse sans choix correspondant : {', '.join(unknown)}")

            if nature == "qcm" and _is_mastered_not_mastered(answers):
                nature = "drag-n-drop"
                answers = []
                issues = []

            add({
                "context": "",
                "text": question_text,
                "scenario": "no",
                "level": "medium",
                "nature": nature,
                "answers": answers
            }, issues)

    extracted_count = len(questions)
    expected_count = analysis.get("total_expected") or extracted_count + len(set_aside)
    # Une question mise de côté est signalée : elle ne compte pas comme perdue.
    gap = expected_count - extracted_count - len(set_aside)
    report = {
        "expected_questions": expected_count,
        "extracted_questions": extracted_count,
        "gap": gap,
        "method": analysis.get("method"),
        "marker_counts": analysis.get("counts", {}),
        "questions_without_answers": sum(1 for q in questions if not q.get("answers")),
        "set_aside_questions": len(set_aside),
    }

    return {
        "module_id": module_id,
        "questions": questions,
        "set_aside": set_aside,
        "analysis": report,
    }

# ---------------------- Routes optionnelles (Blueprint) ----------------------

@routes_pdf.route("/upload-pdf", methods=["POST"])
def upload_pdf_route():
    module_id = request.form.get("module_id")
    try:
        module_id = int(module_id) if module_id is not None else None
    except ValueError:
        return jsonify({"status": "error", "message": "module_id invalide"}), 400

    file = request.files.get("file")
    if not file:
        return jsonify({"status": "error", "message": "Aucun fichier envoyé"}), 400

    filename = os.path.basename(file.filename or "upload.pdf")
    if _is_file_imported(filename):
        return jsonify(
            {"status": "already_imported", "message": "Fichier déjà importé"}
        ), 200
    save_path = os.path.join(UPLOAD_DIR, filename)
    file.save(save_path)

    text = extract_text_from_pdf(
        save_path,
        use_ocr=False,
        skip_first_page=False,
        header_ratio=0.10,
        footer_ratio=0.10,
        detect_visuals=True,
    )
    data = detect_questions(text, module_id)
    data["source_filename"] = filename
    session_id = str(uuid.uuid4())

    tmp_json = os.path.join(UPLOAD_DIR, f"{session_id}.json")
    with open(tmp_json, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    return jsonify({"status": "ok", "session_id": session_id, "json_data": data})

@routes_pdf.route("/import-questions", methods=["POST"])
def import_questions_route():
    session_id = request.form.get("session_id")
    tmp_json = os.path.join(UPLOAD_DIR, f"{session_id}.json")
    if not os.path.exists(tmp_json):
        return jsonify({"status": "error", "message": "Session introuvable"}), 400

    with open(tmp_json, "r", encoding="utf-8") as f:
        data = json.load(f)

    source_filename = data.get("source_filename")
    if source_filename and _is_file_imported(source_filename):
        return jsonify({"status": "error", "message": "Fichier déjà importé"}), 400

    NATURE_MAP = {"qcm": 1, "truefalse": 2, "matching": 4, "drag-n-drop": 5}
    q_imported = 0
    q_skipped = 0
    a_imported = 0
    accepted, rejected = split_questions(data.get("questions", []))
    set_aside = data.get("set_aside", []) + rejected

    conn = db_conn()
    try:
        cur = conn.cursor()
        for q in accepted:
            q_text = (q.get("text") or "").strip()
            q_text = _normalize_html_quotes(q_text)
            q_level = int(q.get("level") or 1)
            q_nature = NATURE_MAP.get((q.get("nature") or "qcm").lower(), 1)
            answers = q.get("answers") or []
            maxr = max(2, min(15, len(answers))) if answers else 2

            descr_parts = []
            if q.get("scenario"):
                descr_parts.append(f"[scenario]={q['scenario']}")
            if q.get("context"):
                descr_parts.append(str(q["context"]))
            q_descr = "\n".join(descr_parts) if descr_parts else None

            try:
                cur.execute(
                    """
                    INSERT INTO questions (text, level, descr, nature, maxr, module, src_file, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
                    """,
                    (
                        q_text,
                        q_level,
                        q_descr,
                        q_nature,
                        maxr,
                        data["module_id"],
                        source_filename,
                    ),
                )
                question_id = cur.lastrowid
                q_imported += 1
            except mysql.connector.Error as err:
                if err.errno != 1062:
                    raise
                q_skipped += 1
                try:
                    cur.execute(
                        "SELECT id, module, src_file FROM questions WHERE text = %s LIMIT 1",
                        (q_text,),
                    )
                    row = cur.fetchone()
                    if row:
                        existing_id, existing_module, existing_src_file = row
                        if (existing_module != data["module_id"]) or (
                            existing_src_file != source_filename
                        ):
                            cur.execute(
                                "UPDATE questions SET module = %s, src_file = %s WHERE id = %s",
                                (data["module_id"], source_filename, existing_id),
                            )
                except Exception:
                    pass
                continue

            for ans in answers:
                raw_val = (ans.get("value") or ans.get("text") or "").strip()
                raw_val = _normalize_html_quotes(raw_val)
                if not raw_val:
                    continue

                a_json = encode_answer({**ans, "value": raw_val})
                isok = 1 if int(ans.get("isok") or 0) == 1 else 0

                cur.execute("INSERT INTO answers (text) VALUES (%s)", (a_json,))
                answer_id = cur.lastrowid
                a_imported += 1

                cur.execute(
                    "INSERT INTO quest_ans (isok, question, answer) VALUES (%s, %s, %s)",
                    (isok, question_id, answer_id),
                )

        conn.commit()
        if source_filename:
            _record_file_imported(source_filename, data.get("module_id"))
    except Exception as e:
        conn.rollback()
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        try:
            cur.close()
        except Exception:
            pass
        conn.close()

    return jsonify(
        {
            "status": "ok",
            "imported_questions": q_imported,
            "skipped_questions": q_skipped,
            "imported_answers": a_imported,
            "set_aside_questions": len(set_aside),
            "set_aside": set_aside,
        }
    )
