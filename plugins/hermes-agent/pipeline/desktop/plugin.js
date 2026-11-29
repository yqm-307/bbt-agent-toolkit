/* Pipeline 运行看板：统一插件包的 desktop 半（官方 WebApp / Desktop，无构建、无 JSX）。
 *
 * 只读展示 pipeline 运行：列表页 + 详情页（概览、回放、流程图、节点、事件时间线）。
 * 数据全部来自同包后端 dashboard/plugin_api.py，经 ctx.rest 请求
 * /api/plugins/pipeline/ 下的只读路由（ctx.rest 返回已解析的数据，不是 Response）：
 *   GET /runs?pipeline=                       列表（summary；状态筛选在前端做，好算各状态计数）
 *   GET /pipelines                            流程名与运行数（筛选项）
 *   GET /runs/{pipeline}/{run_id}[?until=ID]  详情（until 为回放）
 *   GET /runs/{pipeline}/{run_id}/events?after=ID&limit=N  原始事件（增量）
 * 这里只做格式化与展示，不推导状态；不碰 Cookie / Authorization，不直连 loopback。
 *
 * 接法：与 OMH 的 desktop/plugin.js 相同，往 PANES_AREA 贡献一个右侧面板，状态栏右侧放一个按钮，
 * 点击用 host.revealPane 打开它。版式跟 OMH 面板一致：品牌标题、可折叠分区、细分隔线、卡片。
 * 面板宽度用容器查询处理：窄时单列卡片、流程图竖排；宽时表格式行、流程图放得下就横排。
 * 样式写进一个 style 元素，register 时追加、dispose 时移除，规则限定在 .pl-root / .pl-status 内，
 * 颜色只由宿主主题变量混出；图标是内联 SVG；动画在 prefers-reduced-motion 下关闭。
 *
 * 只 import SDK 与 react：磁盘门只解析 '@hermes/plugin-sdk'、'react'、'react/jsx-runtime'。
 */
import { host, PANES_AREA, STATUSBAR_AREAS } from '@hermes/plugin-sdk'
import { createElement as h, useEffect, useRef, useState } from 'react'

export const PLUGIN_ID = 'pipeline'
export const PANE_ID = 'board'
export const PANE_WIDTH = '480px'
export const STYLE_ID = 'pipeline-desktop-pane-style'
// 页面可见时详情与列表的刷新间隔。
export const POLL_MS = 3000
// 滑块停住这么久才发 until 请求。
export const REPLAY_DEBOUNCE_MS = 300
// 自动播放时每一步的间隔。
const PLAY_STEP_MS = 700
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
  return '/runs' + (filter.pipeline ? '?pipeline=' + enc(filter.pipeline) : '')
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
const STATUS_SHORT = { running: '运行中', blocked: '阻塞', stalled: '停滞', finished: '完成', exhausted: '耗尽' }
const STATUS_TONE = { running: 'run', blocked: 'warn', stalled: 'stall', finished: 'ok', exhausted: 'bad' }
const STATUS_ICON = { running: 'dot', blocked: 'pauseCircle', stalled: 'clock', finished: 'checkCircle', exhausted: 'xCircle' }
const STATUS_ORDER = ['running', 'blocked', 'stalled', 'finished', 'exhausted']
const ACTIVE = new Set(['running', 'blocked', 'stalled'])
const NODE_STATUS_TEXT = { pending: '未到达', current: '当前', done: '已完成' }
const TASK_TEXT = { running: '进行中', ok: '成功', failed: '失败', skipped: '跳过' }
const TASK_TONE = { running: 'run', ok: 'ok', failed: 'bad', skipped: 'mute' }
const TASK_ICON = { running: 'dot', ok: 'checkCircle', failed: 'xCircle', skipped: 'minusCircle' }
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

export function formatCount(value) {
  const number = typeof value === 'number' ? value : 0
  if (number < 1000) return String(number)
  if (number < 1e6) return (number / 1e3).toFixed(number < 1e4 ? 1 : 0).replace(/\.0$/, '') + 'k'
  return (number / 1e6).toFixed(1).replace(/\.0$/, '') + 'm'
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

function clamp(value, low, high) {
  return Math.max(low, Math.min(high, value))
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
// 流程图布局。按到起点的距离分层（终点和到不了的节点放最后一层）；同层节点并排。
// 边分五类：相邻层 next 直连；跨层 skip 走「前侧」通道；回退 back 走「后侧」通道；
// 同层 side 与自环 self 在节点旁绕一小段。通道按目标节点共用，多条边汇成一条总线，
// 不再交叉穿过中间节点。放得下就横排（层沿 x），否则竖排（层沿 y，适配窄面板）。
// ---------------------------------------------------------------------------

const GRAPH = {
  pad: 14,
  laneBase: 16,
  laneStep: 8,
  loop: 22,
  corner: 6,
  across: { h: 46, gap: 52, cross: 24, minW: 112, maxW: 160 },
  down: { h: 42, gap: 34, cross: 12, minW: 92, maxW: 210 }
}
const ACROSS_MAX_GAP = 120
const LANE_LABEL_CHARS = 18

function rankGraph(nodes, initial) {
  const byId = new Map(nodes.map(node => [node.id, node]))
  const start = byId.has(initial) ? initial : nodes.length ? nodes[0].id : null
  const rank = new Map()
  if (start !== null) {
    rank.set(start, 0)
    const queue = [start]
    while (queue.length) {
      const id = queue.shift()
      Object.values(byId.get(id).events || {}).forEach(target => {
        if (byId.has(target) && !rank.has(target)) {
          rank.set(target, rank.get(id) + 1)
          queue.push(target)
        }
      })
    }
  }
  let last = 0
  nodes.forEach(node => {
    if (!node.final && rank.has(node.id)) last = Math.max(last, rank.get(node.id))
  })
  nodes.forEach(node => {
    if (node.final || !rank.has(node.id)) rank.set(node.id, last + 1)
  })
  const sparse = []
  nodes.forEach(node => {
    const r = rank.get(node.id)
    if (!sparse[r]) sparse[r] = []
    sparse[r].push(node.id)
  })
  const ranks = sparse.filter(Boolean)
  ranks.forEach((ids, r) => ids.forEach(id => rank.set(id, r)))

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
  const lanes = { skip: new Map(), back: new Map() }
  const edges = Array.from(grouped.values()).map(edge => {
    const span = rank.get(edge.to) - rank.get(edge.from)
    const kind = edge.from === edge.to ? 'self' : span === 1 ? 'next' : span > 1 ? 'skip' : span < 0 ? 'back' : 'side'
    if ((kind === 'skip' || kind === 'back') && !lanes[kind].has(edge.to)) lanes[kind].set(edge.to, lanes[kind].size)
    return { ...edge, kind }
  })
  // 同层里跨层边的目标靠「前侧」通道、回退边的目标靠「后侧」通道，边从侧面直接进入，
  // 不横穿同层的其他节点；同一侧有多个目标时，后面的从节点顶上进入（见 layoutDown）。
  const side = id => (lanes.skip.has(id) ? 0 : lanes.back.has(id) ? 2 : 1)
  ranks.forEach(ids => ids.sort((a, b) => side(a) - side(b)))
  return { ranks, edges, lanes }
}

// 竖直通道：从 (sx,sy) 横走到 x=lane，竖走到 ty，再横走进 (tx,ty)，拐角取圆角。
function laneDown(sx, sy, tx, ty, lane, r) {
  const out = Math.sign(lane - sx) || 1
  const dir = Math.sign(ty - sy) || 1
  const back = Math.sign(tx - lane) || 1
  const rr = Math.min(r, Math.abs(ty - sy) / 2)
  return `M ${sx} ${sy} H ${lane - out * rr} Q ${lane} ${sy} ${lane} ${sy + dir * rr} V ${ty - dir * rr} Q ${lane} ${ty} ${lane + back * rr} ${ty} H ${tx}`
}

// 竖直通道走到目标上方的空隙 y=gy，再横走到 tx，从顶上竖直进入 (tx,ty)。
function laneDownTop(sx, sy, lane, gy, tx, ty, r) {
  const out = Math.sign(lane - sx) || 1
  const dir = Math.sign(gy - sy) || 1
  const back = Math.sign(tx - lane) || 1
  return `M ${sx} ${sy} H ${lane - out * r} Q ${lane} ${sy} ${lane} ${sy + dir * r} V ${gy - dir * r} Q ${lane} ${gy} ${lane + back * r} ${gy} H ${tx - back * r} Q ${tx} ${gy} ${tx} ${gy + r} V ${ty}`
}

// 水平通道：从 (sx,sy) 竖走到 y=lane，横走到 tx，再竖走进 (tx,ty)。
function laneAcross(sx, sy, tx, ty, lane, r) {
  const out = Math.sign(lane - sy) || 1
  const dir = Math.sign(tx - sx) || 1
  const back = Math.sign(ty - lane) || 1
  const rr = Math.min(r, Math.abs(tx - sx) / 2)
  return `M ${sx} ${sy} V ${lane - out * rr} Q ${sx} ${lane} ${sx + dir * rr} ${lane} H ${tx - dir * rr} Q ${tx} ${lane} ${tx} ${lane + back * rr} V ${ty}`
}

function layoutAcross(graph, width) {
  const C = GRAPH.across
  const ranks = graph.ranks.length
  const per = Math.max(1, ...graph.ranks.map(ids => ids.length))
  const hasSelf = graph.edges.some(edge => edge.kind === 'self')
  const hasSide = graph.edges.some(edge => edge.kind === 'side')
  const before = graph.lanes.skip.size
  const after = graph.lanes.back.size
  const sideRoom = hasSide ? 64 : 0
  // 列间距按最长的相邻层边标签放宽（10px 字约 6px 一个字符，留出「 ×N」），放不下时 layoutGraph 退回竖排。
  const longest = Math.max(0, ...graph.edges.filter(edge => edge.kind === 'next').map(edge => edge.events.join(' / ').length + 3))
  const gap = clamp(longest * 6 + 14, C.gap, ACROSS_MAX_GAP)
  const nodeW = clamp(Math.floor(((width || Infinity) - GRAPH.pad * 2 - sideRoom - (ranks - 1) * gap) / ranks), C.minW, C.maxW)
  const selfRoom = hasSelf ? 30 : 0
  const top = GRAPH.pad + selfRoom + (before ? GRAPH.laneBase + (before - 1) * GRAPH.laneStep + 12 : 0)
  const colH = per * C.h + (per - 1) * C.cross
  const positions = new Map()
  graph.ranks.forEach((ids, r) => {
    const span = ids.length * C.h + (ids.length - 1) * C.cross
    ids.forEach((id, i) => positions.set(id, { x: GRAPH.pad + r * (nodeW + gap), y: top + (colH - span) / 2 + i * (C.h + C.cross) }))
  })
  const minY = top
  const maxY = top + colH
  const edges = graph.edges.map(edge => {
    const a = positions.get(edge.from)
    const b = positions.get(edge.to)
    // 顶边：左半给自环，中点进跨层边，右侧出跨层边；底边：中点进回退边，左侧出回退边。
    if (edge.kind === 'self') {
      const x1 = a.x + 16
      const x2 = a.x + nodeW / 2 - 8
      const y = a.y
      return { ...edge, d: `M ${x1} ${y} C ${x1} ${y - 26}, ${x2} ${y - 26}, ${x2} ${y}`, label: { x: (x1 + x2) / 2, y: y - 23, anchor: 'middle' } }
    }
    if (edge.kind === 'next') {
      const sx = a.x + nodeW
      const sy = a.y + C.h / 2
      const tx = b.x
      const ty = b.y + C.h / 2
      const mx = (sx + tx) / 2
      return { ...edge, d: `M ${sx} ${sy} C ${mx} ${sy}, ${mx} ${ty}, ${tx} ${ty}`, label: { x: mx, y: (sy + ty) / 2 - 6, anchor: 'middle' } }
    }
    if (edge.kind === 'skip') {
      const lane = minY - selfRoom - GRAPH.laneBase - graph.lanes.skip.get(edge.to) * GRAPH.laneStep
      const sx = a.x + nodeW * 0.75
      return { ...edge, d: laneAcross(sx, a.y, b.x + nodeW / 2, b.y, lane, GRAPH.corner), label: { x: sx + 6, y: lane - 4, anchor: 'start' } }
    }
    if (edge.kind === 'back') {
      const lane = maxY + GRAPH.laneBase + graph.lanes.back.get(edge.to) * GRAPH.laneStep
      const sx = a.x + nodeW * 0.25
      return { ...edge, d: laneAcross(sx, a.y + C.h, b.x + nodeW / 2, b.y + C.h, lane, GRAPH.corner), label: { x: sx - 6, y: lane + 12, anchor: 'end' } }
    }
    const sx = a.x + nodeW
    const sy = a.y + C.h / 2
    const ty = b.y + C.h / 2
    return { ...edge, d: `M ${sx} ${sy} C ${sx + 36} ${sy}, ${sx + 36} ${ty}, ${sx} ${ty}`, label: { x: sx + 40, y: (sy + ty) / 2 + 4, anchor: 'start' } }
  })
  return {
    orient: 'across',
    nodeW,
    nodeH: C.h,
    labelChars: Math.max(6, Math.floor((gap - 14) / 6) - 3),
    positions,
    edges,
    width: GRAPH.pad * 2 + ranks * nodeW + (ranks - 1) * gap + sideRoom,
    height: maxY + (after ? GRAPH.laneBase + (after - 1) * GRAPH.laneStep + 18 : 0) + GRAPH.pad
  }
}

function layoutDown(graph, width) {
  const C = GRAPH.down
  const per = Math.max(1, ...graph.ranks.map(ids => ids.length))
  const loops = graph.edges.some(edge => edge.kind === 'self')
  const hasSide = graph.edges.some(edge => edge.kind === 'side')
  const before = graph.lanes.skip.size
  const after = graph.lanes.back.size
  const afterBase = loops ? GRAPH.loop + 8 : GRAPH.laneBase
  const left = GRAPH.pad + (before ? GRAPH.laneBase + (before - 1) * GRAPH.laneStep : 0)
  const right = GRAPH.pad + (after ? afterBase + (after - 1) * GRAPH.laneStep : loops ? GRAPH.loop : 0)
  // 每层各自分宽：单节点的层占满整行，名字少被截断；并排的层平分。
  const avail = width - left - right
  const widthFor = n => clamp(Math.floor((avail - (n - 1) * C.cross) / n), C.minW, C.maxW)
  const rowW = Math.max(...graph.ranks.map(ids => ids.length * widthFor(ids.length) + (ids.length - 1) * C.cross))
  const top = GRAPH.pad
  const positions = new Map()
  graph.ranks.forEach((ids, r) => {
    const w = widthFor(ids.length)
    const span = ids.length * w + (ids.length - 1) * C.cross
    const x0 = left + (rowW - span) / 2
    ids.forEach((id, i) => positions.set(id, { x: x0 + i * (w + C.cross), y: top + r * (C.h + C.gap), w, first: i === 0, last: i === ids.length - 1 }))
  })
  const minX = left
  const maxX = left + rowW
  // 右边：上段给自环，中段进回退边，下段出回退边；左边：中段进跨层边，下段出跨层边。
  // 目标不在本层靠通道的一端时，从它上方的空隙绕到顶边进入，不横穿同层节点。
  const edges = graph.edges.map(edge => {
    const a = positions.get(edge.from)
    const b = positions.get(edge.to)
    if (edge.kind === 'self') {
      const x = a.x + a.w
      const y1 = a.y + C.h * 0.1
      const y2 = a.y + C.h * 0.36
      return { ...edge, d: `M ${x} ${y1} C ${x + GRAPH.loop} ${y1 - 4}, ${x + GRAPH.loop} ${y2 + 4}, ${x} ${y2}` }
    }
    if (edge.kind === 'next') {
      const sx = a.x + a.w / 2
      const sy = a.y + C.h
      const tx = b.x + b.w / 2
      const ty = b.y
      const my = (sy + ty) / 2
      const mx = (sx + tx) / 2
      const toLeft = tx < sx - 1
      return { ...edge, d: `M ${sx} ${sy} C ${sx} ${my}, ${tx} ${my}, ${tx} ${ty}`, label: { x: toLeft ? mx - 7 : mx + 7, y: my + 3.5, anchor: toLeft ? 'end' : 'start' } }
    }
    if (edge.kind === 'skip') {
      const lane = minX - GRAPH.laneBase - graph.lanes.skip.get(edge.to) * GRAPH.laneStep
      const sy = a.y + C.h * 0.72
      const d = b.first
        ? laneDown(a.x, sy, b.x, b.y + C.h / 2, lane, GRAPH.corner)
        : laneDownTop(a.x, sy, lane, b.y - C.gap / 2, b.x + b.w / 2, b.y, GRAPH.corner)
      return { ...edge, d }
    }
    if (edge.kind === 'back') {
      const lane = maxX + afterBase + graph.lanes.back.get(edge.to) * GRAPH.laneStep
      const sy = a.y + C.h * 0.82
      const d = b.last
        ? laneDown(a.x + a.w, sy, b.x + b.w, b.y + C.h * 0.58, lane, GRAPH.corner)
        : laneDownTop(a.x + a.w, sy, lane, b.y - C.gap / 2, b.x + b.w / 2, b.y, GRAPH.corner)
      return { ...edge, d }
    }
    const sx = a.x + a.w / 2
    const tx = b.x + b.w / 2
    const y = a.y + C.h
    return { ...edge, d: `M ${sx} ${y} C ${sx} ${y + 18}, ${tx} ${y + 18}, ${tx} ${y}` }
  })
  return {
    orient: 'down',
    nodeW: widthFor(per),
    nodeH: C.h,
    labelChars: 16,
    positions,
    edges,
    width: left + rowW + right,
    height: top + graph.ranks.length * (C.h + C.gap) - C.gap + GRAPH.pad + (hasSide ? 18 : 0)
  }
}

// width 为可用宽度（像素）；横排放得下（节点不窄于下限）就横排，否则竖排。
export function layoutGraph(nodes, initial, width) {
  const graph = rankGraph(nodes, initial)
  const across = layoutAcross(graph, width)
  if (!width || across.width <= width) return across
  return layoutDown(graph, width)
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

function nodeIcon(nodeStatus, runStatus) {
  if (nodeStatus === 'done') return 'checkCircle'
  if (nodeStatus !== 'current') return 'ring'
  return STATUS_ICON[runStatus] || 'dot'
}

// ---------------------------------------------------------------------------
// 图标：16×16 网格上的简单几何，描边走 currentColor。
// ---------------------------------------------------------------------------

function ring(cx, cy, r) {
  return `M ${cx - r} ${cy} a ${r} ${r} 0 1 0 ${2 * r} 0 a ${r} ${r} 0 1 0 ${-2 * r} 0`
}

const solid = d => ({ d })

const ICONS = {
  logo: [ring(4, 4, 1.9), ring(12, 4, 1.9), ring(8, 12, 1.9), 'M5.9 4h4.2', 'M4.9 5.7l2.2 4.6', 'M11.1 5.7l-2.2 4.6'],
  refresh: ['M13.25 8A5.25 5.25 0 1 1 11.7 4.3', 'M12.2 1.9v2.9H9.3'],
  back: ['M9.75 3.5 5.25 8l4.5 4.5'],
  chevron: ['M6.25 3.5 10.75 8l-4.5 4.5'],
  caret: [solid('M6 4.25v7.5L11 8z')],
  caretDown: ['M4.5 6.25 8 9.75l3.5-3.5'],
  play: [solid('M5.25 3.6v8.8a.5.5 0 0 0 .77.42l6.6-4.4a.5.5 0 0 0 0-.84L6.02 3.18a.5.5 0 0 0-.77.42z')],
  pause: ['M5.5 3.75v8.5', 'M10.5 3.75v8.5'],
  stepBack: ['M4 3.75v8.5', solid('M12.25 4.1v7.8a.4.4 0 0 1-.63.33L6.2 8.33a.4.4 0 0 1 0-.66l5.42-3.9a.4.4 0 0 1 .63.33z')],
  stepFwd: ['M12 3.75v8.5', solid('M3.75 4.1v7.8a.4.4 0 0 0 .63.33L9.8 8.33a.4.4 0 0 0 0-.66L4.38 3.77a.4.4 0 0 0-.63.33z')],
  live: [solid(ring(8, 8, 1.75)), 'M4.9 4.9a4.4 4.4 0 0 0 0 6.2', 'M11.1 4.9a4.4 4.4 0 0 1 0 6.2'],
  check: ['M3.5 8.4l3 3 6-6.8'],
  dot: [solid(ring(8, 8, 3.25))],
  ring: [ring(8, 8, 5.25)],
  pauseCircle: [ring(8, 8, 6.25), 'M6.4 5.6v4.8', 'M9.6 5.6v4.8'],
  clock: [ring(8, 8, 6.25), 'M8 4.75V8l2.25 1.5'],
  checkCircle: [ring(8, 8, 6.25), 'M5.3 8.2l1.8 1.8 3.6-4'],
  xCircle: [ring(8, 8, 6.25), 'M5.9 5.9l4.2 4.2', 'M10.1 5.9l-4.2 4.2'],
  minusCircle: [ring(8, 8, 6.25), 'M5.25 8h5.5'],
  alert: ['M7.13 2.5a1 1 0 0 1 1.74 0l5.4 9.5a1 1 0 0 1-.87 1.5H2.6a1 1 0 0 1-.87-1.5z', 'M8 6.25v3', 'M8 11.4v.1'],
  bot: ['M4 6.25h8a1 1 0 0 1 1 1v4.5a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1v-4.5a1 1 0 0 1 1-1z', 'M8 3.6v2.65', 'M6.1 9.25v.6', 'M9.9 9.25v.6'],
  tool: ['M10.6 2.6a3.1 3.1 0 0 0-3.5 4.2L2.9 11a1.5 1.5 0 0 0 2.1 2.1l4.2-4.2a3.1 3.1 0 0 0 4.2-3.5l-1.9 1.9-1.9-.4-.4-1.9z'],
  list: ['M3 4.5h.01', 'M6 4.5h7', 'M3 8h.01', 'M6 8h7', 'M3 11.5h.01', 'M6 11.5h7'],
  spark: ['M8 2.25l1.35 3.6 3.65 1.4-3.65 1.4L8 12.25l-1.35-3.6L3 7.25l3.65-1.4z'],
  token: [ring(6.5, 6.5, 4), 'M10.4 5.6a4 4 0 1 1-4.8 4.8'],
  timer: ['M6.25 1.75h3.5', ring(8, 9, 5), 'M8 9V6.5'],
  flag: ['M4 13.75V2.5', 'M4 3h7.25l-1.5 2.5 1.5 2.5H4'],
  file: ['M4 1.75h5l3 3v9.5H4z', 'M9 1.75v3h3'],
  hash: ['M6.25 2.5 5.25 13.5', 'M10.75 2.5l-1 11', 'M2.75 6h10.5', 'M2.25 10h10.5'],
  arrowRight: ['M3 8h9.5', 'M9 4.5 12.5 8 9 11.5'],
  loop: ['M3.25 7.5A4.75 4.75 0 0 1 12 5.25', 'M12.5 2.75v2.75H9.75', 'M12.75 8.5A4.75 4.75 0 0 1 4 10.75', 'M3.5 13.25V10.5h2.75'],
  filter: ['M2.5 3.25h11L9.25 8.6v3.9l-2.5 1.25V8.6z'],
  node: ['M3 4.5A1.5 1.5 0 0 1 4.5 3h7A1.5 1.5 0 0 1 13 4.5v7a1.5 1.5 0 0 1-1.5 1.5h-7A1.5 1.5 0 0 1 3 11.5z'],
  history: ['M2.75 8a5.25 5.25 0 1 0 1.6-3.8', 'M2.5 2.5v2.75h2.75', 'M8 5v3l2 1.25'],
  activity: ['M1.75 8h2.5l1.75-4.5 3.5 9 1.75-4.5h2.5']
}

function Icon({ name, size = 14, className, x, y }) {
  const parts = ICONS[name] || ICONS.dot
  return h('svg', {
    className: 'pl-icon' + (className ? ' ' + className : ''),
    width: size,
    height: size,
    x,
    y,
    viewBox: '0 0 16 16',
    'aria-hidden': 'true',
    focusable: 'false'
  }, parts.map((part, index) => typeof part === 'string'
    ? h('path', { key: index, d: part, fill: 'none', stroke: 'currentColor' })
    : h('path', { key: index, d: part.d, fill: 'currentColor', stroke: 'none' })))
}

// ---------------------------------------------------------------------------
// 状态栏用的运行摘要：列表页每次取到全部运行时更新，状态栏订阅它。
// ---------------------------------------------------------------------------

function summarize(runs) {
  const counts = {}
  runs.forEach(run => {
    counts[run.status] = (counts[run.status] || 0) + 1
  })
  return { counts, running: counts.running || 0, attention: (counts.blocked || 0) + (counts.stalled || 0), total: runs.length }
}

let latestSummary = null
const summaryListeners = new Set()

function publishSummary(runs) {
  latestSummary = summarize(runs)
  summaryListeners.forEach(listen => listen(latestSummary))
}

function useSummary() {
  const [value, setValue] = useState(latestSummary)
  useEffect(() => {
    summaryListeners.add(setValue)
    return () => summaryListeners.delete(setValue)
  }, [])
  return value
}

// 分区折叠状态跨列表/详情切换保留（只在内存里）。
const folds = new Map()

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

function useWidth(ref) {
  const [width, setWidth] = useState(0)
  useEffect(() => {
    const element = ref.current
    if (!element) return undefined
    const measure = () => setWidth(Math.floor(element.clientWidth))
    measure()
    if (typeof ResizeObserver !== 'function') return undefined
    const observer = new ResizeObserver(measure)
    observer.observe(element)
    return () => observer.disconnect()
  }, [ref])
  return width
}

// 手动刷新时让图标至少转一圈，给出「点到了」的反馈。
function useSpin() {
  const alive = useAlive()
  const [spinning, setSpinning] = useState(false)
  async function spin(task) {
    setSpinning(true)
    const started = Date.now()
    try {
      await task()
    } finally {
      setTimeout(() => {
        if (alive.current) setSpinning(false)
      }, Math.max(0, 600 - (Date.now() - started)))
    }
  }
  return [spinning, spin]
}

// ---------------------------------------------------------------------------
// 小件
// ---------------------------------------------------------------------------

function IconButton({ icon, label, onClick, disabled, spinning, primary, className }) {
  return h('button', {
    type: 'button',
    className: 'pl-ibtn' + (className ? ' ' + className : ''),
    title: label,
    'aria-label': label,
    disabled,
    'data-spinning': spinning || undefined,
    'data-primary': primary || undefined,
    onClick
  }, h(Icon, { name: icon, size: 13 }))
}

function Pill({ tone, icon, live, title, children }) {
  return h('span', { className: 'pl-pill', 'data-tone': tone || 'mute', title },
    live ? h('span', { className: 'pl-pulse-dot' }) : icon ? h(Icon, { name: icon, size: 11 }) : null,
    h('span', { className: 'pl-pill-text' }, children))
}

function StatusGlyph({ status, tone, icon, live }) {
  return h('span', { className: 'pl-glyph', 'data-tone': tone || STATUS_TONE[status] || 'mute', 'data-live': live === undefined ? status === 'running' : live },
    h(Icon, { name: icon || STATUS_ICON[status] || 'dot', size: 14 }))
}

function Meter({ percent, tone, size }) {
  return h('span', { className: 'pl-meter', 'data-tone': tone || 'run', 'data-size': size, role: 'presentation' },
    h('i', { style: { width: clamp(percent || 0, 0, 100) + '%' } }))
}

function Tag({ tone, children }) {
  return h('span', { className: 'pl-tag', 'data-tone': tone || 'mute' }, children)
}

function Note({ tone, icon, children }) {
  return h('div', { className: 'pl-note', 'data-tone': tone || 'warn' }, h(Icon, { name: icon || 'alert', size: 13 }), h('span', null, children))
}

function ErrorBox({ error, onRetry }) {
  return h('div', { className: 'pl-error', role: 'alert' },
    h(Icon, { name: 'alert', size: 15 }),
    h('strong', { className: 'pl-error-title' }, errorTitle(error)),
    error.reason ? h('span', { className: 'pl-error-reason' }, error.reason) : null,
    onRetry ? h('button', { type: 'button', className: 'pl-btn', onClick: onRetry }, h(Icon, { name: 'refresh', size: 12 }), '重试') : null)
}

function Banner({ error }) {
  return h('div', { className: 'pl-banner', role: 'status' },
    h(Icon, { name: 'alert', size: 12 }),
    h('span', null, '刷新失败（' + (error.status ? error.status + '：' : '') + error.reason + '），显示的是上一次取到的数据'))
}

function Empty({ icon, children }) {
  return h('div', { className: 'pl-empty' }, h(Icon, { name: icon || 'logo', size: 18 }), h('span', null, children))
}

function Skeleton({ rows }) {
  return h('div', { className: 'pl-skel', role: 'status', 'aria-label': '加载中' },
    Array.from({ length: rows }, (_, index) => h('i', { key: index, style: { '--i': index } })))
}

function Section({ id, label, title, aside, defaultOpen = true, children }) {
  const [open, setOpen] = useState(folds.has(id) ? folds.get(id) : defaultOpen)
  const toggle = () => {
    folds.set(id, !open)
    setOpen(!open)
  }
  return h('section', { className: 'pl-sec', 'data-open': open },
    h('div', { className: 'pl-sec-head' },
      h('button', { type: 'button', className: 'pl-sec-toggle', 'aria-expanded': open, onClick: toggle },
        h(Icon, { name: 'caret', size: 11, className: 'pl-caret' }),
        h('span', { className: 'pl-sec-label' }, label),
        title ? h('span', { className: 'pl-sec-title' }, title) : null),
      aside != null && aside !== '' ? h('span', { className: 'pl-sec-aside' }, aside) : null),
    h('div', { className: 'pl-sec-body', inert: !open },
      h('div', { className: 'pl-sec-inner' }, h('div', { className: 'pl-sec-pad' }, children))))
}

function PaneHead({ onBack, crumb, pill, onRefresh, spinning }) {
  return h('div', { className: 'pl-head' },
    onBack
      ? h(IconButton, { icon: 'back', label: '返回列表（Esc）', onClick: onBack, className: 'pl-back' })
      : h('span', { className: 'pl-logo', 'aria-hidden': 'true' }, h(Icon, { name: 'logo', size: 12 })),
    h('span', { className: 'pl-brand' }, 'Pipeline'),
    crumb ? h('span', { className: 'pl-crumb' },
      h('span', { className: 'pl-crumb-sep' }, '/'),
      h('span', { className: 'pl-crumb-text', title: crumb }, crumb)) : null,
    h('span', { className: 'pl-head-end' },
      pill,
      h(IconButton, { icon: 'refresh', label: '刷新', onClick: onRefresh, spinning })))
}

// ---------------------------------------------------------------------------
// 列表页
// ---------------------------------------------------------------------------

function SummaryPill({ summary }) {
  const parts = []
  if (summary.running) parts.push(summary.running + ' 运行中')
  if (summary.attention) parts.push(summary.attention + ' 需关注')
  if (parts.length === 0) return summary.total ? h(Pill, { tone: 'ok', icon: 'check' }, '全部结束') : null
  return h(Pill, { tone: summary.attention ? 'warn' : 'run', live: !summary.attention, icon: summary.attention ? 'alert' : null }, parts.join(' · '))
}

function Filters({ filter, onFilter, counts, total, names, pipelines }) {
  const options = [['', '全部', total]].concat(
    STATUS_ORDER.filter(status => counts[status] || filter.status === status).map(status => [status, STATUS_SHORT[status], counts[status] || 0]))
  return h('div', { className: 'pl-filters' },
    h('div', { className: 'pl-seg', role: 'radiogroup', 'aria-label': '按状态筛选' },
      options.map(([value, label, count]) => h('button', {
        key: value || 'all',
        type: 'button',
        role: 'radio',
        className: 'pl-seg-btn',
        'aria-checked': filter.status === value,
        'data-tone': value ? STATUS_TONE[value] : undefined,
        onClick: () => onFilter({ ...filter, status: value })
      }, value ? h('span', { className: 'pl-dot' }) : null, label, h('span', { className: 'pl-seg-n' }, count)))),
    names.length > 1 || filter.pipeline ? h('label', { className: 'pl-select', title: '按流程筛选' },
      h(Icon, { name: 'filter', size: 11 }),
      h('select', { value: filter.pipeline, 'aria-label': '按流程筛选', onChange: event => onFilter({ ...filter, pipeline: event.target.value }) },
        h('option', { value: '' }, '全部流程'),
        names.map(name => {
          const item = pipelines && pipelines.find(entry => entry.name === name)
          return h('option', { key: name, value: name }, item ? name + '（' + item.runs + '）' : name)
        })),
      h(Icon, { name: 'caretDown', size: 10, className: 'pl-select-caret' })) : null)
}

function Badges({ counts }) {
  const items = [
    ['tasks_failed', 'xCircle', 'bad', '失败任务', '任务失败'],
    ['subagents_running', 'bot', 'run', '在跑子代理', '子代理'],
    ['tool_errors', 'alert', 'bad', '工具报错', '工具报错']
  ].filter(([key]) => counts[key] > 0)
  return h('span', { className: 'pl-badges' }, items.map(([key, icon, tone, title, label]) =>
    h('span', { key, className: 'pl-badge', 'data-tone': tone, title: title + ' ' + counts[key] }, h(Icon, { name: icon, size: 10 }), label, h('b', null, counts[key]))))
}

function RunRow({ run, nowMs, onOpen, index }) {
  const progress = run.progress || { visited: 0, total: 0 }
  const percent = progress.total ? Math.round((100 * progress.visited) / progress.total) : 0
  const tone = STATUS_TONE[run.status] || 'mute'
  return h('button', {
    type: 'button',
    className: 'pl-run',
    'data-tone': tone,
    style: { '--i': Math.min(index, 12) },
    title: run.blocked_reason || undefined,
    onClick: () => onOpen(run)
  },
  h('span', { className: 'pl-run-glyph' }, h(StatusGlyph, { status: run.status })),
  h('span', { className: 'pl-run-main' },
    h('span', { className: 'pl-run-id' }, run.run_id),
    h('span', { className: 'pl-run-meta' },
      h('span', { className: 'pl-run-pipe' }, run.pipeline),
      h(Icon, { name: 'chevron', size: 9, className: 'pl-run-sep' }),
      h('span', { className: 'pl-run-node' }, run.current_node))),
  h('span', { className: 'pl-run-progress' },
    h(Meter, { percent, tone }),
    h('span', { className: 'pl-run-frac' }, progress.visited + '/' + progress.total)),
  h(Badges, { counts: run.counts || {} }),
  h('span', { className: 'pl-run-side' },
    h('span', { className: 'pl-run-status' }, STATUS_TEXT[run.status] || run.status),
    h('span', { className: 'pl-run-age', title: formatClock(run.last_activity_at) }, formatAge(run.last_activity_at, nowMs))),
  h(Icon, { name: 'chevron', size: 12, className: 'pl-run-go' }))
}

function RunGroup({ runs, nowMs, onOpen }) {
  return h('div', { className: 'pl-runs' }, runs.map((run, index) => h(RunRow, { key: run.run_key, run, nowMs, onOpen, index })))
}

function RunList({ filter, onFilter, visible, onOpen, dir }) {
  const alive = useAlive()
  const [state, setState] = useState({ runs: null, pipelines: null, error: null })
  const [spinning, spin] = useSpin()
  const filterRef = useRef(filter)
  filterRef.current = filter
  const pipelinesRef = useRef(null)
  const seq = useRef(0)

  async function refresh() {
    const mine = ++seq.current
    const stale = () => !alive.current || mine !== seq.current
    const wanted = filterRef.current.pipeline
    try {
      const data = await api(runsPath({ pipeline: wanted }))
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
      if (!wanted) publishSummary(data.runs)
      setState({ runs: data.runs, pipelines: pipelinesRef.current, error: null })
    } catch (error) {
      if (!stale()) setState(prev => ({ ...prev, error: describeError(error) }))
    }
  }

  usePolling(refresh, visible, filter.pipeline)

  const { runs, pipelines, error } = state
  const nowMs = Date.now()
  const all = runs || []
  const summary = summarize(all)
  const names = pipelines ? pipelines.map(item => item.name) : uniq(all.map(run => run.pipeline))
  if (filter.pipeline && names.indexOf(filter.pipeline) === -1) names.push(filter.pipeline)
  const shown = filter.status ? all.filter(run => run.status === filter.status) : all
  const active = shown.filter(run => ACTIVE.has(run.status))
  const ended = shown.filter(run => !ACTIVE.has(run.status))

  let body
  if (runs === null) {
    body = error ? h('div', { className: 'pl-pad' }, h(ErrorBox, { error, onRetry: refresh })) : h(Skeleton, { rows: 4 })
  } else if (all.length === 0) {
    body = h('div', { className: 'pl-pad' }, h(Empty, { icon: 'logo' }, filter.pipeline ? '这个流程还没有运行记录' : '还没有任何运行记录'))
  } else {
    body = [
      active.length || !filter.status ? h(Section, { key: 'active', id: 'list-active', label: 'Active', title: '进行中', aside: active.length },
        active.length ? h(RunGroup, { runs: active, nowMs, onOpen }) : h('div', { className: 'pl-fold' }, '没有进行中的运行')) : null,
      ended.length || !filter.status ? h(Section, { key: 'history', id: 'list-history', label: 'History', title: '已结束', aside: ended.length },
        ended.length ? h(RunGroup, { runs: ended, nowMs, onOpen }) : h('div', { className: 'pl-fold' }, '没有已结束的运行')) : null
    ]
  }

  return h('div', { className: 'pl-view', 'data-dir': dir },
    h(PaneHead, { pill: runs ? h(SummaryPill, { summary }) : null, onRefresh: () => spin(refresh), spinning }),
    h('div', { className: 'pl-scope' }, runs ? all.length + ' 个运行' + (names.length ? ' · ' + names.length + ' 个流程' : '') : '正在读取运行…'),
    runs ? h(Filters, { filter, onFilter, counts: summary.counts, total: all.length, names, pipelines }) : null,
    h('div', { className: 'pl-rule' }),
    h('div', { className: 'pl-body' }, runs !== null && error ? h(Banner, { error }) : null, body))
}

// ---------------------------------------------------------------------------
// 详情页
// ---------------------------------------------------------------------------

function LegendItem({ icon, label, value, tone, title }) {
  return h('div', { className: 'pl-li', 'data-tone': tone || undefined, title },
    h(Icon, { name: icon, size: 13 }),
    h('span', { className: 'pl-li-k' }, label),
    h('span', { className: 'pl-li-v' }, value))
}

function Overview({ detail, replaying }) {
  const nowMs = Date.now()
  const progress = detail.progress || { visited: 0, total: 0 }
  const percent = progress.total ? Math.round((100 * progress.visited) / progress.total) : 0
  const counts = detail.counts || {}
  const tone = STATUS_TONE[detail.status] || 'mute'
  return h('div', { className: 'pl-hero', 'data-tone': tone },
    h('div', { className: 'pl-hero-top' },
      h('span', { className: 'pl-hero-k' }, '进度'),
      h('span', { className: 'pl-hero-node', title: '当前节点' }, h(Icon, { name: 'node', size: 12 }), h('span', { className: 'pl-mono' }, detail.current_node)),
      replaying ? h(Pill, { tone: 'replay', icon: 'history' }, '截至事件 #' + detail.as_of_event_id) : null),
    h('div', { className: 'pl-hero-figure' },
      h('span', { className: 'pl-hero-big pl-mono' }, progress.visited, h('span', { className: 'pl-hero-of' }, '/' + progress.total)),
      h('span', { className: 'pl-hero-unit' }, '个节点走过'),
      h('span', { className: 'pl-hero-pct pl-mono' }, percent + '%')),
    h(Meter, { percent, tone, size: 'big' }),
    detail.blocked_reason ? h(Note, { tone: 'warn', icon: 'pauseCircle' }, '阻塞原因：' + detail.blocked_reason) : null,
    h('div', { className: 'pl-legend' },
      h(LegendItem, { icon: 'flag', label: '步数', value: detail.revision + ' / ' + detail.max_steps }),
      h(LegendItem, { icon: 'timer', label: '已用时', value: formatDuration(detail.elapsed_s) }),
      h(LegendItem, { icon: 'activity', label: '最后活动', value: formatAge(detail.last_activity_at, nowMs), title: formatClock(detail.last_activity_at) }),
      h(LegendItem, { icon: 'list', label: '任务', value: (counts.tasks_open || 0) + ' 进行 · ' + (counts.tasks_failed || 0) + ' 失败', tone: counts.tasks_failed ? 'bad' : undefined }),
      h(LegendItem, { icon: 'bot', label: '子代理在跑', value: counts.subagents_running || 0, tone: counts.subagents_running ? 'run' : undefined }),
      h(LegendItem, { icon: 'alert', label: '工具报错', value: counts.tool_errors || 0, tone: counts.tool_errors ? 'bad' : undefined })),
    h('div', { className: 'pl-hero-foot' },
      h('span', { title: '创建时间' }, h(Icon, { name: 'clock', size: 11 }), formatClock(detail.created_at)),
      detail.scope ? h('span', { className: 'pl-hero-scope', title: describeScope(detail.scope) }, h(Icon, { name: 'file', size: 11 }), h('span', null, clip(describeScope(detail.scope), 80))) : null,
      detail.definition_sha256 ? h('span', { title: '流程定义 ' + detail.definition_sha256 }, h(Icon, { name: 'hash', size: 11 }), h('span', { className: 'pl-mono' }, detail.definition_sha256.slice(0, 12))) : null))
}

function ReplayBar({ events, pos, replaying, busy, error, playing, onScrub, onLive, onPlay }) {
  const total = events.length
  const current = events[pos]
  const info = current ? describeEvent(current) : null
  const ratio = total > 1 ? pos / (total - 1) : 1
  return h('div', { className: 'pl-replay', 'data-live': !replaying, 'data-busy': busy || undefined },
    h('div', { className: 'pl-transport' },
      h('div', { className: 'pl-transport-keys' },
        h(IconButton, { icon: 'stepBack', label: '上一条事件', disabled: total < 2 || pos <= 0, onClick: () => onScrub(pos - 1) }),
        h(IconButton, { icon: playing ? 'pause' : 'play', label: playing ? '暂停' : replaying ? '继续播放' : '从头播放', disabled: total < 2, primary: true, onClick: onPlay }),
        h(IconButton, { icon: 'stepFwd', label: '下一条事件', disabled: total < 2 || pos >= total - 1, onClick: () => onScrub(pos + 1) })),
      h('div', { className: 'pl-track', style: { '--p': ratio } },
        h('input', {
          type: 'range',
          className: 'pl-slider',
          min: 0,
          max: Math.max(0, total - 1),
          step: 1,
          value: pos,
          disabled: total < 2,
          'aria-label': '回放位置（按事件）',
          onChange: event => onScrub(Number(event.target.value))
        })),
      replaying
        ? h('button', { type: 'button', className: 'pl-live-btn', onClick: onLive }, h(Icon, { name: 'live', size: 12 }), '回到实时')
        : h('span', { className: 'pl-live', title: '跟随最新事件' }, h('span', { className: 'pl-pulse-dot' }), '实时')),
    current ? h('div', { className: 'pl-replay-info' },
      h('span', { className: 'pl-replay-pos pl-mono' }, (pos + 1) + '/' + total),
      h('span', { className: 'pl-ev-kind', 'data-group': info.group }, info.label),
      h('span', { className: 'pl-mono pl-faint' }, formatClock(current.ts)),
      info.text ? h('span', { className: 'pl-replay-text', title: info.text }, info.text) : null) : null,
    error ? h(Note, { tone: 'bad' }, '回放请求失败（' + (error.status ? error.status + '：' : '') + error.reason + '）') : null)
}

function FlowGraph({ detail, selected, onSelect }) {
  const boxRef = useRef(null)
  const width = useWidth(boxRef)
  const nodes = Array.isArray(detail.nodes) ? detail.nodes : []
  if (nodes.length === 0) return h(Empty, { icon: 'node' }, '定义里没有节点')
  const states = detail.node_states || {}
  const transitions = detail.transitions || []
  const traversed = new Map()
  transitions.forEach(step => {
    const key = step.from + '\u0000' + step.to
    traversed.set(key, (traversed.get(key) || 0) + 1)
  })
  const lastStep = transitions[transitions.length - 1]
  const lastKey = lastStep && ACTIVE.has(detail.status) ? lastStep.from + '\u0000' + lastStep.to : null
  const layout = width ? layoutGraph(nodes, detail.initial, width - 2) : null
  let svg = null
  if (layout) {
    const H = layout.nodeH
    const edgeLayer = layout.edges.map(edge => {
      const count = traversed.get(edge.key) || 0
      const events = edge.events.join(' / ')
      // 走通道的边（跨层、回退）标签沿着长长的通道放，给的字数比层间短边多。
      const chars = edge.kind === 'skip' || edge.kind === 'back' ? LANE_LABEL_CHARS : layout.labelChars
      return h('g', { key: edge.key, className: 'pl-edge', 'data-kind': edge.kind, 'data-visited': count > 0, 'data-last': edge.key === lastKey },
        h('title', null, edge.from + ' → ' + edge.to + '：' + events + (count ? '（走过 ' + count + ' 次）' : '')),
        h('path', { className: 'pl-edge-hit', d: edge.d }),
        h('path', { className: 'pl-edge-line', d: edge.d, markerEnd: count > 0 ? 'url(#pl-arrow-hit)' : 'url(#pl-arrow)' }),
        edge.label ? h('text', { x: edge.label.x, y: edge.label.y, textAnchor: edge.label.anchor }, clip(events, chars) + (count > 1 ? ' ×' + count : '')) : null)
    })
    const nodeLayer = nodes.map(node => {
      const pos = layout.positions.get(node.id)
      const W = pos.w || layout.nodeW
      const titleChars = Math.max(5, Math.floor((W - 38) / 7.2))
      const state = states[node.id] || {}
      const status = state.status === 'current' || state.status === 'done' ? state.status : 'pending'
      const tone = nodeTone(status, detail.status)
      const visits = Array.isArray(state.visits) ? state.visits.length : 0
      const caption = status === 'current'
        ? (detail.status === 'running' || detail.status === 'finished' ? NODE_STATUS_TEXT.current : STATUS_TEXT[detail.status])
        : NODE_STATUS_TEXT[status]
      const pick = () => onSelect(node.id)
      return h('g', {
        key: node.id,
        className: 'pl-node',
        'data-tone': tone,
        'data-state': status,
        'data-selected': selected === node.id,
        'data-live': status === 'current' && ACTIVE.has(detail.status),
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
      h('title', null, node.id + ' · ' + caption + (visits ? ' · 停留 ' + visits + ' 次' : '')),
      status === 'current' ? h('rect', { className: 'pl-node-halo', x: pos.x - 3, y: pos.y - 3, width: W + 6, height: H + 6, rx: 11 }) : null,
      h('rect', { className: 'pl-node-box', x: pos.x, y: pos.y, width: W, height: H, rx: 8 }),
      node.final ? h('rect', { className: 'pl-node-final', x: pos.x + 3, y: pos.y + 3, width: W - 6, height: H - 6, rx: 5.5 }) : null,
      h(Icon, { name: nodeIcon(status, detail.status), size: 14, x: pos.x + 9, y: pos.y + (H - 14) / 2, className: 'pl-node-icon' }),
      h('text', { x: pos.x + 29, y: pos.y + H / 2 - 2, className: 'pl-node-title' }, clip(node.id, titleChars)),
      h('text', { x: pos.x + 29, y: pos.y + H / 2 + 11, className: 'pl-node-sub' }, caption + (node.final ? ' · 终点' : '')),
      // 停留次数放在第二行（状态行）右端，不占名字那一行的宽度。
      visits > 1 ? h('g', { className: 'pl-visits' },
        h('rect', { x: pos.x + W - 29, y: pos.y + H / 2 + 1.5, width: 22, height: 13, rx: 6.5 }),
        h('text', { x: pos.x + W - 18, y: pos.y + H / 2 + 11.3, textAnchor: 'middle' }, '×' + visits)) : null)
    })
    svg = h('svg', { width: layout.width, height: layout.height, viewBox: '0 0 ' + layout.width + ' ' + layout.height, role: 'group', 'aria-label': '流程图，共 ' + nodes.length + ' 个节点', 'data-orient': layout.orient },
      h('defs', null,
        h('marker', { id: 'pl-arrow', markerWidth: 7, markerHeight: 7, refX: 6.5, refY: 3.5, orient: 'auto', markerUnits: 'userSpaceOnUse' }, h('path', { className: 'pl-arrow', d: 'M0.5,0.6 L6.8,3.5 L0.5,6.4 z' })),
        h('marker', { id: 'pl-arrow-hit', markerWidth: 7, markerHeight: 7, refX: 6.5, refY: 3.5, orient: 'auto', markerUnits: 'userSpaceOnUse' }, h('path', { className: 'pl-arrow pl-arrow-hit', d: 'M0.5,0.6 L6.8,3.5 L0.5,6.4 z' }))),
      h('g', null, edgeLayer),
      h('g', null, nodeLayer))
  }
  return h('div', { className: 'pl-graph-wrap' },
    h('div', { className: 'pl-graph', ref: boxRef }, svg),
    h('div', { className: 'pl-graph-legend' },
      h('span', null, h('i', { className: 'pl-lg', 'data-tone': 'run' }), '当前'),
      h('span', null, h('i', { className: 'pl-lg', 'data-tone': 'ok' }), '已完成'),
      h('span', null, h('i', { className: 'pl-lg', 'data-k': 'pending' }), '未到达'),
      h('span', null, h('i', { className: 'pl-lg-edge' }), '走过的边'),
      h('span', { className: 'pl-lg-hint' }, '点节点看详情')))
}

function Tile({ icon, label, value, tone }) {
  return h('div', { className: 'pl-tile', 'data-tone': tone || undefined },
    h('span', { className: 'pl-tile-k' }, h(Icon, { name: icon, size: 11 }), label),
    h('span', { className: 'pl-tile-v' }, value))
}

function SubHead({ icon, label, count }) {
  return h('div', { className: 'pl-sub' }, h(Icon, { name: icon, size: 11 }), label, count == null ? null : h('span', { className: 'pl-sub-n' }, count))
}

function Clamp({ text }) {
  const [open, setOpen] = useState(false)
  const long = text.length > 90
  return h('div', { className: 'pl-clamp', 'data-open': open || !long },
    h('p', { className: 'pl-clamp-text' }, text),
    long ? h('button', { type: 'button', className: 'pl-textbtn', onClick: () => setOpen(!open) }, open ? '收起' : '展开全文') : null)
}

function NodePanel({ node, state, runStatus, transitions }) {
  if (!node) return h(Empty, { icon: 'node' }, '点流程图里的节点查看详情')
  const status = state && (state.status === 'current' || state.status === 'done') ? state.status : 'pending'
  const tone = nodeTone(status, runStatus)
  const taken = {}
  ;(transitions || []).forEach(step => {
    if (step.from === node.id) taken[step.event || step.to] = (taken[step.event || step.to] || 0) + 1
  })
  const exits = Object.entries(node.events || {})
  const head = h('div', { className: 'pl-nodep-head' },
    h(StatusGlyph, { tone, icon: nodeIcon(status, runStatus), live: status === 'current' && ACTIVE.has(runStatus) }),
    h('span', { className: 'pl-nodep-id pl-mono' }, node.id),
    h(Tag, { tone }, NODE_STATUS_TEXT[status]),
    node.final ? h(Tag, { tone: 'mute' }, '终点') : null,
    state && state.last_activity_at ? h('span', { className: 'pl-nodep-when', title: '最近活动' }, formatClock(state.last_activity_at)) : null)
  const exitList = exits.length ? [
    h(SubHead, { key: 'exits-head', icon: 'arrowRight', label: '出口', count: exits.length }),
    h('div', { key: 'exits', className: 'pl-exits' }, exits.map(([event, target]) => {
      const count = taken[event] || 0
      return h('span', { key: event, className: 'pl-exit', 'data-taken': count > 0, title: count ? '走过 ' + count + ' 次' : '还没走过' },
        h('span', { className: 'pl-mono' }, event),
        h(Icon, { name: 'arrowRight', size: 10 }),
        h('span', { className: 'pl-mono pl-exit-to' }, target),
        count > 1 ? h('span', { className: 'pl-exit-n' }, '×' + count) : null)
    }))
  ] : null
  if (!state || !state.status) {
    return h('div', { className: 'pl-nodep' }, head, node.instruction ? h(Clamp, { text: node.instruction }) : null, exitList, h('div', { className: 'pl-fold' }, '该节点没有派生数据'))
  }
  const tokens = state.tokens || {}
  const visits = Array.isArray(state.visits) ? state.visits : []
  const tasks = Array.isArray(state.tasks) ? state.tasks : []
  const subagents = Array.isArray(state.subagents) ? state.subagents : []
  return h('div', { className: 'pl-nodep', 'data-tone': tone },
    head,
    node.instruction ? h(Clamp, { text: node.instruction }) : null,
    state.blocked ? h(Note, { tone: 'warn', icon: 'pauseCircle' }, '阻塞：' + state.blocked.reason + '（自 ' + formatClock(state.blocked.since) + '）') : null,
    h('div', { className: 'pl-tiles' },
      h(Tile, { icon: 'loop', label: '停留', value: visits.length + ' 次' }),
      h(Tile, { icon: 'timer', label: '累计耗时', value: formatDuration(state.duration_s) }),
      h(Tile, { icon: 'tool', label: '工具调用', value: state.tool_calls || 0 }),
      h(Tile, { icon: 'alert', label: '工具报错', value: state.tool_errors || 0, tone: state.tool_errors ? 'bad' : undefined }),
      h(Tile, { icon: 'spark', label: '模型调用', value: state.llm_calls || 0 }),
      h(Tile, { icon: 'token', label: 'tokens 入 / 出', value: formatCount(tokens.input) + ' / ' + formatCount(tokens.output) })),
    exitList,
    h(SubHead, { icon: 'history', label: '停留记录', count: visits.length }),
    visits.length === 0 ? h('div', { className: 'pl-fold' }, '尚未进入') : h('ol', { className: 'pl-steps' }, visits.map((visit, index) =>
      h('li', { key: index, className: 'pl-step', 'data-open': visit.exited_at == null },
        h('span', { className: 'pl-step-dot pl-mono' }, index + 1),
        h('span', { className: 'pl-step-text' },
          h('span', { className: 'pl-mono' }, formatClock(visit.entered_at)),
          h(Icon, { name: 'arrowRight', size: 10 }),
          h('span', { className: 'pl-mono' }, visit.exited_at == null ? '停留中' : formatClock(visit.exited_at)),
          visit.exited_at == null ? null : h('span', { className: 'pl-faint' }, formatDuration(visit.exited_at - visit.entered_at)),
          visit.via_event ? h('span', { className: 'pl-step-via pl-mono', title: '经由事件' }, visit.via_event) : null)))),
    h(SubHead, { icon: 'list', label: '任务', count: tasks.length }),
    tasks.length === 0 ? h('div', { className: 'pl-fold' }, '没有任务') : h('ul', { className: 'pl-items' }, tasks.map(task =>
      h('li', { key: task.task_id, className: 'pl-item' },
        h(StatusGlyph, { tone: TASK_TONE[task.status], icon: TASK_ICON[task.status] || 'ring', live: task.status === 'running' }),
        h('span', { className: 'pl-item-title' }, h('span', { className: 'pl-mono' }, task.task_id), task.label ? h('span', { className: 'pl-faint' }, ' · ' + task.label) : null),
        h('span', { className: 'pl-item-side', 'data-tone': TASK_TONE[task.status] }, typeof task.percent === 'number' && task.status === 'running' ? task.percent + '%' : TASK_TEXT[task.status] || task.status),
        typeof task.percent === 'number' && task.status === 'running' ? h('span', { className: 'pl-item-sub' }, h(Meter, { percent: task.percent, tone: 'run' })) : null,
        task.last_message ? h('span', { className: 'pl-item-sub' }, clip(task.last_message, 140)) : null))),
    h(SubHead, { icon: 'bot', label: '子代理', count: subagents.length }),
    subagents.length === 0 ? h('div', { className: 'pl-fold' }, '没有子代理') : h('ul', { className: 'pl-items' }, subagents.map(sub =>
      h('li', { key: sub.subagent_id + ':' + (sub.session_id || ''), className: 'pl-item' },
        h(StatusGlyph, { tone: SUBAGENT_TONE[sub.status], icon: sub.status === 'stale' ? 'alert' : 'bot', live: sub.status === 'running' }),
        h('span', { className: 'pl-item-title pl-mono', title: sub.subagent_id }, shortId(sub.subagent_id)),
        h('span', { className: 'pl-item-side', 'data-tone': SUBAGENT_TONE[sub.status] }, SUBAGENT_TEXT[sub.status] || sub.status),
        sub.duration_ms != null || sub.result_status ? h('span', { className: 'pl-item-sub' },
          joinText([sub.duration_ms == null ? '' : formatDuration(sub.duration_ms / 1000), sub.result_status ? '结果 ' + sub.result_status : ''])) : null))))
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
  return h('div', { className: 'pl-timeline' },
    h('div', { className: 'pl-chips' }, EVENT_GROUPS.map(group => h('button', {
      key: group.id,
      type: 'button',
      className: 'pl-chip',
      'data-group': group.id,
      'aria-pressed': groupsOn[group.id],
      onClick: () => onToggle(group.id)
    }, h('span', { className: 'pl-chip-dot' }), group.label, h('span', { className: 'pl-chip-n' }, counts[group.id] || 0)))),
    events.length === 0 ? h(Empty, { icon: 'activity' }, '这个运行还没有事件')
      : shown.length === 0 ? h(Empty, { icon: 'filter' }, '当前筛选下没有事件')
        : h('ol', { className: 'pl-events' },
          rows.map(({ event, info }) => h('li', { key: event.id, className: 'pl-ev', 'data-group': info.group, 'data-tone': info.tone || undefined, 'data-future': event.id > untilId },
            h('span', { className: 'pl-ev-dot' }),
            h('span', { className: 'pl-ev-body' },
              h('span', { className: 'pl-ev-head' },
                h('span', { className: 'pl-ev-kind', 'data-group': info.group }, info.label),
                event.node ? h('span', { className: 'pl-ev-node pl-mono' }, event.node) : null,
                h('span', { className: 'pl-ev-time pl-mono', title: '事件 #' + event.id }, formatClock(event.ts))),
              info.text ? h('span', { className: 'pl-ev-text' }, info.text) : null))),
          shown.length > rows.length ? h('li', { className: 'pl-fold' }, '只显示最新 ' + rows.length + ' 条，更早的 ' + (shown.length - rows.length) + ' 条已折叠') : null))
}

function RunDetail({ pipeline, runId, visible, onBack, dir }) {
  const alive = useAlive()
  const [state, setState] = useState({ detail: null, events: [], error: null })
  const [replay, setReplay] = useState(null)
  const [picked, setPicked] = useState(null)
  const [playing, setPlaying] = useState(false)
  const [groupsOn, setGroupsOn] = useState({ control: true, report: true, hook: true })
  const [spinning, spin] = useSpin()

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
  function scrubTo(target) {
    const events = eventsRef.current
    if (events.length === 0) return
    const pos = clamp(target, 0, events.length - 1)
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

  // 自动播放：每 PLAY_STEP_MS 前进一条事件，到最新一条回到实时并停下。
  useEffect(() => {
    if (!playing) return undefined
    const timer = setInterval(() => {
      const total = eventsRef.current.length
      const at = replayRef.current ? replayRef.current.pos : total - 1
      if (at >= total - 1) {
        setPlaying(false)
        return
      }
      scrubTo(at + 1)
    }, PLAY_STEP_MS)
    return () => clearInterval(timer)
  }, [playing])

  function togglePlay() {
    if (playing) {
      setPlaying(false)
      return
    }
    if (!replayRef.current) scrubTo(0)
    setPlaying(true)
  }

  const { detail: liveDetail, events, error } = state
  const replaying = replay !== null
  const shown = replay && replay.detail ? replay.detail : liveDetail
  const pos = replay ? replay.pos : Math.max(0, events.length - 1)
  const untilId = replay && events[replay.pos] ? events[replay.pos].id : Infinity

  let content
  if (!shown) {
    content = error ? h('div', { className: 'pl-pad' }, h(ErrorBox, { error, onRetry: tick })) : h(Skeleton, { rows: 5 })
  } else {
    const nodes = Array.isArray(shown.nodes) ? shown.nodes : []
    const selectedId = picked && nodes.some(node => node.id === picked) ? picked : shown.current_node
    const transitions = shown.transitions || []
    content = [
      error ? h(Banner, { key: 'banner', error }) : null,
      h(Section, { key: 'overview', id: 'detail-overview', label: 'Overview', title: replaying ? '回放截面' : '运行概览' },
        h(Overview, { detail: shown, replaying })),
      h(Section, { key: 'replay', id: 'detail-replay', label: 'Replay', title: replaying ? '第 ' + (pos + 1) + ' / ' + events.length + ' 条事件' : '跟随实时', aside: events.length + ' 条事件' },
        h(ReplayBar, {
          events,
          pos,
          replaying,
          playing,
          busy: Boolean(replay && replay.busy),
          error: replay ? replay.error : null,
          onScrub: scrubTo,
          onPlay: togglePlay,
          onLive: () => {
            setPlaying(false)
            scrubTo(events.length - 1)
          }
        })),
      h(Section, { key: 'flow', id: 'detail-flow', label: 'Flow', title: nodes.length + ' 个节点', aside: transitions.length + ' 次推进' },
        h(FlowGraph, { detail: shown, selected: selectedId, onSelect: setPicked })),
      h('div', { key: 'split', className: 'pl-split' },
        h(Section, { id: 'detail-node', label: 'Node', title: selectedId },
          h(NodePanel, { node: nodes.find(node => node.id === selectedId), state: (shown.node_states || {})[selectedId], runStatus: shown.status, transitions })),
        h(Section, { id: 'detail-timeline', label: 'Timeline', title: '事件时间线', aside: events.length },
          h(Timeline, { events, groupsOn, untilId, onToggle: id => setGroupsOn(prev => ({ ...prev, [id]: !prev[id] })) })))
    ]
  }

  const status = shown ? shown.status : null
  return h('div', { className: 'pl-view', 'data-dir': dir },
    h(PaneHead, {
      onBack,
      crumb: pipeline,
      pill: status ? h(Pill, { tone: STATUS_TONE[status], live: status === 'running', icon: status === 'running' ? null : STATUS_ICON[status] }, STATUS_TEXT[status] || status) : null,
      onRefresh: () => spin(tick),
      spinning
    }),
    h('div', { className: 'pl-scope pl-mono', title: runId }, runId),
    h('div', { className: 'pl-rule' }),
    h('div', { className: 'pl-body', 'data-busy': Boolean(replay && replay.busy) }, content))
}

// ---------------------------------------------------------------------------
// 面板根
// ---------------------------------------------------------------------------

function PipelinePane() {
  const rootRef = useRef(null)
  const visible = useVisible(rootRef)
  const [nav, setNav] = useState({ view: null, dir: 'none' })
  const [filter, setFilter] = useState({ pipeline: '', status: '' })
  const open = run => setNav({ view: { pipeline: run.pipeline, runId: run.run_id }, dir: 'forward' })
  const back = () => setNav({ view: null, dir: 'back' })
  return h('div', {
    className: 'pl-root',
    ref: rootRef,
    onKeyDown: event => {
      if (event.key === 'Escape' && nav.view) {
        event.stopPropagation()
        back()
      }
    }
  },
  nav.view
    ? h(RunDetail, { key: nav.view.pipeline + '/' + nav.view.runId, pipeline: nav.view.pipeline, runId: nav.view.runId, visible, onBack: back, dir: nav.dir })
    : h(RunList, { key: 'list', filter, onFilter: setFilter, visible, onOpen: open, dir: nav.dir }))
}

// 状态栏入口：面板被关掉或折叠后从这里再打开；列表取到过数据时顺带显示在跑 / 需关注的数量。
function StatusItem() {
  const summary = useSummary()
  const reveal = () => {
    if (typeof host.revealPane === 'function') host.revealPane(`${PLUGIN_ID}:${PANE_ID}`)
  }
  const tone = summary && summary.attention ? 'warn' : summary && summary.running ? 'run' : 'mute'
  const note = summary && summary.attention ? summary.attention + ' 需关注' : summary && summary.running ? summary.running + ' 运行中' : ''
  return h('button', { type: 'button', className: 'pl-status', 'data-tone': tone, title: '打开 Pipeline 看板', onClick: reveal },
    h(Icon, { name: 'logo', size: 12 }),
    h('span', { className: 'pl-status-brand' }, 'Pipeline'),
    note ? h('span', { className: 'pl-status-note' }, tone === 'run' ? h('span', { className: 'pl-pulse-dot' }) : null, note) : null)
}

// ---------------------------------------------------------------------------
// 样式：规则限定在 .pl-root / .pl-status 内；颜色只由宿主主题变量混出（同 OMH 的做法）。
// 版式沿用 OMH：橘色分区标签、紫灰分隔线；品牌色换成青绿，和 OMH 的粉色区分开。
// ---------------------------------------------------------------------------

// 等宽栈后接正文字体：时长等值里夹着中文单位，等宽字体缺字时落到正文字体而不是方块。
const MONO = 'var(--font-mono,var(--dt-font-mono,ui-monospace,monospace)),var(--font-sans,sans-serif)'
const TONES = {
  run: 'var(--pl-run)',
  ok: 'var(--pl-ok)',
  warn: 'var(--pl-warn)',
  stall: 'var(--pl-stall)',
  bad: 'var(--pl-bad)',
  mute: 'var(--pl-mute)',
  replay: 'var(--pl-label)'
}
const TONE_CSS = Object.entries(TONES).map(([name, color]) => `.pl-root [data-tone=${name}],.pl-status[data-tone=${name}]{--tone:${color}}`).join('\n')

export const PANE_CSS = `
.pl-root,.pl-status{--pl-readable:color-mix(in srgb,var(--ui-text-secondary) 72%,var(--ui-text-tertiary));--pl-faint:var(--ui-text-tertiary);--pl-brand:color-mix(in srgb,color-mix(in srgb,var(--ui-cyan,#6f9ba6) 55%,var(--ui-green)) 70%,var(--ui-text-primary));--pl-label:color-mix(in srgb,var(--ui-orange) 65%,var(--ui-text-primary));--pl-edge:color-mix(in srgb,var(--ui-purple) 55%,var(--background));--pl-run:color-mix(in srgb,var(--ui-blue) 60%,var(--ui-text-primary));--pl-ok:color-mix(in srgb,var(--ui-green) 75%,var(--ui-text-primary));--pl-warn:color-mix(in srgb,var(--ui-yellow) 72%,var(--ui-text-primary));--pl-stall:color-mix(in srgb,var(--ui-orange) 70%,var(--ui-text-primary));--pl-bad:color-mix(in srgb,var(--ui-red) 80%,var(--ui-text-primary));--pl-lilac:color-mix(in srgb,var(--ui-purple) 60%,var(--ui-text-primary));--pl-mute:var(--ui-text-tertiary);--pl-line:var(--ui-stroke-tertiary,color-mix(in srgb,var(--ui-text-primary) 9%,transparent));--pl-line-strong:var(--ui-stroke-secondary,color-mix(in srgb,var(--ui-text-primary) 14%,transparent));--pl-card:color-mix(in srgb,var(--ui-text-primary) 3%,transparent);--pl-hover:var(--ui-row-hover-background,color-mix(in srgb,var(--ui-text-primary) 5%,transparent));--pl-press:var(--ui-row-active-background,color-mix(in srgb,var(--ui-text-primary) 8%,transparent));--pl-track:color-mix(in srgb,var(--ui-text-primary) 14%,transparent);--pl-paint:var(--background);--pl-node-bg:color-mix(in srgb,var(--ui-text-primary) 4%,var(--background));--pl-ease:cubic-bezier(.2,.7,.2,1)}
${TONE_CSS}
.pl-root [data-group=control]{--g:var(--pl-run)}
.pl-root [data-group=report]{--g:var(--pl-ok)}
.pl-root [data-group=hook]{--g:var(--pl-lilac)}
.pl-icon{flex:none;overflow:visible;stroke-width:1.5;stroke-linecap:round;stroke-linejoin:round}
.pl-root{display:flex;flex-direction:column;height:100%;min-width:0;container-type:inline-size;font-family:var(--font-sans,var(--dt-font-sans,sans-serif));font-size:12px;line-height:1.45;color:var(--ui-text-primary)}
.pl-root *{box-sizing:border-box}
.pl-root .pl-mono{font-family:${MONO};font-variant-numeric:tabular-nums}
.pl-root .pl-faint{color:var(--pl-readable)}
.pl-root .pl-pad{padding:8px 10px}
.pl-root .pl-view{display:flex;flex-direction:column;height:100%;min-height:0;animation:pl-in .25s var(--pl-ease)}
.pl-root .pl-view[data-dir=forward]{animation-name:pl-slide-in}
.pl-root .pl-view[data-dir=back]{animation-name:pl-slide-back}
.pl-root button:focus-visible,.pl-root select:focus-visible,.pl-root input:focus-visible,.pl-root [role=button]:focus-visible{outline:2px solid var(--pl-brand);outline-offset:1px}
.pl-root .pl-head{display:flex;align-items:center;gap:7px;flex:none;height:32px;padding:4px 8px 0 10px;min-width:0}
.pl-root .pl-logo{display:inline-grid;place-items:center;flex:none;width:20px;height:20px;border-radius:6px;color:var(--pl-brand);background:color-mix(in srgb,var(--pl-brand) 14%,transparent);box-shadow:inset 0 0 0 1px color-mix(in srgb,var(--pl-brand) 22%,transparent)}
.pl-root .pl-back{margin-left:-4px}
.pl-root .pl-brand{font-size:13px;font-weight:600;white-space:nowrap;color:var(--pl-brand)}
.pl-root .pl-crumb{display:flex;align-items:center;gap:6px;min-width:0;color:var(--ui-text-secondary)}
.pl-root .pl-crumb-sep{color:var(--ui-text-quaternary,var(--pl-faint))}
.pl-root .pl-crumb-text{min-width:0;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.pl-root .pl-head-end{display:flex;align-items:center;gap:4px;flex:none;margin-left:auto}
.pl-root .pl-scope{flex:none;padding:0 10px 7px;font-size:10.5px;color:var(--pl-readable);overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.pl-root .pl-rule{flex:none;border-top:1px solid var(--pl-edge)}
.pl-root .pl-body{flex:1;min-height:0;overflow-y:auto;overscroll-behavior:contain;padding-bottom:16px;scrollbar-width:thin}
.pl-root .pl-pill{display:inline-flex;align-items:center;gap:5px;min-width:0;height:19px;padding:0 8px;border-radius:999px;font-size:10.5px;font-weight:500;white-space:nowrap;color:var(--tone);background:color-mix(in srgb,var(--tone) 14%,transparent)}
.pl-root .pl-pill[data-tone=mute]{color:var(--ui-text-secondary);background:color-mix(in srgb,var(--ui-text-primary) 8%,transparent)}
.pl-root .pl-pill-text{min-width:0;overflow:hidden;text-overflow:ellipsis}
.pl-root .pl-pulse-dot,.pl-status .pl-pulse-dot{position:relative;flex:none;width:6px;height:6px;border-radius:50%;background:var(--tone)}
.pl-root .pl-pulse-dot::after,.pl-status .pl-pulse-dot::after,.pl-root .pl-glyph[data-live=true]::after{content:'';position:absolute;left:50%;top:50%;width:6px;height:6px;margin:-3px 0 0 -3px;border-radius:50%;background:var(--tone);animation:pl-ping 1.8s var(--pl-ease) infinite}
.pl-root .pl-glyph{position:relative;display:inline-grid;place-items:center;flex:none;width:16px;height:16px;color:var(--tone)}
.pl-root .pl-glyph[data-live=true]::after{width:7px;height:7px;margin:-3.5px 0 0 -3.5px}
.pl-root .pl-ibtn{display:inline-grid;place-items:center;flex:none;width:24px;height:24px;padding:0;color:var(--ui-text-secondary);background:transparent;border:1px solid transparent;border-radius:7px;cursor:pointer;transition:background-color .15s,color .15s,border-color .15s,transform .1s}
.pl-root .pl-ibtn:hover:not(:disabled){color:var(--ui-text-primary);background:var(--pl-hover);border-color:var(--pl-line)}
.pl-root .pl-ibtn:active:not(:disabled){transform:scale(.9)}
.pl-root .pl-ibtn:disabled{opacity:.42;cursor:default}
.pl-root .pl-ibtn[data-primary=true]{color:var(--pl-accent,var(--pl-run));background:color-mix(in srgb,var(--pl-accent,var(--pl-run)) 13%,transparent);border-color:color-mix(in srgb,var(--pl-accent,var(--pl-run)) 35%,transparent)}
.pl-root .pl-ibtn[data-primary=true]:hover:not(:disabled){background:color-mix(in srgb,var(--pl-accent,var(--pl-run)) 22%,transparent)}
.pl-root .pl-ibtn[data-spinning=true] .pl-icon{animation:pl-spin .7s linear infinite}
.pl-root .pl-btn{display:inline-flex;align-items:center;gap:5px;height:24px;padding:0 10px;font:inherit;font-size:11px;font-weight:500;color:var(--ui-text-primary);background:color-mix(in srgb,var(--ui-text-primary) 6%,transparent);border:1px solid var(--pl-line-strong);border-radius:7px;cursor:pointer;transition:background-color .15s,transform .1s}
.pl-root .pl-btn:hover{background:color-mix(in srgb,var(--ui-text-primary) 11%,transparent)}
.pl-root .pl-btn:active{transform:scale(.97)}
.pl-root .pl-textbtn{padding:0;font:inherit;font-size:11px;color:var(--pl-brand);background:none;border:0;cursor:pointer}
.pl-root .pl-textbtn:hover{text-decoration:underline}
.pl-root .pl-sec{padding:2px 0 8px;border-top:1px solid var(--pl-edge)}
.pl-root .pl-sec:first-child{border-top:0}
.pl-root .pl-sec-head{display:flex;align-items:center;gap:8px;min-height:26px;margin:3px 4px 1px;padding:0 6px;border-radius:5px;transition:background-color .15s}
.pl-root .pl-sec-head:hover{background:var(--pl-hover)}
.pl-root .pl-sec-toggle{display:flex;align-items:center;gap:7px;flex:1;align-self:stretch;min-width:0;min-height:26px;margin:0;padding:0;font:inherit;color:inherit;text-align:left;background:none;border:0;cursor:pointer}
.pl-root .pl-caret{color:var(--pl-readable);transition:transform .22s var(--pl-ease)}
.pl-root .pl-sec[data-open=true] .pl-caret{transform:rotate(90deg)}
.pl-root .pl-sec-label{font-size:10px;font-weight:600;letter-spacing:.08em;text-transform:uppercase;white-space:nowrap;color:var(--pl-label)}
.pl-root .pl-sec-title{flex:1;min-width:0;color:var(--ui-text-secondary);overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.pl-root .pl-sec-aside{display:flex;align-items:center;gap:6px;flex:none;margin-left:auto;font-size:10.5px;color:var(--pl-readable);white-space:nowrap;font-variant-numeric:tabular-nums}
.pl-root .pl-sec-body{display:grid;grid-template-rows:1fr;transition:grid-template-rows .26s var(--pl-ease)}
.pl-root .pl-sec[data-open=false] .pl-sec-body{grid-template-rows:0fr}
.pl-root .pl-sec-inner{min-height:0;overflow:hidden}
.pl-root .pl-sec-pad{padding:3px 10px 2px;transition:opacity .2s,transform .26s var(--pl-ease)}
.pl-root .pl-sec[data-open=false] .pl-sec-pad{opacity:0;transform:translateY(-4px)}
.pl-root .pl-fold{padding:2px 0 2px 18px;font-size:11px;color:var(--pl-readable);list-style:none}
.pl-root .pl-filters{display:flex;flex-wrap:wrap;align-items:center;gap:6px;flex:none;min-width:0;padding:0 10px 8px}
.pl-root .pl-seg{display:flex;flex-wrap:wrap;gap:4px;flex:1 1 200px;min-width:0}
.pl-root .pl-seg-btn{display:inline-flex;align-items:center;gap:5px;flex:none;height:22px;padding:0 8px;font:inherit;font-size:11px;color:var(--ui-text-secondary);background:transparent;border:1px solid var(--pl-line);border-radius:999px;cursor:pointer;transition:background-color .15s,border-color .15s,color .15s}
.pl-root .pl-seg-btn:hover{color:var(--ui-text-primary);border-color:var(--pl-line-strong)}
.pl-root .pl-seg-btn[aria-checked=true]{color:var(--ui-text-primary);background:color-mix(in srgb,var(--tone,var(--pl-brand)) 15%,transparent);border-color:color-mix(in srgb,var(--tone,var(--pl-brand)) 45%,transparent)}
.pl-root .pl-seg-n{font-family:${MONO};font-size:10px;color:var(--pl-readable)}
.pl-root .pl-dot{flex:none;width:6px;height:6px;border-radius:50%;background:var(--tone)}
.pl-root .pl-select{position:relative;display:inline-flex;align-items:center;flex:0 1 170px;min-width:96px;height:22px;color:var(--ui-text-secondary);border:1px solid var(--pl-line);border-radius:7px;transition:border-color .15s,color .15s}
.pl-root .pl-select:hover,.pl-root .pl-select:focus-within{color:var(--ui-text-primary);border-color:var(--pl-line-strong)}
.pl-root .pl-select .pl-icon{position:absolute;left:7px;pointer-events:none}
.pl-root .pl-select .pl-select-caret{left:auto;right:6px}
.pl-root .pl-select select{appearance:none;width:100%;height:100%;padding:0 20px 0 23px;font:inherit;font-size:11px;color:inherit;background:transparent;border:0;border-radius:7px;cursor:pointer;text-overflow:ellipsis}
.pl-root .pl-select option{color:var(--ui-text-primary);background:var(--ui-bg-elevated,var(--background))}
.pl-root .pl-runs{display:flex;flex-direction:column;border:1px solid var(--pl-line);border-radius:10px;background:var(--pl-card);overflow:hidden}
.pl-root .pl-run{position:relative;display:grid;grid-template-columns:16px minmax(0,1fr) auto;grid-template-areas:'g m s' 'g p p' 'g b b';gap:3px 9px;align-items:center;width:100%;margin:0;padding:9px 13px 9px 12px;font:inherit;text-align:left;color:inherit;background:transparent;border:0;border-top:1px solid var(--pl-line);cursor:pointer;transition:background-color .15s;animation:pl-in .32s var(--pl-ease) both;animation-delay:calc(var(--i,0) * 26ms)}
.pl-root .pl-run:first-child{border-top:0}
.pl-root .pl-run::before{content:'';position:absolute;left:0;top:9px;bottom:9px;width:2px;border-radius:0 2px 2px 0;background:var(--tone);opacity:0;transition:opacity .15s}
.pl-root .pl-run:hover{background:var(--pl-hover)}
.pl-root .pl-run:active{background:var(--pl-press)}
.pl-root .pl-run:hover::before,.pl-root .pl-run:focus-visible::before,.pl-root .pl-run[data-tone=run]::before,.pl-root .pl-run[data-tone=warn]::before,.pl-root .pl-run[data-tone=stall]::before{opacity:1}
.pl-root .pl-run:focus-visible{outline-offset:-2px}
.pl-root .pl-run-glyph{grid-area:g;align-self:start;margin-top:1px}
.pl-root .pl-run-main{grid-area:m;display:flex;flex-direction:column;gap:1px;min-width:0}
.pl-root .pl-run-id{font-family:${MONO};font-size:12px;font-weight:600;color:var(--ui-text-primary);overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.pl-root .pl-run-meta{display:flex;align-items:center;gap:4px;min-width:0;font-size:11px;color:var(--pl-readable)}
.pl-root .pl-run-pipe{flex:0 1 auto;min-width:0;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.pl-root .pl-run-sep{color:var(--ui-text-quaternary,var(--pl-faint))}
.pl-root .pl-run-node{flex:0 1 auto;min-width:0;font-family:${MONO};color:var(--ui-text-secondary);overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.pl-root .pl-run-progress{grid-area:p;display:flex;align-items:center;gap:8px;min-width:0;margin-top:3px}
.pl-root .pl-run-progress .pl-meter{flex:1}
.pl-root .pl-run-frac{flex:none;font-family:${MONO};font-size:10.5px;color:var(--pl-readable)}
.pl-root .pl-run-side{grid-area:s;display:flex;flex-direction:column;align-items:flex-end;gap:1px;align-self:start;white-space:nowrap}
.pl-root .pl-run-status{font-size:11px;font-weight:500;color:var(--tone)}
.pl-root .pl-run-age{font-size:10.5px;color:var(--pl-readable)}
.pl-root .pl-run-go{grid-area:go;display:none;color:var(--pl-readable)}
.pl-root .pl-badges{grid-area:b;display:flex;flex-wrap:wrap;gap:4px;min-width:0}
.pl-root .pl-badges:empty{display:none}
.pl-root .pl-badge{display:inline-flex;align-items:center;gap:4px;height:18px;padding:0 7px;border-radius:5px;font-size:10.5px;font-weight:500;color:var(--tone);background:color-mix(in srgb,var(--tone) 13%,transparent)}
.pl-root .pl-badge b{font-family:${MONO};font-weight:700}
.pl-root .pl-meter{position:relative;display:block;height:4px;min-width:24px;border-radius:999px;background:var(--pl-track);overflow:hidden}
.pl-root .pl-meter[data-size=big]{height:6px}
.pl-root .pl-meter>i{position:absolute;left:0;top:0;bottom:0;border-radius:inherit;background-color:var(--tone,var(--pl-run));transition:width .5s var(--pl-ease)}
.pl-root .pl-meter[data-tone=run]>i{background-image:linear-gradient(90deg,transparent 0,color-mix(in srgb,#fff 30%,transparent) 50%,transparent 100%);background-size:200% 100%;animation:pl-shimmer 1.8s linear infinite}
.pl-root .pl-tag{display:inline-flex;align-items:center;height:18px;padding:0 7px;border-radius:5px;font-size:10.5px;font-weight:500;white-space:nowrap;color:var(--tone);background:color-mix(in srgb,var(--tone) 13%,transparent)}
.pl-root .pl-note{display:flex;align-items:flex-start;gap:7px;margin-top:8px;padding:6px 9px;border-radius:8px;font-size:11.5px;color:var(--ui-text-primary);background:color-mix(in srgb,var(--tone) 10%,transparent);border:1px solid color-mix(in srgb,var(--tone) 30%,transparent);overflow-wrap:anywhere}
.pl-root .pl-note .pl-icon{margin-top:2px;color:var(--tone)}
.pl-root .pl-banner{display:flex;align-items:center;gap:7px;margin:8px 10px 2px;padding:5px 9px;border-radius:8px;font-size:11px;color:var(--ui-text-primary);background:color-mix(in srgb,var(--pl-warn) 10%,transparent);border:1px solid color-mix(in srgb,var(--pl-warn) 30%,transparent)}
.pl-root .pl-banner .pl-icon{color:var(--pl-warn)}
.pl-root .pl-empty{display:flex;flex-direction:column;align-items:center;gap:7px;padding:24px 12px;text-align:center;font-size:11.5px;color:var(--pl-readable);border:1px dashed var(--pl-line-strong);border-radius:10px}
.pl-root .pl-empty .pl-icon{opacity:.7}
.pl-root .pl-error{display:grid;grid-template-columns:16px minmax(0,1fr);gap:4px 8px;padding:10px 12px;border-radius:10px;color:var(--ui-text-primary);background:color-mix(in srgb,var(--pl-bad) 9%,transparent);border:1px solid color-mix(in srgb,var(--pl-bad) 35%,transparent)}
.pl-root .pl-error>.pl-icon{margin-top:1px;color:var(--pl-bad)}
.pl-root .pl-error-title{font-weight:600;color:var(--pl-bad)}
.pl-root .pl-error-reason{grid-column:2;font-size:11.5px;color:var(--ui-text-secondary);overflow-wrap:anywhere}
.pl-root .pl-error .pl-btn{grid-column:2;justify-self:start;margin-top:4px}
.pl-root .pl-skel{display:flex;flex-direction:column;gap:8px;padding:10px}
.pl-root .pl-skel i{display:block;height:38px;border-radius:9px;background:linear-gradient(90deg,var(--pl-card) 0,color-mix(in srgb,var(--ui-text-primary) 8%,transparent) 50%,var(--pl-card) 100%);background-size:200% 100%;animation:pl-shimmer 1.4s linear infinite;animation-delay:calc(var(--i,0) * 90ms)}
.pl-root .pl-hero{position:relative;padding:10px 12px 9px;border:1px solid color-mix(in srgb,var(--pl-edge) 60%,var(--pl-line));border-radius:11px;background:linear-gradient(165deg,color-mix(in srgb,var(--tone) 9%,transparent),transparent 55%),var(--pl-card)}
.pl-root .pl-hero-top{display:flex;align-items:center;gap:8px;min-width:0}
.pl-root .pl-hero-k{flex:none;font-size:10px;font-weight:600;letter-spacing:.08em;text-transform:uppercase;color:var(--pl-label)}
.pl-root .pl-hero-node{display:inline-flex;align-items:center;gap:4px;min-width:0;font-size:11px;color:var(--ui-text-secondary);overflow:hidden;white-space:nowrap}
.pl-root .pl-hero-node .pl-mono{overflow:hidden;text-overflow:ellipsis}
.pl-root .pl-hero-top .pl-pill{margin-left:auto}
.pl-root .pl-hero-figure{display:flex;align-items:baseline;gap:7px;margin:7px 0 8px}
.pl-root .pl-hero-big{font-size:28px;font-weight:700;line-height:1;letter-spacing:-.02em;color:var(--ui-text-primary)}
.pl-root .pl-hero-of{font-size:16px;font-weight:600;color:var(--pl-readable)}
.pl-root .pl-hero-unit{font-size:11.5px;color:var(--ui-text-secondary)}
.pl-root .pl-hero-pct{margin-left:auto;font-size:12px;font-weight:700;color:var(--tone)}
.pl-root .pl-legend{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px 12px;margin-top:11px}
.pl-root .pl-li{display:grid;grid-template-columns:14px minmax(0,1fr);grid-template-rows:auto auto;gap:0 7px;align-items:center;min-width:0}
.pl-root .pl-li>.pl-icon{grid-row:1/3;color:var(--pl-readable)}
.pl-root .pl-li[data-tone]>.pl-icon,.pl-root .pl-li[data-tone] .pl-li-v{color:var(--tone)}
.pl-root .pl-li-k{font-size:10px;line-height:1.3;color:var(--pl-readable)}
.pl-root .pl-li-v{font-family:${MONO};font-size:12px;font-weight:600;color:var(--ui-text-primary);overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.pl-root .pl-hero-foot{display:flex;flex-wrap:wrap;gap:4px 14px;margin-top:10px;padding-top:8px;border-top:1px solid var(--pl-line);font-size:10.5px;color:var(--pl-readable)}
.pl-root .pl-hero-foot>span{display:inline-flex;align-items:center;gap:5px;min-width:0;max-width:100%}
.pl-root .pl-hero-scope>span{overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.pl-root .pl-replay{--pl-accent:var(--pl-run);position:relative;padding:8px 10px;border:1px solid var(--pl-line);border-radius:10px;background:var(--pl-card);overflow:hidden;transition:border-color .2s}
.pl-root .pl-replay[data-live=false]{--pl-accent:var(--pl-label);border-color:color-mix(in srgb,var(--pl-label) 38%,var(--pl-line))}
.pl-root .pl-replay[data-busy=true]::after{content:'';position:absolute;left:0;right:0;top:0;height:2px;background:linear-gradient(90deg,transparent,var(--pl-accent),transparent) no-repeat;background-size:40% 100%;animation:pl-sweep 1s linear infinite}
.pl-root .pl-transport{display:flex;flex-wrap:wrap;align-items:center;gap:6px 8px}
.pl-root .pl-transport-keys{display:flex;align-items:center;gap:2px;flex:none}
.pl-root .pl-track{--p:1;display:flex;align-items:center;flex:1 1 110px;min-width:90px}
.pl-root .pl-slider{-webkit-appearance:none;appearance:none;width:100%;height:16px;margin:0;background:transparent;cursor:pointer}
.pl-root .pl-slider:disabled{opacity:.4;cursor:default}
.pl-root .pl-slider::-webkit-slider-runnable-track{height:4px;border-radius:999px;background:linear-gradient(to right,var(--pl-accent) calc(var(--p) * 100%),var(--pl-track) 0)}
.pl-root .pl-slider::-webkit-slider-thumb{-webkit-appearance:none;width:12px;height:12px;margin-top:-4px;border-radius:50%;background:var(--ui-text-primary);border:2px solid var(--pl-accent);box-shadow:0 0 0 3px color-mix(in srgb,var(--pl-accent) 22%,transparent);transition:transform .15s}
.pl-root .pl-slider:hover::-webkit-slider-thumb,.pl-root .pl-slider:active::-webkit-slider-thumb{transform:scale(1.2)}
.pl-root .pl-slider::-moz-range-track{height:4px;border-radius:999px;background:var(--pl-track)}
.pl-root .pl-slider::-moz-range-progress{height:4px;border-radius:999px;background:var(--pl-accent)}
.pl-root .pl-slider::-moz-range-thumb{width:9px;height:9px;border-radius:50%;background:var(--ui-text-primary);border:2px solid var(--pl-accent)}
.pl-root .pl-live,.pl-root .pl-live-btn{display:inline-flex;align-items:center;gap:6px;flex:none;height:22px;padding:0 9px;border-radius:999px;font:inherit;font-size:10.5px;font-weight:500;white-space:nowrap}
.pl-root .pl-live{--tone:var(--pl-run);color:var(--pl-run);background:color-mix(in srgb,var(--pl-run) 12%,transparent)}
.pl-root .pl-live-btn{color:var(--pl-label);background:color-mix(in srgb,var(--pl-label) 12%,transparent);border:1px solid color-mix(in srgb,var(--pl-label) 35%,transparent);cursor:pointer;transition:background-color .15s,transform .1s}
.pl-root .pl-live-btn:hover{background:color-mix(in srgb,var(--pl-label) 20%,transparent)}
.pl-root .pl-live-btn:active{transform:scale(.96)}
.pl-root .pl-replay-info{display:flex;align-items:center;gap:7px;min-width:0;margin-top:7px;padding-top:7px;border-top:1px dashed var(--pl-line);font-size:11px;color:var(--ui-text-secondary)}
.pl-root .pl-replay-pos{flex:none;font-size:10.5px;color:var(--pl-accent);font-weight:600}
.pl-root .pl-replay-text{flex:1;min-width:0;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.pl-root .pl-graph-wrap{display:flex;flex-direction:column;gap:6px}
.pl-root .pl-graph{position:relative;min-height:60px;overflow:auto;border:1px solid var(--pl-line);border-radius:10px;background:radial-gradient(circle at 1px 1px,color-mix(in srgb,var(--ui-text-primary) 11%,transparent) 1px,transparent 1.4px) 0 0/14px 14px,var(--pl-card);scrollbar-width:thin;transition:opacity .2s}
.pl-root .pl-body[data-busy=true] .pl-graph,.pl-root .pl-body[data-busy=true] .pl-nodep,.pl-root .pl-body[data-busy=true] .pl-hero{opacity:.72}
.pl-root .pl-graph svg{display:block;margin:0 auto}
.pl-root .pl-edge-hit{fill:none;stroke:transparent;stroke-width:10}
.pl-root .pl-edge-line{fill:none;stroke:color-mix(in srgb,var(--ui-text-primary) 34%,transparent);stroke-width:1.25;stroke-dasharray:3 3;transition:stroke .15s}
.pl-root .pl-edge[data-visited=true] .pl-edge-line{stroke:var(--pl-run);stroke-width:1.6;stroke-dasharray:none}
.pl-root .pl-edge[data-last=true] .pl-edge-line{stroke-dasharray:6 4;animation:pl-dash .9s linear infinite}
.pl-root .pl-edge:hover .pl-edge-line{stroke:var(--ui-text-primary)}
.pl-root .pl-edge text{font-size:10px;fill:var(--ui-text-secondary);paint-order:stroke;stroke:var(--pl-paint);stroke-width:3px;stroke-linejoin:round}
.pl-root .pl-edge[data-visited=true] text{fill:var(--ui-text-primary)}
.pl-root .pl-arrow{fill:color-mix(in srgb,var(--ui-text-primary) 35%,transparent)}
.pl-root .pl-arrow-hit{fill:var(--pl-run)}
.pl-root .pl-node{cursor:pointer;outline:none}
.pl-root .pl-node-box{fill:color-mix(in srgb,var(--tone) 11%,var(--pl-node-bg));stroke:color-mix(in srgb,var(--tone) 70%,transparent);stroke-width:1.2;transition:fill .15s,stroke-width .15s}
.pl-root .pl-node[data-state=pending] .pl-node-box{fill:var(--pl-node-bg);stroke:color-mix(in srgb,var(--ui-text-primary) 34%,transparent);stroke-dasharray:4 3}
.pl-root .pl-node:hover .pl-node-box{fill:color-mix(in srgb,var(--tone) 20%,var(--pl-node-bg))}
.pl-root .pl-node[data-selected=true] .pl-node-box{stroke:var(--tone);stroke-width:2.2}
.pl-root .pl-node[data-state=pending][data-selected=true] .pl-node-box{stroke:var(--ui-text-secondary);stroke-dasharray:none}
.pl-root .pl-node:focus-visible .pl-node-box{stroke:var(--pl-brand);stroke-width:2.4}
.pl-root .pl-node-halo{fill:none;stroke:var(--tone);stroke-width:5;opacity:.18}
.pl-root .pl-node[data-live=true] .pl-node-halo{animation:pl-halo 2.2s ease-in-out infinite}
.pl-root .pl-node-final{fill:none;stroke:color-mix(in srgb,var(--tone) 38%,transparent);stroke-width:1}
.pl-root .pl-node[data-state=pending] .pl-node-final{stroke:color-mix(in srgb,var(--ui-text-primary) 14%,transparent)}
.pl-root .pl-node-icon{color:var(--tone)}
.pl-root .pl-node[data-state=pending] .pl-node-icon{color:var(--pl-readable)}
.pl-root .pl-node-title{font-family:${MONO};font-size:12px;font-weight:600;fill:var(--ui-text-primary)}
.pl-root .pl-node[data-state=pending] .pl-node-title{fill:var(--ui-text-secondary)}
.pl-root .pl-node-sub{font-size:10px;fill:var(--pl-readable)}
.pl-root .pl-visits rect{fill:var(--tone);stroke:var(--pl-paint);stroke-width:2}
.pl-root .pl-visits text{font-family:${MONO};font-size:9px;font-weight:700;fill:var(--pl-paint)}
.pl-root .pl-graph-legend{display:flex;flex-wrap:wrap;align-items:center;gap:4px 12px;font-size:10.5px;color:var(--pl-readable)}
.pl-root .pl-graph-legend>span{display:inline-flex;align-items:center;gap:5px}
.pl-root .pl-lg{width:10px;height:10px;border-radius:3px;border:1.2px solid var(--tone);background:color-mix(in srgb,var(--tone) 15%,transparent)}
.pl-root .pl-lg[data-k=pending]{border:1.2px dashed var(--pl-readable);background:transparent}
.pl-root .pl-lg-edge{width:14px;border-top:1.6px solid var(--pl-run)}
.pl-root .pl-lg-hint{margin-left:auto;color:var(--pl-faint)}
.pl-root .pl-split{display:block}
.pl-root .pl-nodep-head{display:flex;flex-wrap:wrap;align-items:center;gap:7px;min-width:0}
.pl-root .pl-nodep-id{font-size:13px;font-weight:700;overflow-wrap:anywhere}
.pl-root .pl-nodep-when{margin-left:auto;font-family:${MONO};font-size:10.5px;color:var(--pl-readable)}
.pl-root .pl-clamp{margin:7px 0 2px;font-size:11.5px;line-height:1.6;color:var(--ui-text-secondary)}
.pl-root .pl-clamp-text{margin:0;white-space:pre-wrap;overflow-wrap:anywhere}
.pl-root .pl-clamp[data-open=false] .pl-clamp-text{display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
.pl-root .pl-tiles{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;margin:10px 0 2px}
.pl-root .pl-tile{display:flex;flex-direction:column;gap:3px;min-width:0;padding:6px 9px 7px;border-radius:8px;background:var(--pl-card);border:1px solid var(--pl-line);transition:border-color .15s}
.pl-root .pl-tile:hover{border-color:var(--pl-line-strong)}
.pl-root .pl-tile-k{display:flex;align-items:center;gap:5px;font-size:10px;color:var(--pl-readable);white-space:nowrap}
.pl-root .pl-tile-v{font-family:${MONO};font-size:13px;font-weight:600;color:var(--ui-text-primary);overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.pl-root .pl-tile[data-tone] .pl-tile-v,.pl-root .pl-tile[data-tone] .pl-icon{color:var(--tone)}
.pl-root .pl-sub{display:flex;align-items:center;gap:6px;margin:13px 0 5px;font-size:10px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;color:var(--pl-readable)}
.pl-root .pl-sub-n{margin-left:auto;font-family:${MONO};font-weight:500;letter-spacing:0}
.pl-root .pl-exits{display:flex;flex-wrap:wrap;gap:4px}
.pl-root .pl-exit{display:inline-flex;align-items:center;gap:4px;max-width:100%;height:21px;padding:0 7px;border-radius:6px;font-size:10.5px;color:var(--ui-text-secondary);border:1px solid var(--pl-line);transition:border-color .15s}
.pl-root .pl-exit .pl-icon{color:var(--pl-faint)}
.pl-root .pl-exit[data-taken=true]{color:var(--ui-text-primary);background:color-mix(in srgb,var(--pl-run) 10%,transparent);border-color:color-mix(in srgb,var(--pl-run) 42%,transparent)}
.pl-root .pl-exit[data-taken=true] .pl-icon{color:var(--pl-run)}
.pl-root .pl-exit-to{overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.pl-root .pl-exit-n{font-family:${MONO};font-weight:700;color:var(--pl-run)}
.pl-root .pl-steps,.pl-root .pl-items{display:flex;flex-direction:column;margin:0;padding:0;list-style:none}
.pl-root .pl-step{position:relative;display:grid;grid-template-columns:16px minmax(0,1fr);gap:0 8px;padding:3px 0;font-size:11.5px}
.pl-root .pl-step:not(:last-child)::after{content:'';position:absolute;left:7.5px;top:20px;bottom:-3px;width:1px;background:var(--pl-line-strong)}
.pl-root .pl-step-dot{position:relative;z-index:1;display:grid;place-items:center;width:16px;height:16px;border-radius:50%;font-size:8.5px;font-weight:700;color:var(--pl-readable);background:var(--pl-paint);box-shadow:inset 0 0 0 1.5px var(--pl-line-strong)}
.pl-root .pl-step[data-open=true] .pl-step-dot{color:var(--pl-run);box-shadow:inset 0 0 0 1.5px var(--pl-run),0 0 0 3px color-mix(in srgb,var(--pl-run) 16%,transparent)}
.pl-root .pl-step-text{display:flex;flex-wrap:wrap;align-items:center;gap:3px 6px;min-width:0;padding-top:1px;color:var(--ui-text-secondary)}
.pl-root .pl-step-text .pl-icon{color:var(--pl-faint)}
.pl-root .pl-step-via{padding:0 5px;border-radius:4px;font-size:10.5px;color:var(--pl-label);background:color-mix(in srgb,var(--pl-label) 11%,transparent)}
.pl-root .pl-item{display:grid;grid-template-columns:16px minmax(0,1fr) auto;gap:2px 8px;align-items:center;margin:0 -6px;padding:4px 6px;border-radius:7px;transition:background-color .15s}
.pl-root .pl-item:hover{background:var(--pl-hover)}
.pl-root .pl-item-title{min-width:0;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.pl-root .pl-item-side{font-size:10.5px;font-weight:500;white-space:nowrap;color:var(--tone,var(--pl-readable))}
.pl-root .pl-item-sub{grid-column:2/-1;min-width:0;font-size:10.5px;color:var(--pl-readable);overflow-wrap:anywhere}
.pl-root .pl-chips{display:flex;flex-wrap:wrap;gap:4px;margin-bottom:8px}
.pl-root .pl-chip{display:inline-flex;align-items:center;gap:5px;height:22px;padding:0 8px;font:inherit;font-size:11px;color:var(--pl-readable);background:transparent;border:1px solid var(--pl-line);border-radius:999px;cursor:pointer;transition:background-color .15s,border-color .15s,color .15s}
.pl-root .pl-chip:hover{color:var(--ui-text-primary)}
.pl-root .pl-chip[aria-pressed=true]{color:var(--ui-text-primary);background:color-mix(in srgb,var(--g) 11%,transparent);border-color:color-mix(in srgb,var(--g) 42%,transparent)}
.pl-root .pl-chip-dot{width:6px;height:6px;border-radius:50%;background:var(--g);transition:background-color .15s}
.pl-root .pl-chip[aria-pressed=false] .pl-chip-dot{background:transparent;box-shadow:inset 0 0 0 1.2px var(--g)}
.pl-root .pl-chip-n{font-family:${MONO};font-size:10px;color:var(--pl-readable)}
.pl-root .pl-events{margin:0 -4px;padding:0;list-style:none;max-height:400px;overflow-y:auto;overscroll-behavior:contain;scrollbar-width:thin}
.pl-root .pl-ev{position:relative;display:grid;grid-template-columns:12px minmax(0,1fr);gap:0 8px;padding:4px 6px 5px 4px;border-radius:7px;transition:opacity .25s,background-color .15s;animation:pl-in .3s var(--pl-ease) both}
.pl-root .pl-ev:hover{background:var(--pl-hover)}
.pl-root .pl-ev::before{content:'';position:absolute;left:9.5px;top:0;bottom:0;width:1px;background:var(--pl-line)}
.pl-root .pl-ev:first-child::before{top:11px}
.pl-root .pl-ev:last-of-type::before{bottom:auto;height:11px}
.pl-root .pl-ev-dot{position:relative;z-index:1;width:7px;height:7px;margin:5px 0 0 2.5px;border-radius:50%;background:var(--g);box-shadow:0 0 0 2.5px var(--pl-paint)}
.pl-root .pl-ev[data-tone] .pl-ev-dot{background:var(--tone)}
.pl-root .pl-ev-body{display:flex;flex-direction:column;gap:1px;min-width:0}
.pl-root .pl-ev-head{display:flex;align-items:baseline;gap:6px;min-width:0}
.pl-root .pl-ev-kind{flex:none;font-size:11px;font-weight:600;color:var(--g)}
.pl-root .pl-ev-node{min-width:0;padding:0 5px;border-radius:4px;font-size:10px;color:var(--ui-text-secondary);background:color-mix(in srgb,var(--ui-text-primary) 7%,transparent);overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.pl-root .pl-ev-time{flex:none;margin-left:auto;font-size:10.5px;color:var(--pl-readable)}
.pl-root .pl-ev-text{font-size:11.5px;color:var(--ui-text-secondary);overflow-wrap:anywhere}
.pl-root .pl-ev[data-tone] .pl-ev-text{color:var(--tone)}
.pl-root .pl-ev[data-future=true]{opacity:.3}
@media (pointer:coarse){
.pl-root .pl-sec-head{min-height:36px}
.pl-root .pl-sec-toggle{min-height:36px}
.pl-root .pl-ibtn{width:34px;height:34px}
.pl-root .pl-seg-btn,.pl-root .pl-chip,.pl-root .pl-select,.pl-root .pl-btn,.pl-root .pl-live-btn{height:32px;padding-left:12px;padding-right:12px}
.pl-root .pl-select{padding:0}
.pl-root .pl-textbtn{min-height:28px;padding:0 2px}
.pl-root .pl-slider{height:32px}
.pl-root .pl-slider::-webkit-slider-thumb{width:20px;height:20px;margin-top:-8px}
.pl-root .pl-slider::-moz-range-thumb{width:16px;height:16px}
}
@container (max-width:360px){
.pl-root .pl-hero-big{font-size:24px}
.pl-root .pl-legend{gap:7px 8px}
.pl-root .pl-lg-hint{display:none}
}
@container (min-width:520px){
.pl-root .pl-legend{grid-template-columns:repeat(3,minmax(0,1fr))}
.pl-root .pl-tiles{grid-template-columns:repeat(3,minmax(0,1fr))}
}
@container (min-width:640px){
.pl-root .pl-run{grid-template-columns:16px minmax(150px,1.5fr) minmax(110px,1fr) auto 84px 12px;grid-template-areas:'g m p b s go';gap:0 12px;padding:8px 12px}
.pl-root .pl-run-glyph{align-self:center;margin-top:0}
.pl-root .pl-run-side{align-self:center}
.pl-root .pl-run-progress{margin-top:0}
.pl-root .pl-run-go{display:block;opacity:0;transform:translateX(-4px);transition:opacity .15s,transform .2s var(--pl-ease)}
.pl-root .pl-run:hover .pl-run-go,.pl-root .pl-run:focus-visible .pl-run-go{opacity:1;transform:none}
}
@container (min-width:900px){
.pl-root .pl-split{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.2fr);align-items:start}
.pl-root .pl-split>.pl-sec+.pl-sec{border-left:1px solid var(--pl-edge)}
}
.pl-status{display:inline-flex;align-items:center;gap:5px;height:100%;padding:0 7px;font:inherit;color:var(--ui-text-secondary);background:none;border:0;border-radius:5px;cursor:pointer;transition:color .15s,background-color .15s}
.pl-status:hover{color:var(--ui-text-primary);background:var(--pl-hover)}
.pl-status>.pl-icon{color:var(--pl-brand)}
.pl-status-brand{font-weight:500}
.pl-status-note{display:inline-flex;align-items:center;gap:5px;color:var(--tone)}
@keyframes pl-in{from{opacity:0;transform:translateY(4px)}to{opacity:1;transform:none}}
@keyframes pl-slide-in{from{opacity:0;transform:translateX(16px)}to{opacity:1;transform:none}}
@keyframes pl-slide-back{from{opacity:0;transform:translateX(-16px)}to{opacity:1;transform:none}}
@keyframes pl-ping{0%{transform:scale(1);opacity:.6}80%,100%{transform:scale(2.6);opacity:0}}
@keyframes pl-spin{to{transform:rotate(360deg)}}
@keyframes pl-dash{to{stroke-dashoffset:-20}}
@keyframes pl-shimmer{from{background-position:200% 0}to{background-position:-200% 0}}
@keyframes pl-halo{0%,100%{opacity:.1}50%{opacity:.38}}
@keyframes pl-sweep{from{background-position:-40% 0}to{background-position:140% 0}}
@media (prefers-reduced-motion:reduce){.pl-root *,.pl-root *::before,.pl-root *::after,.pl-status *,.pl-status *::after{animation:none!important;transition:none!important}}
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
    ctx.registerMany([
      {
        id: 'status',
        area: STATUSBAR_AREAS.right,
        order: 131,
        render: () => h(StatusItem, null)
      },
      {
        id: PANE_ID,
        area: PANES_AREA,
        title: 'Pipeline',
        data: { placement: 'right', width: PANE_WIDTH },
        render: () => h(PipelinePane, null)
      }
    ])
  }
}
