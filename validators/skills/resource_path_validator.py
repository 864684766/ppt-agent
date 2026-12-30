"""技能文本相对路径的纯校验，不访问磁盘。"""

import re

# 仅接受可读的文件名，排除设备名、路径跳转、不可见控制符和 Windows 备用数据流。
_RESOURCE = re.compile(r"(?:references|templates)/(?:[\w-][\w. -]*/)*[\w-][\w. -]*\.(?:md|txt)", re.I)


def validate_resource_path(resource_path: str) -> str:
    """检查模型选择的相对路径，返回未改写的原值。文件存在性和链接检查留给磁盘适配器。"""
    # 根目录只开放固定入口，其他文件必须属于许可的文本目录。
    if resource_path == "SKILL.md":
        return resource_path
    if len(resource_path) > 240 or not _RESOURCE.fullmatch(resource_path):
        raise ValueError("资源必须是 references 或 templates 中的 .md 或 .txt 相对路径。")
    for part in resource_path.split("/"):
        if part.endswith((" ", ".")) or re.fullmatch(r"CON|PRN|AUX|NUL|COM\d|LPT\d", part.split(".")[0].strip(), re.I):
            raise ValueError("无效的资源文件名。")
    return resource_path
