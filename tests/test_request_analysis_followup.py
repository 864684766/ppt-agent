"""模型返回无效 JSON 后，续轮仍按现有资料和联网约束校验计划。"""

from unittest.mock import Mock

import pytest
from langchain_core.exceptions import OutputParserException
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage

from agents.materials.request_analysis_agent import RequestAnalysisAgent


@pytest.mark.asyncio
@pytest.mark.parametrize(("points", "choice", "expected"), [
    (("每周训练频次",), "existing", "completed"),
    ((), "existing", "failed"),
    (("每周训练频次",), "web", "failed"),
])
async def test_recovered_plan_obeys_available_sources(points, choice, expected):
    model = Mock(spec=BaseChatModel)
    parser = Mock(spec=BaseChatModel)
    parser.ainvoke.side_effect = OutputParserException("invalid JSON")
    model.with_structured_output.return_value = parser
    model.ainvoke.return_value = AIMessage(content=choice)
    agent = RequestAnalysisAgent(model=model, prompt="规划\n## 来源选择恢复\n选来源")
    result = await agent.analyze(message="追加每周计划", has_file=False, allow_web=False, previous_points=points)
    assert result.status == expected
    if expected == "completed":
        assert result.plan and result.plan.source_mode == "existing"
