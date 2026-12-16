/**
 * Zero-dependency RFC 6455 WebSocket Server & Client for Chengmen Collab Server.
 * Uses only Node.js built-ins (`node:crypto`, `node:events`, `node:http`, `node:net`).
 */

import { createHash, randomBytes } from 'node:crypto';
import { EventEmitter } from 'node:events';
import { request as httpRequest } from 'node:http';
import { request as httpsRequest } from 'node:https';

const WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11';
const MAX_FRAG_CHUNKS = 256;

function truncateUtf8Bytes(raw, maxBytes = 123) {
  const buf = Buffer.from(String(raw || ''), 'utf-8');
  if (buf.length <= maxBytes) return buf;
  let end = maxBytes;
  while (end > 0 && (buf[end] & 0xc0) === 0x80) {
    end -= 1;
  }
  return buf.subarray(0, end);
}

export const WS_STATE = {
  OPEN: 1,
  CLOSING: 2,
  CLOSED: 3,
};

function computeAcceptKey(secKey) {
  return createHash('sha1').update(String(secKey).trim() + WS_GUID).digest('base64');
}

function encodeFrame(opcode, payloadBuf, { mask = false, fin = true } = {}) {
  const payload = Buffer.isBuffer(payloadBuf) ? payloadBuf : Buffer.from(payloadBuf || '', 'utf-8');
  const len = payload.length;
  let headerLen = 2;
  if (len >= 126 && len < 65536) headerLen += 2;
  else if (len >= 65536) headerLen += 8;
  if (mask) headerLen += 4;

  const out = Buffer.allocUnsafe(headerLen + len);
  out[0] = (fin ? 0x80 : 0x00) | (opcode & 0x0f);

  let offset = 2;
  if (len < 126) {
    out[1] = (mask ? 0x80 : 0x00) | len;
  } else if (len < 65536) {
    out[1] = (mask ? 0x80 : 0x00) | 126;
    out.writeUInt16BE(len, 2);
    offset = 4;
  } else {
    out[1] = (mask ? 0x80 : 0x00) | 127;
    out.writeBigUInt64BE(BigInt(len), 2);
    offset = 10;
  }

  if (mask) {
    const maskKey = randomBytes(4);
    maskKey.copy(out, offset);
    offset += 4;
    for (let i = 0; i < len; i++) {
      out[offset + i] = payload[i] ^ maskKey[i & 3];
    }
  } else {
    payload.copy(out, offset);
  }
  return out;
}

export class WebSocketConnection extends EventEmitter {
  constructor(socket, { isServer = true, maxPayloadBytes = 4 * 1024 * 1024, headBuf = null } = {}) {
    super();
    this.socket = socket;
    this.isServer = isServer;
    this.maxPayloadBytes = maxPayloadBytes;
    this.readyState = WS_STATE.OPEN;
    this.isAlive = true;
    this.missedHeartbeats = 0;
    this._buffer = Buffer.alloc(0);
    this._fragOpcode = null;
    this._fragChunks = [];
    this._fragTotal = 0;
    this._closedEmitted = false;
    this._earlyMessages = [];
    this._drainingEarly = false;

    this.on('newListener', (event) => {
      if (event === 'message' && this._earlyMessages.length > 0 && !this._drainingEarly) {
        this._drainingEarly = true;
        queueMicrotask(() => {
          this._drainingEarly = false;
          while (this._earlyMessages.length > 0 && this.listenerCount('message') > 0) {
            const nextMsg = this._earlyMessages.shift();
            this.emit('message', nextMsg);
          }
        });
      }
    });

    socket.setNoDelay(true);
    try {
      if (typeof socket.setKeepAlive === 'function') {
        socket.setKeepAlive(true, 15000);
      }
    } catch {}

    socket.on('data', (chunk) => this._onData(chunk));
    socket.on('error', (err) => {
      if (this.listenerCount('error') > 0) this.emit('error', err);
      this._finalizeClose(1006, err?.message || 'socket error');
    });
    socket.on('close', () => {
      this._finalizeClose(1006, '');
    });
    socket.on('end', () => {
      this._finalizeClose(1000, '');
    });

    if (headBuf && headBuf.length > 0) {
      queueMicrotask(() => this._onData(headBuf));
    }
  }

  send(data) {
    if (this.readyState !== WS_STATE.OPEN || this.socket.destroyed) return false;
    const text = typeof data === 'string' ? data : JSON.stringify(data);
    const frame = encodeFrame(0x01, Buffer.from(text, 'utf-8'), { mask: !this.isServer });
    try {
      this.socket.write(frame);
      return true;
    } catch {
      return false;
    }
  }

  ping(payload = '') {
    if (this.readyState !== WS_STATE.OPEN || this.socket.destroyed) return false;
    const frame = encodeFrame(0x09, Buffer.from(payload, 'utf-8'), { mask: !this.isServer });
    try {
      this.socket.write(frame);
      return true;
    } catch {
      return false;
    }
  }

  pong(payloadBuf = Buffer.alloc(0)) {
    if (this.readyState !== WS_STATE.OPEN || this.socket.destroyed) return false;
    const frame = encodeFrame(0x0a, payloadBuf, { mask: !this.isServer });
    try {
      this.socket.write(frame);
      return true;
    } catch {
      return false;
    }
  }

  close(code = 1000, reason = '') {
    if (this.readyState === WS_STATE.CLOSED) return;
    const wasOpen = this.readyState === WS_STATE.OPEN;
    this.readyState = WS_STATE.CLOSING;
    if (wasOpen && !this.socket.destroyed) {
      const reasonBuf = truncateUtf8Bytes(reason, 123);
      const payload = Buffer.allocUnsafe(2 + reasonBuf.length);
      payload.writeUInt16BE(code & 0xffff, 0);
      reasonBuf.copy(payload, 2);
      try {
        this.socket.write(encodeFrame(0x08, payload, { mask: !this.isServer }));
      } catch {
        // ignore write failure during close
      }
      try {
        this.socket.end();
      } catch {
        // ignore
      }
    }
    this._finalizeClose(code, reason);
  }

  terminate() {
    this.readyState = WS_STATE.CLOSED;
    try {
      this.socket.destroy();
    } catch {
      // ignore
    }
    this._finalizeClose(1006, 'terminated');
  }

  _finalizeClose(code, reason) {
    this.readyState = WS_STATE.CLOSED;
    if (this._closedEmitted) return;
    this._closedEmitted = true;
    this.emit('close', code, reason);
  }

  _onData(chunk) {
    if (this.readyState === WS_STATE.CLOSED) return;
    this._buffer = this._buffer.length ? Buffer.concat([this._buffer, chunk]) : chunk;

    while (this._buffer.length >= 2) {
      const b0 = this._buffer[0];
      const b1 = this._buffer[1];
      const fin = (b0 & 0x80) !== 0;
      const opcode = b0 & 0x0f;
      const masked = (b1 & 0x80) !== 0;
      let payloadLen = b1 & 0x7f;
      let offset = 2;

      if (payloadLen === 126) {
        if (this._buffer.length < 4) return;
        payloadLen = this._buffer.readUInt16BE(2);
        offset = 4;
      } else if (payloadLen === 127) {
        if (this._buffer.length < 10) return;
        const bigLen = this._buffer.readBigUInt64BE(2);
        if (bigLen > BigInt(this.maxPayloadBytes)) {
          this.close(1009, 'Payload too large');
          return;
        }
        payloadLen = Number(bigLen);
        offset = 10;
      }

      if (payloadLen > this.maxPayloadBytes) {
        this.close(1009, 'Payload too large');
        return;
      }

      if (this.isServer && !masked) {
        this.close(1002, 'Client frames must be masked');
        return;
      }

      const maskLen = masked ? 4 : 0;
      const frameTotal = offset + maskLen + payloadLen;
      if (this._buffer.length < frameTotal) return;

      let payload;
      if (masked) {
        const maskKey = this._buffer.subarray(offset, offset + 4);
        const raw = this._buffer.subarray(offset + 4, frameTotal);
        payload = Buffer.allocUnsafe(payloadLen);
        for (let i = 0; i < payloadLen; i++) {
          payload[i] = raw[i] ^ maskKey[i & 3];
        }
      } else {
        payload = Buffer.from(this._buffer.subarray(offset, frameTotal));
      }

      this._buffer = this._buffer.subarray(frameTotal);
      this._handleFrame(fin, opcode, payload);
      if (this.readyState !== WS_STATE.OPEN) return;
    }
  }

  _handleFrame(fin, opcode, payload) {
    // Control frames (0x8..0xF) MUST NOT be fragmented and MUST have payload <= 125 bytes (RFC 6455 §5.5)
    if (opcode >= 0x08) {
      if (!fin || payload.length > 125) {
        this.close(1002, 'Invalid control frame');
        return;
      }
    }
    // Control frames (0x8..0xF) may arrive between fragmented data frames
    if (opcode === 0x08) {
      let code = 1000;
      let reason = '';
      if (payload.length >= 2) {
        code = payload.readUInt16BE(0);
        reason = payload.subarray(2).toString('utf-8');
      }
      this.close(code, reason);
      return;
    }
    if (opcode === 0x09) {
      this.isAlive = true;
      this.missedHeartbeats = 0;
      this.pong(payload);
      return;
    }
    if (opcode === 0x0a) {
      this.isAlive = true;
      this.missedHeartbeats = 0;
      this.emit('pong', payload);
      return;
    }

    if (opcode === 0x01 || opcode === 0x02) {
      this.isAlive = true;
      this.missedHeartbeats = 0;
      if (this._fragOpcode !== null) {
        this.close(1002, 'Interleaved data frame during fragmented message');
        return;
      }
      if (fin) {
        this._emitMessage(opcode === 0x01 ? payload.toString('utf-8') : payload);
      } else {
        this._fragOpcode = opcode;
        this._fragChunks = [payload];
        this._fragTotal = payload.length;
      }
      return;
    }

    if (opcode === 0x00) {
      this.isAlive = true;
      this.missedHeartbeats = 0;
      if (this._fragOpcode === null) {
        this.close(1002, 'Unexpected continuation frame');
        return;
      }
      if (this._fragChunks.length >= MAX_FRAG_CHUNKS) {
        this.close(1009, 'Too many message fragments');
        return;
      }
      this._fragTotal += payload.length;
      if (this._fragTotal > this.maxPayloadBytes) {
        this.close(1009, 'Fragmented message too large');
        return;
      }
      this._fragChunks.push(payload);
      if (fin) {
        const merged = Buffer.concat(this._fragChunks);
        const op = this._fragOpcode;
        this._fragOpcode = null;
        this._fragChunks = [];
        this._fragTotal = 0;
        this._emitMessage(op === 0x01 ? merged.toString('utf-8') : merged);
      }
      return;
    }

    this.close(1002, 'Unsupported opcode');
  }

  _emitMessage(msg) {
    if (this.listenerCount('message') > 0) {
      this.emit('message', msg);
    } else if (this._earlyMessages.length < 256) {
      this._earlyMessages.push(msg);
    }
  }
}

function rejectUpgrade(socket, statusCode, message) {
  try {
    const body = String(message || 'Upgrade rejected');
    socket.write(
      `HTTP/1.1 ${statusCode} ${statusCode === 403 ? 'Forbidden' : statusCode === 404 ? 'Not Found' : 'Bad Request'}\r\n` +
      'Content-Type: text/plain; charset=utf-8\r\n' +
      `Content-Length: ${Buffer.byteLength(body)}\r\n` +
      'Connection: close\r\n\r\n' +
      body,
    );
    socket.destroy();
  } catch {
    // ignore
  }
}

/**
 * Attach an RFC 6455 WebSocket upgrade handler onto an existing `http.Server`.
 */
export function attachWebSocketServer(
  httpServer,
  {
    onUpgrade,
    onConnection,
    maxPayloadBytes = 4 * 1024 * 1024,
    heartbeatMs = 25000,
    maxMissedHeartbeats = 3,
  } = {},
) {
  const clients = new Set();
  const missLimit = Math.max(1, Number(maxMissedHeartbeats) || 3);

  const heartbeatTimer = heartbeatMs > 0
    ? setInterval(() => {
        for (const ws of clients) {
          if (!ws.isAlive) {
            ws.missedHeartbeats = (ws.missedHeartbeats || 0) + 1;
            if (ws.missedHeartbeats >= missLimit) {
              ws.terminate();
              clients.delete(ws);
              continue;
            }
          } else {
            ws.missedHeartbeats = 0;
          }
          ws.isAlive = false;
          ws.ping('hb');
        }
      }, heartbeatMs)
    : null;
  if (heartbeatTimer && typeof heartbeatTimer.unref === 'function') {
    heartbeatTimer.unref();
  }

  httpServer.on('upgrade', async (req, socket, head) => {
    const onPreError = () => {};
    socket.on('error', onPreError);
    try {
      const upgradeHdr = String(req.headers.upgrade || '').toLowerCase();
      const wsKey = req.headers['sec-websocket-key'];
      if (upgradeHdr !== 'websocket' || !wsKey) {
        rejectUpgrade(socket, 400, 'Invalid WebSocket upgrade request');
        return;
      }

      let context = {};
      if (typeof onUpgrade === 'function') {
        const res = await onUpgrade(req);
        if (socket.destroyed) return;
        if (!res || res.ok === false) {
          rejectUpgrade(socket, res?.status || 403, res?.error || 'Forbidden');
          return;
        }
        context = res.context || res;
      }
      if (socket.destroyed) return;

      const accept = computeAcceptKey(wsKey);
      socket.write(
        'HTTP/1.1 101 Switching Protocols\r\n' +
        'Upgrade: websocket\r\n' +
        'Connection: Upgrade\r\n' +
        `Sec-WebSocket-Accept: ${accept}\r\n\r\n`,
      );

      socket.removeListener('error', onPreError);
      const ws = new WebSocketConnection(socket, {
        isServer: true,
        maxPayloadBytes,
        headBuf: head,
      });
      clients.add(ws);
      ws.on('close', () => clients.delete(ws));

      if (typeof onConnection === 'function') {
        onConnection(ws, req, context);
      }
    } catch (err) {
      rejectUpgrade(socket, 500, err?.message || 'Upgrade error');
    }
  });

  httpServer.on('close', () => {
    if (heartbeatTimer) clearInterval(heartbeatTimer);
    for (const ws of clients) {
      ws.close(1001, 'Server shutting down');
    }
    clients.clear();
  });

  return {
    clients,
    closeAll() {
      if (heartbeatTimer) clearInterval(heartbeatTimer);
      for (const ws of clients) ws.close(1001, 'Server shutting down');
      clients.clear();
    },
  };
}

/**
 * Lightweight RFC 6455 WebSocket client (zero dependencies) for testing & CLI connectors.
 */
export function connectWebSocket(wsUrl, headers = {}, timeoutMs = 8000) {
  return new Promise((resolve, reject) => {
    const parsed = new URL(wsUrl);
    const isSecure = parsed.protocol === 'wss:' || parsed.protocol === 'https:';
    const key = randomBytes(16).toString('base64');
    const expectedAccept = computeAcceptKey(key);

    const reqFn = isSecure ? httpsRequest : httpRequest;
    const req = reqFn({
      hostname: parsed.hostname,
      port: parsed.port || (isSecure ? 443 : 80),
      path: `${parsed.pathname}${parsed.search}`,
      method: 'GET',
      headers: {
        Connection: 'Upgrade',
        Upgrade: 'websocket',
        'Sec-WebSocket-Version': '13',
        'Sec-WebSocket-Key': key,
        ...headers,
      },
    });

    const timer = setTimeout(() => {
      req.destroy();
      reject(new Error(`WebSocket connect timed out (${timeoutMs}ms)`));
    }, timeoutMs);

    req.on('upgrade', (res, socket, head) => {
      clearTimeout(timer);
      const accept = String(res.headers['sec-websocket-accept'] || '').trim();
      if (accept !== expectedAccept) {
        socket.destroy();
        reject(new Error('Invalid Sec-WebSocket-Accept header'));
        return;
      }
      const ws = new WebSocketConnection(socket, { isServer: false, headBuf: head });
      resolve(ws);
    });

    req.on('response', (res) => {
      clearTimeout(timer);
      let body = '';
      res.on('data', (c) => { body += c.toString('utf-8'); });
      res.on('end', () => {
        reject(new Error(`WebSocket upgrade rejected (HTTP ${res.statusCode}): ${body.trim()}`));
      });
    });

    req.on('error', (err) => {
      clearTimeout(timer);
      reject(err);
    });

    req.end();
  });
}
