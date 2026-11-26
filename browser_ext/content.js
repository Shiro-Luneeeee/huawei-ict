/**
 * 声伴网页内容脚本 v2.0：
 * 1. DOM 去噪：自动隐藏悬浮促销弹窗、广告 iframe 与装饰杂框；
 * 2. 动态自适应分区编号：根据真实网页结构发现 1..N 个有意义的交互分区（绝不写死 3 个），
 *    同时兼容 demo_shop.html 与熟路模板；
 * 3. 正文语义提炼 (extractPageDigest)：抽离标题、页面类型、核心段落与各分区条目预览，
 *    滤除导航杂项与网址链接，让声伴真正理解网页内容并有重点地自然汇报；
 * 4. 直连操作与实证核验：触发点击/输入后比对真实页面反馈与状态变动。
 */
(() => {
  if (window.__SHENGBAN_CONTENT_LOADED__) return;
  window.__SHENGBAN_CONTENT_LOADED__ = true;

  const SENSITIVE_RE = /(结算|支付|付款|提交订单|立即购买|下单|删除|清空|发送|确认提交|确认购买|注销|转账)/;
  const PROMO_RE = /(promo|popup|modal-ad|float-ad|floating-ad|ad-banner|advert|coupon-modal|toast-ad|推广|领券弹窗|限时抢购浮窗)/i;
  const URL_RE = /https?:\/\/\S+/gi;
  const CHROME_NOISE_RE = /^(关闭|返回顶部|回到顶部|更多|展开|收起|登录|注册|下载APP|隐私政策|用户协议|京ICP备|沪ICP备|版权所有)$/i;

  let zoneRegistry = new Map(); // zone_id -> { zone_id, label, role, selector, rootEl, items: [...] }

  function cleanText(s) {
    return (s || "")
      .replace(URL_RE, "")
      .replace(/[\u200B-\u200D\uFEFF]/g, "")
      .replace(/\s+/g, " ")
      .trim();
  }

  function isVisible(el) {
    if (!el || el.nodeType !== 1) return false;
    if (el.dataset && el.dataset.sbDenoised === "1") return false;
    if (el.classList && el.classList.contains("sb-zone-badge")) return false;
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden" || parseFloat(style.opacity) < 0.05) {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 4 && r.height > 4;
  }

  function xRatioOf(el) {
    if (!el) return 0.5;
    const r = el.getBoundingClientRect();
    const vw = Math.max(window.innerWidth || 1280, 1);
    const cx = r.left + r.width / 2;
    return Math.max(0, Math.min(1, Number((cx / vw).toFixed(3))));
  }

  function cssSelectorFor(el) {
    if (!el || el.nodeType !== 1) return "";
    if (el.id) return `#${CSS.escape(el.id)}`;
    const roleAttr = el.getAttribute("data-sb-role");
    if (roleAttr) return `[data-sb-role='${CSS.escape(roleAttr)}']`;
    const tag = el.tagName.toLowerCase();
    const cls = Array.from(el.classList || [])
      .filter((c) => !c.startsWith("sb-") && /^[A-Za-z0-9_-]{2,28}$/.test(c))
      .slice(0, 2)
      .map((c) => `.${CSS.escape(c)}`)
      .join("");
    return `${tag}${cls}`;
  }

  function clearBadges() {
    document.querySelectorAll(".sb-zone-badge").forEach((n) => n.remove());
  }

  function paintBadge(el, text) {
    if (!el || !isVisible(el)) return;
    const r = el.getBoundingClientRect();
    const badge = document.createElement("div");
    badge.className = "sb-zone-badge";
    badge.textContent = text;
    Object.assign(badge.style, {
      position: "fixed",
      left: `${Math.max(4, Math.min(window.innerWidth - 150, r.left + 8))}px`,
      top: `${Math.max(4, Math.min(window.innerHeight - 30, r.top - 10))}px`,
      zIndex: "2147483640",
      background: "#14635C",
      color: "#F7F7F5",
      fontFamily: "'Noto Serif SC', Georgia, serif",
      fontSize: "12px",
      fontWeight: "600",
      letterSpacing: "0.04em",
      padding: "2px 8px",
      borderRadius: "4px",
      border: "1px solid #0E4A44",
      pointerEvents: "none",
      boxShadow: "0 1px 4px rgba(18, 28, 26, 0.18)",
    });
    document.body.appendChild(badge);
  }

  function denoisePage() {
    let filtered = 0;
    const candidates = document.querySelectorAll("[data-ad], [data-promo], iframe, aside, div, section");
    for (const el of candidates) {
      if (el.classList.contains("sb-zone-badge") || el.dataset.sbDenoised === "1") continue;
      if (!isVisible(el)) continue;

      const style = window.getComputedStyle(el);
      const idCls = `${el.id || ""} ${typeof el.className === "string" ? el.className : ""} ${el.getAttribute("aria-label") || ""}`;

      if (
        el.hasAttribute("data-ad") ||
        el.hasAttribute("data-promo") ||
        (PROMO_RE.test(idCls) && (style.position === "fixed" || style.position === "sticky" || el.tagName === "IFRAME"))
      ) {
        el.style.setProperty("display", "none", "important");
        el.dataset.sbDenoised = "1";
        filtered++;
        continue;
      }

      if (el.tagName === "IFRAME") {
        const src = (el.getAttribute("src") || "").toLowerCase();
        if (/doubleclick|googlesyndication|adservice|cpro\.baidu|pos\.baidu|tanx|union/.test(src)) {
          el.style.setProperty("display", "none", "important");
          el.dataset.sbDenoised = "1";
          filtered++;
        }
      }
    }
    return filtered;
  }

  function extractPriceHint(el) {
    const txt = cleanText(el ? el.innerText || el.textContent : "");
    const m = txt.match(/[¥￥]?\s*\d+(?:\.\d{1,2})?\s*元?/);
    return m ? m[0] : "";
  }

  function collectItems(container, role) {
    if (!container) return [];
    const items = [];
    const seen = new Set();

    if (role === "search") {
      const inputs = container.matches("input, textarea")
        ? [container]
        : Array.from(
            container.querySelectorAll(
              "input:not([type='hidden']):not([type='checkbox']):not([type='radio']):not([type='submit']), textarea"
            )
          );
      for (const inp of inputs) {
        if (!isVisible(inp)) continue;
        const label = cleanText(inp.getAttribute("placeholder") || inp.getAttribute("aria-label") || "搜索输入框");
        items.push({
          index: items.length + 1,
          text: label.slice(0, 60),
          el: inp,
          x_ratio: xRatioOf(inp),
          sensitive: false,
          price_hint: "",
        });
      }
      return items;
    }

    if (role === "article") {
      // 文章/正文区：抓取子标题与可点击操作，保持阅读重点
      const headingLinks = Array.from(container.querySelectorAll("h2, h3, a, button")).filter(
        (n) => isVisible(n) && !n.closest(".sb-zone-badge")
      );
      for (const node of headingLinks) {
        if (items.length >= 16) break;
        const rawText = cleanText(node.innerText || node.getAttribute("aria-label") || "");
        if (!rawText || rawText.length < 2 || rawText.length > 90 || CHROME_NOISE_RE.test(rawText) || seen.has(rawText)) {
          continue;
        }
        seen.add(rawText);
        items.push({
          index: items.length + 1,
          text: rawText.slice(0, 80),
          el: node,
          cardEl: node,
          x_ratio: xRatioOf(node),
          sensitive: SENSITIVE_RE.test(rawText),
          price_hint: extractPriceHint(node),
        });
      }
      return items;
    }

    const cardSelectors =
      "[data-sb-card], .product-card, .item-card, .card, .video-card, .feed-item, .result, article, li, [role='listitem'], tr";
    let nodes = Array.from(container.querySelectorAll(cardSelectors)).filter(
      (n) => isVisible(n) && !n.closest(".sb-zone-badge") && cleanText(n.innerText).length >= 3
    );
    // 剔除嵌套父容器，只保留最内层的真实卡片，防止把整页拼成一条文本
    nodes = nodes.filter((n) => !nodes.some((other) => other !== n && n.contains(other)));

    if (nodes.length < 2 || role === "filter" || role === "action" || role === "nav" || role === "tabs") {
      nodes = Array.from(
        container.querySelectorAll(
          "a, button, [role='button'], [role='tab'], input[type='submit'], select, label"
        )
      ).filter((n) => {
        if (!isVisible(n) || n.closest(".sb-zone-badge")) return false;
        const t = cleanText(n.innerText || n.value || n.getAttribute("aria-label") || "");
        return t.length >= 1 && !CHROME_NOISE_RE.test(t);
      });
    }

    for (const node of nodes) {
      if (items.length >= 20) break;
      const rawText = cleanText(node.innerText || node.value || node.getAttribute("aria-label") || "");
      if (!rawText || rawText.length > 160 || seen.has(rawText)) continue;
      seen.add(rawText);
      const clickTarget = node.matches("a, button, [role='button'], [role='tab'], input, select")
        ? node
        : node.querySelector("a, button, [role='button']") || node;
      items.push({
        index: items.length + 1,
        text: rawText.slice(0, 96),
        el: clickTarget,
        cardEl: node,
        x_ratio: xRatioOf(node),
        sensitive: SENSITIVE_RE.test(rawText),
        price_hint: extractPriceHint(node),
      });
    }
    return items;
  }

  function inferSectionLabel(el, fallback) {
    const aria = cleanText(el.getAttribute("aria-label") || "");
    if (aria && aria.length >= 2 && aria.length <= 16) return aria;
    const h = el.querySelector("h1, h2, h3, h4, legend, .section-title, .card-title");
    if (h && isVisible(h)) {
      const ht = cleanText(h.innerText);
      if (ht && ht.length >= 2 && ht.length <= 18) return ht;
    }
    return fallback;
  }

  function extractPageDigest() {
    // 1. 干净标题：优先小说章节标题 / 可见 h1 / 清洗后的 document.title
    const h1 = Array.from(document.querySelectorAll("h1, h3.j_chapterName, .chapter-name, [class*='chapter'] h2"))
      .find((el) => isVisible(el) && cleanText(el.innerText).length >= 2);
    let headline = h1 ? cleanText(h1.innerText) : "";
    const rawTitle = cleanText(document.title || "");
    if (!headline && rawTitle) {
      headline = rawTitle.split(/\s*[-_|—·]\s*/)[0].trim() || rawTitle;
    }
    if (!headline) headline = "当前网页";

    // 2. 推断页面类型
    let pageType = "general";
    const bodyTextSample = cleanText((document.body && document.body.innerText) || "").slice(0, 2000);
    if (document.querySelector("[data-sb-card], .product-card, .checkout-bar, [data-sb-role='checkout']") ||
        (/(加入购物车|立即购买|结算下单|商品列表)/.test(bodyTextSample) && /[¥￥]\s*\d/.test(bodyTextSample))) {
      pageType = "shopping";
    } else if (document.querySelector("video") && /(播放|弹幕|合集|UP主|观看)/.test(bodyTextSample)) {
      pageType = "video";
    } else if (document.querySelector(".read-content, .content-wrap, #chapter-content, article") ||
        document.querySelectorAll("main p, article p, .article p, .content p, .read-content p").length >= 3) {
      pageType = "article";
    } else if (document.querySelectorAll("form input:not([type='hidden'])").length >= 3) {
      pageType = "form";
    } else if (/(搜索结果|为您找到相关结果|共找到)/.test(bodyTextSample)) {
      pageType = "search_results";
    }

    // 3. 提炼正文核心片段（优先 AI 对话最新回答或小说正文区，剔除广告/导航/页脚杂音）
    const rootCandidate =
      document.querySelector(".read-content, .content-wrap, #chapter-content, [data-type='chapter-content'], main .content") ||
      document.querySelector("article, [role='main'], main, #article, .article-content, .post-content, #content") ||
      document.body;
    const NOVEL_UI_NOISE_RE = /^(?:手机扫码|加入书架|投票推荐|本章未完|点击下一页|上一章|下一章|章节目录|温馨提示|作者有话说|推荐票|月票|打赏|举报)/;
    const paragraphs = [];
    const seenPara = new Set();
    let totalChars = 0;

    if (rootCandidate) {
      const blocks = rootCandidate.querySelectorAll("h1, h2, h3, p, blockquote, [data-sb-card], .summary, .abstract, .lead, li");
      for (const el of blocks) {
        if (totalChars >= 2400 || paragraphs.length >= 24) break;
        if (!isVisible(el)) continue;
        if (el.closest("nav, footer, header, [data-ad], [data-promo], .sb-zone-badge")) continue;
        const txt = cleanText(el.innerText || "");
        if (txt.length < 6 || txt.length > 420) continue;
        if (CHROME_NOISE_RE.test(txt) || NOVEL_UI_NOISE_RE.test(txt)) continue;
        if (seenPara.has(txt)) continue;
        seenPara.add(txt);
        paragraphs.push(txt);
        totalChars += txt.length;
      }
    }

    return {
      page_type: pageType,
      headline: headline.slice(0, 80),
      key_paragraphs: paragraphs,
    };
  }

  function sleepMs(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  async function sweepPageIfOverflowed(enableSweep) {
    if (enableSweep === false) return { swept: false, steps: 0 };
    const docEl = document.documentElement;
    const vw = Math.max(window.innerWidth || 1024, 200);
    const vh = Math.max(window.innerHeight || 720, 200);
    const sw = Math.max(docEl ? docEl.scrollWidth : vw, document.body ? document.body.scrollWidth : vw);
    const sh = Math.max(docEl ? docEl.scrollHeight : vh, document.body ? document.body.scrollHeight : vh);

    const hasH = sw > vw * 1.05;
    const hasV = sh > vh * 1.2;
    if (!hasH && !hasV) return { swept: false, steps: 0 };

    const origX = window.scrollX || 0;
    const origY = window.scrollY || 0;
    let steps = 0;

    try {
      // 横向溢出（页面放大时常见）：轻滑到右侧再回左，触发懒加载与右侧区块渲染
      if (hasH) {
        const maxX = Math.max(0, sw - vw);
        const xSteps = Math.min(2, Math.max(1, Math.ceil(maxX / (vw * 0.85))));
        for (let i = 1; i <= xSteps; i++) {
          window.scrollTo({ left: Math.min(maxX, Math.round((maxX * i) / xSteps)), top: origY, behavior: "instant" });
          steps++;
          await sleepMs(110);
        }
        window.scrollTo({ left: 0, top: origY, behavior: "instant" });
      }
      // 纵向溢出：分段轻滑向下（最多 3 段）唤醒懒加载内容
      if (hasV) {
        const maxY = Math.max(0, sh - vh);
        const ySteps = Math.min(3, Math.max(1, Math.ceil(maxY / (vh * 0.9))));
        for (let j = 1; j <= ySteps; j++) {
          window.scrollTo({ left: 0, top: Math.min(maxY, Math.round((maxY * j) / ySteps)), behavior: "instant" });
          steps++;
          await sleepMs(120);
        }
      }
    } finally {
      window.scrollTo({ left: origX, top: origY, behavior: "instant" });
    }
    return { swept: steps > 0, steps, has_horizontal: hasH, has_vertical: hasV };
  }

  function detectTraps() {
    const alerts = [];
    const seen = new Set();
    const TRAP_CHECKBOX_RE = /(自动续费|连续包月|连续包季|连续包年|免密支付|到期自动扣款|默认开通|同时开通会员|赠送保险|同意投保)/;
    const TRAP_BTN_RE = /(高速下载器|安全下载器|极速安装器|您的电脑已中毒|立即清理病毒|一键领取百万)/;

    // 1. 检测默认勾选的自动续费 / 搭售勾选框
    const checkboxes = document.querySelectorAll("input[type='checkbox']");
    for (const cb of checkboxes) {
      if (!cb.checked || !isVisible(cb)) continue;
      const host = cb.closest("label, div, p, li, span") || cb.parentElement;
      const txt = cleanText(host ? host.innerText : cb.getAttribute("aria-label") || "");
      if (txt && TRAP_CHECKBOX_RE.test(txt)) {
        const msg = `页面上有一个默认勾上的选项：${txt.slice(0, 48)}`;
        if (!seen.has(msg)) {
          seen.add(msg);
          alerts.push(msg);
        }
      }
    }

    // 2. 检测常见诱导下载/虚假中病毒提示按钮
    const btns = document.querySelectorAll("a, button, [role='button']");
    for (const b of btns) {
      if (!isVisible(b)) continue;
      const txt = cleanText(b.innerText || b.getAttribute("aria-label") || "");
      if (txt && txt.length <= 40 && TRAP_BTN_RE.test(txt)) {
        const msg = `页面里发现疑似诱导按钮“${txt}”，请谨慎点击`;
        if (!seen.has(msg)) {
          seen.add(msg);
          alerts.push(msg);
        }
      }
    }
    return alerts.slice(0, 4);
  }

  async function scanPage(params) {
    clearBadges();
    zoneRegistry = new Map();

    const sweepInfo = await sweepPageIfOverflowed(params.sweep_scroll);
    const filteredCount = denoisePage();
    const domain = location.hostname || "local_demo";
    const familiarRoutes = params.familiar_routes || {};
    const savedRoute = familiarRoutes[domain];
    let usedFamiliarRoute = false;

    const zonesOut = [];
    const registeredRoots = [];

    const overlapsRegistered = (el) => {
      for (const existing of registeredRoots) {
        if (existing === el || existing.contains(el) || el.contains(existing)) {
          return true;
        }
      }
      return false;
    };

    const registerZone = (zoneId, label, role, rootEl, allowNested = false) => {
      if (!rootEl || !isVisible(rootEl)) return false;
      if (!allowNested && overlapsRegistered(rootEl)) return false;
      const items = collectItems(rootEl, role);
      if (items.length === 0 && role !== "search" && role !== "article") return false;
      rootEl.setAttribute("data-sb-zone", String(zoneId));
      const xr = xRatioOf(rootEl);
      const entry = {
        zone_id: zoneId,
        label,
        role,
        selector: cssSelectorFor(rootEl),
        x_ratio: xr,
        item_count: items.length,
        rootEl,
        items,
      };
      zoneRegistry.set(zoneId, entry);
      registeredRoots.push(rootEl);
      zonesOut.push({
        zone_id: zoneId,
        label,
        role,
        selector: entry.selector,
        x_ratio: xr,
        item_count: items.length,
        items_preview: items.slice(0, 6).map((it) => ({
          index: it.index,
          text: it.text,
          price_hint: it.price_hint,
          sensitive: it.sensitive,
        })),
      });
      if (params.show_badges !== false) {
        paintBadge(rootEl, `${zoneId} 号 · ${label}`);
      }
      return true;
    };

    // 1. 优先尝试套用本地“熟路”模板
    if (savedRoute && Array.isArray(savedRoute.zones) && savedRoute.zones.length >= 2) {
      let matched = 0;
      for (const rz of savedRoute.zones) {
        try {
          const el = document.querySelector(rz.selector);
          if (el && registerZone(rz.zone_id, rz.label, rz.role, el, true)) {
            matched++;
          }
        } catch {}
      }
      if (matched >= 2) {
        usedFamiliarRoute = true;
      } else {
        clearBadges();
        zoneRegistry.clear();
        zonesOut.length = 0;
        registeredRoots.length = 0;
      }
    }

    // 2. 动态自适应发现页面全部有意义分区（随网页复杂度自然呈现 1 ~ 12 个区）
    if (!usedFamiliarRoute) {
      let nextId = 1;
      const addDynamicZone = (label, role, el, allowNested = false) => {
        if (zonesOut.length >= 12) return false;
        if (registerZone(nextId, label, role, el, allowNested)) {
          nextId++;
          return true;
        }
        return false;
      };

      // 2.1 若存在显式声伴标注区（如 demo_shop.html），按自然顺序精准注册
      const explicitSearch = document.querySelector("[data-sb-role='search']");
      const explicitList = document.querySelector("[data-sb-role='list']");
      const explicitFilter = document.querySelector("[data-sb-role='filter']");
      const explicitCheckout = document.querySelector("[data-sb-role='checkout']");

      if (explicitSearch) addDynamicZone("搜索框", "search", explicitSearch);
      if (explicitList) addDynamicZone(document.querySelector("[data-sb-card], .product-card") ? "商品列表" : "主内容区", "list", explicitList);
      if (explicitFilter) addDynamicZone("筛选与导航区", "filter", explicitFilter);
      if (explicitCheckout) addDynamicZone("结算操作区", "action", explicitCheckout);

      // 2.2 自动探测通用网页搜索框
      if (!explicitSearch) {
        const searchEl =
          document.querySelector("form[role='search'], input[type='search']") ||
          Array.from(document.querySelectorAll("input[type='text'], input:not([type])")).find(
            (i) =>
              isVisible(i) &&
              /(搜|查|search|query|关键词|找)/i.test(`${i.placeholder} ${i.name} ${i.id} ${i.getAttribute("aria-label") || ""}`)
          );
        if (searchEl) {
          const host = searchEl.closest("form, [role='search']") || searchEl;
          addDynamicZone("搜索框", "search", host);
        }
      }

      // 2.3 自动探测真实多板块结构（按语义区块依次发现，绝不写死 3 个！）
      const semanticCandidates = [];

      // a) 独立文章正文或主要内容容器
      if (!explicitList) {
        const mainContainer = document.querySelector("main, [role='main'], #content, .results, .product-list, #product-list");
        if (mainContainer && isVisible(mainContainer)) {
          // 如果 main 下面有多个明显的独立 section（>=2 个且各自有标题/条目），按真实板块拆开
          const childSections = Array.from(mainContainer.children).filter(
            (ch) =>
              isVisible(ch) &&
              ch.matches("section, article, form, nav, aside, div[id], div[class]") &&
              cleanText(ch.innerText).length >= 20 &&
              ch.querySelectorAll("a, button, input, li, article, p, [data-sb-card]").length >= 2
          );
          if (childSections.length >= 2 && childSections.length <= 8) {
            for (const sec of childSections) {
              const isArt = sec.tagName === "ARTICLE" || sec.querySelectorAll("p").length >= 3;
              const isForm = sec.tagName === "FORM" || sec.querySelectorAll("input, select, textarea").length >= 2;
              const isCheckout = /(checkout|cart|pay|order|结算|购物车)/i.test(`${sec.id} ${sec.className}`);
              const secRole = isCheckout ? "action" : isForm ? "filter" : isArt ? "article" : "list";
              const secFallback = isCheckout ? "结算操作区" : isForm ? "表单区" : isArt ? "正文内容" : "内容板块";
              semanticCandidates.push({
                el: sec,
                role: secRole,
                label: inferSectionLabel(sec, secFallback),
              });
            }
          } else {
            const hasCards = Boolean(mainContainer.querySelector("[data-sb-card], .product-card, .item-card"));
            const isArticle = Boolean(mainContainer.querySelector("article") || mainContainer.querySelectorAll("p").length >= 4);
            const role = hasCards ? "list" : isArticle ? "article" : "list";
            const fallback = hasCards ? "商品列表" : isArticle ? "正文内容" : "主内容区";
            semanticCandidates.push({
              el: mainContainer,
              role,
              label: inferSectionLabel(mainContainer, fallback),
            });
          }
        }
      }

      // b) 筛选栏、标签页、独立导航、侧边推荐、评论区、结算区、表单区
      const extraSelectors = [
        { sel: "[role='tablist'], .tabs, .tab-bar, .category-nav", role: "tabs", fallback: "分类标签" },
        { sel: ".filter-bar, .filters, #filters, [data-role='filter']", role: "filter", fallback: "筛选条件" },
        { sel: ".checkout-bar, #checkout-area, .cart-summary, .order-summary", role: "action", fallback: "结算操作区" },
        { sel: "#comments, .comments, .comment-list, [data-role='comments']", role: "list", fallback: "评论讨论区" },
        { sel: "aside, [role='complementary']", role: "list", fallback: "侧边推荐" },
        { sel: "nav, [role='navigation']", role: "nav", fallback: "导航菜单" },
        { sel: "section", role: "list", fallback: "功能板块" },
      ];

      for (const spec of extraSelectors) {
        const els = document.querySelectorAll(spec.sel);
        for (const el of els) {
          if (!isVisible(el)) continue;
          if (el.closest("footer")) continue;
          if (cleanText(el.innerText).length < 4) continue;
          semanticCandidates.push({
            el,
            role: spec.role,
            label: inferSectionLabel(el, spec.fallback),
          });
        }
      }

      for (const cand of semanticCandidates) {
        addDynamicZone(cand.label, cand.role, cand.el);
      }

      // 兜底：若页面极简没有任何语义容器，把 document.body 归为 1 个主内容区
      if (zonesOut.length === 0) {
        addDynamicZone("页面主内容", "list", document.body, true);
      }
    }

    const digest = extractPageDigest();
    const riskAlerts = detectTraps();

    return {
      ok: true,
      title: document.title || digest.headline || "当前网页",
      headline: digest.headline,
      page_type: digest.page_type,
      key_paragraphs: digest.key_paragraphs,
      risk_alerts: riskAlerts,
      url: location.href,
      domain,
      filtered_count: filteredCount,
      used_familiar_route: usedFamiliarRoute,
      swept_scroll: sweepInfo,
      zones: zonesOut,
    };
  }

  function readZone(params) {
    const z = zoneRegistry.get(Number(params.zone_id));
    if (!z) return { ok: false, error: `没找到 ${params.zone_id} 号区域，让我先帮您扫一遍当前网页吧。` };

    let list = z.items;
    if (params.item_index != null) {
      const idx = Number(params.item_index);
      list = z.items.filter((i) => i.index === idx);
    }
    return {
      ok: true,
      zone_id: z.zone_id,
      zone_label: z.label,
      x_ratio: z.x_ratio,
      items: list.map((it) => ({
        index: it.index,
        text: it.text,
        x_ratio: it.x_ratio,
        sensitive: it.sensitive,
        price_hint: it.price_hint,
      })),
    };
  }

  function inspectTarget(params) {
    const z = zoneRegistry.get(Number(params.zone_id));
    if (!z) return { ok: false, error: `没找到 ${params.zone_id} 号区域` };
    const idx = Number(params.item_index || 1);
    const it = z.items.find((i) => i.index === idx) || z.items[0];
    if (!it) return { ok: false, error: `${params.zone_id} 号区域里暂时没有可点的选项` };
    return {
      ok: true,
      url: location.href,
      text: it.text,
      price_hint: it.price_hint || extractPriceHint(z.rootEl),
      x_ratio: it.x_ratio,
      sensitive: it.sensitive || z.role === "action",
    };
  }

  function actZone(params) {
    const z = zoneRegistry.get(Number(params.zone_id));
    if (!z) return { ok: false, error: `没找到 ${params.zone_id} 号区域，请先让我扫一遍页面。` };
    const idx = Number(params.item_index || 1);
    const it = z.items.find((i) => i.index === idx) || z.items[0];
    if (!it || !it.el) return { ok: false, error: `${params.zone_id} 号第 ${idx} 项已经不在页面上了。` };

    const beforeUrl = location.href;
    const beforeTitle = document.title;

    if (params.action === "fill") {
      const inputEl = it.el.matches("input, textarea")
        ? it.el
        : z.rootEl.querySelector("input:not([type='hidden']), textarea");
      if (!inputEl) return { ok: false, error: `${params.zone_id} 号区域里没找到可以输入的框。` };

      inputEl.focus();
      inputEl.value = String(params.text || "");
      inputEl.dispatchEvent(new Event("input", { bubbles: true }));
      inputEl.dispatchEvent(new Event("change", { bubbles: true }));

      const form = inputEl.closest("form");
      const searchBtn =
        (form && form.querySelector("button[type='submit'], button, input[type='submit']")) ||
        z.rootEl.querySelector("button");
      if (searchBtn) {
        searchBtn.click();
      } else if (form) {
        form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
      }
      const verifiedVal = inputEl.value;
      return {
        ok: true,
        verified_change: `已经在${z.label}里填好“${verifiedVal}”并帮您搜索了`,
      };
    }

    it.el.scrollIntoView({ behavior: "instant", block: "center" });
    it.el.focus && it.el.focus();
    it.el.click();

    const statusBox = document.querySelector("[data-sb-status], #order-status, #sb-live-status");
    const statusText = statusBox ? cleanText(statusBox.innerText) : "";
    const urlChanged = location.href !== beforeUrl || document.title !== beforeTitle;
    let verified = `已经帮您点了“${it.text}”`;
    if (statusText) {
      verified += `，页面提示：${statusText}`;
    } else if (urlChanged) {
      verified += `，已经打开了“${cleanText(document.title)}”`;
    }
    return { ok: true, verified_change: verified };
  }

  function clickByText(params) {
    const q = cleanText(params.text_query || "").toLowerCase();
    if (!q) return { ok: false, error: "没指定要点哪个文字链接或按钮。" };

    const candidates = Array.from(
      document.querySelectorAll(
        "a[href], button, [role='button'], [role='link'], [role='tab'], input[type='submit'], summary, h2 a, h3 a"
      )
    ).filter((n) => isVisible(n) && !n.closest(".sb-zone-badge"));

    let bestEl = null;
    let bestScore = 0;
    let bestText = "";

    for (const el of candidates) {
      const t = cleanText(el.innerText || el.value || el.getAttribute("aria-label") || el.title || "");
      if (!t || t.length > 90) continue;
      const tl = t.toLowerCase();
      let sc = 0;
      if (tl === q) sc = 1.0;
      else if (tl.includes(q)) sc = 0.86 + 0.1 * (q.length / Math.max(tl.length, 1));
      else if (q.includes(tl) && tl.length >= 2) sc = 0.72;
      if (sc > bestScore) {
        bestScore = sc;
        bestEl = el;
        bestText = t;
      }
    }

    if (!bestEl) {
      return { ok: false, error: `在当前网页的可点击链接和按钮里没找到“${params.text_query}”。` };
    }

    if (params.preview_only) {
      return {
        ok: true,
        text: bestText,
        x_ratio: xRatioOf(bestEl),
        sensitive: SENSITIVE_RE.test(bestText),
        href: bestEl.getAttribute("href") || "",
      };
    }

    const beforeUrl = location.href;
    const beforeTitle = document.title;
    const anchor = bestEl.closest ? bestEl.closest("a[href]") : null;
    if (anchor && anchor.getAttribute("target") === "_blank") {
      anchor.removeAttribute("target");
    }
    bestEl.scrollIntoView({ behavior: "instant", block: "center" });
    bestEl.focus && bestEl.focus();
    bestEl.click();
    return {
      ok: true,
      clicked_text: bestText,
      x_ratio: xRatioOf(bestEl),
      before_url: beforeUrl,
      before_title: beforeTitle,
    };
  }

  async function fillInputByHint(params) {
    const val = String(params.text || "");
    const hint = cleanText(params.input_hint || "").toLowerCase();
    const submit = params.submit !== false;
    if (!val) return { ok: false, error: "输入内容不能为空。" };

    // 支持传统 input / textarea 与 Gemini / ChatGPT / DeepSeek 富文本 contenteditable 编辑区
    const inputs = Array.from(
      document.querySelectorAll(
        "textarea, input:not([type='hidden']):not([type='checkbox']):not([type='radio']):not([type='submit']):not([type='button']), [contenteditable='true'], [role='textbox']"
      )
    ).filter((el) => isVisible(el));

    if (!inputs.length) {
      return { ok: false, error: "当前网页上没找到可以打字的输入框。" };
    }

    let target = null;
    if (hint) {
      for (const el of inputs) {
        const meta = cleanText(
          `${el.placeholder || ""} ${el.getAttribute("aria-label") || ""} ${el.getAttribute("data-placeholder") || ""} ${el.innerText || ""}`
        ).toLowerCase();
        if (meta.includes(hint)) {
          target = el;
          break;
        }
      }
    }
    if (!target) {
      // 默认挑最宽最像主对话框/搜索框的可见输入区
      target = inputs.sort((a, b) => b.getBoundingClientRect().width - a.getBoundingClientRect().width)[0];
    }

    target.scrollIntoView({ behavior: "instant", block: "center" });
    target.focus();

    if (target.matches("input, textarea")) {
      const proto = target.tagName === "TEXTAREA" ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
      if (setter) setter.call(target, val);
      else target.value = val;
      target.dispatchEvent(new Event("input", { bubbles: true }));
      target.dispatchEvent(new Event("change", { bubbles: true }));
    } else {
      // contenteditable 富文本输入（兼容 Angular/React/Gemini RichTextEditor）
      target.textContent = "";
      try {
        document.execCommand("selectAll", false, null);
        document.execCommand("insertText", false, val);
      } catch {}
      if (!target.textContent || !target.textContent.includes(val)) {
        target.textContent = val;
      }
      target.dispatchEvent(new InputEvent("input", { bubbles: true, data: val, inputType: "insertText" }));
      target.dispatchEvent(new Event("change", { bubbles: true }));
    }

    let submitted = false;
    if (submit) {
      await sleepMs(160);
      const form = target.closest("form");
      const sendBtn =
        (form && form.querySelector("button[type='submit'], button.send-button, input[type='submit']")) ||
        Array.from(document.querySelectorAll("button, [role='button']")).find((b) => {
          if (!isVisible(b) || b.disabled || b.getAttribute("aria-disabled") === "true") return false;
          const t = cleanText(b.getAttribute("aria-label") || b.innerText || b.title || b.className || "");
          return /(发送|提交|搜索|ask|send|submit|search|提问|send-button)/i.test(t) && !/停止|stop|cancel|关闭|close/i.test(t);
        });
      if (sendBtn) {
        sendBtn.click();
        submitted = true;
      } else {
        target.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true }));
        target.dispatchEvent(new KeyboardEvent("keypress", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true }));
        target.dispatchEvent(new KeyboardEvent("keyup", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true }));
        if (form) form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
        submitted = true;
      }
    }

    return {
      ok: true,
      entered_text: val.slice(0, 60),
      submitted,
      x_ratio: xRatioOf(target),
    };
  }

  function readAiReply() {
    const selectors = [
      "model-response message-content",
      "model-response .model-response-text",
      "model-response",
      "[data-message-author-role='assistant']",
      "[data-message-author-role='model']",
      ".markdown-body",
      ".ds-markdown",
      "main article",
    ];
    let nodes = [];
    for (const sel of selectors) {
      const found = Array.from(document.querySelectorAll(sel)).filter((n) => isVisible(n) && cleanText(n.innerText).length >= 2);
      if (found.length) {
        nodes = found;
        break;
      }
    }
    const stopBtn = Array.from(document.querySelectorAll("button, [role='button']")).find((b) => {
      if (!isVisible(b)) return false;
      const t = cleanText(b.getAttribute("aria-label") || b.innerText || b.title || "");
      return /(stop\s*generating|stop\s*response|停止回答|停止生成|终止生成)/i.test(t);
    });
    const isStreaming = Boolean(stopBtn || document.querySelector("[aria-busy='true'], .streaming, .loading-indicator"));
    if (!nodes.length) {
      return { ok: true, is_streaming: isStreaming, text: "", paragraphs: [] };
    }
    const last = nodes[nodes.length - 1];
    const paras = Array.from(last.querySelectorAll("p, li, h2, h3, blockquote"))
      .filter((el) => isVisible(el) && !el.closest("button, [role='button']"))
      .map((el) => cleanText(el.innerText))
      .filter((t) => t.length >= 2);
    const fullText = cleanText(paras.length ? paras.join(" ") : last.innerText);
    return {
      ok: true,
      is_streaming: isStreaming,
      reply_count: nodes.length,
      text: fullText.slice(0, 2600),
      paragraphs: paras.slice(0, 24),
    };
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    (async () => {
      try {
        let res;
        if (msg.cmd === "scan_page") res = await scanPage(msg.params || {});
        else if (msg.cmd === "read_zone") res = readZone(msg.params || {});
        else if (msg.cmd === "inspect_target") res = inspectTarget(msg.params || {});
        else if (msg.cmd === "act_zone") res = actZone(msg.params || {});
        else if (msg.cmd === "click_text") res = clickByText(msg.params || {});
        else if (msg.cmd === "fill_input") res = await fillInputByHint(msg.params || {});
        else if (msg.cmd === "read_ai_reply") res = readAiReply();
        else if (msg.cmd === "navigate_url") {
          const rawUrl = String((msg.params || {}).url || "").trim();
          if (rawUrl) {
            setTimeout(() => { location.href = /^https?:\/\//i.test(rawUrl) ? rawUrl : `https://${rawUrl}`; }, 40);
            res = { ok: true, navigating: true };
          } else {
            res = { ok: false, error: "缺少跳转网址" };
          }
        }
        else res = { ok: false, error: `未知指令: ${msg.cmd}` };
        sendResponse(res);
      } catch (err) {
        sendResponse({ ok: false, error: `网页操作出错：${err.message}` });
      }
    })();
    return true;
  });
})();
