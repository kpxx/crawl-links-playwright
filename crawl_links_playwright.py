#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
JS-rendering same-domain web crawler (Playwright) with progress bar + content merge（可選）+ canonical 去重（可選）+ 大檔案分割（可選）。

功能概述
- 以 Playwright 啟動真實瀏覽器渲染頁面，再從 DOM 取出連結。
- 只「深入」同網域頁面到 max_depth，但「所有」發現到的連結（含異網域與 start_url）都輸出到 CSV。
- 內建 tqdm 進度條：顯示已處理頁面數，並在加入新頁面到佇列時動態增加總量。
- 內容擷取合併（選配 `--dump_text`）：
  * 同網域且實際被瀏覽器打開過的頁面：用 Playwright 取得渲染後文字。
  * 其餘（含異網域）：以 requests + BeautifulSoup 擷取。
- 新增選項：
  * `--dump_same_domain_only`：合併輸出時只包含同網域 URL。
  * `--canonical_dedup` / `--no_canonical_dedup`（預設啟用去重）。
  * `--split_for_notebooklm`：若指定，會在輸出合併文字時依字數切割。
  * `--split_word_limit`：切割字數門檻（預設 150000）。

安裝：
    pip install playwright tqdm requests beautifulsoup4
    python -m playwright install chromium

執行範例：
    python crawl_links_playwright.py --start_url https://providersupport.spotify.com \
        --max_depth 2 --output links.csv --dump_text combined_content.txt \
        --dump_same_domain_only --split_for_notebooklm --split_word_limit 120000 --headless
"""

import argparse
import csv
import time
import os
from collections import deque
from urllib.parse import urljoin, urldefrag, urlparse, urlunparse

from playwright.sync_api import sync_playwright

try:
    from tqdm import tqdm
except Exception:
    tqdm = None

try:
    import requests
    from bs4 import BeautifulSoup
except Exception:
    requests = None
    BeautifulSoup = None

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# --- 工具函式 ---

def normalize_host(netloc: str) -> str:
    if not netloc:
        return netloc
    host = netloc.lower()
    if ':' in host:
        host = host.split(':', 1)[0]
    if host.startswith('www.'):
        host = host[4:]
    return host

def absolutize_and_defrag(href: str, base: str) -> str:
    abs_url = urljoin(base, href)
    abs_url, _ = urldefrag(abs_url)
    return abs_url

def should_skip_link(href: str) -> bool:
    if not href:
        return True
    href = href.strip()
    if href.startswith('#'):
        return True
    parsed = urlparse(href)
    if parsed.scheme and parsed.scheme not in ('http', 'https'):
        return True
    return False

def _normalize_for_compare(url: str) -> str:
    if not url:
        return url
    url, _ = urldefrag(url)
    p = urlparse(url)
    scheme = p.scheme.lower()
    netloc = p.netloc.lower()
    if netloc.endswith(':80') and scheme == 'http':
        netloc = netloc[:-3]
    if netloc.endswith(':443') and scheme == 'https':
        netloc = netloc[:-4]
    path = p.path or '/'
    if len(path) > 1 and path.endswith('/'):
        path = path[:-1]
    return urlunparse((scheme, netloc, path, '', p.query, ''))

def _extract_canonical_from_html(html: str, base_url: str) -> str | None:
    if not BeautifulSoup:
        return None
    try:
        soup = BeautifulSoup(html, 'html.parser')
        link = soup.find('link', rel=lambda v: v and 'canonical' in v.lower())
        if link and link.get('href'):
            return absolutize_and_defrag(link['href'], base_url)
        meta = soup.find('meta', attrs={'property': 'og:url'})
        if meta and meta.get('content'):
            return absolutize_and_defrag(meta['content'], base_url)
    except Exception:
        return None
    return None

def fetch_text_requests(url: str, timeout: float = 15.0, user_agent: str = DEFAULT_UA) -> tuple[str | None, str | None]:
    if requests is None or BeautifulSoup is None:
        return None, None
    try:
        resp = requests.get(url, headers={'User-Agent': user_agent}, timeout=timeout)
        resp.raise_for_status()
        html = resp.text
        soup = BeautifulSoup(html, 'html.parser')
        for tag in soup(['script', 'style']):
            tag.decompose()
        text = soup.get_text(separator='\n', strip=True)
        canonical = _extract_canonical_from_html(html, url)
        return text, canonical
    except Exception:
        return None, None

# --- 爬蟲與輸出 ---

def crawl_with_playwright(
    start_url: str,
    max_depth: int,
    output_csv: str,
    delay: float = 0.5,
    wait_until: str = "networkidle",
    headless: bool = True,
    user_agent: str | None = None,
    accept_language: str = "en-US,en;q=0.9",
    dump_text_path: str | None = None,
    text_delay: float = 1.0,
    dump_same_domain_only: bool = False,
    canonical_dedup: bool = True,
    split_for_notebooklm: bool = False,
    split_word_limit: int = 150000,
):
    start_url, _ = urldefrag(start_url)
    start_host = normalize_host(urlparse(start_url).netloc)

    seen_depth: dict[str, int] = {start_url: 0}
    rows: list[dict] = [{"url": start_url, "depth": 0, "source": "", "same_domain": True}]
    q = deque([(start_url, 0)])

    rendered_text: dict[str, str] = {}
    rendered_canonical: dict[str, str] = {}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        context = browser.new_context(
            user_agent=user_agent or DEFAULT_UA,
            locale=accept_language.split(',')[0],
            extra_http_headers={"Accept-Language": accept_language},
        )
        page = context.new_page()

        pbar = tqdm(total=1, desc="Crawling pages", unit="page") if tqdm else None

        try:
            while q:
                current_url, depth = q.popleft()
                if pbar:
                    pbar.update(1)
                if depth >= max_depth:
                    continue
                try:
                    page.goto(current_url, wait_until=wait_until, timeout=30000)
                except Exception:
                    continue
                try:
                    body = page.locator("body")
                    rendered = body.inner_text(timeout=2000)
                    if rendered and current_url not in rendered_text:
                        rendered_text[current_url] = rendered
                except Exception:
                    pass
                try:
                    can = page.eval_on_selector('link[rel=canonical]', 'el => el.href')
                    if not can:
                        can = page.eval_on_selector('meta[property="og:url"]', 'el => el.content')
                    if can:
                        rendered_canonical[current_url] = absolutize_and_defrag(can, current_url)
                except Exception:
                    pass
                anchors = page.locator("a[href]")
                try:
                    count = anchors.count()
                except Exception:
                    count = 0
                for i in range(count):
                    try:
                        href = anchors.nth(i).get_attribute("href")
                    except Exception:
                        continue
                    if should_skip_link(href):
                        continue
                    abs_url = absolutize_and_defrag(href, current_url)
                    parsed = urlparse(abs_url)
                    if not parsed.scheme or not parsed.netloc:
                        continue
                    link_host = normalize_host(parsed.netloc)
                    same_domain = (link_host == start_host)
                    if abs_url not in seen_depth:
                        seen_depth[abs_url] = depth + 1
                        rows.append({
                            "url": abs_url,
                            "depth": depth + 1,
                            "source": current_url,
                            "same_domain": bool(same_domain),
                        })
                        if same_domain and (depth + 1) <= max_depth:
                            q.append((abs_url, depth + 1))
                            if pbar:
                                pbar.total += 1
                                pbar.refresh()
                if delay:
                    time.sleep(delay)
        finally:
            if pbar:
                pbar.close()
            browser.close()

    fieldnames = ["url", "depth", "source", "same_domain"]
    with open(output_csv, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    if dump_text_path:
        if requests is None or BeautifulSoup is None:
            print("[警告] 未安裝 requests/beautifulsoup4，略過 --dump_text。")
            return
        urls_in_order = [r["url"] for r in rows]
        seen_key = set()

        def write_chunk(idx, buf):
            part_file = dump_text_path
            if split_for_notebooklm:
                base, ext = os.path.splitext(dump_text_path)
                part_file = f"{base}_part{idx}{ext}"
            with open(part_file, "w", encoding="utf-8") as out:
                out.write(buf)

        buf = ""
        buf_word_count = 0
        part_idx = 1

        for url in urls_in_order:
            if dump_same_domain_only and normalize_host(urlparse(url).netloc) != start_host:
                continue
            text = rendered_text.get(url)
            can = rendered_canonical.get(url)
            if text is None:
                text, can_req = fetch_text_requests(url)
                can = can or can_req
            key = _normalize_for_compare(can or url) if canonical_dedup else _normalize_for_compare(url)
            if key in seen_key:
                continue
            seen_key.add(key)
            block = f"---\n來源: {url}\n"
            if can:
                block += f"Canonical: {can}\n"
            block += f"---\n\n{text if text else '[無法擷取內容]'}\n\n{'='*50}\n\n"
            buf += block
            buf_word_count += len(block.split())
            if split_for_notebooklm and buf_word_count >= split_word_limit:
                write_chunk(part_idx, buf)
                part_idx += 1
                buf = ""
                buf_word_count = 0
            if text_delay:
                time.sleep(text_delay)
        if buf:
            write_chunk(part_idx, buf)

# --- main ---

def main():
    parser = argparse.ArgumentParser(description="Crawl links with Playwright, output CSV + merged text (可選) with options.")
    parser.add_argument("--start_url", required=True)
    parser.add_argument("--max_depth", required=True, type=int)
    parser.add_argument("--output", default="links.csv")
    parser.add_argument("--delay", type=float, default=0.5)
    parser.add_argument("--wait_until", default="networkidle", choices=["load", "domcontentloaded", "networkidle", "commit"])
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--user_agent", type=str, default=None)
    parser.add_argument("--accept_language", type=str, default="en-US,en;q=0.9")
    parser.add_argument("--dump_text", type=str, default=None)
    parser.add_argument("--text_delay", type=float, default=1.0)
    parser.add_argument("--dump_same_domain_only", action="store_true")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--canonical_dedup", dest="canonical_dedup", action="store_true")
    group.add_argument("--no_canonical_dedup", dest="canonical_dedup", action="store_false")
    parser.set_defaults(canonical_dedup=True)
    parser.add_argument("--split_for_notebooklm", action="store_true", help="若指定，合併文字輸出會依字數切一檔。")
    parser.add_argument("--split_word_limit", type=int, default=150000, help="每檔最大字數上限，預設150000。")

    args = parser.parse_args()

    if tqdm is None:
        print("[提示] 未安裝 tqdm，將不顯示進度條。可執行：pip install tqdm")

    crawl_with_playwright(
        args.start_url,
        args.max_depth,
        args.output,
        delay=args.delay,
        wait_until=args.wait_until,
        headless=args.headless,
        user_agent=args.user_agent,
        accept_language=args.accept_language,
        dump_text_path=args.dump_text,
        text_delay=args.text_delay,
        dump_same_domain_only=args.dump_same_domain_only,
        canonical_dedup=args.canonical_dedup,
        split_for_notebooklm=args.split_for_notebooklm,
        split_word_limit=args.split_word_limit,
    )

if __name__ == "__main__":
    main()
