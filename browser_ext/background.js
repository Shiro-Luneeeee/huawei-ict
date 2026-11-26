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

async function handleCommand(cmd, params) {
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
