from pydantic import BaseModel


class ProductOffer(BaseModel):
    store_id: str
    store_name: str
    title: str
    price_crc: float
    regular_price_crc: float | None = None
    discount_pct: int = 0
    currency_original: str = "CRC"
    url: str
    image: str | None = None
    sku: str | None = None
    brand: str | None = None
    in_stock: bool = True


class GroupedProduct(BaseModel):
    group_id: str
    canonical_title: str
    image: str | None = None
    min_price_crc: float
    max_price_crc: float
    max_discount_pct: int = 0
    store_count: int
    offers: list[ProductOffer]


class StoreStatus(BaseModel):
    store_id: str
    store_name: str
    ok: bool
    count: int = 0
    elapsed_ms: int = 0
    error: str | None = None


class SearchResponse(BaseModel):
    query: str
    total_offers: int
    total_groups: int
    elapsed_ms: int
    cached: bool = False
    stores: list[StoreStatus]
    groups: list[GroupedProduct]
