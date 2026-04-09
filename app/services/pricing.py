from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select, delete
from sqlalchemy.orm import Session

from ..models import (
    Product,
    PriceFormat,
    MarkupRange,
    BendRange,
    UniversalList,
    ListItem,
    CompetitorPrice,
    PriceList,
    CalculatedPrice,
)
from .. import data
from .regions import allowed_provisor_source_names_for_city_id, city_id_from_branch


# MVP universal list types (RU labels used in UI/Excel).
# NOTE: We accept a couple of common synonyms for backward-compatibility.
LIST_TYPE_FIXED_PRICE = "Фиксированная цена"
LIST_TYPE_MIN_PRICE = "Минимальная цена"
LIST_TYPE_MAX_PRICE = "Максимальная цена"

LIST_TYPE_MIN_MARGIN = "Минимальная наценка"
LIST_TYPE_CRITICAL_MARGIN = "Критичка"
LIST_TYPE_MAX_MARGIN = "Максимальная наценка"


@dataclass(frozen=True)
class CompetitorResolved:
    competitor_price: Decimal | None
    applied_source: str


@dataclass(frozen=True)
class CompetitorResolvedMany:
    prices: list[tuple[Decimal, str]]  # (computed_price, source_name)


def _as_decimal(value: object, default: Decimal | None = None) -> Decimal | None:
    if value is None:
        return default
    try:
        return Decimal(str(value))
    except Exception:
        return default


def get_markup_percent_by_range(db: Session, price_format_id: int, cost: Decimal) -> Decimal:
    ranges = db.execute(
        select(MarkupRange)
        .where(MarkupRange.price_format_id == price_format_id)
        .order_by(MarkupRange.cost_from.asc())
    ).scalars().all()

    if not ranges:
        raise ValueError("Markup ranges are required")

    for r in ranges:
        cost_from = _as_decimal(r.cost_from, Decimal("0"))
        cost_to = _as_decimal(r.cost_to)
        if cost >= cost_from and (cost_to is None or cost <= cost_to):
            return _as_decimal(r.markup_percent, Decimal("0")) or Decimal("0")

    # если ничего не подошло — берём последний диапазон
    return _as_decimal(ranges[-1].markup_percent, Decimal("0")) or Decimal("0")


def get_bend_percent_by_price_range(
    db: Session,
    price_format_id: int,
    competitor_price: Decimal,
    *,
    fallback_percent: Decimal,
) -> Decimal:
    rows = db.execute(
        select(BendRange)
        .where(BendRange.price_format_id == price_format_id)
        .order_by(BendRange.price_from.asc())
    ).scalars().all()

    if not rows:
        return fallback_percent

    chosen: Decimal | None = None
    for r in rows:
        p_from = _as_decimal(r.price_from, Decimal("0")) or Decimal("0")
        if competitor_price >= p_from:
            chosen = _as_decimal(r.bend_percent, fallback_percent)
        else:
            break

    return chosen if chosen is not None else fallback_percent


def resolve_competitor_price(
    db: Session,
    price_format_id: int,
    product_id: int,
    *,
    allowed_provisor_sources: set[str] | None = None,
) -> CompetitorResolved:
    # Схема: competitors_prices хранит
    # - записи-настройки источника: product_id IS NULL, fields: source_name, coefficient
    # - записи цен: product_id == product_id, fields: source_name, source_price

    config_rows = db.execute(
        select(CompetitorPrice)
        .where(CompetitorPrice.price_format_id == price_format_id)
        .where(CompetitorPrice.product_id.is_(None))
    ).scalars().all()

    if not config_rows:
        return CompetitorResolved(None, "нет ПЛК")

    best: Decimal | None = None
    best_source = ""

    for cfg in config_rows:
        source_name = cfg.source_name
        if (
            allowed_provisor_sources is not None
            and isinstance(source_name, str)
            and source_name.startswith("provisor:")
            and source_name not in allowed_provisor_sources
        ):
            continue
        coefficient = _as_decimal(cfg.coefficient, Decimal("1")) or Decimal("1")

        source_price_raw = (
            db.execute(
                select(CompetitorPrice.source_price)
                .where(CompetitorPrice.price_format_id == price_format_id)
                .where(CompetitorPrice.product_id == product_id)
                .where(CompetitorPrice.source_name == source_name)
                .where(CompetitorPrice.source_price.is_not(None))
                .order_by(CompetitorPrice.source_price.asc())
                .limit(1)
            )
            .scalars()
            .first()
        )

        source_price = _as_decimal(source_price_raw)
        if source_price is None:
            continue

        computed = source_price * coefficient
        if best is None or computed < best:
            best = computed
            best_source = source_name

    if best is None:
        return CompetitorResolved(None, "нет цен ПЛК")

    return CompetitorResolved(best, best_source)


def resolve_competitor_prices(
    db: Session,
    price_format_id: int,
    product_id: int,
    *,
    allowed_provisor_sources: set[str] | None = None,
) -> CompetitorResolvedMany:
    config_rows = db.execute(
        select(CompetitorPrice)
        .where(CompetitorPrice.price_format_id == price_format_id)
        .where(CompetitorPrice.product_id.is_(None))
    ).scalars().all()

    if not config_rows:
        return CompetitorResolvedMany([])

    out: list[tuple[Decimal, str]] = []
    for cfg in config_rows:
        source_name = cfg.source_name
        if (
            allowed_provisor_sources is not None
            and isinstance(source_name, str)
            and source_name.startswith("provisor:")
            and source_name not in allowed_provisor_sources
        ):
            continue
        coefficient = _as_decimal(cfg.coefficient, Decimal("1")) or Decimal("1")

        source_price_raw = (
            db.execute(
                select(CompetitorPrice.source_price)
                .where(CompetitorPrice.price_format_id == price_format_id)
                .where(CompetitorPrice.product_id == product_id)
                .where(CompetitorPrice.source_name == source_name)
                .where(CompetitorPrice.source_price.is_not(None))
                .order_by(CompetitorPrice.source_price.asc())
                .limit(1)
            )
            .scalars()
            .first()
        )

        source_price = _as_decimal(source_price_raw)
        if source_price is None:
            continue

        out.append((source_price * coefficient, source_name))

    out.sort(key=lambda x: x[0])
    return CompetitorResolvedMany(out)


def _active_lists_query(db: Session, price_format_id: int, as_of: date):
    return (
        select(UniversalList)
        .where(UniversalList.status == "Активный")
        .where((UniversalList.price_format_id.is_(None)) | (UniversalList.price_format_id == price_format_id))
        .where((UniversalList.start_date.is_(None)) | (UniversalList.start_date <= as_of))
        .where((UniversalList.end_date.is_(None)) | (UniversalList.end_date >= as_of))
    )


def _find_item_value(
    db: Session, lists: list[UniversalList], product_id: int, list_type: str
) -> Decimal | None:
    list_ids = [l.id for l in lists if l.type == list_type]
    if not list_ids:
        return None

    row = db.execute(
        select(ListItem)
        .where(ListItem.universal_list_id.in_(list_ids))
        .where(ListItem.product_id == product_id)
        .limit(1)
    ).scalars().first()

    if not row:
        return None

    return _as_decimal(row.value)


def _find_item_value_any(
    db: Session,
    lists: list[UniversalList],
    product_id: int,
    list_types: list[str],
) -> Decimal | None:
    for t in list_types:
        v = _find_item_value(db, lists, product_id, t)
        if v is not None:
            return v
    return None


def calculate_price_for_product(
    *,
    db: Session,
    product: Product,
    price_format: PriceFormat,
    as_of: date,
    region_id: int | None = None,
) -> tuple[Decimal, dict]:
    cost = _as_decimal(product.cost, Decimal("0")) or Decimal("0")

    markup_percent = get_markup_percent_by_range(db, price_format.id, cost)

    # МДЦ (минимальная допустимая цена) — нижняя граница
    mdc = cost * (Decimal("1") + markup_percent)

    # For UI/debug only (legacy field name): base_price kept as МДЦ.
    base_price = mdc

    effective_city_id = region_id if region_id is not None else city_id_from_branch(price_format.branch)
    allowed_provisor_sources = allowed_provisor_source_names_for_city_id(effective_city_id)

    resolved_many = resolve_competitor_prices(
        db,
        price_format.id,
        product.id,
        allowed_provisor_sources=allowed_provisor_sources,
    )

    fallback_bend_percent = _as_decimal(price_format.progib, Decimal("0")) or Decimal("0")

    competitor_price_min: Decimal | None = resolved_many.prices[0][0] if resolved_many.prices else None
    competitor_source_min: str = resolved_many.prices[0][1] if resolved_many.prices else ""

    chosen_competitor: Decimal | None = None
    chosen_source: str = ""
    chosen_bend_percent: Decimal = fallback_bend_percent
    price_from_competitor: Decimal | None = None

    # По формуле: считаем только от минимальной цены конкурента (Ц1).
    # Если Ц1*(1-прогиб) < МДЦ — берём МДЦ.
    price = mdc
    reason = "mdc_floor"

    if competitor_price_min is not None:
        bend_percent = get_bend_percent_by_price_range(
            db,
            price_format.id,
            competitor_price_min,
            fallback_percent=fallback_bend_percent,
        )
        candidate = competitor_price_min * (Decimal("1") - bend_percent / Decimal("100"))
        if candidate >= mdc:
            chosen_competitor = competitor_price_min
            chosen_source = competitor_source_min
            chosen_bend_percent = bend_percent
            price_from_competitor = candidate
            price = candidate
            reason = "competitor_bend_c1"

    # Активные списки
    active_lists = db.execute(_active_lists_query(db, price_format.id, as_of)).scalars().all()

    # MVP constraints priority (deterministic):
    # 1) min/max margin (critical bounds)
    # 2) min/max price
    # 3) fixed price (overrides everything)
    # 4) rounding

    min_margin = _find_item_value_any(db, active_lists, product.id, [LIST_TYPE_MIN_MARGIN, LIST_TYPE_CRITICAL_MARGIN])
    if min_margin is not None:
        price = max(price, cost * (Decimal("1") + min_margin))
        reason = "min_margin_floor"

    max_margin = _find_item_value(db, active_lists, product.id, LIST_TYPE_MAX_MARGIN)
    if max_margin is not None:
        price = min(price, cost * (Decimal("1") + max_margin))
        reason = "max_margin_cap"

    min_price = _find_item_value(db, active_lists, product.id, LIST_TYPE_MIN_PRICE)
    if min_price is not None:
        price = max(price, min_price)
        reason = "min_price_floor"

    max_price = _find_item_value(db, active_lists, product.id, LIST_TYPE_MAX_PRICE)
    if max_price is not None:
        price = min(price, max_price)
        reason = "max_price_cap"

    fixed_price = _find_item_value(db, active_lists, product.id, LIST_TYPE_FIXED_PRICE)
    if fixed_price is not None:
        price = fixed_price
        reason = "fixed_price_list"

    # Округление
    price = price.quantize(Decimal("0.01"))

    # ЛП/ЗЛ/ПП
    zone = "no-data"
    deviation_pct: Decimal | None = None
    if competitor_price_min is not None and competitor_price_min != 0:
        deviation_pct = (price - competitor_price_min) / competitor_price_min
        if price < competitor_price_min:
            zone = "left"
        elif deviation_pct <= Decimal("0.03") and deviation_pct >= Decimal("0"):
            zone = "optimal"
        elif deviation_pct > Decimal("0.03"):
            zone = "right"

    debug = {
        "cost": cost,
        "markup_percent": markup_percent,
        "base_price": base_price,
        "competitor_price": competitor_price_min,
        "competitor_source": competitor_source_min or ("нет цен ПЛК" if competitor_price_min is None else ""),
        "bend_percent": chosen_bend_percent,
        "chosen_competitor_price": chosen_competitor,
        "chosen_competitor_source": chosen_source,
        "price_from_competitor": price_from_competitor,
        "final_price": price,
        "reason": reason,
        "zone": zone,
        "deviation_pct": deviation_pct,
    }

    return price, debug


def calculate_prices(
    *,
    db: Session,
    price_format_code: str,
    price_list_number: str,
    as_of: date,
    activation_date: date | None,
    user: str,
    region_id: int | None = None,
) -> int:
    pf = db.execute(select(PriceFormat).where(PriceFormat.code == price_format_code)).scalars().first()
    if not pf:
        # MVP: allow calculating on an empty DB by creating the price format from mock data.
        meta = next((x for x in data.PRICE_FORMATS if x.get("code") == price_format_code), None)
        pf = PriceFormat(
            code=price_format_code,
            name=(meta.get("name") if meta else None) or price_format_code,
            branch=(meta.get("branch") if meta else None),
        )

        defaults = data.PRICING_SETTINGS_BY_FORMAT.get(price_format_code) or data.PRICING_SETTINGS_BY_FORMAT.get(
            "ИПЛ_01_001"
        )
        if defaults and defaults.get("deflectionPercent") is not None:
            try:
                pf.progib = float(defaults["deflectionPercent"])
            except Exception:
                pass

        db.add(pf)
        db.flush()

    def _get_defaults() -> dict:
        return data.PRICING_SETTINGS_BY_FORMAT.get(price_format_code) or data.PRICING_SETTINGS_BY_FORMAT.get(
            "ИПЛ_01_001"
        ) or {}

    def _seed_markup_ranges(defaults: dict) -> None:
        rec = (defaults or {}).get("recommendedMarkups") or []
        for row in rec:
            try:
                cost_from = float(row.get("lowerBound"))
                cost_to = float(row.get("upperBound")) if row.get("upperBound") is not None else None
                mp = float(row.get("markupPercent")) / 100.0
            except Exception:
                continue

            db.add(
                MarkupRange(
                    price_format_id=pf.id,
                    cost_from=cost_from,
                    cost_to=cost_to,
                    markup_percent=mp,
                )
            )

    def _seed_bend_ranges(defaults: dict) -> None:
        bends = (defaults or {}).get("bendRanges") or []
        for row in bends:
            try:
                price_from = float(row.get("priceFrom"))
                bend_percent = float(row.get("bendPercent"))
            except Exception:
                continue

            db.add(
                BendRange(
                    price_format_id=pf.id,
                    price_from=price_from,
                    bend_percent=bend_percent,
                )
            )

    def _is_legacy_seeded_markup(ranges: list[MarkupRange]) -> bool:
        # Detect old placeholder defaults that were used earlier in the MVP.
        # If ranges match this pattern, we can safely migrate them to current defaults.
        expected = [
            (Decimal("0"), Decimal("49.99"), Decimal("0.1")),
            (Decimal("50"), Decimal("99.99"), Decimal("0.08")),
            (Decimal("100"), Decimal("499.99"), Decimal("0.05")),
            (Decimal("500"), Decimal("999.99"), Decimal("0.04")),
            (Decimal("1000"), Decimal("2999.99"), Decimal("0.03")),
            (Decimal("3000"), Decimal("99999999"), Decimal("0.01")),
        ]

        if len(ranges) != len(expected):
            return False

        for r, (cf, ct, mp) in zip(sorted(ranges, key=lambda x: float(x.cost_from)), expected):
            cost_from = _as_decimal(r.cost_from, Decimal("0")) or Decimal("0")
            cost_to = _as_decimal(r.cost_to, Decimal("0")) or Decimal("0")
            markup = _as_decimal(r.markup_percent, Decimal("0")) or Decimal("0")

            if cost_from != cf or cost_to != ct or markup != mp:
                return False

        return True

    defaults = _get_defaults()

    # Ensure markup ranges exist (seed from defaults if needed)
    ranges = db.execute(
        select(MarkupRange).where(MarkupRange.price_format_id == pf.id).order_by(MarkupRange.cost_from.asc())
    ).scalars().all()
    if not ranges:
        _seed_markup_ranges(defaults)
        db.flush()
    elif _is_legacy_seeded_markup(ranges):
        # Migrate legacy placeholder defaults to current defaults.
        db.execute(delete(MarkupRange).where(MarkupRange.price_format_id == pf.id))
        _seed_markup_ranges(defaults)
        db.flush()

        # Also migrate fallback progib (used only when bend table is empty).
        try:
            legacy_progib = _as_decimal(pf.progib, Decimal("0")) or Decimal("0")
            new_progib = _as_decimal((defaults or {}).get("deflectionPercent"), Decimal("0")) or Decimal("0")
            if legacy_progib == Decimal("5") and new_progib != Decimal("0"):
                pf.progib = float(new_progib)
                db.flush()
        except Exception:
            pass

    # Ensure bend ranges exist (seed from defaults if needed)
    bend_rows = db.execute(
        select(BendRange).where(BendRange.price_format_id == pf.id).order_by(BendRange.price_from.asc())
    ).scalars().all()
    if not bend_rows:
        _seed_bend_ranges(defaults)
        db.flush()

    # Safety: if still no ranges, fail with clear message.
    ranges = db.execute(select(MarkupRange).where(MarkupRange.price_format_id == pf.id)).scalars().all()
    if not ranges:
        raise ValueError("Markup ranges are required")

    pl = db.execute(select(PriceList).where(PriceList.number == price_list_number)).scalars().first()
    if not pl:
        pl = PriceList(
            number=price_list_number,
            price_format_id=pf.id,
            activation_date=activation_date,
            user=user,
            status="Активен" if activation_date else "Черновик",
        )
        db.add(pl)
        db.flush()

    products = db.execute(select(Product)).scalars().all()
    if not products:
        # MVP: allow creating a price list before importing products.
        db.commit()
        return 0

    # upsert calculated_prices
    count = 0
    for p in products:
        price, debug = calculate_price_for_product(
            db=db,
            product=p,
            price_format=pf,
            as_of=as_of,
            region_id=region_id,
        )

        existing = db.execute(
            select(CalculatedPrice)
            .where(CalculatedPrice.price_list_id == pl.id)
            .where(CalculatedPrice.product_id == p.id)
        ).scalars().first()

        cp = existing or CalculatedPrice(price_list_id=pl.id, product_id=p.id)
        cp.cost = float(debug["cost"])
        cp.base_price = float(debug["base_price"])
        cp.competitor_price = float(debug["competitor_price"]) if debug["competitor_price"] is not None else None
        cp.price_from_competitor = (
            float(debug["price_from_competitor"]) if debug["price_from_competitor"] is not None else None
        )
        cp.final_price = float(price)
        cp.applied_reason = str(debug["reason"])
        cp.zone = str(debug["zone"])

        if existing is None:
            db.add(cp)

        count += 1

    db.commit()
    return count
