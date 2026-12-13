import asyncio
import html
import os
from datetime import datetime
from pathlib import Path
from db import get_db_pool

OUTPUT_DIR = Path(__file__).resolve().parent.parent / "docs"
SITE_TITLE = "RadarPrețuri Solar & Tech — Comparator Oferte"
CONTACT_EMAIL = "contact@exemplu.ro"


async def fetch_grouped_offers(pool) -> dict[str, list[dict]]:
    query = """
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
        JOIN LATERAL (
            SELECT price, currency, in_stock, recorded_at
            FROM price_snapshots
            WHERE product_id = tp.id
            ORDER BY recorded_at DESC, id DESC
            LIMIT 1
        ) ps ON TRUE
        WHERE tp.active = TRUE
          AND tp.sku_group IS NOT NULL
          AND ps.price IS NOT NULL
        ORDER BY tp.sku_group ASC, ps.price ASC;
    """
    grouped: dict[str, list[dict]] = {}
    async with pool.acquire() as conn:
        rows = await conn.fetch(query)
        for r in rows:
            grouped.setdefault(r["sku_group"], []).append(dict(r))
    return grouped


def render_html(grouped: dict[str, list[dict]]) -> str:
    updated_at = datetime.now().strftime("%d.%m.%Y %H:%M")
    cards_html = []

    for sku, offers in grouped.items():
        # Sortăm astfel încât ofertele în stoc să aibă prioritate, apoi după preț crescător
        offers_sorted = sorted(
            offers,
            key=lambda x: (0 if x["in_stock"] is not False else 1, float(x["price"])),
        )
        title = html.escape(offers_sorted[0]["label"])
        best_price = float(offers_sorted[0]["price"])
        currency = html.escape(offers_sorted[0]["currency"] or "RON")

        rows_html = []
        for idx, off in enumerate(offers_sorted):
            store = html.escape(off["store_name"] or "Magazin")
            price = float(off["price"])
            curr = html.escape(off["currency"] or "RON")
            url = html.escape(off["url"])

            if off["in_stock"] is True:
                stock_badge = '<span class="px-2 py-1 text-xs font-medium rounded bg-emerald-100 text-emerald-800">În stoc</span>'
            elif off["in_stock"] is False:
                stock_badge = '<span class="px-2 py-1 text-xs font-medium rounded bg-rose-100 text-rose-800">Stoc epuizat</span>'
            else:
                stock_badge = '<span class="px-2 py-1 text-xs font-medium rounded bg-slate-100 text-slate-700">Verifică stoc</span>'

            best_tag = (
                '<span class="ml-2 px-2 py-0.5 text-xs font-semibold rounded bg-amber-100 text-amber-800">Cel mai mic preț</span>'
                if idx == 0 and off["in_stock"] is not False
                else ""
            )

            rows_html.append(f"""
                <tr class="border-t border-slate-100 hover:bg-slate-50">
                    <td class="py-3 px-4 font-medium text-slate-900">{store}{best_tag}</td>
                    <td class="py-3 px-4">{stock_badge}</td>
                    <td class="py-3 px-4 text-right font-bold text-slate-900">{price:,.2f} {curr}</td>
                    <td class="py-3 px-4 text-right">
                        <a href="{url}" target="_blank" rel="nofollow sponsored noopener"
                           class="inline-block px-3 py-1.5 text-sm font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700">
                           Vezi oferta
                        </a>
                    </td>
                </tr>
            """)

        cards_html.append(f"""
            <article class="bg-white rounded-xl shadow-sm border border-slate-200 overflow-hidden mb-6">
                <div class="p-5 border-b border-slate-100 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2">
                    <div>
                        <span class="text-xs font-semibold uppercase tracking-wider text-blue-600">Cod: {html.escape(sku)}</span>
                        <h2 class="text-lg font-bold text-slate-900 mt-0.5">{title}</h2>
                    </div>
                    <div class="text-left sm:text-right">
                        <span class="text-xs text-slate-500 block">De la</span>
                        <span class="text-xl font-extrabold text-emerald-700">{best_price:,.2f} {currency}</span>
                    </div>
                </div>
                <div class="overflow-x-auto">
                    <table class="w-full text-left border-collapse">
                        <thead>
                            <tr class="bg-slate-50 text-xs uppercase text-slate-500">
                                <th class="py-2.5 px-4">Magazin</th>
                                <th class="py-2.5 px-4">Disponibilitate</th>
                                <th class="py-2.5 px-4 text-right">Preț</th>
                                <th class="py-2.5 px-4 text-right">Acțiune</th>
                            </tr>
                        </thead>
                        <tbody>
                            {''.join(rows_html)}
                        </tbody>
                    </table>
                </div>
            </article>
        """)

    content = "".join(cards_html) if cards_html else '<p class="text-slate-600">Nu există încă oferte indexate.</p>'

    return f"""<!DOCTYPE html>
<html lang="ro">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{html.escape(SITE_TITLE)}</title>
    <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-slate-50 text-slate-800 min-h-screen flex flex-col">
    <header class="bg-white border-b border-slate-200">
        <div class="max-w-4xl mx-auto px-4 py-6 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2">
            <div>
                <h1 class="text-2xl font-extrabold text-slate-900">{html.escape(SITE_TITLE)}</h1>
                <p class="text-sm text-slate-500">Comparăm zilnic prețurile și stocurile din magazinele partenere.</p>
            </div>
            <span class="text-xs text-slate-400">Actualizat: {updated_at}</span>
        </div>
    </header>

    <main class="max-w-4xl w-full mx-auto px-4 py-8 flex-1">
        {content}
    </main>

    <footer class="bg-white border-t border-slate-200 mt-12">
        <div class="max-w-4xl mx-auto px-4 py-6 text-xs text-slate-500 space-y-2">
            <p><strong>Notă de transparență (Afiliere):</strong> Acest site funcționează ca un comparator independent de prețuri. Unele link-uri către magazinele partenere pot conține coduri de afiliere, ceea ce înseamnă că putem primi un comision fără niciun cost suplimentar pentru tine.</p>
            <p>Prețurile și disponibilitatea stocurilor sunt preluate automat și pot suferi modificări pe site-ul comerciantului. Contact: {html.escape(CONTACT_EMAIL)}</p>
        </div>
    </footer>
</body>
</html>
"""


async def build():
    pool = await get_db_pool()
    grouped = await fetch_grouped_offers(pool)
    await pool.close()

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out_file = OUTPUT_DIR / "index.html"
    out_file.write_text(render_html(grouped), encoding="utf-8")
    print(f"✅ Site generat cu succes în {out_file} ({len(grouped)} categorii/produse).")


if __name__ == "__main__":
    asyncio.run(build())