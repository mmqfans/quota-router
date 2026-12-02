/**
 * Hermes Desktop plugin for quota-router.
 *
 * Adds:
 *  - Left sidebar navigation item ("Quota Router")
 *  - Dedicated in-app Console page (/quota-router) embedding /_dashboard
 *  - Bottom status-bar live indicator chip (one-click jump to console)
 *  - Command Palette entry (Cmd/Ctrl+K -> "Open Quota Router Console")
 *  - Settings -> Plugins -> Quota Router page with one-click Open buttons
 *
 * Pure ESM runtime plugin (zero build step) using @hermes/plugin-sdk.
 * Visual style aligned with Stitch "Quota Router Telemetry Dark" design system.
 */

import {
  atom,
  Button,
  cn,
  Codicon,
  host,
  Input,
  ListRow,
  PALETTE_AREA,
  ROUTES_AREA,
  SIDEBAR_NAV_AREA,
  STATUSBAR_AREAS,
  StatusDot,
  Tip,
  ToggleRow,
  useValue
} from '@hermes/plugin-sdk'
import { useEffect, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const DEFAULT_BASE_URL = 'http://localhost:41580'
const DEFAULTS = {
  baseUrl: DEFAULT_BASE_URL,
  showStatusChip: true
}

function normalizeBaseUrl(raw) {
  const trimmed = String(raw || '').trim().replace(/\/+$/, '')
  if (!trimmed) {
    return DEFAULT_BASE_URL
  }
  if (/^https?:\/\//i.test(trimmed)) {
    return trimmed
  }
  return `http://${trimmed}`
}

async function probeReadyz(baseUrl) {
  const controller = typeof AbortController !== 'undefined' ? new AbortController() : null
  const timer = controller ? globalThis.setTimeout(() => controller.abort(), 2000) : null
  try {
    const res = await fetch(`${normalizeBaseUrl(baseUrl)}/readyz`, {
      cache: 'no-store',
      signal: controller ? controller.signal : undefined
    })
    if (!res.ok) {
      return { online: false, version: null }
    }
    const data = await res.json().catch(() => ({}))
    return { online: Boolean(data?.ready ?? true), version: data?.version ?? null }
  } catch {
    return { online: false, version: null }
  } finally {
    if (timer !== null) {
      globalThis.clearTimeout(timer)
    }
  }
}

function StatusChip({ prefs, health }) {
  const { showStatusChip } = useValue(prefs)
  const { online, version } = useValue(health)

  if (!showStatusChip) {
    return null
  }

  const tip = online
    ? `Quota Router online${version ? ` (v${version})` : ''} — click to open console`
    : 'Quota Router offline — click to open console & start guide'

  return jsx(Tip, {
    label: tip,
    children: jsxs('button', {
      className: cn(
        'inline-flex h-full items-center gap-1.5 rounded-none px-2 font-mono text-[0.6875rem] transition-colors',
        online
          ? 'text-emerald-400 hover:bg-(--chrome-action-hover)'
          : 'text-amber-400 hover:bg-(--chrome-action-hover)'
      ),
      onClick: () => host.navigate('/quota-router'),
      type: 'button',
      children: [
        jsx(StatusDot, { tone: online ? 'ok' : 'warn' }),
        jsx('span', { children: 'Quota' })
      ]
    })
  })
}

function ConsolePage({ ctx, prefs, health, checkNow }) {
  const { baseUrl } = useValue(prefs)
  const { online, version } = useValue(health)
  const [reloadNonce, setReloadNonce] = useState(0)
  const [copied, setCopied] = useState(false)

  const normalized = normalizeBaseUrl(baseUrl)
  const dashboardUrl = `${normalized}/_dashboard`

  useEffect(() => {
    void checkNow()
  }, [normalized])

  const handleCopyStart = async () => {
    const ok = await ctx.os.writeClipboard('qrouter start')
    if (ok) {
      setCopied(true)
      ctx.setTimeout(() => setCopied(false), 1800)
    }
  }

  return jsxs('div', {
    className: 'flex h-full w-full flex-col bg-[#090D16] text-slate-200',
    children: [
      jsxs('div', {
        className:
          'flex h-10 shrink-0 items-center justify-between gap-3 border-b border-white/[0.08] bg-[#0B101B] px-4 text-xs',
        children: [
          jsxs('div', {
            className: 'flex min-w-0 items-center gap-2.5',
            children: [
              jsx(StatusDot, { tone: online ? 'ok' : 'warn' }),
              jsx('span', {
                className: 'whitespace-nowrap font-semibold tracking-tight text-slate-100',
                children: 'Quota Router Console'
              }),
              version
                ? jsx('span', {
                    className:
                      'rounded border border-white/[0.08] bg-white/[0.05] px-1.5 py-0.5 font-mono text-[10px] text-slate-400',
                    children: `v${version}`
                  })
                : null,
              !online
                ? jsx('span', {
                    className: 'font-mono text-[11px] font-medium text-amber-400',
                    children: 'Offline'
                  })
                : null,
              jsx('span', {
                className:
                  'hidden truncate rounded border border-white/[0.06] bg-[#0A0F1A] px-2 py-0.5 font-mono text-[11px] text-slate-400 sm:inline-block',
                children: dashboardUrl
              })
            ]
          }),
          jsxs('div', {
            className: 'flex shrink-0 items-center gap-2',
            children: [
              jsx(Button, {
                onClick: () => {
                  void checkNow()
                  setReloadNonce(n => n + 1)
                },
                size: 'sm',
                variant: 'outline',
                children: '刷新'
              }),
              jsx(Button, {
                onClick: () => void ctx.os.openExternal(dashboardUrl),
                size: 'sm',
                variant: 'secondary',
                children: '浏览器打开'
              })
            ]
          })
        ]
      }),
      online
        ? jsx('iframe', {
            key: `${dashboardUrl}#${reloadNonce}`,
            className: 'h-full w-full flex-1 border-0 bg-[#090D16]',
            src: dashboardUrl,
            title: 'Quota Router Console'
          })
        : jsx('div', {
            className: 'flex flex-1 items-center justify-center p-8',
            children: jsxs('div', {
              className:
                'flex w-full max-w-[500px] flex-col items-center gap-5 rounded-xl border border-white/[0.08] bg-[#111827] p-8 text-center shadow-lg',
              children: [
                jsx('div', {
                  className:
                    'flex h-12 w-12 items-center justify-center rounded-xl border border-amber-500/30 bg-amber-500/10 text-amber-400',
                  children: jsx(Codicon, { name: 'pulse', size: '1.5rem' })
                }),
                jsxs('div', {
                  className: 'space-y-2',
                  children: [
                    jsx('h2', {
                      className: 'text-base font-semibold tracking-tight text-slate-50',
                      children: 'Quota Router 本地代理尚未启动'
                    }),
                    jsx('p', {
                      className: 'mx-auto max-w-sm text-xs leading-relaxed text-slate-400',
                      children:
                        '在终端中启动本地代理后，此页面将自动连接并加载实时额度与模型推荐控制台。'
                    })
                  ]
                }),
                jsxs('div', {
                  className:
                    'flex w-full max-w-sm items-center justify-between gap-3 rounded-lg border border-white/[0.08] bg-[#0A0F1A] px-3.5 py-2 font-mono text-xs',
                  children: [
                    jsxs('div', {
                      className: 'flex items-center gap-2 text-slate-200',
                      children: [
                        jsx('span', { className: 'select-none text-amber-400', children: '$' }),
                        jsx('code', { children: 'qrouter start' })
                      ]
                    }),
                    jsx(Button, {
                      onClick: () => void handleCopyStart(),
                      size: 'sm',
                      variant: 'ghost',
                      children: copied ? '已复制' : '复制命令'
                    })
                  ]
                }),
                jsxs('div', {
                  className: 'flex items-center justify-center gap-2.5 pt-1',
                  children: [
                    jsx(Button, {
                      onClick: () => void checkNow(),
                      size: 'sm',
                      children: '重新检测'
                    }),
                    jsx(Button, {
                      onClick: () => void ctx.os.openExternal(dashboardUrl),
                      size: 'sm',
                      variant: 'outline',
                      children: '浏览器打开'
                    })
                  ]
                })
              ]
            })
          })
    ]
  })
}

export default {
  id: 'quota-router',
  name: 'Quota Router',
  description:
    'One-click access to the Quota Router Web Console — sidebar entry, in-app console page, live status-bar chip, and Plugins settings shortcuts.',
  register(ctx) {
    const prefs = atom({ ...DEFAULTS, ...ctx.storage.get('prefs', {}) })
    const health = atom({ online: false, version: null })

    const updatePrefs = patch => {
      const next = { ...prefs.get(), ...patch }
      prefs.set(next)
      ctx.storage.set('prefs', next)
    }

    const checkNow = async () => {
      const result = await probeReadyz(prefs.get().baseUrl)
      health.set(result)
      return result
    }

    void checkNow()
    ctx.setInterval(() => {
      void checkNow()
    }, 8000)

    ctx.registerMany([
      {
        id: 'page',
        area: ROUTES_AREA,
        data: { path: '/quota-router' },
        render: () => jsx(ConsolePage, { checkNow, ctx, health, prefs })
      },
      {
        id: 'nav',
        area: SIDEBAR_NAV_AREA,
        order: 65,
        data: {
          codicon: 'pulse',
          label: 'Quota Router',
          path: '/quota-router'
        }
      },
      {
        id: 'chip',
        area: STATUSBAR_AREAS.right,
        order: 85,
        render: () => jsx(StatusChip, { health, prefs })
      },
      {
        id: 'open-console',
        area: PALETTE_AREA,
        data: {
          id: 'quota-router.open',
          label: 'Open Quota Router Console',
          keywords: ['quota', 'router', 'console', 'dashboard', 'pool', 'pacing'],
          run: () => host.navigate('/quota-router')
        }
      }
    ])

    ctx.registerSettingsPage?.({
      id: 'settings',
      title: 'Quota Router',
      icon: 'pulse',
      render: function QuotaRouterSettings() {
        const { baseUrl, showStatusChip } = useValue(prefs)
        const { online } = useValue(health)
        const [draftUrl, setDraftUrl] = useState(baseUrl)
        const dashboardUrl = `${normalizeBaseUrl(baseUrl)}/_dashboard`

        return jsxs('div', {
          className: 'space-y-3',
          children: [
            jsx(ListRow, {
              action: jsxs('div', {
                className: 'flex items-center gap-2',
                children: [
                  jsx(Button, {
                    onClick: () => host.navigate('/quota-router'),
                    size: 'sm',
                    children: '打开控制台'
                  }),
                  jsx(Button, {
                    onClick: () => void ctx.os.openExternal(dashboardUrl),
                    size: 'sm',
                    variant: 'outline',
                    children: '浏览器打开'
                  })
                ]
              }),
              description: online
                ? `本地代理在线 · ${dashboardUrl}`
                : '代理当前离线 · 请在终端运行 `qrouter start`',
              title: 'Web 控制台'
            }),
            jsx(ToggleRow, {
              checked: showStatusChip,
              description: '在底部状态栏显示实时 Quota 状态芯片，点击一键直达控制台。',
              label: '显示状态栏指示器',
              onChange: on => updatePrefs({ showStatusChip: on })
            }),
            jsx(ListRow, {
              action: jsxs('div', {
                className: 'flex items-center gap-2',
                children: [
                  jsx(Input, {
                    className: 'w-56 font-mono text-xs',
                    onChange: e => setDraftUrl(e.target.value),
                    placeholder: DEFAULT_BASE_URL,
                    value: draftUrl
                  }),
                  jsx(Button, {
                    onClick: () => {
                      updatePrefs({ baseUrl: normalizeBaseUrl(draftUrl) })
                      void checkNow()
                    },
                    size: 'sm',
                    variant: 'secondary',
                    children: '保存'
                  })
                ]
              }),
              description: 'quota-router 本地代理监听地址。',
              title: '本地代理地址 (Proxy URL)'
            }),
            jsxs('div', {
              className:
                'flex items-center justify-between rounded-lg border border-white/[0.08] bg-[#111827] px-3.5 py-2.5 text-xs text-slate-300',
              children: [
                jsxs('div', {
                  className: 'flex items-center gap-1.5',
                  children: [
                    jsx('span', { children: '命令面板快捷键:' }),
                    jsx('kbd', {
                      className:
                        'rounded border border-white/[0.12] bg-[#0A0F1A] px-1.5 py-0.5 font-mono text-[11px] text-slate-100',
                      children: '⌘K'
                    }),
                    jsx('span', { className: 'text-slate-500', children: '→' }),
                    jsx('span', {
                      className: 'font-mono text-[11px] text-sky-400',
                      children: 'Open Quota Router Console'
                    })
                  ]
                })
              ]
            })
          ]
        })
      }
    })
  }
}
