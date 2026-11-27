import asyncio
import html
import os
import re
import time
from typing import Awaitable, Callable
from urllib.parse import quote, urljoin

import httpx
from bs4 import BeautifulSoup

from app.models import ProductOffer, StoreStatus

STORE_TIMEOUT = float(os.getenv("STORE_TIMEOUT", "6.0"))
MAX_PER_STORE = int(os.getenv("MAX_PER_STORE", "15"))

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "es-CR,es;q=0.9,en;q=0.8",
}

EXTERNAL_FALLBACK_STORES = [
    {
        "store_id": "extremetech",
        "store_name": "ExtremeTech CR",
        "reason": "Protegida por Cloudflare anti-bot",
        "search_url": "https://extremetechcr.com/tienda/index.php?controller=search&s={q}",
    },
    {
        "store_id": "pequenomundo",
        "store_name": "Pequeño Mundo",
        "reason": "Protegida por Cloudflare anti-bot",
        "search_url": "https://tienda.pequenomundo.com/catalogsearch/result/?q={q}",
    },
    {
        "store_id": "pricesmart",
        "store_name": "PriceSmart CR",
        "reason": "SPA sin API pública de búsqueda",
        "search_url": "https://www.pricesmart.com/es-cr/busqueda?q={q}",
    },
]


def _to_crc(amount: float, currency: str = "CRC") -> float:
    return round(amount, 2)


def _calc_discount(price: float, regular: float | None) -> int:
    if regular and regular > price > 0:
        pct = round((1.0 - (price / regular)) * 100)
        return max(0, min(95, pct))
    return 0


def _parse_crc_text(text: str) -> float | None:
    if not text:
        return None
    is_usd = "$" in text and "₡" not in text
    cleaned = re.sub(r"[^\d.,]", "", text)
    if not cleaned:
        return None
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        parts = cleaned.split(",")
        if len(parts[-1]) == 2 and len(parts[0]) <= 3:
            cleaned = cleaned.replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif cleaned.count(".") > 1:
        cleaned = cleaned.replace(".", "")
    try:
        val = float(cleaned)
        if val <= 0:
            return None
        return _to_crc(val, "USD" if is_usd else "CRC")
    except ValueError:
        return None


async def _search_vtex(
    client: httpx.AsyncClient,
    store_id: str,
    store_name: str,
    base_url: str,
    query: str,
) -> list[ProductOffer]:
    url = f"{base_url}/api/catalog_system/pub/products/search"
    params = {"ft": query, "_from": 0, "_to": MAX_PER_STORE - 1}
    r = await client.get(url, params=params)
    if r.status_code not in (200, 206):
        r.raise_for_status()
    data = r.json()
    offers: list[ProductOffer] = []
    for item in data:
        title = (item.get("productName") or "").strip()
        if not title:
            continue
        items = item.get("items") or []
        if not items:
            continue
        sku_obj = items[0]
        sellers = sku_obj.get("sellers") or []
        if not sellers:
            continue
        comm = sellers[0].get("commertialOffer") or {}
        price = float(comm.get("Price") or 0)
        avail = int(comm.get("AvailableQuantity") or 0)
        if price <= 0 or price >= 9_999_999 or avail <= 0:
            continue
        list_price = float(comm.get("ListPrice") or 0)
        regular = list_price if list_price > price else None
        images = sku_obj.get("images") or []
        img = images[0].get("imageUrl") if images else None
        link = item.get("link") or f"{base_url}/{item.get('linkText', '')}/p"
        if link.startswith("/"):
            link = urljoin(base_url, link)
        offers.append(
            ProductOffer(
                store_id=store_id,
                store_name=store_name,
                title=title,
                price_crc=_to_crc(price, "CRC"),
                regular_price_crc=_to_crc(regular, "CRC") if regular else None,
                discount_pct=_calc_discount(price, regular),
                url=link,
                image=img,
                sku=sku_obj.get("itemId") or item.get("productReference"),
                brand=item.get("brand"),
                in_stock=bool(comm.get("AvailableQuantity", 1) > 0),
            )
        )
    return offers


async def _search_shopify(
    client: httpx.AsyncClient,
    store_id: str,
    store_name: str,
    base_url: str,
    query: str,
    suggest_path: str = "/search/suggest.json",
    currency: str = "CRC",
) -> list[ProductOffer]:
    url = f"{base_url}{suggest_path}"
    params = {
        "q": query,
        "resources[type]": "product",
        "resources[limit]": MAX_PER_STORE,
    }
    r = await client.get(url, params=params)
    r.raise_for_status()
    products = (
        r.json()
        .get("resources", {})
        .get("results", {})
        .get("products", [])
    )
    offers: list[ProductOffer] = []
    for p in products:
        if not p.get("available", True):
            continue
        title = html.unescape((p.get("title") or "").strip())
        if not title:
            continue
        raw_price = p.get("price") or p.get("price_min")
        if raw_price is None:
            continue
        try:
            price = float(str(raw_price).replace(",", ""))
        except ValueError:
            continue
        if price <= 0:
            continue
        raw_reg = p.get("compare_at_price_max") or p.get("compare_at_price_min")
        regular = None
        if raw_reg:
            try:
                reg_val = float(str(raw_reg).replace(",", ""))
                if reg_val > price:
                    regular = reg_val
            except ValueError:
                pass
        link = urljoin(base_url, p.get("url") or "")
        img = p.get("image") or (p.get("featured_image") or {}).get("url")
        if img and img.startswith("//"):
            img = "https:" + img
        offers.append(
            ProductOffer(
                store_id=store_id,
                store_name=store_name,
                title=title,
                price_crc=_to_crc(price, currency),
                regular_price_crc=_to_crc(regular, currency) if regular else None,
                discount_pct=_calc_discount(price, regular),
                currency_original=currency,
                url=link,
                image=img,
                sku=str(p.get("id") or ""),
                brand=p.get("vendor"),
                in_stock=bool(p.get("available", True)),
            )
        )
    return offers


async def _search_woocommerce(
    client: httpx.AsyncClient,
    store_id: str,
    store_name: str,
    base_url: str,
    query: str,
) -> list[ProductOffer]:
    url = f"{base_url}/wp-json/wc/store/v1/products"
    params = {"search": query, "per_page": MAX_PER_STORE}
    r = await client.get(url, params=params)
    r.raise_for_status()
    offers: list[ProductOffer] = []
    for p in r.json():
        if not p.get("is_in_stock", True):
            continue
        title = html.unescape((p.get("name") or "").strip())
        if not title:
            continue
        prices = p.get("prices") or {}
        minor = int(prices.get("currency_minor_unit", 0) or 0)
        scale = 10**minor
        try:
            price_raw = float(prices.get("price") or 0) / scale
        except (TypeError, ValueError):
            continue
        if price_raw <= 0:
            continue
        currency = prices.get("currency_code") or "CRC"
        reg_raw = float(prices.get("regular_price") or 0) / scale
        price_crc = _to_crc(price_raw, currency)
        reg_crc = _to_crc(reg_raw, currency) if reg_raw > price_raw else None
        images = p.get("images") or []
        img = images[0].get("src") if images else None
        offers.append(
            ProductOffer(
                store_id=store_id,
                store_name=store_name,
                title=title,
                price_crc=price_crc,
                regular_price_crc=reg_crc,
                discount_pct=_calc_discount(price_crc, reg_crc),
                currency_original=currency,
                url=p.get("permalink") or base_url,
                image=img,
                sku=p.get("sku") or str(p.get("id") or ""),
                in_stock=bool(p.get("is_in_stock", True)),
            )
        )
    return offers


async def _search_monge(client: httpx.AsyncClient, query: str) -> list[ProductOffer]:
    r = await client.post(
        "https://TOEUWH7LQC-dsn.algolia.net/1/indexes/monge_upgrade_prod_default_products/query",
        headers={
            "X-Algolia-Application-Id": "TOEUWH7LQC",
            "X-Algolia-API-Key": (
                "Yzk3NmFjZmJmNTAxYWE1ODgzYzI1ZTMxOTM0N2NlMzViZTY3MDU3Y2Q4MTRhYjQyMmNjZWU5Y2Y3ZGJmYjVlNnRhZ0ZpbHRlcnM9"
            ),
        },
        json={"params": f"query={quote(query)}&hitsPerPage={MAX_PER_STORE}"},
    )
    r.raise_for_status()
    offers: list[ProductOffer] = []
    for hit in r.json().get("hits", []):
        if not hit.get("in_stock", 1):
            continue
        title = (hit.get("name") or "").strip()
        if not title:
            continue
        price_crc_obj = (hit.get("price") or {}).get("CRC") or {}
        price = float(price_crc_obj.get("default") or 0)
        if price <= 0:
            continue
        orig = float(price_crc_obj.get("default_original_formated_raw") or price_crc_obj.get("default_tier") or 0)
        regular = orig if orig > price else None
        img = hit.get("image_url") or hit.get("thumbnail_url")
        if img and img.startswith("/"):
            img = "https://www.tiendamonge.com" + img
        offers.append(
            ProductOffer(
                store_id="monge",
                store_name="Monge",
                title=title,
                price_crc=price,
                regular_price_crc=regular,
                discount_pct=_calc_discount(price, regular),
                url=hit.get("url") or "https://www.tiendamonge.com/",
                image=img,
                sku=str(hit.get("sku") or hit.get("objectID") or ""),
                brand=hit.get("marca") or hit.get("brand"),
                in_stock=bool(hit.get("in_stock", 1)),
            )
        )
    return offers


async def _search_adobe_livesearch(
    client: httpx.AsyncClient,
    store_id: str,
    store_name: str,
    base_url: str,
    env_id: str,
    website_code: str,
    store_code: str,
    store_view_code: str,
    query: str,
) -> list[ProductOffer]:
    gql = """
    query($phrase: String!, $pageSize: Int!) {
      productSearch(phrase: $phrase, page_size: $pageSize) {
        items {
          productView {
            name
            sku
            urlKey
            inStock
            images { url }
            ... on SimpleProductView {
              price {
                final { amount { value currency } }
                regular { amount { value currency } }
              }
            }
            ... on ComplexProductView {
              priceRange {
                minimum {
                  final { amount { value currency } }
                  regular { amount { value currency } }
                }
              }
            }
          }
        }
      }
    }
    """
    r = await client.post(
        "https://catalog-service.adobe.io/graphql",
        headers={
            "Magento-Environment-Id": env_id,
            "Magento-Website-Code": website_code,
            "Magento-Store-Code": store_code,
            "Magento-Store-View-Code": store_view_code,
            "x-api-key": "search_gql",
            "Content-Type": "application/json",
        },
        json={"query": gql, "variables": {"phrase": query, "pageSize": MAX_PER_STORE}},
    )
    r.raise_for_status()
    items = (
        r.json()
        .get("data", {})
        .get("productSearch", {})
        .get("items", [])
    )
    offers: list[ProductOffer] = []
    for entry in items:
        pv = entry.get("productView") or {}
        if not pv.get("inStock", True):
            continue
        title = (pv.get("name") or "").strip()
        if not title:
            continue
        price_obj = pv.get("price") or (pv.get("priceRange") or {}).get("minimum") or {}
        final_amt = (price_obj.get("final") or {}).get("amount") or {}
        reg_amt = (price_obj.get("regular") or {}).get("amount") or {}
        price = float(final_amt.get("value") or 0)
        if price <= 0:
            continue
        reg = float(reg_amt.get("value") or 0)
        regular = reg if reg > price else None
        imgs = pv.get("images") or []
        img = imgs[0].get("url") if imgs else None
        if img and img.startswith("//"):
            img = "https:" + img
        url_key = pv.get("urlKey") or ""
        link = f"{base_url}/{url_key}.html" if url_key else f"{base_url}/catalogsearch/result/?q={quote(query)}"
        offers.append(
            ProductOffer(
                store_id=store_id,
                store_name=store_name,
                title=title,
                price_crc=price,
                regular_price_crc=regular,
                discount_pct=_calc_discount(price, regular),
                url=link,
                image=img,
                sku=pv.get("sku"),
                in_stock=bool(pv.get("inStock", True)),
            )
        )
    return offers


async def _search_magento_graphql(
    client: httpx.AsyncClient,
    store_id: str,
    store_name: str,
    base_url: str,
    query: str,
) -> list[ProductOffer]:
    gql = """
    query($q: String!, $pageSize: Int!) {
      products(search: $q, pageSize: $pageSize) {
        items {
          name
          sku
          url_key
          stock_status
          price_range {
            minimum_price {
              final_price { value currency }
              regular_price { value currency }
            }
          }
          small_image { url }
        }
      }
    }
    """
    r = await client.post(
        f"{base_url}/graphql",
        json={"query": gql, "variables": {"q": query, "pageSize": MAX_PER_STORE}},
    )
    r.raise_for_status()
    items = r.json().get("data", {}).get("products", {}).get("items", [])
    offers: list[ProductOffer] = []
    for item in items:
        if item.get("stock_status", "IN_STOCK") != "IN_STOCK":
            continue
        title = (item.get("name") or "").strip()
        if not title:
            continue
        min_p = (item.get("price_range") or {}).get("minimum_price") or {}
        final_p = min_p.get("final_price") or {}
        reg_p = min_p.get("regular_price") or {}
        price = float(final_p.get("value") or 0)
        if price <= 0:
            continue
        reg = float(reg_p.get("value") or 0)
        regular = reg if reg > price else None
        url_key = item.get("url_key") or ""
        link = f"{base_url}/{url_key}.html" if url_key else base_url
        offers.append(
            ProductOffer(
                store_id=store_id,
                store_name=store_name,
                title=title,
                price_crc=price,
                regular_price_crc=regular,
                discount_pct=_calc_discount(price, regular),
                url=link,
                image=(item.get("small_image") or {}).get("url"),
                sku=item.get("sku"),
                in_stock=item.get("stock_status", "IN_STOCK") == "IN_STOCK",
            )
        )
    return offers


async def _search_magento_html(
    client: httpx.AsyncClient,
    store_id: str,
    store_name: str,
    base_url: str,
    query: str,
) -> list[ProductOffer]:
    r = await client.get(f"{base_url}/catalogsearch/result/?q={quote(query)}")
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    offers: list[ProductOffer] = []
    for card in soup.select(".product-item-info"):
        if card.select_one(".stock.unavailable") or "agotado" in card.get_text(" ", strip=True).lower():
            continue
        link_el = card.select_one("a.product-item-link")
        if not link_el:
            continue
        title = link_el.get_text(" ", strip=True)
        href = link_el.get("href") or base_url
        price_el = card.select_one("[data-price-type='finalPrice'] .price, .price-final_price .price, .price")
        if not price_el:
            continue
        price = _parse_crc_text(price_el.get_text(" ", strip=True))
        if not price:
            continue
        reg_el = card.select_one("[data-price-type='oldPrice'] .price, .old-price .price")
        regular = _parse_crc_text(reg_el.get_text(" ", strip=True)) if reg_el else None
        if regular and regular <= price:
            regular = None
        img_el = card.select_one("img.product-image-photo, img")
        img = (img_el.get("src") or img_el.get("data-src")) if img_el else None
        offers.append(
            ProductOffer(
                store_id=store_id,
                store_name=store_name,
                title=title,
                price_crc=price,
                regular_price_crc=regular,
                discount_pct=_calc_discount(price, regular),
                url=urljoin(base_url, href),
                image=img,
            )
        )
        if len(offers) >= MAX_PER_STORE:
            break
    return offers


async def _search_unimart(client: httpx.AsyncClient, query: str) -> list[ProductOffer]:
    r = await client.get(f"https://www.unimart.com/search?q={quote(query)}")
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    seen_urls: set[str] = set()
    offers: list[ProductOffer] = []
    for a in soup.select("a[href*='/products/']"):
        href = a.get("href") or ""
        if not href:
            continue
        full_url = urljoin("https://www.unimart.com", href.split("?")[0])
        if full_url in seen_urls:
            continue
        title = a.get_text(" ", strip=True)
        if not title or len(title) < 4:
            continue
        card = a.parent
        for _ in range(3):
            if card and card.parent and "₡" not in card.get_text():
                card = card.parent
        card_text = card.get_text(" ", strip=True) if card else ""
        if "agotado" in card_text.lower() or "sin existencias" in card_text.lower():
            continue
        prices = [_parse_crc_text(m) for m in re.findall(r"₡\s*[\d,\.]+", card_text)]
        prices = [p for p in prices if p is not None]
        if not prices:
            continue
        price = min(prices)
        regular = max(prices) if len(prices) > 1 and max(prices) > price else None
        img_el = card.select_one("img") if card else None
        img = img_el.get("src") or img_el.get("data-src") if img_el else None
        if img and img.startswith("//"):
            img = "https:" + img
        seen_urls.add(full_url)
        offers.append(
            ProductOffer(
                store_id="unimart",
                store_name="Unimart",
                title=title,
                price_crc=price,
                regular_price_crc=regular,
                discount_pct=_calc_discount(price, regular),
                url=full_url,
                image=img,
            )
        )
        if len(offers) >= MAX_PER_STORE:
            break
    return offers


StoreRunner = Callable[[httpx.AsyncClient, str], Awaitable[list[ProductOffer]]]

STORE_REGISTRY: list[tuple[str, str, StoreRunner]] = [
    ("walmart", "Walmart CR", lambda c, q: _search_vtex(c, "walmart", "Walmart CR", "https://www.walmart.co.cr", q)),
    ("maxipali", "Maxi Palí", lambda c, q: _search_vtex(c, "maxipali", "Maxi Palí", "https://www.maxipali.co.cr", q)),
    ("masxmenos", "Más x Menos", lambda c, q: _search_vtex(c, "masxmenos", "Más x Menos", "https://www.masxmenos.cr", q)),
    ("siman", "Simán CR", lambda c, q: _search_vtex(c, "siman", "Simán CR", "https://cr.siman.com", q)),
    ("monge", "Monge", _search_monge),
    ("gollo", "Gollo", lambda c, q: _search_adobe_livesearch(c, "gollo", "Gollo", "https://www.gollo.com", "b0453fee-9cca-41d9-930c-0a94fd84b9bd", "gol_gollotienda_w", "gol_gollotienda_s", "gol_gollotienda_sv", q)),
    ("radioshack", "RadioShack CR", lambda c, q: _search_adobe_livesearch(c, "radioshack", "RadioShack CR", "https://www.radioshack.cr", "b0453fee-9cca-41d9-930c-0a94fd84b9bd", "rso_costarica_w", "rso_costarica_s", "rso_costarica_sv", q)),
    ("ekono", "Ekono", lambda c, q: _search_magento_graphql(c, "ekono", "Ekono", "https://www.tiendasekono.com", q)),
    ("aliss", "Aliss CR", lambda c, q: _search_magento_graphql(c, "aliss", "Aliss CR", "https://aliss.cr", q)),
    ("elrey", "Almacenes El Rey", lambda c, q: _search_magento_html(c, "elrey", "Almacenes El Rey", "https://almaceneselrey.com", q)),
    ("intelec", "Intelec", lambda c, q: _search_woocommerce(c, "intelec", "Intelec", "https://www.intelec.co.cr", q)),
    ("icon", "iCon", lambda c, q: _search_shopify(c, "icon", "iCon", "https://icon.co.cr", q, currency="USD")),
    ("epa", "EPA", lambda c, q: _search_shopify(c, "epa", "EPA", "https://cr.epaenlinea.com", q, "/es-cr/search/suggest.json")),
    ("unimart", "Unimart", _search_unimart),
]


async def search_all_stores(
    query: str,
    selected_stores: set[str] | None = None,
) -> tuple[list[ProductOffer], list[StoreStatus]]:
    targets = [
        (sid, sname, fn)
        for sid, sname, fn in STORE_REGISTRY
        if selected_stores is None or sid in selected_stores
    ]

    async def _run_one(
        client: httpx.AsyncClient, sid: str, sname: str, fn: StoreRunner
    ) -> tuple[list[ProductOffer], StoreStatus]:
        t0 = time.perf_counter()
        try:
            offers = await asyncio.wait_for(fn(client, query), timeout=STORE_TIMEOUT)
            ms = int((time.perf_counter() - t0) * 1000)
            return offers, StoreStatus(store_id=sid, store_name=sname, ok=True, count=len(offers), elapsed_ms=ms)
        except Exception as exc:
            ms = int((time.perf_counter() - t0) * 1000)
            return [], StoreStatus(
                store_id=sid,
                store_name=sname,
                ok=False,
                count=0,
                elapsed_ms=ms,
                error=f"{type(exc).__name__}",
            )

    async with httpx.AsyncClient(
        headers=DEFAULT_HEADERS,
        follow_redirects=True,
        timeout=STORE_TIMEOUT,
    ) as client:
        results = await asyncio.gather(*(_run_one(client, sid, sname, fn) for sid, sname, fn in targets))

    all_offers: list[ProductOffer] = []
    statuses: list[StoreStatus] = []
    for offers, status in results:
        all_offers.extend(offers)
        statuses.append(status)
    return all_offers, statuses
