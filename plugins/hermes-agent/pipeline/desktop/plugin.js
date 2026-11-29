/* Pipeline 运行看板：统一插件包的 desktop 半（官方 WebApp / Desktop，无构建、无 JSX）。
 *
 * 只读展示 pipeline 运行：列表页 + 详情页（流程图、节点面板、事件时间线、回放滑块）。
 * 数据全部来自同包后端 dashboard/plugin_api.py，经 ctx.rest 请求
 * /api/plugins/pipeline/ 下的只读路由（ctx.rest 返回已解析的数据，不是 Response）：
 *   GET /runs?pipeline=&status=               列表（summary）
 *   GET /pipelines                            流程名与运行数（筛选项）
 *   GET /runs/{pipeline}/{run_id}[?until=ID]  详情（until 为回放）
 *   GET /runs/{pipeline}/{run_id}/events?after=ID&limit=N  原始事件（增量）
 * 这里只做格式化与展示，不推导状态；不碰 Cookie / Authorization，不直连 loopback。
 *
 * 接法：与 OMH 的 desktop/plugin.js 相同，用 ctx.register 往 PANES_AREA 贡献一个面板
 * （placement: 'main'，与对话区并成标签页，给流程图足够宽度）；样式写进一个 style 元素，
 * register 时追加、dispose 时移除，所有规则限定在 .pl-root 内，颜色只用宿主主题变量。
 *
 * 只 import SDK 与 react：磁盘门只解析 '@hermes/plugin-sdk'、'react'、'react/jsx-runtime'。
 */
import { PANES_AREA } from '@hermes/plugin-sdk'
import { createElement as h, useEffect, useRef, useState } from 'react'

export const PLUGIN_ID = 'pipeline'
export const STYLE_ID = 'pipeline-desktop-pane-style'
// 页面可见时详情与列表的刷新间隔。
export const POLL_MS = 3000
// 滑块停住这么久才发 until 请求。
export const REPLAY_DEBOUNCE_MS = 300
const REQUEST_TIMEOUT_MS = 10000
const EVENT_PAGE_LIMIT = 500
// 首次载入最多翻这么多页；超出的部分由后续轮询接着取。
const MAX_EVENT_PAGES = 40
const TIMELINE_ROWS = 300

// register() 里绑定；ctx.rest 已限定在本插件的命名空间内。
let rest = null

function api(path) {
  if (!rest) return Promise.reject(new Error('pipeline 插件已卸载或尚未注册'))
  return rest(path, { timeoutMs: REQUEST_TIMEOUT_MS })
}

// ---------------------------------------------------------------------------
// 路径与错误
// ---------------------------------------------------------------------------

const enc = encodeURIComponent

export function runsPath(filter) {
  const query = []
  if (filter.pipeline) query.push('pipeline=' + enc(filter.pipeline))
  if (filter.status) query.push('status=' + enc(filter.status))
  return '/runs' + (query.length ? '?' + query.join('&') : '')
}

function runBase(pipeline, runId) {
  return '/runs/' + enc(pipeline) + '/' + enc(runId)
}

export function detailPath(pipeline, runId, until) {
  return runBase(pipeline, runId) + (until == null ? '' : '?until=' + enc(until))
}

export function eventsPath(pipeline, runId, after, limit) {
  return runBase(pipeline, runId) + '/events?after=' + enc(after) + '&limit=' + enc(limit)
}

// 宿主 rest 抛出的错误形状按目标版本确认：这里尽量取 HTTP 状态与后端给的原因，
// 取不到就退回 message；503 的原因必须原样展示，不包装成空数据。
export function describeError(error) {
  const status = error && (error.status || error.statusCode || (error.response && error.response.status)) || null
  const body = error && (error.body || error.data || (error.response && error.response.data)) || null
  let reason = ''
  if (body) {
    reason = typeof body === 'string' ? body : body.detail || body.error || body.message || ''
  }
  if (!reason) reason = (error && error.message) || String(error)
  if (typeof reason !== 'string') reason = JSON.stringify(reason)
  if (reason.charAt(0) === '{') {
    try {
      const parsed = JSON.parse(reason)
      const inner = parsed.detail || parsed.error || parsed.message
      if (inner) reason = typeof inner === 'string' ? inner : JSON.stringify(inner)
    } catch (parseError) {
      // 不是 JSON，按原文显示。
    }
  }
  return { status, reason }
}

function errorTitle(error) {
  if (error.status === 503) return '后端不可用（503）'
  if (error.status === 404) return '运行不存在（404）'
  if (error.status === 400) return '请求参数有误（400）'
  return error.status ? '请求失败（' + error.status + '）' : '请求失败'
}

// ---------------------------------------------------------------------------
// 词表与格式化
// ---------------------------------------------------------------------------

const STATUS_TEXT = { running: '运行中', blocked: '已阻塞', stalled: '已停滞', finished: '已完成', exhausted: '步数耗尽' }
const STATUS_TONE = { running: 'run', blocked: 'warn', stalled: 'stall', finished: 'ok', exhausted: 'bad' }
const STATUS_ORDER = ['running', 'blocked', 'stalled', 'finished', 'exhausted']
const NODE_STATUS_TEXT = { pending: '未到达', current: '当前', done: '已完成' }
const TASK_TEXT = { running: '进行中', ok: '成功', failed: '失败', skipped: '跳过' }
const TASK_TONE = { running: 'run', ok: 'ok', failed: 'bad', skipped: 'mute' }
const SUBAGENT_TEXT = { running: '运行中', returned: '已返回', stale: '疑似失联' }
const SUBAGENT_TONE = { running: 'run', returned: 'ok', stale: 'warn' }

function pad2(value) {
  return value < 10 ? '0' + value : String(value)
}

export function formatClock(ts) {
  if (typeof ts !== 'number') return '—'
  const date = new Date(ts * 1000)
  const time = pad2(date.getHours()) + ':' + pad2(date.getMinutes()) + ':' + pad2(date.getSeconds())
  const today = new Date()
  const sameDay = date.getFullYear() === today.getFullYear() && date.getMonth() === today.getMonth() && date.getDate() === today.getDate()
  return sameDay ? time : pad2(date.getMonth() + 1) + '-' + pad2(date.getDate()) + ' ' + time
}

export function formatAge(ts, nowMs) {
  if (typeof ts !== 'number') return '—'
  const seconds = Math.max(0, Math.round(nowMs / 1000 - ts))
  if (seconds < 5) return '刚刚'
  if (seconds < 60) return seconds + ' 秒前'
  if (seconds < 3600) return Math.floor(seconds / 60) + ' 分钟前'
  if (seconds < 86400) return Math.floor(seconds / 3600) + ' 小时前'
  return Math.floor(seconds / 86400) + ' 天前'
}

export function formatDuration(seconds) {
  if (typeof seconds !== 'number') return '—'
  const total = Math.max(0, Math.round(seconds))
  if (total < 60) return total + ' 秒'
  if (total < 3600) return Math.floor(total / 60) + ' 分 ' + (total % 60) + ' 秒'
  return Math.floor(total / 3600) + ' 时 ' + Math.floor((total % 3600) / 60) + ' 分'
}

function clip(text, max) {
  const value = text == null ? '' : String(text)
  return value.length > max ? value.slice(0, max - 1) + '…' : value
}

function shortId(id) {
  return id ? clip(id, 10) : ''
}

function uniq(list) {
  return Array.from(new Set(list))
}

// ---------------------------------------------------------------------------
// 事件种类表：分组（控制 / 上报 / hook）、短标签、一行描述。契约的 kind 是封闭集合，
// 表外的 kind 按来源兜底分组，原样显示种类名。
// ---------------------------------------------------------------------------

export const EVENT_GROUPS = [
  { id: 'control', label: '控制' },
  { id: 'report', label: '上报' },
  { id: 'hook', label: 'hook' }
]

function dataOf(event) {
  return event.data && typeof event.data === 'object' ? event.data : {}
}

// 核心库冻结的 scope 是 {mode: 'whole-repo' | 'files', files: [...]}；别的形状原样显示。
export function describeScope(scope) {
  if (scope.mode === 'whole-repo') return '整个仓库'
  if (scope.mode === 'files' && Array.isArray(scope.files)) return scope.files.length + ' 个文件：' + scope.files.join('、')
  return JSON.stringify(scope)
}

function joinText(parts) {
  return parts.filter(part => part !== '' && part != null).join(' · ')
}

export const EVENT_KINDS = {
  'run.started': { group: 'control', label: '运行开始', describe: event => (event.node ? '起点 ' + event.node : '') },
  'transition': {
    group: 'control',
    label: '推进',
    describe: event => {
      const data = dataOf(event)
      return joinText([data.from + ' → ' + data.to, data.event, clip(data.evidence, 80)])
    }
  },
  'task.started': { group: 'report', label: '任务开始', describe: event => joinText([event.task_id, dataOf(event).label]) },
  'task.progress': {
    group: 'report',
    label: '任务进度',
    describe: event => {
      const data = dataOf(event)
      return joinText([event.task_id, data.percent == null ? '' : data.percent + '%', data.message])
    }
  },
  'task.finished': {
    group: 'report',
    label: '任务结束',
    describe: event => {
      const data = dataOf(event)
      return joinText([event.task_id, TASK_TEXT[data.outcome] || data.outcome, data.message])
    },
    tone: event => (dataOf(event).outcome === 'failed' ? 'bad' : '')
  },
  'node.blocked': { group: 'report', label: '节点阻塞', describe: event => dataOf(event).reason || '', tone: () => 'warn' },
  'node.unblocked': { group: 'report', label: '解除阻塞', describe: event => dataOf(event).message || '' },
  'note': { group: 'report', label: '备注', describe: event => dataOf(event).message || '' },
  'session.bound': {
    group: 'hook',
    label: '会话绑定',
    describe: event => {
      const data = dataOf(event)
      return joinText([data.role === 'owner' ? '主会话' : '子会话', data.via, shortId(event.session_id)])
    }
  },
  'subagent.started': { group: 'hook', label: '子代理启动', describe: event => shortId(event.subagent_id) },
  'subagent.dispatched': {
    group: 'hook',
    label: '子代理派发',
    describe: event => {
      const data = dataOf(event)
      return joinText([data.mode, (data.subagent_ids || []).length + ' 个'])
    }
  },
  'subagent.stopped': {
    group: 'hook',
    label: '子代理结束',
    describe: event => {
      const data = dataOf(event)
      return joinText([shortId(event.subagent_id), data.status, data.duration_ms == null ? '' : formatDuration(data.duration_ms / 1000)])
    }
  },
  'tool.finished': {
    group: 'hook',
    label: '工具调用',
    describe: event => {
      const data = dataOf(event)
      return joinText([data.tool, data.ok ? '成功' : '失败', data.error, data.duration_ms == null ? '' : data.duration_ms + ' ms'])
    },
    tone: event => (dataOf(event).ok === false ? 'bad' : '')
  },
  'llm.call': {
    group: 'hook',
    label: '模型调用',
    describe: event => {
      const data = dataOf(event)
      const tokens = data.input_tokens == null && data.output_tokens == null ? '' : '入 ' + (data.input_tokens || 0) + ' 出 ' + (data.output_tokens || 0)
      return joinText([data.model, tokens, data.duration_ms == null ? '' : data.duration_ms + ' ms'])
    }
  },
  'turn.interrupted': { group: 'hook', label: '回合中断', describe: event => dataOf(event).reason || '', tone: () => 'warn' },
  'session.ended': { group: 'hook', label: '会话结束', describe: event => shortId(event.session_id) }
}

export function describeEvent(event) {
  const known = EVENT_KINDS[event.kind]
  if (known) {
    return { group: known.group, label: known.label, text: known.describe(event), tone: known.tone ? known.tone(event) : '' }
  }
  return { group: event.source === 'hook' ? 'hook' : 'report', label: event.kind, text: '', tone: '' }
}

// ---------------------------------------------------------------------------
// 流程图布局：按到起点的距离分列（终点节点放最后一列），沿用 tools/pipeline/viewer.html
// 的做法，节点尺寸与间距缩小以适配面板宽度。
// ---------------------------------------------------------------------------

const NODE_W = 156
const NODE_H = 50
const COL_GAP = 214
const ROW_GAP = 86
const PAD_X = 28
const PAD_TOP = 44
const PAD_RIGHT = 64
const PAD_BOTTOM = 24

export function layoutGraph(nodes, initial) {
  const byId = new Map(nodes.map(node => [node.id, node]))
  const start = byId.has(initial) ? initial : nodes.length ? nodes[0].id : null
  const distance = new Map()
  if (start !== null) {
    distance.set(start, 0)
    const queue = [start]
    while (queue.length) {
      const id = queue.shift()
      Object.values(byId.get(id).events || {}).forEach(target => {
        if (byId.has(target) && !distance.has(target)) {
          distance.set(target, distance.get(id) + 1)
          queue.push(target)
        }
      })
    }
  }
  const reached = Math.max(0, ...distance.values())
  nodes.forEach(node => {
    if (node.final || !distance.has(node.id)) distance.set(node.id, reached + 1)
  })

  const rowOf = new Map()
  const positions = new Map()
  let maxRows = 1
  let maxCol = 0
  nodes.forEach(node => {
    const col = distance.get(node.id)
    const row = rowOf.get(col) || 0
    rowOf.set(col, row + 1)
    positions.set(node.id, { col, row, x: PAD_X + col * COL_GAP, y: PAD_TOP + row * ROW_GAP })
    maxRows = Math.max(maxRows, row + 1)
    maxCol = Math.max(maxCol, col)
  })

  // 同一对 (from, to) 的多个事件合并成一条边，标签并列。
  const grouped = new Map()
  nodes.forEach(node => {
    Object.entries(node.events || {}).forEach(([event, target]) => {
      if (!byId.has(target)) return
      const key = node.id + '\u0000' + target
      if (!grouped.has(key)) grouped.set(key, { key, from: node.id, to: target, events: [] })
      grouped.get(key).events.push(event)
    })
  })

  let bottom = PAD_TOP + (maxRows - 1) * ROW_GAP + NODE_H
  const edges = Array.from(grouped.values()).map(edge => {
    const a = positions.get(edge.from)
    const b = positions.get(edge.to)
    if (edge.from === edge.to) {
      const x = a.x
      const y = a.y
      return { ...edge, d: `M ${x + 36} ${y} C ${x + 36} ${y - 36}, ${x + NODE_W - 36} ${y - 36}, ${x + NODE_W - 36} ${y}`, lx: x + NODE_W / 2, ly: y - 30, anchor: 'middle' }
    }
    if (b.col > a.col) {
      const sx = a.x + NODE_W
      const sy = a.y + NODE_H / 2
      const tx = b.x
      const ty = b.y + NODE_H / 2
      const mx = (sx + tx) / 2
      return { ...edge, d: `M ${sx} ${sy} C ${mx} ${sy}, ${mx} ${ty}, ${tx} ${ty}`, lx: mx, ly: (sy + ty) / 2 - 6, anchor: 'middle' }
    }
    if (b.col === a.col) {
      const sx = a.x + NODE_W
      const sy = a.y + NODE_H / 2
      const ty = b.y + NODE_H / 2
      return { ...edge, d: `M ${sx} ${sy} C ${sx + 38} ${sy}, ${sx + 38} ${ty}, ${sx} ${ty}`, lx: sx + 42, ly: (sy + ty) / 2 + 4, anchor: 'start' }
    }
    const sx = a.x + NODE_W / 2
    const sy = a.y + NODE_H
    const tx = b.x + NODE_W / 2
    const ty = b.y + NODE_H
    const dip = Math.max(sy, ty) + 30 + (a.col - b.col) * 14
    const ly = (sy + ty) / 8 + 0.75 * dip + 14
    bottom = Math.max(bottom, ly)
    return { ...edge, d: `M ${sx} ${sy} C ${sx} ${dip}, ${tx} ${dip}, ${tx} ${ty}`, lx: (sx + tx) / 2, ly, anchor: 'middle' }
  })

  return {
    positions,
    edges,
    width: PAD_X + maxCol * COL_GAP + NODE_W + PAD_RIGHT,
    height: bottom + PAD_BOTTOM
  }
}

// 节点在图上的色调：当前节点遇到阻塞 / 停滞 / 耗尽时换警示色，已完成运行里的终点按完成色。
export function nodeTone(nodeStatus, runStatus) {
  if (nodeStatus === 'done') return 'ok'
  if (nodeStatus !== 'current') return 'mute'
  if (runStatus === 'blocked') return 'warn'
  if (runStatus === 'stalled') return 'stall'
  if (runStatus === 'exhausted') return 'bad'
  if (runStatus === 'finished') return 'ok'
  return 'run'
}

// ---------------------------------------------------------------------------
// 钩子
// ---------------------------------------------------------------------------

function useAlive() {
  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])
  return alive
}

// 页面可见 = 文档可见且根节点在视口内（标签页被藏起来时 IntersectionObserver 报不可见）。
function useVisible(rootRef) {
  const [visible, setVisible] = useState(document.visibilityState !== 'hidden')
  useEffect(() => {
    let documentShown = document.visibilityState !== 'hidden'
    let inView = true
    const apply = () => setVisible(documentShown && inView)
    const onVisibility = () => {
      documentShown = document.visibilityState !== 'hidden'
      apply()
    }
    document.addEventListener('visibilitychange', onVisibility)
    let observer = null
    if (typeof IntersectionObserver === 'function' && rootRef.current) {
      observer = new IntersectionObserver(entries => {
        inView = entries[entries.length - 1].isIntersecting
        apply()
      })
      observer.observe(rootRef.current)
    }
    apply()
    return () => {
      document.removeEventListener('visibilitychange', onVisibility)
      if (observer) observer.disconnect()
    }
  }, [rootRef])
  return visible
}

// active 时立即跑一次并每 POLL_MS 再跑；不可见时停。key 变化重新开始。
// 从未跑过时即使不可见也跑一次，保证首屏有数据。tick 自己负责捕获并上报错误。
function usePolling(tick, active, key) {
  const tickRef = useRef(tick)
  tickRef.current = tick
  const ranFor = useRef(null)
  useEffect(() => {
    if (!active && ranFor.current === key) return undefined
    ranFor.current = key
    let stopped = false
    let timer = null
    async function loop() {
      try {
        await tickRef.current()
      } finally {
        if (active && !stopped) timer = setTimeout(loop, POLL_MS)
      }
    }
    loop()
    return () => {
      stopped = true
      clearTimeout(timer)
    }
  }, [active, key])
}

// ---------------------------------------------------------------------------
// 小件
// ---------------------------------------------------------------------------

function Tag({ tone, title, children }) {
  return h('span', { className: 'pl-tag', 'data-tone': tone || 'mute', title }, children)
}

function ErrorBox({ error, onRetry }) {
  return h('div', { className: 'pl-error', role: 'alert' },
    h('strong', null, errorTitle(error)),
    error.reason ? h('span', { className: 'pl-error-reason' }, error.reason) : null,
    onRetry ? h('button', { type: 'button', className: 'pl-btn', onClick: onRetry }, '重试') : null)
}

function Banner({ error }) {
  return h('div', { className: 'pl-banner', role: 'status' }, '刷新失败（' + (error.status ? error.status + '：' : '') + error.reason + '），当前显示的是上一次取到的数据')
}

function Empty({ children }) {
  return h('div', { className: 'pl-empty' }, children)
}

function CountCell({ value, tone, label }) {
  const number = typeof value === 'number' ? value : 0
  return h('td', { className: 'pl-num', title: label },
    number > 0 ? h('span', { className: 'pl-count', 'data-tone': tone }, number) : h('span', { className: 'pl-zero' }, '·'))
}

// ---------------------------------------------------------------------------
// 列表页
// ---------------------------------------------------------------------------

function RunList({ filter, onFilter, visible, onOpen }) {
  const alive = useAlive()
  const [state, setState] = useState({ runs: null, pipelines: null, error: null })
  const filterRef = useRef(filter)
  filterRef.current = filter
  const pipelinesRef = useRef(null)
  const seq = useRef(0)

  async function refresh() {
    const mine = ++seq.current
    const stale = () => !alive.current || mine !== seq.current
    try {
      const data = await api(runsPath(filterRef.current))
      if (stale()) return
      if (!data || !Array.isArray(data.runs)) throw new Error('runs 响应格式不对')
      // 流程名只是筛选项来源；取不到时退回列表里出现过的流程名，主数据的错误照常上报。
      if (!pipelinesRef.current) {
        pipelinesRef.current = await api('/pipelines').then(
          result => (result && Array.isArray(result.pipelines) ? result.pipelines : null),
          () => null
        )
        if (stale()) return
      }
      setState({ runs: data.runs, pipelines: pipelinesRef.current, error: null })
    } catch (error) {
      if (!stale()) setState(prev => ({ ...prev, error: describeError(error) }))
    }
  }

  usePolling(refresh, visible, filter.pipeline + '|' + filter.status)

  const { runs, pipelines, error } = state
  const nowMs = Date.now()
  const names = pipelines ? pipelines.map(item => item.name) : uniq((runs || []).map(run => run.pipeline))
  if (filter.pipeline && names.indexOf(filter.pipeline) === -1) names.push(filter.pipeline)
  const filtered = Boolean(filter.pipeline || filter.status)

  let body
  if (runs === null) {
    body = error ? h(ErrorBox, { error, onRetry: refresh }) : h(Empty, null, '加载中…')
  } else if (runs.length === 0) {
    body = h(Empty, null, filtered ? '没有符合筛选条件的运行' : '还没有任何运行记录')
  } else {
    body = h('div', { className: 'pl-scroll' },
      h('table', { className: 'pl-table' },
        h('thead', null, h('tr', null,
          ['流程', '运行 ID', '状态', '当前节点', '进度', '最后活动'].map(title => h('th', { key: title }, title)),
          h('th', { className: 'pl-num', title: '失败任务数' }, '失败任务'),
          h('th', { className: 'pl-num', title: '在跑子代理数' }, '在跑子代理'),
          h('th', { className: 'pl-num', title: '工具报错数' }, '工具报错'))),
        h('tbody', null, runs.map(run => {
          const progress = run.progress || { visited: 0, total: 0 }
          const percent = progress.total ? Math.round((100 * progress.visited) / progress.total) : 0
          const counts = run.counts || {}
          return h('tr', { key: run.run_key, className: 'pl-row', onClick: () => onOpen(run) },
            h('td', null, run.pipeline),
            h('td', null, h('button', {
              type: 'button',
              className: 'pl-link pl-mono',
              onClick: event => {
                event.stopPropagation()
                onOpen(run)
              }
            }, run.run_id)),
            h('td', null, h(Tag, { tone: STATUS_TONE[run.status], title: run.blocked_reason || undefined }, STATUS_TEXT[run.status] || run.status)),
            h('td', { className: 'pl-mono' }, run.current_node),
            h('td', null, h('span', { className: 'pl-progress' },
              h('span', { className: 'pl-bar' }, h('span', { style: { width: percent + '%' } })),
              h('span', { className: 'pl-mono' }, progress.visited + '/' + progress.total))),
            h('td', { title: formatClock(run.last_activity_at) }, formatAge(run.last_activity_at, nowMs)),
            h(CountCell, { value: counts.tasks_failed, tone: 'bad', label: '失败任务' }),
            h(CountCell, { value: counts.subagents_running, tone: 'run', label: '在跑子代理' }),
            h(CountCell, { value: counts.tool_errors, tone: 'bad', label: '工具报错' }))
        }))))
  }

  return h('div', { className: 'pl-list' },
    h('div', { className: 'pl-toolbar' },
      h('label', { className: 'pl-field' }, '流程',
        h('select', { value: filter.pipeline, onChange: event => onFilter({ ...filter, pipeline: event.target.value }) },
          h('option', { value: '' }, '全部'),
          names.map(name => {
            const item = pipelines && pipelines.find(entry => entry.name === name)
            return h('option', { key: name, value: name }, item ? name + '（' + item.runs + '）' : name)
          }))),
      h('label', { className: 'pl-field' }, '状态',
        h('select', { value: filter.status, onChange: event => onFilter({ ...filter, status: event.target.value }) },
          h('option', { value: '' }, '全部'),
          STATUS_ORDER.map(status => h('option', { key: status, value: status }, STATUS_TEXT[status])))),
      h('button', { type: 'button', className: 'pl-btn', onClick: refresh }, '刷新'),
      runs ? h('span', { className: 'pl-muted' }, '共 ' + runs.length + ' 个运行') : null),
    runs !== null && error ? h(Banner, { error }) : null,
    body)
}

// ---------------------------------------------------------------------------
// 详情页
// ---------------------------------------------------------------------------

function Fact({ label, children }) {
  return h('div', { className: 'pl-fact' }, h('span', { className: 'pl-fact-k' }, label), h('span', { className: 'pl-fact-v' }, children))
}

function RunHeader({ detail, replaying }) {
  const nowMs = Date.now()
  const progress = detail.progress || { visited: 0, total: 0 }
  const counts = detail.counts || {}
  return h('section', { className: 'pl-card pl-header' },
    h('div', { className: 'pl-title' },
      h('span', { className: 'pl-mono' }, detail.pipeline + ' / ' + detail.run_id),
      h(Tag, { tone: STATUS_TONE[detail.status] }, STATUS_TEXT[detail.status] || detail.status),
      replaying ? h(Tag, { tone: 'mute' }, '回放 · 截至事件 #' + detail.as_of_event_id) : null),
    detail.blocked_reason ? h('div', { className: 'pl-note', 'data-tone': 'warn' }, '阻塞原因：' + detail.blocked_reason) : null,
    h('div', { className: 'pl-facts' },
      h(Fact, { label: '当前节点' }, h('span', { className: 'pl-mono' }, detail.current_node)),
      h(Fact, { label: '步数' }, detail.revision + ' / ' + detail.max_steps),
      h(Fact, { label: '进度' }, progress.visited + ' / ' + progress.total + ' 个节点'),
      h(Fact, { label: '已用时' }, formatDuration(detail.elapsed_s)),
      h(Fact, { label: '创建于' }, formatClock(detail.created_at)),
      h(Fact, { label: '最后活动' }, formatClock(detail.last_activity_at) + '（' + formatAge(detail.last_activity_at, nowMs) + '）'),
      h(Fact, { label: '任务' }, '进行中 ' + (counts.tasks_open || 0) + ' · 失败 ' + (counts.tasks_failed || 0)),
      h(Fact, { label: '子代理在跑' }, counts.subagents_running || 0),
      h(Fact, { label: '工具报错' }, counts.tool_errors || 0),
      detail.definition_sha256 ? h(Fact, { label: '定义' }, h('span', { className: 'pl-mono', title: detail.definition_sha256 }, detail.definition_sha256.slice(0, 12))) : null,
      detail.scope ? h(Fact, { label: '范围' }, h('span', { title: JSON.stringify(detail.scope) }, clip(describeScope(detail.scope), 120))) : null))
}

function ReplayBar({ events, pos, replaying, busy, error, onScrub, onLive }) {
  const current = events[pos]
  const info = current ? describeEvent(current) : null
  return h('section', { className: 'pl-card pl-replay' },
    h('div', { className: 'pl-replay-row' },
      h('strong', null, '回放'),
      h('input', {
        type: 'range',
        className: 'pl-slider',
        min: 0,
        max: Math.max(0, events.length - 1),
        step: 1,
        value: pos,
        disabled: events.length < 2,
        'aria-label': '回放位置（按事件）',
        onChange: event => onScrub(Number(event.target.value))
      }),
      replaying ? h(Tag, { tone: 'mute' }, busy ? '加载中…' : '回放中') : h(Tag, { tone: 'run' }, '实时'),
      h('button', { type: 'button', className: 'pl-btn', disabled: !replaying, onClick: onLive }, '回到实时')),
    current ? h('div', { className: 'pl-muted pl-replay-info' },
      '第 ' + (pos + 1) + ' / ' + events.length + ' 条 · 事件 #' + current.id + ' · ' + formatClock(current.ts) + ' · ' + info.label + (info.text ? ' · ' + clip(info.text, 90) : '')) : null,
    error ? h('div', { className: 'pl-note', 'data-tone': 'bad', role: 'alert' }, '回放请求失败（' + (error.status ? error.status + '：' : '') + error.reason + '）') : null)
}

function FlowGraph({ detail, selected, onSelect }) {
  const nodes = Array.isArray(detail.nodes) ? detail.nodes : []
  if (nodes.length === 0) return h(Empty, null, '定义里没有节点')
  const states = detail.node_states || {}
  const layout = layoutGraph(nodes, detail.initial)
  const traversed = new Map()
  ;(detail.transitions || []).forEach(step => {
    const key = step.from + '\u0000' + step.to
    traversed.set(key, (traversed.get(key) || 0) + 1)
  })
  const edgeLayer = layout.edges.map(edge => {
    const count = traversed.get(edge.key) || 0
    const label = clip(edge.events.join(' / '), 30) + (count > 1 ? ' ×' + count : '')
    return h('g', { key: edge.key, className: 'pl-edge', 'data-visited': count > 0 },
      h('path', { d: edge.d, markerEnd: count > 0 ? 'url(#pl-arrow-hit)' : 'url(#pl-arrow)' }),
      h('text', { x: edge.lx, y: edge.ly, textAnchor: edge.anchor }, label))
  })
  const nodeLayer = nodes.map(node => {
    const pos = layout.positions.get(node.id)
    const state = states[node.id] || {}
    const tone = nodeTone(state.status, detail.status)
    const visits = Array.isArray(state.visits) ? state.visits.length : 0
    const caption = state.status === 'current'
      ? (detail.status === 'running' || detail.status === 'finished' ? NODE_STATUS_TEXT.current : STATUS_TEXT[detail.status])
      : NODE_STATUS_TEXT[state.status] || '未到达'
    const pick = () => onSelect(node.id)
    return h('g', {
      key: node.id,
      className: 'pl-node',
      'data-tone': tone,
      'data-pending': state.status !== 'current' && state.status !== 'done',
      'data-selected': selected === node.id,
      tabIndex: 0,
      role: 'button',
      'aria-label': '节点 ' + node.id + '，' + caption,
      onClick: pick,
      onKeyDown: event => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault()
          pick()
        }
      }
    },
    h('rect', { x: pos.x, y: pos.y, width: NODE_W, height: NODE_H, rx: 8 }),
    h('text', { x: pos.x + 12, y: pos.y + 21, className: 'pl-node-title' }, clip(node.id, 17)),
    h('text', { x: pos.x + 12, y: pos.y + 38, className: 'pl-node-sub' }, caption + (node.final ? ' · 终点' : '')),
    visits > 1 ? h('g', { className: 'pl-visits' },
      h('circle', { cx: pos.x + NODE_W - 4, cy: pos.y + 4, r: 11 }),
      h('text', { x: pos.x + NODE_W - 4, y: pos.y + 8, textAnchor: 'middle' }, '×' + visits)) : null)
  })
  return h('div', { className: 'pl-scroll pl-graph' },
    h('svg', { width: layout.width, height: layout.height, viewBox: '0 0 ' + layout.width + ' ' + layout.height, role: 'group', 'aria-label': '流程图，共 ' + nodes.length + ' 个节点' },
      h('defs', null,
        h('marker', { id: 'pl-arrow', markerWidth: 8, markerHeight: 8, refX: 7, refY: 4, orient: 'auto', markerUnits: 'strokeWidth' }, h('path', { className: 'pl-arrow', d: 'M0,0 L8,4 L0,8 z' })),
        h('marker', { id: 'pl-arrow-hit', markerWidth: 8, markerHeight: 8, refX: 7, refY: 4, orient: 'auto', markerUnits: 'strokeWidth' }, h('path', { className: 'pl-arrow pl-arrow-hit', d: 'M0,0 L8,4 L0,8 z' }))),
      h('g', null, edgeLayer),
      h('g', null, nodeLayer)))
}

function Stat({ label, value, tone }) {
  return h('div', { className: 'pl-stat', 'data-tone': tone || undefined },
    h('span', { className: 'pl-fact-k' }, label), h('span', { className: 'pl-stat-v' }, value))
}

function NodePanel({ node, state, runStatus }) {
  if (!node) return h('section', { className: 'pl-card' }, h(Empty, null, '点流程图里的节点查看详情'))
  if (!state) return h('section', { className: 'pl-card' }, h('div', { className: 'pl-title' }, h('span', { className: 'pl-mono' }, node.id)), h(Empty, null, '该节点没有派生数据'))
  const tokens = state.tokens || {}
  const visits = Array.isArray(state.visits) ? state.visits : []
  const tasks = Array.isArray(state.tasks) ? state.tasks : []
  const subagents = Array.isArray(state.subagents) ? state.subagents : []
  return h('section', { className: 'pl-card pl-panel' },
    h('div', { className: 'pl-title' },
      h('span', { className: 'pl-mono' }, node.id),
      h(Tag, { tone: nodeTone(state.status, runStatus) }, NODE_STATUS_TEXT[state.status] || state.status),
      node.final ? h(Tag, { tone: 'mute' }, '终点') : null),
    node.instruction ? h('div', { className: 'pl-muted pl-instruction', title: node.instruction }, clip(node.instruction, 160)) : null,
    state.blocked ? h('div', { className: 'pl-note', 'data-tone': 'warn' }, '阻塞：' + state.blocked.reason + '（自 ' + formatClock(state.blocked.since) + '）') : null,
    h('div', { className: 'pl-stats' },
      h(Stat, { label: '停留次数', value: visits.length }),
      h(Stat, { label: '累计耗时', value: formatDuration(state.duration_s) }),
      h(Stat, { label: '工具调用', value: state.tool_calls || 0 }),
      h(Stat, { label: '工具报错', value: state.tool_errors || 0, tone: state.tool_errors ? 'bad' : undefined }),
      h(Stat, { label: '模型调用', value: state.llm_calls || 0 }),
      h(Stat, { label: 'tokens 入 / 出', value: (tokens.input || 0) + ' / ' + (tokens.output || 0) }),
      h(Stat, { label: '最近活动', value: formatClock(state.last_activity_at) })),
    h('h4', null, '停留记录（' + visits.length + '）'),
    visits.length === 0 ? h('div', { className: 'pl-muted' }, '尚未进入') : h('ol', { className: 'pl-list-plain' }, visits.map((visit, index) =>
      h('li', { key: index },
        h('span', { className: 'pl-mono' }, '#' + (index + 1)),
        ' 进入 ' + formatClock(visit.entered_at) + ' · ' + (visit.exited_at == null ? '停留中' : '离开 ' + formatClock(visit.exited_at)),
        visit.via_event ? ' · 经 ' + visit.via_event : ''))),
    h('h4', null, '任务（' + tasks.length + '）'),
    tasks.length === 0 ? h('div', { className: 'pl-muted' }, '没有任务') : h('ul', { className: 'pl-list-plain' }, tasks.map(task =>
      h('li', { key: task.task_id },
        h(Tag, { tone: TASK_TONE[task.status] }, TASK_TEXT[task.status] || task.status),
        ' ', h('span', { className: 'pl-mono' }, task.task_id), task.label ? ' · ' + task.label : '',
        typeof task.percent === 'number' ? ' · ' + task.percent + '%' : '',
        task.last_message ? h('div', { className: 'pl-muted' }, clip(task.last_message, 120)) : null))),
    h('h4', null, '子代理（' + subagents.length + '）'),
    subagents.length === 0 ? h('div', { className: 'pl-muted' }, '没有子代理') : h('ul', { className: 'pl-list-plain' }, subagents.map(sub =>
      h('li', { key: sub.subagent_id + ':' + (sub.session_id || '') },
        h(Tag, { tone: SUBAGENT_TONE[sub.status] }, SUBAGENT_TEXT[sub.status] || sub.status),
        ' ', h('span', { className: 'pl-mono', title: sub.subagent_id }, shortId(sub.subagent_id)),
        sub.duration_ms == null ? '' : ' · ' + formatDuration(sub.duration_ms / 1000),
        sub.result_status ? ' · 结果 ' + sub.result_status : ''))))
}

function Timeline({ events, groupsOn, onToggle, untilId }) {
  const counts = {}
  const described = events.map(event => {
    const info = describeEvent(event)
    counts[info.group] = (counts[info.group] || 0) + 1
    return { event, info }
  })
  const shown = described.filter(item => groupsOn[item.info.group])
  const rows = shown.slice(-TIMELINE_ROWS).reverse()
  return h('section', { className: 'pl-card pl-timeline' },
    h('div', { className: 'pl-title' },
      h('strong', null, '事件时间线'),
      EVENT_GROUPS.map(group => h('button', {
        key: group.id,
        type: 'button',
        className: 'pl-chip',
        'aria-pressed': groupsOn[group.id],
        onClick: () => onToggle(group.id)
      }, group.label + ' ' + (counts[group.id] || 0)))),
    events.length === 0 ? h(Empty, null, '这个运行还没有事件')
      : shown.length === 0 ? h(Empty, null, '当前筛选下没有事件')
        : h('ul', { className: 'pl-events' },
          shown.length > rows.length ? h('li', { className: 'pl-muted' }, '只显示最新 ' + rows.length + ' 条，更早的 ' + (shown.length - rows.length) + ' 条已折叠') : null,
          rows.map(({ event, info }) => h('li', { key: event.id, className: 'pl-ev', 'data-future': event.id > untilId, 'data-tone': info.tone || undefined },
            h('span', { className: 'pl-mono pl-ev-time' }, formatClock(event.ts)),
            h('span', { className: 'pl-ev-kind', 'data-group': info.group }, info.label),
            event.node ? h('span', { className: 'pl-mono pl-ev-node' }, event.node) : null,
            h('span', { className: 'pl-ev-text' }, info.text)))))
}

function RunDetail({ pipeline, runId, visible, onBack }) {
  const alive = useAlive()
  const [state, setState] = useState({ detail: null, events: [], error: null })
  const [replay, setReplay] = useState(null)
  const [picked, setPicked] = useState(null)
  const [groupsOn, setGroupsOn] = useState({ control: true, report: true, hook: true })

  // 轮询要读的可变状态放 ref，避免从渲染闭包里读到旧值。
  const eventsRef = useRef([])
  const cursorRef = useRef(0)
  const loadedRef = useRef(false)
  const replayRef = useRef(null)
  const tickSeq = useRef(0)
  const replaySeq = useRef(0)
  const debounceRef = useRef(null)

  function putReplay(next) {
    replayRef.current = next
    setReplay(next)
  }

  async function pullEvents(after, maxPages) {
    let cursor = after
    const collected = []
    for (let page = 0; page < maxPages; page += 1) {
      if (!alive.current) return null
      const result = await api(eventsPath(pipeline, runId, cursor, EVENT_PAGE_LIMIT))
      if (!result || !Array.isArray(result.events)) throw new Error('events 响应格式不对')
      collected.push(...result.events)
      const last = result.events.length ? result.events[result.events.length - 1].id : cursor
      cursor = Math.max(cursor, last, Number.isInteger(result.next_after) ? result.next_after : cursor)
      if (result.events.length < EVENT_PAGE_LIMIT) break
    }
    return { events: collected, cursor }
  }

  // 先取增量事件；有新事件（或首次）才取 detail。回放中只让滑块变长，不动回放的 detail。
  async function tick() {
    const mine = ++tickSeq.current
    const stale = () => !alive.current || mine !== tickSeq.current
    try {
      const pulled = await pullEvents(cursorRef.current, loadedRef.current ? 1 : MAX_EVENT_PAGES)
      if (!pulled || stale()) return
      const fresh = pulled.events.length > 0
      let detail = null
      if (!loadedRef.current || (fresh && !replayRef.current)) {
        detail = await api(detailPath(pipeline, runId))
        if (stale()) return
      }
      cursorRef.current = pulled.cursor
      if (fresh) eventsRef.current = eventsRef.current.concat(pulled.events)
      loadedRef.current = true
      setState(prev => ({ detail: detail || prev.detail, events: eventsRef.current, error: null }))
    } catch (error) {
      if (!stale()) setState(prev => ({ ...prev, error: describeError(error) }))
    }
  }

  usePolling(tick, visible, pipeline + '/' + runId)

  useEffect(() => () => clearTimeout(debounceRef.current), [])

  // 滑块：立即移动，停住 REPLAY_DEBOUNCE_MS 后才按事件 id 取 detail?until=；滑到最右回到实时。
  function scrubTo(pos) {
    const events = eventsRef.current
    const atEnd = pos >= events.length - 1
    const previous = replayRef.current
    putReplay(atEnd ? null : { pos, detail: previous ? previous.detail : null, busy: true, error: null })
    clearTimeout(debounceRef.current)
    const mine = ++replaySeq.current
    debounceRef.current = setTimeout(async () => {
      const stale = () => !alive.current || mine !== replaySeq.current
      if (stale()) return
      try {
        const detail = await api(detailPath(pipeline, runId, atEnd ? null : events[pos].id))
        if (stale()) return
        if (atEnd) setState(prev => ({ ...prev, detail, error: null }))
        else putReplay({ pos, detail, busy: false, error: null })
      } catch (error) {
        if (stale()) return
        const described = describeError(error)
        if (atEnd) setState(prev => ({ ...prev, error: described }))
        else putReplay({ pos, detail: replayRef.current ? replayRef.current.detail : null, busy: false, error: described })
      }
    }, REPLAY_DEBOUNCE_MS)
  }

  const { detail: liveDetail, events, error } = state
  const replaying = replay !== null
  const shown = replay && replay.detail ? replay.detail : liveDetail
  const pos = replay ? replay.pos : Math.max(0, events.length - 1)
  const untilId = replay && events[replay.pos] ? events[replay.pos].id : Infinity

  let content
  if (!shown) {
    content = error ? h(ErrorBox, { error, onRetry: tick }) : h(Empty, null, '加载中…')
  } else {
    const nodes = Array.isArray(shown.nodes) ? shown.nodes : []
    const selectedId = picked && nodes.some(node => node.id === picked) ? picked : shown.current_node
    content = h('div', { className: 'pl-body', 'data-busy': Boolean(replay && replay.busy) },
      error ? h(Banner, { error }) : null,
      h(RunHeader, { detail: shown, replaying }),
      h(ReplayBar, {
        events,
        pos,
        replaying,
        busy: Boolean(replay && replay.busy),
        error: replay ? replay.error : null,
        onScrub: scrubTo,
        onLive: () => scrubTo(Math.max(0, events.length - 1))
      }),
      h('section', { className: 'pl-card' }, h(FlowGraph, { detail: shown, selected: selectedId, onSelect: setPicked })),
      h('div', { className: 'pl-split' },
        h(NodePanel, { node: nodes.find(node => node.id === selectedId), state: (shown.node_states || {})[selectedId], runStatus: shown.status }),
        h(Timeline, {
          events,
          groupsOn,
          untilId,
          onToggle: id => setGroupsOn(prev => ({ ...prev, [id]: !prev[id] }))
        })))
  }

  return h('div', { className: 'pl-detail' },
    h('div', { className: 'pl-toolbar' },
      h('button', { type: 'button', className: 'pl-btn', onClick: onBack }, '← 返回列表'),
      h('span', { className: 'pl-muted pl-mono' }, pipeline + ' / ' + runId)),
    content)
}

// ---------------------------------------------------------------------------
// 面板根
// ---------------------------------------------------------------------------

function PipelinePane() {
  const rootRef = useRef(null)
  const visible = useVisible(rootRef)
  const [view, setView] = useState(null)
  const [filter, setFilter] = useState({ pipeline: '', status: '' })
  return h('div', { className: 'pl-root', ref: rootRef },
    view
      ? h(RunDetail, { key: view.pipeline + '/' + view.runId, pipeline: view.pipeline, runId: view.runId, visible, onBack: () => setView(null) })
      : h(RunList, { filter, onFilter: setFilter, visible, onOpen: run => setView({ pipeline: run.pipeline, runId: run.run_id }) }))
}

// ---------------------------------------------------------------------------
// 样式：全部限定在 .pl-root 内；颜色只由宿主主题变量混出（同 OMH 的做法），不自带配色。
// ---------------------------------------------------------------------------

const MONO = "var(--font-mono,var(--dt-font-mono,ui-monospace,monospace))"

export const PANE_CSS = `
.pl-root{--pl-run:color-mix(in srgb,var(--ui-blue) 60%,var(--ui-text-primary));--pl-ok:color-mix(in srgb,var(--ui-green) 75%,var(--ui-text-primary));--pl-warn:color-mix(in srgb,var(--ui-yellow) 72%,var(--ui-text-primary));--pl-stall:color-mix(in srgb,var(--ui-orange) 70%,var(--ui-text-primary));--pl-bad:color-mix(in srgb,var(--ui-red) 80%,var(--ui-text-primary));--pl-mute:var(--ui-text-tertiary);--pl-line:var(--ui-stroke-tertiary,var(--ui-stroke-secondary));--pl-card:var(--ui-bg-card,transparent);display:flex;flex-direction:column;height:100%;min-width:0;overflow:auto;container-type:inline-size;font-family:var(--font-sans,var(--dt-font-sans,sans-serif));font-size:12px;line-height:1.45;color:var(--ui-text-primary)}
.pl-root *{box-sizing:border-box}
.pl-root [data-tone=run]{--tone:var(--pl-run)}
.pl-root [data-tone=ok]{--tone:var(--pl-ok)}
.pl-root [data-tone=warn]{--tone:var(--pl-warn)}
.pl-root [data-tone=stall]{--tone:var(--pl-stall)}
.pl-root [data-tone=bad]{--tone:var(--pl-bad)}
.pl-root [data-tone=mute]{--tone:var(--pl-mute)}
.pl-root .pl-mono{font-family:${MONO};font-variant-numeric:tabular-nums}
.pl-root .pl-muted{color:var(--ui-text-secondary)}
.pl-root .pl-list,.pl-root .pl-detail{display:flex;flex-direction:column;gap:10px;padding:12px;min-width:0}
.pl-root .pl-body{display:flex;flex-direction:column;gap:10px;min-width:0}
.pl-root .pl-body[data-busy=true]{opacity:.7}
.pl-root .pl-toolbar{display:flex;flex-wrap:wrap;align-items:center;gap:10px}
.pl-root .pl-field{display:flex;align-items:center;gap:6px;color:var(--ui-text-secondary)}
.pl-root select,.pl-root .pl-btn{height:26px;padding:0 8px;font:inherit;color:var(--ui-text-primary);background:var(--ui-bg-elevated,var(--background));border:1px solid var(--ui-stroke-secondary);border-radius:var(--radius-md,6px)}
.pl-root .pl-btn{cursor:pointer}
.pl-root .pl-btn:hover:not(:disabled){background:color-mix(in srgb,var(--ui-bg-elevated,var(--background)),var(--ui-text-primary) 8%)}
.pl-root .pl-btn:disabled{opacity:.45;cursor:default}
.pl-root button:focus-visible,.pl-root select:focus-visible,.pl-root input:focus-visible,.pl-root [role=button]:focus-visible{outline:2px solid var(--ui-accent,var(--pl-run));outline-offset:1px}
.pl-root .pl-scroll{overflow-x:auto;min-width:0}
.pl-root .pl-table{width:100%;border-collapse:collapse;white-space:nowrap}
.pl-root .pl-table th{padding:6px 10px;text-align:left;font-size:11px;font-weight:500;color:var(--ui-text-secondary);border-bottom:1px solid var(--pl-line)}
.pl-root .pl-table td{padding:7px 10px;border-bottom:1px solid var(--pl-line)}
.pl-root .pl-table .pl-num{text-align:right}
.pl-root .pl-row{cursor:pointer}
.pl-root .pl-row:hover{background:var(--ui-row-hover-background,color-mix(in srgb,var(--ui-text-primary) 6%,transparent))}
.pl-root .pl-link{padding:0;font-size:inherit;color:var(--pl-run);background:none;border:0;cursor:pointer}
.pl-root .pl-link:hover{text-decoration:underline}
.pl-root .pl-tag{display:inline-block;padding:1px 8px;border-radius:999px;font-size:11px;font-weight:500;white-space:nowrap;color:var(--tone,var(--pl-mute));background:color-mix(in srgb,var(--tone,var(--pl-mute)) 14%,transparent)}
.pl-root .pl-count{font-weight:600;color:var(--tone)}
.pl-root .pl-zero{color:var(--ui-text-quaternary,var(--ui-text-tertiary))}
.pl-root .pl-progress{display:inline-flex;align-items:center;gap:8px}
.pl-root .pl-bar{display:inline-block;width:56px;height:5px;border-radius:3px;background:color-mix(in srgb,var(--ui-text-primary) 12%,transparent);overflow:hidden}
.pl-root .pl-bar span{display:block;height:100%;background:var(--pl-run)}
.pl-root .pl-empty{padding:28px 12px;text-align:center;color:var(--ui-text-secondary);border:1px dashed var(--pl-line);border-radius:var(--radius-md,6px)}
.pl-root .pl-error{display:flex;flex-wrap:wrap;align-items:center;gap:10px;padding:10px 12px;color:var(--pl-bad);background:color-mix(in srgb,var(--pl-bad) 10%,transparent);border:1px solid color-mix(in srgb,var(--pl-bad) 40%,transparent);border-radius:var(--radius-md,6px)}
.pl-root .pl-error-reason{flex:1 1 240px;color:var(--ui-text-primary);word-break:break-word}
.pl-root .pl-banner,.pl-root .pl-note{padding:6px 10px;border-radius:var(--radius-md,6px);color:var(--ui-text-primary);background:color-mix(in srgb,var(--tone,var(--pl-warn)) 12%,transparent);border:1px solid color-mix(in srgb,var(--tone,var(--pl-warn)) 35%,transparent)}
.pl-root .pl-card{min-width:0;padding:10px 12px;background:var(--pl-card);border:1px solid var(--pl-line);border-radius:var(--radius-md,6px)}
.pl-root .pl-title{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-bottom:8px;font-size:13px;font-weight:600}
.pl-root .pl-facts{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px 14px}
.pl-root .pl-fact,.pl-root .pl-stat{display:flex;flex-direction:column;gap:1px;min-width:0}
.pl-root .pl-fact-k{font-size:11px;color:var(--ui-text-secondary)}
.pl-root .pl-fact-v,.pl-root .pl-stat-v{overflow-wrap:anywhere}
.pl-root .pl-stat[data-tone] .pl-stat-v{color:var(--tone);font-weight:600}
.pl-root .pl-replay-row{display:flex;flex-wrap:wrap;align-items:center;gap:10px}
.pl-root .pl-slider{flex:1 1 200px;min-width:120px;accent-color:var(--ui-accent,var(--pl-run))}
.pl-root .pl-replay-info{margin-top:6px}
.pl-root .pl-graph svg{display:block}
.pl-root .pl-edge path{fill:none;stroke:var(--pl-line);stroke-width:1.3}
.pl-root .pl-edge text{font-size:10.5px;fill:var(--ui-text-tertiary)}
.pl-root .pl-edge[data-visited=true] path{stroke:var(--pl-run);stroke-width:1.9}
.pl-root .pl-edge[data-visited=true] text{fill:var(--ui-text-primary)}
.pl-root .pl-arrow{fill:var(--pl-line)}
.pl-root .pl-arrow-hit{fill:var(--pl-run)}
.pl-root .pl-node{cursor:pointer;outline:none}
.pl-root .pl-node rect{fill:color-mix(in srgb,var(--tone) 12%,var(--ui-bg-card,var(--background)));stroke:var(--tone);stroke-width:1.4}
.pl-root .pl-node[data-pending=true] rect{stroke-dasharray:4 3;fill:var(--ui-bg-card,var(--background))}
.pl-root .pl-node[data-selected=true] rect{stroke-width:2.8}
.pl-root .pl-node:focus-visible rect{stroke:var(--ui-accent,var(--pl-run));stroke-width:3}
.pl-root .pl-node text{fill:var(--ui-text-primary)}
.pl-root .pl-node-title{font-size:12px;font-weight:600;font-family:${MONO}}
.pl-root .pl-node-sub{font-size:10.5px;fill:var(--ui-text-secondary)!important}
.pl-root .pl-visits circle{fill:var(--tone);stroke:var(--background);stroke-width:1.5}
.pl-root .pl-visits text{font-size:9.5px;font-weight:700;fill:var(--background)!important}
.pl-root .pl-split{display:grid;grid-template-columns:minmax(280px,360px) minmax(0,1fr);gap:10px;align-items:start}
@container (max-width:760px){.pl-root .pl-split{grid-template-columns:minmax(0,1fr)}}
.pl-root .pl-stats{display:grid;grid-template-columns:repeat(auto-fill,minmax(110px,1fr));gap:8px 12px;margin-bottom:8px}
.pl-root .pl-panel h4{margin:12px 0 4px;font-size:11px;font-weight:600;color:var(--ui-text-secondary)}
.pl-root .pl-list-plain{display:flex;flex-direction:column;gap:5px;margin:0;padding:0;list-style:none}
.pl-root .pl-instruction{margin-bottom:6px}
.pl-root .pl-chip{height:22px;padding:0 9px;font:inherit;font-size:11px;font-weight:400;color:var(--ui-text-secondary);background:none;border:1px solid var(--pl-line);border-radius:999px;cursor:pointer}
.pl-root .pl-chip[aria-pressed=true]{color:var(--ui-text-primary);background:color-mix(in srgb,var(--ui-text-primary) 10%,transparent);border-color:var(--ui-stroke-secondary)}
.pl-root .pl-events{display:flex;flex-direction:column;margin:0;padding:0;list-style:none;max-height:420px;overflow-y:auto}
.pl-root .pl-ev{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 10px;padding:4px 2px;border-bottom:1px solid var(--pl-line)}
.pl-root .pl-ev[data-future=true]{opacity:.35}
.pl-root .pl-ev[data-tone] .pl-ev-text{color:var(--tone)}
.pl-root .pl-ev-time{color:var(--ui-text-secondary);font-size:11px}
.pl-root .pl-ev-kind{padding:0 6px;font-size:11px;border-radius:4px;color:var(--ui-text-secondary);background:color-mix(in srgb,var(--ui-text-primary) 8%,transparent)}
.pl-root .pl-ev-kind[data-group=control]{color:var(--pl-run)}
.pl-root .pl-ev-kind[data-group=report]{color:var(--pl-ok)}
.pl-root .pl-ev-node{font-size:11px;color:var(--ui-text-secondary)}
.pl-root .pl-ev-text{flex:1 1 200px;min-width:0;overflow-wrap:anywhere}
`

function injectStyle() {
  const existing = document.getElementById(STYLE_ID)
  if (existing) existing.remove()
  const style = document.createElement('style')
  style.id = STYLE_ID
  style.textContent = PANE_CSS
  document.head.append(style)
  return () => style.remove()
}

export default {
  id: PLUGIN_ID,
  name: 'Pipeline',
  description: 'Pipeline 运行看板：列表、流程图、节点面板、事件时间线与回放，数据来自同包 pipeline 后端。',
  defaultEnabled: false,
  register(ctx) {
    rest = ctx.rest
    const removeStyle = injectStyle()
    ctx.onDispose(() => {
      removeStyle()
      rest = null
    })
    ctx.register({
      id: 'board',
      area: PANES_AREA,
      title: 'Pipeline',
      data: { placement: 'main' },
      render: () => h(PipelinePane, null)
    })
  }
}
