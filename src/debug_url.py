import asyncio
import httpx
from bs4 import BeautifulSoup
from extractor import HEADERS

URL = "https://www.evomag.ro/componente-pc-gaming-gaming-console/sony-consola-sony-playstation-5-pro-digital-edition-ps5-2-tb-alb-4190226.html"

async def inspect():
    async with httpx.AsyncClient() as client:
        resp = await client.get(URL, headers=HEADERS, follow_redirects=True, timeout=20.0)
        print(f"Status: {resp.status_code} | Lungime HTML: {len(resp.text)} caractere")
        soup = BeautifulSoup(resp.text, "html.parser")
        print("Title:", soup.title.string.strip() if soup.title and soup.title.string else "N/A")

        ld_scripts = soup.find_all("script", type="application/ld+json")
        print(f"Scripturi JSON-LD găsite: {len(ld_scripts)}")
        for i, s in enumerate(ld_scripts):
            preview = (s.string or "").strip()[:250].replace("\n", " ")
            print(f"  [{i}] {preview}...")

        micro_price = soup.find(attrs={"itemprop": "price"})
        print("Microdata itemprop='price':", micro_price)

        for cls in ["pret_rons", "price", "product-price", "stock", "stoc"]:
            found = soup.find(class_=lambda c: c and cls in c.lower())
            if found:
                print(f"Clasă '{cls}': <{found.name}> -> {found.get_text(strip=True)[:100]}")

asyncio.run(inspect())