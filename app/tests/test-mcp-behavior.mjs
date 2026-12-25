import assert from 'node:assert/strict';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { Client } from '@modelcontextprotocol/client';
import { StdioClientTransport } from '@modelcontextprotocol/client/stdio';

const runtime = fs.mkdtempSync(path.join(os.tmpdir(), 'wechat-mcp-test-'));
fs.writeFileSync(path.join(runtime, 'api-key.txt'), 'k'.repeat(40), 'utf8');
const calls = new Map();
const bump = (key, method) => {
  const row = calls.get(key) || { POST: 0, GET: 0 };
  row[method] += 1;
  calls.set(key, row);
  return row[method];
};

// Line ends as a client may send them, and gateway.text_sha256() of the same text
// (test_gateway_v4.py checks the gateway against this pair).
const TEXT = '第一行\r\n第二行\r尾行\n\n';
const TEXT_SHA256 = '8cb27d6de8a41cb01ed0819d2524041d205bd5ab9181abf01eadff964ede6dd3';
const bodies = new Map();

const server = http.createServer(async (request, response) => {
  const url = new URL(request.url, 'http://127.0.0.1');
  const key = request.headers['idempotency-key'] || url.searchParams.get('key') || '';
  const count = bump(key, request.method);
  if (request.method === 'POST') {
    let raw = '';
    for await (const chunk of request.setEncoding('utf8')) raw += chunk;
    const body = JSON.parse(raw);
    bodies.set(key, body);
    if (key.includes('gateway-rules')) {
      // what the real gateway checks before it takes a text
      const refuse = (status, payload) => {
        response.writeHead(status, { 'content-type': 'application/json' });
        response.end(JSON.stringify(payload));
      };
      if (body.receiver.endsWith('@chatroom') && !body.confirmation) {
        return refuse(400, { status: 'rejected', error: 'group sends require a confirmation field (1-64 chars)' });
      }
      if (body.textSha256 !== TEXT_SHA256) {
        return refuse(400, { error: 'X-Text-SHA256 does not match the received UTF-8 text' });
      }
      if (key.includes('paused')) return refuse(423, { status: 'blocked', error: 'writes are paused' });
      return refuse(200, { status: 'verified', idempotency_key: key });
    }
    if (key.includes('bad400')) {
      response.writeHead(400, { 'content-type': 'application/json' });
      return response.end(JSON.stringify({ error: 'fixture validation error' }));
    }
    if (key.includes('retry503')) {
      response.writeHead(503, { 'content-type': 'application/json' });
      return response.end(JSON.stringify({
        status: 'failed_retryable', detail: { error: 'fixture predispatch' }
      }));
    }
    request.socket.destroy();
    return;
  }
  if (key.includes('poll401')) {
    response.writeHead(401, { 'content-type': 'application/json' });
    return response.end(JSON.stringify({ error: 'fixture unauthorized' }));
  }
  if (key.includes('no-status') || (key.includes('eventual') && count === 1)) {
    response.writeHead(404, { 'content-type': 'application/json' });
    return response.end(JSON.stringify({ error: 'not visible yet' }));
  }
  response.writeHead(200, { 'content-type': 'application/json' });
  return response.end(JSON.stringify({ status: 'verified', idempotency_key: key }));
});

await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
try {
  const address = server.address();
  process.env.WECHAT_GATEWAY_HOME = runtime;
  process.env.WECHAT_GATEWAY_URL = `http://127.0.0.1:${address.port}/`;
  process.env.WECHAT_MCP_TEST_MODE = '1';
  const modulePath = path.resolve(
    path.dirname(fileURLToPath(import.meta.url)), '..', 'src', 'mcp-server.mjs'
  );
  const { sendTextAndPoll } = await import(pathToFileURL(modulePath));

  const badKey = `bad400-${'a'.repeat(24)}`;
  const badStarted = Date.now();
  await assert.rejects(
    sendTextAndPoll({ receiver: 'filehelper', text: 'fixture', idempotencyKey: badKey }),
    /HTTP 400: fixture validation error/
  );
  assert.ok(Date.now() - badStarted < 1000);
  assert.deepEqual(calls.get(badKey), { POST: 1, GET: 0 });

  const retryKey = `retry503-${'b'.repeat(24)}`;
  await assert.rejects(
    sendTextAndPoll({ receiver: 'filehelper', text: 'fixture', idempotencyKey: retryKey }),
    /can be retried.*fixture predispatch/
  );
  assert.deepEqual(calls.get(retryKey), { POST: 1, GET: 0 });

  const eventualKey = `eventual-${'c'.repeat(24)}`;
  const eventual = await sendTextAndPoll({
    receiver: 'filehelper', text: 'fixture', idempotencyKey: eventualKey
  });
  assert.equal(eventual.status, 'verified');
  assert.deepEqual(calls.get(eventualKey), { POST: 1, GET: 2 });

  const unauthorizedKey = `poll401-${'d'.repeat(24)}`;
  await assert.rejects(
    sendTextAndPoll({ receiver: 'filehelper', text: 'fixture', idempotencyKey: unauthorizedKey }),
    /HTTP 401: fixture unauthorized/
  );
  assert.deepEqual(calls.get(unauthorizedKey), { POST: 1, GET: 1 });

  // No answer to the request and no record of it yet: it may still have been sent.
  await assert.rejects(
    sendTextAndPoll({
      receiver: 'filehelper', text: 'fixture', idempotencyKey: `no-status-${'f'.repeat(24)}`
    }, { waitMs: 1_000 }),
    /outcome is unknown .*wechat_send_status and the same idempotencyKey/
  );

  // The tool itself, over stdio, against the checks above.
  const client = new Client({ name: 'mcp-behavior-test', version: '1.0.0' });
  await client.connect(new StdioClientTransport({
    command: process.execPath, args: [modulePath], stderr: 'inherit',
    env: { ...process.env, WECHAT_MCP_TEST_MODE: '' }
  }));
  const send = async (name, args) => {
    const key = `gateway-rules-${name}-${'e'.repeat(16)}`;
    const result = await client.callTool({
      name: 'wechat_send_text', arguments: { text: TEXT, idempotencyKey: key, ...args }
    });
    return { key, failed: Boolean(result.isError), text: result.content[0].text };
  };
  try {
    const person = await send('person', { receiver: 'wxid_a' });
    assert.equal(person.failed, false, person.text);
    assert.deepEqual(bodies.get(person.key), { receiver: 'wxid_a', text: TEXT, textSha256: TEXT_SHA256 });

    const group = { receiver: '900001@chatroom' };
    const unconfirmed = await send('group-unconfirmed', group);
    assert.equal(unconfirmed.failed, true);
    assert.match(unconfirmed.text, /refused the send \(rejected\): group sends require a confirmation/);
    const confirmed = await send('group-confirmed', { ...group, confirmation: 'approved by the owner' });
    assert.equal(confirmed.failed, false, confirmed.text);
    assert.equal(bodies.get(confirmed.key).confirmation, 'approved by the owner');

    const paused = await send('paused', { receiver: 'wxid_a' });
    assert.equal(paused.failed, true);
    assert.match(paused.text, /refused the send \(blocked\): writes are paused/);
    assert.deepEqual(calls.get(paused.key), { POST: 1, GET: 0 });
  } finally {
    await client.close();
  }

  process.stdout.write('MCP_BEHAVIOR_TEST=PASS scenarios=9\n');
} finally {
  await new Promise((resolve) => server.close(resolve));
  fs.rmSync(runtime, { recursive: true, force: true });
}
