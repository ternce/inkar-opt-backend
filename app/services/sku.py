from __future__ import annotations

import re


def normalize_sku(value: object, *, pad_to: int = 18) -> str | None:
    """Normalizes SKU across Excel/ph.center/Provisor.

    Rules:
    - accept int/float/str
    - if contains '_' keep part after last underscore
    - keep digits only
    - left-pad with zeros to `pad_to` (default: 18)
    - if longer than pad_to, keep last `pad_to`
    """

    if value is None:
        return None

    if isinstance(value, float):
        # Excel may store codes as floats; avoid scientific notation pitfalls
        if value != value:  # NaN
            return None
        s = str(int(value)) if value.is_integer() else str(value)
    else:
        s = str(value).strip()

    if not s:
        return None

    if "_" in s:
        s = s.split("_")[-1].strip()

    digits = re.sub(r"\D+", "", s)
    if not digits:
        return None

    if pad_to and len(digits) < pad_to:
        digits = digits.zfill(pad_to)
    elif pad_to and len(digits) > pad_to:
        digits = digits[-pad_to:]

    return digits
