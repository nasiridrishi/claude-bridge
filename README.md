# claude-bridge

Control your Claude Code sessions on several machines from Claude: list them, send one an instruction as a new turn, and read the final result. A phone push tells you when a session finishes or needs you. Works on macOS, Linux and Windows.

```
Claude (web, desktop or mobile) ──HTTPS + GitHub OAuth──▶ Tailscale Funnel ──▶ hub (one machine, 127.0.0.1:8787)
                                                              │  agent API on the hub's Tailscale IP :8790 (never funneled)
                         ┌────────────────────────────────────┴───────────────┐
                 agent (machine A)                                    agent (machine B)
         local socket, or 127.0.0.1 + token on Windows        same, dials the hub over Tailscale
                   ▲             ▲                                    holds no secrets
        ccbridge-hook       ccb channel (inside each session started with ccbridge-open)
```

| Part | Runs on | What it does |
| --- | --- | --- |
| `ccbridge-hub` | one machine, as a login service | Remote MCP server for Claude; event log and session list (SQLite); phone push |
| `ccbridge-agent` | every machine with Claude Code, as a login service | Takes hook events and channel traffic locally; sends events to the hub; long-polls the hub for instructions; runs headless resumes |
| `channel/channel.ts` | every machine, spawned by Claude Code | Claude Code channel `ccb`: pushes an instruction into the open session; its `ack` tool confirms it arrived |
| `ccbridge-hook` | every machine, run by Claude Code | Forwards SessionStart, SessionEnd, Stop, StopFailure and Notification (`permission_prompt\|elicitation_dialog`) to the agent |
| `ccbridge-open` | every machine | Starts Claude Code with `CCB_SESSION=<name>` and the channel loaded (in tmux on macOS and Linux) |
| `ccbridge-setup` | every machine | Adds the hooks, registers the channel, installs the login service |

Tools Claude gets: `list_sessions`, `get_updates(cursor)`, `get_result(session)`, `send_instruction(session, text)`, `instruction_status(command_id)`, `resume_session(session, text)`, `watch_session(session)`, and `answer_permission` only if you turn relay on.

Sessions are named `machine/name`, for example `desktop/api`. A bare name works when only one machine has it.

## What you need

- [Claude Code](https://docs.anthropic.com/en/docs/claude-code) on every machine whose sessions you want to reach. Channels are a research preview; Team and Enterprise orgs must enable them.
- [Tailscale](https://tailscale.com/download) on every machine, with MagicDNS and HTTPS certificates turned on for your tailnet (admin console, DNS page).
- [uv](https://docs.astral.sh/uv/) (it brings Python 3.11+) and [Bun](https://bun.sh).
- tmux on macOS and Linux (optional, but it keeps sessions open after you close the terminal).
- A GitHub account (sign-in for the connector) and a Claude plan that allows custom connectors.

Nothing installs itself. You run each step below. Settings and data live in the state folder: `~/.ccbridge` (macOS, Linux) or `%USERPROFILE%\.ccbridge` (Windows), or `$CCB_HOME` if you set it.

## Setup

### 1. Every machine: tools and code

macOS:
```
brew install uv oven-sh/bun/bun tmux
```
Linux:
```
curl -LsSf https://astral.sh/uv/install.sh | sh
curl -fsSL https://bun.sh/install | bash
sudo apt install tmux        # or your distro's package manager
```
Windows (PowerShell):
```
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
powershell -c "irm bun.sh/install.ps1 | iex"
```

Then, on every OS:
```
git clone https://github.com/nasiridrishi/claude-bridge $HOME/claude-bridge
uv tool install --editable $HOME/claude-bridge
uv tool update-shell
```
Open a new terminal so `ccbridge-*` commands are on your PATH. Keep the clone where it is: the tool runs from it.

### 2. The hub machine (pick one)

The hub must be on whenever you want to reach your sessions. A desktop that stays on is a good choice.

1. Publish the hub's MCP port with Funnel:
   ```
   tailscale funnel --bg 8787
   tailscale funnel status
   ```
   Approve Funnel when asked. The status shows your address, `https://<machine>.<tailnet>.ts.net`.
2. Create a GitHub OAuth app at https://github.com/settings/developers (New OAuth App):
   - Homepage URL: `https://<machine>.<tailnet>.ts.net`
   - Callback URL: `https://<machine>.<tailnet>.ts.net/auth/callback`
3. Copy the config templates into the state folder and fill them in:
   - `config/hub.example.toml` to `hub.toml`: your Funnel address, your numeric GitHub user ID, the hub's Tailscale IP (`tailscale ip -4`) as `agent_listen_host`, and every agent machine's Tailscale IP under `[agents]` with the name you want for it.
   - `config/hub.env.example` to `hub.env`: the OAuth app's client ID and secret, a random signing key, and your push settings. On macOS and Linux, `chmod 600` it; the hub refuses a file others can read.
4. Run the hub at login:
   ```
   ccbridge-setup service hub
   ```
   It uses launchd on macOS, a systemd user service on Linux and a Task Scheduler logon task on Windows. Add `--dry-run` to see what it would do, `--uninstall` to remove it. Logs go to `hub.log` in the state folder (on Linux, `journalctl --user -u ccbridge-hub`).
5. If an agent machine is on another person's Tailscale account, share the **hub** machine with that account (sharing is one-way: a shared machine can't start connections). In your access controls, limit shared users to TCP 8790 on the hub:
   ```json
   "grants": [{ "src": ["autogroup:shared"], "dst": ["<hub machine>"], "ip": ["tcp:8790"] }]
   ```

### 3. Every machine with Claude Code (the hub machine too, if you use it)

1. Copy `config/agent.example.toml` to `agent.toml` in the state folder. Set `hub_url` to `http://<hub Tailscale IP>:8790`, `claude_bin` to the full path of `claude` (`which claude`, or `where claude` on Windows), and `resume_allowlist` to the folders where headless resumes are fine (empty means never).
2. Wire it into Claude Code and start the agent:
   ```
   ccbridge-setup hooks
   ccbridge-setup channel
   ccbridge-setup service agent
   ```
   `hooks` backs up `~/.claude/settings.json` and adds only the bridge hooks. `channel` installs the channel's packages and registers it as the user-scope MCP server `ccb`. With more than one Claude account on the machine, see [Several Claude accounts on one machine](#several-claude-accounts-on-one-machine).
3. Optional short command. zsh or bash: `alias ccb='ccbridge-open'` in your shell profile. PowerShell: `function ccb { ccbridge-open @args }` in `$PROFILE`.

### 4. Connect Claude

In Claude, add a custom connector (Settings, Connectors) with the URL `https://<machine>.<tailnet>.ts.net/mcp` and sign in with GitHub. Only the GitHub user ID in `hub.toml` is accepted; anyone else's token is refused on every request.

### 5. Test

1. In any project folder: `ccbridge-open test` (or `ccb test`). Accept the development channel prompt; Claude Code asks at every start during the channels research preview.
2. Ask Claude to list your Claude Code sessions, then to send `test` an instruction.
3. Check the push on your phone when it finishes.

## Several Claude accounts on one machine

Claude Code keeps each account in its own config folder, picked with `CLAUDE_CONFIG_DIR`. Tools such as [Claude Spaces](https://github.com/nasiridrishi/claude-spaces) give each profile the folder `~/.claude-<profile>`. One agent per machine serves every profile.

1. Add the hooks and the channel to every profile:
   ```
   ccbridge-setup hooks --all-profiles
   ccbridge-setup channel --all-profiles
   ```
   Or one at a time with `--profile <name>` (`default` is `~/.claude`) or `--config-dir <path>` for any other folder. A `settings.json` that several profiles share through a link gets the hooks once and stays shared.
2. Open a session on a profile:
   ```
   ccbridge-open --profile work api
   ```
   Bridge options go before the session name; anything after it goes to `claude`. Without `--profile`, `ccbridge-open` uses `CLAUDE_CONFIG_DIR` from your shell, or the default folder.
3. `list_sessions` shows each session's profile, and a headless resume runs on the profile the session was opened with.

Session names are per machine, across all profiles: `ccbridge-open` refuses a name that is already open on another profile.

## Per-OS notes

| | macOS | Linux | Windows |
| --- | --- | --- | --- |
| Login service | launchd agent | systemd user service | Task Scheduler, at logon, no window |
| Hooks and channel reach the agent by | Unix socket in a 0700 folder | Unix socket in a 0700 folder | 127.0.0.1:8791 with a random token from `agent-endpoint.json` |
| Sessions survive closing the terminal | yes, with tmux | yes, with tmux | no: keep the terminal open |
| Stays awake during a session | `caffeinate -i` | `systemd-inhibit` | `SetThreadExecutionState` |
| Runs when logged out | no | with `loginctl enable-linger` | no |

Windows sessions run in the terminal you start them from. `tmux_fallback` needs tmux, so it works only on macOS and Linux (or WSL).

## Security

- Public endpoint: GitHub OAuth through FastMCP's proxy, one numeric GitHub ID, rate-limited OAuth routes, signed tokens, no tokens in URLs. Client IPs aren't reliable behind Funnel, so there's no IP allowlist on the public side.
- Agent API: a separate port on the hub's Tailscale IP, never funneled. Agents are known by their Tailscale IP, so they carry no secrets.
- Local API: never on a network address. On Windows the token is new at every agent start and lives only in the state folder.
- What the bridge can do: inject text into sessions started with `ccbridge-open`, and resume closed sessions in allowlisted folders. No shell or file tools. Headless resumes run with `--permission-prompts none`, so prompts are denied, never bypassed.
- Injected text arrives as `<channel source="ccb" from="claude_bridge" ...>`. Every MCP call is in the hub's audit table. Results are capped and obvious secrets redacted before they leave the hub. Pushes carry only the session name and what happened.
- Never reads Claude credentials. It only passes each session's own `CLAUDE_CONFIG_DIR` back to `claude` on resume.

## Limits

- Channels are a research preview. If they're blocked, set `tmux_fallback = true` in `agent.toml` (macOS, Linux) and instructions are typed into the tmux session instead, with no delivery confirmation.
- Instructions only reach open sessions. A sleeping or logged-out machine gets nothing.
- Sessions can still stop on permission prompts. Use allow rules or auto mode in bridged projects, or turn on relay (`allow_permission_relay` in both configs plus `CCB_PERMISSION_RELAY=1` before `ccbridge-open`).
- The connector is pull only. Claude sees events when you ask, or when a scheduled check runs; the push is the instant ping.
- Funnel serves only ports 443, 8443 and 10000 publicly, with a bandwidth cap.

## Development

```
uv venv && uv pip install -e '.[dev]'
cd channel && bun install && cd ..
uv run pytest
```

`tests/test_e2e.py` runs the real hub agent API, a real agent (Unix socket and tcp), the hook and `channel.ts` under a stand-in for Claude Code. CI runs the tests on macOS, Linux and Windows.

## License

MIT. See [LICENSE](LICENSE).
