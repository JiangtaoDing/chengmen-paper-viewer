// Exercise the shipped browser bundle against a minimal MCP Apps message host.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';
import test from 'node:test';

const source = readFileSync(new URL('./mcp_bridge.js', import.meta.url), 'utf8');
async function open(displayMode, availableDisplayModes) {
  const requests = [];
  const listeners = new Set();
  const window = {
    addEventListener(name, fn) { if (name === 'message') listeners.add(fn); },
    removeEventListener(name, fn) { listeners.delete(fn); },
    parent: {
      postMessage({ method, id, params }) {
        if (id == null) return;
        let result;
        if (method === 'ui/initialize') {
          result = {
            protocolVersion: params.protocolVersion,
            hostInfo: { name: 'test', version: '1' },
            hostCapabilities: { serverTools: {} },
            hostContext: { displayMode, availableDisplayModes },
          };
        } else if (method === 'ui/request-display-mode') {
          requests.push(params.mode);
          result = { mode: params.mode };
        } else throw new Error(method);
        queueMicrotask(() => {
          for (const fn of listeners) fn({
            source: window.parent, origin: 'https://example.org',
            data: { jsonrpc: '2.0', id, result },
          });
        });
      },
    },
  };
  runInNewContext(source, { window, console: {...console, debug() {}}, requestAnimationFrame() {}, document: {body: {}, documentElement: {}}, ResizeObserver: class { observe() {} }, setTimeout, clearTimeout,
    AbortController, URL, TextEncoder, TextDecoder, structuredClone,
    queueMicrotask, setInterval, clearInterval, DOMException, crypto: globalThis.crypto,
  }, { filename: 'mcp_bridge.js' });
  await window.__CHENGMEN_MCP_BRIDGE__.ready;
  await new Promise(resolve => setImmediate(resolve));
  return requests;
}

test('chat cards request the native panel once', async () => {
  assert.deepEqual(await open('inline', ['inline', 'fullscreen']), ['fullscreen']);
});
test('an open panel is not reopened', async () => {
  assert.deepEqual(await open('fullscreen', ['fullscreen']), []);
});
test('inline-only hosts are respected', async () => {
  assert.deepEqual(await open('inline', ['inline']), []);
});
