import assert from 'node:assert/strict';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const runtime = fs.mkdtempSync(path.join(os.tmpdir(), 'wechat-mcp-test-'));
fs.writeFileSync(path.join(runtime, 'api-key.txt'), 'k'.repeat(40), 'utf8');
const calls = new Map();
const bump = (key, method) => {
  const row = calls.get(key) || { POST: 0, GET: 0 };
  row[method] += 1;
  calls.set(key, row);
  return row[method];
};

const server = http.createServer((request, response) => {
  const url = new URL(request.url, 'http://127.0.0.1');
  const key = request.headers['idempotency-key'] || url.searchParams.get('key') || '';
  const count = bump(key, request.method);
  if (request.method === 'POST') {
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
  if (key.includes('eventual') && count === 1) {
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

  process.stdout.write('MCP_BEHAVIOR_TEST=PASS scenarios=4\n');
} finally {
  await new Promise((resolve) => server.close(resolve));
  fs.rmSync(runtime, { recursive: true, force: true });
}
