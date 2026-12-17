/* PocketDesk 隨身桌面：極簡 MQTT 3.1.1 over WebSocket 用戶端 (無相依)
 * 給 launcher.html (讀電腦位置) 與 remote.html (WebRTC 交握) 使用。
 * 支援：CONNECT / SUBSCRIBE / UNSUBSCRIBE / PUBLISH (QoS 0、1，可 retain) / 收 retained 訊息 / PING / DISCONNECT。
 * 不支援 QoS 2 (訂閱時最多要求 QoS 1，broker 就不會送 QoS 2)。
 *
 *   const c = new MqttLite('wss://broker.emqx.io:8084/mqtt', { clientId: MqttLite.randomId('pd-c-') });
 *   c.onmessage = (topic, bytes, info) => { ... MqttLite.text(bytes) ... };   // info = {retain, qos}
 *   c.onclose = err => { ... };
 *   await c.connect(); await c.subscribe(topic, 1); await c.publish(topic, 'text', { qos: 1 }); c.close();
 */
(function (root) {
  'use strict';

  const MAX_PACKET = 1024 * 1024;     // 收到超過 1 MB 的封包視為異常
  const te = new TextEncoder();
  const td = new TextDecoder();

  // ---------------------------------------------------------------- 編碼工具
  function concat(parts) {
    let n = 0;
    for (const p of parts) n += p.length;
    const out = new Uint8Array(n);
    let o = 0;
    for (const p of parts) { out.set(p, o); o += p.length; }
    return out;
  }
  function u16(n) { return Uint8Array.of((n >> 8) & 255, n & 255); }
  function str(s) {
    const b = te.encode(String(s));
    if (b.length > 65535) throw new Error('字串太長');
    return concat([u16(b.length), b]);
  }
  function remLen(n) {  // 剩餘長度：變長編碼 (最多 4 bytes)
    const out = [];
    do {
      let d = n % 128;
      n = Math.floor(n / 128);
      if (n > 0) d |= 128;
      out.push(d);
    } while (n > 0);
    return Uint8Array.from(out);
  }
  function packet(first, body) { return concat([Uint8Array.of(first), remLen(body.length), body]); }
  function toBytes(payload) {
    if (payload instanceof Uint8Array) return payload;
    if (payload instanceof ArrayBuffer) return new Uint8Array(payload);
    return te.encode(payload == null ? '' : String(payload));
  }
  function randHex(nBytes) {
    const b = new Uint8Array(nBytes);
    try { crypto.getRandomValues(b); } catch (e) { for (let i = 0; i < nBytes; i++) b[i] = Math.floor(Math.random() * 256); }
    return Array.from(b, x => x.toString(16).padStart(2, '0')).join('');
  }

  // ---------------------------------------------------------------- 用戶端
  class MqttLite {
    constructor(url, opts) {
      opts = opts || {};
      this.url = url;
      this.clientId = opts.clientId || MqttLite.randomId('pd-c-');
      this.keepalive = Math.max(5, Math.min(600, opts.keepalive || 30));
      this.clean = opts.clean !== false;
      this.username = opts.username;
      this.password = opts.password;
      this.timeout = opts.timeout || 10000;
      this.WS = opts.WebSocket || root.WebSocket;   // 測試時可注入假的 WebSocket
      this.onmessage = null;
      this.onclose = null;
      this.ws = null;
      this.connected = false;
      this._buf = new Uint8Array(0);
      this._pid = 0;
      this._waits = new Map();     // packetId → {resolve, reject, timer}
      this._connWait = null;
      this._pingTimer = null;
      this._pingSent = 0;
      this._closed = false;
    }

    static randomId(prefix) { return (prefix || '') + randHex(8); }
    static text(bytes) { try { return td.decode(bytes); } catch (e) { return ''; } }

    // ------------------------------------------------ 連線
    connect() {
      if (this.ws) return Promise.reject(new Error('已連線或已關閉'));
      return new Promise((resolve, reject) => {
        const timer = setTimeout(() => this._fail(new Error('connect timeout')), this.timeout);
        this._connWait = { resolve, reject, timer };
        let ws;
        try {
          ws = new this.WS(this.url, ['mqtt']);
        } catch (e) {
          this._fail(e);
          return;
        }
        this.ws = ws;
        ws.binaryType = 'arraybuffer';
        ws.onopen = () => {
          let flags = this.clean ? 0x02 : 0;
          const tail = [str(this.clientId)];
          if (this.username != null) { flags |= 0x80; tail.push(str(this.username)); }
          if (this.password != null) { flags |= 0x40; tail.push(str(this.password)); }
          const body = concat([str('MQTT'), Uint8Array.of(4, flags), u16(this.keepalive), ...tail]);
          this._send(packet(0x10, body));
        };
        ws.onmessage = e => this._onData(e.data);
        ws.onerror = () => this._fail(new Error('websocket error'));
        ws.onclose = () => this._fail(new Error('closed'));
      });
    }

    subscribe(topic, qos) {
      qos = qos === 1 ? 1 : 0;
      const pid = this._nextPid();
      const body = concat([u16(pid), str(topic), Uint8Array.of(qos)]);
      return this._request(pid, packet(0x82, body)).then(code => {
        if (code === 0x80) throw new Error('subscribe rejected');
        return code;
      });
    }

    unsubscribe(topic) {
      const pid = this._nextPid();
      return this._request(pid, packet(0xA2, concat([u16(pid), str(topic)])));
    }

    publish(topic, payload, opts) {
      opts = opts || {};
      const qos = opts.qos === 1 ? 1 : 0;
      const first = 0x30 | (qos << 1) | (opts.retain ? 1 : 0);
      const data = toBytes(payload);
      if (qos === 0) {
        if (!this.connected) return Promise.reject(new Error('not connected'));
        this._send(packet(first, concat([str(topic), data])));
        return Promise.resolve();
      }
      const pid = this._nextPid();
      return this._request(pid, packet(first, concat([str(topic), u16(pid), data])));
    }

    close() {
      if (this._closed) return;
      if (this.connected) { try { this._send(Uint8Array.of(0xE0, 0)); } catch (e) {} }
      this._fail(null);
    }

    // ------------------------------------------------ 內部
    _nextPid() { this._pid = this._pid % 65535 + 1; return this._pid; }

    _send(bytes) {
      const ws = this.ws;
      if (!ws || ws.readyState !== 1) throw new Error('not connected');
      ws.send(bytes);
    }

    _request(pid, bytes) {
      if (!this.connected) return Promise.reject(new Error('not connected'));
      return new Promise((resolve, reject) => {
        const timer = setTimeout(() => {
          this._waits.delete(pid);
          reject(new Error('timeout'));
        }, this.timeout);
        this._waits.set(pid, { resolve, reject, timer });
        try { this._send(bytes); } catch (e) { clearTimeout(timer); this._waits.delete(pid); reject(e); }
      });
    }

    _settle(pid, value) {
      const w = this._waits.get(pid);
      if (!w) return;
      this._waits.delete(pid);
      clearTimeout(w.timer);
      w.resolve(value);
    }

    _onData(data) {
      if (this._closed) return;
      let chunk;
      if (data instanceof ArrayBuffer) chunk = new Uint8Array(data);
      else if (ArrayBuffer.isView(data)) chunk = new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
      else return;   // broker 不會送文字訊框
      this._buf = this._buf.length ? concat([this._buf, chunk]) : chunk;
      // 一個 WebSocket 訊框可能含多個 / 半個 MQTT 封包
      for (;;) {
        const b = this._buf;
        if (b.length < 2) return;
        let len = 0, mul = 1, i = 1, byte;
        do {
          if (i >= b.length) return;      // 長度欄位還沒收齊
          if (i > 4) { this._fail(new Error('bad packet')); return; }
          byte = b[i++];
          len += (byte & 127) * mul;
          mul *= 128;
        } while (byte & 128);
        if (len > MAX_PACKET) { this._fail(new Error('packet too big')); return; }
        if (b.length < i + len) return;
        const pkt = b.subarray(i, i + len);
        const first = b[0];
        this._buf = b.subarray(i + len);
        try { this._handle(first, pkt); } catch (e) { this._fail(e); return; }
        if (this._closed) return;
      }
    }

    _handle(first, p) {
      const type = first >> 4;
      if (type === 2) {             // CONNACK
        const rc = p.length >= 2 ? p[1] : 255;
        const w = this._connWait;
        if (rc !== 0) { this._fail(new Error('connack ' + rc)); return; }
        this.connected = true;
        this._connWait = null;
        if (w) { clearTimeout(w.timer); w.resolve(); }
        this._startPing();
      } else if (type === 3) {      // PUBLISH
        const qos = (first >> 1) & 3;
        const retain = !!(first & 1);
        if (p.length < 2) throw new Error('bad publish');
        const tl = (p[0] << 8) | p[1];
        let o = 2 + tl;
        if (p.length < o) throw new Error('bad publish');
        const topic = td.decode(p.subarray(2, o));
        let pid = 0;
        if (qos > 0) {
          if (p.length < o + 2) throw new Error('bad publish');
          pid = (p[o] << 8) | p[o + 1];
          o += 2;
        }
        const payload = p.slice(o);
        if (qos === 1) this._send(packet(0x40, u16(pid)));      // PUBACK
        else if (qos === 2) throw new Error('qos2 not supported');
        if (typeof this.onmessage === 'function') {
          try { this.onmessage(topic, payload, { retain, qos }); } catch (e) { setTimeout(() => { throw e; }); }
        }
      } else if (type === 4 || type === 11) {   // PUBACK / UNSUBACK
        if (p.length >= 2) this._settle((p[0] << 8) | p[1], 0);
      } else if (type === 9) {      // SUBACK
        if (p.length >= 3) this._settle((p[0] << 8) | p[1], p[2]);
      } else if (type === 13) {     // PINGRESP
        this._pingSent = 0;
      }
      // 其他類型 (伺服器不該送) 忽略
    }

    _startPing() {
      clearInterval(this._pingTimer);
      const ka = this.keepalive * 1000;
      this._pingTimer = setInterval(() => {
        if (!this.connected) return;
        const now = Date.now();
        if (this._pingSent && now - this._pingSent > ka) { this._fail(new Error('ping timeout')); return; }
        if (!this._pingSent) {
          try { this._send(Uint8Array.of(0xC0, 0)); this._pingSent = now; } catch (e) { this._fail(e); }
        }
      }, ka / 2);
    }

    _fail(err) {
      if (this._closed) return;
      this._closed = true;
      this.connected = false;
      clearInterval(this._pingTimer);
      const ws = this.ws;
      if (ws) {
        ws.onopen = ws.onmessage = ws.onerror = ws.onclose = null;
        try { ws.close(); } catch (e) {}
      }
      const e = err || new Error('closed');
      const cw = this._connWait;
      this._connWait = null;
      if (cw) { clearTimeout(cw.timer); cw.reject(e); }
      for (const w of this._waits.values()) { clearTimeout(w.timer); w.reject(e); }
      this._waits.clear();
      if (typeof this.onclose === 'function') {
        try { this.onclose(err); } catch (x) {}
      }
    }
  }

  root.MqttLite = MqttLite;
  if (typeof module === 'object' && module.exports) module.exports = MqttLite;
})(typeof window !== 'undefined' ? window : globalThis);
