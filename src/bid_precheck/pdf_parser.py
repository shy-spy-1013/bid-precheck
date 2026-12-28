"""pypdfium2 逐页原生文字层提取、坐标归一化与双条件去噪指纹。

解析规则：
1. 所有 PDFium 调用共用 pdfcheck._PDFIUM_LOCK，确保单进程多线程下 C 库线程安全，且不锁下载与哈希。
2. 坐标统一按页面 CropBox ∩ MediaBox 与旋转角度（0/90/180/270）换算为人眼视角的左上角原点 [0, 1] 比例坐标。
3. page_content_sha256 严格执行「双条件去噪」：只有同时满足「① 匹配页码格式 AND ② 坐标落入上下边距带」才剔除；
   只满足其一者（如正文表格中单独成行的数字单元格，或落入底边距带内的表格末行）一律保留，绝不放水。
4. 纯空白页记 ok（空串）；扫描图片页（含 Word 贴整页图 + 自动页眉页码）报 PageFastFail。
"""

from __future__ import annotations

import hashlib
import math
import re
import statistics
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c

from .config import Settings
from .llm_client import ModelClient
from .vlm_parser import parse_page_with_vlm
from .page_errors import DEEP_FORM, IMAGE_ONLY_PAGE_MSG, LARGE_IMAGE_PAGE_MSG, MISSING_PDF, UNREADABLE_IMAGE
from .pdfcheck import _PDFIUM_LOCK
from .pdf_cache import PdfDiskCache
from .storage import ObjectNotFoundError, ObjectStorage
from .tracing import span
from .worker import PageFastFail, PageParseContext, ParsedPageResult

STANDALONE_PAGE_NO_RE = re.compile(
    r"^(?:"
    r"第\s*\d+\s*页(?:\s*[/／]?\s*共\s*\d+\s*页)?"
    r"|共\s*\d+\s*页\s*[/／]?\s*第\s*\d+\s*页"
    r"|[-—–~·•\s]*\d{1,5}(?:\s*[/／]\s*\d{1,5})?[-—–~·•\s]*"
    r"|(?:page|p\.?)\s*\d{1,5}(?:\s*(?:of|[/／])\s*\d{1,5})?"
    r"|(?=[MDCLXVI]+$)M{0,3}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})"
    r")$",
    re.IGNORECASE,
)

TRAILING_PAGE_NO_RE = re.compile(
    r"(?:\s*[|｜/／—–-]\s*|\s+)"
    r"(?:第\s*\d+\s*页(?:\s*[/／]?\s*共\s*\d+\s*页)?"
    r"|共\s*\d+\s*页\s*[/／]?\s*第\s*\d+\s*页"
    r"|(?:page|p\.?)\s*\d{1,5}(?:\s*(?:of|[/／])\s*\d{1,5})?)$",
    re.IGNORECASE,
)

_CLAUSE_START_RE = re.compile(
    r"^(?:"
    r"第[一二三四五六七八九十百千\d]+[章节条款部分]"
    r"|[一二三四五六七八九十百]+、"
    r"|[（(][一二三四五六七八九十百\d]+[)）]"
    r"|\d+(?:\.\d+)*[、.\s]"
    r")"
)
_TERMINAL_PUNCT = set("。！？；：.!?;:")
_HSPACE_RE = re.compile(r"[ \t\r\f\v\u3000\xa0]+")


# 枚举到上限时必须看见最深层的 Form，不能由 PDFium 静默略去它的子对象。
_MAX_OBJECT_DEPTH = 32


@dataclass(frozen=True)
class NativeParseOptions:
    header_crop_ratio: float = 0.09
    footer_crop_ratio: float = 0.09
    scan_image_min_area_ratio: float = 0.30


def options_from_settings(settings: Settings) -> NativeParseOptions:
    return NativeParseOptions(
        header_crop_ratio=settings.header_crop_ratio,
        footer_crop_ratio=settings.footer_crop_ratio,
        scan_image_min_area_ratio=settings.scan_image_min_area_ratio,
    )


@dataclass(frozen=True)
class _LineBox:
    text: str
    bbox: tuple[float, float, float, float]
    margin_noise: bool
    hash_fragment: str | None


def _visible_page_box(page: pdfium.PdfPage) -> tuple[float, float, float, float]:
    # PDFium 的有效页面框解析父节点继承的 MediaBox/CropBox，单独取框会退回默认纸张大小。
    box = page.get_bbox()
    if not all(map(math.isfinite, box)) or box[2] <= box[0] or box[3] <= box[1]:
        raise PageFastFail("该页页面尺寸异常，无法解析，请人工核对")
    return box


def pdf_box_to_display_norm(
    box: tuple[float, float, float, float],
    visible_box: tuple[float, float, float, float],
    rotation: int,
) -> tuple[float, float, float, float]:
    """将 PDF 原始左下原点坐标换算为显示方向（含旋转与裁剪框）的左上原点 [0, 1] 比例坐标。"""
    cx0, cy0, cx1, cy1 = visible_box
    cw, ch = cx1 - cx0, cy1 - cy0
    u0 = (box[0] - cx0) / cw
    u1 = (box[2] - cx0) / cw
    v0 = (cy1 - box[3]) / ch
    v1 = (cy1 - box[1]) / ch

    rot = rotation % 360
    if rot == 90:
        nx0, ny0, nx1, ny1 = 1.0 - v1, u0, 1.0 - v0, u1
    elif rot == 180:
        nx0, ny0, nx1, ny1 = 1.0 - u1, 1.0 - v1, 1.0 - u0, 1.0 - v0
    elif rot == 270:
        nx0, ny0, nx1, ny1 = v0, 1.0 - u1, v1, 1.0 - u0
    else:
        nx0, ny0, nx1, ny1 = u0, v0, u1, v1

    return (
        max(0.0, min(1.0, min(nx0, nx1))),
        max(0.0, min(1.0, min(ny0, ny1))),
        max(0.0, min(1.0, max(nx0, nx1))),
        max(0.0, min(1.0, max(ny0, ny1))),
    )


def _char_box_safe(tp: pdfium.PdfTextPage, idx: int) -> tuple[float, float, float, float] | None:
    box = tp.get_charbox(idx, loose=True)
    if box[2] <= box[0] or box[3] <= box[1]:
        box = tp.get_charbox(idx, loose=False)
    if box[2] > box[0] or box[3] > box[1]:
        return box
    return None


def _image_page_bounds(img_obj: pdfium.PdfObject) -> tuple[float, float, float, float] | None:
    """按 PDFium 图片对象外接框沿矩阵链换算到页面坐标，逐层与 Form XObject 容器外接框取交集。"""
    il, ib, ir, it = img_obj.get_bounds()
    if not all(map(math.isfinite, (il, ib, ir, it))) or ir <= il or it <= ib:
        raise PageFastFail(UNREADABLE_IMAGE)
    corners = [(il, ib), (ir, ib), (ir, it), (il, it)]
    cur = img_obj.container
    while cur is not None:
        m = cur.get_matrix()
        corners = [(m.a * x + m.c * y + m.e, m.b * x + m.d * y + m.f) for x, y in corners]
        xs = [p[0] for p in corners]
        ys = [p[1] for p in corners]
        bl, bb, br, bt = min(xs), min(ys), max(xs), max(ys)
        fl, fb, fr, ft = cur.get_bounds()
        if not all(map(math.isfinite, (*xs, *ys, fl, fb, fr, ft))) or fl == fr or fb == ft:
            raise PageFastFail(UNREADABLE_IMAGE)
        bl = max(bl, min(fl, fr))
        bb = max(bb, min(fb, ft))
        br = min(br, max(fl, fr))
        bt = min(bt, max(fb, ft))
        if br <= bl or bt <= bb:
            return None
        corners = [(bl, bb), (br, bb), (br, bt), (bl, bt)]
        cur = cur.container
    xs = [p[0] for p in corners]
    ys = [p[1] for p in corners]
    return (min(xs), min(ys), max(xs), max(ys))


def _extract_chars_and_images_locked(
    pdf_path: Path,
    page_no: int,
) -> tuple[
    tuple[float, float, float, float],
    int,
    list[tuple[str, tuple[float, float, float, float] | None]],
    int,
    float,
    float,
]:
    with _PDFIUM_LOCK:
        try:
            doc = pdfium.PdfDocument(str(pdf_path))
        except pdfium.PdfiumError as e:
            raise PageFastFail("该页所在 PDF 无法打开或已损坏，请人工肉眼核对") from e

        page = None
        tp = None
        try:
            if page_no < 1 or page_no > len(doc):
                raise PageFastFail(f"页码超出文件总页数范围（第 {page_no} 页），请人工肉眼核对")

            try:
                page = doc[page_no - 1]
                visible_box = _visible_page_box(page)
                rotation = page.get_rotation() % 360
                cw = visible_box[2] - visible_box[0]
                ch = visible_box[3] - visible_box[1]
                page_area = cw * ch

                image_count = 0
                areas = []
                for obj in page.get_objects(
                    filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE, pdfium_c.FPDF_PAGEOBJ_FORM],
                    max_depth=_MAX_OBJECT_DEPTH,
                ):
                    if obj.type == pdfium_c.FPDF_PAGEOBJ_FORM:
                        if obj.level >= _MAX_OBJECT_DEPTH - 1:
                            raise PageFastFail(DEEP_FORM)
                        continue
                    image_count += 1
                    try:
                        bounds = _image_page_bounds(obj)
                    except pdfium.PdfiumError as exc:
                        raise PageFastFail(UNREADABLE_IMAGE) from exc
                    if bounds is None:
                        continue
                    il, ib, ir, it = bounds
                    cl = max(visible_box[0], min(il, ir))
                    cb = max(visible_box[1], min(ib, it))
                    cr = min(visible_box[2], max(il, ir))
                    ct = min(visible_box[3], max(ib, it))
                    if cr > cl and ct > cb:
                        areas.append((cr - cl) * (ct - cb))
                max_image_area = max(areas, default=0.0) / page_area
                total_image_area = min(1.0, math.fsum(areas) / page_area)

                tp = page.get_textpage()
                n = tp.count_chars()
                chars: list[tuple[str, tuple[float, float, float, float] | None]] = []
                if n > 0:
                    raw_text = tp.get_text_range(0, n)
                    if len(raw_text) == n:
                        for idx, ch in enumerate(raw_text):
                            if ch == "\x00" or 0xD800 <= ord(ch) <= 0xDFFF:
                                continue
                            box = None if ch.isspace() else _char_box_safe(tp, idx)
                            chars.append((ch, box))
                    else:
                        idx = 0
                        while idx < n:
                            code = pdfium_c.FPDFText_GetUnicode(tp.raw, idx)
                            if code == 0:
                                idx += 1
                                continue
                            if 0xD800 <= code <= 0xDBFF and idx + 1 < n:
                                low = pdfium_c.FPDFText_GetUnicode(tp.raw, idx + 1)
                                if 0xDC00 <= low <= 0xDFFF:
                                    ch = chr(0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00))
                                    b1 = _char_box_safe(tp, idx)
                                    b2 = _char_box_safe(tp, idx + 1)
                                    if b1 and b2:
                                        box = (min(b1[0], b2[0]), min(b1[1], b2[1]), max(b1[2], b2[2]), max(b1[3], b2[3]))
                                    else:
                                        box = b1 or b2
                                    chars.append((ch, None if ch.isspace() else box))
                                    idx += 2
                                    continue
                            # 未配对的代理码不能写入 UTF-8 文本，跳过时保留其余字符的原始下标。
                            if 0xD800 <= code <= 0xDFFF or code > 0x10FFFF:
                                idx += 1
                                continue
                            ch = chr(code)
                            box = None if ch.isspace() else _char_box_safe(tp, idx)
                            chars.append((ch, box))
                            idx += 1
            except PageFastFail:
                raise
            except pdfium.PdfiumError as e:
                raise PageFastFail("该页文字层读取失败，请人工肉眼核对") from e

            return visible_box, rotation, chars, image_count, max_image_area, total_image_area
        finally:
            if tp is not None:
                tp.close()
            if page is not None:
                page.close()
            doc.close()


def _build_lines(
    chars: list[tuple[str, tuple[float, float, float, float] | None]],
    visible_box: tuple[float, float, float, float],
    rotation: int,
    options: NativeParseOptions,
) -> list[_LineBox]:
    raw_lines: list[tuple[str, tuple[float, float, float, float]]] = []
    cur_chars: list[str] = []
    cur_boxes: list[tuple[float, float, float, float]] = []

    def flush() -> None:
        if not cur_chars:
            return
        s = "".join(cur_chars).strip()
        if s and cur_boxes:
            raw_union = (
                min(b[0] for b in cur_boxes),
                min(b[1] for b in cur_boxes),
                max(b[2] for b in cur_boxes),
                max(b[3] for b in cur_boxes),
            )
            raw_lines.append((s, raw_union))
        cur_chars.clear()
        cur_boxes.clear()

    for ch, box in chars:
        if ch in ("\r", "\n"):
            flush()
            continue
        cur_chars.append(ch)
        if box is not None:
            cur_boxes.append(box)
    flush()

    result: list[_LineBox] = []
    for text, raw_box in raw_lines:
        nx0, ny0, nx1, ny1 = pdf_box_to_display_norm(raw_box, visible_box, rotation)
        in_margin = (ny1 <= options.header_crop_ratio) or (ny0 >= 1.0 - options.footer_crop_ratio)

        if in_margin and STANDALONE_PAGE_NO_RE.match(text):
            margin_noise = True
            hash_frag: str | None = None
        elif in_margin and TRAILING_PAGE_NO_RE.search(text):
            margin_noise = False
            stripped = TRAILING_PAGE_NO_RE.sub("", text).strip()
            hash_frag = stripped or None
        else:
            margin_noise = False
            hash_frag = text

        result.append(
            _LineBox(
                text=text,
                bbox=(nx0, ny0, nx1, ny1),
                margin_noise=margin_noise,
                hash_fragment=hash_frag,
            )
        )
    return result


def _assign_paragraphs(lines: list[_LineBox]) -> list[int]:
    if not lines:
        return []
    body_heights = [line.bbox[3] - line.bbox[1] for line in lines if not line.margin_noise and line.bbox[3] > line.bbox[1]]
    med_h = statistics.median(body_heights) if body_heights else 0.015
    body_rights = [line.bbox[2] for line in lines if not line.margin_noise]
    body_right = max(body_rights) if body_rights else 0.85

    paras = [0]
    para_idx = 0
    for i in range(1, len(lines)):
        prev = lines[i - 1]
        cur = lines[i]
        px0, py0, px1, py1 = prev.bbox
        cx0, cy0, cx1, cy1 = cur.bbox
        plh = max(py1 - py0, 1e-4)
        clh = max(cy1 - cy0, 1e-4)

        new_para = (
            prev.margin_noise
            or cur.margin_noise
            or cy0 < py0 - 0.5 * med_h
            or (cy0 - py1) > max(1.6 * med_h, 0.025)
            or (max(plh, clh) / min(plh, clh)) > 1.35
            or (px1 < body_right - 0.12 and prev.text[-1] in _TERMINAL_PUNCT)
            or bool(_CLAUSE_START_RE.match(cur.text))
            or (cx0 > px0 + 0.02 and px0 < cx0)
        )
        if new_para:
            para_idx += 1
        paras.append(para_idx)
    return paras


def parse_pdf_page(
    pdf_path: Path,
    page_no: int,
    *,
    options: NativeParseOptions | None = None,
) -> ParsedPageResult:
    """解析单个 PDF 页面（原生文字层），返回 text、bbox 索引与双条件去噪后的 sha256。"""
    opts = options or NativeParseOptions()
    visible_box, rotation, chars, image_count, max_img, total_img = _extract_chars_and_images_locked(
        pdf_path, page_no
    )
    lines = _build_lines(chars, visible_box, rotation, opts)

    hash_inputs = [line.hash_fragment for line in lines if line.hash_fragment]

    coverage = max(max_img, total_img)
    if coverage >= opts.scan_image_min_area_ratio or math.isclose(
        coverage, opts.scan_image_min_area_ratio, rel_tol=1e-7  # PDFium 的坐标为单精度
    ):
        raise PageFastFail(LARGE_IMAGE_PAGE_MSG)
    if not lines and image_count > 0:
        raise PageFastFail(IMAGE_ONLY_PAGE_MSG)
    if not lines and image_count == 0:
        return ParsedPageResult(
            parse_route="native",
            page_content_sha256=hashlib.sha256(b"").hexdigest(),
            extracted_text="",
            bbox_index_json=[],
        )

    paras = _assign_paragraphs(lines)
    text_parts: list[str] = []
    bbox_index: list[dict] = []
    cursor = 0
    for idx, (line, para_idx) in enumerate(zip(lines, paras)):
        if idx > 0:
            text_parts.append("\n")
            cursor += 1
        start = cursor
        text_parts.append(line.text)
        cursor += len(line.text)
        x0, y0, x1, y1 = line.bbox
        bbox_index.append(
            {
                "line": idx,
                "para": para_idx,
                "start": start,
                "end": cursor,
                "bbox": [round(x0, 4), round(y0, 4), round(x1, 4), round(y1, 4)],
                "margin_noise": line.margin_noise,
            }
        )

    extracted_text = "".join(text_parts)
    canonical_lines = [_HSPACE_RE.sub(" ", frag).strip() for frag in hash_inputs]
    canonical = "\n".join(s for s in canonical_lines if s)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    return ParsedPageResult(
        parse_route="native",
        page_content_sha256=digest,
        extracted_text=extracted_text,
        bbox_index_json=bbox_index,
    )


def make_native_parse_handler(
    storage: ObjectStorage,
    cache: PdfDiskCache,
    settings: Settings,
    *, vlm_client: ModelClient | None = None,
) -> Callable[[PageParseContext], ParsedPageResult]:
    """构造接入 Worker 的原生文字层页面解析处理器。"""
    opts = options_from_settings(settings)

    def _handle_parse_page(ctx: PageParseContext) -> ParsedPageResult:
        assert ctx.page is not None
        if ctx.should_stop():
            raise PageFastFail("本次页面读取已中止，请重新检查")
        page = ctx.page
        try:
            with cache.acquire(
                ctx.tenant_id,
                page["document_id"],
                page["sha256"],
                page["storage_path"],
                project_id=getattr(ctx, "project_id", None),
                should_stop=ctx.should_stop,
            ) as local_pdf:
                if ctx.should_stop():
                    raise PageFastFail("本次页面读取已中止，请重新检查")
                with span("pdf.parse_page", document_id=page["document_id"], page_no=page["page_no"]):
                    try:
                        return parse_pdf_page(local_pdf, page["page_no"], options=opts)
                    except PageFastFail as failure:
                        if vlm_client is None or failure.reason not in (
                            LARGE_IMAGE_PAGE_MSG, IMAGE_ONLY_PAGE_MSG, UNREADABLE_IMAGE,
                        ):
                            raise
                    return parse_page_with_vlm(
                        local_pdf, page["page_no"], tenant_id=ctx.tenant_id, vlm_client=vlm_client,
                        dpi=settings.vlm_render_dpi, header_crop_ratio=opts.header_crop_ratio,
                        footer_crop_ratio=opts.footer_crop_ratio,
                        reasoning_effort=settings.stage3_vlm_reasoning_effort, should_stop=ctx.should_stop,
                    )
        except ObjectNotFoundError as e:
            raise PageFastFail(MISSING_PDF) from e

    return _handle_parse_page
