const connPill = document.getElementById("connPill");
const connText = document.getElementById("connText");
const pageTitle = document.getElementById("pageTitle");
const zoneCount = document.getElementById("zoneCount");
const filteredCount = document.getElementById("filteredCount");
const zoneList = document.getElementById("zoneList");
const feedback = document.getElementById("feedback");
const btnScan = document.getElementById("btnScan");
const btnReconnect = document.getElementById("btnReconnect");

function setConn(connected) {
  connPill.classList.toggle("online", Boolean(connected));
  connText.textContent = connected ? "已连主程序" : "未连主程序";
}

function renderScan(scan) {
  if (!scan) return;
  if (scan.title) pageTitle.textContent = scan.title;
  zoneCount.textContent = `${scan.zone_count ?? (scan.zones ? scan.zones.length : 0)} 个`;
  filteredCount.textContent = `${scan.filtered_count ?? 0} 处`;

  const zones = scan.zones || [];
  zoneList.innerHTML = "";
  if (!zones.length) {
    const li = document.createElement("li");
    li.className = "empty-hint";
    li.textContent = "当前页面没有可拆分的独立交互区。";
    zoneList.appendChild(li);
    return;
  }
  for (const z of zones) {
    const li = document.createElement("li");
    li.className = "zone-item";
    const left = document.createElement("span");
    const num = document.createElement("span");
    num.className = "zone-num";
    num.textContent = `${z.zone_id}号`;
    left.appendChild(num);
    left.appendChild(document.createTextNode(z.label || "内容区"));

    const right = document.createElement("span");
    right.className = "zone-count";
    right.textContent = `${z.item_count ?? 0} 项`;

    li.appendChild(left);
    li.appendChild(right);
    zoneList.appendChild(li);
  }
}

function refreshStatus() {
  chrome.runtime.sendMessage({ type: "popup_get_status" }, (resp) => {
    if (chrome.runtime.lastError || !resp) {
      setConn(false);
      feedback.textContent = "扩展后台刚唤醒，请点击重连主程序。";
      return;
    }
    setConn(resp.connected);
    if (resp.tab_title) pageTitle.textContent = resp.tab_title;
    if (resp.last_scan) renderScan(resp.last_scan);
  });
}

btnScan.addEventListener("click", () => {
  feedback.textContent = "正在整理当前网页...";
  chrome.runtime.sendMessage({ type: "popup_scan_now" }, (resp) => {
    if (chrome.runtime.lastError || !resp) {
      feedback.textContent = "扫描失败，请刷新网页后重试。";
      return;
    }
    setConn(resp.connected);
    if (resp.ok && resp.result) {
      renderScan({
        title: resp.result.headline || resp.result.title,
        zone_count: (resp.result.zones || []).length,
        filtered_count: resp.result.filtered_count || 0,
        zones: resp.result.zones || [],
      });
      feedback.textContent = "已完成去噪与动态分区。";
    } else {
      feedback.textContent = (resp.result && resp.result.error) || "当前标签页暂不支持扫描。";
    }
  });
});

btnReconnect.addEventListener("click", () => {
  feedback.textContent = "正在连接本地声伴主程序...";
  chrome.runtime.sendMessage({ type: "popup_reconnect" }, (resp) => {
    const ok = Boolean(resp && resp.connected);
    setConn(ok);
    feedback.textContent = ok
      ? "已成功连接声伴主程序。"
      : "暂未检测到声伴主程序，请先运行 run_shengban.bat。";
  });
});

refreshStatus();
