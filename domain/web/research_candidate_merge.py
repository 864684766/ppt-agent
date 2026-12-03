"""合并每轮检查通过的网页候选，使用完整URL做确定性去重。"""

from models.web.research_contract import ResearchCandidate, SearchReview
from models.web.search_web_contract import WebSearchItem


def merge_research_candidates(*, accepted: list[ResearchCandidate], candidates: list[WebSearchItem],
                              review: SearchReview, strategy: str) -> list[ResearchCandidate]:
    """合并本轮相关候选并保留搜索来源，不修改原状态；虚构编号被忽略。"""
    result = [ResearchCandidate(candidate_id=x["candidate_id"], title=x["title"], url=x["url"],
              snippet=x["snippet"], engines=list(x["engines"]),
              search_strategies=list(x["search_strategies"])) for x in accepted]
    by_url = {item["url"]: item for item in result}
    relevant = set(review.relevant_ids)
    for item in candidates:
        if item["candidate_id"] not in relevant:
            continue
        current = by_url.get(item["url"])
        if current is None:
            current = ResearchCandidate(candidate_id=item["candidate_id"], title=item["title"], url=item["url"],
                                        snippet=item["snippet"], engines=[], search_strategies=[])
            result.append(current)
            by_url[item["url"]] = current
        for engine in item["engines"]:
            if engine not in current["engines"]:
                current["engines"].append(engine)
        if strategy not in current["search_strategies"]:
            current["search_strategies"].append(strategy)
    return result
