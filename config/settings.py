"""集中读取配置；系统环境变量优先于项目根目录的 .env 文件。"""

from pathlib import Path
from typing import Literal

from models.skills.skill_decision import SkillOperation

from pydantic import Field, SecretStr, field_validator
from urllib.parse import urlsplit
from pydantic_settings import BaseSettings, SettingsConfigDict


# 使用绝对路径，避免 IDE 的工作目录变化导致读取另一份 .env。
PROJECT_ROOT = Path(__file__).resolve().parent.parent
ModelTask = Literal["outline", "template_analysis", "ppt_generation"]


class Settings(BaseSettings):
    """应用启动和模型路由配置。

    环境变量名与字段名对应，例如 app_port 对应 APP_PORT。
    模型和密钥在接入模型时使用，当前启动健康服务无需填写。
    """

    model_config = SettingsConfigDict(
        # 后列文件覆盖前面的同名配置，系统环境变量优先于两个文件。
        env_file=(PROJECT_ROOT / "config/skill_operations.env", PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        str_strip_whitespace=True,
    )

    # 服务监听地址，默认127.0.0.1；python main.py启动时使用，对应APP_HOST。
    app_host: str = Field(default="127.0.0.1", min_length=1)
    # 服务监听端口，默认8000，范围1–65535；对应APP_PORT。
    app_port: int = Field(default=8000, ge=1, le=65535)

    # 应用日志最低级别；对应LOG_LEVEL，修改后重启服务或重新运行测试生效。
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = Field(
        default="INFO",
        description="日志最低级别，使用大写；默认INFO，记录所选级别及更严重的日志。",
    )
    # 应用日志输出目标；对应LOG_OUTPUT，独立于最低日志级别。
    log_output: Literal["file", "console", "both"] = Field(
        default="both",
        description="日志输出：file仅文件，console仅控制台标准错误，both两者；默认both。",
    )

    # 上传原文件的实际字节上限；256 MiB=256×1024×1024字节。
    upload_max_file_bytes: int = Field(
        default=256 * 1024 * 1024, ge=1024, le=1024 * 1024 * 1024,
        description="单文件上传上限，单位字节，默认256 MiB，范围1 KiB–1 GiB；不代表解析后的内存占用。",
    )
    # DOCX/XLSX/PPTX均是ZIP容器，还要限制展开规模，不能只看上传大小。
    upload_max_uncompressed_bytes: int = Field(
        default=512 * 1024 * 1024, ge=1024, le=1024 * 1024 * 1024,
        description="DOCX/XLSX/PPTX所有ZIP条目累计解压上限，单位字节，默认512 MiB，范围1 KiB–1 GiB。",
    )

    # 附件读取结果与遍历规模上限，避免把很长文件无限装入响应或模型上下文。
    document_max_characters: int = Field(default=200000, ge=1, le=2000000, description="单附件读取结果累计字符上限，默认20万；超限明确失败，不静默截断。")
    document_max_blocks: int = Field(default=5000, ge=1, le=20000, description="单附件检查的段落/表格行/页面等单元上限，默认5000，包含空单元。")
    document_max_cells: int = Field(default=100000, ge=1, le=1000000, description="单附件累计遍历表格单元格上限，默认10万，包含空单元格。")

    # S3兼容对象存储：当前用于RustFS模板目录，具体连接只在接口请求时建立。
    s3_endpoint_url: str = Field(default="", description="RustFS的S3 API根地址，如http://host:8081；不是管理控制台，空值时模板列表503。")
    s3_template_bucket: str = Field(default="ppts", min_length=3, max_length=63, pattern=r"^[a-z0-9][a-z0-9.-]*[a-z0-9]$", description="模板所在桶名，默认ppts，服务端固定配置；HTTP调用方不能任意切换。")
    s3_access_key_id: SecretStr = Field(default=SecretStr(""), description="RustFS访问密钥ID，与Secret配对；两者均空则匿名，不使用AWS默认凭据链。")
    s3_secret_access_key: SecretStr = Field(default=SecretStr(""), description="RustFS访问密钥Secret，仅后端保存，不返回前端；两者均空则匿名。")
    s3_template_max_file_bytes: int = Field(
        default=50 * 1024 * 1024, ge=1024, le=200 * 1024 * 1024,
        description="OSS模板下载与解析原文件上限，默认50 MiB，范围1 KiB–200 MiB；与普通上传上限分开，Office展开及正文读取上限仍独立生效。",
    )
    s3_region: str = Field(default="us-east-1", min_length=1, description="S3签名区域，默认us-east-1；按RustFS配置填写，不是物理部署位置推断。")
    s3_timeout_seconds: float = Field(default=20, gt=0, le=120, description="S3连接/读取阶段超时秒数，默认20，范围(0,120]；单次请求不自动重试，不是HTTP端到端总时限。")

    # 当前几个任务共用一个代理；密钥使用 SecretStr 避免常规打印时泄露。
    # OpenAI兼容代理基础地址，空值表示未配置；对应LLM_BASE_URL。
    llm_base_url: str = ""
    # 模型代理密钥，空值表示未配置；SecretStr遮蔽常规输出，对应LLM_API_KEY。
    llm_api_key: SecretStr = SecretStr("")
    # 默认模型名称，空值表示未配置；当前单轮聊天使用，对应LLM_MODEL。
    llm_model: str = ""
    # 单次模型请求超时（秒）与输出 token 上限；不等同于输入字符数。
    # 单次模型请求超时秒数，默认60、范围(0,600]；不是整个任务总时限。
    llm_timeout_seconds: float = Field(default=60, gt=0, le=600)
    # 最大输出token数，默认1024、范围1–32768；仍受模型实际限制。
    llm_max_tokens: int = Field(default=1024, ge=1, le=32768)

    # 仅控制向SSE客户端展示标准推理内容，不改变模型自身是否开启推理。
    llm_show_thinking: bool = Field(default=False, description="是否在SSE中展示LangChain标准推理内容，默认关闭；供应商未返回时不会产生事件。")
    langsmith_tracing: bool = Field(default=False, description="是否启用 LangSmith 请求追踪，默认关闭。")
    langsmith_hide_inputs: bool = Field(default=True, description="追踪时隐藏输入正文，默认隐藏。")
    langsmith_hide_outputs: bool = Field(default=True, description="追踪时隐藏输出正文，默认隐藏。")
    langsmith_endpoint: str = Field(default="https://api.smith.langchain.com", description="LangSmith工作区所在区域的API地址。")
    langsmith_api_key: SecretStr = Field(default=SecretStr(""), description="LangSmith API密钥，仅本地配置；启用追踪时必填。")
    langsmith_agent_id: str = Field(default="", description="LangSmith已注册Agent的实际标识；启用追踪时必填。")
    langsmith_agent_environment: Literal["local", "development", "staging", "production"] = Field(default="local", description="LangSmith Agent环境，默认local。")
    langsmith_workspace_id: str = Field(default="", description="多工作区密钥使用的工作区ID；空值由LangSmith默认选择。")
    research_extraction_concurrency: int = Field(default=3, ge=1, le=3, description="同一网页同时提炼的最多分段数，默认3，范围1至3；与思考展示独立。")
    material_summary_concurrency: int = Field(default=3, ge=1, le=3, description="资料汇总中间批次的最大并发数，默认3，范围1至3；与思考展示独立。")

    # 留空表示使用 llm_model；后续可独立替换每种任务的模型。
    # 大纲任务模型，空值回退llm_model；业务尚未接线。
    llm_outline_model: str = ""
    # 模板识别模型，空值回退llm_model；业务尚未接线，名称不保证视觉能力。
    llm_template_analysis_model: str = ""
    # 图片理解模型，供当前视觉模块真实图片测试使用；尚未接入Harness。
    llm_vision_model: str = Field(
        default="glm-5.3-flash", min_length=1,
        description="视觉识别模型名称，默认glm-5.3-flash；代理与密钥沿用LLM连接配置。",
    )
    # PPT生成任务模型，空值回退llm_model；Harness业务尚未接线。
    llm_ppt_generation_model: str = ""

    # Gotenberg服务根地址，对应GOTENBERG_BASE_URL；不是转换接口的完整路径。
    # 空字符串表示未配置。真实转换测试读取后注入适配器，启动服务不自动转换。
    gotenberg_base_url: str = Field(
        default="",
        description="Gotenberg HTTP(S)服务根地址，不含/forms/libreoffice/convert；默认空，供演示文稿预览、PPTX转换测试和DOC解析使用。",
    )
    # Gotenberg客户端HTTP各阶段等待上限（秒）；与服务端API超时分别设置。
    gotenberg_timeout_seconds: float = Field(
        default=120, gt=0, le=600,
        description="Gotenberg转换HTTP等待超时秒数，默认120，范围(0,600]；不是整体转换时限。",
    )

    # 由宿主选择一个搜索供应商；不由模型选择，也不自动回退。
    tavily_api_key: SecretStr = Field(default=SecretStr(""), description="Tavily密钥；搜索时需要。")
    # Tavily 搜索接口完整地址，由宿主注入搜索适配器。
    tavily_search_url: str = Field(default="https://api.tavily.com/search", min_length=1, description="Tavily 搜索接口完整地址。")
    # 搜索服务的各阶段等待时间，单位秒。
    @field_validator("tavily_search_url")
    @classmethod
    def validate_tavily_search_url(cls, value: str) -> str:
        """验证搜索接口是完整 HTTP(S) 地址；非法地址使配置加载失败。"""
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
            raise ValueError("Tavily 搜索地址必须是无内嵌凭据的 HTTP(S) 地址。")
        return value

    web_search_timeout_seconds: float = Field(default=30, gt=0, le=120)

    # 仅后端按技能和程序选择对应密钥，不向模型暴露凭据或复制整个服务环境。
    skill_cli_keys: dict[str, SecretStr] = Field(default_factory=dict, description=(
        "本机命令认证表，键为 技能编号/命令名/环境变量名，值只传给对应的目标程序。"))

    # 仅统计一次技能激活中的模型请求，不计主 Agent 和工具调用。
    skill_max_model_calls: int = Field(default=0, ge=0, description=(
        "每次 SkillAgent 决策的模型调用上限，包含最终提议。默认 0 不限次数，不限制文件数量。"))

    # 数组按来源整体覆盖，删除的操作不会从低优先级字典中重新合并进来。
    skill_operations: tuple[SkillOperation, ...] = Field(default=(), description=(
        "技能操作与审核清单。默认来自 config/skill_operations.env，空数组关闭外部操作，仍可直接回答。"))

    @field_validator("skill_operations")
    @classmethod
    def validate_skill_operations(cls, operations: tuple[SkillOperation, ...]) -> tuple[SkillOperation, ...]:
        """拒绝重复或保留名称，避免同名操作对应多种审核方式。"""
        names = {item.name for item in operations}
        if "read_skill" in names or len(names) != len(operations):
            raise ValueError("技能操作名不得重复或使用 read_skill。")
        return operations

    # 网页资料收集默认值；由宿主传入工作流，单次调用可覆盖。
    research_target_source_count: int = Field(default=5, ge=1, le=20, description="开放搜索收集目标，默认5，范围1至20；聊天有可用要点即可编排大纲。")
    research_max_search_rounds: int = Field(default=6, ge=1, le=20, description="最多搜索轮数，默认6，范围1至20。")
    research_max_web_pages: int = Field(default=15, ge=1, le=50, description="最多网页读取次数，包含失败，默认15，范围1至50。")

    # 读取网页的HTTP各阶段超时秒数，与搜索超时分别配置。
    webpage_timeout_seconds: float = Field(default=20, gt=0, le=120)
    # 解压后HTML下载字节上限，默认200万，范围1024至1000万；不是max_chars。
    webpage_max_download_bytes: int = Field(default=2_000_000, ge=1024, le=10_000_000)
    # 网页HTTPS证书校验开关：默认True；False跳过全部目标的证书身份校验。
    # 只控制外层连接策略，模型不能通过工具参数修改，不保证所有网站均可读。
    webpage_tls_verify: bool = Field(default=True, description="是否校验网页HTTPS证书，默认开启。")

    def get_model(self, task: ModelTask) -> str:
        """返回任务专用模型，未配置时退回默认模型。

        Args:
            task: 大纲、模板识别或 PPT 生成任务。

        Returns:
            去掉首尾空白后的模型名称。

        Raises:
            ValueError: 任务不支持，或任务模型和默认模型均未配置。
        """
        task_models = {
            "outline": self.llm_outline_model,
            "template_analysis": self.llm_template_analysis_model,
            "ppt_generation": self.llm_ppt_generation_model,
        }
        if task not in task_models:
            raise ValueError(f"不支持的模型任务：{task}")

        model = task_models[task] or self.llm_model
        if not model:
            raise ValueError(f"请为任务 {task} 配置专用模型或 LLM_MODEL")
        return model
