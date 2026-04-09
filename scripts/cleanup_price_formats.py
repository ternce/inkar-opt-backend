from __future__ import annotations

import argparse
import os
import sys
from typing import Iterable

from dotenv import load_dotenv
from sqlalchemy import delete, select


# Allow running as a script: `python scripts/cleanup_price_formats.py ...`
_BACKEND_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)


def _iter_targets(args: list[str]) -> list[str]:
    out: list[str] = []
    for a in args:
        s = (a or "").strip()
        if s:
            out.append(s)
    # de-dupe preserving order
    return list(dict.fromkeys(out))


def _contains_corruption(s: str) -> bool:
    # Common replacement char shown as "�" in UI.
    return "\ufffd" in s


def _delete_price_format_by_id(db, pf_id: int) -> dict[str, int]:
    from app.models import (
        BendRange,
        CalculatedPrice,
        CompetitorPrice,
        ListItem,
        MarkupRange,
        PriceFormat,
        PriceList,
        ProvisorGoodsMap,
        UniversalList,
    )

    # Price lists + calculated prices
    pl_ids = db.execute(select(PriceList.id).where(PriceList.price_format_id == pf_id)).scalars().all()
    pl_ids_int = [int(x) for x in pl_ids if x is not None]

    deleted_calculated = 0
    if pl_ids_int:
        deleted_calculated = db.execute(
            delete(CalculatedPrice).where(CalculatedPrice.price_list_id.in_(pl_ids_int))
        ).rowcount or 0

    deleted_price_lists = db.execute(delete(PriceList).where(PriceList.price_format_id == pf_id)).rowcount or 0

    # Universal lists + items
    ul_ids = db.execute(select(UniversalList.id).where(UniversalList.price_format_id == pf_id)).scalars().all()
    ul_ids_int = [int(x) for x in ul_ids if x is not None]

    deleted_list_items = 0
    if ul_ids_int:
        deleted_list_items = db.execute(
            delete(ListItem).where(ListItem.universal_list_id.in_(ul_ids_int))
        ).rowcount or 0

    deleted_universal_lists = db.execute(delete(UniversalList).where(UniversalList.price_format_id == pf_id)).rowcount or 0

    deleted_competitors = db.execute(delete(CompetitorPrice).where(CompetitorPrice.price_format_id == pf_id)).rowcount or 0
    deleted_markup = db.execute(delete(MarkupRange).where(MarkupRange.price_format_id == pf_id)).rowcount or 0
    deleted_bends = db.execute(delete(BendRange).where(BendRange.price_format_id == pf_id)).rowcount or 0
    deleted_provisor_map = db.execute(delete(ProvisorGoodsMap).where(ProvisorGoodsMap.price_format_id == pf_id)).rowcount or 0

    deleted_pf = db.execute(delete(PriceFormat).where(PriceFormat.id == pf_id)).rowcount or 0

    return {
        "calculated_prices": int(deleted_calculated),
        "price_lists": int(deleted_price_lists),
        "list_items": int(deleted_list_items),
        "universal_lists": int(deleted_universal_lists),
        "competitor_prices": int(deleted_competitors),
        "markup_ranges": int(deleted_markup),
        "bend_ranges": int(deleted_bends),
        "provisor_goods_map": int(deleted_provisor_map),
        "price_formats": int(deleted_pf),
    }


def _merge_counts(into: dict[str, int], part: dict[str, int]) -> None:
    for k, v in part.items():
        into[k] = int(into.get(k, 0)) + int(v)


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Delete unwanted price formats from DB (and all dependent rows).")
    parser.add_argument(
        "targets",
        nargs="*",
        help="Codes or names of PriceFormat to delete (exact match by code OR name).",
    )
    parser.add_argument(
        "--ids",
        nargs="*",
        type=int,
        help="IDs of PriceFormat to delete (useful when shell encoding breaks Cyrillic args).",
    )
    parser.add_argument(
        "--delete-corrupted",
        action="store_true",
        help="Also delete any PriceFormat where code or name contains the replacement character (\ufffd).",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print what would be deleted without deleting.")

    ns = parser.parse_args(list(argv) if argv is not None else None)

    # Ensure DATABASE_URL and other env vars are loaded (backend/.env)
    load_dotenv()

    from app.db import SessionLocal
    from app.models import PriceFormat

    targets = _iter_targets(ns.targets)
    ids: list[int] = [int(x) for x in (ns.ids or []) if x is not None]

    with SessionLocal() as db:
        rows = db.execute(select(PriceFormat)).scalars().all()

        by_code: dict[str, PriceFormat] = {str(r.code): r for r in rows}
        by_id: dict[int, PriceFormat] = {}
        for r in rows:
            try:
                by_id[int(r.id)] = r
            except Exception:
                continue
        by_name: dict[str, list[PriceFormat]] = {}
        for r in rows:
            by_name.setdefault(str(r.name), []).append(r)

        to_delete: list[PriceFormat] = []

        for pid in ids:
            if pid in by_id:
                to_delete.append(by_id[pid])

        for t in targets:
            if t in by_code:
                to_delete.append(by_code[t])
                continue
            if t in by_name:
                to_delete.extend(by_name[t])
                continue

        if ns.delete_corrupted:
            for r in rows:
                if _contains_corruption(str(r.code)) or _contains_corruption(str(r.name)):
                    to_delete.append(r)

        # de-dupe by id
        uniq: dict[int, PriceFormat] = {}
        for r in to_delete:
            try:
                uniq[int(r.id)] = r
            except Exception:
                continue

        if not uniq:
            print("Nothing to delete.")
            return 0

        print("Will delete price formats:")
        for r in uniq.values():
            print(f"- id={int(r.id)} code={r.code!s} name={r.name!s} branch={r.branch!s}")

        if ns.dry_run:
            print("Dry-run: no changes applied.")
            return 0

        total: dict[str, int] = {}
        for r in uniq.values():
            counts = _delete_price_format_by_id(db, int(r.id))
            _merge_counts(total, counts)

        db.commit()

        print("Deleted rows:")
        for k in sorted(total.keys()):
            print(f"- {k}: {total[k]}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
