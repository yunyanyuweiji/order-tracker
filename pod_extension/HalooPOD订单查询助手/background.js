/*
 * Haloo POD 订单查询助手 —— 后台
 *
 * 点扩展图标时的行为（不会把当前网页改成订单页）：
 *   1. 当前标签页就是站点 → 直接在那个页面上开/关面板；
 *   2. 否则在浏览器里找已打开的站点标签页：
 *        · 有「订单列表」页 → 切过去并开面板；
 *        · 只有站点的其它页面 → 切过去，再把该标签页导到订单列表，开面板；
 *   3. 整个浏览器都没开过站点 → 新开一个标签页到订单列表。
 */
'use strict';

const TARGET_URL = 'https://hailaopod.com/merchant/order-manage/list';
const FILES = ['content/parse.js', 'content/xlsx.js', 'content/content.js'];

// hailaopod.com（真实域名）与 hallaopod.com（历史拼写）都算站点
const SITE_PATTERNS = [
  'https://*.hailaopod.com/*',
  'https://hailaopod.com/*',
  'https://*.hallaopod.com/*',
  'https://hallaopod.com/*'
];
const SITE_RE = /^https?:\/\/([a-z0-9-]+\.)*(hailaopod|hallaopod)\.com(\/|$|\?|#)/i;
const ORDER_RE = /^https?:\/\/[^/]*\/(merchant\/)?order-manage\/list/i;

function isSite(url) {
  return !!url && SITE_RE.test(url);
}

function isOrderPage(url) {
  return !!url && ORDER_RE.test(url);
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function waitComplete(tabId, timeout) {
  return new Promise((resolve) => {
    let settled = false;
    const finish = (v) => {
      if (settled) return;
      settled = true;
      try {
        chrome.tabs.onUpdated.removeListener(onUpdated);
      } catch (e) {}
      resolve(v);
    };
    const onUpdated = (id, info) => {
      if (id === tabId && info && info.status === 'complete') finish(true);
    };
    chrome.tabs.onUpdated.addListener(onUpdated);
    chrome.tabs
      .get(tabId)
      .then((t) => {
        if (t && t.status === 'complete') finish(true);
      })
      .catch(() => {});
    setTimeout(() => finish(false), timeout || 15000);
  });
}

/** 浏览器里已打开的站点标签页（订单列表页优先） */
async function findSiteTab() {
  let tabs = [];
  try {
    tabs = await chrome.tabs.query({ url: SITE_PATTERNS });
  } catch (e) {
    tabs = [];
  }
  if (!tabs || !tabs.length) {
    try {
      const all = await chrome.tabs.query({});
      tabs = (all || []).filter((t) => isSite(t.url));
    } catch (e) {
      tabs = [];
    }
  }
  tabs = tabs.filter((t) => t && t.id != null);
  if (!tabs.length) return null;
  const order = tabs.find((t) => isOrderPage(t.url));
  return order || tabs[0];
}

async function focusTab(tab) {
  try {
    if (tab.id != null) await chrome.tabs.update(tab.id, { active: true });
  } catch (e) {}
  if (tab.windowId != null) {
    try {
      await chrome.windows.update(tab.windowId, { focused: true });
    } catch (e) {}
  }
}

async function inject(tabId) {
  try {
    await chrome.scripting.executeScript({ target: { tabId }, files: FILES });
    return true;
  } catch (e) {
    return false;
  }
}

async function togglePanel(tabId) {
  // 页面上已经有内容脚本时（站点页面）直接发消息，省掉一次注入
  try {
    await chrome.tabs.sendMessage(tabId, { type: 'HALLA_TOGGLE' });
    return true;
  } catch (e) {}
  const ok = await inject(tabId);
  if (!ok) return false;
  try {
    await chrome.tabs.sendMessage(tabId, { type: 'HALLA_TOGGLE' });
    return true;
  } catch (e) {
    return false;
  }
}

/** 确保面板可见（不会把它关掉），可选把查询词填进去并自动开始查询 */
async function showPanel(tabId, q, run) {
  const r = await sendToTab(tabId, { type: 'HALLA_SHOW', q: q || '', run: !!run });
  return !!(r && r.ok !== false);
}

/**
 * 往标签页里发消息。
 * 先直接发（内容脚本通常早就在了，省掉一次 executeScript 的往返），
 * 只有发不出去（页面没注入 / 还在加载）时才注入再重试。
 */
async function sendToTab(tabId, message) {
  for (let i = 0; i < 3; i++) {
    try {
      const res = await chrome.tabs.sendMessage(tabId, message);
      return res === undefined ? { ok: true } : res;
    } catch (e) {
      if (i >= 2) break;
      try {
        await inject(tabId);
      } catch (e2) {}
      if (i === 1) await waitComplete(tabId, 3000);
      await sleep(i === 0 ? 60 : 150);
    }
  }
  return null;
}

/**
 * 把一个标签页准备成订单列表页：若路径不对，就在该标签页内跳转到订单列表
 * （只动那个标签页，不动用户正在看的页面）。
 */
async function ensureOrderPage(tab) {
  if (!tab || tab.id == null) return tab;
  const doNav = async () => {
    try {
      await chrome.tabs.update(tab.id, { url: TARGET_URL });
    } catch (e) {}
    await waitComplete(tab.id, 20000);
    await sleep(400);
  };
  if (isOrderPage(tab.url)) {
    if (tab.status && tab.status !== 'complete') await waitComplete(tab.id, 20000);
    return tab;
  }
  await doNav();
  return tab;
}

/** 找到/打开订单列表页并开面板；返回是否成功 */
async function openOrderPanel(q) {
  const found = await findSiteTab();
  let tab = found;
  if (tab) {
    await focusTab(tab);
  } else {
    try {
      tab = await chrome.tabs.create({ url: TARGET_URL, active: true });
    } catch (e) {
      console.error('[Haloo POD] 打开订单页失败', e);
      return false;
    }
    await waitComplete(tab.id, 25000);
    await sleep(500);
    return showPanel(tab.id, q, true);
  }

  if (!isOrderPage(tab.url)) {
    await ensureOrderPage(tab);
    await showPanel(tab.id, q, true);
    return true;
  }
  if (tab.status && tab.status !== 'complete') await waitComplete(tab.id, 20000);
  await sleep(200);
  return showPanel(tab.id, q, true);
}

chrome.action.onClicked.addListener(async (tab) => {
  bridgeEnsure();
  if (!tab || tab.id == null) return;

  // 1) 任何网页上都先就地开/关面板 —— 不跳转、不改当前页
  if (await togglePanel(tab.id)) return;

  // 2) 注入不了的页面（chrome:// 等）才退回到订单页
  await openOrderPanel();
});

/* ============================ 后台静默查询 ============================ */

// requestId -> { fromTabId, timer, ts }
const requests = new Map();

function deliver(tabId, message) {
  if (tabId == null) return;
  try {
    chrome.tabs.sendMessage(tabId, message).catch(() => {});
  } catch (e) {}
}

/** 找一个能在后台跑查询的订单标签页：已有的直接用，没有就新开一个后台标签页 */
async function runnerTab() {
  let tabs = [];
  try {
    tabs = (await chrome.tabs.query({ url: SITE_PATTERNS })) || [];
  } catch (e) {
    tabs = [];
  }
  if (!tabs.length) {
    try {
      const all = await chrome.tabs.query({});
      tabs = (all || []).filter((t) => t && isSite(t.url));
    } catch (e) {
      tabs = [];
    }
  }
  tabs = tabs.filter((t) => t && t.id != null);

  const order = tabs.find((t) => isOrderPage(t.url));
  if (order) {
    if (order.status && order.status !== 'complete') await waitComplete(order.id, 25000);
    return order.id;
  }
  if (tabs.length) {
    const t = tabs[0];
    await ensureOrderPage(t);
    return t.id;
  }
  let created = null;
  try {
    created = await chrome.tabs.create({ url: TARGET_URL, active: false });
  } catch (e) {
    return null;
  }
  await waitComplete(created.id, 30000);
  await sleep(600);
  return created.id;
}

async function handleQuery(msg, sender) {
  const requestId = msg.requestId;
  const fromTabId = sender && sender.tab ? sender.tab.id : null;
  if (!msg.q || !requestId) return { ok: false, error: '缺少查询内容' };

  const timer = setTimeout(() => {
    if (!requests.has(requestId)) return;
    requests.delete(requestId);
    deliver(fromTabId, { type: 'HALLA_RESULT', requestId, ok: false, error: '后台查询超时，请确认订单页已登录' });
  }, 70000);
  requests.set(requestId, { fromTabId, timer, ts: Date.now() });

  const tabId = await runnerTab();
  if (tabId == null) {
    clearTimeout(timer);
    requests.delete(requestId);
    deliver(fromTabId, { type: 'HALLA_RESULT', requestId, ok: false, error: '打不开订单列表页' });
    return { ok: false, error: '打不开订单列表页' };
  }

  const res = await sendToTab(tabId, { type: 'HALLA_RUN', q: msg.q, requestId });
  if (!res) {
    clearTimeout(timer);
    requests.delete(requestId);
    deliver(fromTabId, { type: 'HALLA_RESULT', requestId, ok: false, error: '订单标签页没有响应（可能未登录）' });
    return { ok: false, error: '订单标签页没有响应（可能未登录）' };
  }
  if (res.ok === false) {
    // 订单页明确拒绝了（比如不在订单列表、或正在跑别的查询）
    clearTimeout(timer);
    requests.delete(requestId);
    const error = res.error || '订单页无法执行查询';
    deliver(fromTabId, { type: 'HALLA_RESULT', requestId, ok: false, error });
    return { ok: false, error };
  }
  return { ok: true, tabId };
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg) return false;

  // 面板里点「查询」：在当前标签页不跳转的前提下，去订单标签页里静默查询
  if (msg.type === 'HALLA_QUERY') {
    handleQuery(msg, sender).then(sendResponse, (e) =>
      sendResponse({ ok: false, error: String((e && e.message) || e) })
    );
    return true;
  }

  // 订单标签页里跑完查询 → 把结果送回点「查询」的那个页面
  if (msg.type === 'HALLA_RUN_RESULT') {
    const rec = requests.get(msg.requestId);
    if (rec) {
      requests.delete(msg.requestId);
      clearTimeout(rec.timer);
      deliver(rec.fromTabId, {
        type: 'HALLA_RESULT',
        requestId: msg.requestId,
        ok: !!msg.ok,
        rows: msg.rows || null,
        error: msg.error || '',
        ms: msg.ms || 0,
        missing: msg.missing || []
      });
    }
    bridgeOnRunResult(msg);
    bridgeEnsure();
    sendResponse({ ok: true });
    return false;
  }

  // 本地桥：订单页里的查询结果由 bridgeOnRunResult 接收（不经过面板）

  // 面板里点「查询」但当前标签页不是订单列表：切到（或打开）订单列表页，
  // 而不是把当前这个网页整页跳转过去。
  if (msg.type === 'HALLA_OPEN_ORDER' || msg.type === 'HALLA_NAV') {
    const senderTab = sender && sender.tab;
    (async () => {
      const found = await findSiteTab();
      if (found) {
        await focusTab(found);
        await ensureOrderPage(found);
        await showPanel(found.id, msg.q, true);
        sendResponse({ ok: true, switched: true, tabId: found.id });
        return;
      }
      if (senderTab && senderTab.id != null && isSite(senderTab.url)) {
        // 浏览器里只有这一个站点标签页：让它自己切到订单列表
        await chrome.tabs.update(senderTab.id, { url: TARGET_URL });
        await waitComplete(senderTab.id, 20000);
        await sleep(400);
        await showPanel(senderTab.id, msg.q, true);
        sendResponse({ ok: true, switched: false, tabId: senderTab.id });
        return;
      }
      await openOrderPanel(msg.q);
      sendResponse({ ok: true, switched: false });
    })();
    return true;
  }

  return false;
});

/* ============================ 本地桥（给「物流异常单查询」桌面程序用） ============================
 *
 * 桌面程序启动 127.0.0.1 的 HTTP 桥后，本扩展在后台轮询 47821-47830 端口：
 *   /api/ping    探测桥服务
 *   /api/hello   上报插件版本（v1.8.0+），不符合要求会被桌面程序拒绝
 *   /api/poll    领任务（长轮询 20 秒），任务是 { taskId, numbers: [...] }
 *   /api/progress 报告进度
 *   /api/result  回传订单行（rows）与没查到的单号（missing）
 *
 * 任务进度存在 chrome.storage.local 的 halla_bridge_state：
 * 每批最多 100 个单号，一批查完再自动派下一批；浏览器/后台被回收后能续上。
 * 复用与面板完全相同的订单页查询逻辑（HALLA_RUN），不经过面板。
 * ========================================================================== */

const BRIDGE_SERVICE = 'order-tracker-pod-bridge';
const BRIDGE_PROTOCOL = 1;
const BRIDGE_PORTS = [47821, 47822, 47823, 47824, 47825, 47826, 47827, 47828, 47829, 47830];
const BRIDGE_CHUNK = 100;
const BRIDGE_CHUNK_TIMEOUT_MS = 240000;
const BRIDGE_STATE_KEY = 'halla_bridge_state';

let bridgePort = null;
let bridgeLoopRunning = false;
let bridgeKeepalive = null;

function bridgeSupported() {
  try {
    return !!(
      typeof fetch === 'function' &&
      chrome &&
      chrome.storage &&
      chrome.storage.local &&
      chrome.runtime &&
      typeof chrome.runtime.getManifest === 'function'
    );
  } catch (e) {
    return false;
  }
}

function bridgeSleep(ms) {
  return sleep(ms);
}

async function bridgeStorageGet() {
  try {
    const o = await chrome.storage.local.get(BRIDGE_STATE_KEY);
    return (o && o[BRIDGE_STATE_KEY]) || null;
  } catch (e) {
    return null;
  }
}

async function bridgeStorageSet(state) {
  try {
    const o = {};
    o[BRIDGE_STATE_KEY] = state;
    await chrome.storage.local.set(o);
  } catch (e) {}
}

async function bridgeStorageClear() {
  try {
    await chrome.storage.local.remove(BRIDGE_STATE_KEY);
  } catch (e) {}
}

async function bridgeFetch(port, path, opts, timeoutMs) {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), timeoutMs || 3000);
  try {
    const options = Object.assign({ cache: 'no-store' }, opts || {}, { signal: ctl.signal });
    const res = await fetch('http://127.0.0.1:' + port + path, options);
    let data = null;
    try {
      data = await res.json();
    } catch (e) {}
    return { ok: res.ok, data: data };
  } catch (e) {
    return { ok: false, data: null };
  } finally {
    clearTimeout(timer);
  }
}

function bridgePost(port, path, body, timeoutMs) {
  return bridgeFetch(
    port,
    path,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {})
    },
    timeoutMs || 5000
  );
}

async function bridgeFind() {
  for (let i = 0; i < BRIDGE_PORTS.length; i++) {
    const port = BRIDGE_PORTS[i];
    const r = await bridgeFetch(port, '/api/ping', {}, 1200);
    if (r.ok && r.data && r.data.service === BRIDGE_SERVICE) return port;
  }
  return null;
}

async function bridgeHello(port) {
  let mf = null;
  try {
    mf = chrome.runtime.getManifest();
  } catch (e) {}
  const r = await bridgePost(
    port,
    '/api/hello',
    {
      pluginVersion: (mf && mf.version) || '',
      protocol: BRIDGE_PROTOCOL,
      extension: 'halla-order-helper'
    },
    3000
  );
  return !!(r.ok && r.data && r.data.ok === true);
}

async function bridgeEnsurePort() {
  if (bridgePort) return bridgePort;
  const found = await bridgeFind();
  if (!found) return null;
  const ok = await bridgeHello(found);
  if (!ok) return null;
  bridgePort = found;
  return found;
}

async function bridgePostProgress(st) {
  const port = await bridgeEnsurePort();
  if (!port || !st) return;
  const numbers = st.numbers || [];
  const chunks = Math.max(1, Math.ceil(numbers.length / BRIDGE_CHUNK));
  const idx = st.chunkIndex || 0;
  const done = Math.min(numbers.length, idx * BRIDGE_CHUNK);
  const message =
    idx >= chunks
      ? 'POD 查询完成，正在回传结果'
      : '已查完第 ' + idx + ' 批（约 ' + done + '/' + numbers.length + ' 个单号）';
  await bridgePost(
    port,
    '/api/progress',
    { taskId: st.taskId, done: done, total: numbers.length, message: message },
    4000
  );
}

async function bridgeDispatchChunk() {
  const st = await bridgeStorageGet();
  if (!st) return;
  const numbers = st.numbers || [];
  const chunks = [];
  for (let i = 0; i < numbers.length; i += BRIDGE_CHUNK) chunks.push(numbers.slice(i, i + BRIDGE_CHUNK));
  if ((st.chunkIndex || 0) >= chunks.length) {
    await bridgeFinishTask(st);
    return;
  }
  const chunk = chunks[st.chunkIndex || 0];
  const reqId = 'podbridge-' + Date.now() + '-' + Math.random().toString(36).slice(2, 8);
  st.requestId = reqId;
  st.requestTs = Date.now();
  await bridgeStorageSet(st);

  let tabId = null;
  try {
    tabId = await runnerTab();
  } catch (e) {
    tabId = null;
  }
  if (tabId == null) {
    await bridgeRecordChunkError(reqId, '打不开 Haloo POD 订单列表页（请确认已登录 hailapod.com）');
    return;
  }

  let res = null;
  try {
    res = await sendToTab(tabId, { type: 'HALLA_RUN', q: chunk.join(' '), requestId: reqId });
  } catch (e) {
    res = null;
  }
  if (!res || res.ok === false) {
    await bridgeRecordChunkError(
      reqId,
      (res && res.error) || 'Haloo POD 订单页没有响应（可能未登录）'
    );
    return;
  }
  bridgePostProgress(st);
  // 看门狗：Service Worker 被回收时，30 秒一次的 alarm 会兜底检查超时
  try {
    setTimeout(() => {
      bridgeWatchdog();
    }, BRIDGE_CHUNK_TIMEOUT_MS + 5000);
  } catch (e) {}
}

async function bridgeRecordChunkError(reqId, errorText) {
  const st = await bridgeStorageGet();
  if (!st || st.requestId !== reqId) return;
  st.errors = (st.errors || []).concat([String(errorText || '查询失败')]);
  st.chunkIndex = (st.chunkIndex || 0) + 1;
  st.requestId = null;
  st.requestTs = 0;
  await bridgeStorageSet(st);
  await bridgePostProgress(st);
  await bridgeDispatchChunk();
}

async function bridgeOnRunResult(msg) {
  if (!msg || !msg.requestId) return;
  const st = await bridgeStorageGet();
  if (!st || st.requestId !== msg.requestId) return;
  if (msg.ok && Array.isArray(msg.rows)) {
    const clean = msg.rows.map((r) => ({
      logisticsNo: String((r && r.logisticsNo) || ''),
      merchantOrderNo: String((r && r.merchantOrderNo) || ''),
      createTime: String((r && r.createTime) || ''),
      shopName: String((r && r.shopName) || ''),
      center: String((r && r.center) || ''),
      centerRaw: String((r && r.centerRaw) || '')
    }));
    st.rows = (st.rows || []).concat(clean);
    st.missing = (st.missing || []).concat(Array.isArray(msg.missing) ? msg.missing : []);
  } else {
    st.errors = (st.errors || []).concat([String(msg.error || '查询失败')]);
  }
  st.chunkIndex = (st.chunkIndex || 0) + 1;
  st.requestId = null;
  st.requestTs = 0;
  await bridgeStorageSet(st);
  await bridgePostProgress(st);
  await bridgeDispatchChunk();
}

async function bridgeFinishTask(st) {
  const seen = {};
  const rows = [];
  (st.rows || []).forEach((r) => {
    const key = String(r.logisticsNo || '') + '|' + String(r.merchantOrderNo || '');
    if (seen[key]) return;
    seen[key] = true;
    rows.push(r);
  });
  const numbers = st.numbers || [];
  const foundByNo = {};
  rows.forEach((r) => {
    if (r.logisticsNo) foundByNo[r.logisticsNo] = true;
  });
  const missingSet = {};
  (st.missing || []).forEach((x) => {
    const s = String(x || '').trim();
    if (s) missingSet[s] = true;
  });
  numbers.forEach((n) => {
    const s = String(n || '').trim();
    if (s && !foundByNo[s]) missingSet[s] = true;
  });
  const missing = Object.keys(missingSet);
  const errors = st.errors || [];
  const payload = {
    taskId: st.taskId,
    ok: rows.length > 0,
    rows: rows,
    missing: missing,
    error: rows.length ? '' : errors[0] || '这些单号都没有查到结果',
    errors: errors
  };

  const port = await bridgeEnsurePort();
  if (port) {
    const r = await bridgePost(port, '/api/result', payload, 8000);
    if (r.ok) {
      await bridgeStorageClear();
      return;
    }
  }
  // 桥已不在（桌面程序关了）：丢弃本次任务状态，回到发现服务状态
  await bridgeStorageClear();
}

async function bridgeWatchdog() {
  const st = await bridgeStorageGet();
  if (!st || !st.requestId || !st.requestTs) return;
  if (Date.now() - st.requestTs > BRIDGE_CHUNK_TIMEOUT_MS) {
    await bridgeRecordChunkError(
      st.requestId,
      'POD 订单页响应超时（请确认已登录，且没有被登录/验证弹窗挡住）'
    );
  }
}

async function bridgeLoop() {
  if (bridgeLoopRunning) return;
  bridgeLoopRunning = true;
  while (true) {
    try {
      if (!bridgeSupported()) {
        await bridgeSleep(1500);
        continue;
      }
      if (!bridgePort) {
        const found = await bridgeFind();
        if (!found) {
          await bridgeSleep(1500);
          continue;
        }
        const ok = await bridgeHello(found);
        if (!ok) {
          await bridgeSleep(3000);
          continue;
        }
        bridgePort = found;
      }
      const st = await bridgeStorageGet();
      if (st) {
        // 正在查某一批：只报告在线，不再领新任务
        await bridgeFetch(bridgePort, '/api/ping', {}, 3000);
        await bridgeSleep(1500);
        continue;
      }
      const r = await bridgeFetch(bridgePort, '/api/poll?wait=20', {}, 26000);
      if (!r.ok || !r.data) {
        bridgePort = null;
        await bridgeSleep(1200);
        continue;
      }
      const task = r.data.task;
      if (task && task.taskId && Array.isArray(task.numbers) && task.numbers.length) {
        await bridgeStartTask(task);
      }
    } catch (e) {
      bridgePort = null;
      await bridgeSleep(1500);
    }
  }
}

async function bridgeStartTask(task) {
  const existing = await bridgeStorageGet();
  if (existing) return;
  const numbers = (task.numbers || []).map((s) => String(s || '').trim()).filter(Boolean);
  if (!numbers.length) return;
  const st = {
    taskId: task.taskId,
    numbers: numbers,
    total: numbers.length,
    chunkIndex: 0,
    rows: [],
    missing: [],
    errors: [],
    requestId: null,
    requestTs: 0
  };
  await bridgeStorageSet(st);
  bridgePostProgress(st);
  await bridgeDispatchChunk();
}

/** 确保后台桥轮询 + 每 30 秒的看门狗 alarm 在跑（扩展启动/点图标/有结果时调用） */
function bridgeEnsure() {
  if (!bridgeSupported()) return;
  try {
    chrome.alarms.get('bridge_watch', (alarm) => {
      if (!alarm) chrome.alarms.create('bridge_watch', { periodInMinutes: 0.5 });
    });
  } catch (e) {}
  try {
    if (!bridgeKeepalive) {
      bridgeKeepalive = setInterval(() => {
        try {
          chrome.runtime.getPlatformInfo(() => {});
        } catch (e) {}
      }, 20000);
    }
  } catch (e) {}
  if (!bridgeLoopRunning) bridgeLoop();
}

try {
  chrome.runtime.onInstalled.addListener(() => bridgeEnsure());
} catch (e) {}
try {
  chrome.runtime.onStartup.addListener(() => bridgeEnsure());
} catch (e) {}
try {
  chrome.alarms.onAlarm.addListener((alarm) => {
    if (alarm && alarm.name === 'bridge_watch') {
      bridgeEnsure();
      bridgeWatchdog();
    }
  });
} catch (e) {}

// 扩展加载后立即开始桥轮询（桌面程序打开时点击「连接 POD」几秒内即可握手）
bridgeEnsure();
