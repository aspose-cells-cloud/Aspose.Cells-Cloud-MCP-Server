#!/usr/bin/env node
/*
<copyright company="Aspose" file="scripts/mcp_client.js">
  Copyright (c) 2026 Aspose.Cells Cloud
</copyright>
<summary>
 Permission is hereby granted, free of charge, to any person obtaining a copy
 of this software and associated documentation files (the "Software"), to deal
 in the Software without restriction, including without limitation the rights
 to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
 copies of the Software, and to permit persons to whom the Software is
 furnished to do so, subject to the following conditions:

 The above copyright notice and this permission notice shall be included in all
 copies or substantial portions of the Software.

 THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
 SOFTWARE.
</summary>
*/

/**
 * Minimal MCP client for the Aspose.Cells Cloud MCP Server (streamable-http).
 *
 *   node scripts/mcp_client.js                        # connect, list the tools
 *   node scripts/mcp_client.js --list                 # same
 *   node scripts/mcp_client.js --call <tool> '<json>' # call a tool, e.g.
 *     node scripts/mcp_client.js --call list_supported_load_formats '{}'
 *   node scripts/mcp_client.js --url http://127.0.0.1:28080/cells/mcp
 *   node scripts/mcp_client.js --json                 # dump raw JSON responses
 *
 * Defaults to the deployed production endpoint. No dependencies: this repository
 * has no Node project, so it uses the built-in `fetch` (Node 18+) and runs
 * straight from a checkout with no `npm install`.
 *
 * Protocol notes — all verified against the live endpoint, and each one changes
 * how a client has to behave:
 *  - The server answers with an **SSE stream** (`event: message` + `data: <json>`),
 *    not an `application/json` body, so responses must be parsed as event-stream
 *    frames. A genuine `application/json` reply is handled too.
 *  - `initialize` returns an `mcp-session-id` response header that every
 *    subsequent request must carry, and the `notifications/initialized`
 *    notification must be sent before any other method.
 *  - The method must be POST. A GET returns 406 (the endpoint is not a health
 *    check; use `/cells/mcp/health` for that) and the URL with a trailing slash returns a
 *    307 redirect, so the path is normalized below.
 *  - The endpoint is served anonymously — no bearer token. See
 *    docs/environment-variables.md.
 */

'use strict';

const DEFAULT_URL = process.env.MCP_URL || 'https://api.aspose.cloud/cells/mcp';
const PROTOCOL_VERSION = '2024-11-05';
const CLIENT_INFO = { name: 'aspose-cells-cloud-mcp-client-script', version: '1.0.0' };
// Generous by default: a tool call delegates the real work to Aspose Cloud and
// the server's own per-call bound is MCP_CLOUD_TIMEOUT_SECONDS (300s default).
const TIMEOUT_MS = Number(process.env.MCP_REQUEST_TIMEOUT_MS || 180000);

const USAGE = `Usage: node scripts/mcp_client.js [options]

  --url <url>          MCP endpoint (default: ${DEFAULT_URL})
  --list               List tools and exit (this is the default action)
  --call <tool> [json] Call a tool, passing [json] as its arguments object
  --json               Print raw JSON responses instead of a summary
  --timeout <seconds>  Per-request timeout (default: ${TIMEOUT_MS / 1000})
  -h, --help           Show this help

Environment:
  MCP_URL                    Used when --url is omitted
  MCP_REQUEST_TIMEOUT_MS     Used when --timeout is omitted
`;

/** Collect the JSON payloads carried by `data:` lines of an SSE response. */
function parseSse(text) {
  const payloads = [];
  for (const block of text.split(/\r?\n\r?\n/)) {
    const data = block
      .split(/\r?\n/)
      .filter((line) => line.startsWith('data:'))
      .map((line) => line.slice(5).trim())
      .join('');
    if (!data || data === '[DONE]') continue;
    try {
      payloads.push(JSON.parse(data));
    } catch {
      // A non-JSON frame (a keep-alive, say) is not an error: skip it.
    }
  }
  return payloads;
}

class McpHttpClient {
  constructor(url) {
    // The deployed endpoint 307-redirects `/cells/mcp/` to `/cells/mcp`; asking
    // for the canonical path avoids relying on the client to replay a POST body
    // across a redirect.
    this.url = url.replace(/\/+$/, '');
    this.sessionId = null;
    this.nextId = 1;
    this.timeoutMs = TIMEOUT_MS;
  }

  async #post(body) {
    const headers = {
      'content-type': 'application/json',
      // The server replies with text/event-stream; advertise both, per the spec.
      accept: 'application/json, text/event-stream',
    };
    if (this.sessionId) headers['mcp-session-id'] = this.sessionId;

    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), this.timeoutMs);
    let response;
    try {
      response = await fetch(this.url, {
        method: 'POST',
        headers,
        body: JSON.stringify(body),
        signal: controller.signal,
      });
    } catch (err) {
      if (err.name === 'AbortError') {
        throw new Error(`request timed out after ${this.timeoutMs} ms (${this.url})`);
      }
      throw err;
    } finally {
      clearTimeout(timer);
    }

    // Capture the session id from whichever response introduces it — it arrives
    // on `initialize`, but reading it every time keeps this correct if the server
    // ever re-issues it.
    const session = response.headers.get('mcp-session-id');
    if (session) this.sessionId = session;

    if (!response.ok) {
      const detail = (await response.text().catch(() => '')).slice(0, 500);
      throw new Error(`HTTP ${response.status} ${response.statusText}${detail ? `: ${detail}` : ''}`);
    }

    const text = await response.text();
    // A notification may be acknowledged with 202 and an empty body.
    if (!text.trim()) return [];

    const contentType = response.headers.get('content-type') || '';
    if (contentType.includes('text/event-stream')) return parseSse(text);
    try {
      return [JSON.parse(text)];
    } catch {
      throw new Error(`could not parse response body as JSON or SSE: ${text.slice(0, 300)}`);
    }
  }

  async #request(method, params) {
    const id = this.nextId++;
    const payloads = await this.#post({ jsonrpc: '2.0', id, method, params });
    const match = payloads.find((p) => p && p.id === id) || payloads[payloads.length - 1];
    if (!match) throw new Error(`no response payload for ${method}`);
    if (match.error) {
      throw new Error(`${method} failed: ${match.error.message || JSON.stringify(match.error)}`);
    }
    return match.result;
  }

  async connect() {
    const result = await this.#request('initialize', {
      protocolVersion: PROTOCOL_VERSION,
      capabilities: {},
      clientInfo: CLIENT_INFO,
    });
    // Required before any other method; the spec has the server ignore/reject
    // other requests until it arrives.
    await this.#post({ jsonrpc: '2.0', method: 'notifications/initialized' });
    return result;
  }

  async listTools() {
    return (await this.#request('tools/list', {})).tools || [];
  }

  async callTool(name, args) {
    return this.#request('tools/call', { name, arguments: args });
  }

  /** Terminate the session server-side; best-effort, never fatal. */
  async close() {
    if (!this.sessionId) return;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 10000);
    try {
      await fetch(this.url, {
        method: 'DELETE',
        headers: { 'mcp-session-id': this.sessionId, accept: 'application/json, text/event-stream' },
        signal: controller.signal,
      });
    } catch {
      // The session expires on its own; a failed DELETE must not fail the run.
    } finally {
      clearTimeout(timer);
    }
  }
}

function parseArgs(argv) {
  const opts = { url: DEFAULT_URL, action: 'list', json: false };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--url') {
      opts.url = argv[++i];
      if (!opts.url) throw new Error('--url needs a value');
    } else if (arg === '--list') {
      opts.action = 'list';
    } else if (arg === '--call') {
      opts.tool = argv[++i];
      if (!opts.tool) throw new Error('--call needs a tool name');
      opts.action = 'call';
      // The arguments object is optional and positional, so only treat the next
      // token as JSON when it actually looks like it — otherwise
      // `--call some_tool` would swallow a following flag.
      const next = argv[i + 1];
      if (next !== undefined && next.trim().startsWith('{')) {
        opts.callArgs = JSON.parse(next);
        i += 1;
      } else {
        opts.callArgs = {};
      }
    } else if (arg === '--json') {
      opts.json = true;
    } else if (arg === '--timeout') {
      const seconds = Number(argv[++i]);
      if (!Number.isFinite(seconds) || seconds <= 0) throw new Error('--timeout needs a positive number of seconds');
      opts.timeoutMs = seconds * 1000;
    } else if (arg === '-h' || arg === '--help') {
      opts.action = 'help';
    } else {
      throw new Error(`unrecognized argument: ${arg}`);
    }
  }
  return opts;
}

/** Render a tools/call result: MCP returns an array of content blocks. */
function formatToolResult(result) {
  const blocks = (result && result.content) || [];
  const parts = blocks.map((block) => {
    if (block.type === 'text') return block.text;
    if (block.type === 'resource') return `[resource] ${JSON.stringify(block.resource)}`;
    return `[${block.type}] ${JSON.stringify(block)}`;
  });
  const body = parts.length ? parts.join('\n') : '(no content)';
  return result && result.isError ? `tool reported an error:\n${body}` : body;
}

function firstLine(text) {
  const line = String(text || '').split(/\r?\n/).find((l) => l.trim()) || '';
  return line.replace(/^#+\s*/, '').replace(/\s+/g, ' ').trim();
}

async function main() {
  let opts;
  try {
    opts = parseArgs(process.argv.slice(2));
  } catch (err) {
    process.stderr.write(`${err.message}\n\n${USAGE}`);
    return 2;
  }
  if (opts.action === 'help') {
    process.stdout.write(USAGE);
    return 0;
  }
  const client = new McpHttpClient(opts.url);
  if (opts.timeoutMs) client.timeoutMs = opts.timeoutMs;
  process.stderr.write(`Connecting to ${client.url} ...\n`);
  try {
    const init = await client.connect();
    const server = (init && init.serverInfo) || {};
    process.stderr.write(
      `Connected: ${server.name || '(unnamed)'} ${server.version || ''} ` +
        `| protocol ${init && init.protocolVersion} | session ${client.sessionId}\n`,
    );

    if (opts.action === 'call') {
      // A tool call can legitimately take minutes (Aspose Cloud does the work),
      // hence the long default timeout and the "still running" hint.
      process.stderr.write(`Calling ${opts.tool} ...\n`);
      const result = await client.callTool(opts.tool, opts.callArgs);
      process.stdout.write(opts.json ? `${JSON.stringify(result, null, 2)}\n` : `${formatToolResult(result)}\n`);
      // A tool-level failure arrives as a successful response with isError set,
      // so the exit code has to carry it — otherwise a script or CI job sees
      // "success" for a call that did not do the work.
      return result && result.isError ? 1 : 0;
    }

    const tools = await client.listTools();
    if (opts.json) {
      process.stdout.write(`${JSON.stringify({ server, session: client.sessionId, tools }, null, 2)}\n`);
      return 0;
    }
    process.stdout.write(`\n${tools.length} tool(s) available:\n\n`);
    for (const tool of tools) {
      process.stdout.write(`  ${tool.name}\n`);
      const summary = firstLine(tool.description);
      if (summary) process.stdout.write(`      ${summary}\n`);
    }
    process.stdout.write('\nCall one with:\n  node scripts/mcp_client.js --call <tool> \'{}\'\n');
    return 0;
  } catch (err) {
    process.stderr.write(`error: ${err.message}\n`);
    return 1;
  } finally {
    await client.close();
  }
}

main().then((code) => process.exit(code));
