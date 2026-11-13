"""T22 阶段 1 验收:应用端附件解析(编码归一 + PDF/DOCX/XLSX 抽文本)。

覆盖三类用户可见故障:
  1. GBK 中文附件被当 UTF-8 读成乱码(阶段 0 实测 `��Ŀ����:����`);
  2. PDF / DOCX / XLSX 完全不可读;
  3. 不支持的格式静默成功——本卡要求必须回 `readable=False` + 人话原因。
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from mainspring_server import create_app
from mainspring_server import parsing as parsing_module
from mainspring_server.parsing import MAX_PARSED_CHARS, parse_upload

CN_TEXT = "项目代号:苍梧\n负责人:林岚\n预算:3,280,000 元\n"


def _make_pdf(text: str) -> bytes:
    """手搓最小合法单页 PDF(不引生成库):有文本层 / 无文本层两种都靠它。"""
    stream = f"BT /F1 14 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n".encode() + body + b"\nendobj\n"
    xref_at = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode() + b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    trailer = f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n"
    out += trailer.encode()
    return bytes(out)


def _make_docx(paragraphs: list[str], table: list[list[str]] | None = None) -> bytes:
    from io import BytesIO

    from docx import Document

    document = Document()
    for text in paragraphs:
        document.add_paragraph(text)
    if table:
        rows, cols = len(table), len(table[0])
        grid = document.add_table(rows=rows, cols=cols)
        for r, row in enumerate(table):
            for c, value in enumerate(row):
                grid.cell(r, c).text = value
    buffer = BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _make_xlsx(sheets: dict[str, list[list[object]]]) -> bytes:
    from io import BytesIO

    from openpyxl import Workbook

    workbook = Workbook()
    workbook.remove(workbook.active)
    for title, rows in sheets.items():
        sheet = workbook.create_sheet(title)
        for row in rows:
            sheet.append(row)
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


# ------------------------------------------------------------------ 编码探测


def test_utf8_text_parsed_as_utf8() -> None:
    parsed = parse_upload("说明.txt", CN_TEXT.encode("utf-8"))
    assert parsed.readable is True
    assert parsed.kind == "text"
    assert parsed.encoding == "utf-8"
    assert parsed.text == CN_TEXT.rstrip()


def test_gbk_text_decoded_without_mojibake() -> None:
    """阶段 0 的原始故障:GBK 中文被按 UTF-8 读成 `��Ŀ����`。"""
    parsed = parse_upload("说明.txt", CN_TEXT.encode("gbk"))
    assert parsed.readable is True
    assert parsed.encoding == "gb18030"
    assert "苍梧" in (parsed.text or "")
    assert "林岚" in (parsed.text or "")
    assert "\ufffd" not in (parsed.text or ""), "乱码替换符不该出现"


def test_utf16_bom_text_detected() -> None:
    parsed = parse_upload("notes.txt", CN_TEXT.encode("utf-16"))
    assert parsed.readable is True
    assert parsed.encoding == "utf-16"
    assert "苍梧" in (parsed.text or "")


def test_crlf_normalized_to_lf() -> None:
    parsed = parse_upload("a.txt", b"line1\r\nline2\r\n")
    assert parsed.text == "line1\nline2"


def test_empty_text_file_reports_reason() -> None:
    parsed = parse_upload("empty.txt", b"  \n\n")
    assert parsed.readable is False
    assert parsed.text is None
    assert parsed.reason is not None and "没有可解析" in parsed.reason


def test_binary_disguised_as_text_rejected() -> None:
    parsed = parse_upload("fake.txt", b"\x00\x01\x02\x03binary")
    assert parsed.readable is False
    assert parsed.reason is not None and "二进制" in parsed.reason


def test_undecodable_text_reports_encoding_failure() -> None:
    """既非 UTF-8 也不像 GB18030 的字节串:如实说编码识别失败。"""
    parsed = parse_upload("weird.txt", b"\x81\x30\xff\xfe\x81")
    assert parsed.readable is False
    assert parsed.reason is not None and "编码" in parsed.reason


# ------------------------------------------------------------------ 二进制文档


def test_pdf_text_layer_extracted() -> None:
    parsed = parse_upload("report.pdf", _make_pdf("MAINSPRING PDF NEEDLE 8848"))
    assert parsed.readable is True
    assert parsed.kind == "pdf"
    assert "NEEDLE 8848" in (parsed.text or "")
    assert (parsed.text or "").startswith("# 第 1 页")


def test_pdf_without_text_layer_reports_scanned_reason() -> None:
    parsed = parse_upload(
        "scan.pdf",
        _make_pdf(""),
    )
    assert parsed.readable is False
    assert parsed.reason is not None and "扫描件" in parsed.reason


def test_docx_paragraphs_and_tables_extracted() -> None:
    data = _make_docx(["项目背景", "第二段"], table=[["字段", "值"], ["预算", "3280000"]])
    parsed = parse_upload("方案.docx", data)
    assert parsed.readable is True
    assert parsed.kind == "docx"
    text = parsed.text or ""
    assert "项目背景" in text
    assert "预算\t3280000" in text


def test_xlsx_sheets_and_rows_extracted() -> None:
    data = _make_xlsx({"预算": [["项目", "金额"], ["苍梧", 3280000]], "备注": [["无"]]})
    parsed = parse_upload("表.xlsx", data)
    assert parsed.readable is True
    assert parsed.kind == "xlsx"
    text = parsed.text or ""
    assert "# sheet: 预算" in text
    assert "苍梧\t3280000" in text
    assert "# sheet: 备注" in text


def test_corrupted_pdf_reports_parser_error() -> None:
    parsed = parse_upload("broken.pdf", b"%PDF-1.4 not really a pdf")
    assert parsed.readable is False
    assert parsed.reason is not None and "解析失败" in parsed.reason


@pytest.mark.parametrize("name", ["old.doc", "old.xls", "deck.pptx", "photo.png", "pack.zip"])
def test_unsupported_suffixes_carry_actionable_reason(name: str) -> None:
    parsed = parse_upload(name, b"whatever")
    assert parsed.readable is False
    assert parsed.text is None
    assert parsed.reason and len(parsed.reason) > 8


def test_unknown_suffix_reports_supported_set() -> None:
    parsed = parse_upload("data.bin", b"abc")
    assert parsed.readable is False
    assert parsed.reason is not None and "不支持的文件类型" in parsed.reason


def test_parse_truncates_over_limit_and_flags_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parsing_module, "MAX_PARSED_CHARS", 10)
    parsed = parse_upload("big.txt", b"0123456789ABCDEF")
    assert parsed.truncated is True
    assert parsed.text == "0123456789"


def test_limit_constant_is_positive() -> None:
    assert MAX_PARSED_CHARS > 1000


# ------------------------------------------------------------------ 端点集成


def _client(tmp_path: Any) -> AsyncClient:
    app = create_app(uploads_dir=tmp_path / "uploads")
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_upload_endpoint_returns_parsed_text_for_gbk(tmp_path: Any) -> None:
    """端到端:GBK 附件上传后 text_path 指向可读 UTF-8 副本,原件照旧保留。"""
    async with _client(tmp_path) as client:
        response = await client.post(
            "/uploads", files=[("files", ("gbk.txt", CN_TEXT.encode("gbk"), "text/plain"))]
        )
    assert response.status_code == 201
    item = response.json()["files"][0]
    assert item["readable"] is True
    assert item["encoding"] == "gb18030"
    assert item["text_path"] == "uploads/gbk.txt.parsed.txt"
    assert item["reason"] is None
    assert item["truncated"] is False
    assert item["chars"] == len(CN_TEXT.rstrip())
    parsed_file = tmp_path / "uploads" / "gbk.txt.parsed.txt"
    assert parsed_file.read_text(encoding="utf-8") == CN_TEXT.rstrip()
    assert (tmp_path / "uploads" / "gbk.txt").read_bytes() == CN_TEXT.encode("gbk")


async def test_upload_endpoint_marks_unreadable_without_text_path(tmp_path: Any) -> None:
    async with _client(tmp_path) as client:
        response = await client.post(
            "/uploads", files=[("files", ("shot.png", b"\x89PNG\r\n", "image/png"))]
        )
    item = response.json()["files"][0]
    assert item["readable"] is False
    assert item["text_path"] is None
    assert item["chars"] == 0
    assert "视觉" in (item["reason"] or "")
    assert not (tmp_path / "uploads" / "shot.png.parsed.txt").exists()


async def test_upload_endpoint_parses_pdf(tmp_path: Any) -> None:
    async with _client(tmp_path) as client:
        response = await client.post(
            "/uploads",
            files=[
                ("files", ("r.pdf", _make_pdf("MAINSPRING PDF NEEDLE 8848"), "application/pdf"))
            ],
        )
    item = response.json()["files"][0]
    assert item["kind"] == "pdf"
    assert item["readable"] is True
    text = (tmp_path / "uploads" / "r.pdf.parsed.txt").read_text(encoding="utf-8")
    assert "NEEDLE 8848" in text
