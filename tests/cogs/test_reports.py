import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from redbot.cogs.reports import Reports
from redbot.core import Config
from redbot.core.utils.tunnel import Tunnel


@pytest.fixture
def reports(config, monkeypatch):
    monkeypatch.setattr(Config, "get_conf", lambda *args, **kwargs: config)
    return Reports(None)


def ticket(user_id, text, **extra):
    return {"report": {"user_id": user_id, "report": text, **extra}}


async def test_discord_deletion_anonymizes_every_matching_ticket(reports):
    group = reports.config.custom("REPORT")
    other = ticket(22, "keep this report")
    await group.set(
        {
            "1": {"1": ticket(11, "first", status="open"), "2": ticket(11, "second"), "3": other},
            "2": {"1": other, "2": ticket(11, "third")},
            "3": {"1": other, "2": {"report": {}}},
        }
    )

    await reports.red_delete_data_for_user(requester="discord_deleted_user", user_id=11)

    deleted = "[REPORT DELETED DUE TO DISCORD REQUEST]"
    assert await group.all() == {
        "1": {"1": ticket(0xDE1, deleted, status="open"), "2": ticket(0xDE1, deleted), "3": other},
        "2": {"1": other, "2": ticket(0xDE1, deleted)},
        "3": {"1": other, "2": {"report": {}}},
    }


@pytest.mark.parametrize("empty_groups", [{}, {"1": {}}])
async def test_discord_deletion_with_no_tickets(reports, empty_groups):
    group = reports.config.custom("REPORT")
    await group.set(empty_groups)
    before = await group.all()

    await reports.red_delete_data_for_user(requester="discord_deleted_user", user_id=11)

    assert await group.all() == before


@pytest.mark.parametrize("requester", ["owner", "user", "user_strict"])
async def test_other_deletion_requests_preserve_reports(reports, requester):
    group = reports.config.custom("REPORT")
    original = {"1": {"1": ticket(11, "keep this report")}}
    await group.set(original)

    await reports.red_delete_data_for_user(requester=requester, user_id=11)

    assert await group.all() == original


@pytest.mark.parametrize("read_error", [None, OSError, asyncio.CancelledError])
async def test_new_ticket_survives_concurrent_deletion(reports, driver, monkeypatch, read_error):
    group = reports.config.custom("REPORT")
    await group.set({"1": {"1": ticket(11, "existing")}})

    guild = Mock(id=1)
    author = guild.get_member.return_value
    author.id = 22
    message = SimpleNamespace(author=author, clean_content="new report", attachments=[])
    await reports.config.guild(guild).next_ticket.set(2)
    reports.bot = SimpleNamespace(embed_requested=AsyncMock(return_value=False))
    forwarded = asyncio.Event()
    monkeypatch.setattr(
        Tunnel, "message_forwarder", AsyncMock(side_effect=lambda **kw: forwarded.set())
    )

    # Let submission reach storage while deletion holds its snapshot.
    get = driver.get

    async def get_while_submitting(identifier):
        value = await get(identifier)
        if identifier == group.identifier_data:
            await forwarded.wait()
            if read_error is not None:
                raise read_error()
        return value

    async with asyncio.timeout(10):
        with monkeypatch.context() as patch:
            patch.setattr(driver, "get", get_while_submitting)
            deletion, number = await asyncio.gather(
                reports.red_delete_data_for_user(requester="discord_deleted_user", user_id=11),
                reports.send_report(None, message, guild),
                return_exceptions=True,
            )
        assert number == 2
        if read_error is None:
            assert deletion is None
        else:
            assert isinstance(deletion, read_error)
            await reports.red_delete_data_for_user(requester="discord_deleted_user", user_id=11)

    assert await group.all() == {
        "1": {
            "1": ticket(0xDE1, "[REPORT DELETED DUE TO DISCORD REQUEST]"),
            "2": ticket(22, "new report"),
        }
    }
