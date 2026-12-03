"""월 경계, 이전 설정 이관 및 모델 단가에 따른 월 한도를 검증한다."""

from contextlib import closing
from time import monotonic
from uuid import uuid4

import pytest

from redbot.cogs.voicechat import budget
from redbot.cogs.voicechat.budget import BudgetError, BudgetLedger


def test_join_keeps_first_limit_and_imports_each_instance_only_once(tmp_path, monkeypatch):
    monkeypatch.setattr(budget, "utc_month", lambda: "2030-01")
    path = tmp_path / "shared"
    first = BudgetLedger(path)
    second = BudgetLedger(path)
    other = BudgetLedger(path, "independent")
    first_legacy = {"month": "2030-01", "used": 3, "limit": 500}
    second_legacy = {"month": "2030-01", "used": 4, "limit": 300}
    first_id, second_id = uuid4().hex, uuid4().hex
    first.prepare_migration("first", first_legacy, migration_id=first_id)
    first.start("first", first_legacy, migration_id=first_id)
    try:
        second.prepare_migration("second", second_legacy, migration_id=second_id)
        second.start("second", second_legacy, migration_id=second_id)
        assert second.report()["limit"] == 500
        assert first.report()["totals"]["requests"] == 7
        second.close()
        other.start("second", second_legacy, migration_id=second_id)
        assert other.report()["totals"]["requests"] == 0
        assert other.report()["live"] == ["second"]
        assert first.report()["live"] == ["first"]
        first.set_limit(10)
        other.close()
        second.start("second", second_legacy, migration_id=second_id)
        assert second.report()["limit"] == 10
        assert second.report()["totals"]["requests"] == 7
    finally:
        second.close()
        other.close()
        first.close()


def test_two_backups_with_same_name_and_different_migration_ids(tmp_path):
    ledger = BudgetLedger(tmp_path / "shared")
    old = {"month": budget.utc_month(), "used": 2, "limit": 50}
    restored = dict(old, used=8)
    old_id, new_id = uuid4().hex, uuid4().hex
    ledger.prepare_migration("red", old, migration_id=old_id)
    ledger.prepare_migration("red", restored, migration_id=new_id)
    ledger.prepare_migration("renamed", restored, migration_id=new_id)
    ledger.start("renamed", restored, migration_id=new_id)
    try:
        report = ledger.report()
        assert report["totals"]["requests"] == report["instances"]["red"]["requests"] == 10
        assert report["live"] == ["renamed"]
    finally:
        ledger.close()


def test_busy_close_releases_presence_and_stops_reserving(tmp_path):
    ledger = BudgetLedger(tmp_path / "shared")
    ledger.start("red", {"month": "", "used": 0, "limit": 5})
    ticket = ledger.reserve("model", 10, 5)
    assert ledger.dispatch(ticket, budget.utc_month())
    with closing(ledger._connect("rw")) as writer:
        writer.execute("BEGIN IMMEDIATE")
        started = monotonic()
        ledger.close()
        assert monotonic() - started < 3
    with pytest.raises(BudgetError):
        ledger.reserve("model", 1, 1)
    recovered = BudgetLedger(ledger.directory).report()
    assert recovered["live"] == []
    assert recovered["totals"]["pending"] == 0
    assert recovered["totals"]["unknown_usage"] == 1


def test_dollar_holds_and_rate_snapshot_at_utc_rollover(tmp_path, monkeypatch):
    month = "2030-01"
    monkeypatch.setattr(budget, "utc_month", lambda: month)
    ledger = BudgetLedger(tmp_path / "shared")
    ledger.start("first", {"month": "", "used": 0, "limit": 10})
    try:
        ledger.set_dollar_limit("0.001")
        ledger.set_price("gpt-4.1-mini", "10", "2", "20")
        first = ledger.reserve("gpt-4.1-mini", 60, 20)
        assert ledger.report()["totals"]["held_usd"] == "0.001"
        with pytest.raises(BudgetError):
            ledger.reserve("gpt-4.1-mini", 1, 1)
        ledger.set_price("gpt-4.1-mini", "20", "4", "40")
        assert ledger.dispatch(first, month)
        ledger.finish(first, "gpt-4.1-mini-2030-01-01", 50, 1, 25, True, (0, 0))
        ledger.finish(first, "gpt-4.1-mini-2030-01-01", 100, 9, 0)
        report = ledger.report()
        assert report["models"]["gpt-4.1-mini-2030-01-01"]["cached_tokens"] == 25
        assert report["totals"]["known_usd"] == "0.00032"
        previous = ledger.reserve("gpt-4.1-mini", 10, 10)
        assert ledger.report()["totals"]["held_usd"] == "0.0006"
        assert ledger.dispatch(previous, month)
        month = "2030-02"
        ledger.finish(previous)
        assert ledger.report()["totals"]["requests"] == 0
        current = ledger.reserve("gpt-4.1-mini", 10, 10)
        ledger.release(current)
        month = "2030-01"
        with pytest.raises(BudgetError):
            ledger.reserve("gpt-4.1-mini", 1, 1)
        totals = ledger.report()["totals"]
        assert (totals["requests"], totals["unknown_usage"], totals["held_usd"]) == (
            2,
            1,
            "0.0006",
        )
    finally:
        ledger.close()


def test_unpriced_legacy_usage_blocks_dollars_until_next_month_or_owner_disables(
    tmp_path, monkeypatch
):
    month = "2030-01"
    monkeypatch.setattr(budget, "utc_month", lambda: month)
    ledger = BudgetLedger(tmp_path / "shared")
    ledger.start("red-a", {"month": month, "used": 1, "limit": 2})
    try:
        ledger.set_dollar_limit("100")
        ledger.set_price("gpt-4.1-mini", "2", "1", "3")
        with pytest.raises(BudgetError, match="usd off"):
            ledger.reserve("gpt-4.1-mini", 2, 1)
        ledger.set_dollar_limit(None)
        ticket = ledger.reserve("gpt-4.1-mini", 2, 1)
        assert ledger.dispatch(ticket, month)
        ledger.finish(ticket, "gpt-4.1-mini", 1, 1, 0, True, (0, 0))
        with pytest.raises(BudgetError):
            ledger.reserve("gpt-4.1-mini", 1, 1)
        ledger.set_dollar_limit("100")
        month = "2030-02"
        with pytest.raises(BudgetError):
            ledger.reserve("unpriced-model", 1, 1)
        assert ledger.reserve("gpt-4.1-mini", 1, 1)
    finally:
        ledger.close()
