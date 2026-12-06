import type { Edge, Node } from 'reactflow'

export const NODE_TYPES_CONFIG = [
  { type: 'input_node', label: '用户输入', color: '#6366f1', icon: 'I', runtimeSupported: true },
  { type: 'rag_node', label: '知识检索', color: '#00a8ff', icon: 'R', runtimeSupported: true },
  { type: 'llm_node', label: 'LLM 对话', color: '#8b5cf6', icon: 'L', runtimeSupported: true },
  { type: 'grading_node', label: '作业批改', color: '#f59e0b', icon: 'G', runtimeSupported: true },
  { type: 'analytics_node', label: '学情分析', color: '#10b981', icon: 'A', runtimeSupported: true },
  { type: 'exercise_node', label: '练习生成', color: '#ec4899', icon: 'E', runtimeSupported: true },
  { type: 'condition_node', label: '条件分支', color: '#eab308', icon: '?', runtimeSupported: true },
  { type: 'output_node', label: '输出', color: '#52c41a', icon: 'O', runtimeSupported: true },
]

export const NODE_TYPE_META = Object.fromEntries(NODE_TYPES_CONFIG.map((item) => [item.type, item]))

export type CourseItem = {
  id: number
  name: string
  code: string
}

export type TemplateItem = {
  id: number
  name: string
  description?: string
}

export type AgentItem = {
  id: number
  name: string
  description?: string | null
  course_id: number
  llm_provider: string
  llm_model: string
  is_active: boolean
}

export type WorkflowItem = {
  id: number
  agent_id: number
  name: string
  description?: string | null
  workflow_dag: {
    nodes?: Node[]
    edges?: Edge[]
  }
  is_active: boolean
}

type CourseAgentAPI = {
  listInstances: (courseId: number) => Promise<{ data: AgentItem[] }>
  listWorkflows: (agentId: number) => Promise<{ data: WorkflowItem[] }>
}

export async function loadCourseAgent(courseId: number, api: CourseAgentAPI, isCurrent: () => boolean) {
  const { data } = await api.listInstances(courseId)
  if (!isCurrent()) return null
  const agent = data.find((item) => item.is_active) ?? data[0] ?? null
  if (agent && agent.course_id !== courseId) throw new Error('Agent 与当前课程不匹配')
  if (!agent) return { courseId, agent: null, workflow: null }
  const response = await api.listWorkflows(agent.id)
  if (!isCurrent()) return null
  const workflow = response.data.find((item) => item.is_active) ?? response.data[0] ?? null
  if (workflow && workflow.agent_id !== agent.id) throw new Error('工作流与当前 Agent 不匹配')
  return { courseId, agent, workflow }
}

type WorkflowValidation = {
  saveErrors: string[]
  publishErrors: string[]
  warnings: string[]
  summary: string[]
  mapping: {
    llmModel: string
    topK: number
    similarity: number
    toolNames: string[]
  }
}

export type BuilderNodeType = typeof NODE_TYPES_CONFIG[number]['type']

const MODEL_PROVIDER_MAP: Record<string, string> = {
  'qwen-max': 'dashscope',
  'qwen-vl-max': 'dashscope',
  'text-embedding-v3': 'dashscope',
  'glm-4': 'zhipu',
  'deepseek-chat': 'deepseek',
  'deepseek-reasoner': 'deepseek',
}

const MODEL_PROVIDER_PREFIX_MAP: Record<string, string> = {
  qwen: 'dashscope',
  glm: 'zhipu',
  deepseek: 'deepseek',
}

export const inferProviderFromModel = (model: string) => {
  const normalized = String(model || '').trim().toLowerCase()
  if (MODEL_PROVIDER_MAP[normalized]) return MODEL_PROVIDER_MAP[normalized]
  for (const [prefix, provider] of Object.entries(MODEL_PROVIDER_PREFIX_MAP)) {
    if (normalized.startsWith(prefix)) return provider
  }
  return 'dashscope'
}

const INIT_NODES: Node[] = [
  { id: 'n1', type: 'custom', position: { x: 250, y: 40 }, data: { label: '用户输入', color: '#6366f1', icon: 'I', nodeType: 'input_node' } },
  { id: 'n2', type: 'custom', position: { x: 250, y: 160 }, data: { label: '知识检索', color: '#00a8ff', icon: 'R', nodeType: 'rag_node', topK: 5, similarity: 0.7 } },
  { id: 'n3', type: 'custom', position: { x: 250, y: 280 }, data: { label: 'LLM 对话', color: '#8b5cf6', icon: 'L', nodeType: 'llm_node', model: 'qwen-max' } },
  { id: 'n4', type: 'custom', position: { x: 250, y: 400 }, data: { label: '输出', color: '#52c41a', icon: 'O', nodeType: 'output_node' } },
]

const INIT_EDGES: Edge[] = [
  { id: 'e1-2', source: 'n1', target: 'n2', animated: true, style: { stroke: '#00a8ff' } },
  { id: 'e2-3', source: 'n2', target: 'n3', animated: true, style: { stroke: '#8b5cf6' } },
  { id: 'e3-4', source: 'n3', target: 'n4', animated: true, style: { stroke: '#52c41a' } },
]

export function buildDefaultNodes(llmModel: string = 'qwen-max', selectedCourse?: number) {
  return INIT_NODES.map((node) => ({
    ...node,
    position: { ...node.position },
    data: {
      ...node.data,
      ...(node.data?.nodeType === 'rag_node' ? { course: selectedCourse ?? node.data?.course } : {}),
      ...(node.data?.nodeType === 'llm_node' ? { model: llmModel } : {}),
    },
  }))
}

function ensureNodePosition(node: Node, index: number): Node {
  const position = node.position && Number.isFinite(node.position.x) && Number.isFinite(node.position.y)
    ? node.position
    : { x: 280, y: 60 + index * 120 }
  return {
    ...node,
    position,
  }
}

export function hydrateWorkflowNodes(nodes: Node[], agent: AgentItem, selectedCourse?: number) {
  return nodes.map((rawNode, index) => {
    const node = ensureNodePosition(rawNode, index)
    const nodeType = String(node.data?.nodeType || '')
    if (nodeType === 'llm_node' && !String(node.data?.model || '').trim()) {
      return { ...node, data: { ...node.data, model: agent.llm_model || 'qwen-max' } }
    }
    if (nodeType === 'rag_node' && !node.data?.course && selectedCourse) {
      return { ...node, data: { ...node.data, course: selectedCourse } }
    }
    return node
  })
}

export function buildDefaultEdges() {
  return INIT_EDGES.map((edge) => ({
    ...edge,
    style: edge.style ? { ...edge.style } : edge.style,
  }))
}

export function defaultNodeData(type: string, course?: number) {
  const meta = NODE_TYPE_META[type]
  return {
    label: meta.label, color: meta.color, icon: meta.icon, nodeType: type,
    ...(['llm_node', 'grading_node', 'exercise_node'].includes(type) ? { model: 'qwen-max', temperature: type === 'grading_node' ? 0.2 : type === 'exercise_node' ? 0.3 : 0.7, maxTokens: 2048 } : {}),
    ...(type === 'rag_node' ? { course, topK: 5, similarity: 0.7 } : {}),
    ...(type === 'condition_node' ? { condition: 'has_context', value: '' } : {}),
    ...(type === 'grading_node' ? { description: '判断答案的概念正确性、完整性和表达清晰度。', maxScore: 100, rubricText: '', referenceAnswer: '' } : {}),
    ...(type === 'exercise_node' ? { topic: '', count: 5, difficulty: 2 } : {}),
  }
}

export function buildTemplateNodes(nodeTypes: BuilderNodeType[], selectedCourse?: number) {
  const nextNodes: Node[] = nodeTypes.map((type, index) => ({
    id: `tpl-${index}`, type: 'custom', position: { x: 280, y: 60 + index * 140 },
    data: defaultNodeData(type, selectedCourse),
  }))
  const nextEdges: Edge[] = nextNodes.slice(1).map((node, index) => ({
    id: `tpl-edge-${index}`, source: nextNodes[index].id, target: node.id, animated: true,
  }))
  return { nodes: nextNodes, edges: nextEdges }
}

export const LOCAL_TEMPLATE_ITEMS: TemplateItem[] = [
  { id: 0, name: '课程知识问答' },
  { id: -1, name: '文本批改' },
  { id: -2, name: '学情解读' },
  { id: -3, name: '练习生成' },
]

export function buildWorkflowPayload(nodes: Node[], edges: Edge[]) {
  return {
    nodes: nodes.map((node) => ({
      id: node.id,
      type: 'custom',
      position: node.position,
      data: { ...node.data },
    })),
    edges: edges.map((edge) => ({
      id: edge.id,
      source: edge.source,
      target: edge.target,
      sourceHandle: edge.sourceHandle,
      targetHandle: edge.targetHandle,
      animated: edge.animated,
      style: edge.style,
    })),
  }
}

// React Flow updates selection and measured dimensions during a run. Only
// changes to the executable graph should invalidate its pending result.
export function buildPreviewKey(nodes: Node[], edges: Edge[], courseId?: number) {
  return JSON.stringify({
    courseId,
    nodes: nodes.map((node) => {
      const { executed: _executed, ...data } = node.data
      return { id: node.id, data }
    }),
    edges: edges.map(({ source, target, sourceHandle, targetHandle }) => ({ source, target, sourceHandle, targetHandle })),
  })
}

export function validateWorkflow(nodes: Node[], edges: Edge[], selectedCourse?: number): WorkflowValidation {
  const saveErrors: string[] = []
  const publishErrors: string[] = []
  const warnings: string[] = []
  const byId = new Map(nodes.map((node) => [node.id, node]))
  const incoming = new Map(nodes.map((node) => [node.id, 0]))
  const outgoing = new Map(nodes.map((node) => [node.id, [] as Edge[]]))
  const inputNodes = nodes.filter((n) => n.data.nodeType === 'input_node')
  const outputNodes = nodes.filter((n) => n.data.nodeType === 'output_node')
  if (inputNodes.length !== 1) saveErrors.push('工作流必须且只能包含一个输入节点')
  if (outputNodes.length !== 1) saveErrors.push('工作流必须且只能包含一个输出节点')
  if (nodes.length > 64 || edges.length > 128) saveErrors.push('最多支持 64 个节点和 128 条连线')
  for (const node of nodes) {
    const data = node.data
    if (!NODE_TYPE_META[data.nodeType]) saveErrors.push(`节点 ${node.id} 类型不受支持`)
    if (data.nodeType === 'llm_node' && !String(data.model || '').trim()) saveErrors.push('LLM 节点需要选择模型')
    if (data.nodeType === 'rag_node') {
      if (!Number.isInteger(data.topK) || data.topK < 1 || data.topK > 50) saveErrors.push('Top-K 必须为 1 至 50 的整数')
      if (typeof data.similarity !== 'number' || !Number.isFinite(data.similarity) || data.similarity < 0 || data.similarity > 1) saveErrors.push('相似度阈值必须在 0 到 1 之间')
      if ((data.course ?? selectedCourse) !== selectedCourse) saveErrors.push('检索节点必须绑定当前课程')
    }
    if (data.nodeType === 'grading_node' && !String(data.description || '').trim()) saveErrors.push('批改节点需要填写作业要求')
    if (data.nodeType === 'condition_node' && data.condition === 'contains' && !String(data.value || '').trim()) saveErrors.push('关键词分支需要填写关键词')
  }
  for (const edge of edges) {
    if (!byId.has(edge.source) || !byId.has(edge.target) || edge.source === edge.target) {
      saveErrors.push(`连线 ${edge.id} 无效`)
      continue
    }
    outgoing.get(edge.source)?.push(edge)
    incoming.set(edge.target, (incoming.get(edge.target) ?? 0) + 1)
  }
  for (const node of nodes) {
    const next = outgoing.get(node.id) || []
    if (node.data.nodeType === 'output_node') {
      if (next.length) publishErrors.push('输出节点不能有后续连线')
    } else if (node.data.nodeType === 'condition_node') {
      if (next.length !== 2 || new Set(next.map((e) => e.sourceHandle)).size !== 2 || !next.every((e) => ['true', 'false'].includes(e.sourceHandle || ''))) {
        publishErrors.push('条件节点必须分别连接“是”和“否”两个出口')
      }
    } else if (next.length !== 1) publishErrors.push(`${node.data.label} 需要一条后续连线；分支请使用条件节点`)
  }
  if (inputNodes[0] && incoming.get(inputNodes[0].id)) publishErrors.push('输入节点必须是起点')
  const reachable = (start: string) => {
    const seen = new Set<string>()
    const stack = [start]
    while (stack.length) {
      const current = stack.pop()!
      if (seen.has(current)) continue
      seen.add(current)
      outgoing.get(current)?.forEach((e) => stack.push(e.target))
    }
    return seen
  }
  if (inputNodes[0] && outputNodes[0]) {
    const reached = reachable(inputNodes[0].id)
    for (const node of nodes) {
      if (!reached.has(node.id)) publishErrors.push(`${node.data.label} 未连接到输入路径`)
      if (!reachable(node.id).has(outputNodes[0].id)) publishErrors.push(`${node.data.label} 无法到达输出`)
    }
  }
  const degrees = new Map(incoming)
  const queue = nodes.filter((n) => !degrees.get(n.id)).map((n) => n.id)
  let visited = 0
  while (queue.length) {
    const id = queue.shift()!
    visited++
    outgoing.get(id)?.forEach((e) => {
      degrees.set(e.target, degrees.get(e.target)! - 1)
      if (!degrees.get(e.target)) queue.push(e.target)
    })
  }
  if (visited !== nodes.length) publishErrors.push('工作流不能包含环路')
  const rag = nodes.find((n) => n.data.nodeType === 'rag_node')
  const llm = nodes.find((n) => n.data.nodeType === 'llm_node')
  const mapping = { llmModel: llm?.data.model || 'qwen-max', topK: rag?.data.topK ?? 5,
    similarity: rag?.data.similarity ?? 0.7, toolNames: rag ? ['rag'] : [] }
  const summary = [`节点数 ${nodes.length} / 连线数 ${edges.length}`, '按连线执行节点，条件分支每次只执行一个出口。', '检索结果、模型回答和结构化结果沿流程传递。']
  return { saveErrors, publishErrors, warnings, summary, mapping }
}
