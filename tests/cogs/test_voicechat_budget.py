"""월 경계, 이전 설정 이관 및 모델 단가에 따른 월 한도를 검증한다."""

import sqlite3
from contextlib import closing
from time import monotonic
from uuid import uuid4

import pytest

from redbot.cogs.voicechat import budget
from redbot.cogs.voicechat.budget import BudgetError, BudgetLedger


@pytest.fixture
def ledger(tmp_path):
    with closing(BudgetLedger(tmp_path / "shared")) as ledger:
        ledger.start("red", {"month": "", "used": 0, "limit": 5})
        yield ledger


def test_lookup_seeds_only_missing_sol_standard_rate_at_reservation(ledger):
    ledger.set_dollar_limit("1")
    model = "gpt-6.2-sol"
    with pytest.raises(BudgetError, match="단가"):
        ledger.reserve(model, 1000, 100)
    with pytest.raises(BudgetError, match="단가"):
        ledger.reserve("gpt-6-sol", 1000, 100, lookup=True)
    ticket = ledger.reserve(model, 1000, 100, lookup=True)
    assert ledger.report()["prices"][model] == {"input": "2", "cached": "0.1", "output": "10"}
    ledger.set_price(model, "4", "0.2", "20")
    assert ledger.dispatch(ticket, budget.utc_month())
    ledger.finish(ticket, model, 10, 2, 0, True, (0, 0))
    assert ledger.report()["totals"]["known_usd"] == "0.00004"
    second = ledger.reserve(model, 1000, 100, web=True, lookup=True)
    assert ledger.report()["totals"]["held_usd"] == "0.022"
    ledger.release(second)
    assert ledger.report()["totals"]["held_usd"] == "0"


@pytest.mark.parametrize(
    ("calls", "known", "held"),
    [(0, "0.00004", "0"), (1, "0.01004", "0"), (2, "0.02004", "0"), (None, "0.00004", "0.01")],
)
def test_web_search_reserves_fee_and_settles_once(ledger, calls, known, held):
    model = "gpt-6.2-sol"
    ledger.set_dollar_limit("0.015999")
    with pytest.raises(BudgetError, match="달러 예산"):
        ledger.reserve(model, 1000, 100, web=True, lookup=True)
    ledger.set_dollar_limit("0.016")
    ticket = ledger.reserve(model, 1000, 100, web=True, lookup=True)
    assert ledger.report()["totals"]["held_usd"] == "0.016"
    assert ledger.dispatch(ticket, budget.utc_month())
    ledger.finish(ticket, model, 10, 2, 0, True, (0, 0), calls)
    ledger.finish(ticket)
    totals = ledger.report()["totals"]
    assert (totals["known_usd"], totals["held_usd"]) == (known, held)
    assert totals["requests"] == 1


def test_missing_response_holds_tokens_and_search(ledger):
    ticket = ledger.reserve("gpt-6.2-sol", 1000, 100, web=True, lookup=True)
    assert ledger.dispatch(ticket, budget.utc_month())
    ledger.finish(ticket)
    totals = ledger.report()["totals"]
    assert (totals["unknown_usage"], totals["held_usd"]) == (1, "0.016")


@pytest.mark.parametrize("calls", [None, 2])
def test_recovery_preserves_search_charge_after_lock(ledger, calls):
    model = "gpt-6.2-sol"
    ticket = ledger.reserve(model, 1000, 100, web=True, lookup=True)
    assert ledger.dispatch(ticket, budget.utc_month())
    with closing(ledger._connect("rw")) as writer:
        writer.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError):
            ledger.finish(ticket, model, 10, 2, 0, True, (0, 0), calls)
    (receipt,) = ledger.directory.glob("*.usage")
    assert receipt.name.endswith(".v2.usage")
    totals = BudgetLedger(ledger.directory).report()["totals"]
    expected = ("0.00004", "0.01") if calls is None else ("0.02004", "0")
    assert (totals["known_usd"], totals["held_usd"]) == expected
    assert not receipt.exists()


def test_upgrade_reads_old_calls_and_pending_receipts(tmp_path):
    path = tmp_path / "old"
    path.mkdir(mode=0o700)
    generation, run, ticket = (uuid4().hex for _ in range(3))
    with closing(sqlite3.connect(path / "usage.sqlite3")) as db, db:
        db.executescript(budget._SCHEMA)
        db.execute("INSERT INTO identity VALUES (1,?)", (generation,))
        db.execute("INSERT INTO groups(name) VALUES ('default')")
        db.execute("INSERT INTO prices VALUES (1,'default','gpt-4.1-mini',1000000,0,1000000)")
        db.execute(
            """INSERT INTO calls(ticket,grp,month,instance,run,requested_model,state,revision,hold)
               VALUES (?,'default',?,'red',?,'gpt-4.1-mini','pending',1,500)""",
            (ticket, budget.utc_month(), run),
        )
    receipt = path / f"{generation}.default.{run}.{ticket}.usage"
    receipt.write_bytes(b'["gpt-4.1-mini",10,2,0,true,[0,0]]')
    totals = BudgetLedger(path, expected_generation=generation).report()["totals"]
    assert totals["requests"] == 1 and totals["known_usd"] == "0.000012"
    assert not receipt.exists()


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


def test_unlimited_requests_survive_restart_and_count_towards_restored_limit(
    tmp_path, monkeypatch
):
    month = "2030-01"
    monkeypatch.setattr(budget, "utc_month", lambda: month)
    path = tmp_path / "shared"
    with closing(BudgetLedger(path)) as first:
        first.start("first", {"month": month, "used": 20_000, "limit": 20_000})
        first.set_limit("off")
    with closing(BudgetLedger(path)) as second:
        second.start("second", {"month": "", "used": 0, "limit": 300})
        assert second.report()["limit"] is None
        ticket = second.reserve("model", 1, 1)
        assert second.dispatch(ticket, month)
        second.finish(ticket)
        with pytest.raises(BudgetError):
            second.set_limit(100, expected=20_000)
        second.set_limit(20_000, expected=None)
        assert second.report()["totals"]["requests"] == 20_001
        with pytest.raises(BudgetError, match="요청 한도"):
            second.reserve("model", 1, 1)


def test_zero_still_blocks_and_invalid_limits_never_enable_unlimited(tmp_path):
    with closing(BudgetLedger(tmp_path / "shared")) as ledger:
        ledger.start("red", {"month": "", "used": 0, "limit": 300})
        ledger.set_limit("off")
        ledger.set_limit(0)
        for invalid in (-1, "-1", 20_001, "of", None, False):
            with pytest.raises(BudgetError):
                ledger.set_limit(invalid)
        assert ledger.report()["limit"] == 0
        with pytest.raises(BudgetError, match="요청 한도"):
            ledger.reserve("model", 1, 1)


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


@pytest.mark.parametrize("request_limit", [10, "off"])
def test_dollar_holds_and_rate_snapshot_at_utc_rollover(tmp_path, monkeypatch, request_limit):
    month = "2030-01"
    monkeypatch.setattr(budget, "utc_month", lambda: month)
    ledger = BudgetLedger(tmp_path / "shared")
    ledger.start("first", {"month": "", "used": 0, "limit": 10})
    try:
        ledger.set_dollar_limit("0.001")
        ledger.set_limit(request_limit)
        ledger.set_price("gpt-4.1-mini", "10", "2", "20")
        first = ledger.reserve("gpt-4.1-mini", 60, 20)
        assert ledger.report()["totals"]["held_usd"] == "0.001"
        with pytest.raises(BudgetError, match="달러 예산"):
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
