"""Local daily/monthly spend budgets and reminder levels.

A budget is a display/notification aid over the local estimate, not a billing
control and never a hard cap on provider spending. Daily and monthly windows
use the machine's local timezone; both windows cover *all* records in the
selected Lens database regardless of the HUD conversation filter.
"""

from __future__ import annotations

import math
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Iterable, Mapping

from .models import RequestRecord

_Q12 = Decimal("0.000000000001")
_WARN_RATIO = Decimal("0.8")


def parse_budget_limit(value: Any) -> float | None:
    """Parse a positive budget amount; blank/None means no budget."""

    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("预算必须是大于 0 的数字")
    text = str(value).strip()
    if text == "":
        return None
    try:
        number = float(text)
    except (TypeError, ValueError) as exc:
        raise ValueError("预算必须是大于 0 的数字") from exc
    if not math.isfinite(number) or number <= 0:
        raise ValueError("预算必须是大于 0 的数字")
    return number


def _part(limit: float | None, spent: Decimal, unpriced: int) -> dict[str, Any]:
    if limit is None:
        return {
            "limit": None,
            "spent": float(spent.quantize(_Q12, rounding=ROUND_HALF_UP)),
            "ratio": None,
            "remaining": None,
            "state": "unset",
            "unpriced_requests": unpriced,
        }
    limit_d = Decimal(str(limit))
    ratio = float(spent / limit_d) if limit_d > 0 else None
    if spent > limit_d:
        state = "over"
    elif limit_d > 0 and spent >= limit_d * _WARN_RATIO:
        state = "warning"
    else:
        state = "ok"
    return {
        "limit": float(limit_d),
        "spent": float(spent.quantize(_Q12, rounding=ROUND_HALF_UP)),
        "ratio": ratio,
        "remaining": float((limit_d - spent).quantize(_Q12, rounding=ROUND_HALF_UP)),
        "state": state,
        "unpriced_requests": unpriced,
    }


def compute_budget(
    records: Iterable[RequestRecord],
    *,
    daily_limit: float | None,
    monthly_limit: float | None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return today's and this month's spend plus reminder state."""

    moment = now or datetime.now().astimezone()
    if moment.tzinfo is None:
        moment = moment.astimezone()
    today = moment.date()
    month_key = (today.year, today.month)
    daily_spent = Decimal(0)
    monthly_spent = Decimal(0)
    daily_unpriced = 0
    monthly_unpriced = 0
    for record in records:
        try:
            timestamp = datetime.fromisoformat(record.timestamp.replace("Z", "+00:00"))
            local = timestamp.astimezone(moment.tzinfo)
        except (ValueError, TypeError, OverflowError):
            continue
        is_day = local.date() == today
        is_month = (local.year, local.month) == month_key
        if not (is_day or is_month):
            continue
        if record.estimated_cost is None:
            if is_day:
                daily_unpriced += 1
            if is_month:
                monthly_unpriced += 1
            continue
        cost = Decimal(str(record.estimated_cost))
        if is_day:
            daily_spent += cost
        if is_month:
            monthly_spent += cost
    daily = _part(daily_limit, daily_spent, daily_unpriced)
    monthly = _part(monthly_limit, monthly_spent, monthly_unpriced)
    states = {daily["state"], monthly["state"]}
    if "over" in states:
        state = "over"
    elif "warning" in states:
        state = "warning"
    elif states == {"unset"}:
        state = "unset"
    else:
        state = "ok"
    alerts = [
        {"period": period, "state": part["state"], "limit": part["limit"], "spent": part["spent"], "ratio": part["ratio"]}
        for period, part in (("daily", daily), ("monthly", monthly))
        if part["state"] in {"warning", "over"}
    ]
    # Flatten the two windows for the HUD / simple JSON consumers while keeping
    # the nested structures for programmatic use.
    return {
        "today": today.isoformat(),
        "month": f"{today.year:04d}-{today.month:02d}",
        "daily": daily,
        "monthly": monthly,
        "daily_limit": daily["limit"],
        "daily_spent": daily["spent"],
        "daily_ratio": daily["ratio"],
        "daily_remaining": daily["remaining"],
        "daily_state": daily["state"],
        "monthly_limit": monthly["limit"],
        "monthly_spent": monthly["spent"],
        "monthly_ratio": monthly["ratio"],
        "monthly_remaining": monthly["remaining"],
        "monthly_state": monthly["state"],
        "state": state,
        "alerts": alerts,
    }


def budget_alert_message(budget: Mapping[str, Any], currency: str = "CNY") -> str | None:
    """One-line warning text for the HUD / CLI, or None when no alert."""

    alerts = list(budget.get("alerts") or [])
    if not alerts:
        return None
    pieces: list[str] = []
    labels = {"daily": "今日", "monthly": "本月"}
    for alert in alerts:
        period = str(alert.get("period") or "")
        state = str(alert.get("state") or "")
        ratio = alert.get("ratio")
        percentage = f"{float(ratio) * 100:.0f}%" if ratio is not None else "—"
        if state == "over":
            pieces.append(f"{labels.get(period, period)}预算已超支（{percentage}）")
        else:
            pieces.append(f"{labels.get(period, period)}预算已用 {percentage}")
    return "；".join(pieces)

