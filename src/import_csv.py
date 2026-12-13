import asyncio
import csv
import sys
from pathlib import Path
from db import get_db_pool


def parse_bool(val: str) -> bool:
    return str(val).strip().lower() in {"1", "true", "yes", "da", "y"}


async def import_products_from_csv(csv_path: str):
    path = Path(csv_path)
    if not path.is_file():
        print(f"❌ Fișierul nu există: {path.resolve()}")
        return

    pool = await get_db_pool()
    upsert_sql = """
        INSERT INTO tracked_products (sku_group, store_name, label, url, is_competitor, active)
        VALUES ($1, $2, $3, $4, $5, TRUE)
        ON CONFLICT (url) DO UPDATE SET
            sku_group = EXCLUDED.sku_group,
            store_name = EXCLUDED.store_name,
            label = EXCLUDED.label,
            is_competitor = EXCLUDED.is_competitor,
            active = TRUE;
    """

    count = 0
    async with pool.acquire() as conn:
        with path.open(mode="r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                url = (row.get("url") or "").strip()
                if not url:
                    continue
                sku_group = (row.get("sku_group") or "UNGROUPED").strip()
                store_name = (row.get("store_name") or "Necunoscut").strip()
                label = (row.get("label") or sku_group).strip()
                is_competitor = parse_bool(row.get("is_competitor", "true"))

                await conn.execute(upsert_sql, sku_group, store_name, label, url, is_competitor)
                count += 1

    await pool.close()
    print(f"✅ Import/actualizare completă: {count} produse sincronizate din {path.name}.")


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "../products.csv"
    asyncio.run(import_products_from_csv(target))