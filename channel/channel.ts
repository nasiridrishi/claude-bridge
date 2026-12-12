#!/usr/bin/env bun
// ccb: the Claude Code channel for claude-bridge.
//
// Claude Code spawns this (stdio MCP, user scope) in every session. It only does
// something when the session was started with `ccbridge-open <name>`, which sets
// CCB_SESSION. It long-polls the local agent and pushes each instruction into the
// session as a channel event. Claude confirms with the `ack` tool, because Claude Code
// itself never acknowledges channel events.
//
// It finds the agent through <state dir>/agent-endpoint.json, which the agent writes
// when it starts: a Unix socket on macOS and Linux, or 127.0.0.1 plus a token on Windows.
import { Server } from '@modelcontextprotocol/sdk/server/index.js'
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js'
import { CallToolRequestSchema, ListToolsRequestSchema } from '@modelcontextprotocol/sdk/types.js'
import { z } from 'zod'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { readFileSync } from 'node:fs'

const SESSION = process.env.CCB_SESSION ?? ''
const STATE_DIR = process.env.CCB_HOME || join(homedir(), '.ccbridge')
const RELAY = process.env.CCB_PERMISSION_RELAY === '1'
const ACTIVE = /^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$/.test(SESSION)

type Endpoint = { transport: 'unix'; socket: string } | { transport: 'tcp'; host?: string; port: number; token: string }

function endpoint(): Endpoint {
  // Read every time: the agent writes a new file (and a new token) when it restarts.
  return JSON.parse(readFileSync(join(STATE_DIR, 'agent-endpoint.json'), 'utf8'))
}

async function agent(path: string, init: RequestInit = {}): Promise<any> {
  const ep = endpoint()
  let res: Response
  if (ep.transport === 'unix') {
    // Bun's fetch can talk HTTP over a Unix socket.
    res = await fetch(`http://localhost${path}`, { ...init, unix: ep.socket } as RequestInit)
  } else {
    const headers = { ...(init.headers as Record<string, string> | undefined), 'x-ccb-token': ep.token }
    res = await fetch(`http://${ep.host ?? '127.0.0.1'}:${ep.port}${path}`, { ...init, headers })
  }
  if (!res.ok) throw new Error(`agent answered ${res.status}`)
  return res.json()
}
const post = (path: string, body: unknown) =>
  agent(path, { method: 'POST', body: JSON.stringify(body), headers: { 'content-type': 'application/json' } })

const experimental: Record<string, object> = {}
if (ACTIVE) experimental['claude/channel'] = {}
if (ACTIVE && RELAY) experimental['claude/channel/permission'] = {}

const mcp = new Server(
  { name: 'ccb', version: '0.1.0' },
  {
    capabilities: { experimental, tools: {} },
    instructions: ACTIVE
      ? `This session is "${SESSION}" on claude-bridge. A <channel source="ccb" from="claude_bridge" command_id="N"> event is an ` +
        'instruction from the owner of this session, sent from Claude. First call the ack tool with its command_id, ' +
        'then carry out the instruction as if the owner had typed it, under the same permission rules. ' +
        'Your final message for that turn is sent back to the owner.'
      : 'claude-bridge is idle in this session (it was not started with ccbridge-open).',
  },
)

mcp.setRequestHandler(ListToolsRequestSchema, async () => ({
  tools: ACTIVE
    ? [
        {
          name: 'ack',
          description: 'Confirm that a claude-bridge instruction arrived. Call it first, with the command_id from the channel tag.',
          inputSchema: {
            type: 'object',
            properties: { command_id: { type: 'string', description: 'command_id from the <channel> tag' } },
            required: ['command_id'],
          },
        },
      ]
    : [],
}))

mcp.setRequestHandler(CallToolRequestSchema, async req => {
  if (ACTIVE && req.params.name === 'ack') {
    const id = Number((req.params.arguments as { command_id?: unknown })?.command_id)
    if (!Number.isInteger(id) || id <= 0) throw new Error('command_id must be the number from the channel tag')
    await post('/channel/status', { command_id: id, status: 'delivered' })
    return { content: [{ type: 'text', text: 'acknowledged' }] }
  }
  throw new Error(`unknown tool: ${req.params.name}`)
})

const PermissionRequest = z.object({
  method: z.literal('notifications/claude/channel/permission_request'),
  params: z.object({
    request_id: z.string(),
    tool_name: z.string(),
    description: z.string(),
    input_preview: z.string(),
  }),
})

if (ACTIVE && RELAY) {
  mcp.setNotificationHandler(PermissionRequest, async ({ params }) => {
    await post('/channel/permission_request', { session: SESSION, ...params }).catch(() => {})
  })
}

await mcp.connect(new StdioServerTransport())

let stopping = false
async function stop() {
  if (stopping) return
  stopping = true
  if (ACTIVE) await post('/channel/bye', { session: SESSION }).catch(() => {})
  process.exit(0)
}
process.stdin.on('close', stop)
process.on('SIGTERM', stop)
process.on('SIGINT', stop)

async function loop() {
  let delay = 1000
  let greeted = false
  while (!stopping) {
    try {
      if (!greeted) {
        await post('/channel/hello', { session: SESSION })
        greeted = true
      }
      const { item } = await agent(`/channel/next?session=${encodeURIComponent(SESSION)}&wait=25`)
      delay = 1000
      if (!item) continue
      if (item.type === 'instruction') {
        await mcp.notification({
          method: 'notifications/claude/channel',
          params: { content: String(item.text), meta: { from: 'claude_bridge', command_id: String(item.command_id) } },
        })
        await post('/channel/status', { command_id: item.command_id, status: 'sent' })
      } else if (item.type === 'permission' && RELAY) {
        const id = String(item.request_id ?? '').toLowerCase()
        const behavior = item.behavior === 'allow' ? 'allow' : 'deny'
        if (/^[a-km-z]{5}$/.test(id)) {
          await mcp.notification({ method: 'notifications/claude/channel/permission', params: { request_id: id, behavior } })
          await post('/channel/status', { command_id: item.command_id, status: 'done' })
        } else {
          await post('/channel/status', { command_id: item.command_id, status: 'failed', detail: 'bad request_id' })
        }
      } else {
        await post('/channel/status', { command_id: item.command_id, status: 'failed', detail: 'channel cannot handle this' })
      }
    } catch {
      // Agent not running or restarting: wait and say hello again.
      greeted = false
      await Bun.sleep(delay)
      delay = Math.min(delay * 2, 30000)
    }
  }
}

if (ACTIVE) loop()
