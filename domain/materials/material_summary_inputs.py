"""将网页和文件提炼结果转换为通用汇总输入；不调用模型或登记资料。"""

from collections.abc import Mapping, Sequence
from typing import Any
from hashlib import sha256
from uuid import uuid4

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
    seen_point_ids = set()
    for item in extractions:
        source_id = item["candidate_id"]
        if not source_id or source_id in seen:
            raise ValueError("网页候选编号不能为空或重复。")
        seen.add(source_id)
        for point in item["points"]:
            if set(point["candidate_ids"]) != {source_id}:
                raise ValueError("网页要点来源与对应候选不一致。")
            # 同一网页可能提炼出新要点。按正文生成编号，预览与正式结果可识别同一条。
            content = point["content"]
            content_hash = sha256(content.encode("utf-8")).hexdigest()
            point_id = f"web:{source_id}:{content_hash}"
            # 同页多个分段可能返回相同正文，汇总只接收一条以保持编号唯一。
            if point_id in seen_point_ids:
                continue
            seen_point_ids.add(point_id)
            result.append(MaterialInputPoint(point_id=point_id, content=content,
                          references=[MaterialReference(kind="web", source_id=source_id)]))
    return result

def outline_input_points(*, previous: list[dict], outline: dict | None, user_message: str,
                         user_quotes: list[str]) -> list[dict]:
    """合并当前主题的已有资料、旧大纲和用户正文摘录，返回供图保存的独立列表。

    previous 保留原始引用。outline 只补入无法从旧要点还原的正文。
    user_message 必须是未拼接追问的本轮输入。
    """
    points = list(previous)
    seen = {point["content"] for point in points}
    # 仅收录能在用户原话中找到的片段，防止把模型自行补写的内容标成用户提供。
    quotes = [quote.strip() for quote in user_quotes if quote.strip() in user_message]
    bullets = [bullet["content"] for slide in (outline or {}).get("slides", [])
               for bullet in slide["bullets"]]
    # 问答和选项留在交互层，正文只从用户摘录或已有页面中补入。
    for kind, fragments in (("outline", bullets), ("user", quotes)):
        for fragment in fragments:
            content = fragment.strip()
            if not content or content in seen:
                continue
            seen.add(content)
            # 主题切换后旧页面仍在前端，为新正文分配独立编号，避免与旧页面冲突。
            points.append(MaterialInputPoint(
                point_id=f"{kind}:{uuid4().hex}", content=content,
                references=[MaterialReference(kind=kind, source_id=kind)],
            ).model_dump())
    return points
