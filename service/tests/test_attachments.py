import sys; from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from attachments import extract_text

import zipfile
import pytest
import attachments


def make_pdf(path, content):
    stream = content.encode("ascii")
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
               b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    data = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f"{number} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(data)
    data.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        data.extend(f"{offset:010d} 00000 n \n".encode())
    data.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    path.write_bytes(data)


@pytest.mark.parametrize("suffix,kind", [(".TXT", "text"), (".csv", "csv")])
def test_text_and_csv(tmp_path, suffix, kind):
    path = tmp_path / ("example" + suffix)
    path.write_bytes(b"hello,world\r\ninvalid:\xff\n")
    assert extract_text(path) == {"kind": kind, "text": "hello,world\r\ninvalid:\ufffd\n", "truncated": False, "note": ""}


def test_docx_paragraphs_then_table(tmp_path):
    docx = pytest.importorskip("docx")
    doc = docx.Document()
    doc.add_paragraph("Hello support")
    table = doc.add_table(rows=2, cols=2)
    for cell, value in zip((cell for row in table.rows for cell in row.cells), ("a", "b", "c", "d")):
        cell.text = value
    path = tmp_path / "example.docx"
    doc.save(path)
    assert extract_text(path)["text"] == "Hello support\na | b\nc | d"


def test_xlsx_sheets_rows_and_numbers(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Sheet"
    sheet.append(["a", "b"])
    sheet.append([None, None])
    sheet.append(["calculated", 42])
    workbook.create_sheet("Second").append(["c", "d"])
    path = tmp_path / "example.xlsx"
    workbook.save(path)
    assert extract_text(path)["text"] == "## Sheet\na | b\ncalculated | 42\n## Second\nc | d"


def test_pdf_text_and_empty_page(tmp_path):
    pytest.importorskip("pypdf")
    path = tmp_path / "example.pdf"
    make_pdf(path, "BT /F1 12 Tf 72 200 Td (Hello support) Tj ET")
    result = extract_text(path)
    assert result["kind"] == "pdf" and "Hello support" in result["text"]
    make_pdf(path, "")
    result = extract_text(path)
    assert result["kind"] == "pdf" and result["text"] == "" and result["note"]


def test_limit_and_exact_boundary(tmp_path):
    path = tmp_path / "example.txt"
    path.write_text("x" * 51, encoding="utf-8")
    result = extract_text(path, max_chars=50)
    assert result["text"] == "x" * 50 and result["truncated"] is True
    path.write_text("x" * 50, encoding="utf-8")
    assert extract_text(path, max_chars=50)["truncated"] is False


@pytest.mark.parametrize("extension,kind", [(".mp4", "video"), (".mp3", "audio"), (".xyz", "unsupported")])
def test_unprocessed_files_are_not_opened(tmp_path, extension, kind):
    result = extract_text(tmp_path / ("missing" + extension))
    assert result["kind"] == kind and result["text"] == "" and "not processed" in result["note"]


def test_image_without_an_ocr_engine_says_so(tmp_path, monkeypatch):
    import attachments
    monkeypatch.setattr(attachments, "_ocr_lines", lambda path: None)
    path = tmp_path / "shot.png"
    path.write_bytes(b"not really a png")
    result = extract_text(path)
    assert result["kind"] == "image" and result["text"] == "" and result["note"] == attachments.IMAGE_NO_OCR


@pytest.mark.parametrize("extension,module", [(".pdf", "pypdf"), (".docx", "docx"), (".xlsx", "openpyxl")])
def test_corrupt_file(tmp_path, extension, module):
    pytest.importorskip(module)
    path = tmp_path / ("broken" + extension)
    path.write_bytes(b"not a document")
    result = extract_text(path)
    assert result["kind"] == "error" and result["text"] == ""
    assert result["note"].isidentifier()


def test_missing_file(tmp_path):
    result = extract_text(tmp_path / "missing.txt")
    assert result["kind"] == "error" and result["note"] == "FileNotFoundError"


def test_oversized_archive(tmp_path, monkeypatch):
    monkeypatch.setattr(attachments, "MAX_ARCHIVE_BYTES", 100)
    path = tmp_path / "bomb.docx"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("large", b"0" * 101)
    result = extract_text(path)
    assert result["kind"] == "error" and result["note"] == "archive too large (possible zip bomb)"


def test_oversized_file(tmp_path):
    path = tmp_path / "large.txt"
    with path.open("wb") as f:
        f.truncate(attachments.MAX_FILE_BYTES + 1)
    result = extract_text(path)
    assert result["kind"] == "error" and result["note"] == "file too large"


def test_real_ocr_keeps_the_spaces_between_words(tmp_path):
    pytest.importorskip("rapidocr_onnxruntime")
    from PIL import Image, ImageDraw, ImageFont
    try:
        font = ImageFont.truetype("arial.ttf", 28)
    except OSError:
        pytest.skip("no Arial font on this machine")
    image = Image.new("RGB", (800, 140), "white")
    draw = ImageDraw.Draw(image)
    draw.text((20, 20), "Error: Invalid attachment format", fill="black", font=font)
    draw.text((20, 80), "Order WP-1234 could not be saved", fill="black", font=font)
    path = tmp_path / "shot.png"
    image.save(path)
    result = extract_text(path)
    assert result["kind"] == "image"
    assert "Invalid attachment format" in result["text"] and "could not be saved" in result["text"]
