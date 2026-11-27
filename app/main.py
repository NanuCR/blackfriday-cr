import time
from pathlib import Path

from fastapi import FastAPI, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.matcher import group_offers, sort_groups
from app.models import SearchResponse
from app.stores import EXTERNAL_FALLBACK_STORES, STORE_REGISTRY, search_all_stores

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
CACHE_TTL_SECONDS = 120

app = FastAPI(title="Black Friday CR — Comparador en Vivo")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

_SEARCH_CACHE: dict[tuple[str, frozenset[str] | None], tuple[float, tuple]] = {}


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/stores")
async def list_stores():
    return {
        "live_stores": [{"store_id": sid, "store_name": sname} for sid, sname, _ in STORE_REGISTRY],
        "external_stores": EXTERNAL_FALLBACK_STORES,
    }


@app.get("/api/search", response_model=SearchResponse)
async def search(
    q: str = Query(..., min_length=2, max_length=120),
    stores: str | None = Query(None),
    min_price: float | None = Query(None, ge=0),
    max_price: float | None = Query(None, ge=0),
    discount_only: bool = Query(False),
    multi_store_only: bool = Query(False),
    sort: str = Query("best_match"),
):
    t0 = time.perf_counter()
    clean_q = q.strip()
    selected = frozenset(s.strip() for s in stores.split(",") if s.strip()) if stores else None
    cache_key = (clean_q.lower(), selected)

    now = time.monotonic()
    cached_hit = False
    if cache_key in _SEARCH_CACHE:
        ts, payload = _SEARCH_CACHE[cache_key]
        if now - ts < CACHE_TTL_SECONDS:
            offers, statuses = payload
            cached_hit = True
        else:
            del _SEARCH_CACHE[cache_key]

    if not cached_hit:
        offers, statuses = await search_all_stores(clean_q, set(selected) if selected else None)
        _SEARCH_CACHE[cache_key] = (now, (offers, statuses))

    filtered_offers = offers
    if min_price is not None:
        filtered_offers = [o for o in filtered_offers if o.price_crc >= min_price]
    if max_price is not None:
        filtered_offers = [o for o in filtered_offers if o.price_crc <= max_price]
    if discount_only:
        filtered_offers = [o for o in filtered_offers if o.discount_pct > 0]

    groups = group_offers(filtered_offers, clean_q)
    if multi_store_only:
        groups = [g for g in groups if g.store_count > 1]

    groups = sort_groups(groups, sort)
    elapsed_ms = int((time.perf_counter() - t0) * 1000)

    return SearchResponse(
        query=clean_q,
        total_offers=len(filtered_offers),
        total_groups=len(groups),
        elapsed_ms=elapsed_ms,
        cached=cached_hit,
        stores=statuses,
        groups=groups,
    )
