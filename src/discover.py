import asyncio
import csv
import gzip
import html as html_lib
import re
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path
from curl_cffi.requests import AsyncSession as CurlAsyncSession
from db import get_db_pool
from extractor import fetch_and_parse_product

ROOT_DIR = Path(__file__).resolve().parent.parent
SEEDS_FILE = ROOT_DIR / "catalog_seeds.csv"
DOMAINS_FILE = ROOT_DIR / "domains.csv"

STOPWORDS = {
    "cu", "de", "la", "in", "si", "pentru", "din", "pe", "sau", "tip", "set",
    "alb", "negru", "invertor", "hibrid", "trifazat", "monofazat", "grid",
    "baterie", "acumulator", "panou", "fotovoltaic", "solar", "modul",
    "statie", "incarcare", "auto", "smart", "meter", "eu", "wlan", "fe",
    "polizor", "unghiular", "masina", "gaurit", "ciocan", "rotopercutor",
    "aspirator", "aer", "conditionat", "centrala", "termica",
}
VARIANT_TOKENS = {"pro", "slim", "mini", "max", "ultra", "plus", "lite", "neo", "gx"}
BRAND_TOKENS = {
    "huawei", "deye", "fronius", "victron", "pylontech", "byd",
    "trina", "longi", "jinko", "makita", "bosch", "dewalt",
    "karcher", "gree", "daikin", "ariston", "motan",
}


def tokenize(text: str) -> set[str]:
    nfkd = unicodedata.normalize("NFKD", text or "")
    clean = "".join(c for c in nfkd if not unicodedata.combining(c)).lower()
    clean = re.sub(r"\b(\d+)\.0\b", r"\1", clean)
    clean = re.sub(r"\b(\d+)[\s-]+(tb|gb|mb|w|kw|kwh|v|hz|ah)\b", r"\1\2", clean)
    tokens = set(re.findall(r"[a-z0-9]{2,}|\b\d\b", clean))
    return tokens - STOPWORDS


def load_catalog_seeds() -> list[dict]:
    if not SEEDS_FILE.is_file():
        return []
    seeds = []
    with SEEDS_FILE.open(mode="r", newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            sku = (row.get("sku_group") or "").strip()
            label = (row.get("label") or "").strip()
            if not sku or not label:
                continue
            seeds.append({
                "sku_group": sku,
                "label": label,
                "ref_price": None,
                "min_price": float(row["min_price"]) if row.get("min_price") else None,
                "max_price": float(row["max_price"]) if row.get("max_price") else None,
            })
    return seeds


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
    for attempt in range(2):
        try:
            resp = await curl_client.get(url, timeout=25)
            if resp.status_code == 429 and attempt == 0:
                await asyncio.sleep(3)
                continue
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


def find_best_candidate_urls(
    tokenized_urls: list[tuple[str, set[str]]],
    product_label: str,
    top_n: int = 6,
) -> list[str]:
    target_tokens = tokenize(product_label)
    if not target_tokens:
        return []

    must_have = {
        t for t in target_tokens
        if t in VARIANT_TOKENS or t in BRAND_TOKENS or any(ch.isdigit() for ch in t)
    }
    min_required = max(2, int(len(target_tokens) * 0.6))

    scored = []
    for url, slug_tokens in tokenized_urls:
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
        db_products = await conn.fetch(
            """
            SELECT DISTINCT ON (sku_group) sku_group, label,
                   (SELECT price FROM price_snapshots WHERE product_id = tracked_products.id ORDER BY recorded_at DESC LIMIT 1) AS ref_price
            FROM tracked_products
            WHERE active = TRUE AND sku_group IS NOT NULL
            ORDER BY sku_group, is_competitor ASC, id ASC;
            """
        )
        db_domains = await conn.fetch("SELECT store_name, base_url FROM competitor_domains WHERE active = TRUE;")
        domains_map = {
            r["base_url"].rstrip("/").lower(): {"store_name": r["store_name"], "base_url": r["base_url"]}
            for r in db_domains
        }
        if DOMAINS_FILE.is_file():
            with DOMAINS_FILE.open(mode="r", newline="", encoding="utf-8-sig") as f:
                for row in csv.DictReader(f):
                    if (row.get("active") or "").strip().lower() == "true":
                        url = (row.get("base_url") or "").strip()
                        name = (row.get("store_name") or "").strip()
                        if url and name:
                            domains_map[url.rstrip("/").lower()] = {"store_name": name, "base_url": url}
        domains = list(domains_map.values())

        existing_rows = await conn.fetch("SELECT sku_group, url FROM tracked_products WHERE sku_group IS NOT NULL;")
        existing_pairs = {(r["sku_group"], r["url"]) for r in existing_rows}

    targets_by_sku: dict[str, dict] = {}
    for r in db_products:
        targets_by_sku[r["sku_group"]] = {
            "sku_group": r["sku_group"],
            "label": r["label"],
            "ref_price": float(r["ref_price"]) if r["ref_price"] else None,
            "min_price": None,
            "max_price": None,
        }
    for seed in load_catalog_seeds():
        sku = seed["sku_group"]
        if sku not in targets_by_sku:
            targets_by_sku[sku] = seed
        else:
            targets_by_sku[sku]["min_price"] = seed["min_price"]
            targets_by_sku[sku]["max_price"] = seed["max_price"]

    base_products = list(targets_by_sku.values())
    print(f"📦 Total grupuri SKU de scanat: {len(base_products)}")

    async with CurlAsyncSession(impersonate="chrome") as curl_client:
        for dom in domains:
            print(f"🔎 Scanez catalogul {dom['store_name']} ({dom['base_url']})...")
            urls = await collect_competitor_urls(curl_client, dom["base_url"])
            print(f"   Am indexat {len(urls)} URL-uri din sitemap.")

            # Pre-tokenizare o singură dată per magazin (evită blocajul CPU la 100k+ URL-uri)
            tokenized_urls = [(u, tokenize(u.rstrip("/").split("/")[-1])) for u in urls]

            for prod in base_products:
                candidates = find_best_candidate_urls(tokenized_urls, prod["label"], top_n=6)

                already_tracked = next((u for u in candidates if (prod["sku_group"], u) in existing_pairs), None)
                if already_tracked:
                    continue

                for cand_url in candidates:
                    # Trimitem curl_client direct în extractor (trece de WAF-ul de pe Climatico etc.)
                    parsed = await fetch_and_parse_product(curl_client, cand_url)
                    if not parsed or parsed.get("price") is None:
                        continue

                    price = float(parsed["price"])
                    if prod["min_price"] and price < prod["min_price"]:
                        continue
                    if prod["max_price"] and price > prod["max_price"]:
                        continue
                    if prod["ref_price"] and price < prod["ref_price"] * 0.45:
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
                            existing_pairs.add((prod["sku_group"], cand_url))
                            print(f"   ✅ Descoperit [{dom['store_name']}] ({prod['sku_group']}): {parsed.get('name')} -> {price} RON")
                    break

    await pool.close()


if __name__ == "__main__":
    asyncio.run(run_discovery())
