# claude-bridge

Control your Claude Code sessions on several machines from Claude: list them, send one an instruction as a new turn, and read the final result. A phone push tells you when a session finishes or needs you. Works on macOS, Linux and Windows.

```
Claude (web, desktop or mobile) ──HTTPS + GitHub OAuth──▶ Tailscale Funnel ──▶ hub (one machine, 127.0.0.1:8787)
                                                              │  agent API on the hub's Tailscale IP :8790 (never funneled)
                         ┌────────────────────────────────────┴───────────────┐
                 agent (machine A)                                    agent (machine B)
         local socket, or 127.0.0.1 + token on Windows        same, dials the hub over Tailscale
                   ▲             ▲                                    holds no secrets
        ccbridge-hook       ccb channel (sessions started with ccbridge-open)
        (every session)     or Claude Code's session messaging (desktop app sessions)
```

| Part | Runs on | What it does |
| --- | --- | --- |
| `ccbridge-hub` | one machine, as a login service | Remote MCP server for Claude; event log and session list (SQLite); phone push |
| `ccbridge-agent` | every machine with Claude Code, as a login service | Takes hook events and channel traffic locally; sends events to the hub; long-polls the hub for instructions; passes them to desktop app sessions through Claude Code's session messaging; runs headless resumes |
| `channel/channel.ts` | every machine, spawned by Claude Code | Claude Code channel `ccb`: pushes an instruction into the open session; its `ack` tool confirms it arrived |
| `ccbridge-hook` | every machine, run by Claude Code | Forwards SessionStart, SessionEnd, Stop, StopFailure and Notification (`permission_prompt\|elicitation_dialog`) to the agent, for every session, the desktop app's included |
| `ccbridge-open` | every machine | Starts Claude Code with `CCB_SESSION=<name>` and the channel loaded (in tmux on macOS and Linux) |
| `ccbridge-setup` | every machine | Adds the hooks, registers the channel, installs the login service |

Tools Claude gets: `list_sessions`, `get_updates(cursor)`, `get_result(session)`, `send_instruction(session, text, wait, timeout)`, `instruction_status(command_id)`, `wait_for_result(command_id, timeout)`, `resume_session(session, text)`, `watch_session(session)`, and `answer_permission` only if you turn relay on.

To get a session's reply without polling, pass `wait: true` to `send_instruction`, or call `wait_for_result` with the `command_id` it returned. Either returns the moment the session's turn ends, with its final message in `result`. The reply is the turn that took that instruction in: each instruction carries its number, and the agent reads from the session's transcript which numbers a turn took in, so instructions sent seconds apart each get their own answer. Each call waits at most `timeout` seconds (default 120, at most 300); if the turn is still running then, call `wait_for_result` again.

`list_sessions` lists every session on its own, with its Claude Code session `id`, its `title` (its name in Claude Code) and a bridge name such as `desktop/api`. Pass the `id` (or its first 6 or more characters, optionally as `machine/<id>`) wherever a tool takes `session`: it always picks one session, even when several are open in one folder. A bridge name, title or folder works too, but only when exactly one open session matches; otherwise the error lists the matching sessions with their ids.

## What you need

- [Claude Code](https://docs.anthropic.com/en/docs/claude-code) on every machine whose sessions you want to reach. Channels are a research preview; Team and Enterprise orgs must enable them.
- [Tailscale](https://tailscale.com/download) on every machine, with MagicDNS and HTTPS certificates turned on for your tailnet (admin console, DNS page).
- [uv](https://docs.astral.sh/uv/) (it brings Python 3.11+) and [Bun](https://bun.sh) 1.2 or later.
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

## Claude desktop app sessions

The desktop app's Code tab runs the same Claude Code, with the same hooks, but it can't load the `ccb` channel (channels need a command-line flag). The bridge still reaches those sessions:

- **Seen:** the hooks report every session, not only those started with `ccbridge-open`. A session without a bridge name is named after its folder (`api`, then `api-2` while two are open there). `list_sessions`, `get_updates`, `get_result`, `watch_session` and the phone push work as for any other session.
- **Instructions:** they go through Claude Code's own [cross-session messaging](https://code.claude.com/docs/en/cross-session-messaging). The agent runs a short `claude -p` helper on the session's profile, allowed only the `ListAgents` and `SendMessage` tools. It finds the session by its id: Claude Code's own list of running sessions (`sessions/` in the profile folder) gives the name `ListAgents` shows for that id, and the helper sends your text word for word to the session with exactly that name. A fork in the same folder is a different session with its own id, so it is never mixed up with the original. Only where Claude Code keeps no such list does the helper fall back to the session's folder. The session takes it as a new turn, and its result comes back when that turn ends. Each instruction costs one small helper turn (Haiku by default; `helper_model` in `agent.toml`). `list_sessions` shows `"instructions_via": "session messaging"` for these sessions.
- **Closed sessions:** `resume_session` works for them as for any other, in allowlisted folders.

What it needs:

1. Claude Code v2.1.224 or later (v2.1.234 on Windows) for the desktop app and the `claude` the agent runs. Keep the desktop app up to date.
2. The hooks in the profile the desktop app uses: `ccbridge-setup hooks` (or `--all-profiles`). Claude Spaces starts each desktop instance with its own `CLAUDE_CONFIG_DIR`, so `--all-profiles` covers them. Restart the desktop app, or start a new session, after adding the hooks.
3. Restart the agent after updating claude-bridge: `ccbridge-setup service agent`.
4. Sign in to Claude Code on the command line once for each profile whose desktop sessions you want to send instructions to. The desktop app keeps its own sign-in, which the helper can't use. For the default profile, `claude auth login`. For another profile, for example `~/.claude-work`:
   ```
   CLAUDE_CONFIG_DIR=~/.claude-work claude auth login
   ```
   Use the same account the desktop app uses for that profile. If you skip this, instructions fail with "isn't signed in for profile ..." and the exact command to run.
5. **If you use Bypass permissions** in the desktop app: Claude Code holds messages from other sessions for your approval, and the desktop app can't show that approval, so the message is dropped after five minutes. To let the bridge's instructions in, add this to that profile's `settings.json` (for example `~/.claude/settings.json`, or `~/.claude-<profile>/settings.json`):
   ```json
   "crossSessionInbound": "accept"
   ```
   It lets every one of your local sessions message that profile's sessions without asking, so only add it where you want that. Sessions in Ask, Auto or Accept edits mode need nothing.
6. Two open sessions with exactly the same name in one profile can't be told apart in `ListAgents`, so the helper sends nothing and says why. Rename one of them.

To report only sessions started with `ccbridge-open`, set `track_all_sessions = false` in `agent.toml`. To stop instructions going through session messaging, set `session_messaging = false`.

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
- What the bridge can do: inject text into sessions started with `ccbridge-open`, pass text to your other open sessions through Claude Code's session messaging, and resume closed sessions in allowlisted folders. No shell or file tools. Headless resumes and the messaging helper run with `--permission-prompts none`, so prompts are denied, never bypassed. The helper has only the `ListAgents` and `SendMessage` tools and no MCP servers, and it never runs in a bypass mode, so a session that bypasses prompts keeps Claude Code's own check on incoming messages unless you set `crossSessionInbound` yourself.
- Injected text arrives as `<channel source="ccb" from="claude_bridge" ...>`. Every MCP call is in the hub's audit table. Results are capped and obvious secrets redacted before they leave the hub. Pushes carry only the session name and what happened.
- Never reads Claude credentials. It only passes each session's own `CLAUDE_CONFIG_DIR` back to `claude` on resume.

## Limits

- Channels are a research preview. If they're blocked, set `tmux_fallback = true` in `agent.toml` (macOS, Linux) and instructions are typed into the tmux session instead, with no delivery confirmation.
- Instructions only reach open sessions. A sleeping or logged-out machine gets nothing.
- An instruction sent through session messaging arrives in the session as a message from another of your sessions, not as your own typed prompt. Claude in that session normally acts on it, but it may ask you before a risky step, and a message can't approve a permission prompt.
- Sessions can still stop on permission prompts. Use allow rules or auto mode in bridged projects, or turn on relay (`allow_permission_relay` in both configs plus `CCB_PERMISSION_RELAY=1` before `ccbridge-open`).
- The connector is pull only. Claude sees events when you ask, or when a scheduled check runs; the push is the instant ping.
- Funnel serves only ports 443, 8443 and 10000 publicly, with a bandwidth cap.

## Development

```
uv venv && uv pip install -e '.[dev]'
cd channel && bun install --frozen-lockfile && cd ..
uv run pytest
```

`tests/test_e2e.py` runs the real hub agent API, a real agent (Unix socket and tcp), the hook and `channel.ts` under a stand-in for Claude Code. CI runs the tests on macOS, Linux and Windows.

## License

MIT. See [LICENSE](LICENSE).
