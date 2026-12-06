import assert from 'node:assert/strict'
import test from 'node:test'
import { readFile } from 'node:fs/promises'
import { URL } from 'node:url'
import { Buffer } from 'node:buffer'
import ts from 'typescript'

const source = await readFile(new URL('../src/pages/AgentBuilder/workflow.ts', import.meta.url), 'utf8')
const { outputText } = ts.transpileModule(source, { compilerOptions: { target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.ESNext } })
const {
  buildDefaultNodes, buildDefaultEdges, buildWorkflowPayload, buildPreviewKey,
  defaultNodeData, validateWorkflow, inferProviderFromModel,
  loadCourseAgent,
} = await import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`)

const makeNode = (id, type, data = {}) => ({ id, data: { ...defaultNodeData(type, 9), ...data } })

test('preview result survives canvas measurements but expires after executable edits', () => {
  const nodes = buildDefaultNodes('deepseek-flash', 9)
  const edges = buildDefaultEdges()
  const key = buildPreviewKey(nodes, edges, 9)
  const measured = nodes.map((node) => ({ ...node, width: 150, height: 40, selected: true,
    position: { x: 1, y: 2 }, data: { ...node.data, executed: true } }))
  assert.equal(buildPreviewKey(measured, edges, 9), key)
  const edited = nodes.map((node) => ({ ...node, data: { ...node.data, systemPrompt: 'new instructions' } }))
  assert.notEqual(buildPreviewKey(edited, edges, 9), key)
  assert.notEqual(buildPreviewKey(nodes, edges.slice(1), 9), key)
  assert.notEqual(buildPreviewKey(nodes, edges, 10), key)
})

test('default QA canvas is executable', () => {
  const result = validateWorkflow(buildDefaultNodes('qwen-max', 9), buildDefaultEdges(), 9)
  assert.deepEqual(result.saveErrors, [])
  assert.deepEqual(result.publishErrors, [])
})

test('new provider model IDs survive canvas save without a fixed model catalog', () => {
  const nodes = buildDefaultNodes('qwen3.8-flash', 9)
  const payload = buildWorkflowPayload(nodes, buildDefaultEdges())
  assert.equal(payload.nodes.find((node) => node.data.nodeType === 'llm_node').data.model, 'qwen3.8-flash')
  assert.equal(inferProviderFromModel('qwen3.8-flash'), 'dashscope')
  assert.equal(inferProviderFromModel('glm-4'), 'zhipu')
  assert.deepEqual(validateWorkflow(payload.nodes, payload.edges, 9).publishErrors, [])
})

test('condition handles survive save and both branches are valid', () => {
  const nodes = [makeNode('in', 'input_node'), makeNode('if', 'condition_node'),
    makeNode('yes', 'llm_node'), makeNode('no', 'llm_node'), makeNode('out', 'output_node')]
  const edges = [
    { id: '1', source: 'in', target: 'if' },
    { id: '2', source: 'if', target: 'yes', sourceHandle: 'true' },
    { id: '3', source: 'if', target: 'no', sourceHandle: 'false' },
    { id: '4', source: 'yes', target: 'out' },
    { id: '5', source: 'no', target: 'out' },
  ]
  const result = validateWorkflow(nodes, edges, 9)
  assert.deepEqual(result.saveErrors, [])
  assert.deepEqual(result.publishErrors, [])
  assert.equal(buildWorkflowPayload(nodes, edges).edges[1].sourceHandle, 'true')
  assert.equal(buildWorkflowPayload(nodes, edges).edges[2].sourceHandle, 'false')
  assert.ok(validateWorkflow(nodes, edges.slice(1), 9).publishErrors.length)
})

test('text grading can run without an LLM dialogue node', () => {
  const nodes = [makeNode('in', 'input_node'), makeNode('grade', 'grading_node'), makeNode('out', 'output_node')]
  const result = validateWorkflow(nodes, [
    { id: 'a', source: 'in', target: 'grade' }, { id: 'b', source: 'grade', target: 'out' },
  ], 9)
  assert.deepEqual(result.saveErrors, [])
  assert.deepEqual(result.publishErrors, [])
})

test('unconnected capability nodes are blocked before publication', () => {
  const nodes = [...buildDefaultNodes('qwen-max', 9), makeNode('grade', 'grading_node')]
  assert.ok(validateWorkflow(nodes, buildDefaultEdges(), 9).publishErrors.some((s) => s.includes('未连接')))
})

test('late responses from the previous course cannot install its Agent or workflow', async () => {
  const deferred = () => {
    let resolve
    const promise = new Promise((done) => { resolve = done })
    return { promise, resolve }
  }
  const oldInstances = deferred()
  const oldWorkflow = deferred()
  let selected = 1
  const transport = {
    listInstances: (id) => id === 1 ? oldInstances.promise : Promise.resolve({ data: [] }),
    listWorkflows: () => oldWorkflow.promise,
  }
  const oldLoad = loadCourseAgent(1, transport, () => selected === 1)
  oldInstances.resolve({ data: [{ id: 10, course_id: 1, is_active: true }] })
  await Promise.resolve()
  selected = 2
  const current = await loadCourseAgent(2, transport, () => selected === 2)
  oldWorkflow.resolve({ data: [{ id: 20, agent_id: 10, is_active: true }] })
  assert.equal(await oldLoad, null)
  assert.deepEqual(current, { courseId: 2, agent: null, workflow: null })
})
