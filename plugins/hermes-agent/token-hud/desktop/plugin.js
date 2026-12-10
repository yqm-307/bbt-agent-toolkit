/**
 * Token HUD — desktop half.
 *
 * Ring + TPS readout in the composer action row:
 *   ring fill  = session cache hit rate, center number = ceil(hit pct), max 100
 *   ring color = hit-rate tier: >=50 green, <50 yellow (none yet: neutral)
 *   TPS number color = tps tier: <30 red, 30–80 yellow, >80 green
 *   hover 0.5s opens the detail panel; click pins it; click outside closes.
 *
 * The panel is the SDK Popover (portal-rendered — the composer card is
 * overflow:hidden, an in-card absolute panel gets clipped). It stays MOUNTED
 * while open so re-hovering is instant: no refetch, no rebuild.
 *
 * Data: live `plugin.token-hud.stats.update` events + ctx.rest first paint;
 * host.state.focusedUsage is the degraded fallback.
 */
import { COMPOSER_AREAS, host, Popover, PopoverContent, PopoverTrigger, useValue } from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'
import { useEffect, useRef, useState } from 'react'

const ID = 'token-hud'
const EVENT = `plugin.${ID}.stats.update`
const MONO = 'ui-monospace,"SF Mono",Consolas,monospace'

let rest = null

function call(path, opts) {
  if (!rest) return Promise.reject(new Error('rest unavailable'))
  return rest(path, opts)
}

function tpsColor(v) {
  if (v == null) return 'var(--ui-text-quaternary)'
  return v < 30 ? '#f85149' : v < 80 ? '#d29922' : '#3fb950'
}

function hitColor(pct) {
  if (pct == null) return 'var(--ui-text-quaternary)'
  return pct >= 50 ? '#3fb950' : '#d29922'
}

function mega(tokens) {
  return (tokens / 1e6).toFixed(2)
}

// ---------------------------------------------------------------- state

function useHudData(sessionId) {
  const fallback = useValue(host.state.focusedUsage)
  const [snap, setSnap] = useState(null)

  useEffect(() => {
    let alive = true
    // Focus moved to another session: drop the previous snapshot NOW. Keeping
    // it until the next fetch lands would show session A's numbers while the
    // user looks at session B (and B may have no samples at all yet).
    setSnap(null)
    if (!sessionId) {
      // No focused session: nothing can be attributed — show the no-data
      // state rather than whichever session happened to be active last.
      return () => { alive = false }
    }
    const load = async () => {
      try {
        const res = await call(`/snapshot?session_id=${encodeURIComponent(sessionId)}`)
        if (!alive) return
        const snap = res && res.snapshot
        // Strict attribution on the REST channel too: the response must name
        // THIS session (no samples yet / pruned → clear, never stale data).
        if (snap && snap.session_id === sessionId) {
          setSnap(snap)
        } else {
          setSnap(null)
        }
      } catch { /* backend absent: fallback covers us */ }
    }
    load()
    const timer = window.setInterval(load, 5000)
    const off = host.onEvent(EVENT, (event) => {
      const payload = event && event.payload
      if (!payload || !alive) return
      // Strict session binding: a payload for another session must never
      // overwrite the focused one's numbers. `unknown` events belong to calls
      // the hook could not attribute — accepting them would leak a background
      // session's stats into the visible HUD.
      const cur = host.state.focusedSessionId.get()
      if (payload.session_id && payload.session_id === cur) {
        setSnap(payload)
      }
    })
    return () => {
      alive = false
      window.clearInterval(timer)
      if (typeof off === 'function') off()
    }
  }, [sessionId])

  const ctxInfo = fallback
    ? { context_max: fallback.context_max, context_used: fallback.context_used }
    : {}
  // Render-side attribution guard: even if a stale payload slips past the
  // channels, a snapshot naming another session is invisible here.
  if (snap && snap.session_id === sessionId) {
    return { ...snap, ...Object.fromEntries(Object.entries(ctxInfo).filter(([, v]) => v != null && snap.context_max == null)) }
  }
  if (fallback) {
    return {
      tps_core: fallback.avg_tps,
      cache_hit_pct: fallback.cache_hit_pct,
      input_tokens: fallback.input,
      output_tokens: fallback.output,
      total_tokens: fallback.total,
      llm_calls: fallback.calls,
      context_max: fallback.context_max,
      context_used: fallback.context_used,
      calls: [],
    }
  }
  return null
}

// Smooth-follow value with snap-on-first-data: the first time a real target
// arrives the value lands immediately (no cold crawl); later deltas animate
// with time constant tau. One permanent rAF loop per HUD instance.
function useSmooth(target, tau) {
  const ref = useRef({ shown: null, target: null })
  const [, force] = useState(0)
  ref.current.target = target

  useEffect(() => {
    let raf = 0
    let last = performance.now()
    const step = (now) => {
      const dt = Math.min((now - last) / 1000, 0.1)
      last = now
      const st = ref.current
      if (st.target != null) {
        if (st.shown == null) {
          st.shown = st.target // snap on first data
          force((n) => n + 1)
        } else {
          const next = st.shown + (st.target - st.shown) * Math.min(dt / tau, 1)
          if (Math.abs(next - st.shown) > 0.005) {
            st.shown = next
            force((n) => n + 1)
          }
        }
      }
      raf = requestAnimationFrame(step)
    }
    raf = requestAnimationFrame(step)
    return () => cancelAnimationFrame(raf)
  }, [tau])

  return ref.current.shown
}

// ---------------------------------------------------------------- pieces

function Ring({ hitPct, color }) {
  const CIRC = 2 * Math.PI * 11
  const frac = Math.min((hitPct ?? 0) / 100, 1)
  return jsxs('div', {
    role: 'button',
    'aria-label': 'token stats',
    style: { position: 'relative', width: 28, height: 28, cursor: 'pointer', flexShrink: 0 },
    children: [
      jsxs('svg', {
        width: 28, height: 28, viewBox: '0 0 28 28',
        style: { display: 'block', position: 'absolute', inset: 0 },
        children: [
          jsx('circle', { cx: 14, cy: 14, r: 11, fill: 'none', stroke: 'var(--ui-stroke-secondary)', strokeWidth: 2.5 }),
          jsx('circle', {
            cx: 14, cy: 14, r: 11, fill: 'none', stroke: color, strokeWidth: 2.5,
            strokeDasharray: CIRC.toFixed(1),
            strokeDashoffset: (CIRC * (1 - frac)).toFixed(2),
            transform: 'rotate(-90 14 14)', strokeLinecap: 'round',
            style: { transition: 'stroke-dashoffset .8s cubic-bezier(.22,1,.36,1), stroke .5s' },
          }),
        ],
      }),
      jsx('span', {
        style: {
          position: 'absolute', inset: 0, display: 'flex', alignItems: 'center', justifyContent: 'center',
          fontFamily: MONO, fontSize: 8.5, fontWeight: 500, color: 'var(--ui-text-secondary)',
          pointerEvents: 'none', letterSpacing: '-0.2px',
        },
        children: hitPct == null ? '–' : String(Math.min(Math.ceil(hitPct), 100)),
      }),
    ],
  })
}

function BarRow({ name, frac, color, val }) {
  return jsxs('div', {
    style: { display: 'grid', gridTemplateColumns: '72px 1fr 56px', alignItems: 'center', gap: 8, margin: '4px 0' },
    children: [
      jsx('span', { style: { fontSize: 10.5, opacity: 0.55, whiteSpace: 'nowrap' }, children: name }),
      jsx('div', {
        style: { height: 5, background: 'var(--ui-stroke-secondary)', borderRadius: 3, overflow: 'hidden', opacity: 0.9 },
        children: jsx('div', {
          style: {
            height: '100%', width: `${Math.max(Math.min(frac, 1), 0) * 100}%`, background: color,
            borderRadius: 3, transition: 'width .8s cubic-bezier(.22,1,.36,1), background .5s',
          },
        }),
      }),
      jsx('span', {
        style: { textAlign: 'right', fontSize: 10.5, fontWeight: 500, fontFamily: MONO, fontVariantNumeric: 'tabular-nums', opacity: 0.85, whiteSpace: 'nowrap' },
        children: val,
      }),
    ],
  })
}

function Spark({ calls }) {
  const rows = (calls || []).slice(-24)
  if (!rows.length) {
    return jsx('div', { style: { fontSize: 10.5, opacity: 0.4, padding: '4px 0' }, children: '等待更多调用样本' })
  }
  return jsx('div', {
    style: { display: 'flex', alignItems: 'flex-end', gap: 1.5, height: 22, marginTop: 2 },
    children: rows.map((c, i) => {
      const v = c && typeof c.tps === 'number' ? c.tps : null
      // null = unmeasurable (fully buffered / below evidence floor): a dim
      // stub, not a red zero — it is missing data, not a slow call.
      return jsx('i', {
        style: {
          flex: 1, borderRadius: 1, minHeight: 2,
          height: v === null ? '12%' : `${Math.max(Math.min(v / 150, 1) * 100, 4)}%`,
          background: v === null ? 'rgba(140,140,140,.25)' : tpsColor(v),
          transition: 'height 1s cubic-bezier(.22,1,.36,1), background .6s',
        },
      }, i)
    }),
  })
}

// Merged context-window bar: one progress bar whose colored segments are the
// token composition of the most recent call, blank tail = free window, dashed
// line = compression trigger. The legend row below names the colors.
function ContextBar({ snap }) {
  const last = snap && snap.last_call
  const max = snap && snap.context_max
  if (!last || !max) {
    return jsx('div', { style: { fontSize: 10.5, opacity: 0.4, padding: '4px 0' }, children: '等待第一次 LLM 调用…' })
  }
  const segs = [
    ['cache read', last.cache_read || 0, '#3fb950'],
    ['input 新输入', last.input || 0, '#58a6ff'],
    ['cache write', last.cache_write || 0, '#bc8cff'],
    ['output', last.output || 0, '#d29922'],
  ]
  const used = segs.reduce((sum, [, n]) => sum + n, 0)
  const th = snap.compression_threshold
  let markPct = null
  if (th && th.ratio) {
    let mark = th.ratio * max
    if (th.cap_tokens) mark = Math.min(mark, th.cap_tokens)
    markPct = Math.max(0, Math.min(mark / max, 1)) * 100
  }
  const usedPct = Math.min(used / max, 1) * 100
  return jsxs('div', {
    children: [
      jsxs('div', {
        style: { position: 'relative', height: 14 },
        children: [
          jsx('div', {
            style: {
              position: 'absolute', top: 4, left: 0, right: 0, height: 7,
              background: 'var(--ui-stroke-secondary)', borderRadius: 4, overflow: 'hidden',
              display: 'flex', opacity: 0.95,
            },
            children: segs.map(([name, count, color], i) =>
              jsx('div', {
                style: {
                  width: `${Math.max(0, Math.min(count / max, 1)) * 100}%`,
                  background: color, height: '100%',
                  transition: 'width .8s cubic-bezier(.22,1,.36,1)',
                },
              }, i)
            ),
          }),
          markPct != null && jsx('div', {
            style: {
              position: 'absolute', top: 1, bottom: 1, left: `${markPct}%`,
              borderLeft: '1.5px dashed rgba(255,255,255,0.55)',
              pointerEvents: 'none',
            },
          }),
        ],
      }),
      jsxs('div', {
        style: { display: 'flex', flexWrap: 'wrap', gap: '2px 10px', marginTop: 5, fontSize: 10, opacity: 0.8 },
        children: [
          ...segs.map(([name, count, color], i) =>
            jsxs('span', {
              style: { display: 'inline-flex', alignItems: 'center', gap: 4, whiteSpace: 'nowrap' },
              children: [
                jsx('i', { style: { width: 7, height: 7, borderRadius: 2, background: color, display: 'inline-block' } }),
                jsx('span', { children: `${name} ${used > 0 ? Math.round((count / used) * 100) : 0}%` }),
              ],
            }, i)
          ),
          jsx('span', { style: { opacity: 0.55, whiteSpace: 'nowrap' }, children: `占用 ${(used / 1000).toFixed(0)}K/${(max / 1000).toFixed(0)}K (${Math.round(usedPct)}%)` }),
          markPct != null && jsx('span', { style: { opacity: 0.55, whiteSpace: 'nowrap' }, children: `┊虚线=压缩阈值(配置估算) ${Math.round(markPct)}%` }),
        ],
      }),
    ],
  })
}

function Stat({ k, v, unit }) {
  return jsxs('div', {
    children: [
      jsx('div', { style: { fontSize: 10, opacity: 0.48, marginBottom: 1 }, children: k }),
      jsxs('div', {
        style: { fontFamily: MONO, fontSize: 14, fontWeight: 500, letterSpacing: '-0.01em' },
        children: [v, unit ? jsx('small', { style: { fontSize: 10, fontWeight: 400, opacity: 0.5 }, children: ` ${unit}` }) : null],
      }),
    ],
  })
}

function Panel({ snap, pinned }) {
  if (!snap) {
    return jsx('div', { style: { fontSize: 11, opacity: 0.5 }, children: '等待第一次 LLM 调用…' })
  }
  const cacheTotal = (snap.cache_read_tokens || 0) + (snap.cache_write_tokens || 0)
  const total = snap.total_tokens || 0
  const hit = snap.cache_hit_pct
  return jsxs('div', {
    style: { fontSize: 12 },
    children: [
      jsx('span', {
        style: { position: 'absolute', top: 11, right: 13, fontSize: 9.5, opacity: 0.35 },
        children: pinned ? '已锁定 · 点击环或空白收起' : '悬停展开 · 点击锁定',
      }),
      jsxs('div', {
        style: { display: 'grid', gridTemplateColumns: 'repeat(3,1fr)', gap: '8px 14px', marginBottom: 11 },
        children: [
          jsx(Stat, { k: '总消耗', v: mega(total), unit: 'M' }, 'total'),
          jsx(Stat, { k: 'LLM 调用', v: String(snap.llm_calls ?? '–') }, 'calls'),
          jsx(Stat, { k: '会话时长', v: snap.duration_ms ? (snap.duration_ms / 3600000).toFixed(1) : '–', unit: 'h' }, 'dur'),
          jsx(Stat, { k: '输入 input', v: mega(snap.input_tokens || 0), unit: 'M' }, 'in'),
          jsx(Stat, { k: '输出 output', v: mega(snap.output_tokens || 0), unit: 'M' }, 'out'),
          jsx(Stat, { k: '缓存 cache', v: mega(cacheTotal), unit: 'M' }, 'cache'),
        ],
      }),
      jsx('h4', { style: { margin: '0 0 6px', fontSize: 10, fontWeight: 500, opacity: 0.45, letterSpacing: '.06em' }, children: '性能水位' }),
      jsx(BarRow, { name: 'TPS 近10轮', frac: (snap.tps_core || 0) / 150, color: tpsColor(snap.tps_core), val: snap.tps_core != null ? `${snap.tps_core.toFixed(1)}/s` : '–' }),
      jsx(BarRow, { name: 'TTFT 中位', frac: (snap.ttft_ms || 0) / 5000, color: '#58a6ff', val: snap.ttft_ms != null ? `${(snap.ttft_ms / 1000).toFixed(1)}s` : '–' }),
      jsx(BarRow, { name: '缓存命中率', frac: (hit || 0) / 100, color: hitColor(hit), val: hit != null ? `${Math.round(hit)}%` : '–' }),
      jsx('h4', { style: { margin: '10px 0 6px', fontSize: 10, fontWeight: 500, opacity: 0.45, letterSpacing: '.06em' }, children: 'TPS 趋势' }),
      jsx(Spark, { calls: snap.calls }),
      jsx('h4', { style: { margin: '10px 0 6px', fontSize: 10, fontWeight: 500, opacity: 0.45, letterSpacing: '.06em' }, children: '上下文窗口' }),
      jsx(ContextBar, { snap }),
      jsx('div', {
        style: { opacity: 0.4, fontSize: 9.5, marginTop: 8, lineHeight: 1.55 },
        children: `tps = Σout÷Σ(时长−ttft)（近10次）· ttft = 首chunk−请求发出 · 命中率 = cache_read÷(cache_read+input) · 缓存合计含读 ${mega(snap.cache_read_tokens || 0)}M 写 ${mega(snap.cache_write_tokens || 0)}M · 中断不计`,
      }),
    ],
  })
}

// ---------------------------------------------------------------- main

// The whole HUD is keyed by session id: switching focus REMOUNTS every state
// holder (snapshots, smoothing refs, timers) in one atomic step, so nothing —
// not the ring, not the TPS readout, not a pending timer — can carry a number
// from the previous session into the new one. With no focused session the HUD
// does not mount at all.
function Hud() {
  const sessionId = useValue(host.state.focusedSessionId)
  if (!sessionId) return null
  return jsx(HudSession, { sessionId }, sessionId)
}

function HudSession({ sessionId }) {
  const snap = useHudData(sessionId)
  const smoothTps = useSmooth(snap && snap.tps_core != null ? snap.tps_core : null, 1.2)
  const smoothHit = useSmooth(snap && snap.cache_hit_pct != null ? snap.cache_hit_pct : null, 2.0)
  const [open, setOpen] = useState(false)
  const [pinned, setPinned] = useState(false)
  const timers = useRef({ open: 0, close: 0 })
  const interact = useRef({ panel: false })

  const scheduleOpen = () => {
    window.clearTimeout(timers.current.close)
    window.clearTimeout(timers.current.open)
    timers.current.open = window.setTimeout(() => setOpen(true), 500)
  }
  const scheduleClose = () => {
    window.clearTimeout(timers.current.open)
    window.clearTimeout(timers.current.close)
    timers.current.close = window.setTimeout(() => {
      if (!pinned && !interact.current.panel) setOpen(false)
    }, 250)
  }
  const cancelClose = () => window.clearTimeout(timers.current.close)

  // Timestamp of the last click on the ring. Radix funnels trigger clicks AND
  // outside-dismiss into the same onOpenChange — the timestamp is how we tell
  // "user clicked the ring" apart from "user clicked elsewhere".
  const clickTs = useRef(0)

  const onPopoverChange = (next) => {
    const fromTrigger = Date.now() - clickTs.current < 300
    if (next) {
      // only reachable by clicking the ring while closed: that click pins
      setOpen(true)
      setPinned(true)
    } else if (fromTrigger && !pinned) {
      // hover-opened, now clicked: the click means "pin", stay open
      setPinned(true)
    } else {
      // click while pinned, outside click, or escape
      setOpen(false)
      setPinned(false)
    }
  }

  useEffect(() => () => {
    window.clearTimeout(timers.current.open)
    window.clearTimeout(timers.current.close)
  }, [])

  const hasTps = snap && snap.tps_core != null && smoothTps != null
  const hasHit = snap && snap.cache_hit_pct != null
  const ringColor = hitColor(hasHit ? smoothHit : null)
  const tpsCol = hasTps ? tpsColor(smoothTps) : 'var(--ui-text-quaternary)'

  return jsxs('div', {
    style: { display: 'flex', alignItems: 'center', gap: 10, fontVariantNumeric: 'tabular-nums' },
    children: [
      jsxs(Popover, {
        open,
        onOpenChange: onPopoverChange,
        children: [
          jsx(PopoverTrigger, {
            asChild: true,
            children: jsx('span', {
              onMouseEnter: scheduleOpen,
              onMouseLeave: scheduleClose,
              onClickCapture: () => { clickTs.current = Date.now() },
              style: { display: 'inline-flex' },
              children: jsx(Ring, { hitPct: hasHit ? smoothHit : null, color: ringColor }),
            }),
          }),
          jsx(PopoverContent, {
            side: 'top',
            align: 'end',
            className: 'w-[400px] p-0',
            onOpenAutoFocus: (e) => e.preventDefault(),
            onMouseEnter: () => { interact.current.panel = true; cancelClose() },
            onMouseLeave: () => { interact.current.panel = false; scheduleClose() },
            children: jsx('div', {
              style: { padding: '13px 15px 11px', position: 'relative' },
              children: jsx(Panel, { snap, pinned }),
            }),
          }),
        ],
      }),
      jsxs('span', {
        style: { fontFamily: MONO, fontSize: 12, fontWeight: 500, minWidth: 64, display: 'inline-block' },
        children: [
          jsx('b', { style: { color: tpsCol, fontWeight: 600, transition: 'color .3s' }, children: hasTps ? smoothTps.toFixed(1) : '–' }),
          jsx('small', { style: { opacity: 0.5, fontWeight: 400, marginLeft: 1 }, children: ' t/s' }),
        ],
      }),
    ],
  })
}

export default {
  id: ID,
  name: 'Token HUD',
  description: 'Live cache hit rate, TPS, TTFT and token breakdown in the composer bar.',
  register(ctx) {
    rest = ctx.rest ? (typeof ctx.rest === 'function' ? ctx.rest.bind(ctx) : ctx.rest) : null
    ctx.register({
      id: 'composer-hud',
      area: COMPOSER_AREAS.actions,
      order: -100,
      render: () => jsx(Hud, {}),
    })
  },
}
