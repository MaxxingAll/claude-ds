# claude-ds

DeepSeek as one more model in Claude Code's `/model` list. DeepSeek gets the same tools, skills, MCP servers,
memory and hooks as a Claude model, and knows it is DeepSeek. Claude stays the default and keeps going straight
to Anthropic; a small local proxy is used only while a session is on a DeepSeek model.

Personal tool, Windows, built against Claude Code 2.1.347. Anthropic does not support routing Claude Code to
non-Claude models; this may break when Claude Code changes (see `proxy.log` warnings).

## How it works

| Part | Job |
|---|---|
| `proxy.py` | Listens on `127.0.0.1:18790`. Requests for `deepseek*` models go to `api.deepseek.com/anthropic` with your DeepSeek key; every other request goes to `api.anthropic.com` untouched. Drops fields DeepSeek rejects, keeps each provider's thinking blocks apart, forwards `count_tokens`, records cost per session in CNY and your balance. Python standard library only. |
| `hook.py` | Claude Code hook. Opens the "tunnel" (`ANTHROPIC_BASE_URL` → the proxy in `~/.claude/settings.json`) while at least one session is on DeepSeek, closes it (`https://api.anthropic.com`) when none is, starts the proxy when needed, and puts your Claude default model back after a DeepSeek pick. |
| `mod/` | Claude Code plugin `ds-model`: a whale header and "Using DeepSeek Flash" notice while DeepSeek is active, and DeepSeek's identity in the system prompt. |
| `prices.json` | DeepSeek CNY prices per 1M tokens (off-peak; peak = ×2, Beijing time Mon–Fri 9–12 and 14–18). |

Runtime files (not in git): `ds_stats.json` (balance, cost per session, warnings), `tunnel.json` (sessions on
DeepSeek, last Claude default), `proxy.log`, `hook.log`.

## Setup

1. Put this folder at `~/tools/claude-ds` and set your DeepSeek key as a user environment variable:
   `[Environment]::SetEnvironmentVariable('DEEPSEEK_API_KEY', '<key>', 'User')`
2. Add to `~/.claude/settings.json` (adjust the paths):

```json
"env": {
  "ANTHROPIC_CUSTOM_MODEL_OPTION": "deepseek-flash",
  "ANTHROPIC_CUSTOM_MODEL_OPTION_NAME": "DeepSeek Flash",
  "ANTHROPIC_CUSTOM_MODEL_OPTION_DESCRIPTION": "DeepSeek V4.1 Flash via the DeepSeek API",
  "CLAUDE_CODE_PLUGIN_DIRS": "C:\\Users\\<you>\\tools\\claude-ds\\mod"
},
"hooks": {
  "PreModelSwitch":   [{ "hooks": [{ "type": "command", "command": "python -I C:/Users/<you>/tools/claude-ds/hook.py", "timeout": 30 }] }],
  "PostModelSwitch":  [{ "hooks": [{ "type": "command", "command": "python -I C:/Users/<you>/tools/claude-ds/hook.py", "timeout": 30 }] }],
  "SessionStart":     [{ "hooks": [{ "type": "command", "command": "python -I C:/Users/<you>/tools/claude-ds/hook.py", "timeout": 30 }] }],
  "SessionEnd":       [{ "hooks": [{ "type": "command", "command": "python -I C:/Users/<you>/tools/claude-ds/hook.py", "timeout": 5 }] }],
  "UserPromptSubmit": [{ "hooks": [{ "type": "command", "command": "python -I C:/Users/<you>/tools/claude-ds/hook.py", "timeout": 10 }] }]
}
```

3. Start `claude`, pick **DeepSeek Flash** in `/model`. Switch back with `/model opus` (or any Claude model).

Undo: remove those `env` and `hooks` entries; if a tunnel was left open, set `ANTHROPIC_BASE_URL` to
`https://api.anthropic.com` or delete it.

## Notes

- The proxy stops itself once no running session is on DeepSeek and nothing has used it for 60 s; the next
  DeepSeek pick starts it again (about 1 s).

- Remote Control is off while the tunnel is open (Claude Code disables it for a non-Anthropic API address).
- The first DeepSeek request of a session sends Claude Code's full system prompt and tools (~110K tokens,
  ≈ ¥0.11 off-peak); later requests mostly hit DeepSeek's cache.
- DeepSeek V4 Pro does not read images; Flash does.
