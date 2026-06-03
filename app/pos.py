"""POS transaction store + visit/purchase correlation.

The POS export has no customer_id, so we correlate purchases to visits by
"time window + store" exactly as the brief specifies: a visitor who was in the
billing zone within `conversion_window_s` BEFORE a transaction timestamp counts
as the converting visitor for that transaction.

Transactions are loaded once at startup from the canonical pos_transactions.csv
(produced by scripts/prepare_pos.py). Each transaction is consumed by at most one
visit so two purchases need two distinct billing visitors.
"""
from __future__ import annotations

import csv
from bisect import bisect_left, bisect_right
from collections import defaultdict
from pathlib import Path

from .models import iso_epoch


class PosStore:
    def __init__(self):
        # store_id -> sorted list of (epoch, transaction_id, value)
        self._tx: dict[str, list[tuple[float, str, float]]] = defaultdict(list)

    def load_csv(self, path: str | Path) -> int:
        p = Path(path)
        if not p.exists():
            return 0
        # Idempotent: loading the canonical file replaces, never appends, so a
        # double call (lazy get_pos() + explicit startup load) can't duplicate
        # transactions and inflate conversion counts.
        self._tx.clear()
        n = 0
        with p.open(newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                try:
                    ep = iso_epoch(row["timestamp"])
                    val = float(row.get("basket_value_inr") or 0)
                except (KeyError, ValueError):
                    continue
                self._tx[row["store_id"]].append((ep, row["transaction_id"], val))
                n += 1
        for sid in self._tx:
            self._tx[sid].sort()
        return n

    def add(self, store_id: str, timestamp: str, transaction_id: str, value: float = 0.0) -> None:
        self._tx[store_id].append((iso_epoch(timestamp), transaction_id, value))
        self._tx[store_id].sort()

    def transactions_in(self, store_id: str, start_epoch: float, end_epoch: float) -> list[tuple[float, str, float]]:
        arr = self._tx.get(store_id, [])
        epochs = [t[0] for t in arr]
        lo = bisect_left(epochs, start_epoch)
        hi = bisect_right(epochs, end_epoch)
        return arr[lo:hi]

    def correlate(self, store_id: str, billing_visits: list[tuple[str, float]],
                  window_s: float) -> set[str]:
        """Match billing visits to transactions; return the set of converted visitor_ids.

        billing_visits: (visitor_id, billing_epoch) — the time a visitor was in
        the billing zone. A transaction at T is attributed to the most recent
        billing visit within [T-window, T]; each transaction converts one visit.
        """
        arr = self._tx.get(store_id, [])
        if not arr or not billing_visits:
            return set()
        visits = sorted(billing_visits, key=lambda x: x[1])
        converted: set[str] = set()
        used_visit_idx: set[int] = set()
        for tx_epoch, _txid, _val in arr:
            # candidate visits in [tx-window, tx]
            best_idx, best_ep = None, -1.0
            for i, (vid, vep) in enumerate(visits):
                if i in used_visit_idx:
                    continue
                if tx_epoch - window_s <= vep <= tx_epoch and vep > best_ep:
                    best_idx, best_ep = i, vep
            if best_idx is not None:
                used_visit_idx.add(best_idx)
                converted.add(visits[best_idx][0])
        return converted

    def has_transaction_after(self, store_id: str, epoch: float, window_s: float) -> bool:
        return bool(self.transactions_in(store_id, epoch, epoch + window_s))


_pos: PosStore | None = None


def get_pos() -> PosStore:
    global _pos
    if _pos is None:
        from .core.config import settings
        _pos = PosStore()
        _pos.load_csv(settings.pos_path)
    return _pos


def reset_pos_for_tests() -> PosStore:
    global _pos
    _pos = PosStore()
    return _pos
