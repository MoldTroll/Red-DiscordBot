"""전송 전후의 월 경계, 취소, SQLite 경합에서 사용량을 검증한다."""

import asyncio
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from unittest.mock import AsyncMock

import pytest

from redbot.cogs.voicechat import budget, services


REPLY = json.dumps(
    {
        "status": "completed",
        "model": "gpt-4.1-mini",
        "service_tier": "default",
        "usage": {
            "input_tokens": 55,
            "output_tokens": 180,
            "input_tokens_details": {"cached_tokens": 5},
        },
        "output": [
            {
                "type": "message",
                "content": [{"type": "output_text", "text": '{"text":"안녕","tone":"happy"}'}],
            }
        ],
    }
).encode()
TURNS = [services.Turn("A", "00:00", "안녕")]


@pytest.fixture
def ledger(tmp_path):
    ledger = budget.BudgetLedger(budget.budget_directory(tmp_path))
    ledger.start("red", {"month": "", "used": 0, "limit": 1})
    try:
        yield ledger
    finally:
        ledger.close()


@pytest.mark.parametrize("rollover_check", [1, 2])
async def test_dispatch_uses_new_month_after_permission_check(ledger, monkeypatch, rollover_check):
    month = "2030-12"
    monkeypatch.setattr(budget, "utc_month", lambda: month)
    checks = 0

    async def permitted():
        nonlocal checks, month
        checks += 1
        if checks == rollover_check:
            month = "2031-01"
        return True

    sent = []

    async def request(*args, **kwargs):
        sent.append(month)
        return REPLY

    monkeypatch.setattr(services, "_request", request)
    engine = services.CharacterEngine(None, "example", "gpt-4.1-mini", budget=ledger)
    await engine.respond("예시", TURNS, can_send=permitted)
    with pytest.raises(services.ServiceError, match="한도"):
        await engine.respond("예시", TURNS, can_send=permitted)
    assert sent == ["2031-01"]
    assert ledger.report()["totals"]["requests"] == 1
    month = "2030-12"
    assert ledger.report()["totals"]["requests"] == 0


@pytest.mark.parametrize(
    ("sent", "unlock_before_return", "unload"),
    [(False, True, False), (True, True, False), (True, False, False), (True, False, True)],
)
async def test_cancel_with_transient_writer_keeps_proven_outcome(
    tmp_path, ledger, monkeypatch, sent, unlock_before_return, unload
):
    # 전송 전 취소와 응답을 받은 뒤의 취소를 같은 SQLite 쓰기 잠금으로 재현한다.
    loop = asyncio.get_running_loop()
    entered, blocked = asyncio.Event(), asyncio.Event()
    ledger.set_price("gpt-4.1-mini", "2", "1", "4")
    operation = "finish" if sent else "release"
    accounting = getattr(ledger, operation)

    def observe(*args):
        try:
            return accounting(*args)
        except sqlite3.OperationalError as exc:
            assert budget.is_busy(exc)
            loop.call_soon_threadsafe(blocked.set)
            raise

    monkeypatch.setattr(ledger, operation, observe)
    with closing(sqlite3.connect(ledger.path)) as writer:

        async def permitted():
            if not sent:
                writer.execute("BEGIN IMMEDIATE")
                entered.set()
                await asyncio.Event().wait()
            return True

        async def response(*args, **kwargs):
            writer.execute("BEGIN IMMEDIATE")
            entered.set()
            return REPLY

        request = AsyncMock(side_effect=response)
        monkeypatch.setattr(services, "_request", request)
        engine = services.CharacterEngine(None, "example", "gpt-4.1-mini", budget=ledger)
        task = asyncio.create_task(engine.respond("예시", TURNS, can_send=permitted))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            task.cancel()
            await asyncio.wait_for(blocked.wait(), 3)
            if unlock_before_return:
                writer.rollback()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
            if not unlock_before_return:
                if unload:
                    await asyncio.to_thread(ledger.close)
                await asyncio.sleep(2)
                (receipt,) = ledger.directory.glob("*.usage")
                assert json.loads(receipt.read_bytes()) == [
                    "gpt-4.1-mini",
                    55,
                    180,
                    5,
                    True,
                    [0, 0],
                ]
        finally:
            writer.rollback()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    if not unlock_before_return:
        # 한도 초과로 다음 거래가 롤백되어도 아직 확정하지 못한 사용량은 보존한다.
        if not unload:
            with pytest.raises(budget.BudgetError, match="한도"):
                ledger.reserve("gpt-4.1-mini", 1, 1)
        (tmp_path / "voicechat.json").write_text("{}", encoding="utf-8")
        cli = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys\nfrom pathlib import Path\nfrom redbot.core import data_manager\n"
                "from redbot.cogs.voicechat.configure import main\n"
                "data_manager.config_file = Path(sys.argv[1]) / 'config.json'\n"
                "sys.exit(main(['--directory', sys.argv[1], 'budget', 'usage']))",
                str(tmp_path),
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        report = json.loads(cli.stdout)
        assert report["live"] == ([] if unload else ["red"])
        assert not list(ledger.directory.glob("*.usage"))
    else:
        report = ledger.report()
    totals = report["totals"]
    assert totals["requests"] == request.await_count == int(sent)
    assert (totals["input_tokens"], totals["output_tokens"]) == ((55, 180) if sent else (0, 0))
    assert totals["pending"] == 0
    assert totals["known_usd"] == ("0.000825" if sent else "0")
    if not sent:
        assert ledger.reserve("gpt-4.1-mini", 1, 1)


def test_peer_recovers_confirmed_unsent_release_after_lock(ledger):
    peer = budget.BudgetLedger(ledger.directory)
    peer.start("peer", {"month": "", "used": 0, "limit": 1})
    try:
        ticket = ledger.reserve("gpt-4.1-mini", 1, 1)
        assert ledger.dispatch(ticket, budget.utc_month())
        with closing(sqlite3.connect(ledger.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            with pytest.raises(sqlite3.OperationalError) as exc:
                ledger.release(ticket)
            assert budget.is_busy(exc.value)
        assert peer.reserve("gpt-4.1-mini", 1, 1)
        assert peer.report()["totals"]["requests"] == 1
    finally:
        peer.close()


def test_close_recovers_undispatched_reservation(ledger):
    ledger.reserve("gpt-4.1-mini", 1, 1)
    ledger.close()
    assert ledger.report()["totals"]["requests"] == 0


def test_settlement_does_not_recreate_ticket_missing_from_restored_database(ledger, tmp_path):
    snapshot = tmp_path / "snapshot.sqlite3"
    with closing(sqlite3.connect(ledger.path)) as original, closing(
        sqlite3.connect(snapshot)
    ) as copy:
        original.backup(copy)
    ticket = ledger.reserve("gpt-4.1-mini", 55, 180)
    assert ledger.dispatch(ticket, budget.utc_month())
    with closing(sqlite3.connect(ledger.path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError) as exc:
            ledger.finish(ticket, "gpt-4.1-mini", 55, 180, 5, True, (0, 0))
        assert budget.is_busy(exc.value)
        ledger.close()
    snapshot.replace(ledger.path)
    restored = budget.BudgetLedger(ledger.directory, expected_generation=ledger.generation)
    assert restored.report()["totals"]["requests"] == 0
    assert not list(ledger.directory.glob("*.usage"))


async def test_reused_connection_rechecks_permission_before_headers(ledger, monkeypatch):
    import aiohttp
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    received = []
    allowed = True

    async def permitted():
        return allowed

    async def handler(request):
        received.append(request.method)
        return web.Response(body=REPLY, content_type="application/json")

    async def revoke(*args):
        nonlocal allowed
        allowed = False

    trace = services.request_trace_config()
    trace.on_connection_reuseconn.append(revoke)
    app = web.Application()
    app.router.add_route("*", "/responses", handler)
    async with TestServer(app) as server, aiohttp.ClientSession(trace_configs=[trace]) as client:
        endpoint = server.make_url("/responses")
        monkeypatch.setattr(services, "_RESPONSES_URL", endpoint)
        async with client.get(endpoint) as response:
            await response.read()
        engine = services.CharacterEngine(client, "example", "gpt-4.1-mini", budget=ledger)
        with pytest.raises(services.ServiceError, match="permitted"):
            await engine.respond("예시", TURNS, can_send=permitted)
    assert not allowed and received == ["GET"]
    assert ledger.report()["totals"]["requests"] == 0
