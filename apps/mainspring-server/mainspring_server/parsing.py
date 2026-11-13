"""上传附件的应用端解析(T22 阶段 1):文本编码归一 + 二进制文档抽文本。

设计口径:

- **core 零改动**:解析发生在 apps 层 `POST /uploads`,解析产物落成
  ``<name>.parsed.txt``(UTF-8 规范化副本),模型用 ``read_file`` 直读;
  原始文件原样保留,下载 / 人工核对仍看原件。
- **失败必须说清原因**,不静默降级成「读出来是乱码」:不支持的格式、无文本层
  的扫描件、解析器异常,一律回 ``readable=False`` + ``reason``,前端据此提示。
- **依赖只在应用层**:pypdf / python-docx / openpyxl 进
  `apps/mainspring-server` 的依赖表,不进 core、不进任何外挂(外挂纪律:
  core 只依赖 pydantic + httpx)。
- **编码探测顺序**用 stdlib 三连:UTF-16 BOM → ``utf-8-sig`` → ``gb18030``。
  gb18030 是 GBK 的超集,能把国内常见的 GBK/GB2312 文本解出来,且不会像
  ``errors="replace"`` 那样把中文变成 ``��``——那是本卡要治的原始故障。
"""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

__all__ = ["MAX_PARSED_CHARS", "ParsedUpload", "parse_upload"]

# 解析产物上限(字符)。超过就截断并如实标记 `truncated`,不假装全文已解析;
# 真正「让模型吃下全文」靠分段读与上下文压缩(阶段 2),不靠这里放大上限。
MAX_PARSED_CHARS = 4_000_000

# 纯文本类扩展名:走编码探测,不猜格式。
TEXT_SUFFIXES = frozenset(
    {
        ".txt",
        ".md",
        ".markdown",
        ".csv",
        ".tsv",
        ".log",
        ".json",
        ".jsonl",
        ".yaml",
        ".yml",
        ".xml",
        ".html",
        ".htm",
        ".ini",
        ".toml",
        ".cfg",
        ".conf",
        ".env",
        ".py",
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".jsx",
        ".java",
        ".kt",
        ".go",
        ".rs",
        ".c",
        ".h",
        ".cpp",
        ".hpp",
        ".cs",
        ".rb",
        ".php",
        ".swift",
        ".scala",
        ".sql",
        ".sh",
        ".bash",
        ".zsh",
        ".ps1",
        ".bat",
        ".r",
        ".m",
    }
)

# 明确不支持的后缀 → 给人话理由(不引解析器的旧二进制格式与图像/音视频)。
UNSUPPORTED_SUFFIXES: dict[str, str] = {
    ".doc": "旧版 Word(.doc)二进制格式,请另存为 .docx 或 .txt 后重传",
    ".xls": "旧版 Excel(.xls)二进制格式,请另存为 .xlsx 或 .csv 后重传",
    ".ppt": "旧版 PowerPoint(.ppt)二进制格式,当前版本不支持演示文稿",
    ".pptx": "当前版本不支持演示文稿(.pptx),请导出为 PDF 或文本后重传",
    ".png": "图像解析需要多模态视觉通道,当前版本不支持",
    ".jpg": "图像解析需要多模态视觉通道,当前版本不支持",
    ".jpeg": "图像解析需要多模态视觉通道,当前版本不支持",
    ".gif": "图像解析需要多模态视觉通道,当前版本不支持",
    ".webp": "图像解析需要多模态视觉通道,当前版本不支持",
    ".bmp": "图像解析需要多模态视觉通道,当前版本不支持",
    ".zip": "压缩包不解压(避免解压炸弹),请先解压后上传具体文件",
    ".rar": "压缩包不解压(避免解压炸弹),请先解压后上传具体文件",
    ".7z": "压缩包不解压(避免解压炸弹),请先解压后上传具体文件",
    ".mp3": "音视频解析当前版本不支持",
    ".mp4": "音视频解析当前版本不支持",
    ".wav": "音视频解析当前版本不支持",
    ".exe": "可执行文件不解析",
    ".dll": "可执行文件不解析",
}


@dataclass(frozen=True)
class ParsedUpload:
    """一次解析的结果;`readable=False` 时 `text` 必为 None 且 `reason` 非空。"""

    kind: str  # text / pdf / docx / xlsx / unsupported
    readable: bool
    encoding: str | None = None
    text: str | None = None
    reason: str | None = None
    truncated: bool = False


def _has_bom(data: bytes) -> bool:
    """UTF-16 / UTF-8 BOM 存在时先按 BOM 解码:文本文件也可能含 NUL 字节。"""
    return data.startswith((b"\xff\xfe", b"\xfe\xff", b"\xef\xbb\xbf"))


def _looks_binary(data: bytes) -> bool:
    """NUL 字节或高比例控制字符即判二进制——避免「gb18030 什么都能解」骗过探测。"""
    sample = data[:8192]
    if not sample:
        return False
    if b"\x00" in sample:
        return True
    control = sum(1 for byte in sample if byte < 0x20 and byte not in (0x09, 0x0A, 0x0D))
    return control / len(sample) > 0.15


def _decode_text(data: bytes) -> tuple[str, str] | None:
    """BOM 优先,然后严格 UTF-8,最后 gb18030;全失败返回 None(交给二进制分支)。"""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16"), "utf-16"
        except UnicodeDecodeError:
            return None
    if data.startswith(b"\xef\xbb\xbf"):
        try:
            return data.decode("utf-8-sig"), "utf-8-sig"
        except UnicodeDecodeError:
            return None
    for encoding in ("utf-8", "gb18030"):
        try:
            return data.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    return None


def _finish(kind: str, text: str, encoding: str | None) -> ParsedUpload:
    """统一收口:换行归一成 LF、去尾部空白、按上限截断并标记。"""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").rstrip()
    if not normalized.strip():
        return ParsedUpload(
            kind=kind, readable=False, encoding=encoding, reason="文件没有可解析的文本内容"
        )
    truncated = len(normalized) > MAX_PARSED_CHARS
    if truncated:
        normalized = normalized[:MAX_PARSED_CHARS]
    return ParsedUpload(
        kind=kind,
        readable=True,
        encoding=encoding,
        text=normalized,
        truncated=truncated,
    )


def _parse_pdf(data: bytes) -> ParsedUpload:
    from pypdf import PdfReader

    reader = PdfReader(BytesIO(data))
    pages: list[str] = []
    for index, page in enumerate(reader.pages, start=1):
        content = (page.extract_text() or "").strip()
        if content:
            pages.append(f"# 第 {index} 页\n{content}")
    text = "\n\n".join(pages)
    if not text.strip():
        return ParsedUpload(
            kind="pdf",
            readable=False,
            reason="PDF 没有可抽取的文本层(可能是扫描件),需要 OCR,当前版本不支持",
        )
    return _finish("pdf", text, None)


def _parse_docx(data: bytes) -> ParsedUpload:
    from docx import Document

    document = Document(BytesIO(data))
    blocks: list[str] = [paragraph.text for paragraph in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells]
            if any(cells):
                blocks.append("\t".join(cells))
    return _finish("docx", "\n".join(blocks), None)


def _parse_xlsx(data: bytes) -> ParsedUpload:
    from openpyxl import load_workbook  # type: ignore[import-untyped]  # 该包未带 py.typed

    workbook = load_workbook(BytesIO(data), read_only=True, data_only=True)
    try:
        blocks: list[str] = []
        for sheet in workbook.worksheets:
            blocks.append(f"# sheet: {sheet.title}")
            for row in sheet.iter_rows(values_only=True):
                cells = ["" if value is None else str(value) for value in row]
                if any(cell.strip() for cell in cells):
                    blocks.append("\t".join(cells))
    finally:
        workbook.close()
    return _finish("xlsx", "\n".join(blocks), None)


def parse_upload(name: str, data: bytes) -> ParsedUpload:
    """按后缀分流解析:文本类走编码探测,PDF / DOCX / XLSX 走对应解析器。

    任何解析器异常都收口成 ``readable=False`` + 原因,绝不让异常冒到上传端点
    (一个坏文档不该把整批上传打红),也不静默当成「空文件」。
    """
    suffix = Path(name).suffix.lower()
    if suffix in UNSUPPORTED_SUFFIXES:
        return ParsedUpload(kind="unsupported", readable=False, reason=UNSUPPORTED_SUFFIXES[suffix])

    parser = {".pdf": _parse_pdf, ".docx": _parse_docx, ".xlsx": _parse_xlsx}.get(suffix)
    if parser is not None:
        try:
            return parser(data)
        except Exception as exc:  # 解析器崩了也要给人话原因(不静默)
            return ParsedUpload(
                kind=suffix.lstrip("."),
                readable=False,
                reason=f"解析失败({type(exc).__name__}): {exc}",
            )

    if suffix and suffix not in TEXT_SUFFIXES:
        return ParsedUpload(
            kind="unsupported",
            readable=False,
            reason=f"不支持的文件类型 {suffix};支持纯文本、PDF、DOCX、XLSX",
        )
    if _looks_binary(data) and not _has_bom(data):
        return ParsedUpload(
            kind="unsupported",
            readable=False,
            reason="文件内容为二进制,但后缀是文本类型(可能是改名的二进制文件)",
        )
    decoded = _decode_text(data)
    if decoded is None:
        return ParsedUpload(
            kind="text", readable=False, reason="无法识别文本编码(试过 UTF-8 / GB18030)"
        )
    text, encoding = decoded
    return _finish("text", text, encoding)
