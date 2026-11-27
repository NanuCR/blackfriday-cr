import hashlib
import re
import unicodedata

from rapidfuzz import fuzz

from app.models import GroupedProduct, ProductOffer

STOPWORDS = {
    "de", "para", "con", "en", "y", "el", "la", "los", "las", "un", "una",
    "oferta", "black", "friday", "promocion", "envio", "gratis", "nuevo",
    "original", "garantia", "color", "negro", "blanco", "azul", "gris",
    "verde", "rojo", "rosado", "dorado", "plateado", "blackfriday",
}

SPEC_NUMBER_RE = re.compile(r"\b\d+(?:\s?(?:gb|tb|mb|ml|l|oz|w|hz|pulgadas|pulg|\"|inch))\b", re.I)
MODEL_CODE_RE = re.compile(r"\b(?=[a-z0-9-]*\d)(?=[a-z0-9-]*[a-z])[a-z0-9-]{4,}\b", re.I)


def normalize_title(title: str) -> str:
    s = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii").lower()
    s = re.sub(r"[^a-z0-9\s\"]", " ", s)
    tokens = [t for t in s.split() if t and t not in STOPWORDS]
    return " ".join(tokens)


def _extract_specs(norm_title: str) -> set[str]:
    return {re.sub(r"\s+", "", m.lower()) for m in SPEC_NUMBER_RE.findall(norm_title)}


def _extract_model_codes(norm_title: str) -> set[str]:
    return {m.lower() for m in MODEL_CODE_RE.findall(norm_title) if len(m) >= 5}


def _compatible_specs(specs_a: set[str], specs_b: set[str]) -> bool:
    if not specs_a or not specs_b:
        return True
    # Prevent merging e.g. 128GB with 256GB or 55" with 65"
    for unit in ("gb", "tb", "pulg", "\"", "inch", "w", "hz"):
        a_u = {s for s in specs_a if s.endswith(unit)}
        b_u = {s for s in specs_b if s.endswith(unit)}
        if a_u and b_u and a_u.isdisjoint(b_u):
            return False
    return True


def group_offers(offers: list[ProductOffer], query: str = "") -> list[GroupedProduct]:
    clusters: list[dict] = []

    for offer in offers:
        norm = normalize_title(offer.title)
        specs = _extract_specs(norm)
        codes = _extract_model_codes(norm)

        best_cluster = None
        best_score = 0.0

        for cl in clusters:
            if not _compatible_specs(specs, cl["specs"]):
                continue

            # Strong model code overlap boosts matching
            shared_codes = codes & cl["codes"]
            token_sort = fuzz.token_sort_ratio(norm, cl["norm"])
            token_set = fuzz.token_set_ratio(norm, cl["norm"])

            if shared_codes and token_set >= 72:
                score = max(token_sort, token_set) + 10.0
            elif token_sort >= 82 or (token_set >= 90 and len(norm.split()) >= 3 and len(cl["norm"].split()) >= 3):
                score = max(token_sort, token_set)
            else:
                continue

            # Prefer merging across different stores rather than duplicating same store
            if offer.store_id in cl["store_ids"] and score < 95:
                continue

            if score > best_score:
                best_score = score
                best_cluster = cl

        if best_cluster is not None:
            best_cluster["offers"].append(offer)
            best_cluster["store_ids"].add(offer.store_id)
            best_cluster["specs"] |= specs
            best_cluster["codes"] |= codes
        else:
            clusters.append(
                {
                    "norm": norm,
                    "specs": specs,
                    "codes": codes,
                    "store_ids": {offer.store_id},
                    "offers": [offer],
                }
            )

    norm_q = normalize_title(query)
    groups: list[GroupedProduct] = []
    for cl in clusters:
        sorted_offers = sorted(cl["offers"], key=lambda o: o.price_crc)
        canonical = min(sorted_offers, key=lambda o: len(o.title)).title
        img = next((o.image for o in sorted_offers if o.image), None)
        gid = hashlib.md5(cl["norm"].encode("utf-8")).hexdigest()[:10]
        groups.append(
            GroupedProduct(
                group_id=gid,
                canonical_title=canonical,
                image=img,
                min_price_crc=sorted_offers[0].price_crc,
                max_price_crc=sorted_offers[-1].price_crc,
                max_discount_pct=max(o.discount_pct for o in sorted_offers),
                store_count=len({o.store_id for o in sorted_offers}),
                offers=sorted_offers,
            )
        )

    if norm_q:
        groups.sort(
            key=lambda g: (
                -(g.store_count > 1),
                -fuzz.token_set_ratio(norm_q, normalize_title(g.canonical_title)),
                g.min_price_crc,
            )
        )
    else:
        groups.sort(key=lambda g: (-g.store_count, g.min_price_crc))

    return groups


def sort_groups(groups: list[GroupedProduct], sort_by: str) -> list[GroupedProduct]:
    if sort_by == "price_asc":
        return sorted(groups, key=lambda g: g.min_price_crc)
    if sort_by == "price_desc":
        return sorted(groups, key=lambda g: g.min_price_crc, reverse=True)
    if sort_by == "discount_desc":
        return sorted(groups, key=lambda g: (-g.max_discount_pct, g.min_price_crc))
    if sort_by == "stores_desc":
        return sorted(groups, key=lambda g: (-g.store_count, g.min_price_crc))
    return groups
