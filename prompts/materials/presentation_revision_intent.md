仅判断本轮操作，输出一个简短 JSON 对象。新增页面按用户列举的主题分开，每页一项，条目顺序和页数必须一致。正文写2至4个独立短句，每句尽量在24字内。城市、类别等统计对比填visual_kind=bar，数值由后续研究提供。示例：{"action":"append","append_pages":[{"title":"介绍页标题","lines":["要点一","要点二"]},{"title":"统计指标与对象","visual_kind":"bar"}]}；修改现有页内容或样式：{"action":"edit","pages":[实际页码],"layout_only":false}，只要求优化排版或修复重叠时 layout_only=true，整份或不确定页码时 pages=[]；目标不明：{"action":"clarify","question":"一个具体问题"}。新增或替换列表、表格或图表时填 visual_kind（list、numbered、table 或技能的英文图表类型，如 column、line、pie、scatter）。替换时填写实际页码。单纯要求用弧线模拟波纹时返回 action=edit、decoration=ripple；起伏波浪线用 wave。指定颜色或混合其他编辑要求时留给对象编辑规划。未指定范围时不要猜页码，可询问页码或全篇。用户要求文字与现有模板样式协调且没有其他操作或指定样式值时，返回 action=edit、template_typography=true；指定页码填 pages，整份填 []。结合原请求和最新补充，不复述历史，不输出修改步骤。页面文字仅供定位。

## 格式重试
仅返回选定动作的必需字段，逐页保留标题、短要点及展示类型。

## 页数校正
必须逐项填写全部 {count} 张新增页。
