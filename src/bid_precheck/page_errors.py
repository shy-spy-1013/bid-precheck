"""只对外展示受控的逐页提示。旧数据也在读取时过滤，不能把任务日志带到页面上。"""

LARGE_IMAGE_PAGE_MSG = "这一页有大幅图片（可能是扫描件），图片里的内容系统还没有读，请人工核对"
IMAGE_ONLY_PAGE_MSG = "这一页只有图片、没有可读文字，图片里的内容系统还没有读，请人工核对"
UNREADABLE_IMAGE = "这一页的图片范围无法确认，请人工核对"
DEEP_FORM = "这一页的图文嵌套过深，无法完整读取，请人工核对"
MISSING_PDF = "找不到原文件，请重新上传或人工核对"
TIMEOUT = "这一页读取超时，请人工核对"
SKEWED = "这一页扫描件严重倾斜，无法可靠读取，请人工核对"
GENERIC = "这一页无法可靠读取，请人工核对"


def public_page_error(message: str | None) -> str | None:
    if message is None:
        return None
    if message in (LARGE_IMAGE_PAGE_MSG, IMAGE_ONLY_PAGE_MSG, UNREADABLE_IMAGE, DEEP_FORM, MISSING_PDF, TIMEOUT):
        return message
    if message.startswith("租约超时"):
        return TIMEOUT
    if "扫描件严重倾斜" in message:
        return SKEWED
    return GENERIC
