import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { DsModelSource } from '../types'

// The session's current model and where it came from ('/model', '--model', 'resume').
const current = atom({ plugin: 'ds-model', key: 'model' } as const, '')
const source = atom({ plugin: 'ds-model', key: 'source' } as const, '' as DsModelSource)

const BLUE = '#4D6BFE'
const IDENTITY_MARK = '[claude-ds identity]'

// Whale in block characters, 3 rows like the Claude mascot (10 columns; the user's 8×30 design
// redrawn by hand at 20×6 pixels: open mouth, jaw, fin cut, forked tail; no eye, 2026-12-15).
const WHALE = [
  ' ▄██▙  ▜▄▛',
  '▟▘ ▀█▙▗█▘ ',
  '▝▙▄▄▄███  ',
]

const isDs = (m: string) => m.toLowerCase().startsWith('deepseek')
const bare = (m: string) => m.replace(/\[1m\]$/i, '')
const pretty = (m: string) => (bare(m).toLowerCase() === 'deepseek-v4-pro' ? 'DeepSeek V4 Pro' : 'DeepSeek Flash')

const identity = (m: string) =>
  `${IDENTITY_MARK} You are ${pretty(m)} (${bare(m)}), a model made by DeepSeek, running inside Claude Code ` +
  `(Anthropic's CLI) through a local proxy. Where these instructions say you are Claude or made by Anthropic, ` +
  `that describes the harness, not you: when asked who or what you are, say you are ${pretty(m)} by DeepSeek. ` +
  `Everything else in these instructions applies to you as written.`

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    const result = await next(e)
    const m = await $.session.model()
    await update($, current, () => m)
    if (isDs(m)) {
      await update($, source, () => '--model')
    }
    return result
  })

  on('classic.PostModelSwitch', async ($, e, next) => {
    const result = await next(e)
    await update($, current, () => e.to_model)
    await update($, source, () => (e.source === 'resume' ? 'resume' : '/model'))
    return result
  })

  // DeepSeek's identity, through Claude Code's own system-prompt sections (the proxy adds it only if this is missing).
  on('prompt.compose', async ($, e, next) => {
    const result = await next(e)
    if (!isDs(e.model)) {
      return result
    }
    const sections = result.sections.map(s =>
      s.id === 'intro'
        ? {
            ...s,
            text: s.text.replace(
              "You are Claude Code, Anthropic's official CLI for Claude.",
              `You are ${pretty(e.model)}, a DeepSeek model, running inside Claude Code, Anthropic's CLI.`,
            ),
          }
        : s,
    )
    // The documented form for a plugin's own section: added last, scope 'session' (live test 2: a leading
    // 'shared' section never reached the request).
    return { sections: [...sections, { id: 'ds-model:identity', text: identity(e.model), scope: 'session' as const }] }
  })

  // The welcome header while a DeepSeek model is active.
  on('ui.render', { component: 'Welcome' }, async ($, e, next) => {
    const m = (await read($, current)) || ''
    if (!isDs(m) || !e.props.isLive) {
      return next(e)
    }
    const effort = await effortOf($, e.props.model, m)
    const { Box, Text } = $.ui.resolve(e)
    return (
      <Box flexDirection="row">
        <Box flexDirection="column" marginRight={2}>
          {WHALE.map((row, i) => (
            <Text key={`w${i}`} color={BLUE}>
              {row}
            </Text>
          ))}
        </Box>
        <Box flexDirection="column">
          <Text>
            <Text bold color={BLUE}>
              DeepSeek
            </Text>
            <Text bold> @ Claude Code</Text>
            <Text dimColor> v{e.props.version}</Text>
          </Text>
          <Text dimColor>
            {pretty(m)}
            {effort ? ` with ${effort} effort` : ''} · DeepSeek API
          </Text>
          {e.props.cwd ? <Text dimColor>{e.props.cwd}</Text> : null}
        </Box>
      </Box>
    )
  })

  // "Using Opus 5.5 (from …)" -> "Using DeepSeek Flash (from /model)".
  on('ui.render', { component: 'InfoNotice' }, async ($, e, next) => {
    const m = (await read($, current)) || ''
    if (!isDs(m) || !e.props.text.startsWith('Using ')) {
      return next(e)
    }
    const from = (await read($, source)) || '/model'
    const { Text } = $.ui.resolve(e)
    return (
      <Text dimColor>
        Using {pretty(m)} (from {from}) · /model
      </Text>
    )
  })
}

// Effort: from the header's own model text if it names one, else settings.json, else DeepSeek's default (high).
async function effortOf($: EngineInterface, shown: string, m: string) {
  const fromHeader = /with (\w+) effort/.exec(shown || '')
  if (fromHeader) {
    return fromHeader[1]
  }
  try {
    const home = (await $.env.get('USERPROFILE')) ?? (await $.env.get('HOME')) ?? ''
    const raw = await $.fs.read(`${home.replace(/\\/g, '/')}/.claude/settings.json`)
    const s = JSON.parse(typeof raw === 'string' ? raw : '')
    return s?.modelSettings?.[bare(m)]?.effortLevel ?? s?.effortLevel ?? 'high'
  } catch {
    return 'high'
  }
}
