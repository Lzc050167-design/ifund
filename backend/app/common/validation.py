"""Shared validation for ledger services, HTTP and CLI."""
from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re


def number(value, label: str, *, minimum=0, positive=False) -> Decimal:
    """Require a finite, bounded decimal; reject bool rather than treating it as money."""
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f'{label} 必须是有效数字') from exc
    if isinstance(value, bool) or not result.is_finite() or result < minimum or result > Decimal('1e12'):
        raise ValueError(f'{label} 超出有效范围')
    if positive and result <= 0:
        raise ValueError(f'{label} 必须大于零')
    return result


def money(value, label='金额', *, positive=False) -> Decimal:
    """CNY amounts are stored at cent precision, round half up."""
    result = number(value, label, positive=positive).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
    if positive and result <= 0:
        raise ValueError(f'{label} 必须至少 0.01 元')
    return result


def confirmed_date(value: str) -> str:
    """Accept an explicit, non-future ISO confirmation/snapshot date."""
    try:
        parsed = date.fromisoformat(value)
    except (ValueError, TypeError) as exc:
        raise ValueError('请填写有效日期 YYYY-MM-DD') from exc
    if parsed.isoformat() != value or parsed > date.today():
        raise ValueError('确认日期不能是未来日期，格式须为 YYYY-MM-DD')
    return value


def fund_code(value: str) -> str:
    """Do not silently trade a different share class or an unresolved name."""
    if not isinstance(value, str) or not re.fullmatch(r'\d{6}', value):
        raise ValueError('请确认六位基金代码及份额类别')
    return value
