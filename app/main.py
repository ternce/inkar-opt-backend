from __future__ import annotations

from datetime import date, datetime
import re

from fastapi import Body, Depends, FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
import httpx
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session
import io
import csv
from pathlib import Path

from .config import get_settings
from . import data
from .db import init_db
from .deps import get_db
from .models import (
    CalculatedPrice,
    CompetitorPrice,
    ListItem,
    MarkupRange,
    BendRange,
    PriceFormat,
    PriceList,
    Product,
    UniversalList,
)
from .schemas import (
    CalculatePricesRequest,
    CalculatePricesResponse,
    CreateUniversalListRequest,
    CreateUniversalListResponse,
    UploadExcelResponse,
)
from .services.excel_import import import_excel
from .services.pricing import resolve_competitor_price, calculate_prices
from .services.provisor import ProvisorAuthError, get_prices_by_filial_id
from .services.competitor_persist import persist_phcenter_report, persist_provisor_prices
from .services.products_excel_import import import_products_excel
from .services.products_view import get_products_with_competitor_top5


app = FastAPI(title="aptekaopt-backend", version="0.1.0")

settings = get_settings()

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_allow_origins if settings.environment != "dev" else ["*"],
    allow_credentials=True,
    allow_methods=["*"] ,
    allow_headers=["*"] ,
)


@app.on_event("startup")
def _startup() -> None:
    try:
        init_db()
    except Exception:
        # In production deployments (e.g., Railway) the database might be configured
        # after the first deploy or might be temporarily unavailable.
        # We prefer the service to come up (serve UI + mock data) and log the error.
        import traceback

        traceback.print_exc()
        if settings.environment != "prod":
            raise


def _fmt_dt(dt: datetime | None) -> str:
    if not dt:
        return ""
    return dt.strftime("%d.%m.%Y %H:%M")


def _fmt_d(d: date | None) -> str:
    if not d:
        return ""
    return d.strftime("%d.%m.%Y")


def _frontend_dist_dir() -> Path | None:
    # Optionally override in Railway via FRONTEND_DIST.
    # Default is repoRoot/front/dist (works in our Docker build).
    import os

    override = os.getenv("FRONTEND_DIST")
    if override:
        p = Path(override).resolve()
        return p if p.exists() else None

    repo_root = Path(__file__).resolve().parents[2]
    dist = repo_root / "front" / "dist"
    return dist if dist.exists() else None


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/api/ph-center/prices-analysis")
async def ph_center_prices_analysis(
    region: int = Query(..., ge=1),
    price_mode: int = Query(0, ge=0),
    distributors: str = Query(..., min_length=1),
    persist: bool = Query(False),
    persist_only: bool = Query(False),
    format_code: str | None = Query(None),
    db: Session = Depends(get_db),
):
    """Proxy to ph.center to avoid browser CORS/auth issues.

    Calls: /api/Report/PricesAnalysis?region=..&price_mode=..&distributors=..
    """

    base = settings.phcenter_base_url.rstrip("/")
    url = f"{base}/api/Report/PricesAnalysis"

    headers: dict[str, str] = {}
    token_raw = (settings.phcenter_token or "").strip()
    if not token_raw:
        raise HTTPException(status_code=500, detail="PHCENTER_TOKEN is not configured")

    # Accept both forms in env:
    # - token only:        PHCENTER_TOKEN=abc123
    # - full header value: PHCENTER_TOKEN=Bearer abc123
    token = token_raw
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        raise HTTPException(status_code=500, detail="PHCENTER_TOKEN is not configured")

    headers["Authorization"] = f"Bearer {token}"

    distributors_s = distributors.strip()
    if not distributors_s:
        raise HTTPException(status_code=400, detail="distributors is required")

    # Accept comma-separated list of distributor codes.
    parts = [p.strip() for p in distributors_s.split(",") if p.strip()]
    if not parts:
        raise HTTPException(status_code=400, detail="distributors is required")

    parsed: list[int] = []
    for p in parts:
        try:
            n = int(p)
        except Exception:
            raise HTTPException(status_code=400, detail=f"invalid distributor code: {p}")
        if n <= 0:
            raise HTTPException(status_code=400, detail=f"invalid distributor code: {p}")
        parsed.append(n)

    # Normalize (dedupe, preserve order)
    uniq: list[int] = []
    seen: set[int] = set()
    for n in parsed:
        if n in seen:
            continue
        seen.add(n)
        uniq.append(n)

    distributors_param = ",".join(str(n) for n in uniq)

    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            res = await client.get(
                url,
                params={
                    "region": region,
                    "price_mode": price_mode,
                    "distributors": distributors_param,
                },
                headers=headers,
            )
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"ph.center request failed: {e}")

    if res.status_code in (401, 403):
        # Auth errors should be visible to UI as-is.
        raise HTTPException(status_code=401, detail={"status": res.status_code, "body": res.text})

    if res.status_code >= 400:
        detail = None
        try:
            detail = res.json()
        except Exception:
            detail = res.text
        raise HTTPException(status_code=502, detail={"status": res.status_code, "body": detail})

    try:
        payload = res.json()
    except Exception:
        raise HTTPException(status_code=502, detail="ph.center returned non-JSON response")

    if persist:
        if not isinstance(format_code, str) or not format_code.strip():
            raise HTTPException(status_code=400, detail="format_code is required when persist=1")
        try:
            stats = persist_phcenter_report(
                db=db,
                price_format_code=format_code.strip(),
                report=payload if isinstance(payload, dict) else {},
                distributor_codes=uniq,
            )
            if isinstance(payload, dict):
                payload["_persist"] = {"ok": True, **stats.to_dict()}
        except Exception as e:
            # Do not break UI rendering if persisting fails.
            if isinstance(payload, dict):
                payload["_persist"] = {"ok": False, "error": str(e)}

    if persist and persist_only:
        # minimal response for background sync
        if isinstance(payload, dict) and isinstance(payload.get("_persist"), dict):
            return {"_persist": payload["_persist"]}
        return {"_persist": {"ok": False, "error": "persist_only: missing persist result"}}

    return payload


@app.get("/api/provisor/prices")
async def provisor_prices(
    filialId: int = Query(..., ge=1),
    persist: bool = Query(False),
    persist_only: bool = Query(False),
    format_code: str | None = Query(None),
    db: Session = Depends(get_db),
):
    """Proxy to api.provisor.kz with server-side auth.

    Calls: /Price/GetByFilialId?filialId=..

    Auth is performed using PROVISOR_LOGIN/PROVISOR_PASSWORD env vars.
    Tokens are cached in-memory and refreshed when needed.
    """

    try:
        base = settings.provisor_base_url.rstrip("/")
        items = await get_prices_by_filial_id(
            base_url=base,
            login=settings.provisor_login,
            password=settings.provisor_password,
            filial_id=filialId,
        )

        if persist:
            if not isinstance(format_code, str) or not format_code.strip():
                raise HTTPException(status_code=400, detail="format_code is required when persist=1")
            try:
                stats = persist_provisor_prices(
                    db=db,
                    price_format_code=format_code.strip(),
                    filial_id=filialId,
                    items=[x for x in items if isinstance(x, dict)],
                )
                if persist_only:
                    return {"_persist": {"ok": True, **stats.to_dict()}}
                return {"items": items, "_persist": {"ok": True, **stats.to_dict()}}
            except Exception as e:
                if persist_only:
                    return {"_persist": {"ok": False, "error": str(e)}}
                return {"items": items, "_persist": {"ok": False, "error": str(e)}}

        return items
    except ProvisorAuthError as e:
        msg = str(e)
        if "not configured" in msg:
            raise HTTPException(status_code=500, detail=msg)
        raise HTTPException(status_code=502, detail=msg)
    except httpx.ReadTimeout:
        raise HTTPException(status_code=504, detail=f"Provisor timeout for filialId={filialId}")
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"Provisor request failed: {e}")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/dashboard")
def get_dashboard():
    # No mock dashboard in MVP: return empty scaffold.
    return {
        "priceFormats": [],
        "recentPriceLists": [],
        "assignments": [],
        "activeLists": [],
        "contractors": [],
    }


@app.get("/api/price-formats")
def get_price_formats(db: Session = Depends(get_db)):
    rows = db.execute(select(PriceFormat).order_by(PriceFormat.code.asc())).scalars().all()
    if not rows:
        return []
    return [{"name": x.name, "code": x.code, "branch": x.branch} for x in rows]


def _suggest_price_format_code(name: str) -> str:
    # Keep codes human-friendly and stable; allow cyrillic.
    s = (name or "").strip()
    if not s:
        return f"PF_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}"

    s = re.sub(r"\s+", "_", s)
    # Allow: letters/digits/underscore/dash + cyrillic.
    s = re.sub(r"[^0-9A-Za-z_\-А-Яа-яЁё]", "_", s)
    s = re.sub(r"_+", "_", s).strip("_")
    return s or f"PF_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}"


def _ensure_unique_price_format_code(db: Session, base_code: str) -> str:
    base = (base_code or "").strip() or f"PF_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}"
    # leave room for suffix
    base = base[:60]

    code = base
    i = 1
    while db.execute(select(PriceFormat.id).where(PriceFormat.code == code)).first() is not None:
        i += 1
        suffix = f"_{i}"
        code = (base[: max(1, 64 - len(suffix))] + suffix)[:64]
    return code


@app.post("/api/price-formats")
def create_price_format(payload: dict = Body(...), db: Session = Depends(get_db)):
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        raise HTTPException(status_code=400, detail="name is required")

    name_s = name.strip()

    raw_code = payload.get("code")
    if isinstance(raw_code, str) and raw_code.strip():
        base_code = _suggest_price_format_code(raw_code.strip())
    else:
        base_code = _suggest_price_format_code(name_s)

    code = _ensure_unique_price_format_code(db, base_code)

    branch = payload.get("branch")
    branch_s = branch.strip() if isinstance(branch, str) else ""

    pf = PriceFormat(code=code, name=name_s, branch=branch_s)
    db.add(pf)
    db.commit()
    return {"name": pf.name, "code": pf.code, "branch": pf.branch}


@app.get("/api/price-lists")
def get_price_lists(
    format_code: str | None = None,
    status: str | None = None,
    branch: str | None = None,
    db: Session = Depends(get_db),
):
    stmt = (
        select(PriceList, PriceFormat)
        .join(PriceFormat, PriceFormat.id == PriceList.price_format_id)
        .order_by(PriceList.created_at.desc())
    )

    if format_code:
        stmt = stmt.where(PriceFormat.code == format_code)
    if status and status != "Все":
        stmt = stmt.where(PriceList.status == status)
    if branch and branch != "Все":
        stmt = stmt.where(PriceFormat.branch == branch)

    rows = db.execute(stmt).all()
    if not rows:
        return []

    return [
        {
            "date": _fmt_dt(pl.created_at),
            "number": pl.number,
            "format": pf.code,
            "activationDate": _fmt_d(pl.activation_date),
            "user": pl.user,
            "status": pl.status,
            "branch": pf.branch,
        }
        for (pl, pf) in rows
    ]


@app.get("/api/price-lists/{price_list_id}/analysis")
def get_price_list_analysis(price_list_id: str, db: Session = Depends(get_db)):
    pl_pf = db.execute(
        select(PriceList, PriceFormat)
        .join(PriceFormat, PriceFormat.id == PriceList.price_format_id)
        .where(PriceList.number == price_list_id)
    ).first()

    if not pl_pf:
        raise HTTPException(status_code=404, detail="price list not found")

    pl, pf = pl_pf

    calc_rows = db.execute(
        select(CalculatedPrice, Product)
        .join(Product, Product.id == CalculatedPrice.product_id)
        .where(CalculatedPrice.price_list_id == pl.id)
        .order_by(Product.name.asc())
    ).all()

    if not calc_rows:
        return {
            "id": price_list_id,
            "meta": {
                "date": _fmt_dt(pl.created_at),
                "number": pl.number,
                "format": pf.code,
                "activationDate": _fmt_d(pl.activation_date),
                "user": pl.user,
                "status": pl.status,
                "branch": pf.branch,
            },
            "distribution": [
                {"name": "Левое плечо", "value": 0, "fill": "#EF4444"},
                {"name": "Зона логичности", "value": 0, "fill": "#10B981"},
                {"name": "Правое плечо", "value": 0, "fill": "#F59E0B"},
            ],
            "products": [],
        }

    def _zone_name(z: str) -> str:
        if z == "left":
            return "Левое плечо"
        if z == "optimal":
            return "Зона логичности"
        if z == "right":
            return "Правое плечо"
        return "Не пересекаемый сегмент"

    zone_counts = {"left": 0, "optimal": 0, "right": 0, "no-data": 0}
    products: list[dict] = []
    for cp, product in calc_rows:
        resolved = resolve_competitor_price(db, pf.id, product.id)
        competitor_price = float(resolved.competitor_price) if resolved.competitor_price is not None else None
        deviation = None
        if competitor_price not in (None, 0):
            deviation = (float(cp.final_price) - competitor_price) / competitor_price * 100

        zone = cp.zone or "no-data"
        if zone not in zone_counts:
            zone = "no-data"
        zone_counts[zone] += 1

        products.append(
            {
                "product": product.name,
                "price": float(cp.final_price),
                "cost": float(cp.cost),
                "competitorPrice": competitor_price,
                "deviation": deviation,
                "source": resolved.applied_source if competitor_price is not None else "Наценка по ЦФ",
                "zone": zone,
            }
        )

    distribution = [
        {"name": _zone_name("left"), "value": zone_counts["left"], "fill": "#EF4444"},
        {"name": _zone_name("optimal"), "value": zone_counts["optimal"], "fill": "#10B981"},
        {"name": _zone_name("right"), "value": zone_counts["right"], "fill": "#F59E0B"},
        {"name": _zone_name("no-data"), "value": zone_counts["no-data"], "fill": "#6B7280"},
    ]

    return {
        "id": price_list_id,
        "meta": {
            "date": _fmt_dt(pl.created_at),
            "number": pl.number,
            "format": pf.code,
            "activationDate": _fmt_d(pl.activation_date),
            "user": pl.user,
            "status": pl.status,
            "branch": pf.branch,
        },
        "distribution": distribution,
        "products": products,
    }


@app.get("/api/competitors")
def get_competitors_available():
    return data.COMPETITORS_AVAILABLE


@app.get("/api/price-formats/{format_code}/competitors")
def get_competitors_assigned(format_code: str):
    assigned_ids = data.COMPETITORS_ASSIGNED_BY_FORMAT.get(format_code, [])
    assigned = [x for x in data.COMPETITORS_AVAILABLE if x["id"] in assigned_ids]
    return {"format": format_code, "assigned": assigned, "assignedIds": assigned_ids}


@app.post("/api/price-formats/{format_code}/competitors")
def set_competitors_assigned(format_code: str, payload: dict, db: Session = Depends(get_db)):
    ids = payload.get("assignedIds")
    if not isinstance(ids, list) or not all(isinstance(x, int) for x in ids):
        raise HTTPException(status_code=400, detail="assignedIds must be list[int]")
    data.COMPETITORS_ASSIGNED_BY_FORMAT[format_code] = ids

    # Persist selection to DB so pricing uses the selected sources.
    # We map competitor.id -> competitor.name as source_name.
    pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code)).scalars().first()
    if pf is None:
        pf = PriceFormat(code=format_code, name=format_code)
        db.add(pf)
        db.flush()

    selected = [x for x in data.COMPETITORS_AVAILABLE if x.get("id") in ids]
    selected_source_names = {str(x.get("name") or "").strip() for x in selected if str(x.get("name") or "").strip()}

    # Delete configs that are no longer selected
    existing_cfg = db.execute(
        select(CompetitorPrice)
        .where(CompetitorPrice.price_format_id == pf.id)
        .where(CompetitorPrice.product_id.is_(None))
    ).scalars().all()

    for row in existing_cfg:
        if (row.source_name or "") not in selected_source_names:
            db.delete(row)

    # Upsert selected configs
    for comp in selected:
        source_name = str(comp.get("name") or "").strip()
        if not source_name:
            continue

        coeff = comp.get("coefficient")
        coefficient = float(coeff) if isinstance(coeff, (int, float)) else 1.0
        supplier = str(comp.get("supplier") or "").strip() or None

        cfg = db.execute(
            select(CompetitorPrice)
            .where(CompetitorPrice.price_format_id == pf.id)
            .where(CompetitorPrice.product_id.is_(None))
            .where(CompetitorPrice.source_name == source_name)
        ).scalars().first()

        if cfg is None:
            cfg = CompetitorPrice(
                price_format_id=pf.id,
                product_id=None,
                source_name=source_name,
                coefficient=coefficient,
            )
            db.add(cfg)

        cfg.coefficient = coefficient
        cfg.supplier = supplier

    db.commit()
    return {"format": format_code, "assignedIds": ids}


@app.get("/api/price-formats/{format_code}/lists")
def get_lists_for_format(format_code: str):
    return data.LISTS_BY_FORMAT.get(format_code, [])


@app.get("/api/price-formats/{format_code}/counterparties")
def get_counterparties_for_format(format_code: str):
    return data.COUNTERPARTIES_BY_FORMAT.get(format_code, [])


@app.get("/api/price-formats/{format_code}/settings")
def get_settings_for_format(format_code: str, db: Session = Depends(get_db)):
    pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code)).scalars().first()
    if not pf:
        return data.PRICING_SETTINGS_BY_FORMAT.get(format_code) or data.PRICING_SETTINGS_BY_FORMAT.get(
            "ИПЛ_01_001"
        )

    ranges = db.execute(
        select(MarkupRange)
        .where(MarkupRange.price_format_id == pf.id)
        .order_by(MarkupRange.cost_from.asc())
    ).scalars().all()

    bend_rows = db.execute(
        select(BendRange)
        .where(BendRange.price_format_id == pf.id)
        .order_by(BendRange.price_from.asc())
    ).scalars().all()

    return {
        "name": pf.name,
        "branch": pf.branch,
        "pricingRule": pf.pricing_rule or "",
        "deflectionPercent": float(pf.progib or 0),
        "includeVAT": True,
        "useMinCompetitor": True,
        "considerStock": False,
        "recommendedMarkups": [
            {
                "id": idx + 1,
                "lowerBound": float(r.cost_from),
                "upperBound": float(r.cost_to) if r.cost_to is not None else 99999999,
                "markupPercent": float(r.markup_percent) * 100,
            }
            for idx, r in enumerate(ranges)
        ],
        "bendRanges": [
            {
                "id": idx + 1,
                "priceFrom": float(r.price_from),
                "bendPercent": float(r.bend_percent),
            }
            for idx, r in enumerate(bend_rows)
        ],
    }


@app.put("/api/price-formats/{format_code}/settings")
def put_settings_for_format(format_code: str, payload: dict = Body(...), db: Session = Depends(get_db)):
    pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code)).scalars().first()
    if pf is None:
        pf = PriceFormat(code=format_code, name=payload.get("name") or format_code)
        db.add(pf)
        db.flush()

    if isinstance(payload.get("name"), str) and payload.get("name").strip():
        pf.name = payload.get("name").strip()

    if isinstance(payload.get("branch"), str):
        pf.branch = payload["branch"]
    if isinstance(payload.get("pricingRule"), str):
        pf.pricing_rule = payload["pricingRule"]

    deflection = payload.get("deflectionPercent")
    if deflection is not None:
        try:
            pf.progib = float(deflection)
        except Exception:
            pass

    # Replace markup ranges
    rec = payload.get("recommendedMarkups")
    if isinstance(rec, list):
        db.execute(delete(MarkupRange).where(MarkupRange.price_format_id == pf.id))
        for row in rec:
            if not isinstance(row, dict):
                continue
            lb = row.get("lowerBound")
            ub = row.get("upperBound")
            mp = row.get("markupPercent")
            try:
                lb_f = float(lb)
                ub_f = float(ub) if ub is not None else None
                mp_f = float(mp)
            except Exception:
                continue

            db.add(
                MarkupRange(
                    price_format_id=pf.id,
                    cost_from=lb_f,
                    cost_to=ub_f,
                    markup_percent=mp_f / 100.0,
                )
            )

    # Replace bend ranges (step table by competitor price)
    bends = payload.get("bendRanges")
    if isinstance(bends, list):
        db.execute(delete(BendRange).where(BendRange.price_format_id == pf.id))
        for row in bends:
            if not isinstance(row, dict):
                continue
            pf_raw = row.get("priceFrom")
            bp_raw = row.get("bendPercent")
            try:
                pf_f = float(pf_raw)
                bp_f = float(bp_raw)
            except Exception:
                continue

            db.add(
                BendRange(
                    price_format_id=pf.id,
                    price_from=pf_f,
                    bend_percent=bp_f,
                )
            )

    db.commit()
    return get_settings_for_format(format_code=format_code, db=db)


@app.post("/upload-excel", response_model=UploadExcelResponse)
async def upload_excel(file: UploadFile = File(...), db: Session = Depends(get_db)):
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="empty file")

    try:
        counts = import_excel(db=db, content=content)
        return UploadExcelResponse(**counts)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/upload-excel", response_model=UploadExcelResponse)
async def upload_excel_api(file: UploadFile = File(...), db: Session = Depends(get_db)):
    return await upload_excel(file=file, db=db)


@app.post("/api/products/upload-excel")
async def upload_products_excel(file: UploadFile = File(...), db: Session = Depends(get_db)):
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="empty file")

    try:
        items, stats = import_products_excel(db=db, content=content)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Excel import failed: {e}")

    return {"stats": stats, "items": items}


@app.get("/api/products/with-competitor-prices")
def products_with_competitor_prices(
    format_code: str | None = Query(None),
    price_list_number: str | None = Query(None),
    region: int | None = Query(None, ge=1),
    db: Session = Depends(get_db),
):
    return get_products_with_competitor_top5(
        db=db,
        price_format_code=format_code,
        price_list_number=price_list_number,
        region_id=region,
    )


@app.post("/calculate-prices", response_model=CalculatePricesResponse)
def calculate_prices_endpoint(payload: CalculatePricesRequest, db: Session = Depends(get_db)):
    as_of = payload.activation_date or date.today()
    price_list_number = payload.price_list_number or f"{payload.price_format_code}_{as_of.isoformat()}"

    try:
        count = calculate_prices(
            db=db,
            price_format_code=payload.price_format_code,
            price_list_number=price_list_number,
            as_of=as_of,
            activation_date=payload.activation_date,
            user=payload.user,
            region_id=payload.region,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if count == 0:
        # Most common reason in a fresh environment: products not imported yet.
        raise HTTPException(
            status_code=400,
            detail="Нет товаров для расчёта. Сначала загрузите Excel с товарами (код/наименование/себестоимость) через /api/upload-excel.",
        )

    return CalculatePricesResponse(price_list_number=price_list_number, calculated_count=count)


@app.post("/api/calculate-prices", response_model=CalculatePricesResponse)
def calculate_prices_api(payload: CalculatePricesRequest, db: Session = Depends(get_db)):
    return calculate_prices_endpoint(payload=payload, db=db)


@app.post("/api/generate-price-list")
def generate_price_list(payload: dict = Body(...), db: Session = Depends(get_db)):
    price_format_code = payload.get("price_format_code") or payload.get("format_code")
    if not isinstance(price_format_code, str) or not price_format_code.strip():
        raise HTTPException(status_code=400, detail="price_format_code is required")
    price_format_code = price_format_code.strip()

    activation_date = None
    raw_activation = payload.get("activation_date")
    if isinstance(raw_activation, str) and raw_activation.strip():
        try:
            activation_date = date.fromisoformat(raw_activation.strip())
        except Exception:
            raise HTTPException(status_code=400, detail="activation_date must be ISO date (YYYY-MM-DD)")

    as_of = activation_date or date.today()
    price_list_number = payload.get("price_list_number")
    if not isinstance(price_list_number, str) or not price_list_number.strip():
        price_list_number = f"{price_format_code}_{as_of.isoformat()}"
    user = payload.get("user")
    user_s = user.strip() if isinstance(user, str) else ""

    region_id = None
    raw_region = payload.get("region")
    if raw_region is not None:
        try:
            region_id = int(raw_region)
        except Exception:
            raise HTTPException(status_code=400, detail="region must be int")
        if region_id <= 0:
            raise HTTPException(status_code=400, detail="region must be >= 1")

    try:
        calculated_count = calculate_prices(
            db=db,
            price_format_code=price_format_code,
            price_list_number=price_list_number,
            as_of=as_of,
            activation_date=activation_date,
            user=user_s,
            region_id=region_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if calculated_count == 0:
        raise HTTPException(
            status_code=400,
            detail="Нет товаров для расчёта. Сначала загрузите Excel с товарами (код/наименование/себестоимость) через /api/upload-excel.",
        )

    pl = db.execute(select(PriceList).where(PriceList.number == price_list_number)).scalars().first()
    if not pl:
        raise HTTPException(status_code=500, detail="price list was not created")

    items_rows = db.execute(
        select(CalculatedPrice, Product)
        .join(Product, Product.id == CalculatedPrice.product_id)
        .where(CalculatedPrice.price_list_id == pl.id)
        .order_by(Product.name.asc())
    ).all()

    items = [
        {
            "sku": p.code,
            "name": p.name,
            "price": float(cp.final_price),
            "cost": float(cp.cost),
            "competitorPrice": float(cp.competitor_price) if cp.competitor_price is not None else None,
            "zone": cp.zone,
        }
        for (cp, p) in items_rows
    ]

    stats = {
        "lp": sum(1 for x in items if x.get("competitorPrice") is not None and x.get("zone") == "left"),
        "zl": sum(1 for x in items if x.get("competitorPrice") is not None and x.get("zone") == "optimal"),
        "pp": sum(1 for x in items if x.get("competitorPrice") is not None and x.get("zone") == "right"),
        "no_mck": sum(1 for x in items if x.get("competitorPrice") is None),
    }

    return {
        "price_list_id": price_list_number,
        "calculated_count": calculated_count,
        "items": items,
        "stats": stats,
    }


@app.get("/competitor-prices")
def competitor_prices(
    price_format_code: str = Query(...),
    product_code: str | None = Query(None),
    db: Session = Depends(get_db),
):
    pf = db.execute(select(PriceFormat).where(PriceFormat.code == price_format_code)).scalars().first()
    if not pf:
        raise HTTPException(status_code=404, detail="price format not found")

    stmt = select(Product.code, CompetitorPrice).join(
        Product, Product.id == CompetitorPrice.product_id, isouter=True
    ).where(CompetitorPrice.price_format_id == pf.id)

    if product_code:
        stmt = stmt.where(Product.code == product_code)

    rows = db.execute(stmt).all()
    return [
        {
            "product_code": code,
            "source_name": cp.source_name,
            "supplier": cp.supplier,
            "coefficient": float(cp.coefficient or 1.0),
            "source_price": float(cp.source_price) if cp.source_price is not None else None,
            "price_date": cp.price_date,
        }
        for (code, cp) in rows
    ]


@app.get("/price-list")
def get_price_list(price_list_number: str = Query(...), db: Session = Depends(get_db)):
    pl = db.execute(select(PriceList).where(PriceList.number == price_list_number)).scalars().first()
    if not pl:
        raise HTTPException(status_code=404, detail="price list not found")

    rows = db.execute(
        select(CalculatedPrice, Product)
        .join(Product, Product.id == CalculatedPrice.product_id)
        .where(CalculatedPrice.price_list_id == pl.id)
        .order_by(Product.name.asc())
    ).all()

    return [
        {
            "product": p.name,
            "price": float(cp.final_price),
            "cost": float(cp.cost),
            "zone": cp.zone,
        }
        for (cp, p) in rows
    ]


@app.get("/analytics")
def analytics(price_list_number: str = Query(...), db: Session = Depends(get_db)):
    # reuse analysis response shape for now
    return get_price_list_analysis(price_list_id=price_list_number, db=db)


@app.get("/api/universal-lists")
def get_universal_lists(db: Session = Depends(get_db)):
    rows = db.execute(select(UniversalList).order_by(UniversalList.created_at.desc())).scalars().all()
    if not rows:
        # Заглушка: отдаём как в текущем UI
        return [
            {
                "id": 1,
                "name": "Прямые контракты",
                "type": "Фикс цена",
                "status": "Активен",
                "period": "01.03.2026 - 31.03.2026",
                "itemsCount": 0,
            },
            {
                "id": 2,
                "name": "Ограничения сверху",
                "type": "Макс. наценка",
                "status": "Неактивен",
                "period": "01.01.2026 - 01.01.2027",
                "itemsCount": 0,
            },
        ]

    counts = dict(
        db.execute(
            select(ListItem.universal_list_id, func.count(ListItem.id))
            .group_by(ListItem.universal_list_id)
        ).all()
    )

    def _map_status(s: str) -> str:
        s_l = (s or "").strip().lower()
        if s_l.startswith("актив"):
            return "Активен"
        if s_l.startswith("черн"):
            return "Черновик"
        return "Неактивен"

    return [
        {
            "id": ul.id,
            "name": ul.name,
            "type": ul.type,
            "status": _map_status(ul.status),
            "period": f"{_fmt_d(ul.start_date)} - {_fmt_d(ul.end_date)}".strip(),
            "itemsCount": int(counts.get(ul.id, 0)),
        }
        for ul in rows
    ]


@app.post("/api/universal-lists", response_model=CreateUniversalListResponse)
def create_universal_list(payload: CreateUniversalListRequest = Body(...), db: Session = Depends(get_db)):
    price_format_id: int | None = None
    if payload.price_format_code:
        pf = (
            db.execute(select(PriceFormat).where(PriceFormat.code == payload.price_format_code))
            .scalars()
            .first()
        )
        if not pf:
            raise HTTPException(status_code=404, detail="price format not found")
        price_format_id = pf.id

    ul = UniversalList(
        code=None,
        name=payload.name.strip(),
        status=payload.status.strip(),
        type=payload.type.strip(),
        start_date=payload.start_date,
        end_date=payload.end_date,
        price_format_id=price_format_id,
    )

    db.add(ul)
    db.flush()  # получаем ul.id

    if not ul.code:
        ul.code = f"UL_{ul.id:06d}"

    db.commit()
    return CreateUniversalListResponse(id=ul.id)


@app.delete("/api/universal-lists/{list_id}")
def delete_universal_list(list_id: int, db: Session = Depends(get_db)):
    ul = db.execute(select(UniversalList).where(UniversalList.id == list_id)).scalars().first()
    if not ul:
        raise HTTPException(status_code=404, detail="list not found")

    db.execute(delete(ListItem).where(ListItem.universal_list_id == ul.id))
    db.execute(delete(UniversalList).where(UniversalList.id == ul.id))
    db.commit()
    return {"status": "ok"}


@app.get("/api/universal-lists/{list_id}")
def get_universal_list_details(list_id: int, db: Session = Depends(get_db)):
    ul = db.execute(select(UniversalList).where(UniversalList.id == list_id)).scalars().first()
    if not ul:
        raise HTTPException(status_code=404, detail="list not found")

    items = db.execute(
        select(ListItem, Product)
        .join(Product, Product.id == ListItem.product_id)
        .where(ListItem.universal_list_id == ul.id)
        .order_by(Product.name.asc())
    ).all()

    status_l = (ul.status or "").strip().lower()
    status_ui = "Активен" if status_l.startswith("актив") else "Неактивен"

    return {
        "id": ul.id,
        "name": ul.name,
        "type": ul.type,
        "status": status_ui,
        "period": {"start": _fmt_d(ul.start_date), "end": _fmt_d(ul.end_date)},
        "items": [
            {
                "code": p.code,
                "name": p.name,
                "value": f"{float(li.value):.2f}",
            }
            for (li, p) in items
        ],
        "linkedPriceLists": [],
    }


@app.get("/api/price-lists/{price_list_id}/export.csv")
def export_price_list_csv(price_list_id: str, db: Session = Depends(get_db)):
    pl = db.execute(select(PriceList).where(PriceList.number == price_list_id)).scalars().first()
    if not pl:
        raise HTTPException(status_code=404, detail="price list not found")

    rows = db.execute(
        select(CalculatedPrice, Product)
        .join(Product, Product.id == CalculatedPrice.product_id)
        .where(CalculatedPrice.price_list_id == pl.id)
        .order_by(Product.code.asc())
    ).all()

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=",", lineterminator="\n")
    writer.writerow([
        "price_list_number",
        "product_code",
        "product_name",
        "cost",
        "final_price",
        "competitor_price",
        "zone",
        "applied_reason",
    ])

    for cp, product in rows:
        writer.writerow([
            pl.number,
            product.code,
            product.name,
            f"{float(cp.cost):.2f}",
            f"{float(cp.final_price):.2f}",
            "" if cp.competitor_price is None else f"{float(cp.competitor_price):.2f}",
            cp.zone or "",
            cp.applied_reason or "",
        ])

    buffer.seek(0)
    filename = f"{pl.number}.csv"
    return StreamingResponse(
        iter([buffer.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename=\"{filename}\""},
    )


@app.get("/api/phcenter/prices-analysis")
async def phcenter_prices_analysis(
    region: int = Query(...),
    price_mode: int = Query(...),
    distributors: int = Query(...),
):
    token = settings.phcenter_token
    if not token:
        raise HTTPException(status_code=500, detail="PHCENTER_TOKEN is not configured")

    authorization = token if token.lower().startswith("bearer ") else f"Bearer {token}"

    url = f"{settings.phcenter_base_url.rstrip('/')}/api/Report/PricesAnalysis"

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(
            url,
            params={"region": region, "price_mode": price_mode, "distributors": distributors},
            headers={"Authorization": authorization},
        )

    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=resp.text)

    # Возвращаем как есть (обычно JSON)
    try:
        return resp.json()
    except Exception:
        return {"raw": resp.text}


@app.get("/{full_path:path}", include_in_schema=False)
def serve_frontend(full_path: str):
    # Serve SPA build when present (Railway / production). In dev, Vite serves UI.
    dist = _frontend_dist_dir()
    if dist is None:
        raise HTTPException(status_code=404, detail="frontend is not built")

    # Don't turn missing API endpoints into index.html.
    if full_path.startswith("api/") or full_path in {"openapi.json", "docs", "redoc", "health"}:
        raise HTTPException(status_code=404, detail="not found")

    requested = (dist / full_path).resolve()
    # Prevent path traversal.
    if dist not in requested.parents and requested != dist:
        raise HTTPException(status_code=404, detail="not found")

    if requested.is_file():
        return FileResponse(requested)

    index = dist / "index.html"
    if index.exists():
        return FileResponse(index)

    raise HTTPException(status_code=404, detail="index.html not found")
