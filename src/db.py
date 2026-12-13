import os
import asyncpg


async def get_db_pool():
    return await asyncpg.create_pool(
        host=os.getenv("DB_HOST", "localhost"),
        port=int(os.getenv("DB_PORT", "5433")),
        database=os.getenv("DB_NAME", "pricespy_db"),
        user=os.getenv("DB_USER", "spy_user"),
        password=os.getenv("DB_PASS", "spy_password"),
        min_size=1,
        max_size=5,
    )


async def get_active_products(pool) -> list[asyncpg.Record]:
    async with pool.acquire() as conn:
        return await conn.fetch(
            """
            SELECT id, sku_group, store_name, label, url, is_competitor
            FROM tracked_products
            WHERE active = TRUE
            ORDER BY sku_group, is_competitor ASC, id ASC;
            """
        )


async def _get_client_benchmark(conn, sku_group: str | None) -> dict | None:
    """Returnează ultimul preț și stoc al produsului propriu din același sku_group."""
    if not sku_group:
        return None
    row = await conn.fetchrow(
        """
        SELECT tp.store_name, tp.label, ps.price, ps.currency, ps.in_stock
        FROM tracked_products tp
        JOIN LATERAL (
            SELECT price, currency, in_stock
            FROM price_snapshots
            WHERE product_id = tp.id
            ORDER BY recorded_at DESC, id DESC
            LIMIT 1
        ) ps ON TRUE
        WHERE tp.sku_group = $1
          AND tp.is_competitor = FALSE
          AND tp.active = TRUE
        LIMIT 1;
        """,
        sku_group,
    )
    if not row or row["price"] is None:
        return None
    return {
        "store_name": row["store_name"] or "Magazin Propriu",
        "price": float(row["price"]),
        "currency": row["currency"] or "RON",
        "in_stock": row["in_stock"],
    }


async def evaluate_and_save_snapshot(pool, product: asyncpg.Record, data: dict) -> dict | None:
    new_price = data.get("price")
    new_stock = data.get("in_stock")
    if new_price is None and new_stock is None:
        return None

    async with pool.acquire() as conn:
        last = await conn.fetchrow(
            """
            SELECT price, currency, in_stock
            FROM price_snapshots
            WHERE product_id = $1
            ORDER BY recorded_at DESC, id DESC
            LIMIT 1;
            """,
            product["id"],
        )

        insert_sql = """
            INSERT INTO price_snapshots (product_id, extracted_name, price, currency, in_stock, raw_availability)
            VALUES ($1, $2, $3, $4, $5, $6);
        """

        if last is None:
            await conn.execute(
                insert_sql,
                product["id"], data.get("name"), new_price, data.get("currency", "RON"),
                new_stock, data.get("raw_availability"),
            )
            benchmark = await _get_client_benchmark(conn, product["sku_group"]) if product["is_competitor"] else None
            return {
                "event": "INITIAL",
                "sku_group": product["sku_group"],
                "store_name": product["store_name"] or "N/A",
                "label": product["label"],
                "is_competitor": product["is_competitor"],
                "url": product["url"],
                "new_price": new_price,
                "currency": data.get("currency", "RON"),
                "new_stock": new_stock,
                "benchmark": benchmark,
            }

        old_price = float(last["price"]) if last["price"] is not None else None
        old_stock = last["in_stock"]

        price_changed = (old_price is not None and new_price is not None and abs(old_price - new_price) >= 0.01)
        stock_changed = (old_stock is not None and new_stock is not None and old_stock != new_stock)

        if not price_changed and not stock_changed:
            return None

        await conn.execute(
            insert_sql,
            product["id"], data.get("name"), new_price, data.get("currency", "RON"),
            new_stock, data.get("raw_availability"),
        )

        events = []
        if price_changed:
            events.append("PRICE_DROP" if new_price < old_price else "PRICE_UP")
        if stock_changed:
            events.append("BACK_IN_STOCK" if new_stock else "OUT_OF_STOCK")

        benchmark = await _get_client_benchmark(conn, product["sku_group"]) if product["is_competitor"] else None

        return {
            "event": " + ".join(events),
            "sku_group": product["sku_group"],
            "store_name": product["store_name"] or "N/A",
            "label": product["label"],
            "is_competitor": product["is_competitor"],
            "url": product["url"],
            "old_price": old_price,
            "new_price": new_price,
            "currency": data.get("currency", "RON"),
            "old_stock": old_stock,
            "new_stock": new_stock,
            "benchmark": benchmark,
        }