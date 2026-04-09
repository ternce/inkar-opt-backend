from __future__ import annotations

import os
import sys
from urllib.parse import urlparse
from dotenv import load_dotenv
from sqlalchemy import select


# Allow running as a script: `python scripts/list_price_formats.py`
_BACKEND_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)


def main() -> int:
    load_dotenv()

    # Import after env is loaded so `DATABASE_URL` is applied.
    import app.db as dbmod

    db_url = dbmod.get_database_url()
    parsed = urlparse(db_url)
    db_name = (parsed.path or "").lstrip("/")
    host = parsed.hostname or ""
    port = str(parsed.port or "")
    print(f"DB driver: {dbmod.engine.url.drivername}")
    if host:
        print(f"DB host: {host}{(':' + port) if port else ''}")
    if db_name:
        print(f"DB name: {db_name}")

    from app.db import SessionLocal
    from app.models import PriceFormat

    with SessionLocal() as db:
        rows = db.execute(select(PriceFormat)).scalars().all()
        print(f"PriceFormat count: {len(rows)}")
        for r in rows:
            rid = int(getattr(r, "id"))
            code = str(getattr(r, "code", ""))
            name = str(getattr(r, "name", ""))
            branch = str(getattr(r, "branch", ""))
            print(f"{rid}\t{code}\t{name}\t{branch}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
