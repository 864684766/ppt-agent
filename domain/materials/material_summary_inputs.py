"""将网页和文件提炼结果转换为通用汇总输入；不调用模型或登记资料。"""

from collections.abc import Mapping, Sequence
from typing import Any

from models.materials.file_extraction import FileExtraction
from models.materials.material_summary import MaterialInputPoint, MaterialReference


def file_summary_points(*, extraction: FileExtraction, source_id: str, allow_partial: bool = False) -> list[MaterialInputPoint]:
    """转换文件已提炼要点；块号只在对应来源内有效。"""
    if extraction.status != "completed" and not allow_partial:
        raise ValueError("文件提炼尚未完成，不能当作完整资料汇总。")
    if not source_id.strip():
        raise ValueError("文件来源编号不能为空。")
    return [MaterialInputPoint(point_id=f"file:{source_id}:{index}", content=point.content,
            references=[MaterialReference(kind="file", source_id=source_id, block_ids=point.block_ids)])
            for index, point in enumerate(extraction.points, 1)]


def web_summary_points(*, extractions: Sequence[Mapping[str, Any]]) -> list[MaterialInputPoint]:
    """转换网页单页要点；检查每条要点只引用对应的实际网页候选编号。"""
    result = []
    seen = set()
    for item in extractions:
        source_id = item["candidate_id"]
        if not source_id or source_id in seen:
            raise ValueError("网页候选编号不能为空或重复。")
        seen.add(source_id)
        for index, point in enumerate(item["points"], 1):
            if set(point["candidate_ids"]) != {source_id}:
                raise ValueError("网页要点来源与对应候选不一致。")
            result.append(MaterialInputPoint(point_id=f"web:{source_id}:{index}", content=point["content"],
                          references=[MaterialReference(kind="web", source_id=source_id)]))
    return result

def conversation_points(*, previous: list[dict], outline: dict | None, user_message: str,
                        user_quotes: list[str], reply: str | None) -> list[dict]:
    """合并已有资料、旧大纲、当前用户摘录和助手正文，返回供图保存的独立列表。

    previous 保留原始引用。outline 只补入无法从旧要点还原的正文。
    user_message 必须是未拼接追问的本轮输入，reply 不包含单独的卡片字段。
    """
    points = list(previous)
    seen = {point["content"] for point in points}
    # 仅收录能在用户原话中找到的片段，防止把模型自行补写的内容标成用户提供。
    quotes = [quote.strip() for quote in user_quotes if quote.strip() in user_message]
    bullets = [bullet["content"] for slide in (outline or {}).get("slides", [])
               for bullet in slide["bullets"]]
    # chat 答复按段落保留。追问、选项以及任务进度都不从工作流 message 中读取。
    paragraphs = (reply or "").splitlines()
    for kind, fragments in (("outline", bullets), ("user", quotes), ("assistant", paragraphs)):
        for fragment in fragments:
            content = fragment.strip()
            if not content or content in seen:
                continue
            seen.add(content)
            # 同类对话共用来源编号，每条要点单独编号，不伪造网页地址或文件块。
            points.append(MaterialInputPoint(
                point_id=f"{kind}:{len(points) + 1}", content=content,
                references=[MaterialReference(kind=kind, source_id=kind)],
            ).model_dump())
    return points
