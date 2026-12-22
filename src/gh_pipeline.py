import asyncio
import csv
import sqlite3
from pathlib import Path
from curl_cffi.requests import AsyncSession as CurlAsyncSession

from build_site import OUTPUT_DIR, render_html
from discover import (
    collect_competitor_urls,
    find_best_candidate_urls,
    load_catalog_seeds,
    tokenize,
)
from extractor import fetch_and_parse_product

ROOT_DIR = Path(__file__).resolve().parent.parent
DB_PATH = ROOT_DIR / "data" / "pricespy.db"
PRODUCTS_CSV = ROOT_DIR / "products.csv"
DOMAINS_CSV = ROOT_DIR / "domains.csv"


def init_sqlite() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS tracked_products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sku_group TEXT NOT NULL,
            store_name TEXT NOT NULL,
            label TEXT NOT NULL,
            url TEXT UNIQUE NOT NULL,
            is_competitor INTEGER DEFAULT 1,
            active INTEGER DEFAULT 1,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS competitor_domains (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            store_name TEXT NOT NULL,
            base_url TEXT UNIQUE NOT NULL,
            active INTEGER DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS price_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL REFERENCES tracked_products(id) ON DELETE CASCADE,
            extracted_name TEXT,
            price REAL,
            currency TEXT DEFAULT 'RON',
            in_stock INTEGER,
            raw_availability TEXT,
            recorded_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    conn.commit()
    return conn


def sync_csv_configs(conn: sqlite3.Connection):
    if PRODUCTS_CSV.is_file():
        with PRODUCTS_CSV.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                url = (row.get("url") or "").strip()
                if not url:
                    continue
                is_comp = 1 if str(row.get("is_competitor", "true")).strip().lower() in {"1", "true", "yes", "da"} else 0
                conn.execute(
                    """
                    INSERT INTO tracked_products (sku_group, store_name, label, url, is_competitor, active)
                    VALUES (?, ?, ?, ?, ?, 1)
                    ON CONFLICT(url) DO UPDATE SET
                        sku_group = excluded.sku_group,
                        store_name = excluded.store_name,
                        label = excluded.label,
                        is_competitor = excluded.is_competitor,
                        active = 1;
                    """,
                    (
                        (row.get("sku_group") or "UNGROUPED").strip(),
                        (row.get("store_name") or "Magazin").strip(),
                        (row.get("label") or "").strip(),
                        url,
                        is_comp,
                    ),
                )

    if DOMAINS_CSV.is_file():
        with DOMAINS_CSV.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                base_url = (row.get("base_url") or "").strip()
                if not base_url:
                    continue
                active = 1 if str(row.get("active", "true")).strip().lower() in {"1", "true", "yes", "da"} else 0
                conn.execute(
                    """
                    INSERT INTO competitor_domains (store_name, base_url, active)
                    VALUES (?, ?, ?)
                    ON CONFLICT(base_url) DO UPDATE SET
                        store_name = excluded.store_name,
                        active = excluded.active;
                    """,
                    ((row.get("store_name") or "Concurent").strip(), base_url, active),
                )
    conn.commit()


async def run_auto_discovery(conn: sqlite3.Connection, curl_client: CurlAsyncSession):
    domains = conn.execute("SELECT store_name, base_url FROM competitor_domains WHERE active = 1;").fetchall()
    db_products = conn.execute(
        """
        SELECT tp.sku_group, tp.label,
               (SELECT price FROM price_snapshots WHERE product_id = tp.id ORDER BY id DESC LIMIT 1) AS ref_price
        FROM tracked_products tp
        WHERE tp.active = 1 AND tp.is_competitor = 0
        GROUP BY tp.sku_group;
        """
    ).fetchall()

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
    if not domains or not base_products:
        return

    existing_urls = {r["url"] for r in conn.execute("SELECT url FROM tracked_products;").fetchall()}

    for dom in domains:
        print(f"🔎 Discovery pe {dom['store_name']}...")
        urls = await collect_competitor_urls(curl_client, dom["base_url"])
        tokenized_urls = [(u, tokenize(u.rstrip("/").split("/")[-1])) for u in urls]

        for prod in base_products:
            already_has_store = conn.execute(
                "SELECT 1 FROM tracked_products WHERE sku_group = ? AND store_name = ? AND active = 1;",
                (prod["sku_group"], dom["store_name"]),
            ).fetchone()
            if already_has_store:
                continue

            candidates = find_best_candidate_urls(tokenized_urls, prod["label"], top_n=5)
            for cand_url in candidates:
                if cand_url in existing_urls:
                    continue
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

                conn.execute(
                    """
                    INSERT OR IGNORE INTO tracked_products (sku_group, store_name, label, url, is_competitor, active)
                    VALUES (?, ?, ?, ?, 1, 1);
                    """,
                    (prod["sku_group"], dom["store_name"], parsed.get("name") or prod["label"], cand_url),
                )
                conn.commit()
                existing_urls.add(cand_url)
                print(f"   ✅ Adăugat automat [{dom['store_name']}] ({prod['sku_group']}): {parsed.get('name')} -> {price} RON")
                break


async def check_all_products(conn: sqlite3.Connection, curl_client: CurlAsyncSession):
    products = conn.execute(
        "SELECT id, sku_group, store_name, label, url, is_competitor FROM tracked_products WHERE active = 1;"
    ).fetchall()
    sem = asyncio.Semaphore(5)

    async def process(prod):
        async with sem:
            data = await fetch_and_parse_product(curl_client, prod["url"])
            if not data or data.get("source") == "none":
                return

            new_price = data.get("price")
            new_stock_bool = data.get("in_stock")
            new_stock_int = None if new_stock_bool is None else (1 if new_stock_bool else 0)
            if new_price is None and new_stock_int is None:
                return

            last = conn.execute(
                "SELECT price, in_stock FROM price_snapshots WHERE product_id = ? ORDER BY id DESC LIMIT 1;",
                (prod["id"],),
            ).fetchone()

            if last is None:
                conn.execute(
                    """
                    INSERT INTO price_snapshots (product_id, extracted_name, price, currency, in_stock, raw_availability)
                    VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (prod["id"], data.get("name"), new_price, data.get("currency", "RON"), new_stock_int, data.get("raw_availability")),
                )
                conn.commit()
                return

            old_price = float(last["price"]) if last["price"] is not None else None
            old_stock = last["in_stock"]
            price_changed = old_price is not None and new_price is not None and abs(old_price - new_price) >= 0.01
            stock_changed = old_stock is not None and new_stock_int is not None and old_stock != new_stock_int

            if price_changed or stock_changed:
                conn.execute(
                    """
                    INSERT INTO price_snapshots (product_id, extracted_name, price, currency, in_stock, raw_availability)
                    VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (prod["id"], data.get("name"), new_price, data.get("currency", "RON"), new_stock_int, data.get("raw_availability")),
                )
                conn.commit()
                print(
                    f"[UPDATE] {prod['sku_group']} | {prod['store_name']}: "
                    f"{old_price} -> {new_price} {data.get('currency', 'RON')}"
                )

    await asyncio.gather(*(process(p) for p in products))


def build_static_site(conn: sqlite3.Connection):
    rows = conn.execute(
        """
        SELECT
            tp.sku_group,
            tp.store_name,
            tp.label,
            tp.url,
            ps.price,
            ps.currency,
            ps.in_stock,
            ps.recorded_at
        FROM tracked_products tp
        JOIN price_snapshots ps ON ps.id = (
            SELECT id FROM price_snapshots
            WHERE product_id = tp.id
            ORDER BY id DESC LIMIT 1
        )
        WHERE tp.active = 1 AND ps.price IS NOT NULL
        ORDER BY tp.sku_group ASC, ps.price ASC;
        """
    ).fetchall()

    grouped: dict[str, list[dict]] = {}
    for r in rows:
        item = dict(r)
        item["in_stock"] = None if item["in_stock"] is None else bool(item["in_stock"])
        grouped.setdefault(item["sku_group"], []).append(item)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out_file = OUTPUT_DIR / "index.html"
    out_file.write_text(render_html(grouped), encoding="utf-8")
    print(f"✅ Pagină generată: {out_file} ({len(grouped)} produse grupate).")


async def run():
    conn = init_sqlite()
    sync_csv_configs(conn)

    async with CurlAsyncSession(impersonate="chrome") as curl_client:
        await check_all_products(conn, curl_client)
        await run_auto_discovery(conn, curl_client)
        await check_all_products(conn, curl_client)

    build_static_site(conn)
    conn.close()


if __name__ == "__main__":
    asyncio.run(run())
