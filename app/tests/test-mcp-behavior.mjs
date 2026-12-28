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
      if (url.pathname === '/v1/messages/text' && body.textSha256 !== TEXT_SHA256) {
        return refuse(400, { error: 'X-Text-SHA256 does not match the received UTF-8 text' });
      }
      if ((url.pathname === '/v1/messages/file' || url.pathname === '/v1/messages/image') && !body.fileSha256) {
        return refuse(400, { error: 'X-File-SHA256 is required' });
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

    // Without WECHAT_MCP_FILE_ROOT, filePath must be refused (blocks local secret exfiltration)
    const blockedKey = `gateway-rules-no-root-${'k'.repeat(16)}`;
    const blockedRes = await client.callTool({
      name: 'wechat_send_file',
      arguments: { receiver: 'wxid_a', filePath: path.join(runtime, 'api-key.txt'), idempotencyKey: blockedKey }
    });
    assert.equal(Boolean(blockedRes.isError), true);
    assert.match(blockedRes.content[0].text, /WECHAT_MCP_FILE_ROOT/);

    // Invalid base64 must be refused strictly
    const badB64Res = await client.callTool({
      name: 'wechat_send_file',
      arguments: { receiver: 'wxid_a', fileName: 'x.txt', contentBase64: 'not@valid!b64', idempotencyKey: `gateway-rules-b64-${'l'.repeat(16)}` }
    });
    assert.equal(Boolean(badB64Res.isError), true);
    assert.match(badB64Res.content[0].text, /strict base64/);

    // With WECHAT_MCP_FILE_ROOT set to a dedicated outbox dir, valid files inside it work,
    // while files outside it or inside runtimeHome or with disallowed source extensions are refused.
    const outbox = fs.mkdtempSync(path.join(os.tmpdir(), 'wechat-mcp-outbox-'));
    const samplePng = path.join(outbox, 'shot.png');
    const secretKeyFile = path.join(outbox, 'id_rsa');
    fs.writeFileSync(samplePng, Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]));
    fs.writeFileSync(secretKeyFile, 'PRIVATE');
    const outboxClient = new Client({ name: 'mcp-outbox-test', version: '1.0.0' });
    await outboxClient.connect(new StdioClientTransport({
      command: process.execPath, args: [modulePath], stderr: 'inherit',
      env: { ...process.env, WECHAT_MCP_TEST_MODE: '', WECHAT_MCP_FILE_ROOT: outbox }
    }));
    try {
      const imgKey = `gateway-rules-img-${'m'.repeat(16)}`;
      const imgRes = await outboxClient.callTool({
        name: 'wechat_send_image',
        arguments: { receiver: 'wxid_a', filePath: samplePng, idempotencyKey: imgKey }
      });
      assert.equal(Boolean(imgRes.isError), false, imgRes.content[0].text);
      assert.equal(bodies.get(imgKey).fileName, 'shot.png');
      assert.equal(bodies.get(imgKey).fileSha256.length, 64);

      // Renaming an extensionless secret file to notes.txt must still be refused
      const renameRes = await outboxClient.callTool({
        name: 'wechat_send_file',
        arguments: { receiver: 'wxid_a', filePath: secretKeyFile, fileName: 'notes.txt', idempotencyKey: `gateway-rules-ext-${'o'.repeat(16)}` }
      });
      assert.equal(Boolean(renameRes.isError), true);
      assert.match(renameRes.content[0].text, /Source file extension/);

      // Reading api-key.txt from gateway runtimeHome must be refused
      const keyRes = await outboxClient.callTool({
        name: 'wechat_send_file',
        arguments: { receiver: 'wxid_a', filePath: path.join(runtime, 'api-key.txt'), idempotencyKey: `gateway-rules-home-${'p'.repeat(16)}` }
      });
      assert.equal(Boolean(keyRes.isError), true);
      assert.match(keyRes.content[0].text, /runtime directory|WECHAT_MCP_FILE_ROOT/);
    } finally {
      await outboxClient.close();
      fs.rmSync(outbox, { recursive: true, force: true });
    }

    const pdfKey = `gateway-rules-pdf-${'n'.repeat(16)}`;
    const pdfRes = await client.callTool({
      name: 'wechat_send_file',
      arguments: {
        receiver: 'wxid_a', fileName: 'notice.pdf',
        contentBase64: Buffer.from('%PDF-1.4').toString('base64'),
        idempotencyKey: pdfKey
      }
    });
    assert.equal(Boolean(pdfRes.isError), false, pdfRes.content[0].text);
    assert.equal(bodies.get(pdfKey).fileName, 'notice.pdf');
  } finally {
    await client.close();
  }

  process.stdout.write('MCP_BEHAVIOR_TEST=PASS scenarios=11\n');
} finally {
  await new Promise((resolve) => server.close(resolve));
  fs.rmSync(runtime, { recursive: true, force: true });
}
