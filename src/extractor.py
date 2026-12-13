import json
import re
import unicodedata
import httpx
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:135.0) Gecko/20100101 Firefox/135.0",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ro-RO,ro;q=0.9,en-US;q=0.8,en;q=0.7",
}


def _normalize(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower().strip()


def _parse_price(raw_val) -> float | None:
    if raw_val is None:
        return None
    if isinstance(raw_val, (int, float)):
        return round(float(raw_val), 2)

    cleaned = re.sub(r"[^\d.,]", "", str(raw_val))
    if not cleaned:
        return None

    if "." in cleaned and "," in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")

    try:
        val = round(float(cleaned), 2)
        return val if val > 0 else None
    except ValueError:
        return None


def _parse_availability(raw_avail: str | None) -> bool | None:
    if not raw_avail:
        return None
    val = _normalize(str(raw_avail))
    if any(k in val for k in ["instock", "in_stock", "in stoc", "onlineonly", "disponibil"]):
        if "indisponibil" not in val and "nu este in stoc" not in val:
            return True
    if any(k in val for k in ["outofstock", "out_of_stock", "soldout", "epuizat", "indisponibil", "discontinued"]):
        return False
    return None


def _find_product_node(node) -> dict | None:
    if isinstance(node, list):
        for item in node:
            found = _find_product_node(item)
            if found:
                return found
    elif isinstance(node, dict):
        node_type = node.get("@type")
        if node_type == "Product" or (isinstance(node_type, list) and "Product" in node_type):
            return node
        if "@graph" in node:
            return _find_product_node(node["@graph"])
    return None


def parse_product_html(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")

    # 1. JSON-LD
    for script in soup.find_all("script", type="application/ld+json"):
        if not script.string:
            continue
        try:
            data = json.loads(script.string.strip(), strict=False)
        except json.JSONDecodeError:
            continue

        product = _find_product_node(data)
        if not product:
            continue

        offers = product.get("offers")
        if isinstance(offers, list) and offers:
            offer = offers[0]
        elif isinstance(offers, dict):
            offer = offers
        else:
            offer = {}

        raw_price = offer.get("price") if offer.get("price") is not None else offer.get("lowPrice")
        raw_avail = offer.get("availability", "")
        price = _parse_price(raw_price)

        if price is not None:
            return {
                "name": product.get("name"),
                "price": price,
                "currency": offer.get("priceCurrency", "RON"),
                "in_stock": _parse_availability(raw_avail),
                "raw_availability": str(raw_avail),
                "source": "json-ld",
            }

    # 2. Microdata
    micro_price = soup.find(attrs={"itemprop": "price"})
    if micro_price:
        raw_p = micro_price.get("content") or micro_price.get_text(strip=True)
        price = _parse_price(raw_p)
        if price is not None:
            micro_curr = soup.find(attrs={"itemprop": "priceCurrency"})
            micro_avail = soup.find(attrs={"itemprop": "availability"})
            micro_name = soup.find(attrs={"itemprop": "name"})

            raw_a = (micro_avail.get("href") or micro_avail.get("content") or micro_avail.get_text(strip=True)) if micro_avail else ""
            curr = (micro_curr.get("content") or micro_curr.get_text(strip=True)) if micro_curr else "RON"
            name = (micro_name.get("content") or micro_name.get_text(strip=True)) if micro_name else None

            return {
                "name": name,
                "price": price,
                "currency": curr or "RON",
                "in_stock": _parse_availability(raw_a),
                "raw_availability": raw_a,
                "source": "microdata",
            }

    # 3. OpenGraph / Meta
    meta_price = soup.find("meta", property="product:price:amount") or soup.find("meta", property="og:price:amount")
    if meta_price and meta_price.get("content"):
        price = _parse_price(meta_price.get("content"))
        if price is not None:
            meta_curr = soup.find("meta", property="product:price:currency") or soup.find("meta", property="og:price:currency")
            meta_avail = soup.find("meta", property="product:availability") or soup.find("meta", property="og:availability")
            meta_title = soup.find("meta", property="og:title")
            raw_a = meta_avail.get("content") if meta_avail else ""

            return {
                "name": meta_title.get("content") if meta_title else None,
                "price": price,
                "currency": meta_curr.get("content") if meta_curr else "RON",
                "in_stock": _parse_availability(raw_a),
                "raw_availability": raw_a or "meta-opengraph",
                "source": "opengraph",
            }

    # 4. Selectori CSS uzuali
    for selector in [".pret_rons", ".product-new-price", ".current-price", ".product-price", ".price-new"]:
        el = soup.select_one(selector)
        if el:
            price = _parse_price(el.get_text(strip=True))
            if price is not None:
                stock_el = soup.find(class_=lambda c: c and ("stoc" in c.lower() or "stock" in c.lower()))
                raw_s = stock_el.get_text(" ", strip=True) if stock_el else ""
                h1 = soup.find("h1")
                return {
                    "name": h1.get_text(strip=True) if h1 else None,
                    "price": price,
                    "currency": "RON",
                    "in_stock": _parse_availability(raw_s),
                    "raw_availability": raw_s[:100] if raw_s else "css-fallback",
                    "source": f"css:{selector}",
                }

    return {"name": None, "price": None, "currency": "RON", "in_stock": None, "raw_availability": "not-found", "source": "none"}


async def fetch_and_parse_product(client: httpx.AsyncClient, url: str) -> dict | None:
    try:
        resp = await client.get(url, headers=HEADERS, follow_redirects=True, timeout=20.0)
        if resp.status_code == 410:
            print(f"[410 Gone] Produs indisponibil definitiv: {url}")
            return None
        if resp.status_code in (403, 429, 503) or "challenge-platform" in resp.text:
            print(f"[WAF/Protected] Acces restricționat prin WAF la {url}")
            return None

        resp.raise_for_status()
        return parse_product_html(resp.text)
    except Exception as e:
        print(f"[Extractor] Eroare la {url}: {e}")
        return None