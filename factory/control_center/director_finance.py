"""Read-only display of the director's cumulative ledger, separate from Runtime."""
from decimal import Decimal, InvalidOperation
from pathlib import Path
import sqlite3


def read_director_spend(service):
    circuit = getattr(service, "director_circuit", None)
    ledger = getattr(circuit, "ledger", None)
    path = Path(ledger.path) if ledger is not None else Path(service.root) / "director-spend.sqlite"
    if ledger is None and not path.exists() and not path.is_symlink():
        return None
    result = {
        "status": "unavailable", "scope": "shared_cumulative",
        "confirmed_usd": None, "unsettled_reserved_usd": None,
        "accounted_upper_usd": None, "approved_usd": None, "available_usd": None,
        "confirmed_rows": None, "unsettled_rows": None,
        "note": "Общий учёт вызовов директора и его команды, включая предыдущие задачи. "
                "Неподтверждённые суммы удерживаются в резерве. "
                "Суммы другого журнала не прибавляются: пересечение не установлено.",
    }
    try:
        # Do not instantiate SpendLedger here: a display request must never
        # create/migrate a database, reserve money, or enable a provider.
        with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3) as conn:
            rows = conn.execute("SELECT amount,kind,receipt_id FROM reservations").fetchall()
        confirmed = Decimal(0)
        unsettled = Decimal(0)
        confirmed_rows = 0
        for amount, kind, receipt in rows:
            amount = Decimal(str(amount))
            if not amount.is_finite() or amount < 0:
                raise ValueError("invalid ledger amount")
            if receipt is not None or kind == "verified_carryover":
                confirmed += amount
                confirmed_rows += 1
            else:
                unsettled += amount
        approved = Decimal(str(ledger.limit)) if ledger is not None else None
        if approved is not None and (not approved.is_finite() or approved < 0):
            raise ValueError("invalid ledger limit")
        result.update(status="available", confirmed_usd=str(confirmed),
                      unsettled_reserved_usd=str(unsettled),
                      accounted_upper_usd=str(confirmed + unsettled),
                      approved_usd=str(approved) if approved is not None else None,
                      available_usd=str(approved - confirmed - unsettled) if approved is not None else None,
                      confirmed_rows=confirmed_rows, unsettled_rows=len(rows) - confirmed_rows)
    except (sqlite3.Error, OSError, ValueError, InvalidOperation):
        result["note"] = "Журнал расходов директора недоступен или повреждён. Сумма неизвестна, это не нулевой расход."
    return result
