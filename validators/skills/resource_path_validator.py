"""技能文本相对路径的纯校验，不访问磁盘。"""

import re

# 脚本仅开放常用源码文本，不解析、不导入、不执行。目录与扩展名分别约束。
_RESOURCE = re.compile(r"(?:[\w-][\w. -]*/)*[\w-][\w. -]*", re.I)
_EXTENSIONS = {"references": (".md", ".txt"), "templates": (".md", ".txt"),
               "scripts": (".py", ".js", ".mjs", ".ts", ".ps1", ".sh")}


def validate_resource_path(resource_path: str) -> str:
    """检查模型选择的相对路径，返回未改写的原值。文件存在性和链接检查留给磁盘适配器。"""
    # 根目录只开放固定入口，其他文件必须属于许可的文本目录。
    if resource_path == "SKILL.md":
        return resource_path
    folder, _, filename = resource_path.partition("/")
    if (len(resource_path) > 240 or not _RESOURCE.fullmatch(filename)
            or not filename.lower().endswith(_EXTENSIONS.get(folder, ()))):
        raise ValueError("技能文件目录或扩展名不在允许的文本范围内。")
    for part in resource_path.split("/"):
        if part.endswith((" ", ".")) or re.fullmatch(r"CON|PRN|AUX|NUL|COM\d|LPT\d", part.split(".")[0].strip(), re.I):
            raise ValueError("无效的资源文件名。")
    return resource_path
