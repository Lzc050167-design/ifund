"""Isolated fund catalogue / trading calendar refresh."""
from __future__ import annotations

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.common.worker_base import run_worker  # pylint: disable=wrong-import-position


def collect(kind):
    """Keep AKShare and its runtime outside the HTTP server process."""
    if kind == 'fund':
        from app.fund.fetch.fetcher import fetch_all_funds  # pylint: disable=import-outside-toplevel
        from app.fund.crud.fund_crud import replace_all  # pylint: disable=import-outside-toplevel
        replace_all(fetch_all_funds())
    elif kind == 'calendar':
        from app.trade_calendar.fetch.fetcher import fetch_trade_dates  # pylint: disable=import-outside-toplevel
        from app.trade_calendar.crud.calendar_crud import replace_all  # pylint: disable=import-outside-toplevel
        replace_all(fetch_trade_dates())
    else:
        raise ValueError('Unknown catalogue')
    return 'success'


if __name__ == '__main__':
    run_worker(int(sys.argv[1]), [sys.argv[2]], [], collect)
