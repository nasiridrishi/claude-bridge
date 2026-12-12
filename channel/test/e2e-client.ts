// Stands in for Claude Code in the end-to-end test: spawns channel.ts over stdio,
// waits for one channel event, calls the ack tool like Claude would, prints the event.
import { Client } from '@modelcontextprotocol/sdk/client/index.js'
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js'
import { z } from 'zod'
import { fileURLToPath } from 'node:url'

const ChannelEvent = z.object({
  method: z.literal('notifications/claude/channel'),
  params: z.object({ content: z.string(), meta: z.record(z.string()).optional() }),
})

const transport = new StdioClientTransport({
  command: 'bun',
  args: [fileURLToPath(new URL('../channel.ts', import.meta.url))],
  env: { ...process.env } as Record<string, string>,
})
const client = new Client({ name: 'fake-claude-code', version: '0' })
const got = new Promise<z.infer<typeof ChannelEvent>['params']>(resolve => {
  client.setNotificationHandler(ChannelEvent, async n => resolve(n.params))
})
await client.connect(transport)
const caps = client.getServerCapabilities()
const tools = (await client.listTools()).tools.map(t => t.name)
console.error('ready', JSON.stringify({ caps, tools }))
const timer = setTimeout(() => { console.error('timeout'); process.exit(2) }, 40000)
const params = await got
await client.callTool({ name: 'ack', arguments: { command_id: params.meta?.command_id } })
clearTimeout(timer)
console.log(JSON.stringify({ caps, tools, params, instructions: client.getInstructions() }))
await client.close()
process.exit(0)
