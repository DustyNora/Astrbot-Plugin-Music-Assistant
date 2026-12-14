import { bridge, storage } from "./api.js";
import { showAboutDialog } from "./about-dialog.js";
import { createAudition } from "./audition.js";
import { icon } from "./icons.js";
import { createLoginManager } from "./login-manager.js";

const t = (key, fallback) => bridge.t(`views.music.${key}`, fallback ?? key);

// 把底层报错翻译成人话：空响应体基本是「插件更新后没重载」导致前后端不一致
function apiErrorText(error) {
  const raw = String(error?.message || error || "");
  if (/Failed to execute 'json'|Unexpected end of JSON|JSON\.parse/i.test(raw)) {
    return t(
      "backendMismatch",
      "后端没有返回数据：多半是插件刚更新还没重载，请在插件管理里重载插件后重试",
    );
  }
  return raw || t("actionFailed", "操作失败");
}

const $ = (id) => document.getElementById(id);
const view = $("view");
const dialog = $("dialog");
const dialogBody = $("dialog-body");
const THEME_KEY = "astrbot.music.console.theme";

const VIEWS = {
  overview: {
    title: () => t("navOverview", "总览"),
    sub: () => t("overviewSub", "插件运行状态、音源表现与最近请求"),
  },
  sources: {
    title: () => t("navSources", "音源"),
    sub: () => t("sourcesSub", "已启用的音源、登录状态与能力"),
  },
  activity: {
    title: () => t("navActivity", "运行记录"),
    sub: () => t("activitySub", "最近的搜索、解析与发送请求，随插件重启清空"),
  },
  library: {
    title: () => t("navLibrary", "资源库"),
    sub: () => t("librarySub", "播放历史、收藏与歌单数据"),
  },
  tools: {
    title: () => t("navTools", "维护"),
    sub: () => t("toolsSub", "重载、整理与运行环境诊断"),
  },
};

const KIND_LABELS = {
  search: () => t("kindSearch", "搜索"),
  resolve: () => t("kindResolve", "解析"),
  download: () => t("kindDownload", "下载"),
  send: () => t("kindSend", "发送"),
  login: () => t("kindLogin", "登录"),
};

const MODE_LABELS = {
  native_card: "原生卡片",
  ark_card: "卡片消息",
  record_link: "语音链接",
  record_local: "语音文件",
  file_link: "文件链接",
  file_local: "音频文件",
  text: "文本链接",
  button: "按钮",
  image: "图片",
  none: "关闭",
};

const SOURCE_LABELS = {
  netease: "网易云",
  qqmusic: "QQ 音乐",
  kugou: "酷狗",
  kuwo: "酷我",
  lx: "LX",
  wy: "网易云",
  tx: "QQ 音乐",
  kg: "酷狗",
  kw: "酷我",
  mg: "咪咕",
  migu: "咪咕",
  qs: "汽水",
};

const state = {
  view: "overview",
  data: null,
  events: [],
  eventsLoaded: false,
  filter: { kind: "", ok: "" },
  lxBuiltinExpanded: false,
  lxProbeMode: "current", // "current" = 检测当前音源；"auto" = 自动匹配全部音源
  voiceEnv: null, // /console/voice/env 的结果（ffmpeg / pilk 状态）
  voiceInstalling: "", // 正在安装的语音依赖（pilk / ffmpeg）
  settings: { sections: [], loaded: false, saving: false, draft: null },
  library: {
    tab: "history",
    items: [],
    total: 0,
    playlists: [],
    openId: "",
    songs: [],
    loading: false,
  },
  songs: new Map(),
  loading: false,
  auto: true,
  timer: 0,
  live: true,
};

/* ---------- formatting ---------- */
const esc = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (char) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char],
  );
const numeric = new Intl.NumberFormat("zh-CN");
const num = (value) => numeric.format(Number(value) || 0);

function bytes(value) {
  const size = Number(value) || 0;
  if (size < 1024) return `${size} B`;
  const units = ["KB", "MB", "GB"];
  let result = size / 1024;
  let index = 0;
  while (result >= 1024 && index < units.length - 1) {
    result /= 1024;
    index += 1;
  }
  return `${result.toFixed(result >= 100 ? 0 : 1)} ${units[index]}`;
}

function duration(seconds) {
  const value = Math.max(0, Math.floor(Number(seconds) || 0));
  if (value < 60) return `${value} 秒`;
  if (value < 3600) return `${Math.floor(value / 60)} 分 ${value % 60} 秒`;
  if (value < 86400) {
    return `${Math.floor(value / 3600)} 小时 ${Math.floor((value % 3600) / 60)} 分`;
  }
  return `${Math.floor(value / 86400)} 天 ${Math.floor((value % 86400) / 3600)} 小时`;
}

const ms = (value) => {
  const time = Number(value) || 0;
  return time < 1000 ? `${time} ms` : `${(time / 1000).toFixed(1)} s`;
};

const clock = (stamp) => {
  const date = new Date((Number(stamp) || 0) * 1000);
  const sameDay = date.toDateString() === new Date().toDateString();
  return sameDay
    ? date.toLocaleTimeString("zh-CN", { hour12: false })
    : `${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")} ${String(
        date.getHours(),
      ).padStart(2, "0")}:${String(date.getMinutes()).padStart(2, "0")}`;
};

const dayTime = (stamp) => {
  if (!stamp) return "—";
  const date = new Date(Number(stamp) * 1000);
  const pad = (value) => String(value).padStart(2, "0");
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(
    date.getMinutes(),
  )}`;
};

const label = (code) => SOURCE_LABELS[code] || code || "—";

/* ---------- chrome ---------- */
function hydrateIcons(scope = document) {
  for (const node of scope.querySelectorAll("[data-icon]")) {
    node.innerHTML = icon(node.dataset.icon);
  }
}

function applyStaticText() {
  for (const node of document.querySelectorAll("[data-text]")) {
    node.textContent = t(node.dataset.text, node.textContent);
  }
}

function applyTheme() {
  const saved = storage.get(THEME_KEY);
  document.documentElement.dataset.theme =
    saved || (window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
}

function toggleTheme() {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  storage.set(THEME_KEY, next);
  document.documentElement.dataset.theme = next;
}

function toast(message, isError = false) {
  const node = $("toast");
  node.textContent = message;
  node.classList.toggle("is-error", Boolean(isError));
  node.classList.add("is-open");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => node.classList.remove("is-open"), 2600);
}

function markLive(ok) {
  state.live = ok;
  $("live").classList.toggle("is-off", !ok);
  $("live").lastElementChild.textContent = ok
    ? t("live", "已连接")
    : t("liveError", "连接失败");
}

/* ---------- dialog ---------- */
let dialogSerial = 0;

function showDialog(title, body, actions = []) {
  dialogSerial += 1;
  dialogBody.dataset.request = String(dialogSerial);
  $("dialog-title").textContent = title;
  dialogBody.replaceChildren(body);
  const footer = $("dialog-footer");
  footer.replaceChildren();
  for (const item of actions) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = `btn${item.primary ? " btn-accent" : ""}${
      item.danger ? " btn-danger" : ""
    }`;
    button.textContent = item.label;
    button.addEventListener("click", () => item.action?.());
    footer.append(button);
  }
  if (!dialog.open) dialog.showModal();
  return dialogSerial;
}

const closeDialog = () => dialog.close();

function confirmAction(title, message, okLabel, danger = true) {
  return new Promise((resolve) => {
    let settled = false;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      resolve(value);
    };
    const body = document.createElement("p");
    body.textContent = message;
    showDialog(title, body, [
      {
        label: t("cancel", "取消"),
        action: () => {
          finish(false);
          closeDialog();
        },
      },
      {
        label: okLabel,
        primary: !danger,
        danger,
        action: () => {
          finish(true);
          closeDialog();
        },
      },
    ]);
    dialog.addEventListener("close", () => finish(false), { once: true });
  });
}

/* ---------- data ---------- */
async function loadOverview({ silent = false } = {}) {
  if (state.loading) return;
  state.loading = true;
  if (!silent && !state.data) render();
  try {
    state.data = await bridge.apiGet("console/overview", {});
    if (state.settings.loaded && view.querySelector("[data-setting]")) {
      // 保留未保存的设置编辑，避免自动刷新把它们冲掉
      state.settings.draft = harvestSettingsDraft();
    }
    markLive(true);
    render();
    loadVoiceEnv();
    if (!state.settings.loaded) loadSettings({ silent: true });
  } catch (error) {
    markLive(false);
    if (!silent) toast(error?.message || t("loadError", "加载失败"), true);
    if (!state.data) renderError(error);
  } finally {
    state.loading = false;
  }
}

async function loadEvents() {
  const query = { limit: 200 };
  if (state.filter.kind) query.kind = state.filter.kind;
  if (state.filter.ok) query.ok = state.filter.ok;
  try {
    const result = await bridge.apiGet("console/events", query);
    state.events = result.events || [];
  } catch (error) {
    state.events = [];
    toast(error?.message || t("loadError", "加载失败"), true);
  }
  state.eventsLoaded = true;
  render();
}

async function loadVoiceEnv() {
  try {
    state.voiceEnv = await bridge.apiGet("console/voice/env", {});
  } catch (error) {
    state.voiceEnv = null;
  }
  render();
}

async function loadSettings({ silent = false } = {}) {
  try {
    const result = await bridge.apiGet("console/settings", {});
    state.settings.sections = result.sections || [];
    state.settings.loaded = true;
  } catch (error) {
    if (!silent) toast(apiErrorText(error), true);
  }
  render();
}

async function installVoiceDependency(target) {
  if (state.voiceInstalling) return;
  state.voiceInstalling = target;
  render();
  try {
    const result = await bridge.apiPost("console/voice/install", { target });
    if (result.ok) {
      toast(result.message || t("voiceInstallDone", "安装完成"));
    } else {
      toast(result.message || t("voiceInstallFailed", "安装失败"), true);
    }
  } catch (error) {
    toast(apiErrorText(error), true);
  }
  state.voiceInstalling = "";
  await loadVoiceEnv();
  render();
}

function harvestSettingsDraft() {
  /**收集当前 DOM 里全部设置值（未保存的编辑也不会被自动刷新冲掉）。*/
  const values = {};
  for (const input of view.querySelectorAll("[data-setting]")) {
    const [sectionKey, itemKey] = String(input.dataset.setting).split(".");
    if (input.type === "checkbox") {
      if (input.dataset.multi !== undefined) {
        // 多选项：勾选的才计入
        if (!input.checked) continue;
        const bucket = (values[sectionKey] ||= {});
        bucket[itemKey] = [...(bucket[itemKey] || []), input.value];
      } else {
        ((values[sectionKey] ||= {})[itemKey] = input.checked);
      }
    } else if (input.tagName === "SELECT") {
      ((values[sectionKey] ||= {})[itemKey] = input.value);
    } else if (input.type === "number") {
      const parsed = Number.parseInt(input.value, 10);
      if (Number.isNaN(parsed)) continue;
      ((values[sectionKey] ||= {})[itemKey] = parsed);
    } else if (input.type === "text") {
      ((values[sectionKey] ||= {})[itemKey] = input.value.trim());
    }
  }
  return values;
}

async function saveSettings() {
  if (state.settings.saving) return;
  const draft = harvestSettingsDraft();
  // 多选项一个都没勾时也要显式提交，由后端给出人话提示
  for (const section of state.settings.sections) {
    for (const item of section.items) {
      if (item.type !== "multi") continue;
      const bucket = draft[section.key] || {};
      if (bucket[item.key] === undefined) {
        ((draft[section.key] ||= {})[item.key] = []);
      }
    }
  }
  state.settings.saving = true;
  render();
  try {
    await bridge.apiPost("console/settings", { values: draft });
    toast(t("settingsSaved", "设置已保存，立即生效"));
    state.settings.draft = null;
    await loadSettings({ silent: true });
  } catch (error) {
    toast(apiErrorText(error), true);
  }
  state.settings.saving = false;
  render();
}

function voiceEnvRow({ ok, title, sub, installing, target, installLabel, hideButton = false }) {
  const button = hideButton
    ? ""
    : `<button class="btn${ok ? " btn-quiet" : ""}" type="button" data-action="voice-install" data-target="${esc(
        target,
      )}"${installing ? " disabled" : ""}>${esc(installLabel)}</button>`;
  return `<div class="g-row">
    <span class="g-dot ${ok ? "ok" : "bad"}"></span>
    <div class="g-main">
      <div class="g-title"><span class="t-text">${esc(title)}</span></div>
      <div class="g-sub">${esc(sub)}</div>
    </div>
    ${button ? `<div class="g-side">${button}</div>` : ""}
  </div>`;
}

function voiceEnvPanel() {
  const env = state.voiceEnv;
  const head = `<div class="panel-head"><h2>${esc(
    t("voiceEnv", "语音环境"),
  )}</h2><span class="hint">${esc(
    t("voiceEnvHint", "语音条与卡片渲染的依赖状态，缺失项可一键补齐"),
  )}</span></div>`;
  if (!env) {
    return `<section class="panel">${head}<div class="panel-body">${esc(
      t("loading", "加载中…"),
    )}</div></section>`;
  }
  const ffmpeg = env.ffmpeg || {};
  const pilk = env.pilk || {};
  const font = env.font || {};
  const installing = state.voiceInstalling;
  const ffmpegSub = ffmpeg.found
    ? `${ffmpeg.path}${ffmpeg.amr ? "" : " · " + t("noAmr", "缺 AMR 编码器")}`
    : t("ffmpegMissing", "未找到，语音条转码不可用");
  const pilkSub = pilk.ok
    ? t("pilkReady", "已就绪{v}").replace(
        "{v}",
        pilk.version ? `（v${pilk.version}）` : "",
      )
    : t("pilkMissing", "缺失：QQ 官方平台发语音条会失败");
  const fontOk = !!font.ok;
  const fontSub = !fontOk
    ? t("fontMissing", "未找到，卡片渲染将退回系统字体")
    : font.full
      ? t("fontFull", "完整字库{v}，生僻字全覆盖").replace(
          "{v}",
          font.size_mb ? `（${font.size_mb} MiB）` : "",
        )
      : t("fontSubset", "常用字子集{v}，生僻字显示为空白").replace(
          "{v}",
          font.size_mb ? `（${font.size_mb} MiB）` : "",
        );
  const rows =
    voiceEnvRow({
      ok: !!ffmpeg.found,
      title: "FFmpeg",
      sub: ffmpegSub,
      installing: installing === "ffmpeg",
      target: "ffmpeg",
      installLabel: installing === "ffmpeg"
        ? t("installing", "安装中…")
        : ffmpeg.found
          ? t("reinstall", "重装")
          : t("install", "安装"),
    }) +
    voiceEnvRow({
      ok: !!pilk.ok,
      title: "pilk",
      sub: pilkSub,
      installing: installing === "pilk",
      target: "pilk",
      installLabel: installing === "pilk"
        ? t("installing", "安装中…")
        : pilk.ok
          ? t("reinstall", "重装")
          : t("install", "安装"),
    }) +
    voiceEnvRow({
      ok: fontOk,
      title: t("fontTitle", "渲染字体"),
      sub: fontSub,
      installing: installing === "font",
      target: "font",
      hideButton: fontOk && font.full,
      installLabel: installing === "font"
        ? t("downloading", "下载中…")
        : t("downloadFull", "下载完整字体"),
    });
  return `<section class="panel">${head}<div class="panel-body"><div class="g-list">${rows}</div></div></section>`;
}

function settingsControl(section, item) {
  const draft = state.settings.draft || {};
  const value = draft[section.key]?.[item.key] ?? item.value;
  const field = `data-setting="${esc(section.key)}.${esc(item.key)}"`;
  const label = `<span class="setting-label">${esc(item.label || item.key)}</span>`;
  if (item.type === "bool") {
    return `<label class="setting-row"><span class="setting-main">${label}${
      item.hint ? `<span class="setting-hint">${esc(item.hint)}</span>` : ""
    }</span><input type="checkbox" class="switch" ${value ? "checked" : ""} ${field}></label>`;
  }
  if (item.type === "select") {
    return `<label class="setting-row"><span class="setting-main">${label}${
      item.hint ? `<span class="setting-hint">${esc(item.hint)}</span>` : ""
    }</span><select class="select" ${field}>${item.options
      .map(
        (option) =>
          `<option value="${esc(option)}"${
            option === value ? " selected" : ""
          }>${esc(SETTING_LABELS[option] || option)}</option>`,
      )
      .join("")}</select></label>`;
  }
  if (item.type === "int") {
    return `<label class="setting-row"><span class="setting-main">${label}${
      item.hint ? `<span class="setting-hint">${esc(item.hint)}</span>` : ""
    }</span><input type="number" class="input setting-num" min="${esc(
      item.min,
    )}" max="${esc(item.max)}" value="${esc(value)}" ${field}></label>`;
  }
  if (item.type === "text") {
    return `<label class="setting-row"><span class="setting-main">${label}${
      item.hint ? `<span class="setting-hint">${esc(item.hint)}</span>` : ""
    }</span><input type="text" class="input" placeholder="${esc(
      item.placeholder || "",
    )}" value="${esc(value ?? "")}" ${field}></label>`;
  }
  if (item.type === "multi" && item.ordered) {
    const picked = Array.isArray(value) ? value : [];
    // 启用项按当前保存顺序展示（序号即尝试顺序），未启用项灰显排在后面
    const rows = [
      ...picked.map((option) => ({ option, on: true })),
      ...item.options
        .filter((option) => !picked.includes(option))
        .map((option) => ({ option, on: false })),
    ];
    const moveBtn = (row, dir, disabled) =>
      row.on
        ? `<button type="button" class="order-btn" data-action="setting-move" data-dir="${dir}" data-option="${esc(
            row.option,
          )}" data-section="${esc(section.key)}" data-item="${esc(
            item.key,
          )}"${disabled ? " disabled" : ""}>${dir === "up" ? "↑" : "↓"}</button>`
        : "";
    return `<div class="setting-row setting-multi"><span class="setting-main">${label}${
      item.hint ? `<span class="setting-hint">${esc(item.hint)}</span>` : ""
    }</span><div class="setting-order">${rows
      .map((row, index) => {
        const first = !rows.slice(0, index).some((r) => r.on);
        const last = !rows.slice(index + 1).some((r) => r.on);
        return `<label class="setting-order-row${row.on ? "" : " is-off"}"><input type="checkbox" data-multi value="${esc(
          row.option,
        )}"${row.on ? " checked" : ""} ${field}><span class="order-num">${
          row.on ? picked.indexOf(row.option) + 1 : ""
        }</span><span class="order-name">${esc(
          SETTING_LABELS[row.option] || row.option,
        )}</span><span class="order-btns">${moveBtn(row, "up", first)}${moveBtn(
          row,
          "down",
          last,
        )}</span></label>`;
      })
      .join("")}</div></div>`;
  }
  if (item.type === "multi") {
    const picked = Array.isArray(value) ? value : [];
    return `<div class="setting-row setting-multi"><span class="setting-main">${label}${
      item.hint ? `<span class="setting-hint">${esc(item.hint)}</span>` : ""
    }</span><div class="setting-checks">${item.options
      .map(
        (option) =>
          `<label class="setting-check"><input type="checkbox" data-multi value="${esc(
            option,
          )}"${picked.includes(option) ? " checked" : ""} ${field}> ${esc(
            SETTING_LABELS[option] || option,
          )}</label>`,
      )
      .join("")}</div></div>`;
  }
  return "";
}

function settingsPanel() {
  const settings = state.settings;
  const head = `<div class="panel-head"><h2>${esc(
    t("quickSettings", "快捷设置"),
  )}</h2><span class="hint">${esc(
    t("settingsLiveHint", "保存后立即生效，无需重载插件"),
  )}</span></div>`;
  if (!settings.loaded || !settings.sections.length) {
    return `<section class="panel col-2">${head}<div class="panel-body">${esc(
      t("loading", "加载中…"),
    )}</div></section>`;
  }
  const body = settings.sections
    .map(
      (section) => `<div class="settings-section">
        <h3>${esc(section.title)}</h3>
        ${section.items.map((item) => settingsControl(section, item)).join("")}
      </div>`,
    )
    .join("");
  return `<section class="panel col-2">${head}
    <div class="panel-body">${body}</div>
    <div class="panel-foot toolbar">
      <button class="btn" type="button" data-action="settings-save"${
        settings.saving ? " disabled" : ""
      }>${esc(settings.saving ? t("saving", "保存中…") : t("saveSettings", "保存设置"))}</button>
    </div>
  </section>`;
}

async function loadLibrary() {
  const library = state.library;
  library.loading = true;
  render();
  try {
    if (library.tab === "history") {
      const page = await bridge.apiGet("history", { limit: 200, offset: 0 });
      library.items = page.items || [];
      library.total = page.total || 0;
    } else if (library.tab === "favorites") {
      const page = await bridge.apiGet("favorites", { limit: 200, offset: 0 });
      library.items = page.items || [];
      library.total = page.total || 0;
    } else {
      const page = await bridge.apiGet("playlists", { limit: 100, offset: 0 });
      library.playlists = page.items || [];
      library.total = page.total || 0;
      if (library.openId) {
        const songs = await bridge.apiGet(`playlists/${library.openId}/songs`, {
          limit: 200,
          offset: 0,
        });
        library.songs = songs.items || [];
        library.total = songs.total || 0;
      }
    }
  } catch (error) {
    toast(error?.message || t("loadError", "加载失败"), true);
  } finally {
    library.loading = false;
    render();
  }
}

/* ---------- shared markup ---------- */
const loadingBlock = () => `
  <div class="view-inner">
    <div class="kpis">${'<div class="kpi"><div class="skeleton"></div></div>'.repeat(4)}</div>
    <div class="panel"><div class="skeleton" style="width:40%"></div></div>
    <div class="panel"><div class="skeleton" style="width:70%"></div></div>
  </div>`;

function renderError(error) {
  view.innerHTML = `<div class="view-inner"><div class="panel"><div class="empty"><strong>${esc(
    t("loadError", "加载失败"),
  )}</strong>${esc(error?.message || "")}</div></div></div>`;
}

function emptyBlock(title, hint) {
  return `<div class="empty"><strong>${esc(title)}</strong>${esc(hint || "")}</div>`;
}

function statusPill(source) {
  if (source.enabled === false) {
    return `<span class="pill warn">${esc(t("sourceDisabledPill", "已停用"))}</span>`;
  }
  if (source.logged_in) return `<span class="pill ok">${esc(t("loggedIn", "已登录"))}</span>`;
  if (["qqmusic", "kugou"].includes(source.name)) {
    return `<span class="pill warn">${esc(t("notLoggedIn", "未登录"))}</span>`;
  }
  return `<span class="pill">${esc(t("openAccess", "免登录"))}</span>`;
}

function loginState(source) {
  if (source.logged_in) return { label: t("loggedIn", "已登录"), cls: "ok" };
  if (["qqmusic", "kugou"].includes(source.name)) {
    return { label: t("notLoggedIn", "未登录"), cls: "warn" };
  }
  return { label: t("openAccess", "免登录"), cls: "" };
}

function qualityText(source) {
  const ordered = [
    ...source.qualities.filter((item) => item.value === source.quality),
    ...source.qualities.filter((item) => item.value !== source.quality),
  ];
  return ordered
    .map(
      (item) =>
        `<span class="${item.value === source.quality ? "is-on" : ""}">${esc(
          item.label,
        )}</span>`,
    )
    .join("<i>·</i>");
}

function eventRow(event) {
  const kind = KIND_LABELS[event.kind]?.() || event.kind;
  const state = event.ok ? "ok" : "bad";
  return `<div class="g-row has-lead">
    <span class="g-dot ${state}"></span>
    <div class="g-main">
      <div class="g-title"><span class="t-text">${esc(
        event.query || "—",
      )}</span><span class="g-badge ${state}">${esc(kind)}</span></div>
      <div class="g-sub">${esc(event.platform ? label(event.platform) : "—")}${
        event.detail ? `<i>·</i>${esc(event.detail)}` : ""
      }</div>
    </div>
    <div class="g-side">
      <span class="g-val">${clock(event.ts)}</span>
      ${event.ms ? `<span class="g-val ms">${ms(event.ms)}</span>` : ""}
    </div>
  </div>`;
}

function fact(labelText, value, mono = false) {
  return `<div class="fact"><dt>${esc(labelText)}</dt><dd class="${
    mono ? "mono" : ""
  }" title="${esc(value)}">${esc(value)}</dd></div>`;
}

/* ---------- chart ---------- */
function chart(activity) {
  const width = 600;
  const height = 152;
  const pad = { top: 16, right: 8, bottom: 22, left: 30 };
  const plotW = width - pad.left - pad.right;
  const plotH = height - pad.top - pad.bottom;
  const max = Math.max(1, ...activity.map((day) => day.plays));
  const step = plotW / Math.max(1, activity.length);
  const barW = Math.min(38, step * 0.5);
  const grid = [0, max / 2, max]
    .map((tick) => {
      const y = pad.top + plotH - (tick / max) * plotH;
      return `<line class="grid-line" x1="${pad.left}" y1="${y}" x2="${
        width - pad.right
      }" y2="${y}"/><text class="axis" x="${pad.left - 6}" y="${y + 3}" text-anchor="end">${Math.round(
        tick,
      )}</text>`;
    })
    .join("");
  const bars = activity
    .map((day, index) => {
      const x = pad.left + index * step + (step - barW) / 2;
      const h = Math.max(day.plays ? 3 : 1, (day.plays / max) * plotH);
      const y = pad.top + plotH - h;
      const date = day.date.slice(5);
      return `<rect class="bar" x="${x}" y="${y}" width="${barW}" height="${h}" rx="4"><title>${esc(
        day.date,
      )} · ${day.plays} 次 / ${day.songs} 首</title></rect>${
        day.plays
          ? `<text class="value" x="${x + barW / 2}" y="${y - 5}" text-anchor="middle">${
              day.plays
            }</text>`
          : ""
      }<text class="axis" x="${x + barW / 2}" y="${height - 6}" text-anchor="middle">${date}</text>`;
    })
    .join("");
  return `<div class="chart"><svg viewBox="0 0 ${width} ${height}" role="img" aria-label="${esc(
    t("activityChart", "近 7 天播放"),
  )}"><defs><linearGradient id="barGold" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%" style="stop-color:var(--data-top)"/>
    <stop offset="100%" style="stop-color:var(--data-bottom)"/>
  </linearGradient></defs>${grid}${bars}</svg></div>`;
}

/* ---------- views ---------- */
function viewOverview() {
  const data = state.data;
  if (!data) return loadingBlock();
  const { system, storage: disk, activity, usage, sources, telemetry } = data;
  const today = activity[activity.length - 1] || { plays: 0, songs: 0 };
  const failed = telemetry.failed || 0;
  const total = telemetry.total || 0;
  const logged = sources.filter((source) => source.logged_in).length;
  const traffic = new Map(
    (telemetry.platforms || []).map((item) => [item.platform, item.requests]),
  );
  const sourceRows = sources
    .map((source) => {
      const login = loginState(source);
      const dotCls = source.logged_in ||
        !["qqmusic", "kugou"].includes(source.name)
        ? "ok"
        : "warn";
      return `<div class="g-row has-lead">
        <span class="g-dot ${dotCls}"></span>
        <div class="g-main">
          <div class="g-title"><span class="t-text">${esc(
            source.display_name,
          )}</span><span class="g-rank">P${source.priority}</span></div>
          <div class="g-sub"><span class="login ${login.cls}">${esc(
            login.label,
          )}</span><i>·</i>${qualityText(source)}</div>
        </div>
        <div class="g-side">
          <span class="g-val"><b>${num(traffic.get(source.name) || 0)}</b> ${esc(
            t("requests", "请求"),
          )}</span>
          <button class="btn btn-quiet" type="button" data-action="test-source" data-source="${esc(
            source.name,
          )}">${esc(t("test", "测试"))}</button>
        </div>
      </div>`;
    })
    .join("");
  const feed = (telemetry.recent || []).map(eventRow).join("");
  const trafficRows = (telemetry.platforms || []).length
    ? telemetry.platforms
    : usage.map((item) => ({ platform: item.source, requests: item.plays }));
  const trafficMax = Math.max(1, ...trafficRows.map((item) => item.requests));
  const usageBars = trafficRows
    .map(
      (item) => `<div class="usage-row">
        <span title="${esc(item.platform)}">${esc(label(item.platform))}</span>
        <span class="usage-track"><i style="width:${Math.max(
          2,
          Math.round((item.requests / trafficMax) * 100),
        )}%"></i></span>
        <span>${num(item.requests)}</span>
      </div>`,
    )
    .join("");

  return `<div class="view-inner">
    <section class="kpis">
      <dl class="kpi"><dt>${esc(t("kpiToday", "今日播放"))}</dt><dd>${num(
        today.plays,
      )}</dd><small>${esc(
        t("kpiTodaySub", "涉及 {n} 首歌曲").replace("{n}", num(today.songs)),
      )}</small></dl>
      <dl class="kpi"><dt>${esc(t("kpiRequests", "运行期请求"))}</dt><dd>${num(
        total,
      )}</dd><small class="${failed ? "is-bad" : ""}">${esc(
        t("kpiRequestsSub", "失败 {n} 次").replace("{n}", num(failed)),
      )}</small></dl>
      <dl class="kpi"><dt>${esc(t("kpiLatency", "平均耗时"))}</dt><dd>${ms(
        telemetry.avg_ms,
      )}</dd><small>${esc(
        (telemetry.kinds || [])
          .filter((item) => item.avg_ms > 0)
          .map((item) => `${KIND_LABELS[item.kind]?.() || item.kind} ${item.avg_ms}ms`)
          .join(" · ") || t("kpiLatencySub", "暂无采样"),
      )}</small></dl>
      <dl class="kpi"><dt>${esc(t("kpiLibrary", "曲库"))}</dt><dd>${num(
        disk.songs,
      )}</dd><small>${esc(
        t("kpiLibrarySub", "{f} 收藏 · {p} 歌单 · {h} 条历史")
          .replace("{f}", num(disk.favorites))
          .replace("{p}", num(disk.playlists))
          .replace("{h}", num(disk.history)),
      )}</small></dl>
    </section>

    <div class="grid">
      <section class="panel col-2">
        <div class="panel-head"><h2>${esc(t("activityChart", "近 7 天播放"))}</h2><span class="hint">${esc(
          t("activityChartHint", "按最后播放时间统计"),
        )}</span></div>
        <div class="panel-body">${chart(activity)}</div>
      </section>

      <section class="panel">
        <div class="panel-head"><h2>${esc(t("serviceState", "服务状态"))}</h2></div>
        <div class="panel-body"><dl class="facts">
          ${fact(t("version", "版本"), system.version, true)}
          ${fact(t("uptime", "运行时长"), duration(system.uptime))}
          ${fact(t("sourceCount", "音源"), `${sources.length} 个 · ${logged} 个已登录`)}
          ${fact(t("ffmpeg", "FFmpeg"), system.ffmpeg || t("missing", "未找到"), true)}
          ${fact(t("font", "字体"), system.font ? t("ready", "已就绪") : t("missing", "缺失"))}
          ${fact(t("python", "Python"), system.python, true)}
        </dl></div>
        <div class="panel-foot toolbar">
          <button class="btn" type="button" data-action="reload-sources"><span data-icon="refresh"></span>${esc(
            t("reloadSources", "重载音源"),
          )}</button>
          <button class="btn btn-quiet" type="button" data-action="vacuum"><span data-icon="database"></span>${esc(
            t("vacuum", "整理数据库"),
          )}</button>
        </div>
      </section>

      ${voiceEnvPanel()}
      ${settingsPanel()}

      <section class="panel col-2">
        <div class="panel-head"><h2>${esc(t("sourceState", "音源状态"))}</h2><span class="hint">${esc(
          t("sourceOrderHint", "按优先级尝试，请求数来自本次启动"),
        )}</span><span class="spacer"></span><button class="btn btn-quiet" type="button" data-action="goto-sources">${esc(
          t("details", "详情"),
        )}</button></div>
        <div class="panel-body">${
          sourceRows
            ? `<div class="g-list">${sourceRows}</div>`
            : emptyBlock(t("noSources", "没有启用的音源"))
        }</div>
      </section>

      <section class="panel">
        <div class="panel-head"><h2>${esc(t("sourceTraffic", "音源流量"))}</h2></div>
        <div class="panel-body">${
          usageBars
            ? `<div class="usage">${usageBars}</div>`
            : emptyBlock(
                t("noTraffic", "暂无请求记录"),
                t("noTrafficHint", "在群里点一首歌后会出现"),
              )
        }</div>
      </section>

      <section class="panel col-3">
        <div class="panel-head"><h2>${esc(t("recentRequests", "最近请求"))}</h2><span class="spacer"></span><button class="btn btn-quiet" type="button" data-action="goto-activity">${esc(
          t("viewAll", "查看全部"),
        )}</button></div>
        <div class="panel-body">${
          feed
            ? `<div class="g-list">${feed}</div>`
            : emptyBlock(
                t("noEvents", "还没有请求记录"),
                t("noEventsHint", "点歌、试听或测试音源都会记在这里"),
              )
        }</div>
      </section>
    </div>
  </div>`;
}

function sourceOrigin(lx) {
  const origin = lx.origin || "manual";
  const labels = {
    subscription: [t("lxOriginSubscription", "订阅"), "accent"],
    local: [t("lxOriginLocal", "本地导入"), "ok"],
    builtin: [t("lxOriginBuiltin", "内置"), "accent"],
    manual: [t("lxOriginManual", "手动填写"), "warn"],
  };
  const [text, tone] = labels[origin] || labels.manual;
  return `<span class="pill ${tone}">${esc(text)}</span>`;
}

const LX_QUALITY_LABEL = {
  flac24bit: "24bit",
  flac: "无损",
  "320k": "320k",
  "128k": "128k",
};
const LX_PLATFORM_LABEL = {
  wy: "网易云",
  tx: "QQ音乐",
  kg: "酷狗",
  kw: "酷我",
  mg: "咪咕",
  qs: "汽水",
};
const LX_PLATFORM_ORDER = ["wy", "tx", "kg", "kw", "mg", "qs"];
const LX_QUALITY_ORDER = ["flac24bit", "flac", "320k", "128k"];

// 快捷设置里的选项文案
const SETTING_LABELS = {
  ark_card: "签名卡片",
  native_card: "原生卡片",
  record_local: "语音条·本地转码",
  record_link: "语音条·链接",
  file_local: "文件·本地",
  file_link: "文件·链接",
  text: "文本链接",
  auto: "自动",
  mp3: "MP3",
  amr: "AMR",
  off: "不发语音条",
  file: "文件",
  base64: "Base64",
  button: "按钮",
  image: "候选图",
  single: "直接发送",
  quality_first: "同脚本先降级",
  script_first: "跨脚本保高音质",
};

function lxProbeBestQuality(detail) {
  return LX_QUALITY_ORDER.find((quality) => detail?.qualities?.[quality]?.ok) || "";
}

function lxProbePanel(lx) {
  const probe = lx.probe;
  const probing = lx.probing;
  const mode = state.lxProbeMode === "auto" ? "auto" : "current";
  const builtinOptions = lx.builtin_options || [];
  const sourceName = (id) =>
    builtinOptions.find((item) => item.id === id)?.name || id || "";

  const modeTabs = `<div class="tabs">
    <button type="button" data-action="lx-probe-mode" data-mode="current"${mode === "current" ? ' class="is-active"' : ""}>${esc(
      t("lxProbeModeCurrent", "当前音源"),
    )}</button>
    <button type="button" data-action="lx-probe-mode" data-mode="auto"${mode === "auto" ? ' class="is-active"' : ""}>${esc(
      t("lxProbeModeAuto", "自动匹配"),
    )}</button>
  </div>`;
  const meta = probing
    ? `<span class="pill accent">${esc(t("lxProbeRunning", "检测中…"))}</span>`
    : probe
      ? `<span class="hint">${esc(t("lxProbeAt", "上次检测"))} ${esc(clock(probe.probed_at))}</span>`
      : `<span class="hint">${esc(t("lxProbeNever", "尚未检测"))}</span>`;

  // 每个平台一行结论：可用性 + 最高音质 + 来自哪个音源
  const platformKeys = (probe?.platforms && Object.keys(probe.platforms).length
    ? Object.keys(probe.platforms)
    : lx.platforms || []
  )
    .slice()
    .sort((a, b) => LX_PLATFORM_ORDER.indexOf(a) - LX_PLATFORM_ORDER.indexOf(b));

  const rows = platformKeys
    .map((code) => {
      const detail = probe?.platforms?.[code];
      let dot = "";
      let sub = t("lxProbeUntested", "尚未检测");
      if (detail) {
        const bestOk = lxProbeBestQuality(detail);
        if (bestOk) {
          dot = "ok";
          const from = detail.best_source
            ? sourceName(detail.best_source)
            : probe.source || "";
          sub = t("lxProbeBestQuality", "最高{q}").replace(
            "{q}",
            LX_QUALITY_LABEL[bestOk] || bestOk,
          );
          if (from) {
            sub += t("lxProbeFrom", " · 来自{source}").replace("{source}", from);
          }
        } else {
          dot = "bad";
          sub = detail.reason || t("lxProbeFail", "不可用");
        }
      }
      return `<div class="g-row">
        <span class="g-dot ${dot}"></span>
        <div class="g-main">
          <div class="g-title"><span class="t-text">${esc(
            LX_PLATFORM_LABEL[code] || code,
          )}</span></div>
          <div class="g-sub">${esc(sub)}</div>
        </div>
      </div>`;
    })
    .join("");

  // 自动匹配：按综合可用性给内置音源排名（前 3）
  let ranking = "";
  if (probe?.auto && probe.sources && !probing) {
    const qualityIndex = (q) => LX_QUALITY_ORDER.indexOf(q);
    const ranked = Object.entries(probe.sources)
      .map(([id, detail]) => {
        let score = 0;
        let covered = 0;
        let bestQ = "";
        for (const platformDetail of Object.values(detail.platforms || {})) {
          const bestOk = lxProbeBestQuality(platformDetail);
          if (bestOk) {
            covered += 1;
            score += qualityIndex(bestOk) + 1;
            if (!bestQ || qualityIndex(bestOk) > qualityIndex(bestQ)) {
              bestQ = bestOk;
            }
          }
        }
        return { id, covered, score, bestQ };
      })
      .filter((item) => item.covered > 0)
      .sort((a, b) => b.score - a.score || b.covered - a.covered)
      .slice(0, 3);

    if (ranked.length) {
      const rankingRows = ranked
        .map((item, index) => {
          const sub = [
            t("lxRankPlatforms", "{n} 个平台可用").replace(
              "{n}",
              String(item.covered),
            ),
            item.bestQ
              ? t("lxProbeBestQuality", "最高{q}").replace(
                  "{q}",
                  LX_QUALITY_LABEL[item.bestQ] || item.bestQ,
                )
              : "",
          ]
            .filter(Boolean)
            .join(" · ");
          return `<div class="g-row">
            <span class="g-rank">${index + 1}</span>
            <div class="g-main">
              <div class="g-title"><span class="t-text">${esc(
                sourceName(item.id),
              )}</span>${
                item.id === probe.bestSource
                  ? `<span class="pill accent">${esc(t("lxProbeBest", "推荐"))}</span>`
                  : ""
              }</div>
              <div class="g-sub">${esc(sub)}</div>
            </div>
            <div class="g-side"><button class="btn btn-quiet" type="button" data-action="lx-builtin" data-id="${esc(
              item.id,
            )}">${esc(t("lxApply", "应用"))}</button></div>
          </div>`;
        })
        .join("");
      ranking = `<div class="probe-ranking">
        <div class="probe-ranking-title">${esc(
          t("lxRankingTitle", "推荐音源"),
        )}</div>
        <div class="g-list">${rankingRows}</div>
      </div>`;
    }
  }

  return `<div class="probe-block">
    <div class="probe-head">
      <div class="probe-head-main">
        <div class="probe-title">${esc(t("lxProbeTitle", "平台可用性"))}</div>
        <p class="probe-desc">${esc(
          t("lxProbeDesc", "试解析真实歌曲，看看每个平台能不能用、最高能到什么音质；自动匹配会测完全部内置音源并推荐最好的一个。"),
        )}</p>
      </div>
      <div class="probe-head-actions">${meta}${modeTabs}
        <button class="btn btn-quiet" type="button" data-action="lx-probe"${
          probing ? " disabled" : ""
        }>${esc(t("lxProbeRun", "开始检测"))}</button>
      </div>
    </div>
    ${probe || probing ? `<div class="g-list probe-list">${rows}</div>` : ""}
    ${
      probing
        ? `<p class="note">${esc(
            t("lxProbeWaiting", "正在检测，约需 1~2 分钟，结果会自动保存。"),
          )}</p>`
        : ""
    }
    ${ranking}
  </div>`;
}

const LX_BUILTIN_COLLAPSED_COUNT = 5; // 折叠时保留的条目数（含使用中的那条）

function lxBuiltinRow(item, current) {
  const active = item.id === current;
  return `<div class="lx-item${active ? " is-active" : ""}">
    <div class="lx-main">
      <div class="name">${esc(item.name)}</div>
      ${
        item.desc
          ? `<div class="sub">${esc(item.desc)}</div>`
          : `<div class="sub mono">${esc(item.platforms.join(" · ").toUpperCase())}</div>`
      }
    </div>
    ${
      active
        ? `<span class="pill ok">${esc(t("lxInUse", "使用中"))}</span>`
        : `<button class="btn btn-quiet" type="button" data-action="lx-builtin" data-id="${esc(
            item.id,
          )}">${esc(t("lxUse", "使用"))}</button>`
    }
  </div>`;
}

function lxBuiltinList(lx) {
  const options = lx.builtin_options || [];
  if (!options.length) return "";
  const current = lx.builtin || "";
  const expanded = !!state.lxBuiltinExpanded;

  // 折叠时把「使用中」的那条固定在首位，再补几条凑够保留数
  const activeItem = options.find((item) => item.id === current);
  const rest = options.filter((item) => item.id !== current);
  const keep = Math.max(LX_BUILTIN_COLLAPSED_COUNT - (activeItem ? 1 : 0), 1);
  const visible = expanded
    ? options
    : [...(activeItem ? [activeItem] : []), ...rest.slice(0, keep)];
  const hidden = options.length - visible.length;

  const rows = visible.map((item) => lxBuiltinRow(item, current)).join("");
  const toggleLabel = expanded
    ? t("lxBuiltinCollapse", "收起")
    : t("lxBuiltinShowAll", "展开全部 {n} 个").replace(
        "{n}",
        String(options.length),
      );
  const toggle =
    expanded && options.length <= LX_BUILTIN_COLLAPSED_COUNT
      ? ""
      : `<button class="lx-builtin-toggle" type="button" data-action="lx-builtin-toggle">
          <span>${esc(toggleLabel)}</span>
          <span class="chev" data-icon="${expanded ? "collapse" : "expand"}"></span>
        </button>`;

  return `<div class="lx-builtin-block">
    <div class="row lx-builtin-head"><span>${esc(
      t("lxBuiltinTitle", "内置音源"),
    )}</span><span class="hint">${esc(
      t("lxBuiltinHint", "切换后立即生效，服务地址自动匹配"),
    )}</span></div>
    <div class="lx-list${expanded ? " is-expanded" : ""}">${rows}</div>
    ${hidden > 0 || expanded ? toggle : ""}
  </div>`;
}

function lxPanel(lx) {
  const localItems = lx.items || [];
  const probe = lx.probe;

  // 当前状态：一句话说清「我在用什么、能到什么音质」
  const heroName = lx.name || (lx.origin === "manual" ? t("lxManualSource", "手动服务地址") : "—");
  let bestQuality = "";
  if (probe && !probe.auto && probe.platforms) {
    for (const quality of LX_QUALITY_ORDER) {
      if (Object.values(probe.platforms).some((detail) => detail?.qualities?.[quality]?.ok)) {
        bestQuality = LX_QUALITY_LABEL[quality] || quality;
        break;
      }
    }
  }
  const heroMeta = [
    (lx.platforms || []).length
      ? t("lxHeroPlatforms", "覆盖 {n} 个平台").replace("{n}", String(lx.platforms.length))
      : "",
    bestQuality
      ? t("lxProbeBestQuality", "最高{q}").replace("{q}", bestQuality)
      : "",
    t("lxAutoMatch", "服务地址随音源自动匹配"),
  ]
    .filter(Boolean)
    .join(" · ");

  return `<section class="panel lx-panel">
    <div class="panel-head">
      <h2>${esc(t("lxSource", "音源"))}</h2>
      ${sourceOrigin(lx)}
      <span class="spacer"></span>
      <button class="btn" type="button" data-action="lx-import"><span data-icon="download"></span>${esc(
        t("lxImport", "导入本地音源"),
      )}</button>
    </div>
    <div class="lx-hero">
      <div class="lx-hero-name">${esc(heroName)}</div>
      ${heroMeta ? `<div class="lx-hero-meta">${esc(heroMeta)}</div>` : ""}
    </div>
    ${lxProbePanel(lx)}
    ${lxBuiltinList(lx)}
    ${
      lx.subscription
        ? `<p class="note">${esc(
            t("lxSubscriptionNote", "配置里填了订阅链接：订阅优先于本地导入与内置音源。"),
          )}</p>`
        : ""
    }
    ${
      localItems.length
        ? `<div class="lx-list">${localItems
            .map(
              (item) => `<div class="lx-item${item.active ? " is-active" : ""}">
                <div class="lx-main">
                  <div class="name">${esc(item.name)}</div>
                  <div class="sub mono">${esc(item.api_base || "—")}</div>
                </div>
                ${
                  item.active
                    ? `<span class="pill ok">${esc(t("lxInUse", "使用中"))}</span>`
                    : `<button class="btn btn-quiet" type="button" data-action="lx-activate" data-id="${esc(
                        item.id,
                      )}">${esc(t("lxUse", "使用"))}</button>`
                }
                <button class="btn btn-quiet btn-danger" type="button" data-action="lx-delete" data-id="${esc(
                  item.id,
                )}" data-name="${esc(item.name)}">${esc(t("lxRemove", "删除"))}</button>
              </div>`,
            )
            .join("")}</div>
          ${
            localItems.some((item) => item.active) && !lx.subscription
              ? `<div class="panel-foot"><button class="btn btn-quiet" type="button" data-action="lx-activate" data-id="">${esc(
                  t("lxFallback", "改用配置选定的音源"),
                )}</button></div>`
              : ""
          }`
        : ""
    }
    <details class="lx-advanced">
      <summary>${esc(t("lxAdvanced", "服务地址与卡密"))}</summary>
      <div class="rows">
        <div class="row"><span>${esc(t("lxService", "服务地址"))}</span><span class="mono">${esc(
          lx.api_base || "—",
        )}</span></div>
        <div class="row"><span>${esc(t("lxCard", "卡密"))}</span><span class="mono">${esc(
          lx.card_key || "—",
        )}</span></div>
        <div class="row"><span>${esc(t("lxPlatforms", "支持平台"))}</span><span>${esc(
          (lx.platforms || []).map((code) => label(code)).join(" · ") || "—",
        )}</span></div>
      </div>
    </details>
  </section>`;
}

function viewSources() {
  const data = state.data;
  if (!data) return loadingBlock();
  const traffic = new Map(
    ((data.telemetry && data.telemetry.platforms) || []).map((item) => [
      item.platform,
      item.requests,
    ]),
  );
  const cards = data.sources
    .map(
      (source) => `<section class="source-card${source.enabled === false ? " is-disabled" : ""}" data-source="${esc(
        source.name,
      )}" draggable="true">
        <header>
          <span class="drag-handle" title="${esc(t("dragToReorder", "拖动排序"))}"><span data-icon="grip"></span></span>
          <span class="dot ${
            source.enabled === false
              ? "faint"
              : source.logged_in || !["qqmusic", "kugou"].includes(source.name)
                ? "ok"
                : "warn"
          }"></span>
          <h2>${esc(source.display_name)}</h2>
          ${statusPill(source)}
          <span class="rank">P${source.priority}</span>
        </header>
        ${
          source.enabled === false
            ? `<p class="note">${esc(t("sourceDisabledHint", "点歌时不会使用该平台，可随时重新启用。"))}</p>`
            : `<div class="rows">
                <div class="row"><span>${esc(t("currentQuality", "当前音质"))}</span><span>${esc(
                  (source.qualities.find((item) => item.value === source.quality) || {}).label ||
                    t("defaultQuality", "默认"),
                )}</span></div>
                <div class="row"><span>${esc(t("triggerWords", "触发词"))}</span><span>${
                  source.trigger_words.length ? esc(source.trigger_words.join("、")) : "—"
                }</span></div>
                <div class="row"><span>${esc(t("playlistImport", "歌单导入"))}</span><span>${
                  source.supports_playlist_import ? t("supported", "支持") : t("unsupported", "不支持")
                }</span></div>
                <div class="row"><span>${esc(t("runtimeRequests", "运行期"))}</span><span>${num(
                  traffic.get(source.name) || 0,
                )} ${esc(t("times", "次请求"))}</span></div>
              </div>
              <div class="quality-line">${source.qualities
                .map(
                  (item) =>
                    `<span class="${item.value === source.quality ? "is-on" : ""}">${esc(
                      item.label,
                    )}</span>`,
                )
                .join("<i>·</i>")}</div>`
        }
        <footer>
          ${
            source.enabled === false
              ? `<button class="btn" type="button" data-action="source-toggle" data-name="${esc(
                  source.name,
                )}" data-enable="true"><span data-icon="play"></span>${esc(
                  t("sourceEnable", "启用"),
                )}</button>`
              : `<button class="btn" type="button" data-action="test-source" data-source="${esc(
                  source.name,
                )}"><span data-icon="search"></span>${esc(t("test", "测试"))}</button>
                ${
                  ["qqmusic", "kugou"].includes(source.name)
                    ? `<button class="btn btn-quiet" type="button" data-action="login"><span data-icon="login"></span>${esc(
                        source.logged_in ? t("relogin", "重新登录") : t("login", "登录"),
                      )}</button>`
                    : ""
                }
                <button class="btn btn-quiet btn-danger" type="button" data-action="source-toggle" data-name="${esc(
                  source.name,
                )}" data-enable="false"><span data-icon="muted"></span>${esc(
                  t("sourceDisable", "停用"),
                )}</button>`
          }
        </footer>
      </section>`,
    )
    .join("");
  return `<div class="view-inner">
    <div class="toolbar">
      <span class="pill accent">${data.sources.length} ${esc(t("sourcesUnit", "个音源"))}</span>
      <span class="note">${esc(t("sourcesNote", "按优先级从小到大尝试，失败自动切到下一个"))}</span>
      <span class="spacer"></span>
      <button class="btn" type="button" data-action="reload-sources"><span data-icon="refresh"></span>${esc(
        t("reloadSources", "重载音源"),
      )}</button>
      <button class="btn" type="button" data-action="login"><span data-icon="login"></span>${esc(
        t("loginManagement", "登录管理"),
      )}</button>
    </div>
    ${lxPanel(data.lx || {})}
    ${
      cards
        ? `<div class="source-grid">${cards}</div>`
        : `<div class="panel">${emptyBlock(t("noSources", "没有启用的音源"))}</div>`
    }
  </div>`;
}

function viewActivity() {
  if (!state.eventsLoaded) return loadingBlock();
  const kinds = [
    ["", t("all", "全部")],
    ["search", KIND_LABELS.search()],
    ["resolve", KIND_LABELS.resolve()],
    ["download", KIND_LABELS.download()],
    ["send", KIND_LABELS.send()],
    ["login", KIND_LABELS.login()],
  ];
  const chips = kinds
    .map(
      ([value, text]) => `<button type="button" data-action="filter-kind" data-kind="${value}" class="${
        state.filter.kind === value ? "is-active" : ""
      }">${esc(text)}</button>`,
    )
    .join("");
  const rows = state.events.map(eventRow).join("");
  return `<div class="view-inner">
    <div class="toolbar">
      <div class="chips-nav">${chips}</div>
      <select id="filter-ok" class="select" aria-label="${esc(t("status", "状态"))}">
        <option value=""${state.filter.ok === "" ? " selected" : ""}>${esc(
          t("allStatus", "全部状态"),
        )}</option>
        <option value="true"${state.filter.ok === "true" ? " selected" : ""}>${esc(
          t("success", "成功"),
        )}</option>
        <option value="false"${state.filter.ok === "false" ? " selected" : ""}>${esc(
          t("failed", "失败"),
        )}</option>
      </select>
      <span class="spacer"></span>
      <button class="btn btn-quiet" type="button" data-action="clear-events">${esc(
        t("clearEvents", "清空记录"),
      )}</button>
      <button class="btn" type="button" data-action="reload-events"><span data-icon="refresh"></span>${esc(
        t("refresh", "刷新"),
      )}</button>
    </div>
    <section class="panel">
      ${
        rows
          ? `<div class="g-list">${rows}</div>`
          : emptyBlock(
              t("noEvents", "还没有请求记录"),
              t("noEventsHint", "点歌、试听或测试音源都会记在这里"),
            )
      }
    </section>
  </div>`;
}

function libraryTabs() {
  const tabs = [
    ["history", t("tabHistory", "播放历史")],
    ["favorites", t("tabFavorites", "收藏")],
    ["playlists", t("tabPlaylists", "歌单")],
  ];
  return `<div class="tabs">${tabs
    .map(
      ([value, text]) =>
        `<button type="button" data-action="library-tab" data-tab="${value}" class="${
          state.library.tab === value ? "is-active" : ""
        }">${esc(text)}</button>`,
    )
    .join("")}</div>`;
}

function songRow(entry, { favorite = false } = {}) {
  const song = entry.song || {};
  state.songs.set(String(entry.song_id), song);
  return `<div class="g-row">
    <div class="g-main">
      <div class="g-title"><span class="t-text">${esc(song.name || "—")}</span></div>
      <div class="g-sub">${esc(song.artists || "—")}<i>·</i>${esc(label(song.source))}</div>
    </div>
    <div class="g-side">
      ${
        favorite
          ? ""
          : `<span class="g-val count" title="${esc(t("plays", "播放"))}"><b>${num(
              entry.play_count || 0,
            )}</b> ${esc(t("plays", "播放"))}</span>`
      }
      <span class="g-val time">${dayTime(favorite ? entry.added_at : entry.last_played_at)}</span>
      <div class="g-actions">
        <button class="btn btn-quiet" type="button" data-action="audition" data-song="${esc(
          entry.song_id,
        )}">${esc(t("audition", "试听"))}</button>
        <button class="btn btn-quiet" type="button" data-action="${
          favorite ? "unfavorite" : "delete-history"
        }" data-song="${esc(entry.song_id)}">${esc(
          favorite ? t("remove", "移除") : t("delete", "删除"),
        )}</button>
      </div>
    </div>
  </div>`;
}

function libraryBody() {
  const library = state.library;
  if (library.loading) {
    return `<div class="panel">${emptyBlock(t("loading", "加载中…"))}</div>`;
  }

  if (library.tab === "playlists") {
    if (library.openId) {
      const playlist = library.playlists.find(
        (item) => String(item.id) === String(library.openId),
      );
      const rows = library.songs
        .map((entry) => {
          state.songs.set(String(entry.song_id), entry.song);
          return `<div class="g-row">
            <div class="g-main">
              <div class="g-title"><span class="t-text">${esc(entry.song.name || "—")}</span></div>
              <div class="g-sub">${esc(entry.song.artists || "—")}<i>·</i>${esc(
                label(entry.song.source),
              )}</div>
            </div>
            <div class="g-side">
              <span class="g-val time">${dayTime(entry.added_at)}</span>
              <div class="g-actions">
                <button class="btn btn-quiet" type="button" data-action="audition" data-song="${esc(
                  entry.song_id,
                )}">${esc(t("audition", "试听"))}</button>
                <button class="btn btn-quiet" type="button" data-action="remove-song" data-song="${esc(
                  entry.song_id,
                )}" data-playlist="${esc(library.openId)}">${esc(t("remove", "移除"))}</button>
              </div>
            </div>
          </div>`;
        })
        .join("");
      return `<section class="panel">
        <div class="panel-head">
          <button class="btn btn-quiet" type="button" data-action="close-playlist">← ${esc(
            t("back", "返回"),
          )}</button>
          <h2>${esc(playlist?.name || t("playlists", "歌单"))}</h2>
          <span class="hint">${num(library.total)} ${esc(t("songsUnit", "首"))}</span>
        </div>
        ${
          rows
            ? `<div class="g-list">${rows}</div>`
            : emptyBlock(
                t("emptyPlaylist", "这个歌单还是空的"),
                t("emptyPlaylistHint", "在群里点歌时收藏，或导入一个远程歌单"),
              )
        }
      </section>`;
    }
    const rows = library.playlists
      .map(
        (item) => `<div class="g-row">
          <div class="g-main">
            <div class="g-title"><span class="t-text">${esc(item.name)}</span></div>
            <div class="g-sub">${num(item.song_count)} ${esc(t("songsUnit", "首"))}<i>·</i>${esc(
              t("updatedAt", "更新于"),
            )} ${dayTime(item.updated_at)}</div>
          </div>
          <div class="g-side"><div class="g-actions">
            <button class="btn btn-quiet" type="button" data-action="open-playlist" data-playlist="${esc(
              item.id,
            )}">${esc(t("open", "打开"))}</button>
            <button class="btn btn-quiet" type="button" data-action="rename-playlist" data-playlist="${esc(
              item.id,
            )}" data-name="${esc(item.name)}">${esc(t("rename", "重命名"))}</button>
            <button class="btn btn-quiet" type="button" data-action="delete-playlist" data-playlist="${esc(
              item.id,
            )}" data-name="${esc(item.name)}">${esc(t("delete", "删除"))}</button>
          </div></div>
        </div>`,
      )
      .join("");
    return `<section class="panel">
      <div class="panel-head"><h2>${esc(t("tabPlaylists", "歌单"))}</h2><span class="hint">${num(
        library.total,
      )} ${esc(t("playlistsUnit", "个"))}</span><span class="spacer"></span>
        <button class="btn" type="button" data-action="import-playlist"><span data-icon="download"></span>${esc(
          t("importPlaylist", "导入歌单"),
        )}</button>
      </div>
      ${
        rows
          ? `<div class="g-list">${rows}</div>`
          : emptyBlock(
              t("noPlaylists", "还没有歌单"),
              t("noPlaylistsHint", "导入一个远程歌单开始"),
            )
      }
    </section>`;
  }

  const favorite = library.tab === "favorites";
  const rows = library.items.map((entry) => songRow(entry, { favorite })).join("");
  return `<section class="panel">
    <div class="panel-head"><h2>${esc(
      favorite ? t("tabFavorites", "收藏") : t("tabHistory", "播放历史"),
    )}</h2><span class="hint">${num(library.total)} ${esc(t("songsUnit", "首"))}</span>
      <span class="spacer"></span>
      ${
        favorite
          ? ""
          : `<button class="btn btn-quiet btn-danger" type="button" data-action="clear-history">${esc(
              t("clearHistory", "清空历史"),
            )}</button>`
      }
    </div>
    ${
      rows
        ? `<div class="g-list">${rows}</div>`
        : emptyBlock(
            favorite ? t("noFavorites", "还没有收藏") : t("noHistory", "还没有播放记录"),
            t("libraryHint", "在群里点歌后会自动记录"),
          )
    }
  </section>`;
}

function viewLibrary() {
  return `<div class="view-inner">
    ${libraryTabs()}
    ${libraryBody()}
  </div>`;
}

function viewTools() {
  const data = state.data;
  if (!data) return loadingBlock();
  const { system, storage: disk, config } = data;
  const prefixes = config.prefixes.length
    ? `<div class="chips">${config.prefixes
        .map(
          (item) =>
            `<span class="chip is-on">${esc(item.prefix)}${
              item.sub_source ? ` → ${esc(label(item.sub_source))}` : ""
            }</span>`,
        )
        .join("")}</div>`
    : `<span class="note">${esc(t("noPrefixes", "未配置自定义关键词"))}</span>`;
  const actionRows = [
    ["reload-sources", t("reloadSources", "重载音源"), t("reloadHint", "关闭并重建全部音源连接，改完配置后可立即生效"), false],
    ["vacuum", t("vacuum", "整理数据库"), t("vacuumHint", "压缩 SQLite 文件，删除历史后执行可回收空间"), false],
    ["clear-events", t("clearEvents", "清空运行记录"), t("clearEventsHint", "只清空控制台里的请求记录，不影响数据库"), false],
    ["clear-history", t("clearHistory", "清空历史"), t("clearHistoryHint", "删除全部播放历史，保留歌曲、收藏与歌单"), true],
    ["login", t("loginManagement", "登录管理"), t("loginHint", "扫码登录后，凭据将写入插件配置"), false],
  ]
    .map(
      ([action, title, hint, danger]) => `<div class="g-row">
        <div class="g-main">
          <div class="g-title"><span class="t-text">${esc(title)}</span></div>
          <div class="g-sub">${esc(hint)}</div>
        </div>
        <div class="g-side"><button class="btn${danger ? " btn-danger" : ""}" type="button" data-action="${action}">${esc(
          t("run", "执行"),
        )}</button></div>
      </div>`,
    )
    .join("");
  return `<div class="view-inner">
    <div class="grid">
      <section class="panel col-2">
        <div class="panel-head"><h2>${esc(t("maintenance", "维护操作"))}</h2></div>
        <div class="panel-body"><div class="g-list">${actionRows}</div></div>
      </section>

      <section class="panel">
        <div class="panel-head"><h2>${esc(t("storage", "存储"))}</h2></div>
        <div class="panel-body"><dl class="facts">
          ${fact(t("database", "数据库"), bytes(disk.db_bytes), true)}
          ${fact(t("dataDir", "数据目录"), bytes(disk.data_bytes), true)}
          ${fact(t("songs", "歌曲"), num(disk.songs))}
          ${fact(t("history", "历史"), num(disk.history))}
          ${fact(t("totalPlays", "总播放"), num(disk.plays))}
          ${fact(t("dataPath", "路径"), system.data_dir, true)}
        </dl></div>
      </section>

      <section class="panel col-2">
        <div class="panel-head"><h2>${esc(t("diagnostics", "运行环境"))}</h2></div>
        <div class="panel-body"><dl class="facts">
          ${fact(t("version", "版本"), system.version, true)}
          ${fact(t("uptime", "运行时长"), duration(system.uptime))}
          ${fact(t("python", "Python"), system.python, true)}
          ${fact(t("ffmpeg", "FFmpeg"), system.ffmpeg || t("missing", "未找到"), true)}
          ${fact(t("font", "字体"), system.font ? t("ready", "已就绪") : t("missing", "缺失"))}
          ${fact(t("startedAt", "启动时间"), dayTime(system.started_at))}
        </dl></div>
      </section>

      <section class="panel">
        <div class="panel-head"><h2>${esc(t("sendConfig", "发送与点歌"))}</h2></div>
        <div class="panel-body">
          <div class="field"><label>${esc(t("sendModes", "发送方式"))}</label>
            <div class="chips">${config.send_modes
              .map((mode) => `<span class="chip">${esc(MODE_LABELS[mode] || mode)}</span>`)
              .join("")}</div>
          </div>
          <div class="field"><label>${esc(t("selectModes", "候选方式"))}</label>
            <div class="chips">${config.select_modes
              .map((mode) => `<span class="chip">${esc(MODE_LABELS[mode] || mode)}</span>`)
              .join("")}</div>
          </div>
          <div class="field"><label>${esc(t("prefixRoutes", "关键词路由"))}</label>${prefixes}</div>
        </div>
      </section>
    </div>
  </div>`;
}

/* ---------- render ---------- */
function render() {
  if (!VIEWS[state.view]) state.view = "overview";
  $("page-title").textContent = VIEWS[state.view].title();
  $("page-sub").textContent = VIEWS[state.view].sub();
  for (const button of document.querySelectorAll(".nav-item")) {
    const active = button.dataset.view === state.view;
    button.classList.toggle("is-active", active);
    button.setAttribute("aria-current", active ? "page" : "false");
  }
  const builders = {
    overview: viewOverview,
    sources: viewSources,
    activity: viewActivity,
    library: viewLibrary,
    tools: viewTools,
  };
  const scroll = view.scrollTop;
  view.innerHTML = builders[state.view]();
  view.scrollTop = scroll;
  hydrateIcons(view);
  if (state.data) $("side-version").textContent = state.data.system.version;
}

function setView(name) {
  if (!VIEWS[name]) return;
  state.view = name;
  document.body.classList.remove("nav-open");
  $("scrim").hidden = true;
  if (name === "library" && !state.library.items.length && !state.library.playlists.length) {
    state.library.loading = true;
  }
  render();
  if (name === "activity") loadEvents();
  if (name === "library") loadLibrary();
  if (name === "sources" || name === "tools") {
    loadOverview({ silent: Boolean(state.data) });
  }
}

/* ---------- actions ---------- */
async function reloadSources() {
  try {
    toast(t("reloading", "正在重载音源…"));
    const result = await bridge.apiPost("console/reload", {});
    toast(t("reloaded", "已重载 {n} 个音源").replace("{n}", String(result?.count ?? 0)));
    await loadOverview({ silent: true });
  } catch (error) {
    toast(apiErrorText(error), true);
  }
}

async function vacuum() {
  try {
    const result = await bridge.apiPost("console/vacuum", {});
    toast(
      result?.freed
        ? t("vacuumDone", "已释放 {size}").replace("{size}", bytes(result.freed))
        : t("vacuumNoop", "数据库已经很紧凑"),
    );
    await loadOverview({ silent: true });
  } catch (error) {
    toast(apiErrorText(error), true);
  }
}

async function clearEvents() {
  try {
    await bridge.apiPost("console/events/clear", {});
    state.events = [];
    toast(t("eventsCleared", "运行记录已清空"));
    await loadOverview({ silent: true });
  } catch (error) {
    toast(apiErrorText(error), true);
  }
}

async function deleteHistory(songId) {
  try {
    await bridge.apiPost(`history/${encodeURIComponent(songId)}/delete`, {});
    toast(t("historyDeleted", "已删除这条记录"));
    if (state.view === "library") await loadLibrary();
    loadOverview({ silent: true });
  } catch (error) {
    toast(apiErrorText(error), true);
  }
}

async function unfavorite(songId) {
  try {
    await bridge.apiPost("favorites", { stored_song_id: songId, favorite: false });
    toast(t("favoriteRemoved", "已取消收藏"));
    if (state.view === "library") await loadLibrary();
    loadOverview({ silent: true });
  } catch (error) {
    toast(apiErrorText(error), true);
  }
}

async function clearHistory() {
  const confirmed = await confirmAction(
    t("clearHistory", "清空历史"),
    t("clearHistoryConfirm", "将删除全部播放历史，歌曲、收藏与歌单不受影响。"),
    t("clear", "清空"),
  );
  if (!confirmed) return;
  try {
    const result = await bridge.apiPost("history/clear", {});
    toast(t("cleared", "已删除 {n} 条").replace("{n}", String(result?.deleted ?? 0)));
    if (state.view === "library") await loadLibrary();
    loadOverview({ silent: true });
  } catch (error) {
    toast(apiErrorText(error), true);
  }
}

async function renamePlaylist(playlistId, currentName) {
  const body = document.createElement("div");
  body.innerHTML = `<div class="field"><label>${esc(
    t("playlistName", "歌单名称"),
  )}</label><input class="input" id="playlist-name" maxlength="200" /></div>`;
  const input = body.querySelector("input");
  input.value = currentName;
  showDialog(t("renamePlaylist", "重命名歌单"), body, [
    { label: t("cancel", "取消"), action: closeDialog },
    {
      label: t("save", "保存"),
      primary: true,
      action: async () => {
        const name = input.value.trim();
        if (!name) return;
        closeDialog();
        try {
          await bridge.apiPost(`playlists/${encodeURIComponent(playlistId)}/rename`, {
            name,
          });
          toast(t("renameDone", "已重命名"));
          await loadLibrary();
        } catch (error) {
          toast(apiErrorText(error), true);
        }
      },
    },
  ]);
  input.focus();
  input.select();
}

async function deletePlaylist(playlistId, name) {
  const confirmed = await confirmAction(
    t("deletePlaylist", "删除歌单"),
    t("deletePlaylistConfirm", "删除「{name}」？歌曲与历史不会被删除。").replace(
      "{name}",
      name,
    ),
    t("delete", "删除"),
  );
  if (!confirmed) return;
  try {
    await bridge.apiPost(`playlists/${encodeURIComponent(playlistId)}/delete`, {});
    state.library.openId = "";
    toast(t("playlistDeleted", "歌单已删除"));
    await loadLibrary();
  } catch (error) {
    toast(apiErrorText(error), true);
  }
}

function importPlaylist() {
  const body = document.createElement("div");
  body.innerHTML = `<div class="field"><label>${esc(
    t("playlistReference", "歌单链接或 ID"),
  )}</label><input class="input" id="playlist-ref" maxlength="2000" placeholder="https://music.163.com/playlist?id=..." /></div>
    <p class="note">${esc(
      t("importHint", "支持网易云、QQ 音乐、酷狗、酷我的歌单链接，最多 1000 首。"),
    )}</p>`;
  const input = body.querySelector("input");
  showDialog(t("importPlaylist", "导入歌单"), body, [
    { label: t("cancel", "取消"), action: closeDialog },
    {
      label: t("import", "导入"),
      primary: true,
      action: async () => {
        const reference = input.value.trim();
        if (!reference) return;
        closeDialog();
        toast(t("importing", "正在导入歌单…"));
        try {
          const result = await bridge.apiPost("playlists/import", { reference });
          toast(
            t("imported", "已导入 {n} 首").replace("{n}", String(result?.imported ?? 0)),
          );
          state.library.tab = "playlists";
          state.library.openId = "";
          setView("library");
        } catch (error) {
          toast(apiErrorText(error), true);
        }
      },
    },
  ]);
  input.focus();
}

function openTest(sourceName) {
  const source = (state.data?.sources || []).find((item) => item.name === sourceName);
  if (!source) return;
  const body = document.createElement("div");
  body.innerHTML = `<div class="field"><label>${esc(
    t("query", "查询"),
  )}</label><input class="input" id="test-query" maxlength="200" value="${esc(
    t("defaultQuery", "晴天"),
  )}" /></div>
    <div id="test-result" class="test-result note">${esc(
      t("testHint", "运行后返回候选与耗时，用来确认这个音源当前是否可用。"),
    )}</div>`;
  const input = body.querySelector("input");
  const output = body.querySelector("#test-result");
  let busy = false;
  const run = async () => {
    const query = input.value.trim();
    if (!query || busy) return;
    busy = true;
    output.className = "test-result note";
    output.textContent = t("testing", "正在请求音源…");
    try {
      const result = await bridge.apiPost("console/test", {
        platform: source.name,
        query,
      });
      const songs = result?.songs || [];
      if (result?.ok) {
        output.className = "test-result";
        output.innerHTML = `<div class="result-head"><span class="pill ok">${esc(
          t("success", "成功"),
        )}</span><span class="note">${ms(result.ms)} · ${songs.length} ${esc(
          t("songsUnit", "首"),
        )}</span></div>`;
        songs.forEach((song, index) => {
          const row = document.createElement("div");
          row.className = "result-row";
          row.innerHTML = `<span class="num">${index + 1}</span>
            <span class="name">${esc(song.name)}</span>
            <span class="note">${esc(song.artists || "—")}</span>
            <button class="btn btn-quiet" type="button">${esc(t("audition", "试听"))}</button>`;
          row.querySelector("button").addEventListener("click", () => {
            closeDialog();
            audition.play(song);
          });
          output.append(row);
        });
      } else {
        output.className = "test-result";
        output.innerHTML = `<div class="result-head"><span class="pill bad">${esc(
          t("failed", "失败"),
        )}</span><span class="note">${ms(result?.ms)}</span></div>
          <p class="note">${esc(result?.error || t("noResult", "没有返回结果"))}</p>`;
      }
    } catch (error) {
      output.className = "test-result";
      output.innerHTML = `<div class="result-head"><span class="pill bad">${esc(
        t("failed", "失败"),
      )}</span></div><p class="note">${esc(error?.message || "")}</p>`;
    } finally {
      busy = false;
      loadOverview({ silent: true });
    }
  };
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      run();
    }
  });
  showDialog(`${t("test", "测试")} · ${source.display_name}`, body, [
    { label: t("close", "关闭"), action: closeDialog },
    { label: t("runTest", "运行测试"), primary: true, action: run },
  ]);
  input.focus();
  input.select();
}

function importLxSource() {
  const body = document.createElement("div");
  body.innerHTML = `<div class="field"><label>${esc(
    t("lxScript", "音源脚本（.js）"),
  )}</label>
      <div class="file-pick">
        <button class="btn" type="button" id="lx-pick"><span data-icon="download"></span>${esc(
          t("lxPickFile", "选择文件"),
        )}</button>
        <span class="note" id="lx-picked">${esc(t("lxNoFile", "未选择文件"))}</span>
        <input type="file" id="lx-file" accept=".js,.mjs,.txt,text/javascript,application/javascript" hidden />
      </div></div>
    <div class="field"><label>${esc(t("lxName", "名称（可选）"))}</label>
      <input class="input" id="lx-name" maxlength="40" placeholder="${esc(
        t("lxNamePlaceholder", "留空则用文件名"),
      )}" /></div>
    <p class="note">${esc(
      t("lxImportNote", "服务地址与卡密从脚本里自动读取，不需要手填；导入后立即启用。"),
    )}</p>`;
  const fileInput = body.querySelector("#lx-file");
  const pick = body.querySelector("#lx-pick");
  const picked = body.querySelector("#lx-picked");
  const nameInput = body.querySelector("#lx-name");
  let content = "";
  hydrateIcons(body);

  pick.addEventListener("click", () => fileInput.click());
  fileInput.addEventListener("change", async () => {
    const file = fileInput.files && fileInput.files[0];
    if (!file) return;
    picked.textContent = file.name;
    if (!nameInput.value.trim()) {
      nameInput.value = file.name.replace(/\.[^.]+$/, "").slice(0, 40);
    }
    try {
      content = await file.text();
    } catch {
      content = "";
      picked.textContent = t("lxReadFailed", "读取文件失败");
    }
  });

  showDialog(t("lxImportTitle", "导入本地音源"), body, [
    { label: t("cancel", "取消"), action: closeDialog },
    {
      label: t("lxImportConfirm", "导入并启用"),
      primary: true,
      action: async () => {
        if (!content.trim()) {
          toast(t("lxEmptyFile", "请先选择音源脚本"), true);
          return;
        }
        closeDialog();
        toast(t("lxImporting", "正在导入音源…"));
        try {
          const result = await bridge.apiPost("console/lx/import", {
            name: nameInput.value.trim(),
            script: content,
          });
          state.data.lx = result?.lx || state.data.lx;
          toast(
            t("lxImported", "已导入并启用「{name}」").replace(
              "{name}",
              result?.lx?.name || nameInput.value.trim(),
            ),
          );
          await loadOverview({ silent: true });
        } catch (error) {
          toast(apiErrorText(error), true);
        }
      },
    },
  ]);
}

async function activateLxSource(id) {
  try {
    const result = await bridge.apiPost("console/lx/activate", { id: id || "" });
    if (state.data) state.data.lx = result?.lx || state.data.lx;
    toast(
      id
        ? t("lxActivated", "已切换音源")
        : t("lxFallbackDone", "已改用配置选定的音源"),
    );
    await loadOverview({ silent: true });
  } catch (error) {
    toast(apiErrorText(error), true);
  }
}

async function activateBuiltinSource(id) {
  try {
    const result = await bridge.apiPost("console/lx/builtin", { id: id || "" });
    if (state.data) state.data.lx = result?.lx || state.data.lx;
    toast(t("lxBuiltinSwitched", "已切换内置音源"));
    await loadOverview({ silent: true });
  } catch (error) {
    toast(apiErrorText(error), true);
  }
}

async function removeLxSource(id, name) {
  const confirmed = await confirmAction(
    t("lxRemoveTitle", "删除本地音源"),
    t(
      "lxRemoveBody",
      "删除「{name}」后脚本文件一并移除；如果它正在使用，会回到配置选定的音源。",
    ).replace("{name}", name || ""),
    t("delete", "删除"),
  );
  if (!confirmed) return;
  try {
    const result = await bridge.apiPost("console/lx/remove", { id });
    if (state.data) state.data.lx = result?.lx || state.data.lx;
    toast(t("lxRemoved", "已删除「{name}」").replace("{name}", name || ""));
    await loadOverview({ silent: true });
  } catch (error) {
    toast(apiErrorText(error), true);
  }
}

async function probeLxSource() {
  try {
    if (state.data?.lx) state.data.lx.probing = true;
    render();
    const auto = state.lxProbeMode === "auto";
    await bridge.apiPost("console/lx/probe", { source_id: auto ? "auto" : "" });
    toast(
      auto
        ? t("lxProbeAutoStarted", "正在自动匹配所有内置音源，约需 1~2 分钟…")
        : t("lxProbeStarted", "正在检测各平台音质可用性…"),
    );
    const poll = setInterval(async () => {
      let status;
      try {
        status = await bridge.apiGet("console/lx/probe", {});
      } catch (error) {
        return;
      }
      if (status?.probing) return;
      clearInterval(poll);
      const result = status?.result || null;
      if (state.data?.lx) {
        state.data.lx.probe = result;
        state.data.lx.probing = false;
      }
      if (result?.ok) {
        toast(t("lxProbeDone", "检测完成：可用平台已标记"));
      } else {
        toast(t("lxProbeAllFail", "检测完成：暂无平台可用，试试换一个内置音源"), true);
      }
      await loadOverview({ silent: true });
    }, 4000);
  } catch (error) {
    if (state.data?.lx) state.data.lx.probing = false;
    render();
    toast(apiErrorText(error), true);
  }
}

async function toggleSource(name, enable) {
  if (!enable) {
    const confirmed = await confirmAction(
      t("sourceDisableTitle", "停用音源"),
      t("sourceDisableBody", "停用「{name}」后，点歌将不再使用该平台；随时可以重新启用。").replace(
        "{name}",
        (state.data?.sources || []).find((item) => item.name === name)?.display_name || name,
      ),
      t("sourceDisable", "停用"),
    );
    if (!confirmed) return;
  }
  try {
    await bridge.apiPost("console/sources/toggle", { name, enable });
    toast(enable ? t("sourceEnabled", "已启用") : t("sourceDisabled", "已停用"));
    await loadOverview({ silent: true });
  } catch (error) {
    toast(apiErrorText(error), true);
  }
}

async function reorderSources(order) {
  try {
    await bridge.apiPost("console/sources/reorder", { order });
    toast(t("sourcesReordered", "已更新音源尝试顺序"));
    await loadOverview({ silent: true });
  } catch (error) {
    toast(apiErrorText(error), true);
    await loadOverview({ silent: true });
  }
}

function bindSourceDnd() {
  document.addEventListener("dragstart", (event) => {
    const card = event.target.closest?.(".source-card");
    if (!card || card.classList.contains("is-disabled")) {
      event.preventDefault();
      return;
    }
    state.dragSource = card.dataset.source;
    card.classList.add("is-dragging");
    event.dataTransfer.effectAllowed = "move";
    try {
      event.dataTransfer.setData("text/plain", card.dataset.source);
    } catch {
      /* 某些环境不允许写 dataTransfer，忽略即可 */
    }
  });
  document.addEventListener("dragend", () => {
    state.dragSource = "";
    document
      .querySelectorAll(".source-card.is-dragging, .source-card.is-drop-target")
      .forEach((el) => el.classList.remove("is-dragging", "is-drop-target"));
  });
  document.addEventListener("dragover", (event) => {
    const card = event.target.closest?.(".source-card");
    if (!card || !state.dragSource || card.dataset.source === state.dragSource) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    document
      .querySelectorAll(".source-card.is-drop-target")
      .forEach((el) => el !== card && el.classList.remove("is-drop-target"));
    card.classList.add("is-drop-target");
  });
  document.addEventListener("drop", (event) => {
    const card = event.target.closest?.(".source-card");
    if (!card || !state.dragSource || card.dataset.source === state.dragSource) return;
    event.preventDefault();
    const order = (state.data?.sources || []).map((item) => item.name);
    const from = order.indexOf(state.dragSource);
    const to = order.indexOf(card.dataset.source);
    state.dragSource = "";
    document
      .querySelectorAll(".source-card.is-dragging, .source-card.is-drop-target")
      .forEach((el) => el.classList.remove("is-dragging", "is-drop-target"));
    if (from < 0 || to < 0) return;
    order.splice(to, 0, order.splice(from, 1)[0]);
    reorderSources(order);
  });
}

/* ---------- init ---------- */
let audition;
let loginManager;
let sourceDndBound = false;

function bindChrome() {
  for (const button of document.querySelectorAll(".nav-item")) {
    button.addEventListener("click", () => setView(button.dataset.view));
  }
  $("refresh").addEventListener("click", () => {
    if (state.view === "activity") loadEvents();
    else if (state.view === "library") loadLibrary();
    else loadOverview();
  });
  $("auto").addEventListener("change", (event) => {
    state.auto = event.target.checked;
    syncTimer();
  });
  $("collapse").addEventListener("click", () => {
    if (window.matchMedia("(max-width: 860px)").matches) {
      document.body.classList.remove("nav-open");
      $("scrim").hidden = true;
    } else {
      const collapsed = document.body.classList.toggle("is-collapsed");
      // 收起时按钮变成「展开」，保证随时能点回来
      $("collapse").dataset.icon = collapsed ? "expand" : "collapse";
      hydrateIcons($("collapse"));
    }
  });
  $("menu").addEventListener("click", () => {
    document.body.classList.toggle("nav-open");
    $("scrim").hidden = !document.body.classList.contains("nav-open");
  });
  $("scrim").addEventListener("click", () => {
    document.body.classList.remove("nav-open");
    $("scrim").hidden = true;
  });
  $("theme").addEventListener("click", toggleTheme);
  $("about").addEventListener("click", () =>
    showAboutDialog({
      t,
      showDialog,
      closeDialog,
      version: state.data?.system?.version,
    }),
  );
  $("dialog-close").addEventListener("click", closeDialog);
  $("dialog-form").addEventListener("submit", (event) => event.preventDefault());
  dialog.addEventListener("close", () => loginManager?.stop());

  view.addEventListener("click", onViewClick);
  view.addEventListener("change", (event) => {
    if (event.target.id === "filter-ok") {
      state.filter.ok = event.target.value;
      loadEvents();
    }
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && state.auto) refreshAuto(true);
  });
}

async function onViewClick(event) {
  const target = event.target.closest("[data-action]");
  if (!target) return;
  const { action } = target.dataset;
  switch (action) {
    case "setting-move": {
      // 调整有序多选项的优先级：收割草稿 -> 交换 -> 写回 -> 重渲染
      const dir = target.dataset.dir;
      state.settings.draft = harvestSettingsDraft();
      const bucket = state.settings.draft[target.dataset.section] || {};
      const list = [...(bucket[target.dataset.item] || [])];
      const index = list.indexOf(target.dataset.option);
      const swap = dir === "up" ? index - 1 : index + 1;
      if (index < 0 || swap < 0 || swap >= list.length) break;
      [list[index], list[swap]] = [list[swap], list[index]];
      bucket[target.dataset.item] = list;
      render();
      break;
    }
    case "test-source":
      openTest(target.dataset.source);
      break;
    case "login":
      loginManager.show();
      break;
    case "reload-sources":
      await reloadSources();
      break;
    case "lx-import":
      importLxSource();
      break;
    case "lx-activate":
      await activateLxSource(target.dataset.id);
      break;
    case "lx-builtin":
      await activateBuiltinSource(target.dataset.id);
      break;
    case "lx-builtin-toggle":
      state.lxBuiltinExpanded = !state.lxBuiltinExpanded;
      render();
      break;
    case "lx-delete":
      await removeLxSource(target.dataset.id, target.dataset.name);
      break;
    case "lx-probe":
      await probeLxSource();
      break;
    case "lx-probe-mode":
      state.lxProbeMode = target.dataset.mode === "auto" ? "auto" : "current";
      render();
      break;
    case "source-toggle":
      await toggleSource(target.dataset.name, target.dataset.enable === "true");
      break;
    case "voice-install":
      await installVoiceDependency(target.dataset.target);
      break;
    case "settings-save":
      await saveSettings();
      break;
    case "vacuum":
      await vacuum();
      break;
    case "clear-events":
      await clearEvents();
      break;
    case "reload-events":
      await loadEvents();
      break;
    case "filter-kind":
      state.filter.kind = target.dataset.kind;
      await loadEvents();
      break;
    case "goto-sources":
      setView("sources");
      break;
    case "goto-activity":
      setView("activity");
      break;
    case "library-tab":
      state.library.tab = target.dataset.tab;
      state.library.openId = "";
      await loadLibrary();
      break;
    case "audition": {
      const song = state.songs.get(String(target.dataset.song));
      if (song) await audition.play(song);
      break;
    }
    case "delete-history":
      await deleteHistory(target.dataset.song);
      break;
    case "unfavorite":
      await unfavorite(target.dataset.song);
      break;
    case "clear-history":
      await clearHistory();
      break;
    case "open-playlist":
      state.library.openId = target.dataset.playlist;
      await loadLibrary();
      break;
    case "close-playlist":
      state.library.openId = "";
      await loadLibrary();
      break;
    case "rename-playlist":
      await renamePlaylist(target.dataset.playlist, target.dataset.name);
      break;
    case "delete-playlist":
      await deletePlaylist(target.dataset.playlist, target.dataset.name);
      break;
    case "remove-song":
      try {
        await bridge.apiPost(
          `playlists/${encodeURIComponent(target.dataset.playlist)}/songs/${encodeURIComponent(
            target.dataset.song,
          )}/remove`,
          {},
        );
        toast(t("removed", "已移出歌单"));
        await loadLibrary();
      } catch (error) {
        toast(apiErrorText(error), true);
      }
      break;
    case "import-playlist":
      importPlaylist();
      break;
    default:
      break;
  }
}

function refreshAuto(silent = false) {
  if (state.view === "activity") loadEvents();
  else if (["overview", "sources", "tools"].includes(state.view)) {
    loadOverview({ silent: silent || Boolean(state.data) });
  }
}

function syncTimer() {
  clearInterval(state.timer);
  if (!state.auto) return;
  state.timer = setInterval(() => {
    if (!document.hidden) refreshAuto(true);
  }, 15000);
}

async function initialize() {
  applyTheme();
  const context = await bridge.ready();
  let locale = context?.locale || "zh-CN";
  applyStaticText();
  hydrateIcons();
  bindChrome();
  bridge.onContext((next) => {
    const nextLocale = next?.locale || "zh-CN";
    if (nextLocale === locale) return;
    locale = nextLocale;
    applyStaticText();
    render();
  });

  audition = createAudition({
    audio: $("audio"),
    elements: {
      root: $("audition"),
      art: $("audition-art"),
      title: $("audition-title"),
      artist: $("audition-artist"),
      time: $("audition-time"),
      total: $("audition-total"),
      range: $("audition-range"),
      toggle: $("audition-toggle"),
      close: $("audition-close"),
    },
    toast,
  });
  loginManager = createLoginManager({
    dialog,
    dialogBody,
    t,
    toast,
    showDialog: (title, body, actions) => showDialog(title, body, actions),
  });

  if (!sourceDndBound) {
    bindSourceDnd();
    sourceDndBound = true;
  }

  await loadOverview();
  syncTimer();
}

initialize().catch((error) => {
  markLive(false);
  renderError(error);
});
