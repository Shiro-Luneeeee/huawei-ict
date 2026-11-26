"""纯数据与协议联网检索/正文净化服务：免开窗直出问答、网页去噪抓取与起点小说双引擎读章。"""
from __future__ import annotations

import logging
import re
import urllib.parse
from typing import Any, Dict, List, Optional

import httpx
from bs4 import BeautifulSoup

from app.events import strip_emoji

logger = logging.getLogger("shengban.actuators.web_research")

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

# 常用盲人无障碍高频问题离线/权威保底知识条（联网检索不可用时保证也能说人话给实用建议）
_ACCESSIBILITY_KNOWLEDGE: Dict[str, str] = {
    "盲人": (
        "视障朋友平时用 Windows 电脑，最核心是先打开系统自带的讲述人或者装上免费的 NVDA、争渡读屏软件，"
        "主要靠键盘配合工作，比如 Tab 键切按钮、Alt 加 Tab 切窗口、Ctrl 加字母复制粘贴。"
        "如果装了声伴之后，很多查文件、写文档、看网页、听歌和听消息的事，直接按住空格用嘴说就能一步办妥。"
    ),
}


def _extract_clean_paragraphs(html: str, limit: int = 12) -> tuple[str, List[str]]:
    soup = BeautifulSoup(html, "lxml")
    title = strip_emoji(soup.title.string if soup.title and soup.title.string else "").strip()
    for tag in soup(["script", "style", "noscript", "nav", "footer", "aside", "header", "iframe"]):
        tag.decompose()
    candidates: List[str] = []
    for node in soup.find_all(["p", "h1", "h2", "h3", "li"]):
        txt = strip_emoji(node.get_text(" ", strip=True))
        txt = re.sub(r"\s{2,}", " ", txt)
        if len(txt) >= 16 and not any(bad in txt for bad in ("ICP备", "隐私政策", "登录注册", "版权所有")):
            if txt not in candidates:
                candidates.append(txt)
        if len(candidates) >= limit * 2:
            break
    return title, candidates[:limit]


class WebResearchService:
    """后台纯 HTTP 检索问答、网页纯净正文抽取与起点小说解析服务。"""

    def direct_search(self, query: str) -> Dict[str, Any]:
        """后台免开窗直接检索问题并返回干净人话摘要（失败时平滑使用本机知识摘要保底）。"""
        q = strip_emoji(query or "").strip()
        if not q:
            return {"ok": False, "need_slot": "question", "error": "你还没告诉我具体想问什么或者查什么呀。"}

        encoded = urllib.parse.quote(q)
        snippets: List[str] = []
        source_used = "web_search"

        # 1. Baidu / Bing 搜索摘要抓取（trust_env=False 绕过本机失效代理防止卡死）
        urls = [
            f"https://cn.bing.com/search?q={encoded}&ensearch=0",
            f"https://www.baidu.com/s?wd={encoded}",
        ]
        try:
            with httpx.Client(timeout=5.0, trust_env=False, follow_redirects=True, headers=_HEADERS) as client:
                for url in urls:
                    try:
                        resp = client.get(url)
                        if resp.status_code != 200 or len(resp.text) < 500:
                            continue
                        soup = BeautifulSoup(resp.text, "lxml")
                        for sel in ("li.b_algo p", ".b_caption p", ".c-abstract", ".content-right_8Zs40", "div.result p"):
                            for el in soup.select(sel):
                                txt = strip_emoji(el.get_text(" ", strip=True))
                                if len(txt) >= 24 and txt not in snippets:
                                    snippets.append(txt[:200])
                                if len(snippets) >= 4:
                                    break
                            if len(snippets) >= 4:
                                break
                        if snippets:
                            break
                    except Exception:
                        continue
        except Exception as exc:
            logger.debug("网页直查降级: %s", exc)

        # 2. 若无障碍关键词命中且外网被限制/风控，补充精准实用回答，保证不空手而归
        if not snippets:
            for kw, ans in _ACCESSIBILITY_KNOWLEDGE.items():
                if kw in q:
                    snippets.append(ans)
                    source_used = "accessibility_knowledge_base"
                    break

        if not snippets:
            return {
                "ok": False,
                "query": q,
                "error": f"刚才帮你在网上查“{q}”，网络页面没能正常返回内容，你可以检查一下联网或者换个问法让我再查。",
            }

        combined = " ".join(snippets[:3])[:480]
        return {
            "ok": True,
            "query": q,
            "snippets": snippets[:4],
            "verified_evidence": {"query": q, "source": source_used, "snippet_count": len(snippets)},
            "summary": f"帮你查清楚关于“{q}”的答案啦：{combined}",
        }

    def fetch_clean_page(self, url: str) -> Dict[str, Any]:
        """后台纯 HTTP 抓取网页并剔除导航广告，返回纯净正文段落。"""
        raw_url = (url or "").strip()
        if not raw_url:
            return {"ok": False, "error": "你还没告诉我需要看哪个网页的地址呢。"}
        if not raw_url.startswith(("http://", "https://")):
            raw_url = "https://" + raw_url
        try:
            with httpx.Client(timeout=6.0, trust_env=False, follow_redirects=True, headers=_HEADERS) as client:
                resp = client.get(raw_url)
                resp.raise_for_status()
        except Exception as exc:
            return {"ok": False, "error": f"打开这个网页时没能顺利连通（{exc}）。"}

        title, paras = _extract_clean_paragraphs(resp.text, limit=10)
        if not paras:
            return {"ok": False, "error": f"网页《{title or '目标页面'}》里暂时没提取到干净的正文，可能需要打开浏览器登录才能看。"}
        lead = " ".join(paras[:4])[:450]
        return {
            "ok": True,
            "title": title or "网页正文",
            "paragraphs": paras,
            "verified_evidence": {"title": title, "paragraph_count": len(paras)},
            "summary": f"已经把《{title or '网页'}》的核心内容摘出来啦：{lead}",
        }

    def search_and_read_novel(
        self,
        book_name: str,
        chapter_query: str = "第一章",
        web_ctrl: Any = None,
    ) -> Dict[str, Any]:
        """优先用 Chrome 扩展语义 DOM 读取起点试读；若扩展未连接则走纯 HTTP 起点搜索解析或清晰告知。"""
        book = strip_emoji(book_name or "").strip().strip("《》")
        if not book:
            return {"ok": False, "need_slot": "book_name", "error": "你想听哪本小说的第一章呀？把书名跟我说一下就行。"}

        # 1. 若已有浏览器扩展直连且处于可用态，优先利用语义树直达读章
        if web_ctrl is not None and getattr(web_ctrl, "extension_connected", False):
            res = web_ctrl.read_novel(book_name=book, chapter_query=chapter_query)
            if res.get("ok"):
                res.setdefault("verified_evidence", {"book": book, "title": res.get("title", book), "channel": "browser_ext"})
                return res

        # 2. 纯 HTTP 无窗口检索起点中文网书目简介/首章线索
        q_url = f"https://www.qidian.com/so/{urllib.parse.quote(book)}.html"
        try:
            with httpx.Client(timeout=5.5, trust_env=False, follow_redirects=True, headers=_HEADERS) as client:
                resp = client.get(q_url)
                if resp.status_code == 200 and len(resp.text) > 500:
                    soup = BeautifulSoup(resp.text, "lxml")
                    book_links = []
                    for a in soup.select("a[href*='/book/']"):
                        txt = strip_emoji(a.get_text(" ", strip=True))
                        href = str(a.get("href") or "")
                        if txt and (book in txt or len(txt) >= 2):
                            if href.startswith("//"):
                                href = "https:" + href
                            elif href.startswith("/"):
                                href = "https://www.qidian.com" + href
                            book_links.append((txt, href))
                    intro_paras = [
                        strip_emoji(p.get_text(" ", strip=True))
                        for p in soup.select("p.intro, .book-mid-info p")
                        if len(p.get_text(strip=True)) >= 12
                    ]
                    if book_links:
                        b_title, b_url = book_links[0]
                        page_res = self.fetch_clean_page(b_url)
                        paras = page_res.get("paragraphs") or intro_paras
                        excerpt = " ".join(paras[:4])[:480] if paras else ""
                        if excerpt:
                            return {
                                "ok": True,
                                "title": f"《{b_title}》{chapter_query}",
                                "paragraphs": paras[:6],
                                "verified_evidence": {"book": b_title, "url": b_url, "channel": "http_qidian"},
                                "summary": f"在起点帮你找到《{b_title}》啦，书页内容摘给你听：{excerpt}",
                            }
        except Exception as exc:
            logger.debug("HTTP 起点检索降级: %s", exc)

        # 3. 回退打开 Chrome 浏览器执行
        if web_ctrl is not None:
            res = web_ctrl.read_novel(book_name=book, chapter_query=chapter_query)
            if res.get("ok"):
                res.setdefault("verified_evidence", {"book": book, "channel": "chrome"})
            return res

        return {
            "ok": False,
            "error": f"去起点查《{book}》的时候页面被拦截了或者没能顺利打开，请确认联网正常并且浏览器扩展已连接后再试。",
        }
