"""Web scraping as an MCP server (built into maxx): fetch pages and pull out
structured data. maxx scripts call web__fetch_page(...), web__extract(...), etc.

Polite by default: identifies itself, honours robots.txt, 20 s timeout, 5 MB cap.
  python -m code_mode_mcp.web          # stdio MCP server (maxx starts it for you)
"""
from __future__ import annotations

from typing import Any

import json
import os
import re
import urllib.robotparser
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

UA = os.environ.get("MAXX_WEB_USER_AGENT", "maxx-web/0.3 (+https://github.com/ironsidemugisha/Efficiency-Maxxing)")
MAX_BYTES = 5 * 2**20
READ = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
_robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}

mcp = FastMCP("web", log_level="WARNING")


def _check_url(url: str):
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.netloc:
        raise ValueError(f"only http(s) URLs are supported, got {url!r}")


async def _allowed(client: httpx.AsyncClient, url: str) -> bool:
    if os.environ.get("MAXX_WEB_IGNORE_ROBOTS") == "1":
        return True
    p = urlparse(url)
    base = f"{p.scheme}://{p.netloc}"
    if base not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        try:
            r = await client.get(base + "/robots.txt", timeout=10)
            rp.parse(r.text.splitlines() if r.status_code == 200 else [])
            _robots[base] = rp
        except httpx.HTTPError:
            _robots[base] = None   # unreachable robots.txt: allow
    rp = _robots[base]
    return True if rp is None else rp.can_fetch(UA, url)


class Page:
    def __init__(self, url, status_code, headers, content, encoding):
        self.url, self.status_code, self.headers, self.content = url, status_code, headers, content
        self.text = content.decode(encoding, errors="replace")

    def json(self):
        return json.loads(self.text)


async def _get(url: str) -> Page:
    _check_url(url)
    async with httpx.AsyncClient(headers={"User-Agent": UA, "Accept-Language": "en"}, follow_redirects=True,
                                 timeout=20) as client:
        if not await _allowed(client, url):
            raise PermissionError(f"robots.txt disallows fetching {url}")
        async with client.stream("GET", url) as r:
            chunks, size = [], 0
            async for c in r.aiter_bytes():
                size += len(c)
                if size > MAX_BYTES:
                    raise ValueError(f"page larger than {MAX_BYTES // 2**20} MB")
                chunks.append(c)
            if r.status_code >= 400:
                raise RuntimeError(f"HTTP {r.status_code} for {url}")
            return Page(str(r.url), r.status_code, dict(r.headers), b"".join(chunks), r.encoding or "utf-8")


def _soup(r: Page) -> BeautifulSoup:
    return BeautifulSoup(r.text, "html.parser")


def _text(soup: BeautifulSoup) -> str:
    for t in soup(["script", "style", "noscript", "svg", "template"]):
        t.decompose()
    main = soup.find("main") or soup.find("article") or soup.body or soup
    lines = [" ".join(l.split()) for l in main.get_text("\n").splitlines()]
    return "\n".join(l for l in lines if l)


@mcp.tool(annotations=READ)
async def fetch_page(url: str, max_chars: int = 8000, links: bool = False) -> dict[str, Any]:
    """Fetch a web page and return its readable text. Returns {url, status, title, text, links?}.
    text is the main content with scripts/styles removed, cut to max_chars.
    links=True adds up to 200 [{text, href}] absolute links."""
    r = await _get(url)
    soup = _soup(r)
    title = soup.title.get_text(strip=True) if soup.title else ""
    out = {"url": str(r.url), "status": r.status_code, "title": title}
    if links:
        out["links"] = [{"text": " ".join(a.get_text().split())[:120], "href": urljoin(str(r.url), a["href"])}
                        for a in soup.find_all("a", href=True)][:200]
    text = _text(soup)
    out["text"] = text[:max_chars] + ("..." if len(text) > max_chars else "")
    return out


@mcp.tool(annotations=READ)
async def fetch_json(url: str) -> dict[str, Any]:
    """GET a JSON API endpoint and return the parsed JSON as {url, status, data}."""
    r = await _get(url)
    try:
        return {"url": str(r.url), "status": r.status_code, "data": r.json()}
    except ValueError:
        raise ValueError(f"{url} did not return JSON (content-type {r.headers.get('content-type')})") from None


@mcp.tool(annotations=READ)
async def extract(url: str, fields: dict[str, str], item_selector: str = "", limit: int = 100) -> list[dict[str, Any]]:
    """Pull structured data out of a page with CSS selectors.
    fields maps a name to a selector; add '@attr' to read an attribute instead of text,
    e.g. {"title": "h2 a", "link": "h2 a@href", "price": ".price"}.
    With item_selector (e.g. "li.job"), returns one dict per matching element, with fields
    looked up inside it. Without it, returns one dict for the whole page."""
    r = await _get(url)
    soup = _soup(r)
    base = str(r.url)

    def grab(scope):
        row = {}
        for name, sel in fields.items():
            sel, _, attr = sel.partition("@")
            el = scope.select_one(sel.strip()) if sel.strip() else scope
            if el is None:
                row[name] = None
            elif attr:
                v = el.get(attr)
                row[name] = urljoin(base, v) if attr in ("href", "src") and v else v
            else:
                row[name] = " ".join(el.get_text().split())
        return row

    if item_selector:
        return [grab(el) for el in soup.select(item_selector)[:max(1, min(limit, 1000))]]
    return [grab(soup)]


@mcp.tool(annotations=READ)
async def get_tables(url: str, limit: int = 10) -> list[dict[str, Any]]:
    """Return the HTML tables on a page as [{headers: [...], rows: [[...], ...]}]."""
    soup = _soup(await _get(url))
    out = []
    for t in soup.find_all("table")[:limit]:
        rows = [[" ".join(c.get_text().split()) for c in tr.find_all(["th", "td"])] for tr in t.find_all("tr")]
        rows = [r for r in rows if r]
        headers = rows[0] if rows and t.find("th") else []
        out.append({"headers": headers, "rows": rows[1:] if headers else rows})
    return out


@mcp.tool(annotations=READ)
async def get_metadata(url: str) -> dict[str, Any]:
    """Return a page's structured metadata: title, description, OpenGraph tags and
    schema.org JSON-LD objects (e.g. JobPosting, Product, Article)."""
    soup = _soup(await _get(url))
    meta = {}
    for m in soup.find_all("meta"):
        k = m.get("property") or m.get("name")
        if k and m.get("content") and (k.startswith("og:") or k in ("description", "author", "keywords")):
            meta[k] = m["content"]
    ld = []
    for s in soup.find_all("script", type=re.compile("ld\\+json")):
        try:
            data = json.loads(s.string or "")
            ld.extend(data if isinstance(data, list) else [data])
        except ValueError:
            continue
    return {"title": soup.title.get_text(strip=True) if soup.title else "", "meta": meta, "json_ld": ld}


if __name__ == "__main__":
    mcp.run("stdio")
