from __future__ import annotations

from collections import defaultdict
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import CalculatedPrice, CompetitorPrice, PriceFormat, PriceList, Product, ProductExtra
from .regions import allowed_provisor_source_names_for_city_id, city_id_from_branch


def _as_decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except Exception:
        return None

def get_products_with_competitor_top5(
    *,
    db: Session,
    price_format_code: str | None,
    price_list_number: str | None = None,
    region_id: int | None = None,
) -> list[dict]:
    products = (
        db.execute(
            select(Product, ProductExtra)
            .join(ProductExtra, ProductExtra.product_id == Product.id, isouter=True)
            .order_by(Product.code.asc())
        )
        .all()
    )

    pf: PriceFormat | None = None
    if price_format_code:
        pf = db.execute(select(PriceFormat).where(PriceFormat.code == price_format_code)).scalars().first()

    coeff_by_source: dict[str, Decimal] = {}
    # Keep the best (lowest) computed price per source.
    prices_by_product_id: dict[int, dict[str, Decimal]] = defaultdict(dict)
    model_price_by_product_id: dict[int, float] = {}

    pl_id: int | None = None

    if pf is not None:
        effective_city_id = region_id if region_id is not None else city_id_from_branch(pf.branch)
        allowed_provisor_sources = allowed_provisor_source_names_for_city_id(effective_city_id)

        # Optional: resolve which price list to use for model prices.
        # Only when explicit price_list_number is provided.
        if isinstance(price_list_number, str) and price_list_number.strip():
            pl = (
                db.execute(select(PriceList).where(PriceList.number == price_list_number.strip()))
                .scalars()
                .first()
            )
            if pl is not None and int(pl.price_format_id) == int(pf.id):
                pl_id = int(pl.id)

        if pl_id is not None:
            rows = (
                db.execute(select(CalculatedPrice).where(CalculatedPrice.price_list_id == pl_id))
                .scalars()
                .all()
            )
            for r in rows:
                try:
                    model_price_by_product_id[int(r.product_id)] = float(r.final_price)
                except Exception:
                    continue

        cfg_rows = (
            db.execute(
                select(CompetitorPrice)
                .where(CompetitorPrice.price_format_id == pf.id)
                .where(CompetitorPrice.product_id.is_(None))
            )
            .scalars()
            .all()
        )
        for cfg in cfg_rows:
            src = (cfg.source_name or "").strip()
            if not src:
                continue
            if allowed_provisor_sources is not None and src.startswith("provisor:") and src not in allowed_provisor_sources:
                continue
            coeff_by_source[src] = _as_decimal(cfg.coefficient) or Decimal("1")

        price_rows = (
            db.execute(
                select(CompetitorPrice)
                .where(CompetitorPrice.price_format_id == pf.id)
                .where(CompetitorPrice.product_id.is_not(None))
            )
            .scalars()
            .all()
        )
        for row in price_rows:
            if row.product_id is None:
                continue
            src = (row.source_name or "").strip()
            if allowed_provisor_sources is not None and src.startswith("provisor:") and src not in allowed_provisor_sources:
                continue
            sp = _as_decimal(row.source_price)
            if sp is None or sp <= 0:
                continue
            coeff = coeff_by_source.get(src, Decimal("1"))
            computed = sp * coeff
            pid = int(row.product_id)
            prev = prices_by_product_id[pid].get(src)
            if prev is None or computed < prev:
                prices_by_product_id[pid][src] = computed

    out: list[dict] = []
    for p, extra in products:
        by_source = prices_by_product_id.get(p.id, {})
        prices_sorted = sorted(by_source.values())
        top5 = [float(x) for x in prices_sorted[:5]]

        model_price = model_price_by_product_id.get(int(p.id))

        out.append(
            {
                "sku": p.code,
                "name": p.name,
                "stock": float(extra.stock) if extra is not None and extra.stock is not None else None,
                "manufacturer": (extra.manufacturer if extra is not None else "") or "",
                "costPrice": float(p.cost),
                "competitorPrices": top5,
                "modelPrice": model_price,
            }
        )

    return out
