"""只把识别结果用于决定是否裁边，指纹取自 PDFium 的 RGB 像素。"""

import hashlib
import io
import struct
import unicodedata
from contextlib import closing
from pathlib import Path
from uuid import UUID

import pypdfium2 as pdfium
from PIL import Image

from .llm_client import ModelClient, ModelOutputError, ModelPermanentError, ModelRequest
from .page_errors import GENERIC
from .pdfcheck import _PDFIUM_LOCK
from .stage3_prompts import STAGE3_VLM_PAGE_SYSTEM_PROMPT, VlmPageOutput
from .worker import PageFastFail, ParsedPageResult


def render_pdf_page_rgb(pdf_path: Path, page_no: int, *, dpi: int = 150) -> Image.Image:
    if page_no < 1 or dpi <= 0:
        raise ValueError("页码和分辨率必须为正")
    with _PDFIUM_LOCK, closing(pdfium.PdfDocument(pdf_path)) as doc:
        with closing(doc[page_no - 1]) as page:
            with closing(page.render(scale=dpi / 72.0)) as bitmap:
                return bitmap.to_pil().convert("RGB")


def compute_vlm_page_sha256(
    image: Image.Image, *, header_is_pure_boilerplate: bool, footer_is_pure_boilerplate: bool,
    header_crop_ratio: float = 0.09, footer_crop_ratio: float = 0.09,
) -> str:
    w, h = image.size
    top = int(h * header_crop_ratio) if header_is_pure_boilerplate else 0
    bottom = int(h * footer_crop_ratio) if footer_is_pure_boilerplate else 0
    top = min(h - 1, max(0, top))
    end = max(top + 1, h - max(0, bottom))
    rgb = image.crop((0, top, w, end)).convert("RGB")
    digest = hashlib.sha256(struct.pack(">II", *rgb.size))
    digest.update(rgb.tobytes())
    return digest.hexdigest()


def parse_page_with_vlm(
    pdf_path: Path, page_no: int, *, tenant_id: str | UUID, vlm_client: ModelClient,
    dpi: int = 150, header_crop_ratio: float = 0.09, footer_crop_ratio: float = 0.09,
    reasoning_effort: str | None = None, should_stop=None,
) -> ParsedPageResult:
    image = render_pdf_page_rgb(pdf_path, page_no, dpi=dpi)
    png = io.BytesIO()
    image.save(png, format="PNG")
    try:
        resp = vlm_client.call(ModelRequest(
            tenant_id, STAGE3_VLM_PAGE_SYSTEM_PROMPT, "请读取这一页并按要求输出 JSON。",
            images_base64=(("image/png", png.getvalue()),),
            response_model=VlmPageOutput, purpose="stage3_vlm_page",
            reasoning_effort=reasoning_effort, should_stop=should_stop,
        ))
    except (ModelOutputError, ModelPermanentError) as exc:
        raise PageFastFail(GENERIC, parse_route="vlm", cost_cny=getattr(exc, "cost_cny", 0)) from None
    parsed = resp.parsed
    if not isinstance(parsed, VlmPageOutput) or not parsed.readable:
        raise PageFastFail(GENERIC, parse_route="vlm", cost_cny=resp.usage.cost_cny)
    text = parsed.extracted_text.replace("[模糊无法辨认]", "")
    valid_chars = sum(
        1 for char in text if not char.isspace() and unicodedata.category(char)[0] not in "PS"
    )
    unreadable_marks = parsed.extracted_text.count("[模糊无法辨认]")
    if valid_chars < 5 or unreadable_marks >= 3 or (unreadable_marks >= 2 and valid_chars < 120):
        raise PageFastFail(GENERIC, parse_route="vlm", cost_cny=resp.usage.cost_cny)
    digest = compute_vlm_page_sha256(
        image, header_is_pure_boilerplate=parsed.header_is_pure_boilerplate,
        footer_is_pure_boilerplate=parsed.footer_is_pure_boilerplate,
        header_crop_ratio=header_crop_ratio, footer_crop_ratio=footer_crop_ratio,
    )
    return ParsedPageResult("vlm", digest, parsed.extracted_text, None, resp.usage.cost_cny)
