/** 后端公开的模板和大纲字段；对象标识必须原样回传。 */
export type Template = { object_key: string; file_name: string; size_bytes: number; last_modified: string | null }
export type Outline = { title: string; slides: { role: string; title: string; visual?: {kind: string; data: Record<string, unknown>} | null; bullets: { content: string; point_ids: string[] }[] }[] }
// 仅后端给出的非空范围标识授权问题，普通澄清的范围为 null。
export type Question = { permission_scope: string | null; question_id: string; question: string; reason: string; options: string[]; allow_free_text: boolean }
// 需求分析返回本轮操作。修改页时 target_title 必须与屏幕上的原页标题唯一匹配。
export type PagePlan = { outline_action: 'append' | 'append_many' | 'extend' | 'replace'; target_title: string | null }
// report.issues 是汇总阶段发现的缺口和冲突，供用户查看，不代表事实已经核验。
export type ChatResult = { analysis: {plan: PagePlan | null} | null; task_id: string; status: 'completed' | 'awaiting_user' | 'interrupted'; notice: string; outline: Outline | null; outline_error: string | null; waiting_question: Question | null; report?: { issues: { type: string; message: string }[] } | null }
export type StreamEvent = { event: string; data: Record<string, unknown> }
