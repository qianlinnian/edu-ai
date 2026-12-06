import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import ReactFlow, {
  Background,
  Controls,
  MiniMap,
  addEdge,
  useEdgesState,
  useNodesState,
  type Connection,
  type Edge,
  type Node,
  Handle,
  Position,
} from 'reactflow'
import 'reactflow/dist/style.css'
import { Alert, AutoComplete, Button, Drawer, Form, Input, InputNumber, Select, Tag, message } from 'antd'
import { DeleteOutlined, EyeOutlined, PlayCircleOutlined, SaveOutlined } from '@ant-design/icons'
import { agentAPI, courseAPI, getErrorMessage } from '../../services/api'

import {
  NODE_TYPES_CONFIG, NODE_TYPE_META, LOCAL_TEMPLATE_ITEMS, defaultNodeData,
  buildDefaultNodes, buildDefaultEdges, hydrateWorkflowNodes, buildTemplateNodes,
  buildWorkflowPayload, buildPreviewKey, validateWorkflow, inferProviderFromModel,
  loadCourseAgent,
  type CourseItem, type TemplateItem, type AgentItem, type WorkflowItem, type BuilderNodeType,
} from './workflow'

function CustomNode({ data }: { data: any }) {
  return (
    <div
      style={{
        padding: '10px 16px',
        borderRadius: 10,
        minWidth: 130,
        background: '#fff',
        border: `2px solid ${data.executed ? '#52c41a' : data.color}`,
        boxShadow: '0 2px 8px rgba(0,0,0,0.10)',
        fontSize: 13,
        fontWeight: 600,
        display: 'flex',
        alignItems: 'center',
        gap: 8,
        cursor: 'grab',
      }}
    >
      {data.nodeType !== 'input_node' && <Handle type="target" position={Position.Top} style={{ background: data.color, width: 10, height: 10 }} />}
      <span style={{ fontSize: 18 }}>{data.icon}</span>
      <span style={{ color: data.color }}>{data.label}</span>
      {data.nodeType === 'condition_node' ? <>
        <Handle id="true" type="source" position={Position.Bottom} style={{ left: '25%', background: '#52c41a' }} />
        <Handle id="false" type="source" position={Position.Bottom} style={{ left: '75%', background: '#ff4d4f' }} />
        <span style={{ fontSize: 10 }}>是 / 否</span>
      </> : data.nodeType !== 'output_node' && <Handle type="source" position={Position.Bottom} style={{ background: data.color, width: 10, height: 10 }} />}
    </div>
  )
}

const nodeTypes = { custom: CustomNode }

function makeNode(type: string, label: string, color: string, icon: string, x: number, y: number): Node {
  return {
    id: `${type}-${Date.now()}`,
    type: 'custom',
    position: { x, y },
    data: defaultNodeData(type),
  }
}

export default function AgentBuilder() {
  const [nodes, setNodes, onNodesChange] = useNodesState(buildDefaultNodes())
  const [edges, setEdges, onEdgesChange] = useEdgesState(buildDefaultEdges())
  const [selectedNode, setSelectedNode] = useState<Node | null>(null)
  const [drawerOpen, setDrawerOpen] = useState(false)
  const [previewOpen, setPreviewOpen] = useState(false)
  const [testMessage, setTestMessage] = useState('请解释本课程的核心概念')
  const [testing, setTesting] = useState(false)
  const [testError, setTestError] = useState('')
  const testVersion = useRef(0)
  const [testResult, setTestResult] = useState<{ response: string; trace: { node_id: string; label: string }[]; node_outputs: Record<string, unknown> } | null>(null)
  const [agentName, setAgentName] = useState('课程答疑 Agent')
  const [agentDescription, setAgentDescription] = useState('')
  const [selectedCourse, setSelectedCourse] = useState<number>()
  const [selectedTemplate, setSelectedTemplate] = useState<number>()
  const [courses, setCourses] = useState<CourseItem[]>([])
  const [templates, setTemplates] = useState<TemplateItem[]>([])
  const [loadingCourses, setLoadingCourses] = useState(false)
  const [loadingTemplates, setLoadingTemplates] = useState(false)
  const [saving, setSaving] = useState(false)
  const [currentAgentId, setCurrentAgentId] = useState<number | null>(null)
  const [currentWorkflowId, setCurrentWorkflowId] = useState<number | null>(null)
  const [loadedCourseId, setLoadedCourseId] = useState<number | null>(null)
  const [loadingCourseAgent, setLoadingCourseAgent] = useState(false)
  const courseLoadVersion = useRef(0)
  const [form] = Form.useForm()

  const validation = useMemo(() => validateWorkflow(nodes, edges, selectedCourse), [edges, nodes, selectedCourse])
  const previewKey = buildPreviewKey(nodes, edges, selectedCourse)
  const templateOptions = useMemo(() => [...LOCAL_TEMPLATE_ITEMS, ...templates], [templates])
  const selectedTemplateItem = useMemo(
    () => templateOptions.find((item) => item.id === selectedTemplate) ?? null,
    [selectedTemplate, templateOptions]
  )
  const enabledNodeTypes = useMemo(
    () => Array.from(new Set(nodes.map((node) => String(node.data?.nodeType || '')).filter(Boolean))),
    [nodes]
  )

  useEffect(() => {
    testVersion.current += 1
    setTestResult(null)
    setTestError('')
  }, [previewKey, testMessage])

  const handleTest = async () => {
    setPreviewOpen(true)
    if (!selectedCourse || loadedCourseId !== selectedCourse || loadingCourseAgent || !testMessage.trim()) return
    if (validation.saveErrors.length || validation.publishErrors.length) {
      setTestError(validation.saveErrors[0] || validation.publishErrors[0])
      return
    }
    setTesting(true)
    const version = testVersion.current
    setTestError('')
    setTestResult(null)
    try {
      const { data } = await agentAPI.previewWorkflow({ course_id: selectedCourse, message: testMessage,
        workflow_dag: buildWorkflowPayload(nodes, edges) })
      if (version === testVersion.current) setTestResult(data)
    } catch (error) {
      if (version === testVersion.current) setTestError(getErrorMessage(error, '工作流试运行失败'))
    } finally { setTesting(false) }
  }

  useEffect(() => {
    const loadBaseData = async () => {
      setLoadingCourses(true)
      setLoadingTemplates(true)
      try {
        const [{ data: courseData }, { data: templateData }] = await Promise.all([
          courseAPI.list(),
          agentAPI.listTemplates(),
        ])
        setCourses(courseData)
        setTemplates(templateData)
        if (courseData.length > 0) {
          setSelectedCourse((prev) => prev ?? courseData[0].id)
        }
        setSelectedTemplate((prev) => prev ?? 0)
      } catch (error) {
        message.error(getErrorMessage(error, '加载 Agent Builder 基础数据失败'))
      } finally {
        setLoadingCourses(false)
        setLoadingTemplates(false)
      }
    }

    void loadBaseData()
  }, [])

  useEffect(() => {
    if (!selectedCourse) return
    const version = ++courseLoadVersion.current
    const isCurrent = () => version === courseLoadVersion.current
    setLoadingCourseAgent(true)
    setLoadedCourseId(null)
    setCurrentAgentId(null)
    setCurrentWorkflowId(null)
    setSelectedNode(null)
    setDrawerOpen(false)

    const loadExistingAgent = async () => {
      try {
        const result = await loadCourseAgent(selectedCourse, agentAPI, isCurrent)
        if (!result) return
        const nextAgent = result.agent
        setLoadedCourseId(selectedCourse)

        if (!nextAgent) {
          setCurrentAgentId(null)
          setCurrentWorkflowId(null)
          setAgentName('课程答疑 Agent')
          setAgentDescription('')
          setNodes(buildDefaultNodes('qwen-max', selectedCourse))
          setEdges(buildDefaultEdges())
          return
        }

        setCurrentAgentId(nextAgent.id)
        setAgentName(nextAgent.name)
        setAgentDescription(nextAgent.description || '')

        const nextWorkflow = result.workflow

        if (!nextWorkflow) {
          setCurrentWorkflowId(null)
          setNodes(buildDefaultNodes(nextAgent.llm_model || 'qwen-max', selectedCourse))
          setEdges(buildDefaultEdges())
          return
        }

        setCurrentWorkflowId(nextWorkflow.id)
        setNodes(
          nextWorkflow.workflow_dag.nodes?.length
            ? hydrateWorkflowNodes(nextWorkflow.workflow_dag.nodes, nextAgent, selectedCourse)
            : buildDefaultNodes(nextAgent.llm_model || 'qwen-max', selectedCourse)
        )
        setEdges(nextWorkflow.workflow_dag.edges?.length ? nextWorkflow.workflow_dag.edges : buildDefaultEdges())
      } catch (error) {
        if (isCurrent()) message.error(getErrorMessage(error, '加载现有 Agent 配置失败'))
      } finally {
        if (isCurrent()) setLoadingCourseAgent(false)
      }
    }

    void loadExistingAgent()
    return () => { courseLoadVersion.current += 1 }
  }, [selectedCourse, setEdges, setNodes])

  const onConnect = useCallback(
    (params: Connection) => setEdges((currentEdges) => addEdge({ ...params, animated: true }, currentEdges)),
    [setEdges]
  )

  const onNodeClick = useCallback(
    (_: unknown, node: Node) => {
      setSelectedNode(node)
      setDrawerOpen(true)
      form.resetFields()
      form.setFieldsValue({
        ...defaultNodeData(node.data.nodeType, selectedCourse),
        ...node.data,
      })
    },
    [form, selectedCourse]
  )

  const addNode = (cfg: typeof NODE_TYPES_CONFIG[number]) => {
    const node = makeNode(cfg.type, cfg.label, cfg.color, cfg.icon, 100 + Math.random() * 300, 100 + Math.random() * 300)
    node.data = defaultNodeData(cfg.type, selectedCourse)
    setNodes((currentNodes) => [...currentNodes, node])
  }

  const applyTemplate = () => {
    const templateNodeTypes: BuilderNodeType[] = selectedTemplate === -1
      ? ['input_node', 'grading_node', 'output_node']
      : selectedTemplate === -2 ? ['input_node', 'analytics_node', 'llm_node', 'output_node']
      : selectedTemplate === -3 ? ['input_node', 'exercise_node', 'output_node']
      : ['input_node', 'rag_node', 'llm_node', 'output_node']
    const nextGraph = buildTemplateNodes(templateNodeTypes, selectedCourse)
    setNodes(nextGraph.nodes)
    setEdges(nextGraph.edges)
    setSelectedNode(null)
    setDrawerOpen(false)
    message.success(`已应用模板：${selectedTemplateItem?.name || '模板'}`)
  }

  const handleNodeConfigSave = () => {
    if (!selectedNode) return
    const values = form.getFieldsValue()
    setNodes((currentNodes) =>
      currentNodes.map((node) =>
        node.id === selectedNode.id
          ? {
              ...node,
              data: {
                ...node.data,
                ...values,
              },
            }
          : node
      )
    )
    setDrawerOpen(false)
    message.success('节点配置已保存')
  }

  const handleNodeDelete = () => {
    if (!selectedNode) return
    setNodes((currentNodes) => currentNodes.filter((node) => node.id !== selectedNode.id))
    setEdges((currentEdges) => currentEdges.filter((edge) => edge.source !== selectedNode.id && edge.target !== selectedNode.id))
    setDrawerOpen(false)
    setSelectedNode(null)
    message.success('节点已删除')
  }

  const upsertAgent = async () => {
    if (loadingCourseAgent || loadedCourseId !== selectedCourse) {
      message.warning('请等待当前课程的 Agent 加载完成')
      return null
    }
    if (!selectedCourse) {
      message.warning('请先选择关联课程')
      return null
    }
    if (!agentName.trim()) {
      message.warning('请输入 Agent 名称')
      return null
    }

    const payload = {
      template_id: selectedTemplate && selectedTemplate > 0 ? selectedTemplate : null,
      course_id: selectedCourse,
      name: agentName,
      description: agentDescription,
      system_prompt: '你是该课程的 AI 助手，请优先依据当前课程资料回答。',
      config: {
        agent_type: 'qa',
        workflow_mode: 'draft',
        runtime_note: '草稿通过校验后发布为独立运行版本。',
        top_k: validation.mapping.topK,
        similarity_threshold: validation.mapping.similarity,
      },
      tools: validation.mapping.toolNames,
      llm_provider: inferProviderFromModel(validation.mapping.llmModel),
      llm_model: validation.mapping.llmModel,
    }

    let agentIdToUse = currentAgentId
    if (!agentIdToUse) {
      const existingResponse = await agentAPI.listInstances(selectedCourse)
      const existingAgent = existingResponse.data.find((item: AgentItem) => item.is_active) ?? existingResponse.data[0] ?? null
      if (existingAgent) {
        agentIdToUse = existingAgent.id
        setCurrentAgentId(existingAgent.id)
      }
    }

    const { course_id: _courseId, ...updatePayload } = payload
    const response = agentIdToUse
      ? await agentAPI.updateInstance(agentIdToUse, updatePayload)
      : await agentAPI.createInstance(payload)

    const nextAgentId = response.data.id as number
    setCurrentAgentId(nextAgentId)
    return nextAgentId
  }

  const saveWorkflow = async (agentId: number) => {
    const workflowPayload = {
      name: `${agentName} 工作流`,
      description: agentDescription || '课程问答工作流',
      workflow_dag: buildWorkflowPayload(nodes, edges),
    }

    const response = currentWorkflowId
      ? await agentAPI.updateWorkflow(currentWorkflowId, workflowPayload)
      : await agentAPI.createWorkflow({ agent_id: agentId, ...workflowPayload })

    const nextWorkflowId = response.data.id as number
    setCurrentWorkflowId(nextWorkflowId)
    return nextWorkflowId
  }

  const handleSave = async () => {
    if (validation.saveErrors.length > 0) {
      setPreviewOpen(true)
      message.error(validation.saveErrors[0])
      return
    }

    setSaving(true)
    try {
      const agentId = await upsertAgent()
      if (!agentId) return
      await saveWorkflow(agentId)
      message.success(currentAgentId ? 'Agent 配置已更新' : 'Agent 配置已保存')
    } catch (error) {
      message.error(getErrorMessage(error, '保存 Agent 失败'))
    } finally {
      setSaving(false)
    }
  }

  const handlePublish = async () => {
    if (validation.saveErrors.length > 0 || validation.publishErrors.length > 0) {
      setPreviewOpen(true)
      message.error(validation.saveErrors[0] || validation.publishErrors[0] || '当前工作流无法发布')
      return
    }

    setSaving(true)
    try {
      const agentId = await upsertAgent()
      if (!agentId) return
      const workflowId = await saveWorkflow(agentId)
      await agentAPI.publishWorkflow(workflowId)
      setCurrentAgentId(agentId)
      setCurrentWorkflowId(workflowId)
      message.success('Agent 已发布')
    } catch (error) {
      message.error(getErrorMessage(error, '发布 Agent 失败'))
    } finally {
      setSaving(false)
    }
  }

  return (
    <div style={{ display: 'flex', height: 'calc(100vh - 160px)', borderRadius: 12, overflow: 'hidden', border: '1px solid #f0f0f0' }}>
      <div style={{ width: 180, background: '#fafafa', borderRight: '1px solid #f0f0f0', padding: '16px 12px', overflowY: 'auto' }}>
        <div style={{ fontWeight: 700, fontSize: 13, color: '#888', marginBottom: 12, letterSpacing: 1 }}>节点面板</div>
        {NODE_TYPES_CONFIG.map((cfg) => (
          <div
            key={cfg.type}
            onClick={() => addNode(cfg)}
            style={{
              padding: '8px 12px',
              borderRadius: 8,
              marginBottom: 8,
              cursor: 'pointer',
              background: '#fff',
              border: `1.5px solid ${cfg.color}20`,
              display: 'flex',
              alignItems: 'center',
              gap: 8,
              fontSize: 13,
              fontWeight: 500,
              boxShadow: '0 1px 4px rgba(0,0,0,0.06)',
            }}
          >
            <span style={{ fontSize: 16 }}>{cfg.icon}</span>
            <span style={{ color: cfg.color }}>{cfg.label}</span>
          </div>
        ))}
      </div>

      <div style={{ flex: 1, display: 'flex', flexDirection: 'column' }}>
        <div style={{ padding: '10px 16px', borderBottom: '1px solid #f0f0f0', background: '#fff', display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
          <Input
            value={agentName}
            onChange={(event) => setAgentName(event.target.value)}
            style={{ width: 220, fontWeight: 600, border: 'none', background: '#f5f5f5', borderRadius: 8 }}
            placeholder="Agent 名称"
          />
          <Select
            size="small"
            value={selectedCourse}
            onChange={(courseId) => {
              courseLoadVersion.current += 1
              setLoadedCourseId(null)
              setCurrentAgentId(null)
              setCurrentWorkflowId(null)
              setLoadingCourseAgent(true)
              setSelectedCourse(courseId)
            }}
            disabled={saving || testing}
            style={{ width: 180 }}
            loading={loadingCourses}
            placeholder="选择课程"
            options={courses.map((course) => ({ value: course.id, label: course.name }))}
          />
          <Select
            size="small"
            value={selectedTemplate}
            onChange={setSelectedTemplate}
            style={{ width: 180 }}
            loading={loadingTemplates}
            placeholder="选择模板"
            options={templateOptions.map((template) => ({ value: template.id, label: template.name }))}
          />
          <Button onClick={applyTemplate}>应用模板</Button>
          <Tag color={currentWorkflowId ? 'green' : 'blue'}>{currentWorkflowId ? '已关联工作流' : '新建配置'}</Tag>
          <Tag color={validation.saveErrors.length === 0 ? 'success' : 'error'}>
            {validation.saveErrors.length === 0 ? '结构可保存' : `保存前问题 ${validation.saveErrors.length}`}
          </Tag>
          <Tag color={validation.saveErrors.length === 0 && validation.publishErrors.length === 0 ? 'success' : 'warning'}>
            {validation.saveErrors.length === 0 && validation.publishErrors.length === 0 ? '可发布' : '需发布前检查'}
          </Tag>
          <div style={{ marginLeft: 'auto', display: 'flex', gap: 8 }}>
            <Button icon={<SaveOutlined />} onClick={() => void handleSave()} loading={saving} disabled={loadingCourseAgent || loadedCourseId !== selectedCourse || testing}>保存</Button>
            <Button icon={<PlayCircleOutlined />} type="primary" ghost onClick={() => setPreviewOpen(true)}>预览</Button>
            <Button
              icon={<EyeOutlined />}
              type="primary"
              onClick={() => void handlePublish()}
              loading={saving}
              disabled={loadingCourseAgent || loadedCourseId !== selectedCourse || testing}
              style={{ background: 'linear-gradient(90deg,#00a8ff,#0078d7)', border: 'none' }}
            >
              发布
            </Button>
          </div>
        </div>

        <div style={{ padding: '10px 16px', background: '#fcfcfc', borderBottom: '1px solid #f3f3f3' }}>
          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
            <Tag color="blue">当前 Agent：{agentName || '未命名 Agent'}</Tag>
            {enabledNodeTypes.length === 0 ? (
              <Tag>暂无节点</Tag>
            ) : (
              enabledNodeTypes.map((nodeType) => (
                <Tag key={nodeType} color={NODE_TYPE_META[nodeType as BuilderNodeType]?.runtimeSupported ? 'success' : 'processing'}>
                  {NODE_TYPE_META[nodeType as BuilderNodeType]?.label || nodeType}
                </Tag>
              ))
            )}
          </div>
        </div>

        <div style={{ flex: 1, cursor: 'default', minHeight: 520 }}>
          <ReactFlow
            nodesDraggable={!testing}
            nodesConnectable={!testing}
            deleteKeyCode={testing ? null : 'Backspace'}
            nodes={nodes.map((node) => ({ ...node, data: { ...node.data, executed: testResult?.trace.some((step) => step.node_id === node.id) } }))}
            edges={edges}
            onNodesChange={onNodesChange}
            onEdgesChange={onEdgesChange}
            onConnect={onConnect}
            onNodeClick={onNodeClick}
            nodeTypes={nodeTypes}
            fitView
            style={{ background: '#ffffff', cursor: 'crosshair' }}
          >
            <Background color="#e0e0e0" gap={20} />
            <Controls />
            <MiniMap nodeColor={(node) => node.data?.color ?? '#888'} style={{ borderRadius: 8 }} />
          </ReactFlow>
        </div>
      </div>

      <Drawer
        title={selectedNode ? `配置：${selectedNode.data.label}` : '节点配置'}
        placement="right"
        width={300}
        open={drawerOpen}
        onClose={() => setDrawerOpen(false)}
        getContainer={false}
        style={{ position: 'absolute' }}
      >
        {selectedNode && (
          <Form form={form} layout="vertical">
            <Form.Item label="节点名称" name="label">
              <Input />
            </Form.Item>
            {selectedNode.data.nodeType === 'rag_node' && (
              <>
                <Form.Item label="关联课程" name="course">
                  <Select options={courses.map((course) => ({ value: course.id, label: course.name }))} />
                </Form.Item>
                <Form.Item label="Top-K 检索数" name="topK">
                  <Select options={[3, 5, 8, 10].map((value) => ({ value, label: `${value} 条` }))} />
                </Form.Item>
                <Form.Item label="最低相似度" name="similarity">
                  <Select options={[0.5, 0.6, 0.7, 0.8, 0.9].map((value) => ({ value, label: `${value}` }))} />
                </Form.Item>
              </>
            )}
            {['llm_node', 'grading_node', 'exercise_node'].includes(selectedNode.data.nodeType) && (<>
              <Form.Item label="模型" name="model" normalize={(value: string) => value.trim()}>
                <AutoComplete
                  placeholder="选择预设，或输入供应商提供的完整模型 ID"
                  filterOption={(input, option) => String(option?.value || '').toLowerCase().includes(input.toLowerCase())}
                  options={[
                    { value: 'qwen3.8-flash', label: '通义千问 qwen3.8-flash' },
                    { value: 'qwen-max', label: '通义千问 qwen-max' },
                    { value: 'deepseek-flash', label: 'DeepSeek Flash' },
                    { value: 'glm-4', label: '智谱 GLM-4' },
                  ]}
                />
              </Form.Item>
              <Form.Item label="系统提示词" name="systemPrompt"><Input.TextArea rows={4} placeholder="留空使用课程助手提示词" /></Form.Item>
              <Form.Item label="温度" name="temperature"><InputNumber min={0} max={2} step={0.1} /></Form.Item>
              <Form.Item label="最大输出长度" name="maxTokens"><InputNumber min={1} max={16384} precision={0} /></Form.Item>
              </>
            )}
            {selectedNode.data.nodeType === 'condition_node' && <>
              <Form.Item label="判断方式" name="condition"><Select options={[{ value: 'has_context', label: '检索到了课程资料' }, { value: 'contains', label: '上游文本包含关键词' }]} /></Form.Item>
              <Form.Item label="关键词（包含判断时填写）" name="value"><Input /></Form.Item>
              <Alert type="info" message="底部左侧出口为“是”，右侧出口为“否”，请分别连接。" />
            </>}
            {selectedNode.data.nodeType === 'grading_node' && <>
              <Form.Item label="作业要求" name="description"><Input.TextArea rows={3} /></Form.Item>
              <Form.Item label="评分标准" name="rubricText"><Input.TextArea rows={3} /></Form.Item>
              <Form.Item label="参考答案" name="referenceAnswer"><Input.TextArea rows={3} /></Form.Item>
              <Form.Item label="满分" name="maxScore"><InputNumber min={1} max={10000} /></Form.Item>
              <Alert type="info" message="将上游文本作为待批改内容，返回评分结果；不写入正式作业成绩。" />
            </>}
            {selectedNode.data.nodeType === 'exercise_node' && <>
              <Form.Item label="练习主题（留空使用上游文本）" name="topic"><Input /></Form.Item>
              <Form.Item label="题目数量" name="count"><InputNumber min={1} max={10} precision={0} /></Form.Item>
              <Form.Item label="难度" name="difficulty"><InputNumber min={1} max={5} precision={0} /></Form.Item>
            </>}
            {selectedNode.data.nodeType === 'analytics_node' && <Alert type="info" message="学生读取自己的学情；教师读取当前课程的汇总。身份由登录账号决定。" />}
            <Form.Item>
              <Button type="primary" block onClick={handleNodeConfigSave}>保存配置</Button>
            </Form.Item>
            <Form.Item>
              <Button danger block icon={<DeleteOutlined />} onClick={handleNodeDelete}>删除节点</Button>
            </Form.Item>
          </Form>
        )}
      </Drawer>

      <Drawer
        title="工作流预览与校验"
        placement="right"
        width={420}
        open={previewOpen}
        onClose={() => setPreviewOpen(false)}
      >
        <div style={{ display: 'grid', gap: 12 }}>
          <Input.TextArea value={testMessage} onChange={(e) => setTestMessage(e.target.value)} rows={3} placeholder="输入试运行内容" />
          <Button type="primary" icon={<PlayCircleOutlined />} loading={testing} disabled={!selectedCourse || !testMessage.trim() || saving || loadingCourseAgent || loadedCourseId !== selectedCourse} onClick={() => void handleTest()}>试运行当前画布</Button>
          <div style={{ color: '#888' }}>不保存或发布草稿。试运行会实际调用所选模型。</div>
          {testError && <Alert type="error" showIcon message={testError} />}
          {testResult && <>
            <div style={{ fontWeight: 600 }}>实际执行路径</div>
            <div>{testResult.trace.map((step) => step.label).join(' → ')}</div>
            <pre style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{testResult.response}</pre>
            {testResult.trace.map((step) => <details key={step.node_id}>
              <summary>{step.label} · {step.node_id}</summary>
              <pre style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{typeof testResult.node_outputs[step.node_id] === 'string' ? String(testResult.node_outputs[step.node_id]) : JSON.stringify(testResult.node_outputs[step.node_id], null, 2)}</pre>
            </details>)}
          </>}
          <Alert
            type={validation.saveErrors.length === 0 && validation.publishErrors.length === 0 ? 'success' : 'warning'}
            showIcon
            message={validation.saveErrors.length === 0 && validation.publishErrors.length === 0 ? '当前工作流可发布' : '当前工作流需要处理以下问题'}
            description="发布后聊天会按连线依次执行节点。条件节点决定执行分支；未走到的节点不会运行。保存草稿后需重新发布才会影响聊天。"
          />

          <div>
            <div style={{ fontWeight: 600, marginBottom: 8 }}>结构摘要</div>
            {validation.summary.map((item) => (
              <div key={item} style={{ color: '#444', marginBottom: 6 }}>{item}</div>
            ))}
          </div>

          <div>
            <div style={{ fontWeight: 600, marginBottom: 8 }}>默认参数（每个节点可单独配置）</div>
            <div style={{ color: '#444', marginBottom: 6 }}>LLM 模型：{validation.mapping.llmModel}</div>
            <div style={{ color: '#444', marginBottom: 6 }}>检索 Top-K：{validation.mapping.topK}</div>
            <div style={{ color: '#444', marginBottom: 6 }}>相似度阈值：{validation.mapping.similarity}</div>
            <div style={{ color: '#444', marginBottom: 6 }}>工具：{validation.mapping.toolNames.join(', ') || '无'}</div>
          </div>

          <div>
            <div style={{ fontWeight: 600, marginBottom: 8 }}>保存前必须修复</div>
            {validation.saveErrors.length === 0 ? (
              <Tag color="success">无</Tag>
            ) : (
              validation.saveErrors.map((item) => (
                <Alert key={item} type="error" showIcon message={item} style={{ marginBottom: 8 }} />
              ))
            )}
          </div>

          <div>
            <div style={{ fontWeight: 600, marginBottom: 8 }}>发布前必须修复</div>
            {validation.publishErrors.length === 0 ? (
              <Tag color="success">无</Tag>
            ) : (
              validation.publishErrors.map((item) => (
                <Alert key={item} type="warning" showIcon message={item} style={{ marginBottom: 8 }} />
              ))
            )}
          </div>

          {validation.warnings.length > 0 && (
            <div>
              <div style={{ fontWeight: 600, marginBottom: 8 }}>提示</div>
              {validation.warnings.map((item) => (
                <Alert key={item} type="info" showIcon message={item} style={{ marginBottom: 8 }} />
              ))}
            </div>
          )}
        </div>
      </Drawer>
    </div>
  )
}
