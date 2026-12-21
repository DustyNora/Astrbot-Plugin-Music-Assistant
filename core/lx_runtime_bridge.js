"use strict";

/*
 * Minimal LX JavaScript host. Network requests are carried over JSON-lines RPC
 * and executed by the Python owner, which validates targets and applies the
 * configured HTTP client. The script itself receives only a vm context API.
 */

const vm = require("vm");
const readline = require("readline");
const crypto = require("crypto");

let nextRequestId = 1;
let nextTimerId = 1;
let requestCount = 0;
const MAX_REQUESTS = 96;
const MAX_LINE_BYTES = 2 * 1024 * 1024;
const pending = new Map();
const timers = new Map();
let outputChain = Promise.resolve();

function writeMessage(value) {
  let line;
  try {
    line = JSON.stringify(value) + "\n";
  } catch (error) {
    line = JSON.stringify({
      type: "result",
      ok: false,
      error: "bridge result is not serializable",
    }) + "\n";
  }
  if (Buffer.byteLength(line, "utf8") > MAX_LINE_BYTES) {
    return Promise.reject(new Error("bridge message too large"));
  }
  outputChain = outputChain.then(
    () => new Promise((resolve, reject) => {
      process.stdout.write(line, (error) => error ? reject(error) : resolve());
    })
  );
  return outputChain;
}

function logToStderr(message) {
  try {
    process.stderr.write(String(message).slice(0, 2000) + "\n");
  } catch (_) {
    // Logging must never break the source protocol.
  }
}

function scheduleTimer(callback, delay, repeat) {
  if (typeof callback !== "function") return 0;
  const id = nextTimerId++;
  const ms = Math.max(0, Math.min(60000, Number(delay) || 0));
  const entry = { callback, repeat, handle: null, delay: Math.max(4, ms) };
  const tick = () => {
    if (!timers.has(id)) return;
    try {
      entry.callback();
    } catch (error) {
      logToStderr(error && error.message ? error.message : error);
    }
    if (entry.repeat && timers.has(id)) {
      entry.handle = setTimeout(tick, entry.delay);
      if (entry.handle && typeof entry.handle.unref === "function") entry.handle.unref();
    } else {
      timers.delete(id);
    }
  };
  timers.set(id, entry);
  entry.handle = setTimeout(tick, ms);
  if (entry.handle && typeof entry.handle.unref === "function") entry.handle.unref();
  return id;
}

function clearTimer(id) {
  const entry = timers.get(Number(id));
  if (!entry) return;
  timers.delete(Number(id));
  clearTimeout(entry.handle);
}

function toHostBuffer(value) {
  if (typeof value === "string") return Buffer.from(value, "utf8");
  if (Array.isArray(value)) return Buffer.from(value.map((item) => Number(item) & 0xff));
  if (ArrayBuffer.isView(value)) {
    return Buffer.from(value.buffer, value.byteOffset, value.byteLength);
  }
  if (value instanceof ArrayBuffer) return Buffer.from(new Uint8Array(value));
  if (value == null) return Buffer.alloc(0);
  return Buffer.from(String(value), "utf8");
}

function hostMd5(value) {
  return crypto.createHash("md5").update(toHostBuffer(value)).digest("hex");
}

function hostSha256(value) {
  return crypto.createHash("sha256").update(toHostBuffer(value)).digest("hex");
}

function hostAesEncrypt(data, modeRaw, keyRaw, ivRaw) {
  let mode = String(modeRaw || "").trim().toLowerCase().replace(/_/g, "-");
  const keyBuf = toHostBuffer(keyRaw);
  let algorithm = mode;
  if (!/^aes-\d+-/.test(algorithm)) {
    const bits = keyBuf.length * 8;
    const short = mode.replace(/^aes-?/, "") || "ecb";
    algorithm = "aes-" + bits + "-" + short;
  }
  let ivBuf = null;
  if (!algorithm.endsWith("-ecb")) {
    if (ivRaw === "" || ivRaw == null) {
      ivBuf = Buffer.alloc(algorithm.includes("gcm") ? 12 : 16);
    } else {
      ivBuf = toHostBuffer(ivRaw);
    }
  }
  const cipher = algorithm.includes("gcm")
    ? crypto.createCipheriv(algorithm, keyBuf, ivBuf, { authTagLength: 16 })
    : crypto.createCipheriv(algorithm, keyBuf, ivBuf);
  const output = Buffer.concat([cipher.update(toHostBuffer(data)), cipher.final()]);
  return Array.from(output);
}

function hostRsaEncrypt(data, keyRaw) {
  const key = typeof keyRaw === "string" ? keyRaw : toHostBuffer(keyRaw).toString("utf8");
  const output = crypto.publicEncrypt(
    { key, padding: crypto.constants.RSA_PKCS1_PADDING },
    toHostBuffer(data)
  );
  return Array.from(output);
}

function receiveRpcResponse(message) {
  const id = Number(message && message.id);
  const entry = pending.get(id);
  if (!entry) return;
  pending.delete(id);
  try {
    const error = message.error ? String(message.error) : null;
    const responseJson = JSON.stringify(message.response || {});
    entry.callback(error, responseJson);
  } catch (error) {
    try {
      entry.callback(String(error && error.message ? error.message : error), "{}");
    } catch (_) {}
  }
}

function parseInit(initJson) {
  try {
    const value = JSON.parse(initJson || "{}");
    return value && typeof value === "object" && !Array.isArray(value) ? value : {};
  } catch (_) {
    return {};
  }
}

const RESULT_URL_KEYS = ["url", "musicUrl", "playUrl", "play_url", "hlsPlaylistUrl", "m3u8", "src", "data"];

function extractUrl(value, depth = 0) {
  if (depth > 5 || value == null) return null;
  if (typeof value === "string") return /^https?:\/\//i.test(value.trim()) ? value.trim() : null;
  if (Array.isArray(value)) {
    for (const item of value) {
      const found = extractUrl(item, depth + 1);
      if (found) return found;
    }
    return null;
  }
  if (typeof value === "object") {
    for (const key of RESULT_URL_KEYS) {
      const found = extractUrl(value[key], depth + 1);
      if (found) return found;
    }
  }
  return null;
}

function extractHeaders(value, depth = 0) {
  if (depth > 4 || value == null || typeof value !== "object") return null;
  if (Array.isArray(value)) return null;
  for (const key of ["headers", "header", "extraHeaders"]) {
    const candidate = value[key];
    if (candidate && typeof candidate === "object" && !Array.isArray(candidate)) {
      return candidate;
    }
  }
  for (const key of RESULT_URL_KEYS) {
    if (key === "url" || key === "src") continue;
    const found = extractHeaders(value[key], depth + 1);
    if (found) return found;
  }
  return null;
}

function extractErrorDetail(value) {
  if (!value || typeof value !== "object") return "";
  const message = value.error || value.message || value.msg || "";
  return typeof message === "string" ? message.slice(0, 500) : "";
}

const BOOTSTRAP = `(() => {
  const bridgeRequest = globalThis.__bridgeRequest;
  const bridgeCancel = globalThis.__bridgeCancel;
  const bridgeRegister = globalThis.__bridgeRegister;
  const bridgeSend = globalThis.__bridgeSend;
  const bridgeLog = globalThis.__bridgeLog;
  const bridgeSetTimer = globalThis.__bridgeSetTimer;
  const bridgeClearTimer = globalThis.__bridgeClearTimer;
  const hostMd5 = globalThis.__hostMd5;
  const hostSha256 = globalThis.__hostSha256;
  const hostAesEncrypt = globalThis.__hostAesEncrypt;
  const hostRsaEncrypt = globalThis.__hostRsaEncrypt;
  const scriptText = typeof globalThis.__bridgeScriptText === "string" ? globalThis.__bridgeScriptText : "";
  delete globalThis.__bridgeRequest;
  delete globalThis.__bridgeCancel;
  delete globalThis.__bridgeRegister;
  delete globalThis.__bridgeSend;
  delete globalThis.__bridgeLog;
  delete globalThis.__bridgeSetTimer;
  delete globalThis.__bridgeClearTimer;
  delete globalThis.__hostMd5;
  delete globalThis.__hostSha256;
  delete globalThis.__hostAesEncrypt;
  delete globalThis.__hostRsaEncrypt;
  delete globalThis.__bridgeScriptText;

  const B64_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

  function utf8Encode(text) {
    const str = String(text);
    const bytes = [];
    for (let i = 0; i < str.length; i += 1) {
      let code = str.charCodeAt(i);
      if (code >= 0xd800 && code <= 0xdbff && i + 1 < str.length) {
        const next = str.charCodeAt(i + 1);
        if (next >= 0xdc00 && next <= 0xdfff) {
          code = 0x10000 + ((code - 0xd800) << 10) + (next - 0xdc00);
          i += 1;
        }
      }
      if (code < 0x80) {
        bytes.push(code);
      } else if (code < 0x800) {
        bytes.push(0xc0 | (code >> 6), 0x80 | (code & 63));
      } else if (code < 0x10000) {
        bytes.push(0xe0 | (code >> 12), 0x80 | ((code >> 6) & 63), 0x80 | (code & 63));
      } else {
        bytes.push(
          0xf0 | (code >> 18),
          0x80 | ((code >> 12) & 63),
          0x80 | ((code >> 6) & 63),
          0x80 | (code & 63)
        );
      }
    }
    return bytes;
  }

  function utf8Decode(bytes) {
    let output = "";
    let i = 0;
    while (i < bytes.length) {
      const first = bytes[i++];
      if (first < 0x80) {
        output += String.fromCharCode(first);
        continue;
      }
      let code = 0xfffd;
      let extra = 0;
      if ((first & 0xe0) === 0xc0) {
        code = first & 0x1f;
        extra = 1;
      } else if ((first & 0xf0) === 0xe0) {
        code = first & 0x0f;
        extra = 2;
      } else if ((first & 0xf8) === 0xf0) {
        code = first & 0x07;
        extra = 3;
      } else {
        output += "\\ufffd";
        continue;
      }
      if (i + extra > bytes.length) {
        output += "\\ufffd";
        break;
      }
      let valid = true;
      for (let j = 0; j < extra; j += 1) {
        const next = bytes[i + j];
        if ((next & 0xc0) !== 0x80) {
          valid = false;
          break;
        }
        code = (code << 6) | (next & 0x3f);
      }
      if (!valid) {
        output += "\\ufffd";
        continue;
      }
      i += extra;
      if (code > 0x10ffff || (code >= 0xd800 && code <= 0xdfff)) code = 0xfffd;
      if (code > 0xffff) {
        code -= 0x10000;
        output += String.fromCharCode(0xd800 + (code >> 10), 0xdc00 + (code & 0x3ff));
      } else {
        output += String.fromCharCode(code);
      }
    }
    return output;
  }

  function bytesToBase64(bytes) {
    let output = "";
    for (let i = 0; i < bytes.length; i += 3) {
      const b0 = bytes[i];
      const has1 = i + 1 < bytes.length;
      const has2 = i + 2 < bytes.length;
      const b1 = has1 ? bytes[i + 1] : 0;
      const b2 = has2 ? bytes[i + 2] : 0;
      output += B64_CHARS.charAt(b0 >> 2);
      output += B64_CHARS.charAt(((b0 & 3) << 4) | (b1 >> 4));
      output += has1 ? B64_CHARS.charAt(((b1 & 15) << 2) | (b2 >> 6)) : "=";
      output += has2 ? B64_CHARS.charAt(b2 & 63) : "=";
    }
    return output;
  }

  function base64ToBytes(text) {
    const clean = String(text || "").replace(/[\\s\\r\\n]+/g, "");
    const output = [];
    let buffer = 0;
    let bits = 0;
    for (let i = 0; i < clean.length; i += 1) {
      const code = clean.charCodeAt(i);
      let value = -1;
      if (code >= 65 && code <= 90) value = code - 65;
      else if (code >= 97 && code <= 122) value = code - 71;
      else if (code >= 48 && code <= 57) value = code + 4;
      else if (code === 43 || code === 45) value = 62;
      else if (code === 47 || code === 95) value = 63;
      else continue;
      buffer = (buffer << 6) | value;
      bits += 6;
      if (bits >= 8) {
        bits -= 8;
        output.push((buffer >> bits) & 255);
      }
    }
    return output;
  }

  function bytesToHex(bytes) {
    let output = "";
    for (let i = 0; i < bytes.length; i += 1) {
      output += (bytes[i] < 16 ? "0" : "") + bytes[i].toString(16);
    }
    return output;
  }

  function hexToBytes(text) {
    const clean = String(text || "").replace(/[\\s\\r\\n]+/g, "").replace(/^0x/i, "");
    const output = [];
    for (let i = 0; i + 1 < clean.length; i += 2) {
      const value = parseInt(clean.slice(i, i + 2), 16);
      if (Number.isNaN(value)) throw new TypeError("Invalid hex string");
      output.push(value & 255);
    }
    return output;
  }

  function latin1Encode(text) {
    const str = String(text);
    const bytes = [];
    for (let i = 0; i < str.length; i += 1) bytes.push(str.charCodeAt(i) & 255);
    return bytes;
  }

  function latin1Decode(bytes) {
    let output = "";
    const chunk = 4096;
    for (let i = 0; i < bytes.length; i += chunk) {
      output += String.fromCharCode.apply(null, Array.prototype.slice.call(bytes, i, i + chunk));
    }
    return output;
  }

  function utf16leEncode(text) {
    const str = String(text);
    const bytes = [];
    for (let i = 0; i < str.length; i += 1) {
      const code = str.charCodeAt(i);
      bytes.push(code & 255, code >> 8);
    }
    return bytes;
  }

  function utf16leDecode(bytes) {
    let output = "";
    for (let i = 0; i + 1 < bytes.length; i += 2) {
      output += String.fromCharCode(bytes[i] | (bytes[i + 1] << 8));
    }
    return output;
  }

  function normalizeEncoding(encoding) {
    const raw = String(encoding || "utf8").toLowerCase().replace(/[-_]/g, "");
    if (raw === "" || raw === "utf8" || raw === "utf") return "utf8";
    if (raw === "base64" || raw === "base64url") return "base64";
    if (raw === "hex") return "hex";
    if (raw === "latin1" || raw === "binary" || raw === "ascii") return "latin1";
    if (raw === "ucs2" || raw === "utf16le" || raw === "utf16") return "utf16le";
    return "utf8";
  }

  function toByteArray(value) {
    if (value == null) return [];
    if (Array.isArray(value)) return value.map((item) => Number(item) & 255);
    if (typeof ArrayBuffer !== "undefined" && value instanceof ArrayBuffer) {
      return Array.prototype.slice.call(new Uint8Array(value));
    }
    if (typeof ArrayBuffer !== "undefined" && ArrayBuffer.isView && ArrayBuffer.isView(value)) {
      return Array.prototype.slice.call(new Uint8Array(value.buffer, value.byteOffset, value.byteLength));
    }
    if (typeof value === "object" && value.type === "Buffer" && Array.isArray(value.data)) {
      return value.data.map((item) => Number(item) & 255);
    }
    if (typeof value === "string") return utf8Encode(value);
    return Array.prototype.slice.call(value).map((item) => Number(item) & 255);
  }

  function encodeString(text, encoding) {
    const enc = normalizeEncoding(encoding);
    if (enc === "base64") return base64ToBytes(text);
    if (enc === "hex") return hexToBytes(text);
    if (enc === "latin1") return latin1Encode(text);
    if (enc === "utf16le") return utf16leEncode(text);
    return utf8Encode(text);
  }

  function decodeBytes(bytes, encoding) {
    const enc = normalizeEncoding(encoding);
    if (enc === "base64") return bytesToBase64(bytes);
    if (enc === "hex") return bytesToHex(bytes);
    if (enc === "latin1") return latin1Decode(bytes);
    if (enc === "utf16le") return utf16leDecode(bytes);
    return utf8Decode(bytes);
  }

  function makeBuffer(bytes) {
    const list = toByteArray(bytes);
    const out = new Uint8Array(list.length);
    for (let i = 0; i < list.length; i += 1) out[i] = list[i] & 255;
    Object.setPrototypeOf(out, BufferCtor.prototype);
    return out;
  }

  class BufferCtor extends Uint8Array {}

  BufferCtor.from = function (value, encoding) {
    if (typeof value === "string") return makeBuffer(encodeString(value, encoding));
    return makeBuffer(value);
  };
  BufferCtor.of = function () {
    return makeBuffer(Array.prototype.slice.call(arguments));
  };
  BufferCtor.alloc = function (size, fill, encoding) {
    const length = Math.max(0, Number(size) || 0);
    const out = makeBuffer(new Uint8Array(length));
    if (fill !== undefined && length > 0) {
      const pattern = typeof fill === "number"
        ? [fill & 255]
        : encodeString(String(fill), encoding);
      if (pattern.length) {
        for (let i = 0; i < length; i += 1) out[i] = pattern[i % pattern.length];
      }
    }
    return out;
  };
  BufferCtor.allocUnsafe = function (size) {
    return makeBuffer(new Uint8Array(Math.max(0, Number(size) || 0)));
  };
  BufferCtor.isBuffer = function (value) {
    return value instanceof BufferCtor || Boolean(
      value && typeof value === "object" && value.constructor &&
      value.constructor.name === "Buffer" && typeof value.length === "number"
    );
  };
  BufferCtor.isEncoding = function (encoding) {
    return ["utf8", "utf-8", "utf", "base64", "hex", "latin1", "binary", "ascii", "ucs2", "utf16le"].indexOf(
      String(encoding || "").toLowerCase()
    ) >= 0;
  };
  BufferCtor.byteLength = function (value, encoding) {
    if (typeof value !== "string") return toByteArray(value).length;
    return encodeString(value, encoding).length;
  };
  BufferCtor.concat = function (list, totalLength) {
    const chunks = (Array.isArray(list) ? list : []).map((item) => toByteArray(item));
    const length = totalLength === undefined
      ? chunks.reduce((sum, item) => sum + item.length, 0)
      : Math.max(0, Number(totalLength) || 0);
    const out = makeBuffer(new Uint8Array(length));
    let offset = 0;
    for (const chunk of chunks) {
      for (let i = 0; i < chunk.length && offset < length; i += 1) out[offset++] = chunk[i] & 255;
    }
    return out;
  };
  BufferCtor.prototype.toString = function (encoding, start, end) {
    const from = start === undefined ? 0 : Math.max(0, Math.min(this.length, Number(start) || 0));
    const to = end === undefined ? this.length : Math.max(from, Math.min(this.length, Number(end) || 0));
    const slice = Array.prototype.slice.call(this, from, to);
    return decodeBytes(slice, encoding);
  };
  BufferCtor.prototype.equals = function (other) {
    const a = toByteArray(this);
    const b = toByteArray(other);
    if (a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) if (a[i] !== b[i]) return false;
    return true;
  };
  BufferCtor.prototype.write = function (text, offset, length, encoding) {
    let start = 0;
    let max = this.length;
    let enc = encoding;
    if (typeof offset === "string") {
      enc = offset;
    } else if (offset !== undefined) {
      start = Math.max(0, Math.min(this.length, Number(offset) || 0));
      if (typeof length === "string") {
        enc = length;
      } else if (length !== undefined) {
        max = Math.max(0, Math.min(this.length, start + (Number(length) || 0)));
      }
    }
    const bytes = encodeString(String(text), enc);
    let written = 0;
    for (let i = 0; i < bytes.length && start + i < max; i += 1) {
      this[start + i] = bytes[i] & 255;
      written += 1;
    }
    return written;
  };
  globalThis.Buffer = BufferCtor;

  function toHostValue(value) {
    if (typeof value === "string") return value;
    return Array.prototype.slice.call(toByteArray(value));
  }

  function hostMd5Safe(value) {
    return String(hostMd5(toHostValue(value)));
  }
  function hostSha256Safe(value) {
    return String(hostSha256(toHostValue(value)));
  }
  function hostAesEncryptSafe(value, mode, key, iv) {
    const result = hostAesEncrypt(
      toHostValue(value),
      String(mode || ""),
      typeof key === "string" ? key : Array.prototype.slice.call(toByteArray(key)),
      iv == null ? "" : (typeof iv === "string" ? iv : Array.prototype.slice.call(toByteArray(iv)))
    );
    return makeBuffer(Array.isArray(result) ? result : []);
  }
  function hostRsaEncryptSafe(value, key) {
    const result = hostRsaEncrypt(
      toHostValue(value),
      typeof key === "string" ? key : Array.prototype.slice.call(toByteArray(key))
    );
    return makeBuffer(Array.isArray(result) ? result : []);
  }

  const events = { request: "request", inited: "inited" };
  function lxRequest(url, options, callback) {
    if (typeof options === "function") {
      callback = options;
      options = {};
    }
    const cb = typeof callback === "function" ? callback : function () {};
    const optionsJson = JSON.stringify(options && typeof options === "object" ? options : {});
    const requestId = bridgeRequest(String(url), optionsJson, (error, responseJson) => {
      let response = {};
      try { response = JSON.parse(responseJson || "{}"); } catch (_) {}
      if (response && typeof response === "object") {
        const bodyText = typeof response.body === "string"
          ? response.body
          : (response.body == null ? "" : JSON.stringify(response.body));
        if (response.raw === undefined) response.raw = bodyText;
        if (response.bodyText === undefined) response.bodyText = bodyText;
      }
      cb(error ? new Error(String(error)) : null, response, response.body);
    });
    return function cancelRequest() { bridgeCancel(requestId); };
  }
  function send(name, payload) {
    let payloadJson = "{}";
    try { payloadJson = JSON.stringify(payload == null ? {} : payload); } catch (_) {}
    bridgeSend(String(name), payloadJson);
  }
  function safeConsole() {
    const args = Array.prototype.slice.call(arguments);
    let text;
    try {
      text = args.map((value) => typeof value === "string" ? value : JSON.stringify(value)).join(" ");
    } catch (_) {
      text = "[unserializable log]";
    }
    bridgeLog(String(text));
  }

  const lxBufferUtils = {
    from(value, encoding) { return BufferCtor.from(value, encoding); },
    bufToString(value, encoding) {
      if (typeof value === "string") return BufferCtor.from(value, "utf8").toString(encoding);
      if (value == null) return "";
      return makeBuffer(value).toString(encoding);
    },
  };

  globalThis.lx = {
    EVENT_NAMES: events,
    request: lxRequest,
    on(name, handler) {
      if (typeof handler === "function") bridgeRegister(String(name), handler);
    },
    send,
    env: "desktop",
    version: "2.0.0",
    currentScriptInfo: {
      rawScript: scriptText,
      name: "",
      version: "",
      author: "",
      homepage: "",
      description: "",
    },
    utils: {
      buffer: lxBufferUtils,
      crypto: {
        md5: hostMd5Safe,
        sha256: hostSha256Safe,
        aesEncrypt: hostAesEncryptSafe,
        rsaEncrypt: hostRsaEncryptSafe,
      },
    },
  };
  globalThis.console = Object.freeze({
    log: safeConsole,
    info: safeConsole,
    warn: safeConsole,
    error: safeConsole,
    debug: safeConsole,
  });
  globalThis.setTimeout = function (fn, delay) {
    const args = Array.prototype.slice.call(arguments, 2);
    const callback = typeof fn === "function"
      ? function () { fn.apply(null, args); }
      : function () {};
    return bridgeSetTimer(callback, delay, false);
  };
  globalThis.setInterval = function (fn, delay) {
    const args = Array.prototype.slice.call(arguments, 2);
    const callback = typeof fn === "function"
      ? function () { fn.apply(null, args); }
      : function () {};
    return bridgeSetTimer(callback, delay, true);
  };
  globalThis.clearTimeout = function (id) { bridgeClearTimer(id); };
  globalThis.clearInterval = function (id) { bridgeClearTimer(id); };
  globalThis.btoa = function (input) {
    return bytesToBase64(latin1Encode(String(input)));
  };
  globalThis.atob = function (input) {
    return latin1Decode(base64ToBytes(String(input)));
  };
  globalThis.__bridgeLog = safeConsole;
  globalThis.__bridgeCaptureInit = globalThis.__lxCaptureInit;
})();`;

function firstLineError(error) {
  const text = error && error.message ? String(error.message) : String(error || "");
  return text.split(/\r?\n/)[0].slice(0, 500) || "unknown LX runtime error";
}

function isRateLimitText(text) {
  return /(?:\[HTTP\s*429\]|\bHTTP\s*429\b|\bstatus(?:Code)?\s*[:=]\s*429\b|\bcode\s*[:=]\s*429\b|\b429\b|too\s+many\s+requests|rate[\s-]*limit|请求过于频繁|请求太频繁|访问过于频繁|操作过于频繁|频率限制|触发频控|频控|限流)/i.test(
    String(text || "")
  );
}

async function main() {
  const state = {
    context: null,
    handler: null,
    initJson: "{}",
    requestCount: 0,
  };
  const handlers = new Map();
  const callQueue = [];
  let callRunning = false;

  function clearCallState() {
    for (const id of Array.from(timers.keys())) clearTimer(id);
    pending.clear();
  }

  function hostRequest(url, optionsJson, callback) {
    state.requestCount += 1;
    if (state.requestCount > MAX_REQUESTS) {
      callback("LX request limit exceeded", "{}");
      return 0;
    }
    let options = {};
    try { options = JSON.parse(String(optionsJson || "{}")); } catch (_) {}
    const id = nextRequestId++;
    pending.set(id, { callback });
    writeMessage({ type: "request", id, url: String(url), options })
      .catch((error) => {
        const entry = pending.get(id);
        if (entry) {
          pending.delete(id);
          try { entry.callback(String(error && error.message ? error.message : error), "{}"); } catch (_) {}
        }
      });
    return id;
  }

  function hostRegister(name, handler) {
    if (typeof handler === "function") handlers.set(String(name), handler);
  }

  function hostCancel(id) {
    const requestId = Number(id);
    if (!Number.isSafeInteger(requestId)) return;
    pending.delete(requestId);
  }

  function hostSend(name, payloadJson) {
    if (String(name) === "inited") state.initJson = String(payloadJson || "{}");
  }

  function bootScript(request) {
    const rawScript = String(request.script || "").replace(/^\uFEFF/, "");
    state.context = vm.createContext({
      __bridgeRequest: hostRequest,
      __bridgeCancel: hostCancel,
      __bridgeRegister: hostRegister,
      __bridgeSend: hostSend,
      __bridgeLog: (text) => logToStderr(String(text)),
      __bridgeSetTimer: (callback, delay, repeat) => scheduleTimer(callback, delay, Boolean(repeat)),
      __bridgeClearTimer: (id) => clearTimer(id),
      __hostMd5: hostMd5,
      __hostSha256: hostSha256,
      __hostAesEncrypt: hostAesEncrypt,
      __hostRsaEncrypt: hostRsaEncrypt,
      __bridgeScriptText: rawScript,
    }, {
      codeGeneration: { strings: false, wasm: false },
    });
    vm.runInContext(BOOTSTRAP, state.context, { timeout: 1000 });
    vm.runInContext(rawScript, state.context, {
      filename: "lx-source.js",
      displayErrors: true,
      timeout: 10000,
    });
    const handler = handlers.get("request");
    if (typeof handler !== "function") {
      throw new Error("LX source did not register a request handler");
    }
    state.handler = handler;
  }

  async function handleCall(message) {
    const callId = Number.isFinite(Number(message.id)) ? Number(message.id) : 0;
    state.requestCount = 0;
    const musicInfo = message.musicInfo && typeof message.musicInfo === "object" ? message.musicInfo : {};
    let response;
    try {
      const actionPayloadJson = JSON.stringify({
        action: "musicUrl",
        source: String(message.source || ""),
        info: { type: String(message.quality || "320k"), musicInfo },
      });
      const actionPayload = vm.runInContext(
        "JSON.parse(" + JSON.stringify(actionPayloadJson) + ")",
        state.context
      );
      const value = await Promise.resolve(state.handler(actionPayload));
      let result = null;
      try {
        const serialized = JSON.stringify(value);
        result = serialized ? JSON.parse(serialized) : null;
      } catch (_) {}
      const url = extractUrl(result);
      if (!url) {
        const errorText = extractErrorDetail(result) || "LX source returned no playable URL";
        response = {
          type: "result",
          id: callId,
          ok: false,
          error: errorText,
          rateLimited: isRateLimitText(errorText),
          init: parseInit(state.initJson),
        };
      } else {
        let headers = {};
        try {
          const rawHeaders = extractHeaders(result);
          if (rawHeaders) headers = JSON.parse(JSON.stringify(rawHeaders));
        } catch (_) {
          headers = {};
        }
        response = {
          type: "result",
          id: callId,
          ok: true,
          url,
          headers,
          init: parseInit(state.initJson),
        };
      }
    } catch (error) {
      const errorText = firstLineError(error);
      response = {
        type: "result",
        id: callId,
        ok: false,
        error: errorText,
        rateLimited: isRateLimitText(errorText),
        init: parseInit(state.initJson),
      };
    }
    clearCallState();
    await writeMessage(response);
  }

  async function drainCalls() {
    if (callRunning) return;
    callRunning = true;
    try {
      while (callQueue.length) {
        const message = callQueue.shift();
        try {
          await handleCall(message);
        } catch (error) {
          logToStderr("bridge call failed: " + (error && error.message ? error.message : error));
        }
      }
    } finally {
      callRunning = false;
    }
  }

  const lines = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
  let booted = false;

  lines.on("line", (line) => {
    if (Buffer.byteLength(line, "utf8") > MAX_LINE_BYTES) {
      if (!booted) {
        booted = true;
        writeMessage({ type: "boot_error", error: "initial request too large" })
          .catch(() => {})
          .finally(() => process.exit(0));
      } else {
        logToStderr("ignored oversized bridge message");
      }
      return;
    }
    if (!booted) {
      booted = true;
      try {
        const request = JSON.parse(line);
        if (!request || typeof request.script !== "string") throw new Error("missing LX script");
        bootScript(request);
        writeMessage({ type: "ready", init: parseInit(state.initJson) }).catch((error) => {
          logToStderr("failed to report LX runtime ready: " + (error && error.message ? error.message : error));
        });
      } catch (error) {
        writeMessage({ type: "boot_error", error: firstLineError(error) })
          .catch(() => {})
          .finally(() => process.exit(0));
      }
      return;
    }
    let message;
    try {
      message = JSON.parse(line);
    } catch (error) {
      logToStderr("invalid bridge message: " + (error && error.message ? error.message : error));
      return;
    }
    if (!message || typeof message !== "object") return;
    if (message.type === "call") {
      callQueue.push(message);
      drainCalls();
      return;
    }
    if (message.type === "shutdown") {
      clearCallState();
      process.exit(0);
    }
    receiveRpcResponse(message);
  });

  lines.on("close", () => {
    clearCallState();
    process.exit(0);
  });
}

main().catch((error) => {
  const text = firstLineError(error);
  writeMessage({ type: "boot_error", error: text })
    .catch(() => {})
    .finally(() => process.exit(0));
});
