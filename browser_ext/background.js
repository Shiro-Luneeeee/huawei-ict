/**
 * 声伴浏览器扩展后台桥接器 (Manifest V3)
 * - 仅连接本机回环 ws://127.0.0.1:18765，绝不上传隐私数据；
 * - 使用 chrome.alarms + 标签页事件双保险保活，防止 MV3 Service Worker 休眠断联；
 * - 实时在工具栏图标角标显示连接状态，并为弹窗提供状态查询、重连与一键扫描能力。
 */
const WS_URL = "ws://127.0.0.1:18765";
const KEEPALIVE_ALARM = "shengban_ws_keepalive";

let ws = null;
let reconnectTimer = null;
let lastScanSnapshot = null;

function updateBadge(connected) {
  try {
    chrome.action.setBadgeText({ text: connected ? "ON" : "" });
    chrome.action.setBadgeBackgroundColor({ color: connected ? "#14635C" : "#7A8684" });
    chrome.action.setTitle({
      title: connected ? "声伴网页助手（已连接本地主程序）" : "声伴网页助手（等待声伴主程序启动）",
    });
  } catch {}
}

function isWsOpen() {
  return Boolean(ws && ws.readyState === WebSocket.OPEN);
}

function connectBridge(force = false) {
  if (!force && ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
    return;
  }
  if (force && ws) {
    try {
      ws.close();
    } catch {}
    ws = null;
  }
  try {
    ws = new WebSocket(WS_URL);
  } catch {
    updateBadge(false);
    scheduleReconnect();
    return;
  }

  ws.onopen = () => {
    updateBadge(true);
    console.log("[声伴扩展] 已连接本地主程序");
  };

  ws.onmessage = async (event) => {
    let msg;
    try {
      msg = JSON.parse(event.data);
    } catch {
      return;
    }
    const { req_id, cmd, params } = msg;
    const reply = await handleCommand(cmd, params || {});
    if (cmd === "scan_page" && reply && reply.ok) {
      lastScanSnapshot = {
        time: Date.now(),
        title: reply.headline || reply.title || "当前网页",
        page_type: reply.page_type || "general",
        zone_count: Array.isArray(reply.zones) ? reply.zones.length : 0,
        filtered_count: Number(reply.filtered_count || 0),
        zones: (reply.zones || []).map((z) => ({
          zone_id: z.zone_id,
          label: z.label,
          item_count: z.item_count,
        })),
      };
    }
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ req_id, ...reply }));
    }
  };

  ws.onclose = () => {
    ws = null;
    updateBadge(false);
    scheduleReconnect();
  };

  ws.onerror = () => {
    updateBadge(false);
    try {
      ws && ws.close();
    } catch {}
  };
}

function scheduleReconnect() {
  if (reconnectTimer) return;
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectBridge();
  }, 2200);
}

async function getActiveTab() {
  const tabs = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  if (tabs && tabs.length) return tabs[0];
  const fallback = await chrome.tabs.query({ active: true });
  return fallback && fallback.length ? fallback[0] : null;
}

async function waitTabComplete(tabId, timeoutMs = 7000) {
  const deadline = Date.now() + timeoutMs;
  let tab = null;
  while (Date.now() < deadline && tabId) {
    try {
      const latest = await chrome.tabs.get(tabId);
      tab = latest;
      if (latest && latest.status === "complete") {
        break;
      }
    } catch {
      break;
    }
    await new Promise((r) => setTimeout(r, 240));
  }
  await new Promise((r) => setTimeout(r, 280));
  return tab;
}

async function ensureActiveOrNewTab(targetUrl, forceNewTab) {
  const wins = await chrome.windows.getAll({ windowTypes: ["normal"] });
  if (!wins || wins.length === 0) {
    const win = await chrome.windows.create({ url: targetUrl, focused: true });
    const createdTab = win && win.tabs && win.tabs.length ? win.tabs[0] : null;
    if (createdTab) return createdTab;
  }
  let tab = null;
  if (forceNewTab) {
    tab = await chrome.tabs.create({ url: targetUrl, active: true });
  } else {
    const cur = await getActiveTab();
    if (cur && cur.id) {
      tab = await chrome.tabs.update(cur.id, { url: targetUrl, active: true });
    } else {
      tab = await chrome.tabs.create({ url: targetUrl, active: true });
    }
  }
  if (tab && tab.windowId) {
    try {
      await chrome.windows.update(tab.windowId, { focused: true });
    } catch {}
  }
  return tab;
}

async function sendToTab(tabId, payload) {
  try {
    return await chrome.tabs.sendMessage(tabId, payload);
  } catch {
    try {
      await chrome.scripting.executeScript({ target: { tabId }, files: ["content.js"] });
      return await chrome.tabs.sendMessage(tabId, payload);
    } catch (err) {
      return {
        ok: false,
        error: `当前页面属于浏览器内置页，暂不支持直接读取（${err.message}）`,
      };
    }
  }
}

async function getWindowTabs() {
  const tabs = await chrome.tabs.query({ lastFocusedWindow: true });
  if (tabs && tabs.length) return tabs;
  return (await chrome.tabs.query({})) || [];
}

async function handleCommand(cmd, params) {
  if (cmd === "ping_version") {
    const manifest = chrome.runtime.getManifest ? chrome.runtime.getManifest() : {};
    return { ok: true, version: manifest.version || "1.5.0" };
  }
  if (cmd === "reload_extension") {
    try {
      setTimeout(() => chrome.runtime.reload(), 60);
      return { ok: true, reloading: true };
    } catch (err) {
      return { ok: false, error: err.message };
    }
  }
  if (cmd === "list_tabs") {
    const tabs = await getWindowTabs();
    const list = (tabs || []).map((t, idx) => ({
      index: idx + 1,
      tab_id: t.id,
      title: (t.title || "未命名网页").slice(0, 80),
      active: Boolean(t.active),
      internal: Boolean((t.url || "").startsWith("chrome://") || (t.url || "").startsWith("edge://")),
    }));
    return { ok: true, tabs: list };
  }

  if (cmd === "switch_tab") {
    const tabs = await getWindowTabs();
    let target = null;
    if (params.tab_id != null) {
      target = tabs.find((t) => t.id === Number(params.tab_id));
    }
    if (!target && params.tab_index != null) {
      const idx = Number(params.tab_index) - 1;
      if (idx >= 0 && idx < tabs.length) target = tabs[idx];
    }
    if (!target && params.title_query) {
      const q = String(params.title_query).toLowerCase();
      target = tabs.find((t) => (t.title || "").toLowerCase().includes(q));
    }
    if (!target) {
      return { ok: false, error: `没找到匹配的浏览器标签页“${params.title_query || params.tab_index || ""}”。` };
    }
    await chrome.tabs.update(target.id, { active: true });
    return { ok: true, tab_id: target.id, title: target.title || "目标网页" };
  }

  if (cmd === "close_tabs") {
    const tabs = await getWindowTabs();
    const mode = String(params.mode || "duplicates").toLowerCase();
    const toClose = [];
    if (mode === "duplicates") {
      const seenUrl = new Set();
      for (const t of tabs) {
        const key = (t.url || "").split("#")[0];
        if (!key) continue;
        if (seenUrl.has(key) && !t.active) {
          toClose.push(t.id);
        } else {
          seenUrl.add(key);
        }
      }
    } else if (mode === "others") {
      for (const t of tabs) {
        if (!t.active) toClose.push(t.id);
      }
    } else if (params.title_query) {
      const q = String(params.title_query).toLowerCase();
      for (const t of tabs) {
        if ((t.title || "").toLowerCase().includes(q)) toClose.push(t.id);
      }
    }
    if (toClose.length) {
      await chrome.tabs.remove(toClose);
    }
    return { ok: true, closed_count: toClose.length };
  }

  if (cmd === "compare_tabs") {
    const tabs = (await getWindowTabs()).filter(
      (t) => t.id && !(t.url || "").startsWith("chrome://") && !(t.url || "").startsWith("edge://")
    );
    if (tabs.length < 2) {
      return { ok: false, error: "当前浏览器里至少要打开两个普通网页标签，才能帮您横向对比哦。" };
    }
    let tabA = tabs.find((t) => t.id === Number(params.tab_id_a)) || tabs.find((t) => t.active) || tabs[0];
    let tabB =
      tabs.find((t) => t.id === Number(params.tab_id_b) && t.id !== tabA.id) ||
      tabs.find((t) => t.id !== tabA.id);
    const resA = await sendToTab(tabA.id, { cmd: "scan_page", params: { show_badges: false, sweep_scroll: false } });
    const resB = await sendToTab(tabB.id, { cmd: "scan_page", params: { show_badges: false, sweep_scroll: false } });
    return {
      ok: Boolean(resA && resA.ok && resB && resB.ok),
      page_a: {
        title: (resA && (resA.headline || resA.title)) || tabA.title,
        paragraphs: (resA && resA.key_paragraphs) || [],
        zones: (resA && resA.zones) || [],
      },
      page_b: {
        title: (resB && (resB.headline || resB.title)) || tabB.title,
        paragraphs: (resB && resB.key_paragraphs) || [],
        zones: (resB && resB.zones) || [],
      },
    };
  }

  if (cmd === "navigate_url") {
    const rawUrl = String(params.url || "").trim();
    if (!rawUrl) {
      return { ok: false, error: "缺少目标网址。" };
    }
    const targetUrl = /^https?:\/\//i.test(rawUrl) ? rawUrl : `https://${rawUrl}`;
    let tab = await ensureActiveOrNewTab(targetUrl, Boolean(params.new_tab));
    if (tab && tab.id) {
      const doneTab = await waitTabComplete(tab.id, 7500);
      if (doneTab) tab = doneTab;
    }
    const scanRes = tab && tab.id ? await sendToTab(tab.id, { cmd: "scan_page", params: { show_badges: true, sweep_scroll: false } }) : null;
    return {
      ok: true,
      tab_id: tab ? tab.id : null,
      title: (scanRes && (scanRes.headline || scanRes.title)) || (tab && tab.title) || "目标网页",
      scan: scanRes && scanRes.ok ? scanRes : null,
    };
  }

  if (cmd === "click_text" && !params.preview_only) {
    const curTab = await getActiveTab();
    if (!curTab || !curTab.id) {
      return { ok: false, error: "当前没有正在浏览的网页标签页。" };
    }
    const beforeTabs = await chrome.tabs.query({});
    const beforeIds = new Set((beforeTabs || []).map((t) => t.id));
    const clickRes = await sendToTab(curTab.id, { cmd: "click_text", params });
    if (!clickRes || !clickRes.ok) {
      return clickRes;
    }
    await new Promise((r) => setTimeout(r, 480));
    const afterTabs = await chrome.tabs.query({});
    const newTabs = (afterTabs || []).filter((t) => t.id && !beforeIds.has(t.id));
    let followTab = newTabs.length ? newTabs[newTabs.length - 1] : curTab;
    if (followTab && followTab.id && followTab.id !== curTab.id) {
      try {
        await chrome.tabs.update(followTab.id, { active: true });
        if (followTab.windowId) {
          await chrome.windows.update(followTab.windowId, { focused: true });
        }
      } catch {}
    }
    if (followTab && followTab.id) {
      await waitTabComplete(followTab.id, 6500);
      const scanRes = await sendToTab(followTab.id, { cmd: "scan_page", params: { show_badges: true, sweep_scroll: false } });
      if (scanRes && scanRes.ok) {
        clickRes.scan = scanRes;
        clickRes.followed_tab_id = followTab.id;
      }
    }
    return clickRes;
  }

  const tab = await getActiveTab();
  if (!tab || !tab.id) {
    return { ok: false, error: "当前没有正在浏览的网页标签页。" };
  }
  if (cmd === "go_back") {
    try {
      await chrome.tabs.goBack(tab.id);
      return { ok: true };
    } catch (err) {
      return { ok: false, error: `网页后退失败：${err.message}` };
    }
  }
  return await sendToTab(tab.id, { cmd, params });
}

function ensureKeepaliveAlarm() {
  try {
    chrome.alarms.create(KEEPALIVE_ALARM, { periodInMinutes: 0.4 });
  } catch {}
}

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === KEEPALIVE_ALARM && !isWsOpen()) {
    connectBridge();
  }
});

chrome.tabs.onActivated.addListener(() => {
  if (!isWsOpen()) connectBridge();
});

chrome.tabs.onUpdated.addListener((_tabId, changeInfo) => {
  if (changeInfo.status === "complete" && !isWsOpen()) {
    connectBridge();
  }
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || !msg.type) return false;

  if (msg.type === "popup_get_status") {
    (async () => {
      const tab = await getActiveTab();
      sendResponse({
        ok: true,
        connected: isWsOpen(),
        tab_title: tab && tab.title ? tab.title : "当前标签页",
        last_scan: lastScanSnapshot,
      });
    })();
    return true;
  }

  if (msg.type === "popup_reconnect") {
    connectBridge(true);
    setTimeout(() => {
      sendResponse({ ok: true, connected: isWsOpen() });
    }, 350);
    return true;
  }

  if (msg.type === "popup_scan_now") {
    (async () => {
      const res = await handleCommand("scan_page", { show_badges: true });
      if (res && res.ok) {
        lastScanSnapshot = {
          time: Date.now(),
          title: res.headline || res.title || "当前网页",
          page_type: res.page_type || "general",
          zone_count: Array.isArray(res.zones) ? res.zones.length : 0,
          filtered_count: Number(res.filtered_count || 0),
          zones: (res.zones || []).map((z) => ({
            zone_id: z.zone_id,
            label: z.label,
            item_count: z.item_count,
          })),
        };
      }
      sendResponse({ ok: Boolean(res && res.ok), result: res, connected: isWsOpen() });
    })();
    return true;
  }

  return false;
});

chrome.runtime.onStartup.addListener(() => {
  ensureKeepaliveAlarm();
  connectBridge();
});

chrome.runtime.onInstalled.addListener(() => {
  ensureKeepaliveAlarm();
  connectBridge();
});

ensureKeepaliveAlarm();
updateBadge(false);
connectBridge();
