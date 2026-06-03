# PROMPT: "Unit-test POS correlation: a transaction is attributed to the most
#   recent billing visit within the window before it; each transaction converts
#   at most one visitor; visits outside the window don't convert."
# CHANGES MADE: Added the 'one transaction, two candidate visits -> only the
#   nearest converts' case and the 'visit after the txn does not count' case,
#   which pin down the directional/most-recent semantics.
from __future__ import annotations

from app.pos import PosStore

W = 300.0  # window seconds


def test_billing_visit_in_window_converts():
    pos = PosStore()
    pos.add("S", "2026-04-10T10:05:00Z", "T1", 100)
    converted = pos.correlate("S", [("V1", _ep("2026-04-10T10:03:00Z"))], W)
    assert converted == {"V1"}


def test_visit_outside_window_does_not_convert():
    pos = PosStore()
    pos.add("S", "2026-04-10T10:10:00Z", "T1", 100)  # 10 min after the visit
    converted = pos.correlate("S", [("V1", _ep("2026-04-10T10:00:00Z"))], W)
    assert converted == set()


def test_visit_after_transaction_does_not_convert():
    pos = PosStore()
    pos.add("S", "2026-04-10T10:00:00Z", "T1", 100)
    converted = pos.correlate("S", [("V1", _ep("2026-04-10T10:02:00Z"))], W)
    assert converted == set()


def test_one_txn_converts_only_nearest_visit():
    pos = PosStore()
    pos.add("S", "2026-04-10T10:05:00Z", "T1", 100)
    visits = [("FAR", _ep("2026-04-10T10:01:00Z")), ("NEAR", _ep("2026-04-10T10:04:30Z"))]
    assert pos.correlate("S", visits, W) == {"NEAR"}


def test_two_txns_need_two_visits():
    pos = PosStore()
    pos.add("S", "2026-04-10T10:05:00Z", "T1", 100)
    pos.add("S", "2026-04-10T10:06:00Z", "T2", 100)
    visits = [("A", _ep("2026-04-10T10:04:00Z")), ("B", _ep("2026-04-10T10:04:40Z"))]
    assert pos.correlate("S", visits, W) == {"A", "B"}


def test_load_csv_is_idempotent(tmp_path):
    # Regression: lazy get_pos() + explicit startup load both call load_csv;
    # appending would duplicate transactions and inflate conversion counts.
    csv = tmp_path / "pos.csv"
    csv.write_text("store_id,transaction_id,timestamp,basket_value_inr\n"
                   "S,T1,2026-04-10T10:05:00Z,100\n"
                   "S,T2,2026-04-10T10:06:00Z,200\n")
    pos = PosStore()
    assert pos.load_csv(csv) == 2
    pos.load_csv(csv)  # second load must replace, not append
    assert len(pos._tx["S"]) == 2
    # at most one conversion per transaction even with many candidate visits
    visits = [(f"V{i}", _ep("2026-04-10T10:04:50Z")) for i in range(5)]
    assert len(pos.correlate("S", visits, W)) <= 2


def _ep(ts):
    from app.models import iso_epoch
    return iso_epoch(ts)
