import asyncio
import gzip
import html as html_lib
import re
import unicodedata
import xml.etree.ElementTree as ET
from curl_cffi.requests import AsyncSession as CurlAsyncSession
import httpx
from db import get_db_pool
from extractor import fetch_and_parse_product

STOPWORDS = {"cu", "de", "la", "in", "si", "pentru", "din", "pe", "sau", "tip", "set", "alb", "negru", "consola", "jocuri"}
VARIANT_TOKENS = {"pro", "slim", "mini", "max", "ultra", "plus", "lite", "oled", "digital", "disc"}


def tokenize(text: str) -> set[str]:
    nfkd = unicodedata.normalize("NFKD", text or "")
    clean = "".join(c for c in nfkd if not unicodedata.combining(c)).lower()
    clean = re.sub(r"\b(\d+)[\s-]+(tb|gb|mb|w|kw|v|hz)\b", r"\1\2", clean)
    tokens = set(re.findall(r"[a-z0-9]{2,}", clean))
    return tokens - STOPWORDS


def _parse_sitemap_text(text: str) -> tuple[list[str], list[str]]:
    try:
        root = ET.fromstring(text)
        sub_sitemaps, page_urls = [], []
        for elem in root.iter():
            tag = elem.tag.split("}")[-1]
            if tag == "sitemap":
                loc = next((c.text.strip() for c in elem if c.tag.endswith("loc") and c.text), None)
                if loc:
                    sub_sitemaps.append(loc)
            elif tag == "url":
                loc = next((c.text.strip() for c in elem if c.tag.endswith("loc") and c.text), None)
                if loc:
                    page_urls.append(loc)
        return sub_sitemaps, page_urls
    except ET.ParseError:
        locs = [html_lib.unescape(m.strip()) for m in re.findall(r"<loc>(.*?)</loc>", text, flags=re.IGNORECASE | re.DOTALL)]
        sub_sitemaps = [u for u in locs if u.endswith(".xml") or u.endswith(".xml.gz")]
        page_urls = [u for u in locs if u not in sub_sitemaps]
        return sub_sitemaps, page_urls


async def fetch_xml_urls(curl_client: CurlAsyncSession, url: str) -> tuple[list[str], list[str]]:
    try:
        resp = await curl_client.get(url, timeout=25)
        if resp.status_code != 200:
            print(f"   [Sitemap] HTTP {resp.status_code} la {url}")
            return [], []

        raw = resp.content
        if url.endswith(".gz") or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        text = raw.decode("utf-8", errors="ignore")

        if "<html" in text[:500].lower():
            print(f"   [Sitemap] Răspuns HTML (blocaj WAF/404) în loc de XML la {url}")
            return [], []

        return _parse_sitemap_text(text)
    except Exception as e:
        print(f"   [Sitemap] Eroare la {url}: {e}")
        return [], []


async def collect_competitor_urls(curl_client: CurlAsyncSession, base_url: str, max_sitemaps: int = 40) -> list[str]:
    base = base_url.rstrip("/")
    sitemap_seeds = []

    try:
        robots = await curl_client.get(f"{base}/robots.txt", timeout=15)
        if robots.status_code == 200 and "<html" not in robots.text[:300].lower():
            for line in robots.text.splitlines():
                if "sitemap:" in line.lower():
                    sm = line.split(":", 1)[1].strip()
                    if sm.startswith("http"):
                        sitemap_seeds.append(sm)
    except Exception:
        pass

    if not sitemap_seeds:
        sitemap_seeds = [f"{base}/sitemap.xml", f"{base}/sitemap_index.xml"]

    all_urls = []
    visited = set()
    queue = list(dict.fromkeys(sitemap_seeds))

    while queue and len(visited) < max_sitemaps:
        sm_url = queue.pop(0)
        if sm_url in visited:
            continue
        visited.add(sm_url)

        subs, pages = await fetch_xml_urls(curl_client, sm_url)
        product_subs = [s for s in subs if any(k in s.lower() for k in ("prod", "item", "oferta", "catalog"))]
        queue.extend(product_subs if product_subs else subs)
        all_urls.extend(pages)

    return all_urls


def find_best_candidate_urls(candidate_urls: list[str], product_label: str, top_n: int = 10) -> list[str]:
    target_tokens = tokenize(product_label)
    if not target_tokens:
        return []

    must_have = {t for t in target_tokens if t in VARIANT_TOKENS or any(ch.isdigit() for ch in t)}
    min_required = max(2, int(len(target_tokens) * 0.6))

    scored = []
    for url in candidate_urls:
        slug = url.rstrip("/").split("/")[-1]
        slug_tokens = tokenize(slug)

        if must_have and not must_have.issubset(slug_tokens):
            continue

        overlap = len(target_tokens & slug_tokens)
        if overlap >= min_required:
            score = overlap / len(slug_tokens) if slug_tokens else 0
            scored.append((overlap, score, url))

    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [u for _, _, u in scored[:top_n]]


async def run_discovery():
    pool = await get_db_pool()
    async with pool.acquire() as conn:
        base_products = await conn.fetch(
            """
            SELECT DISTINCT ON (sku_group) sku_group, label,
                   (SELECT price FROM price_snapshots WHERE product_id = tracked_products.id ORDER BY recorded_at DESC LIMIT 1) AS ref_price
            FROM tracked_products
            WHERE active = TRUE AND sku_group IS NOT NULL
            ORDER BY sku_group, is_competitor ASC, id ASC;
            """
        )
        domains = await conn.fetch("SELECT store_name, base_url FROM competitor_domains WHERE active = TRUE;")
        existing_rows = await conn.fetch("SELECT sku_group, url FROM tracked_products WHERE sku_group IS NOT NULL;")
        existing_pairs = {(r["sku_group"], r["url"]) for r in existing_rows}

    async with CurlAsyncSession(impersonate="chrome") as curl_client, httpx.AsyncClient() as http_client:
        for dom in domains:
            print(f"🔎 Scanez catalogul {dom['store_name']} ({dom['base_url']})...")
            urls = await collect_competitor_urls(curl_client, dom["base_url"])
            print(f"   Am indexat {len(urls)} URL-uri din sitemap.")

            for prod in base_products:
                candidates = find_best_candidate_urls(urls, prod["label"], top_n=10)

                already_tracked = next((u for u in candidates if (prod["sku_group"], u) in existing_pairs), None)
                if already_tracked:
                    print(f"   ℹ️ Deja monitorizat [{dom['store_name']}]: {already_tracked}")
                    continue

                for cand_url in candidates:
                    parsed = await fetch_and_parse_product(http_client, cand_url)
                    if not parsed or parsed.get("price") is None:
                        continue

                    ref_price = float(prod["ref_price"]) if prod["ref_price"] else None
                    if ref_price and parsed["price"] < ref_price * 0.45:
                        continue

                    async with pool.acquire() as conn:
                        inserted = await conn.fetchval(
                            """
                            INSERT INTO tracked_products (sku_group, store_name, label, url, is_competitor, active)
                            VALUES ($1, $2, $3, $4, TRUE, TRUE)
                            ON CONFLICT (url) DO NOTHING
                            RETURNING id;
                            """,
                            prod["sku_group"], dom["store_name"], parsed.get("name") or prod["label"], cand_url,
                        )
                        if inserted:
                            print(f"   ✅ Descoperit automat [{dom['store_name']}]: {parsed.get('name')} -> {parsed['price']} RON")
                    break

    await pool.close()


if __name__ == "__main__":
    asyncio.run(run_discovery())