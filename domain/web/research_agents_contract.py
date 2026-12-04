"""资料收集流程所需的子Agent接口；不绑定具体模型或SDK实现。"""

from typing import Protocol

from models.web.research_contract import SearchReview
from models.web.search_web_contract import WebSearchItem
from models.web.web_research_summary import WebPageExtraction


class WebResearchAgentContract(Protocol):
    """网页研究的搜索、候选检查和单页提炼能力。"""

    async def search(self, *, question: str, feedback: str) -> tuple[str, list[WebSearchItem]]:
        """返回本轮搜索词和候选；搜索工具由宿主注入。"""
        ...
    async def review(self, *, question: str, candidates: list[WebSearchItem]) -> SearchReview:
        """按用户问题检查候选，返回相关编号及反馈。"""
        ...

    async def extract_page(self, *, question: str, page: dict) -> WebPageExtraction:
        """根据本页正文提炼要点和跟进链接。"""
        ...
