"""上传 PDF 的准入检查。

- 不是 PDF / 已损坏：拒收
- 有打开密码（不输密码打不开）：拒收，请用户去掉密码
- 只有权限密码（能打开，只限制打印或复制）：照常接收
- 0 页：拒收
大小上限在接收文件时边收边卡（routes/documents.py），不在这里。

用 pypdfium2（BSD-3 / Apache-2.0）。它打开文件时只读文件目录，不逐页解析，2505 页、413 MB 的文件数页数几乎不花时间。
"""

import threading
from pathlib import Path

import pypdfium2 as pdfium

# PDFium 不是线程安全的。即使处理不同文件，同一进程里从打开到关闭都得串行。
# F4 Worker 也不能用多线程并发调 PDFium，同进程的调用要共用这把锁。
_PDFIUM_LOCK = threading.Lock()


class RejectedFile(Exception):
    """文件不合格；message 直接给用户看。"""


def inspect_pdf(path: Path) -> int:
    """返回页数；不合格抛 RejectedFile。"""
    with _PDFIUM_LOCK:
        try:
            doc = pdfium.PdfDocument(str(path))
        except pdfium.PdfiumError as e:
            if getattr(e, "err_code", None) == pdfium.raw.FPDF_ERR_PASSWORD:
                raise RejectedFile("这个 PDF 设了打开密码，请去掉打开密码后重新上传") from e
            raise RejectedFile("这个文件不是有效的 PDF，或者已经损坏") from e
        try:
            pages = len(doc)
        finally:
            doc.close()
    if pages == 0:
        raise RejectedFile("这个 PDF 没有页面")
    return pages
