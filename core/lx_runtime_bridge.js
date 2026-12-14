"use strict";

/*
 * Minimal LX JavaScript host. Network requests are carried over JSON-lines RPC
 * and executed by the Python owner, which validates targets and applies the
 * configured HTTP client. The script itself receives only a vm context API.
 */

const fs = require("fs");
const vm = require("vm");
const readline = require("readline");

let nextRequestId = 1;
let nextTimerId = 1;
let requestCount = 0;
const MAX_REQUESTS = 96;
const MAX_LINE_BYTES = 2 * 1024 * 1024;
const pending = new Map();
const timers = new Map();
let outputChain = Promise.resolve();

function writeMessage(value) {
  const line = JSON.stringify(value) + "\n";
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

function makeInputReader() {
  let resolveInitial;
  let rejectInitial;
  let sawInitial = false;
  const initial = new Promise((resolve, reject) => {
    resolveInitial = resolve;
    rejectInitial = reject;
  });
  const lines = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
  lines.on("line", (line) => {
    if (Buffer.byteLength(line, "utf8") > MAX_LINE_BYTES) {
      if (!sawInitial) {
        sawInitial = true;
        rejectInitial(new Error("initial request too large"));
      } else {
        logToStderr("ignored oversized bridge response");
      }
      return;
    }
    if (!sawInitial) {
      sawInitial = true;
      resolveInitial(line);
      return;
    }
    try {
      receiveRpcResponse(JSON.parse(line));
    } catch (error) {
      logToStderr("invalid bridge response: " + (error && error.message));
    }
  });
  lines.on("close", () => {
    if (!sawInitial) rejectInitial(new Error("missing initial request"));
  });
  return initial;
}

const BOOTSTRAP = `(() => {
  const bridgeRequest = globalThis.__bridgeRequest;
  const bridgeCancel = globalThis.__bridgeCancel;
  const bridgeRegister = globalThis.__bridgeRegister;
  const bridgeSend = globalThis.__bridgeSend;
  const bridgeLog = globalThis.__bridgeLog;
  const bridgeSetTimer = globalThis.__bridgeSetTimer;
  const bridgeClearTimer = globalThis.__bridgeClearTimer;
  delete globalThis.__bridgeRequest;
  delete globalThis.__bridgeCancel;
  delete globalThis.__bridgeRegister;
  delete globalThis.__bridgeSend;
  delete globalThis.__bridgeLog;
  delete globalThis.__bridgeSetTimer;
  delete globalThis.__bridgeClearTimer;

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
        if (response.raw === undefined) {
          try { response.raw = typeof response.body === "string" ? response.body : JSON.stringify(response.body || ""); } catch (_) {}
        }
        if (response.bodyText === undefined) {
          try { response.bodyText = typeof response.body === "string" ? response.body : JSON.stringify(response.body || ""); } catch (_) {}
        }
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
  function safeConsole(...args) {
    let text;
    try {
      text = args.map((value) => typeof value === "string" ? value : JSON.stringify(value)).join(" ");
    } catch (_) {
      text = "[unserializable log]";
    }
    bridgeLog(String(text));
  }

  globalThis.lx = {
    EVENT_NAMES: events,
    request: lxRequest,
    on(name, handler) {
      if (typeof handler === "function") bridgeRegister(String(name), handler);
    },
    send,
    currentScriptInfo: {},
    utils: {
      buffer: {
        from(value) { return String(value); },
        bufToString(value, encoding) {
          const text = String(value);
          if (String(encoding || "").toLowerCase() === "base64") {
            return globalThis.btoa(unescape(encodeURIComponent(text)));
          }
          return text;
        }
      }
    }
  };
  globalThis.console = Object.freeze({
    log: safeConsole,
    info: safeConsole,
    warn: safeConsole,
    error: safeConsole,
    debug: safeConsole
  });
  globalThis.setTimeout = function (fn, delay) { return bridgeSetTimer(fn, delay, false); };
  globalThis.setInterval = function (fn, delay) { return bridgeSetTimer(fn, delay, true); };
  globalThis.clearTimeout = function (id) { bridgeClearTimer(id); };
  globalThis.clearInterval = function (id) { bridgeClearTimer(id); };
  globalThis.btoa = function (input) {
    const chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=";
    let output = "";
    for (let i = 0; i < input.length;) {
      const a = input.charCodeAt(i++);
      const b = i < input.length ? input.charCodeAt(i++) : NaN;
      const c = i < input.length ? input.charCodeAt(i++) : NaN;
      const e1 = a >> 2;
      const e2 = ((a & 3) << 4) | (b >> 4);
      const e3 = Number.isNaN(b) ? 64 : (((b & 15) << 2) | (c >> 6));
      const e4 = Number.isNaN(c) ? 64 : (c & 63);
      output += chars.charAt(e1) + chars.charAt(e2) + chars.charAt(e3) + chars.charAt(e4);
    }
    return output;
  };
  globalThis.atob = function (input) {
    const chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=";
    let output = "";
    const text = String(input).replace(/[^A-Za-z0-9+/=]/g, "");
    for (let i = 0; i < text.length;) {
      const e1 = chars.indexOf(text.charAt(i++));
      const e2 = chars.indexOf(text.charAt(i++));
      const e3 = chars.indexOf(text.charAt(i++));
      const e4 = chars.indexOf(text.charAt(i++));
      const a = (e1 << 2) | (e2 >> 4);
      const b = ((e2 & 15) << 4) | (e3 >> 2);
      const c = ((e3 & 3) << 6) | e4;
      output += String.fromCharCode(a);
      if (e3 !== 64 && e3 !== -1) output += String.fromCharCode(b);
      if (e4 !== 64 && e4 !== -1) output += String.fromCharCode(c);
    }
    return output;
  };
  globalThis.__bridgeLog = safeConsole;
  globalThis.__bridgeCaptureInit = globalThis.__lxCaptureInit;
})();`;

async function main() {
  const initialLine = await makeInputReader();
  const request = JSON.parse(initialLine);
  if (!request || typeof request.script !== "string") throw new Error("missing LX script");

  let context;
  let initJson = "{}";
  const handlers = new Map();
  const hostRequest = (url, optionsJson, callback) => {
    requestCount += 1;
    if (requestCount > MAX_REQUESTS) {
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
  };
  const hostRegister = (name, handler) => {
    if (typeof handler === "function") handlers.set(String(name), handler);
  };
  const hostCancel = (id) => {
    const requestId = Number(id);
    if (!Number.isSafeInteger(requestId)) return;
    pending.delete(requestId);
  };
  const hostSend = (name, payloadJson) => {
    if (String(name) === "inited") initJson = String(payloadJson || "{}");
  };
  const hostLog = (text) => logToStderr(String(text));
  const hostSetTimer = (callback, delay, repeat) => scheduleTimer(callback, delay, Boolean(repeat));
  const hostClearTimer = (id) => clearTimer(id);

  context = vm.createContext({
    __bridgeRequest: hostRequest,
    __bridgeCancel: hostCancel,
    __bridgeRegister: hostRegister,
    __bridgeSend: hostSend,
    __bridgeLog: hostLog,
    __bridgeSetTimer: hostSetTimer,
    __bridgeClearTimer: hostClearTimer,
  }, {
    codeGeneration: { strings: false, wasm: false },
  });
  vm.runInContext(BOOTSTRAP, context, { timeout: 1000 });

  const script = request.script.replace(/^\uFEFF/, "");
  vm.runInContext(script, context, {
    filename: "lx-source.js",
    displayErrors: true,
    timeout: 10000,
  });

  let init = {};
  try { init = JSON.parse(initJson || "{}"); } catch (_) {}
  const handler = handlers.get("request");
  if (typeof handler !== "function") throw new Error("LX source did not register a request handler");

  const musicInfo = request.musicInfo && typeof request.musicInfo === "object" ? request.musicInfo : {};
  const actionPayloadJson = JSON.stringify({
    action: "musicUrl",
    source: String(request.source || ""),
    info: { type: String(request.quality || "320k"), musicInfo },
  });
  const actionPayload = vm.runInContext("JSON.parse(" + JSON.stringify(actionPayloadJson) + ")", context);
  const value = await Promise.resolve(handler(actionPayload));
  let result = null;
  try {
    const serialized = JSON.stringify(value);
    result = serialized ? JSON.parse(serialized) : null;
  } catch (_) {}

  let url = null;
  const findUrl = (value, depth = 0) => {
    if (depth > 5 || value == null) return null;
    if (typeof value === "string") return /^https?:\/\//i.test(value) ? value : null;
    if (Array.isArray(value)) {
      for (const item of value) {
        const found = findUrl(item, depth + 1);
        if (found) return found;
      }
      return null;
    }
    if (typeof value === "object") {
      for (const key of ["url", "musicUrl", "playUrl", "play_url", "src", "data"]) {
        const found = findUrl(value[key], depth + 1);
        if (found) return found;
      }
    }
    return null;
  };
  url = findUrl(result);
  if (!url) throw new Error("LX source returned no playable URL");
  await writeMessage({ type: "result", ok: true, url, init });
}

main().catch(async (error) => {
  try {
    await writeMessage({
      type: "result",
      ok: false,
      error: error && error.message ? String(error.message) : String(error),
    });
  } catch (_) {}
}).finally(() => {
  for (const id of Array.from(timers.keys())) clearTimer(id);
  for (const entry of pending.values()) {
    try { entry.callback("runtime closed", "{}"); } catch (_) {}
  }
  pending.clear();
  process.exit(0);
});
