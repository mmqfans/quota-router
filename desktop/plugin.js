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
        'inline-flex h-full items-center gap-1.5 rounded-none px-1.5 text-[0.6875rem] transition-colors',
        'text-(--ui-text-tertiary) hover:bg-(--chrome-action-hover) hover:text-foreground'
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
      ctx.setTimeout(() => setCopied(false), 2000)
    }
  }

  return jsxs('div', {
    className: 'flex h-full w-full flex-col bg-background text-foreground',
    children: [
      jsxs('div', {
        className: 'flex items-center justify-between gap-3 border-b border-border px-4 py-2.5',
        children: [
          jsxs('div', {
            className: 'flex items-center gap-2.5 min-w-0',
            children: [
              jsx(StatusDot, { tone: online ? 'ok' : 'warn' }),
              jsx('span', { className: 'font-semibold text-sm', children: 'Quota Router Console' }),
              version
                ? jsx('span', {
                    className: 'text-xs text-(--ui-text-tertiary)',
                    children: `v${version}`
                  })
                : null,
              jsx('span', {
                className: 'truncate text-xs text-(--ui-text-tertiary) font-mono',
                children: dashboardUrl
              })
            ]
          }),
          jsxs('div', {
            className: 'flex items-center gap-2 shrink-0',
            children: [
              jsx(Button, {
                onClick: () => {
                  void checkNow()
                  setReloadNonce(n => n + 1)
                },
                size: 'sm',
                variant: 'outline',
                children: 'Refresh'
              }),
              jsx(Button, {
                onClick: () => void ctx.os.openExternal(dashboardUrl),
                size: 'sm',
                variant: 'secondary',
                children: 'Open in Browser'
              })
            ]
          })
        ]
      }),
      online
        ? jsx('iframe', {
            key: `${dashboardUrl}#${reloadNonce}`,
            className: 'h-full w-full flex-1 border-0 bg-background',
            src: dashboardUrl,
            title: 'Quota Router Console'
          })
        : jsxs('div', {
            className: 'flex flex-1 flex-col items-center justify-center gap-4 p-8 text-center',
            children: [
              jsx(Codicon, { name: 'pulse', size: '2rem' }),
              jsxs('div', {
                className: 'max-w-md space-y-1.5',
                children: [
                  jsx('h2', {
                    className: 'text-base font-semibold',
                    children: 'Quota Router proxy is not running yet'
                  }),
                  jsx('p', {
                    className: 'text-xs text-(--ui-text-secondary)',
                    children:
                      'Start the local proxy once in your terminal and this page will load the console automatically.'
                  })
                ]
              }),
              jsxs('div', {
                className:
                  'flex items-center gap-2 rounded-md border border-border bg-muted/40 px-3 py-2 font-mono text-xs',
                children: [
                  jsx('code', { children: 'qrouter start' }),
                  jsx(Button, {
                    onClick: () => void handleCopyStart(),
                    size: 'sm',
                    variant: 'ghost',
                    children: copied ? 'Copied' : 'Copy'
                  })
                ]
              }),
              jsxs('div', {
                className: 'flex items-center gap-2',
                children: [
                  jsx(Button, {
                    onClick: () => void checkNow(),
                    size: 'sm',
                    children: 'Check Again'
                  }),
                  jsx(Button, {
                    onClick: () => void ctx.os.openExternal(dashboardUrl),
                    size: 'sm',
                    variant: 'outline',
                    children: 'Open in Browser'
                  })
                ]
              })
            ]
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
          className: 'space-y-2',
          children: [
            jsx(ListRow, {
              action: jsxs('div', {
                className: 'flex items-center gap-2',
                children: [
                  jsx(Button, {
                    onClick: () => host.navigate('/quota-router'),
                    size: 'sm',
                    children: 'Open Console'
                  }),
                  jsx(Button, {
                    onClick: () => void ctx.os.openExternal(dashboardUrl),
                    size: 'sm',
                    variant: 'outline',
                    children: 'Open in Browser'
                  })
                ]
              }),
              description: online
                ? `Proxy is online at ${dashboardUrl}`
                : 'Proxy is currently offline. Run `qrouter start` in your terminal.',
              title: 'Web Console'
            }),
            jsx(ToggleRow, {
              checked: showStatusChip,
              description: 'Show a live Quota status chip in the bottom status bar for one-click access.',
              label: 'Show status-bar chip',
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
                    children: 'Save'
                  })
                ]
              }),
              description: 'Local URL where your quota-router proxy is listening.',
              title: 'Proxy URL'
            })
          ]
        })
      }
    })
  }
}
