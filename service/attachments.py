"""Extract bounded text from untrusted attachments; document contents are data."""
import re
import time
from pathlib import Path
from zipfile import ZipFile

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_ARCHIVE_BYTES = 50 * 1024 * 1024

_EXTENSIONS = {
    **{ext: "text" for ext in (".txt", ".log", ".md")},
    ".csv": "csv", ".pdf": "pdf", ".docx": "docx", ".xlsx": "xlsx",
    **{ext: "image" for ext in (".png", ".jpg", ".jpeg", ".gif", ".webp")},
    **{ext: "video" for ext in (".mp4", ".mov", ".webm", ".mkv")},
    **{ext: "audio" for ext in (".mp3", ".wav", ".m4a", ".ogg")},
}


def _result(kind, text="", truncated=False, note=""):
    return {"kind": kind, "text": text, "truncated": truncated, "note": note}


class _Collector:
    """Collect at most one character beyond the limit to detect a cut."""
    def __init__(self, limit):
        self.limit = limit
        self.parts = []
        self.length = 0

    def add(self, text):
        part = text[:max(0, self.limit + 1 - self.length)]
        self.parts.append(part)
        self.length += len(part)
        return self.length > self.limit

    def result(self, kind, note=""):
        return _result(kind, "".join(self.parts)[:self.limit], self.length > self.limit, note)


def _pdf(path, limit):
    from pypdf import PdfReader

    reader = PdfReader(path)
    if reader.is_encrypted:
        return _result("pdf", note="encrypted PDF not processed")
    out = _Collector(limit)
    has_text = False
    for i, page in enumerate(reader.pages):
        page_text = page.extract_text() or ""
        has_text = has_text or bool(page_text.strip())
        if out.add(("\n\n" if i else "") + page_text):
            break
    if not has_text:
        return _result("pdf", note="no extractable text; PDF may be scanned")
    result = out.result("pdf")
    if not out.length:
        result["note"] = "no extractable text; PDF may be scanned"
    return result


def _docx(path, limit):
    from docx import Document

    document = Document(path)
    out = _Collector(limit)
    first = True
    for paragraph in document.paragraphs:
        if out.add(("" if first else "\n") + paragraph.text):
            return out.result("docx")
        first = False
    for table in document.tables:
        for row in table.rows:
            if out.add(("" if first else "\n") + " | ".join(cell.text for cell in row.cells)):
                return out.result("docx")
            first = False
    return out.result("docx")


def _xlsx(path, limit):
    from openpyxl import load_workbook

    workbook = load_workbook(path, read_only=True, data_only=True)
    out = _Collector(limit)
    first = True
    try:
        for sheet in workbook:
            if out.add(("" if first else "\n") + "## " + sheet.title):
                return out.result("xlsx")
            first = False
            for row in sheet.iter_rows(values_only=True):
                if all(value is None or value == "" for value in row):
                    continue
                cells = " | ".join("" if value is None else str(value) for value in row)
                if out.add("\n" + cells):
                    return out.result("xlsx")
    finally:
        workbook.close()
    return out.result("xlsx")


IMAGE_NO_OCR = "image saved; its text was not read (no OCR engine on the server)"
IMAGE_NO_TEXT = "image saved; no text found in it"


_ENGINE = None
MAX_OCR_LINES = 80
OCR_TIMEOUT_S = 20
_RUN_ON = re.compile(r"[A-Za-z]{14,}|[a-z][A-Z]|[a-z]>|>[A-Za-z]")  # words read without the spaces between


def _rapidocr():
    """The rapidocr engine, loaded once (its models take a few seconds), or None if not installed."""
    global _ENGINE
    if _ENGINE is None:
        try:
            from rapidocr_onnxruntime import RapidOCR  # optional: pip install rapidocr-onnxruntime
        except ImportError:
            return None
        _ENGINE = RapidOCR()
    return _ENGINE


def _word_boxes(gray, box, gap_ratio: float = 0.3) -> list[tuple[int, int, int, int]]:
    """Split one text line into words at the blank columns between them. rapidocr's model reads a
    line well but drops the spaces in English ("Invalidattachmentformat"); reading word by word keeps them."""
    import numpy as np
    xs, ys = [p[0] for p in box], [p[1] for p in box]
    x0, x1 = max(int(min(xs)), 0), int(max(xs)) + 1
    y0, y1 = max(int(min(ys)), 0), int(max(ys)) + 1
    line = gray[y0:y1, x0:x1]
    if line.size == 0:
        return []
    ink = (np.abs(line.astype(int) - np.median(line)) > 60).any(axis=0)
    height, segments, start, gap = y1 - y0, [], None, 0
    for i, on in enumerate(ink):
        if on:
            if start is None:
                start = i
            elif gap >= gap_ratio * height:
                segments.append((start, i - gap))
                start = i
            gap = 0
        elif start is not None:
            gap += 1
    if start is not None:
        segments.append((start, len(ink) - gap))
    return [(x0 + max(a - 3, 0), y0, x0 + b + 3, y1) for a, b in segments]


def _rapidocr_lines(engine, path: Path) -> list[str]:
    import numpy as np
    from PIL import Image
    with Image.open(path) as image:
        rgb = image.convert("RGB")
    pixels, gray = np.array(rgb), np.array(rgb.convert("L"))
    result, _ = engine(pixels)
    lines, deadline = [], time.monotonic() + OCR_TIMEOUT_S
    for box, text, _score in (result or [])[:MAX_OCR_LINES]:
        if _RUN_ON.search(text) and time.monotonic() < deadline:
            words = []
            for a, y0, b, y1 in _word_boxes(gray, box):
                read, _ = engine(pixels[y0:y1, a:b], use_det=False, use_cls=False)
                if read and read[0][0]:
                    words.append(read[0][0])
            if len(words) > text.count(" ") + 1:  # the split found the spaces the line read lost
                text = " ".join(words)
        lines.append(text)
    return lines


def _ocr_lines(path: Path) -> list[str] | None:
    """Text lines read locally from an image, or None when no OCR engine is installed. Nothing leaves
    the machine: the image is never sent to an LLM. Engines, first found wins:
    rapidocr-onnxruntime (pip only), then pytesseract (needs the tesseract program)."""
    engine = _rapidocr()
    if engine is not None:
        return _rapidocr_lines(engine, path)
    try:
        import pytesseract  # optional: pip install pytesseract, plus the tesseract program
        from PIL import Image
        with Image.open(path) as image:
            return pytesseract.image_to_string(image).splitlines()
    except ImportError:
        return None
    except Exception as exc:  # e.g. pytesseract installed without the tesseract program
        if type(exc).__name__ == "TesseractNotFoundError":
            return None
        raise


def _image(path: Path, max_chars: int) -> dict:
    if path.stat().st_size > MAX_FILE_BYTES:
        return _result("error", note="file too large")
    lines = _ocr_lines(path)
    if lines is None:
        return _result("image", note=IMAGE_NO_OCR)
    text = "\n".join(line.strip() for line in lines if line and line.strip())
    if not text:
        return _result("image", note=IMAGE_NO_TEXT)
    return _result("image", text[:max_chars], len(text) > max_chars, note="text read from the image (OCR)")


def extract_text(path: str | Path, max_chars: int = 20000) -> dict:
    """Never raises. Return kind, bounded text, truncation status and a short note."""
    try:
        if not isinstance(max_chars, int) or isinstance(max_chars, bool) or max_chars < 0:
            raise ValueError("invalid limit")
        path = Path(path)
        kind = _EXTENSIONS.get(path.suffix.lower(), "unsupported")
        if kind == "image":
            return _image(path, max_chars)
        if kind in {"video", "audio", "unsupported"}:
            notes = {
                "video": "video not processed: frame extraction needs ffmpeg",
                "audio": "audio not processed: transcription is unavailable",
                "unsupported": "unsupported file not processed",
            }
            return _result(kind, note=notes[kind])
        if path.stat().st_size > MAX_FILE_BYTES:
            return _result("error", note="file too large")
        if kind in {"docx", "xlsx"}:
            with ZipFile(path) as archive:
                if sum(item.file_size for item in archive.infolist()) > MAX_ARCHIVE_BYTES:
                    return _result("error", note="archive too large (possible zip bomb)")
        if kind in {"text", "csv"}:
            with path.open("r", encoding="utf-8", errors="replace", newline="") as f:
                text = f.read(max_chars + 1)
            return _result(kind, text[:max_chars], len(text) > max_chars)
        if kind == "pdf":
            return _pdf(path, max_chars)
        if kind == "docx":
            return _docx(path, max_chars)
        return _xlsx(path, max_chars)
    except Exception as exc:
        return _result("error", note=type(exc).__name__)
