"""HTTP读取适配器交给业务层的网页内容，不包含项目登记信息。"""

from dataclasses import dataclass
from typing import TypedDict


class WebpageLink(TypedDict):
    """静态HTML中的链接文本与绝对地址；不保证链接可访问。"""
    text: str  # 可见链接文字。
    url: str  # 以最终页面地址解析的HTTP(S)绝对地址。


@dataclass(frozen=True, slots=True)
class WebpageContent:
    """创建方为网页适配器；业务层读取后生成公开工具结果。"""

    # 跟随HTTP或静态HTML跳转后实际读取的地址。
    final_url: str
    # HTML的title文本；PDF或不存在时为空，不由模型猜测。
    title: str
    # HTML正文或PDF文字/OCR结果，未按工具max_chars截断。
    text: str
    # 完成读取时的UTC时间，ISO 8601格式，非网页发布日期。
    fetched_at: str
    links: tuple[WebpageLink, ...] = ()  # 最多100条去重链接，可能不完整。


@dataclass(frozen=True, slots=True)
class WebpageReadResult:
    """业务层截断后的内部结果，工具选择字段后再形成公开字典。"""

    # 实际输入地址，去首尾空白。
    requested_url: str
    # 原始提取结果，提供标题、最终地址、抓取时间及原文本长度。
    content: WebpageContent
    # 根据max_chars截取的返回正文。
    text: str
    # 原文本是否超过返回字符上限。
    truncated: bool
