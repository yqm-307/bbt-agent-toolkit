import {
  atom, COMPOSER_AREAS, host, Popover, PopoverContent, PopoverTrigger, useQuery, useValue,
} from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'
import { useEffect, useRef, useState } from 'react'

const ID = 'token-hud'
const EVENT = `plugin.${ID}.stats.update`
const EMPTY = atom(null)
const MUTED = 'var(--ui-text-secondary)'
const TRACK = 'var(--ui-stroke-secondary)'
const ACCENT = 'var(--ui-accent, var(--primary))'

function tpsColor(v) {
  if (v == null) return 'var(--ui-text-quaternary)'
  const hue = v < 30 ? 'red' : v < 80 ? 'yellow' : 'green'
  return `color-mix(in srgb, var(--ui-${hue}, currentColor) 70%, currentColor)`
}

function formatTokens(n) {
  if (n >= 1e6) return `${(n / 1e6).toFixed(2)}M`
  if (n >= 1e3) return `${(n / 1e3).toFixed(1)}K`
  return String(n)
}

function formatDuration(ms) {
  if (ms == null) return '–'
  if (ms >= 3_600_000) return `${(ms / 3_600_000).toFixed(1)}h`
  if (ms >= 60_000) return `${(ms / 60_000).toFixed(1)}m`
  return `${(ms / 1000).toFixed(1)}s`
}

function useHudData({ rest, sessionId, profile, connectionId, canRead }) {
  const enabled = canRead && typeof rest === 'function'
  const { data, refetch, isPending, isError } = useQuery({
    queryKey: [ID, connectionId, profile, sessionId],
    enabled,
    queryFn: async () => {
      const params = new URLSearchParams({ session_id: sessionId })
      if (profile) params.set('profile', profile)
      const result = await rest(`/snapshot?${params}`, { timeoutMs: 5000 })
      const snap = result?.snapshot
      if (result?.ok !== true || (snap !== null && snap?.session_id !== sessionId)) {
        throw new Error('Invalid Token HUD snapshot')
      }
      return snap
    },
    staleTime: 5000,
    refetchInterval: 5000,
    retry: false,
  })
  useEffect(() => {
    if (!enabled) return
    return host.onEvent(EVENT, ({ payload, profile: sourceProfile, connectionId: sourceConnection }) => {
      if (payload?.session_id === sessionId && (!sourceProfile || sourceProfile === profile)
          && (!sourceConnection || !connectionId || sourceConnection === connectionId)) {
        // HTTP is the only snapshot source; don't race a cached REST result
        // against numbers delivered over a different process's event stream.
        void refetch({ cancelRefetch: false })
      }
    })
  }, [enabled, sessionId, profile, connectionId, refetch])
  return {
    snap: enabled ? data : null,
    unavailable: !enabled || isError,
    loading: enabled && isPending,
  }
}

function clampPct(pct) {
  return Math.max(0, Math.min(pct, 100))
}

function useContextBreakdown({ canReadContext, sessionId, profile, connectionId }, usage) {
  const state = host.state
  const runtimeId = useValue(state.focusedSessionId ?? EMPTY)
  const busy = useValue(state.busy ?? EMPTY)
  const gateway = useValue(state.gateway ?? EMPTY)
  const focused = canReadContext && Boolean(runtimeId)
  const enabled = focused && gateway === 'open' && !busy
  const { data, fetchStatus, isSuccess } = useQuery({
    queryKey: [ID, 'context', connectionId, profile, sessionId, runtimeId, usage?.calls, usage?.compressions],
    enabled,
    queryFn: async () => {
      // host.request resolves the active socket when called, including on refetch.
      if (state.connectionId?.get() !== connectionId || state.profile?.get() !== profile
          || state.focusedSessionId.get() !== runtimeId || state.focusedStoredSessionId.get() !== sessionId) {
        throw new Error('Token HUD context scope changed')
      }
      const result = await host.request('session.context_breakdown', { session_id: runtimeId, profile }, 5000)
      const { context_max, context_used, context_estimated, categories } = result
      return { context_max, context_used, context_estimated, categories }
    },
    staleTime: 0,
    retry: false,
  })
  return {
    breakdown: enabled && isSuccess && fetchStatus === 'idle' ? data : null,
    liveUsage: focused ? usage : null,
  }
}

function getContextWindow(reading, threshold) {
  const { context_max: max, context_used: used, context_estimated: estimated } = reading ?? {}
  if (!Number.isFinite(used) || used < 0 || !Number.isFinite(max) || max <= 0) return null
  const marker = threshold?.ratio > 0
    ? clampPct(Math.min(threshold.ratio, (threshold.cap_tokens ?? Infinity) / max) * 100)
    : null
  return { used, max, pct: clampPct(used / max * 100), estimated, marker }
}

function Ring({ hit, context }) {
  const circle = { cx: 12, cy: 12, r: 10, fill: 'none', strokeWidth: 2 }
  return jsxs('svg', {
    width: 24, height: 24, viewBox: '0 0 24 24', 'aria-hidden': true,
    style: { display: 'block' },
    children: [
      jsx('circle', { ...circle, stroke: TRACK }),
      context?.pct > 0 && jsx('circle', {
        ...circle,
        stroke: ACCENT, pathLength: 100, strokeDasharray: 100, strokeDashoffset: 100 - context.pct,
        transform: 'rotate(-90 12 12)', strokeLinecap: 'round',
        style: { transition: 'stroke-dashoffset .25s ease-out' },
      }),
      jsx('text', {
        x: 12, y: 12, textAnchor: 'middle', dominantBaseline: 'central', fill: 'currentColor',
        style: { fontSize: 9.5, fontWeight: 600 },
        children: hit ?? '–',
      }),
    ],
  })
}

function ContextBar({ context, categories }) {
  let systemTokens = 0
  let conversation
  for (const category of categories ?? []) {
    if (category.id === 'conversation') conversation = category
    else systemTokens += category.tokens
  }
  const segments = []
  if (systemTokens > 0) {
    segments.push({ id: 'system', label: '系统上下文', tokens: systemTokens, color: `var(--ui-purple, ${ACCENT})` })
  }
  if (conversation) segments.push({ ...conversation, label: '对话历史' })
  const segmentTotal = systemTokens + (conversation?.tokens ?? 0)
  const tokensLabel = context
    ? `${context.estimated ? '≈' : ''}${formatTokens(context.used)} / ${formatTokens(context.max)}`
    : '–'
  const percentLabel = context ? `${Math.round(context.pct)}%` : null
  return jsxs('div', {
    style: { paddingTop: 6, borderTop: `1px solid ${TRACK}` },
    children: [
      jsxs('div', {
        style: { display: 'flex', alignItems: 'baseline', justifyContent: 'space-between', gap: '2px 8px', flexWrap: 'wrap' },
        children: [
          jsx('strong', { style: { fontSize: 12, lineHeight: '16px', fontWeight: 600 }, children: '上下文窗口' }),
          jsxs('span', {
            style: { whiteSpace: 'nowrap' },
            children: [
              jsx('span', { style: { color: MUTED }, children: tokensLabel }),
              percentLabel && jsx('strong', { style: { fontWeight: 600 }, children: ` · ${percentLabel}` }),
            ],
          }),
        ],
      }),
      context && jsxs('div', {
        style: { position: 'relative', marginTop: 4 },
        children: [
          jsx('div', {
            role: 'meter', 'aria-label': '上下文窗口占用', 'aria-valuemin': 0, 'aria-valuemax': 100,
            'aria-valuenow': Math.round(context.pct), 'aria-valuetext': `${tokensLabel} · ${percentLabel}`,
            style: { display: 'flex', height: 5, borderRadius: 3, overflow: 'hidden', background: TRACK },
            children: jsx('div', {
              style: { display: 'flex', width: `${context.pct}%`, backgroundColor: segmentTotal ? 'transparent' : ACCENT },
              children: segmentTotal > 0 && segments.map(({ id, tokens, color }) => jsx('span', {
                style: { width: `${tokens / segmentTotal * 100}%`, backgroundColor: color },
              }, id)),
            }),
          }),
          context.marker != null && jsx('span', {
            title: `压缩阈值（估算）${Math.round(context.marker)}%`,
            style: {
              position: 'absolute', top: -2, bottom: -2, left: `${context.marker}%`,
              borderLeft: `1px dashed ${MUTED}`,
            },
          }),
        ],
      }),
      segments.length > 0 && jsx('div', {
        title: '系统上下文包括系统提示词、工具定义、规则、技能索引和注入记忆等。分项为估算。',
        style: { display: 'flex', flexWrap: 'wrap', justifyContent: 'space-between', gap: '2px 10px', marginTop: 4, color: MUTED },
        children: segments.map(({ id, label, tokens, color }) => jsxs('span', {
          style: { display: 'inline-flex', alignItems: 'center', gap: 4, whiteSpace: 'nowrap' },
          children: [jsx('i', { style: { width: 6, height: 6, borderRadius: 1, backgroundColor: color } }),
            `${label} ≈${formatTokens(tokens)}`],
        }, id)),
      }),
    ],
  })
}

function StatGrid({ items }) {
  return jsx('dl', {
    style: { display: 'grid', gridTemplateColumns: 'repeat(4, minmax(0, 1fr))', gap: '6px 8px', margin: 0 },
    children: items.map(([label, value, span]) => jsxs('div', {
      style: { minWidth: 0, gridColumn: span ? `span ${span}` : undefined },
      children: [
        jsx('dt', { style: { color: MUTED }, children: label }),
        jsx('dd', {
          style: { margin: 0, fontSize: 14, lineHeight: '16px', fontWeight: 600, whiteSpace: 'nowrap',
            overflow: 'hidden', textOverflow: 'ellipsis' },
          title: String(value), children: value,
        }),
      ],
    }, label)),
  })
}

function Panel({ snap, context, categories, loading, unavailable }) {
  const hasStats = Boolean(snap?.llm_calls)
  const text = loading ? '正在读取会话统计…' : unavailable ? '会话统计暂不可用' : '暂无本会话的调用记录'
  return jsxs('div', {
    style: { display: 'grid', gap: 6 },
    children: [
      !hasStats && jsx('span', { style: { color: MUTED }, children: text }),
      hasStats && jsx(StatGrid, { items: [
        ['总消耗', formatTokens(snap.total_tokens)],
        ['输入', formatTokens(snap.input_tokens)],
        ['输出', formatTokens(snap.output_tokens)],
        ['缓存', formatTokens(snap.cache_read_tokens + snap.cache_write_tokens)],
        ['LLM 调用', snap.llm_calls],
        ['会话时长', formatDuration(snap.duration_ms)],
        ['首 Token 中位', formatDuration(snap.ttft_ms), 2],
      ] }),
      (hasStats || context || categories?.length > 0) && jsx(ContextBar, { context, categories }),
    ],
  })
}

function Hud({ rest }) {
  const state = host.state
  const sessionId = useValue(state.focusedStoredSessionId ?? EMPTY)
  const connectionId = useValue(state.connectionId ?? EMPTY)
  const owner = useValue(state.focusedSessionOwner ?? EMPTY)
  const activeProfile = useValue(state.profile ?? EMPTY)
  const focusedProfile = useValue(state.focusedSessionProfile ?? state.profile ?? EMPTY)
  if (!sessionId) return null
  // ctx.rest uses the active connection. Local session rows can lack an
  // owner stamp; in that case only read within the active profile.
  const canRead = owner ? owner.connectionId === connectionId : focusedProfile === activeProfile
  const profile = owner?.profile ?? focusedProfile
  const canReadContext = canRead && profile === activeProfile
  return jsx(HudSession, { rest, sessionId, profile, connectionId, canRead, canReadContext }, JSON.stringify([connectionId, profile, sessionId]))
}

function HudSession(props) {
  const data = useHudData(props)
  const { snap } = data
  const usage = useValue(host.state.focusedUsage ?? EMPTY)
  const { breakdown, liveUsage } = useContextBreakdown(props, usage)
  const threshold = snap?.compression_threshold
  const context = getContextWindow(breakdown, threshold) ?? getContextWindow(liveUsage, threshold)
  const hit = snap?.cache_hit_pct == null ? null : Math.ceil(clampPct(snap.cache_hit_pct))
  const tps = snap?.tps_core
  const [open, setOpen] = useState(false)
  const [pinned, setPinned] = useState(false)
  const hoverTimer = useRef(0)
  const cancelHover = () => window.clearTimeout(hoverTimer.current)
  useEffect(() => () => window.clearTimeout(hoverTimer.current), [])

  const dismiss = () => {
    cancelHover()
    setOpen(false)
    setPinned(false)
  }
  const scheduleClose = () => {
    cancelHover()
    if (!pinned) hoverTimer.current = window.setTimeout(() => setOpen(false), 250)
  }
  const ringLabel = `缓存命中率 ${hit == null ? '未知' : `${hit}%`}，上下文占用 ${context ? `${context.estimated ? '约 ' : ''}${Math.round(context.pct)}%` : '未知'}`

  return jsxs('div', {
    style: { display: 'flex', alignItems: 'center', gap: 6, fontVariantNumeric: 'tabular-nums' },
    children: [
      jsxs(Popover, {
        open,
        onOpenChange: (next) => { if (!next) dismiss() },
        children: [
          jsx(PopoverTrigger, {
            asChild: true,
            children: jsx('button', {
              type: 'button', 'aria-label': `会话统计：${ringLabel}`, title: ringLabel,
              style: { display: 'inline-flex', padding: 0, border: 0, background: 'none', cursor: 'pointer', borderRadius: '50%' },
              onMouseEnter: () => {
                cancelHover()
                if (!open) hoverTimer.current = window.setTimeout(() => setOpen(true), 500)
              },
              onMouseLeave: scheduleClose,
              onClick: (event) => {
                // Radix normally toggles on click. Here a click on a
                // hover-opened panel pins it instead of closing it.
                event.preventDefault()
                cancelHover()
                if (pinned) dismiss()
                else {
                  setPinned(true)
                  setOpen(true)
                }
              },
              children: jsx(Ring, { hit, context }),
            }),
          }),
          jsx(PopoverContent, {
            side: 'top',
            align: 'end',
            'aria-label': '会话统计详情',
            style: { width: 'min(288px, calc(100vw - 24px))', padding: '8px 10px', fontSize: 11,
              lineHeight: '14px', fontVariantNumeric: 'tabular-nums' },
            onOpenAutoFocus: (e) => e.preventDefault(),
            onMouseEnter: cancelHover,
            onMouseLeave: scheduleClose,
            children: jsx(Panel, { ...data, context, categories: breakdown?.categories }),
          }),
        ],
      }),
      jsxs('span', {
        style: { display: 'inline-flex', alignItems: 'baseline', gap: 3, fontSize: 12, lineHeight: 1 },
        children: [
          jsx('b', { style: { color: tpsColor(tps), fontWeight: 600 }, children: tps?.toFixed(1) ?? '–' }),
          jsx('small', { style: { fontSize: 10, color: MUTED }, children: 't/s' }),
        ],
      }),
    ],
  })
}

export default {
  id: ID,
  name: 'Token HUD',
  description: 'Session context occupancy, cache hit rate and TPS in the composer bar.',
  register(ctx) {
    const rest = ctx.rest?.bind(ctx)
    ctx.register({
      id: 'composer-hud',
      area: COMPOSER_AREAS.actions,
      order: -100,
      render: () => jsx(Hud, { rest }),
    })
  },
}
