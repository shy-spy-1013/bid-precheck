"""F4 逐页原生文字层解析、坐标归一化、双条件去噪、本地单飞缓存与页级接口测试。"""

import hashlib
import io
import os
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import quote

import pypdf
import pypdfium2 as pdfium
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from bid_precheck.config import Settings
from bid_precheck.db import Database
from bid_precheck.pdf_cache import PdfDiskCache, _MARKER
from bid_precheck.pdf_parser import (
    NativeParseOptions,
    make_native_parse_handler,
    parse_pdf_page,
)
from bid_precheck.storage import ObjectNotFoundError, ObjectStorage
from bid_precheck.worker import JobHandlers, PageFastFail, ReviewWorker, run_worker_pool

from .conftest import login

SEED_CORPUS_DIR = Path(os.getenv(
    "BID_DEV_CORPUS_DIR", Path(__file__).resolve().parents[1] / "data/dev_corpus"
))


# ---------- 合成 PDF 辅助 ----------

def _add_font(writer: pypdf.PdfWriter, page: pypdf.PageObject) -> None:
    font = pypdf.generic.DictionaryObject(
        {
            pypdf.generic.NameObject("/Type"): pypdf.generic.NameObject("/Font"),
            pypdf.generic.NameObject("/Subtype"): pypdf.generic.NameObject("/Type1"),
            pypdf.generic.NameObject("/BaseFont"): pypdf.generic.NameObject("/Helvetica"),
        }
    )
    res = page.get("/Resources") or pypdf.generic.DictionaryObject()
    res[pypdf.generic.NameObject("/Font")] = pypdf.generic.DictionaryObject(
        {pypdf.generic.NameObject("/F1"): writer._add_object(font)}
    )
    page[pypdf.generic.NameObject("/Resources")] = res


def _add_image_xobject(
    writer: pypdf.PdfWriter,
    page: pypdf.PageObject,
    name: str = "/Im1",
) -> None:
    img = pypdf.generic.StreamObject()
    img.update(
        {
            pypdf.generic.NameObject("/Type"): pypdf.generic.NameObject("/XObject"),
            pypdf.generic.NameObject("/Subtype"): pypdf.generic.NameObject("/Image"),
            pypdf.generic.NameObject("/Width"): pypdf.generic.NumberObject(2),
            pypdf.generic.NameObject("/Height"): pypdf.generic.NumberObject(2),
            pypdf.generic.NameObject("/ColorSpace"): pypdf.generic.NameObject("/DeviceGray"),
            pypdf.generic.NameObject("/BitsPerComponent"): pypdf.generic.NumberObject(8),
        }
    )
    img._data = b"\xff\x80\x80\xff"
    res = page.get("/Resources") or pypdf.generic.DictionaryObject()
    xobjs = res.get("/XObject") or pypdf.generic.DictionaryObject()
    xobjs[pypdf.generic.NameObject(name)] = writer._add_object(img)
    res[pypdf.generic.NameObject("/XObject")] = xobjs
    page[pypdf.generic.NameObject("/Resources")] = res


def _pdf_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _make_text_page(
    writer: pypdf.PdfWriter,
    items: list[tuple[float, float, str, float]],
    *,
    width: float = 600,
    height: float = 800,
    rotation: int = 0,
    offset: tuple[float, float] = (0, 0),
    image_rect: tuple[float, float, float, float] | None = None,
) -> None:
    """items: [(x, y_from_bottom, text, font_size), ...]"""
    page = pypdf.PageObject.create_blank_page(width=width, height=height)
    _add_font(writer, page)
    ox, oy = offset
    cmds: list[str] = []
    if image_rect is not None:
        _add_image_xobject(writer, page)
        ix0, iy0, ix1, iy1 = image_rect
        cmds.append(f"q {ix1 - ix0} 0 0 {iy1 - iy0} {ox + ix0} {oy + iy0} cm /Im1 Do Q")
    for x, y, text, size in items:
        cmds.append(f"BT /F1 {size} Tf {ox + x} {oy + y} Td ({_pdf_escape(text)}) Tj ET")
    stream = pypdf.generic.DecodedStreamObject()
    stream.set_data("\n".join(cmds).encode("latin1"))
    page[pypdf.generic.NameObject("/Contents")] = writer._add_object(stream)
    if offset != (0, 0):
        page.mediabox = pypdf.generic.RectangleObject([ox, oy, ox + width, oy + height])
        page.cropbox = pypdf.generic.RectangleObject([ox, oy, ox + width, oy + height])
    if rotation:
        page.rotate(rotation)
    writer.add_page(page)


def _make_form_image_page(
    writer: pypdf.PdfWriter,
    items: list[tuple[float, float, str, float]],
    *,
    width: float = 600,
    height: float = 800,
    depth: int = 1,
    form_scale: tuple[float, float] = (5.0, 6.0),
    form_translate: tuple[float, float] = (50.0, 100.0),
) -> None:
    """在 Form XObject 内绘制 100x100 图片（局部仅占 2.08%），再通过页面变换放大。"""
    page = pypdf.PageObject.create_blank_page(width=width, height=height)
    _add_font(writer, page)
    img = pypdf.generic.StreamObject()
    img.update(
        {
            pypdf.generic.NameObject("/Type"): pypdf.generic.NameObject("/XObject"),
            pypdf.generic.NameObject("/Subtype"): pypdf.generic.NameObject("/Image"),
            pypdf.generic.NameObject("/Width"): pypdf.generic.NumberObject(2),
            pypdf.generic.NameObject("/Height"): pypdf.generic.NumberObject(2),
            pypdf.generic.NameObject("/ColorSpace"): pypdf.generic.NameObject("/DeviceGray"),
            pypdf.generic.NameObject("/BitsPerComponent"): pypdf.generic.NumberObject(8),
        }
    )
    img._data = b"\xff\x80\x80\xff"
    img_ref = writer._add_object(img)

    form = pypdf.generic.DecodedStreamObject()
    form.update(
        {
            pypdf.generic.NameObject("/Type"): pypdf.generic.NameObject("/XObject"),
            pypdf.generic.NameObject("/Subtype"): pypdf.generic.NameObject("/Form"),
            pypdf.generic.NameObject("/BBox"): pypdf.generic.RectangleObject([0, 0, 100, 100]),
            pypdf.generic.NameObject("/Resources"): pypdf.generic.DictionaryObject(
                {
                    pypdf.generic.NameObject("/XObject"): pypdf.generic.DictionaryObject(
                        {pypdf.generic.NameObject("/Im1"): img_ref}
                    )
                }
            ),
        }
    )
    form.set_data(b"q 100 0 0 100 0 0 cm /Im1 Do Q")
    form_ref = writer._add_object(form)
    for _ in range(depth - 1):
        wrapper = pypdf.generic.DecodedStreamObject()
        wrapper.update(form)
        wrapper[pypdf.generic.NameObject("/Resources")] = pypdf.generic.DictionaryObject({
            pypdf.generic.NameObject("/XObject"): pypdf.generic.DictionaryObject({
                pypdf.generic.NameObject("/Inner"): form_ref
            })
        })
        wrapper.set_data(b"q /Inner Do Q")
        form_ref = writer._add_object(wrapper)

    res = page.get("/Resources") or pypdf.generic.DictionaryObject()
    res[pypdf.generic.NameObject("/XObject")] = pypdf.generic.DictionaryObject(
        {pypdf.generic.NameObject("/Fm1"): form_ref}
    )
    page[pypdf.generic.NameObject("/Resources")] = res

    sx, sy = form_scale
    tx, ty = form_translate
    cmds = [f"q {sx} 0 0 {sy} {tx} {ty} cm /Fm1 Do Q"]
    for x, y, text, size in items:
        cmds.append(f"BT /F1 {size} Tf {x} {y} Td ({_pdf_escape(text)}) Tj ET")
    stream = pypdf.generic.DecodedStreamObject()
    stream.set_data("\n".join(cmds).encode("latin1"))
    page[pypdf.generic.NameObject("/Contents")] = writer._add_object(stream)
    writer.add_page(page)


def _make_multi_image_page(
    writer: pypdf.PdfWriter,
    items: list[tuple[float, float, str, float]],
    image_rects: list[tuple[float, float, float, float]],
    *,
    width: float = 600,
    height: float = 800,
) -> None:
    page = pypdf.PageObject.create_blank_page(width=width, height=height)
    _add_font(writer, page)
    cmds: list[str] = []
    for idx, (ix0, iy0, ix1, iy1) in enumerate(image_rects, start=1):
        name = f"/Im{idx}"
        _add_image_xobject(writer, page, name=name)
        cmds.append(f"q {ix1 - ix0} 0 0 {iy1 - iy0} {ix0} {iy0} cm {name} Do Q")
    for x, y, text, size in items:
        cmds.append(f"BT /F1 {size} Tf {x} {y} Td ({_pdf_escape(text)}) Tj ET")
    stream = pypdf.generic.DecodedStreamObject()
    stream.set_data("\n".join(cmds).encode("latin1"))
    page[pypdf.generic.NameObject("/Contents")] = writer._add_object(stream)
    writer.add_page(page)


def _write_pdf(tmp_path: Path, name: str, build_fn) -> Path:
    writer = pypdf.PdfWriter()
    build_fn(writer)
    buf = io.BytesIO()
    writer.write(buf)
    p = tmp_path / name
    p.write_bytes(buf.getvalue())
    return p


def _seed_locked_checkpoint_set(superuser, tenant_id: str, project_id: str, tender_batch_id: str, user_id: str) -> str:
    cp_set_id = str(uuid.uuid4())
    superuser.execute(
        "INSERT INTO app.checkpoint_sets (id, tenant_id, project_id, source_batch_id, quote_requirement) VALUES (%s, %s, %s, %s, 'not_applicable')",
        (cp_set_id, tenant_id, project_id, tender_batch_id),
    )
    superuser.execute(
        """
        INSERT INTO app.checkpoints
               (tenant_id, project_id, checkpoint_set_id, lineage_id, code, category,
                severity, summary, content_hash, is_drill, source_refs_json, status)
        VALUES (%s, %s, %s, %s, 'CP-01', '资格要求', 'red', '营业执照有效', %s, false,
                '[{"doc_id": "d1", "page": 1}]'::jsonb, 'locked')
        """,
        (tenant_id, project_id, cp_set_id, str(uuid.uuid4()), hashlib.sha256(b"cp1").hexdigest()),
    )
    superuser.execute(
        "UPDATE app.checkpoint_sets SET status = 'locked', locked_by = %s, locked_at = now() "
        "WHERE tenant_id = %s AND id = %s",
        (user_id, tenant_id, cp_set_id),
    )
    return cp_set_id


# ---------- 1. 配置校验 ----------

def test_f4_settings_validation():
    base = Settings()
    assert base.header_crop_ratio == pytest.approx(0.09)
    assert base.footer_crop_ratio == pytest.approx(0.09)
    assert base.scan_image_min_area_ratio == pytest.approx(0.30)
    assert not hasattr(base, "scan_max_body_chars")

    with pytest.raises(ValidationError):
        Settings(header_crop_ratio=0.5)
    with pytest.raises(ValidationError):
        Settings(header_crop_ratio=0.45, footer_crop_ratio=0.40)
    with pytest.raises(ValidationError):
        Settings(scan_image_min_area_ratio=0.0)
    with pytest.raises(ValidationError):
        Settings(pdf_cache_max_bytes=1024)


# ---------- 2. 旋转页与偏移 CropBox 坐标像素真值核验 ----------

@pytest.mark.parametrize(
    "rotation,offset",
    [
        (0, (0, 0)),
        (90, (0, 0)),
        (180, (0, 0)),
        (270, (0, 0)),
        (0, (50, 100)),
        (90, (50, 100)),
        (270, (50, 100)),
    ],
)
def test_rotation_and_cropbox_bbox_matches_rendered_pixels(tmp_path: Path, rotation: int, offset: tuple[float, float]):
    pdf_path = _write_pdf(
        tmp_path,
        f"rot_{rotation}_{offset[0]}.pdf",
        lambda w: _make_text_page(w, [(100, 700, "HELLO", 36)], rotation=rotation, offset=offset),
    )
    res = parse_pdf_page(pdf_path, 1)
    assert res.parse_route == "native"
    assert res.extracted_text == "HELLO"
    assert len(res.bbox_index_json) == 1
    item = res.bbox_index_json[0]
    assert res.extracted_text[item["start"]:item["end"]] == "HELLO"

    # 用位图渲染后的实际黑色像素边界做真值对照（不自己算自己验）
    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        page = doc[0]
        bm = page.render(scale=0.5)
        try:
            bw, bh = bm.width, bm.height
            buf = bytes(bm.buffer)
            stride, bpp = bm.stride, bm.n_channels
            xs, ys = [], []
            for y in range(bh):
                row_off = y * stride
                for x in range(bw):
                    if buf[row_off + x * bpp] < 200:
                        xs.append(x)
                        ys.append(y)
            gt = (min(xs) / bw, min(ys) / bh, (max(xs) + 1) / bw, (max(ys) + 1) / bh)
        finally:
            bm.close()
            page.close()
    finally:
        doc.close()

    for calc_v, gt_v in zip(item["bbox"], gt):
        assert abs(calc_v - gt_v) < 0.02, f"rot={rotation} off={offset} calc={item['bbox']} gt={gt}"


# ---------- 3. Schema P1-d 双条件去噪与防放水负向用例 ----------

def test_p1d_page_insertion_preserves_sha256_and_title_change_breaks_it(tmp_path: Path):
    # 模拟第 10 页前插入 1 页：页码从 1/2 变成 2/3，且空白和分隔格式有变化
    pdf_v1 = _write_pdf(
        tmp_path,
        "v1.pdf",
        lambda w: _make_text_page(
            w,
            [
                (60, 760, "Bid-Project-A - Page 1 of 2", 10),
                (80, 620, "1. Bidder qualification requirements.", 12),
                (80, 580, "Must hold valid business license.", 12),
                (280, 30, "- 1 -", 10),
            ],
        ),
    )
    pdf_v2 = _write_pdf(
        tmp_path,
        "v2.pdf",
        lambda w: (
            _make_text_page(w, [(100, 500, "Inserted Cover", 14)]),
            _make_text_page(
                w,
                [
                    (60, 760, "Bid-Project-A | Page 2 of 3", 10),
                    (80, 620, "1.   Bidder qualification requirements.", 12),
                    (80, 580, "Must   hold valid business license.", 12),
                    (280, 30, "2", 10),
                ],
            ),
        ),
    )
    # 标题本身变了（Bid-Project-B）：虽在页眉带内，不能被剥掉，必须算作内容改变
    pdf_v3 = _write_pdf(
        tmp_path,
        "v3.pdf",
        lambda w: _make_text_page(
            w,
            [
                (60, 760, "Bid-Project-B | Page 2 of 3", 10),
                (80, 620, "1. Bidder qualification requirements.", 12),
                (80, 580, "Must hold valid business license.", 12),
                (280, 30, "2", 10),
            ],
        ),
    )

    r1 = parse_pdf_page(pdf_v1, 1)
    r2 = parse_pdf_page(pdf_v2, 2)
    r3 = parse_pdf_page(pdf_v3, 1)

    assert r1.page_content_sha256 == r2.page_content_sha256
    assert r1.page_content_sha256 != r3.page_content_sha256
    # 独立页码行标为 margin_noise=True，含标题的页眉行标为 False
    assert r2.bbox_index_json[0]["margin_noise"] is False
    assert r2.bbox_index_json[-1]["margin_noise"] is True
    for item in r2.bbox_index_json:
        assert r2.extracted_text[item["start"]:item["end"]]


def test_p1d_chinese_page_number_denoising_variants(tmp_path: Path):
    """补充中文页码格式（第 X 页 / 共 N 页 等）的双条件验证。"""
    from bid_precheck.pdf_parser import _build_lines

    opts = NativeParseOptions()

    def hash_of(lines_spec: list[tuple[str, float, float]]) -> tuple[str, list]:
        # lines_spec: [(text, top_ratio, bot_ratio)] on 800pt tall page
        chars: list[tuple[str, tuple[float, float, float, float] | None]] = []
        for idx, (txt, tr, br) in enumerate(lines_spec):
            if idx > 0:
                chars.append(("\n", None))
            y1 = 800.0 * (1.0 - tr)
            y0 = 800.0 * (1.0 - br)
            for c_i, ch in enumerate(txt):
                box = None if ch.isspace() else (60.0 + c_i * 8.0, y0, 68.0 + c_i * 8.0, y1)
                chars.append((ch, box))
        built = _build_lines(chars, (0.0, 0.0, 600.0, 800.0), 0, opts)
        frags = [ln.hash_fragment.strip() for ln in built if ln.hash_fragment and ln.hash_fragment.strip()]
        return hashlib.sha256("\n".join(frags).encode("utf-8")).hexdigest(), built

    h1, b1 = hash_of([
        ("某某政务云项目投标文件 第 1 页 / 共 10 页", 0.05, 0.07),
        ("正文：完全响应招标文件★条款。", 0.30, 0.32),
        ("第 1 页", 0.94, 0.96),
    ])
    h2, b2 = hash_of([
        ("某某政务云项目投标文件 第 2 页 / 共 11 页", 0.05, 0.07),
        ("正文：完全响应招标文件★条款。", 0.30, 0.32),
        ("共 11 页 / 第 2 页", 0.94, 0.96),
    ])
    h_title_changed, _ = hash_of([
        ("另一项目投标文件 第 2 页 / 共 11 页", 0.05, 0.07),
        ("正文：完全响应招标文件★条款。", 0.30, 0.32),
        ("第 2 页", 0.94, 0.96),
    ])
    h_body_digit_changed, _ = hash_of([
        ("某某政务云项目投标文件 第 1 页 / 共 10 页", 0.05, 0.07),
        ("正文：完全响应招标文件★条款。", 0.30, 0.32),
        ("第 1 页", 0.45, 0.47),  # 不在边距带内，必须保留
        ("第 1 页", 0.94, 0.96),
    ])

    assert h1 == h2
    assert h1 != h_title_changed
    assert h1 != h_body_digit_changed
    assert b1[-1].margin_noise is True
    assert b2[-1].margin_noise is True


def test_p1d_anti_false_drop_bottom_band_table_row(tmp_path: Path):
    """Schema 第五节测试 ⑥：表格末行落在底部 9% 边距带内，改动该行后指纹必须变化。"""
    p_a = _write_pdf(
        tmp_path,
        "bottom_a.pdf",
        lambda w: _make_text_page(
            w,
            [
                (80, 600, "Price Summary Table", 12),
                (80, 32, "Total Amount: 500000 CNY", 11),  # y=32 on 800pt => top=94.5%, inside footer 9%
                (290, 14, "1", 10),
            ],
        ),
    )
    p_b = _write_pdf(
        tmp_path,
        "bottom_b.pdf",
        lambda w: _make_text_page(
            w,
            [
                (80, 600, "Price Summary Table", 12),
                (80, 32, "Total Amount: 600000 CNY", 11),
                (290, 14, "1", 10),
            ],
        ),
    )
    ra = parse_pdf_page(p_a, 1)
    rb = parse_pdf_page(p_b, 1)

    assert ra.page_content_sha256 != rb.page_content_sha256
    total_entry = [x for x in ra.bbox_index_json if "500000" in ra.extracted_text[x["start"]:x["end"]]][0]
    assert total_entry["margin_noise"] is False
    assert total_entry["bbox"][1] >= 0.91


def test_p1d_anti_false_drop_body_standalone_digit_cell(tmp_path: Path):
    """Schema 第五节测试 ⑦：正文表格中单独成行的数字单元格（5 → 3）改动后指纹必须变化。"""
    p_5 = _write_pdf(
        tmp_path,
        "digit_5.pdf",
        lambda w: _make_text_page(
            w,
            [
                (80, 600, "Server Quantity", 12),
                (80, 420, "5", 12),  # 正文中部独立数字行
                (290, 30, "1", 10),
            ],
        ),
    )
    p_3 = _write_pdf(
        tmp_path,
        "digit_3.pdf",
        lambda w: _make_text_page(
            w,
            [
                (80, 600, "Server Quantity", 12),
                (80, 420, "3", 12),
                (290, 30, "1", 10),
            ],
        ),
    )
    r5 = parse_pdf_page(p_5, 1)
    r3 = parse_pdf_page(p_3, 1)

    assert r5.page_content_sha256 != r3.page_content_sha256
    cell_entry = [x for x in r5.bbox_index_json if r5.extracted_text[x["start"]:x["end"]] == "5"][0]
    assert cell_entry["margin_noise"] is False


# ---------- 4. 空白页、扫描页、带页眉扫描页与损页分类 ----------

def test_blank_scanned_and_corrupt_page_classification(tmp_path: Path):
    # (1) 纯空白页 -> ok，空串指纹
    blank_pdf = _write_pdf(tmp_path, "blank.pdf", lambda w: w.add_blank_page(595, 842))
    r_blank = parse_pdf_page(blank_pdf, 1)
    assert r_blank.parse_route == "native"
    assert r_blank.extracted_text == ""
    assert r_blank.bbox_index_json == []
    assert r_blank.page_content_sha256 == hashlib.sha256(b"").hexdigest()

    # (2) 纯扫描图页 -> PageFastFail
    scan_only_pdf = _write_pdf(
        tmp_path,
        "scan_only.pdf",
        lambda w: _make_text_page(w, [], image_rect=(40, 60, 540, 740)),
    )
    with pytest.raises(PageFastFail, match="大幅图片"):
        parse_pdf_page(scan_only_pdf, 1)

    # (3) Word 贴整页扫描图 + 自动页眉和页码 -> 仍判 PageFastFail（绝不漏页）
    scan_with_header_pdf = _write_pdf(
        tmp_path,
        "scan_header.pdf",
        lambda w: _make_text_page(
            w,
            [(60, 760, "Bid File", 10), (290, 30, "Page 5 of 10", 10)],
            image_rect=(40, 80, 550, 720),
        ),
    )
    with pytest.raises(PageFastFail, match="大幅图片"):
        parse_pdf_page(scan_with_header_pdf, 1)

    # (4) 正文页配小插图（例如 4% 面积公司徽标）-> 正常解析为 ok
    native_with_logo_pdf = _write_pdf(
        tmp_path,
        "native_logo.pdf",
        lambda w: _make_text_page(
            w,
            [(80, 600, "Company Qualification Statement and Commitment Letter.", 12)],
            image_rect=(460, 680, 560, 760),  # 8000 / 480000 = 1.67%
        ),
    )
    r_logo = parse_pdf_page(native_with_logo_pdf, 1)
    assert r_logo.parse_route == "native"
    assert "Company Qualification" in (r_logo.extracted_text or "")

    # (5) 坏文件与越界页码 -> PageFastFail
    corrupt_pdf = tmp_path / "corrupt.pdf"
    corrupt_pdf.write_bytes(b"%PDF-broken")
    with pytest.raises(PageFastFail):
        parse_pdf_page(corrupt_pdf, 1)
    with pytest.raises(PageFastFail):
        parse_pdf_page(blank_pdf, 9)


def test_large_image_pages_with_text_and_form_xobject_fast_fail(tmp_path: Path):
    """不论有多少原生文字，只要单张或合计图片占可见页面 >= 30%，一律报 PageFastFail（含 Form XObject）。"""
    # 1) 24 字页眉 + 页码 + 整页图 (40,80,550,720) ≈ 68%
    p1 = _write_pdf(
        tmp_path,
        "hdr24_scan.pdf",
        lambda w: _make_text_page(
            w,
            [(60, 760, "Beijing Example Tech Co Bid File", 10), (290, 30, "Page 1 of 10", 10)],
            image_rect=(40, 80, 550, 720),
        ),
    )
    with pytest.raises(PageFastFail, match="大幅图片"):
        parse_pdf_page(p1, 1)

    # 2) 一行小标题 + 大图 (60,100,540,720) ≈ 62%
    p2 = _write_pdf(
        tmp_path,
        "title_scan.pdf",
        lambda w: _make_text_page(
            w,
            [(60, 750, "1. Business License (copy)", 12)],
            image_rect=(60, 100, 540, 720),
        ),
    )
    with pytest.raises(PageFastFail, match="大幅图片"):
        parse_pdf_page(p2, 1)

    # 3) 两行说明 + 大图 (60,110,540,700) ≈ 59%
    p3 = _write_pdf(
        tmp_path,
        "twolines_scan.pdf",
        lambda w: _make_text_page(
            w,
            [
                (60, 750, "Attachment: Copy of valid business license.", 12),
                (60, 728, "Stamped with official company seal for verification.", 12),
            ],
            image_rect=(60, 110, 540, 700),
        ),
    )
    with pytest.raises(PageFastFail, match="大幅图片"):
        parse_pdf_page(p3, 1)

    # 4) Form XObject 内嵌图片（局部仅 2.08%，经页面变换放大到 500x600 / 480000 = 62.5%）+ 标题
    p4 = _write_pdf(
        tmp_path,
        "form_xobject_scan.pdf",
        lambda w: _make_form_image_page(
            w,
            [(60, 750, "1. Form Embedded License", 12)],
            form_scale=(5.0, 6.0),
            form_translate=(50.0, 100.0),
        ),
    )
    with pytest.raises(PageFastFail, match="大幅图片"):
        parse_pdf_page(p4, 1)

    # 5) 两张各占约 18% 的图片合计约 36% >= 30% + 正文文字 -> 同样报 PageFastFail
    p5 = _write_pdf(
        tmp_path,
        "two_mid_images.pdf",
        lambda w: _make_multi_image_page(
            w,
            [(60, 740, "Two certificates pasted on the same page with explanation.", 12)],
            image_rects=[
                (50, 420, 410, 660),  # 360 * 240 / 480000 = 18.0%
                (50, 120, 410, 360),  # 360 * 240 / 480000 = 18.0%
            ],
        ),
    )
    with pytest.raises(PageFastFail, match="大幅图片"):
        parse_pdf_page(p5, 1)

    # 对照：单张小图（约 4%）+ 正文仍正常解析为 ok
    p_small = _write_pdf(
        tmp_path,
        "small_img_ok.pdf",
        lambda w: _make_text_page(
            w,
            [(60, 600, "Normal tender response page with small company logo.", 12)],
            image_rect=(420, 660, 580, 780),  # 160 * 120 / 480000 = 4.0%
        ),
    )
    res_small = parse_pdf_page(p_small, 1)
    assert res_small.parse_route == "native"
    assert "Normal tender response" in (res_small.extracted_text or "")


# ---------- 5. Worker 本地单飞磁盘缓存 ----------

def test_pdf_disk_cache_single_flight_and_eviction(tmp_path: Path):
    downloads = 0
    mu = threading.Lock()
    payloads = {
        "k1": b"%PDF-payload-1-" + b"a" * 800,
        "k2": b"%PDF-payload-2-" + b"b" * 800,
        "k3": b"%PDF-payload-3-" + b"c" * 800,
    }

    class FakeStorage:
        def download_file(self, key: str, dest: Path) -> None:
            nonlocal downloads
            with mu:
                downloads += 1
            dest.write_bytes(payloads[key])

    now_val = [100.0]
    cache = PdfDiskCache(
        FakeStorage(),  # type: ignore[arg-type]
        root_dir=tmp_path,
        max_bytes=1800,
        ttl_seconds=60,
        clock=lambda: now_val[0],
    )
    cache_dir = cache.cache_dir
    assert cache_dir.exists()

    t_id, d1, d2, d3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    s1 = hashlib.sha256(payloads["k1"]).hexdigest()
    s2 = hashlib.sha256(payloads["k2"]).hexdigest()
    s3 = hashlib.sha256(payloads["k3"]).hexdigest()

    # 4 个线程并发取同一份文件：只下载一次
    results: list[bytes] = []
    barrier = threading.Barrier(4)

    def grab():
        barrier.wait(timeout=5)
        with cache.acquire(t_id, d1, s1, "k1") as p:
            results.append(p.read_bytes())

    threads = [threading.Thread(target=grab) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive()

    assert downloads == 1
    assert results == [payloads["k1"]] * 4

    # 引用计数保护：k1 正在使用中，装入 k2 + k3 超出 max_bytes 时只能淘汰空闲的 k2，绝不删 k1
    with cache.acquire(t_id, d1, s1, "k1") as p1_held:
        now_val[0] += 1.0
        with cache.acquire(t_id, d2, s2, "k2") as p2_held:
            assert p2_held.exists()
        now_val[0] += 1.0
        with cache.acquire(t_id, d3, s3, "k3") as p3_held:
            assert p3_held.exists()
            assert p1_held.exists()
            assert not (cache_dir / f"{t_id}_{d2}_{s2}.pdf").exists()

    # TTL 过期清理
    now_val[0] += 100.0
    with cache.acquire(t_id, d2, s2, "k2"):
        assert not (cache_dir / f"{t_id}_{d1}_{s1}.pdf").exists()

    cache.close()
    assert not cache_dir.exists()


def test_pdf_disk_cache_download_error_wakes_waiters_cleanly(tmp_path: Path, monkeypatch):
    from bid_precheck import pdf_cache

    # 首次下载失败前确认另一个线程已经取到同一下载状态，避免依赖调度速度。
    waiting = threading.Event()

    class WaitEvent(threading.Event):
        def wait(self, timeout=5):
            waiting.set()
            return super().wait(timeout)

    state = pdf_cache._InflightState
    monkeypatch.setattr(pdf_cache, "_InflightState", lambda **kw: state(event=WaitEvent(), **kw))

    attempts = 0
    mu = threading.Lock()

    class FlakyStorage:
        def download_file(self, key: str, dest: Path) -> None:
            nonlocal attempts
            with mu:
                attempts += 1
                cur = attempts
            if cur == 1:
                assert waiting.wait(5)
                raise ObjectNotFoundError(key)
            dest.write_bytes(b"ok")

    cache = PdfDiskCache(FlakyStorage(), cache_dir=tmp_path / "c", max_bytes=1024 * 1024)  # type: ignore[arg-type]
    t_id, d_id = uuid.uuid4(), uuid.uuid4()
    sha = hashlib.sha256(b"ok").hexdigest()

    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def fail_grab():
        barrier.wait(timeout=5)
        try:
            with cache.acquire(t_id, d_id, sha, "missing"):
                pass
        except ObjectNotFoundError as exc:
            errors.append(exc)

    threads = [threading.Thread(target=fail_grab) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive()

    assert attempts == 1
    assert len(errors) == 2
    assert list((tmp_path / "c").iterdir()) == []

    # 后续重试可以正常成功
    with cache.acquire(t_id, d_id, sha, "missing") as p:
        assert p.read_bytes() == b"ok"
    cache.close()


def test_pdf_disk_cache_sweeps_sigkilled_orphan_and_preserves_live_worker(tmp_path: Path):
    import select
    import subprocess
    import sys

    shared_root = tmp_path / "shared-pdfcache"
    orphan_marker = tmp_path / "orphan_dir.txt"

    script = f"""
import hashlib, pathlib, time, uuid
from bid_precheck.pdf_cache import PdfDiskCache

class FakeStorage:
    def download_file(self, key: str, dest: pathlib.Path) -> None:
        dest.write_bytes(b"%PDF-orphan-payload")

cache = PdfDiskCache(FakeStorage(), root_dir=pathlib.Path({str(shared_root)!r}))
t_id, d_id = uuid.uuid4(), uuid.uuid4()
sha = hashlib.sha256(b"%PDF-orphan-payload").hexdigest()
with cache.acquire(t_id, d_id, sha, "orphan.pdf") as p:
    assert p.exists()
pathlib.Path({str(orphan_marker)!r}).write_text(str(cache.cache_dir), encoding="utf-8")
print("READY", flush=True)
time.sleep(60)
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert select.select([proc.stdout], [], [], 10)[0], "缓存子进程未就绪"
        assert proc.stdout.readline().strip() == "READY"
        orphan_dir = Path(orphan_marker.read_text(encoding="utf-8"))
        assert orphan_dir.exists()
        assert list(orphan_dir.glob("*.pdf"))
        # 模拟 SIGKILL（kill -9）：atexit/finally 都不会执行，文件必然残留
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=5)

    assert orphan_dir.exists()

    class LiveStorage:
        def download_file(self, key: str, dest: Path) -> None:
            dest.write_bytes(b"%PDF-live-payload")

    # 另起一个活着的缓存（同时验证启动会清掉强杀孤儿，并保持自己的锁与文件）
    live_cache = PdfDiskCache(LiveStorage(), root_dir=shared_root)  # type: ignore[arg-type]
    try:
        assert not orphan_dir.exists()
        assert not (orphan_dir.parent / f".{orphan_dir.name}.lock").exists()
        sha_live = hashlib.sha256(b"%PDF-live-payload").hexdigest()
        with live_cache.acquire(uuid.uuid4(), uuid.uuid4(), sha_live, "live.pdf") as live_pdf:
            assert live_pdf.exists()
            # 再起第三个缓存实例：不得删掉活着的 live_cache 目录和正在使用的文件
            sweeper = PdfDiskCache(LiveStorage(), root_dir=shared_root)  # type: ignore[arg-type]
            try:
                assert live_cache.cache_dir.exists()
                assert live_pdf.exists()
            finally:
                sweeper.close()
            assert live_cache.cache_dir.exists()
            assert live_pdf.exists()
    finally:
        live_cache.close()
    assert not live_cache.cache_dir.exists()
    assert not (live_cache.cache_dir.parent / f".{live_cache.cache_dir.name}.lock").exists()


# ---------- 6. 端到端链路 + 页级只读 API + 权限/清理防护 ----------

def test_e2e_f4_pipeline_and_document_pages_api(client: TestClient, dev_settings: Settings, superuser, data):
    # 新建一个仅 a_biz 为成员的项目（a_tech 不是成员，b_admin 是跨企业用户）
    login(client, "a_biz")
    proj = client.post("/api/projects", json={"name": f"F4项目-{uuid.uuid4().hex[:6]}"}).json()
    pid = proj["id"]

    # 招标批次
    tb = client.post(f"/api/projects/{pid}/batches", json={"batch_type": "tender_init"}).json()
    tender_w = pypdf.PdfWriter()
    _make_text_page(tender_w, [(80, 600, "Tender Document", 12)])
    t_buf = io.BytesIO()
    tender_w.write(t_buf)
    assert (
        client.put(
            f"/api/batches/{tb['id']}/documents",
            content=t_buf.getvalue(),
            headers={"X-File-Name": quote("招标文件.pdf")},
        ).status_code
        == 201
    )
    assert client.post(f"/api/batches/{tb['id']}/seal").status_code == 200
    cp_set_id = _seed_locked_checkpoint_set(superuser, data["ids"]["ta"], pid, tb["id"], data["ids"]["ua_biz"])

    # 投标批次：第 1 页正常文本+页码，第 2 页纯空白，第 3 页纯扫描图
    bb = client.post(f"/api/projects/{pid}/batches", json={"batch_type": "bid"}).json()
    bid_w = pypdf.PdfWriter()
    _make_text_page(bid_w, [(80, 600, "Response to Tender Clause 1.", 12), (290, 30, "1", 10)])
    bid_w.add_blank_page(595, 842)
    _make_text_page(bid_w, [], image_rect=(40, 60, 540, 740))
    b_buf = io.BytesIO()
    bid_w.write(b_buf)
    up = client.put(
        f"/api/batches/{bb['id']}/documents",
        content=b_buf.getvalue(),
        headers={"X-File-Name": quote("投标文件.pdf")},
    )
    assert up.status_code == 201, up.text
    doc_id = up.json()["id"]
    assert client.post(f"/api/batches/{bb['id']}/seal").status_code == 200

    # 发起检查
    run = client.post(
        f"/api/projects/{pid}/review-runs",
        json={"bid_batch_id": bb["id"], "checkpoint_set_id": cp_set_id, "entry_mode": "formal"},
    )
    assert run.status_code == 201, run.text
    run_id = run.json()["id"]

    # 用真 F4 Worker 跑完本轮任务
    worker_db = Database(dev_settings.worker_conninfo(), 1, 4, name="f4-e2e-worker")
    worker_db.open()
    storage = ObjectStorage(dev_settings)
    cache = PdfDiskCache(storage)
    try:
        worker = ReviewWorker(
            worker_db,
            worker_id="f4-test-w1",
            handlers=JobHandlers(parse_page=make_native_parse_handler(storage, cache, dev_settings)),
        )
        steps = 0
        while worker.run_once():
            steps += 1
            assert steps < 30
    finally:
        cache.close()
        worker_db.close()

    # 校验检查总览与坏页报告
    status_resp = client.get(f"/api/review-runs/{run_id}")
    assert status_resp.status_code == 200
    body = status_resp.json()
    assert body["status"] == "completed"
    assert body["pages"]["total"] == 3
    assert body["pages"]["ok"] == 2
    assert body["pages"]["fast_fail"] == 1
    assert len(body["pages"]["failed_pages"]) == 1
    assert body["pages"]["failed_pages"][0]["page_no"] == 3
    assert "大幅图片" in body["pages"]["failed_pages"][0]["error_message"]

    # 校验页级只读接口（成员可读）
    pages_list = client.get(f"/api/documents/{doc_id}/pages")
    assert pages_list.status_code == 200
    rows = pages_list.json()
    assert [r["page_no"] for r in rows] == [1, 2, 3]
    assert rows[0]["parse_status"] == "ok" and rows[0]["parse_route"] == "native"
    assert rows[1]["parse_status"] == "ok" and rows[1]["page_content_sha256"] == hashlib.sha256(b"").hexdigest()
    assert rows[2]["parse_status"] == "fast_fail" and rows[2]["parse_route"] is None

    p1 = client.get(f"/api/documents/{doc_id}/pages/1")
    assert p1.status_code == 200
    p1_data = p1.json()
    assert "Response to Tender Clause 1." in p1_data["extracted_text"]
    assert len(p1_data["bbox_index_json"]) == 2
    for entry in p1_data["bbox_index_json"]:
        assert p1_data["extracted_text"][entry["start"]:entry["end"]]
    assert client.get(f"/api/documents/{doc_id}/pages/99").status_code == 404
    assert client.get(f"/api/documents/{doc_id}/pages/0").status_code == 422

    # 同租户非成员与跨租户用户均回 404
    login(client, "a_tech")
    assert client.get(f"/api/documents/{doc_id}/pages").status_code == 404
    assert client.get(f"/api/documents/{doc_id}/pages/1").status_code == 404
    login(client, "b_admin")
    assert client.get(f"/api/documents/{doc_id}/pages").status_code == 404
    assert client.get(f"/api/documents/{doc_id}/pages/1").status_code == 404

    # 结标清理后：成员回 410，非成员仍回 404
    superuser.execute("UPDATE app.projects SET purged_at = now() WHERE tenant_id = %s AND id = %s", (data["ids"]["ta"], pid))
    login(client, "a_biz")
    assert client.get(f"/api/documents/{doc_id}/pages").status_code == 410
    assert client.get(f"/api/documents/{doc_id}/pages/1").status_code == 410
    login(client, "a_tech")
    assert client.get(f"/api/documents/{doc_id}/pages").status_code == 404


def test_worker_pool_default_wires_native_parser_and_handles_missing_s3_object(
    client: TestClient, dev_settings: Settings, superuser, data
):
    """验证 run_worker_pool(handlers=None) 默认挂载 F4 真解析器，且 S3 丢件直接 FastFail 不死重试。"""
    login(client, "a_biz")
    proj = client.post("/api/projects", json={"name": f"F4Pool-{uuid.uuid4().hex[:6]}"}).json()
    pid = proj["id"]
    tb = client.post(f"/api/projects/{pid}/batches", json={"batch_type": "tender_init"}).json()
    tw = pypdf.PdfWriter()
    _make_text_page(tw, [(80, 600, "Tender", 12)])
    tbuf = io.BytesIO()
    tw.write(tbuf)
    client.put(f"/api/batches/{tb['id']}/documents", content=tbuf.getvalue(), headers={"X-File-Name": "t.pdf"})
    client.post(f"/api/batches/{tb['id']}/seal")
    cp_set_id = _seed_locked_checkpoint_set(superuser, data["ids"]["ta"], pid, tb["id"], data["ids"]["ua_biz"])

    bb = client.post(f"/api/projects/{pid}/batches", json={"batch_type": "bid"}).json()
    bw = pypdf.PdfWriter()
    _make_text_page(bw, [(80, 600, "Pool Real Native Parse", 12)])
    bbuf = io.BytesIO()
    bw.write(bbuf)
    up = client.put(f"/api/batches/{bb['id']}/documents", content=bbuf.getvalue(), headers={"X-File-Name": "b.pdf"})
    doc_id = up.json()["id"]
    client.post(f"/api/batches/{bb['id']}/seal")

    # 故意删掉 S3 对象以测 ObjectNotFoundError -> PageFastFail（1 次即结束）
    s3_key = superuser.execute("SELECT storage_path FROM app.documents WHERE id = %s", (doc_id,)).fetchone()["storage_path"]
    ObjectStorage(dev_settings).delete(s3_key)

    run_id = client.post(
        f"/api/projects/{pid}/review-runs",
        json={"bid_batch_id": bb["id"], "checkpoint_set_id": cp_set_id, "entry_mode": "formal"},
    ).json()["id"]

    pool_settings = dev_settings.model_copy(
        update={"worker_concurrency": 1, "worker_poll_interval_seconds": 0.05}
    )
    stop_ev = threading.Event()
    t = threading.Thread(target=run_worker_pool, args=(pool_settings,), kwargs={"stop_event": stop_ev})
    t.start()
    try:
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            st = client.get(f"/api/review-runs/{run_id}").json()
            if st["status"] == "completed":
                break
            time.sleep(0.05)
        else:
            pytest.fail("run_worker_pool 未在预期时间内完成任务")
    finally:
        stop_ev.set()
        t.join(timeout=5.0)

    page_row = client.get(f"/api/documents/{doc_id}/pages/1").json()
    assert page_row["parse_status"] == "fast_fail"
    assert "找不到原文件" in page_row["error_message"]
    attempts = superuser.execute(
        "SELECT attempt_count FROM app.review_jobs WHERE run_id = %s AND job_type = 'parse_page'",
        (run_id,),
    ).fetchone()["attempt_count"]
    assert attempts == 1


# ---------- 7. 公开 Dev 招标书抽样回归测试（无语料环境自动跳过） ----------

@pytest.mark.skipif(not SEED_CORPUS_DIR.exists(), reason="本地无招标预审种子语料")
def test_seed_tender_pdfs_regression():
    # 只读取明确选中的开发语料。候选盲测文件不参与工程断言。
    pdfs = {}
    for prefix in ("01", "02", "03", "04", "05", "06"):
        matches = list(SEED_CORPUS_DIR.glob(f"{prefix}_*.pdf"))
        assert len(matches) == 1, f"开发语料 {prefix} 应有且只有一份 PDF"
        pdfs[prefix] = matches[0]

    # 1) 空白分隔页 -> ok + 空文本
    for prefix, blank_page in [("01", 26), ("02", 26), ("04", 58)]:
        r = parse_pdf_page(pdfs[prefix], blank_page)
        assert r.parse_route == "native"
        assert r.extracted_text == ""
        assert r.bbox_index_json == []

    # 2) 01 第 29 页 ★ 坐标在左侧且框高合理
    r01_29 = parse_pdf_page(pdfs["01"], 29)
    assert "★" in (r01_29.extracted_text or "")
    star_items = [x for x in r01_29.bbox_index_json if "★" in r01_29.extracted_text[x["start"]:x["end"]]]
    assert len(star_items) >= 1
    assert star_items[0]["bbox"][0] < 0.45
    assert (star_items[0]["bbox"][3] - star_items[0]["bbox"][1]) >= 0.012

    # 3) Dev 标书代表页均成功产出且 bbox 合法
    samples = [
        ("01", 2), ("01", 12), ("02", 35), ("03", 5), ("04", 2),
        ("05", 3), ("06", 29),
    ]
    for prefix, pno in samples:
        res = parse_pdf_page(pdfs[prefix], pno)
        assert res.parse_route == "native"
        assert len(res.page_content_sha256) == 64
        assert res.bbox_index_json
        for item in res.bbox_index_json:
            x0, y0, x1, y1 = item["bbox"]
            assert 0.0 <= x0 < x1 <= 1.0
            assert 0.0 <= y0 < y1 <= 1.0
            assert res.extracted_text[item["start"]:item["end"]]


def test_worker_module_cli_entrypoint_no_double_import(client: TestClient, dev_settings: Settings, superuser, data):
    """以 `python -m bid_precheck.worker` 启动真实子进程跑完 3 页 PDF（防 __main__ 双重导入导致类对象分裂）。"""
    import subprocess
    import sys

    login(client, "a_biz")
    proj = client.post("/api/projects", json={"name": f"F4CLI-{uuid.uuid4().hex[:6]}"}).json()
    pid = proj["id"]
    tb = client.post(f"/api/projects/{pid}/batches", json={"batch_type": "tender_init"}).json()
    tw = pypdf.PdfWriter()
    _make_text_page(tw, [(80, 600, "Tender", 12)])
    tbuf = io.BytesIO()
    tw.write(tbuf)
    assert client.put(f"/api/batches/{tb['id']}/documents", content=tbuf.getvalue(), headers={"X-File-Name": "t.pdf"}).status_code == 201
    assert client.post(f"/api/batches/{tb['id']}/seal").status_code == 200
    cp_set_id = _seed_locked_checkpoint_set(superuser, data["ids"]["ta"], pid, tb["id"], data["ids"]["ua_biz"])

    bb = client.post(f"/api/projects/{pid}/batches", json={"batch_type": "bid"}).json()
    bw = pypdf.PdfWriter()
    _make_text_page(bw, [(80, 600, "CLI Native Page", 12)])
    bw.add_blank_page(595, 842)
    _make_text_page(bw, [], image_rect=(40, 60, 540, 740))
    bbuf = io.BytesIO()
    bw.write(bbuf)
    up = client.put(f"/api/batches/{bb['id']}/documents", content=bbuf.getvalue(), headers={"X-File-Name": "cli_bid.pdf"})
    assert up.status_code == 201
    assert client.post(f"/api/batches/{bb['id']}/seal").status_code == 200

    run_id = client.post(
        f"/api/projects/{pid}/review-runs",
        json={"bid_batch_id": bb["id"], "checkpoint_set_id": cp_set_id, "entry_mode": "formal"},
    ).json()["id"]

    proc = subprocess.Popen(
        [sys.executable, "-m", "bid_precheck.worker"],
        env={
            **os.environ,
            "WORKER_POLL_INTERVAL_SECONDS": "0.1",
            "WORKER_PARSE_ONLY": "true",
            # 显式覆盖宿主环境和 .env，确保 F4 只走原生解析。
            "VLM_ENABLED": "false",
            "LLM_API_KEY": "",
            "VLM_API_KEY": "",
            "EMBEDDING_API_KEY": "",
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            st = client.get(f"/api/review-runs/{run_id}").json()
            if st["status"] == "completed":
                break
            assert proc.poll() is None, f"Worker 子进程提前退出：{proc.stderr.read()}"
            time.sleep(0.1)
        else:
            pytest.fail("Worker 子进程未在预期时间内完成任务")
    finally:
        proc.terminate()
        try:
            proc.communicate(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate(timeout=5.0)

    final = client.get(f"/api/review-runs/{run_id}").json()
    assert final["execution_receipt"]["zero_executed"] and final["execution_receipt"]["incomplete_check"]
    assert final["pages"]["ok"] == 2
    assert final["pages"]["fast_fail"] == 1
    assert "大幅图片" in final["pages"]["failed_pages"][0]["error_message"]


@pytest.mark.parametrize("footer", ["Equipment)", "Date:    /    /"])
def test_margin_keeps_last_table_row_and_signature(tmp_path, footer):
    pdf = _write_pdf(tmp_path, "footer.pdf", lambda w: _make_text_page(
        w, [(42, 63, footer, 10), (300, 25, "31", 10)]
    ))
    page = parse_pdf_page(pdf, 1)
    noise = {page.extracted_text[b["start"]:b["end"]] for b in page.bbox_index_json if b["margin_noise"]}
    assert noise == {"31"}
    assert footer.split()[0] in page.extracted_text


@pytest.mark.parametrize("depth", [15, 16, 32])
def test_nested_form_never_silently_skips_image(tmp_path, depth):
    path = _write_pdf(tmp_path, "forms.pdf", lambda w: _make_form_image_page(
        w, [(40, 760, "Title", 12)], depth=depth
    ))
    with pytest.raises(PageFastFail, match="大幅图片" if depth < 32 else "嵌套过深"):
        parse_pdf_page(path, 1)


@pytest.mark.parametrize("heights", [(57, 69, 114), (114, 69, 57), (120, 120), (240,), (57, 69, 113)])
def test_combined_image_exact_threshold(tmp_path, heights):
    y, rects = 0, []
    for h in heights:
        rects.append((0, y, 600, y + h))
        y += h
    path = _write_pdf(tmp_path, "areas.pdf", lambda w: _make_multi_image_page(
        w, [(20, 680, "Cover", 12)], rects
    ))
    if sum(heights) >= 240:
        with pytest.raises(PageFastFail, match="大幅图片"):
            parse_pdf_page(path, 1)
    else:
        assert parse_pdf_page(path, 1).extracted_text == "Cover"


def test_inherited_page_box_used_for_both_images_and_text(tmp_path):
    def build(w):
        for image in (None, (20, 10, 280, 310)):
            _make_text_page(w, [(30, 350, "Header", 12)], width=300, height=400, image_rect=image)
            page = w.pages[-1]
            page["/Parent"][pypdf.generic.NameObject("/MediaBox")] = page.pop("/MediaBox")
    path = _write_pdf(tmp_path, "inherited.pdf", build)
    x, y, *_ = parse_pdf_page(path, 1).bbox_index_json[0]["bbox"]
    assert x == pytest.approx(0.1, abs=0.01) and 0.08 < y < 0.13
    with pytest.raises(PageFastFail, match="大幅图片"):
        parse_pdf_page(path, 2)


@pytest.mark.parametrize("method", ["get_matrix", "get_bounds"])
def test_unreadable_image_geometry_is_visible_failure(tmp_path, monkeypatch, method):
    path = _write_pdf(tmp_path, "unreadable.pdf", lambda w: _make_form_image_page(w, [(20, 760, "Title", 12)]))

    def broken(*args):
        raise pdfium.PdfiumError("invalid geometry")

    monkeypatch.setattr(pdfium.PdfObject, method, broken)
    with pytest.raises(PageFastFail, match="图片范围"):
        parse_pdf_page(path, 1)


def test_shared_cache_only_sweeps_owned_files_and_locks_before_mkdir(tmp_path, monkeypatch):
    parent = tmp_path / "shared"
    parent.mkdir(mode=0o755)
    parent_mode = parent.stat().st_mode
    root = parent / "bid-precheck-pdfcache"
    root.mkdir(mode=0o700)
    foreign_files = []
    for base in (parent, root):
        (base / "worker-billing").mkdir()
        for name in ("unrelated.pdf", ".tmp-other", "worker-billing/keep.txt"):
            foreign = base / name
            foreign.write_bytes(b"keep")
            foreign_files.append(foreign)
    unmarked = root / ("worker-1-" + "a" * 32)
    unmarked.mkdir()
    (root / f".{unmarked.name}.lock").touch()
    target = unmarked / f"{uuid.uuid4()}_{uuid.uuid4()}_{'a' * 64}.pdf"
    target.write_bytes(b"keep")
    foreign_files.append(target)
    original = Path.mkdir
    swept = []

    def mkdir_and_sweep(path, *args, **kwargs):
        original(path, *args, **kwargs)
        if path.parent == root and path.name.startswith("worker-"):
            PdfDiskCache._sweep_orphans(root)
            swept.append(path.exists())

    monkeypatch.setattr(Path, "mkdir", mkdir_and_sweep)
    storage = ObjectStorage(Settings())

    def download(bucket, key, out):
        assert os.fstat(out.fileno()).st_mode & 0o777 == 0o600
        out.write(b"private")

    monkeypatch.setattr(storage.client, "download_fileobj", download)
    cache = PdfDiskCache(storage, root_dir=parent)
    assert swept == [True]
    assert cache.cache_dir.parent == root
    assert cache.cache_dir.stat().st_mode & 0o777 == 0o700
    lock = root / f".{cache.cache_dir.name}.lock"
    assert lock.stat().st_mode & 0o777 == 0o600
    with cache.acquire(uuid.uuid4(), uuid.uuid4(), "a" * 64, "test") as pdf:
        assert pdf.stat().st_mode & 0o777 == 0o600
        cache.close()
        PdfDiskCache._sweep_orphans(root)
        assert pdf.read_bytes() == b"private"
        assert lock.exists()
    assert not lock.exists() and not cache.cache_dir.exists()
    assert parent.stat().st_mode == parent_mode
    assert all(path.read_bytes() == b"keep" for path in foreign_files)


def _marked_orphan(parent):
    root = parent / "bid-precheck-pdfcache"
    root.mkdir(mode=0o700)
    directory = root / f"worker-1-{uuid.uuid4().hex}"
    directory.mkdir(mode=0o700)
    lock = root / f".{directory.name}.lock"
    lock.write_bytes(_MARKER)
    lock.chmod(0o600)
    for digest in ("a", "b"):
        (directory / f"{uuid.uuid4()}_{uuid.uuid4()}_{digest * 64}.pdf").write_bytes(b"cached")
    return directory, lock


def test_不可读孤儿不影响新缓存启动且保留标记待重试(tmp_path, caplog):
    directory, lock = _marked_orphan(tmp_path)
    other = directory.parent / "keep.pdf"
    other.write_bytes(b"keep")
    directory.chmod(0o000)
    try:
        cache = PdfDiskCache(ObjectStorage(Settings()), root_dir=tmp_path)
        try:
            assert cache.cache_dir.is_dir() and lock.read_bytes() == _MARKER
            assert "缓存目录" in caplog.text and str(directory) not in caplog.text
        finally:
            cache.close()
    finally:
        directory.chmod(0o700)
    assert len(list(directory.iterdir())) == 2
    PdfDiskCache._sweep_orphans(directory.parent)
    assert not lock.exists() and not directory.exists()
    assert other.read_bytes() == b"keep"


@pytest.mark.parametrize("operation", ["lstat", "unlink"])
def test_孤儿单文件消失或删除受阻不妨碍其余文件清理(tmp_path, monkeypatch, operation):
    directory, lock = _marked_orphan(tmp_path)
    original = getattr(Path, operation)
    interrupted = []

    def interrupt_first(path, *args, **kwargs):
        if path.parent == directory and not interrupted:
            interrupted.append(path)
            if operation == "lstat":
                path.unlink()
                raise FileNotFoundError
            raise PermissionError
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, operation, interrupt_first)
        PdfDiskCache._sweep_orphans(directory.parent)
    assert len(interrupted) == 1
    if operation == "unlink":
        assert lock.read_bytes() == _MARKER and list(directory.iterdir()) == interrupted
        PdfDiskCache._sweep_orphans(directory.parent)
    assert not directory.exists() and not lock.exists()


@pytest.mark.parametrize("kind", ["shared", "symlink"])
def test_refuse_unsafe_cache_root_without_chmod_or_cleanup(tmp_path, kind):
    root = tmp_path / "bid-precheck-pdfcache"
    if kind == "symlink":
        root.symlink_to(tmp_path, target_is_directory=True)
    else:
        root.mkdir()
        root.chmod(0o755)
    marker = root / "keep.pdf"
    marker.write_bytes(b"keep")
    mode = root.stat().st_mode
    with pytest.raises(PermissionError):
        PdfDiskCache(ObjectStorage(Settings()), root_dir=tmp_path)
    assert marker.read_bytes() == b"keep" and root.stat().st_mode == mode


def test_按项目回收在用缓存与空闲清扫(tmp_path):
    class Storage:
        def download_file(self, name, path):
            path.write_bytes(b"pdf")

    now = [0]
    cache = PdfDiskCache(Storage(), cache_dir=tmp_path / "cache", ttl_seconds=5, clock=lambda: now[0])
    tenant, project = uuid.uuid4(), uuid.uuid4()

    def acquire(t):
        return cache.acquire(t, uuid.uuid4(), "b"*64, "file", project_id=project)

    try:
        with acquire(tenant) as idle, acquire(uuid.uuid4()) as other:
            pass
        with acquire(tenant) as busy:
            result = cache.evict_project(tenant, project)
            assert result["remaining"] == result["deleted"] == 1
            assert not idle.exists() and busy.exists() and other.exists()
        assert not busy.exists() and other.exists()
        assert cache.sweep_expired() == 0
        now[0] = 5
        stop = threading.Event()
        worker = ReviewWorker(None, cache=cache)
        worker.run_once = lambda: stop.set() or False
        worker.run_forever(stop)
        assert not other.exists() and cache.sweep_expired() == 0
    finally:
        cache.close()
