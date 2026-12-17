"""从已经取得的 HTML 中收集网页标题和链接，供网页读取流程使用。

本模块使用 Python 标准库 HTMLParser，读取的是传入的 HTML 字符串。
调用方负责下载网页。本解析器不访问链接，也不运行网页里的 JavaScript。
"""

from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urldefrag
from models.web.webpage_content import WebpageLink


class HtmlLinkExtractor(HTMLParser):
    """在解析 HTML 时收集 title 文字和带文字的 a 链接。

    调用方先传入当前网页的最终地址作为 base_url，再调用 feed(html) 和
    close()。解析完成后，title_parts 保存标题文字片段，links 保存链接列表。
    每个实例用于解析一个网页，不负责判断链接是否是用户需要的文章。
    """

    def __init__(self, base_url: str) -> None:
        """初始化解析状态；base_url 是重定向后的网页地址，用于解析相对链接。"""
        # super() 初始化父类 HTMLParser。开启后，HTML 字符引用（如 &amp;）会还原成文字。
        super().__init__(convert_charrefs=True)
        # 当前页面地址，例如 https://example.com/news/list。
        self.base_url = base_url
        # title 文字可能分多次传给 handle_data，因此先按顺序保存片段。
        self.title_parts: list[str] = []
        # True 表示解析位置位于 <title> 与 </title> 之间。
        self.in_title = False
        # 当前 <a> 的 href 属性；None 表示当前没有需要收集的链接地址。
        self.href: str | None = None
        # 当前链接的文字片段；到 </a> 时再拼接为显示文字。
        self.fragments: list[str] = []
        # 最终结果，每项有 text 和 url，最多保留 100 个不同地址。
        self.links: list[WebpageLink] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """遇到开始标签时由 HTMLParser 调用；tag 是标签名，attrs 是属性名和值的列表。"""
        # 例如 <title>新闻</title>，先标记进入标题，后续文字由 handle_data 收集。
        if tag == 'title':
            self.in_title = True
        # 例如 <a href="/news">新闻</a>，先保存 href，并清空上一条链接的文字。
        if tag == 'a':
            # dict(attrs) 将属性列表转成字典；get 在缺少 href 时返回 None。
            self.href = dict(attrs).get('href')
            self.fragments = []

    def handle_data(self, data: str) -> None:
        """遇到标签之间的文字时由 HTMLParser 调用；data 是本次收到的文字片段。"""
        # 标题和链接内的文字分别存储；普通正文不在此解析。
        if self.in_title:
            self.title_parts.append(data)
        if self.href is not None:
            self.fragments.append(data)

    def handle_endtag(self, tag: str) -> None:
        """遇到结束标签时由 HTMLParser 调用；结束 a 标签时检查并保存当前链接。"""
        if tag == 'title':
            self.in_title = False
        # 其他结束标签不需要保存链接；缺少 href 的 <a> 也没有可访问的地址。
        if tag != 'a' or self.href is None:
            return
        try:
            # urljoin 用网页地址补全相对路径；urldefrag 去掉 # 后的页内位置。
            # 例如 /news#top 会变成 https://example.com/news。
            url = urldefrag(urljoin(self.base_url, self.href))[0]
            # urlsplit 将地址拆成协议、主机等部分，供下方检查。
            parts = urlsplit(url)
        except ValueError:
            # 无法解析的地址不加入结果，清除当前链接状态后继续处理页面其他内容。
            self.href = None
            return
        # 拼接链接文字，压缩连续空白，并限制为前 200 个字符。
        title = ' '.join(''.join(self.fragments).split())[:200]
        # 只收集有文字、带主机名且不含内嵌账号密码的 HTTP(S) 链接。
        if title and parts.scheme in {'http', 'https'} and parts.hostname and not parts.username and not parts.password:
            # 完整地址去重，保留首次出现的文字；最多返回 100 项。
            if url not in {item['url'] for item in self.links} and len(self.links) < 100:
                self.links.append({'text': title, 'url': url})
        # 当前 a 标签处理完毕，避免后面的普通文字进入这条链接。
        self.href = None
