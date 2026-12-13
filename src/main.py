import asyncio
import os
from datetime import datetime
import httpx
from db import get_db_pool, get_active_products, evaluate_and_save_snapshot
from extractor import fetch_and_parse_product

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
CHECK_INTERVAL_SECONDS = 1800  # 30 minute


async def send_telegram_alert(client: httpx.AsyncClient, message: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        await client.post(
            api_url,
            json={"chat_id": TELEGRAM_CHAT_ID, "text": message, "disable_web_page_preview": True},
            timeout=10.0,
        )
    except Exception as e:
        print(f"[Telegram] Eroare trimitere alertă: {e}")


def format_alert(change: dict) -> str:
    role = f"CONCURENT: {change['store_name']}" if change.get("is_competitor") else f"PROPRIU: {change['store_name']}"
    sku = change.get("sku_group") or "N/A"
    lines = [
        f"[{change['event']}] | SKU: {sku}",
        f"Magazin: {role}",
        f"Produs: {change['label']}",
    ]

    if "old_price" in change and change["old_price"] != change["new_price"]:
        diff_self = change["new_price"] - change["old_price"]
        sign = "+" if diff_self > 0 else ""
        lines.append(
            f"Preț: {change['old_price']:.2f} -> {change['new_price']:.2f} {change['currency']} ({sign}{diff_self:.2f})"
        )
    elif change.get("new_price") is not None:
        lines.append(f"Preț: {change['new_price']:.2f} {change['currency']}")

    if change.get("new_stock") is not None:
        stock_txt = "În stoc" if change["new_stock"] else "STOC EPUIZAT"
        lines.append(f"Stoc: {stock_txt}")

    # Context competitiv față de produsul clientului din același sku_group
    bm = change.get("benchmark")
    if change.get("is_competitor") and bm and change.get("new_price") is not None:
        delta = change["new_price"] - bm["price"]
        pct = (delta / bm["price"]) * 100 if bm["price"] else 0.0
        if delta < -0.01:
            lines.append(
                f"⚠️ Sub prețul tău ({bm['price']:.2f} {bm['currency']}) cu {abs(delta):.2f} RON ({pct:.1f}%)"
            )
        elif delta > 0.01:
            lines.append(
                f"✅ Peste prețul tău ({bm['price']:.2f} {bm['currency']}) cu +{delta:.2f} RON (+{pct:.1f}%)"
            )
        else:
            lines.append(f"➖ Preț identic cu al tău ({bm['price']:.2f} {bm['currency']})")

        if change.get("new_stock") is False and bm.get("in_stock") is True:
            lines.append("💡 Oportunitate: Concurentul a rămas fără stoc, iar tu ai produsul disponibil.")

    lines.append(f"Link: {change['url']}")
    return "\n".join(lines)


async def check_single_product(sem: asyncio.Semaphore, client: httpx.AsyncClient, pool, product):
    async with sem:
        extracted = await fetch_and_parse_product(client, product["url"])
        if not extracted or extracted["source"] == "none":
            print(f"⚠️ Nu s-au putut extrage date structurate pentru: [{product['store_name']}] {product['label']}")
            return

        change = await evaluate_and_save_snapshot(pool, product, extracted)
        if change:
            alert_text = format_alert(change)
            print(f"\n🔔 SCHIMBARE DETECTATĂ:\n{alert_text}\n")
            if change["event"] != "INITIAL":
                await send_telegram_alert(client, alert_text)


async def main():
    print("🚀 Inițializare Price/Stock Spy B2B (SKU Grouping)...")
    pool = await get_db_pool()
    semaphore = asyncio.Semaphore(5)

    async with httpx.AsyncClient() as client:
        while True:
            products = await get_active_products(pool)
            print(f"[{datetime.now().strftime('%H:%M:%S')}] Verific {len(products)} produse active...")

            tasks = [check_single_product(semaphore, client, pool, p) for p in products]
            await asyncio.gather(*tasks)

            print(f"✅ Ciclu complet. Următoarea verificare în {CHECK_INTERVAL_SECONDS // 60} minute.")
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n🛑 Oprit manual.")