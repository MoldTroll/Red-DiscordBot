"""Offline tests of discord.py connection, socket, and audio-player boundaries."""

import asyncio
import io
import logging
import struct
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from redbot.cogs.voicechat import transport


def wav_sample():
    data = io.BytesIO()
    with wave.open(data, "wb") as writer:
        writer.setparams((1, 2, 16000, 0, "NONE", ""))
        writer.writeframes(bytes(640))
    return data.getvalue()


@pytest.fixture
def endpoint(monkeypatch):
    channel = Mock(spec=discord.VoiceChannel)
    guild = SimpleNamespace(id=1, me=SimpleNamespace(voice=None), voice_client=None)
    channel.guild = guild
    channel.permissions_for.return_value = SimpleNamespace(
        view_channel=True, connect=True, speak=True
    )
    monkeypatch.setattr(
        transport.lavalink, "get_player", Mock(side_effect=transport.lavalink.PlayerNotFound())
    )
    monkeypatch.setattr(transport, "version", lambda _: "0.1.7")
    monkeypatch.setattr(discord.opus.Decoder, "get_opus_version", lambda: "test")

    def init_client(voice, bot, target):
        voice._join_channel = voice.channel = target
        voice.handle = None
        voice.gateway = None
        voice.speakers = {}
        voice._connection = SimpleNamespace(
            mode=transport._MODE,
            dave_protocol_version=1,
            can_encrypt=True,
            is_connected=lambda: True,
            add_socket_listener=Mock(),
            remove_socket_listener=Mock(),
            disconnect=AsyncMock(),
        )
        voice.play = Mock()
        voice.stop = Mock()

    monkeypatch.setattr(transport._VoiceClient, "__init__", init_client)

    async def connect(**options):
        voice = guild.voice_client = options["cls"](None, channel)
        guild.me.voice = SimpleNamespace(
            channel=channel, deaf=False, self_deaf=False, mute=False, self_mute=False
        )
        return voice

    channel.connect = AsyncMock(side_effect=connect)

    async def disconnect(voice, *, force):
        assert guild.voice_client is voice
        guild.voice_client = None
        guild.me.voice = None
        voice.cleanup()

    monkeypatch.setattr(discord.VoiceClient, "disconnect", disconnect)
    return channel


async def test_join_play_then_close(endpoint):
    handle = await transport.connect_voice(endpoint, AsyncMock())
    voice = endpoint.guild.voice_client
    assert handle.channel is endpoint
    opts = endpoint.connect.await_args.kwargs
    assert opts["self_deaf"] is False and opts["self_mute"] is False
    assert opts["reconnect"] is False
    voice._connection.add_socket_listener.assert_called_once_with(handle._from_socket)
    playing = asyncio.create_task(handle.play_wav(wav_sample()))
    try:
        await asyncio.sleep(0)
        source = voice.play.call_args.args[0]
        assert len(source.read()) == 3840
        await asyncio.to_thread(voice.play.call_args.kwargs["after"], None)
        await asyncio.wait_for(playing, 1)
        source.cleanup()
    finally:
        await asyncio.gather(handle.close(), handle.close())
    voice._connection.remove_socket_listener.assert_called_once_with(handle._from_socket)
    assert endpoint.guild.voice_client is None
    assert handle.pump.done() and handle.receiver.worker.done()


async def test_cancel_playback_and_propagate_player_error(endpoint):
    handle = await transport.connect_voice(endpoint, AsyncMock())
    try:
        voice = handle.client
        playing = asyncio.create_task(handle.play_wav(wav_sample()))
        await asyncio.sleep(0)
        after = voice.play.call_args.kwargs["after"]
        with pytest.raises(RuntimeError, match="already playing"):
            await handle.play_wav(wav_sample())
        playing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await playing
        voice.stop.assert_called_once()
        after(None)  # the old player can finish after a cancellation
        playing = asyncio.create_task(handle.play_wav(wav_sample()))
        await asyncio.sleep(0)
        voice.play.call_args.kwargs["after"](ValueError("broken source"))
        with pytest.raises(ValueError, match="broken source"):
            await playing
    finally:
        await handle.close()


async def test_new_websocket_closes_handle_and_preserves_replacement(endpoint):
    handle = await transport.connect_voice(endpoint, AsyncMock())
    voice = handle.client
    voice.gateway = object()
    endpoint.guild.voice_client = replacement = Mock()
    ws = SimpleNamespace(CLIENT_DISCONNECT=13, SPEAKING=5)
    await voice._voice_event(ws, {"op": 9, "d": {}})
    await handle.close()
    assert endpoint.guild.voice_client is replacement
    replacement.disconnect.assert_not_called()
    assert handle.pump.done() and handle.receiver.worker.done()


async def test_join_cancellation_releases_only_captured_client(endpoint):
    connect = endpoint.connect.side_effect
    first = asyncio.Event()

    async def hanging_join(**kwargs):
        await connect(**kwargs)
        first.set()
        await asyncio.Event().wait()

    endpoint.connect.side_effect = hanging_join
    joining = asyncio.create_task(transport.connect_voice(endpoint, AsyncMock()))
    await asyncio.wait_for(first.wait(), 1)
    joining.cancel()
    with pytest.raises(asyncio.CancelledError):
        await joining
    assert endpoint.guild.voice_client is None


async def test_refuse_unencrypted_join(endpoint):
    connect = endpoint.connect.side_effect

    async def without_dave(**kwargs):
        voice = await connect(**kwargs)
        voice._connection.dave_protocol_version = 0
        return voice

    endpoint.connect.side_effect = without_dave
    with pytest.raises(RuntimeError, match="DAVE"):
        await transport.connect_voice(endpoint, AsyncMock())
    assert endpoint.guild.voice_client is None


async def test_sender_mapping_and_receive_gate(endpoint, monkeypatch):
    guild = endpoint.guild
    guild.get_member = lambda user: SimpleNamespace(
        bot=user == 9,
        voice=SimpleNamespace(channel=endpoint, self_mute=False, mute=False, suppress=False),
    )
    handle = await transport.connect_voice(endpoint, AsyncMock())
    voice = handle.client
    ws = SimpleNamespace(CLIENT_DISCONNECT=13, SPEAKING=5)
    voice.gateway = ws  # Already negotiated before connect_voice returned.
    try:
        for user in [7, 8, 9, 8]:
            await voice._voice_event(ws, {"op": 5, "d": {"user_id": str(user), "ssrc": 12}})
        assert voice.speakers == {12: 8}
        await voice._voice_event(ws, {"op": 13, "d": {"user_id": "8"}})
        assert not voice.speakers
        await voice._voice_event(ws, {"op": 5, "d": {"user_id": "8", "ssrc": 12}})
        packet = struct.pack(">BBHII", 0x80, 120, 13, 42, 12) + b"payload"
        monkeypatch.setattr(transport, "_decrypt_packet", decrypt := Mock(return_value=b"opus"))
        voice._connection.secret_key = bytes(32)
        voice._connection.dave_session = object()
        handle.receiver.feed = Mock()

        async def receive():
            handle._from_socket(packet)
            # Allow two polls of the packet queue.
            await asyncio.sleep(0.05)

        guild.me.voice.self_deaf = True
        await receive()
        decrypt.assert_not_called()
        guild.me.voice.self_deaf = False
        await receive()
        decrypt.assert_called_once_with(packet, bytes(32), voice._connection.dave_session, 8)
        assert handle.receiver.feed.call_args.args[:4] == (8, 12, 13, b"opus")
        voice._connection.can_encrypt = False
        await receive()
        handle.receiver.feed.assert_called_once()
        with pytest.raises(RuntimeError, match="DAVE"):
            await handle.play_wav(wav_sample())
    finally:
        await handle.close()


async def test_socket_registration_error_releases_connection(endpoint):
    connect = endpoint.connect.side_effect

    async def broken_listener(**kwargs):
        voice = await connect(**kwargs)
        voice._connection.add_socket_listener.side_effect = OSError("socket closed")
        return voice

    endpoint.connect.side_effect = broken_listener
    with pytest.raises(OSError, match="socket closed"):
        await transport.connect_voice(endpoint, AsyncMock())
    assert endpoint.guild.voice_client is None
    assert all(not task.get_name().startswith("VoiceChat ") for task in asyncio.all_tasks())


async def test_stale_gateway_cleanup_cannot_leave_replacement():
    guild = SimpleNamespace(voice_client=object(), change_voice_state=AsyncMock())
    state = object.__new__(transport._VoiceState)
    state.voice_client = SimpleNamespace(guild=guild)
    await state._voice_disconnect()
    assert state._expecting_disconnect
    guild.change_voice_state.assert_not_awaited()


async def test_gateway_and_callback_logs_omit_private_payloads(endpoint, caplog):
    gateway = logging.getLogger("discord.gateway")
    secret = "TEST_SECRET_DO_NOT_LOG"
    caplog.set_level(logging.DEBUG, logger="discord.gateway")
    callback_done = asyncio.Event()

    async def callback(user, pcm):
        callback_done.set()
        raise ValueError(secret)

    handle = await transport.connect_voice(endpoint, callback)
    try:
        endpoint.guild.get_member = lambda _: SimpleNamespace(
            bot=False,
            voice=SimpleNamespace(channel=endpoint, self_mute=False, mute=False, suppress=False),
        )
        # Exercise the real 2.7.1 voice websocket logging calls using dummy keys.
        ws = discord.gateway.DiscordVoiceWebSocket(AsyncMock(), asyncio.get_running_loop())
        for opcode in (ws.IDENTIFY, ws.RESUME):
            await ws.send_as_json({"op": opcode, "d": {"token": secret}})
        ws._connection = SimpleNamespace(dave_session=None)
        ws.load_secret_key = AsyncMock()
        await ws.received_message(
            {
                "op": ws.SESSION_DESCRIPTION,
                "d": {"mode": transport._MODE, "secret_key": secret, "dave_protocol_version": 0},
            }
        )
        handle.receiver.utterances.put_nowait((7, b"pcm"))
        await asyncio.wait_for(callback_done.wait(), 1)
    finally:
        await handle.close()
    for event in ("VOICE_SERVER_UPDATE", "VOICE_STATE_UPDATE"):
        gateway.debug(
            "For Shard ID %s: WebSocket Event: %s", 0, {"t": event, "d": {"token": secret}}
        )
    gateway.debug("Health diagnostic")
    assert "Health diagnostic" in caplog.text
    assert "VoiceChat utterance callback failed" in caplog.text
    assert secret not in caplog.text
    assert not any("websocket frame" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("replaced", [False, True])
async def test_failed_close_retries_only_owned_disconnect(endpoint, replaced):
    handle = await transport.connect_voice(endpoint, AsyncMock())
    voice = handle.client
    original_disconnect = voice.disconnect
    attempts = 0

    async def transient_disconnect(*, force):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("temporary gateway failure")
        await original_disconnect(force=force)

    voice.disconnect = transient_disconnect
    with pytest.raises(OSError, match="temporary gateway failure"):
        await handle.close()
    assert handle.pump.done() and handle.receiver.worker.done()
    assert endpoint.guild.voice_client is voice
    if replaced:
        endpoint.guild.voice_client = replacement = Mock()
    await asyncio.gather(handle.close(), handle.close())
    await handle.close()
    voice._connection.remove_socket_listener.assert_called_once()
    if replaced:
        assert attempts == 1 and endpoint.guild.voice_client is replacement
        replacement.disconnect.assert_not_called()
    else:
        assert attempts == 2 and endpoint.guild.voice_client is None


async def test_replaced_client_is_cleaned_even_during_incomplete_join(endpoint):
    connect = endpoint.connect.side_effect
    replacement = Mock()
    captured = None

    async def interrupted_join(**kwargs):
        nonlocal captured
        captured = await connect(**kwargs)
        captured._connection.is_connected = lambda: False
        captured.channel = None
        endpoint.guild.voice_client = replacement
        raise OSError("gateway interrupted")

    endpoint.connect.side_effect = interrupted_join
    with pytest.raises(OSError, match="gateway interrupted"):
        await transport.connect_voice(endpoint, AsyncMock())
    captured._connection.disconnect.assert_awaited_once_with(force=True, wait=False)
    assert endpoint.guild.voice_client is replacement
    replacement.disconnect.assert_not_called()


async def test_uncached_external_move_keeps_original_guild_ownership(endpoint):
    handle = await transport.connect_voice(endpoint, AsyncMock())
    handle.client.channel = None
    try:
        with pytest.raises(RuntimeError, match="disconnected"):
            await handle.play_wav(wav_sample())
    finally:
        await handle.close()
    assert endpoint.guild.voice_client is None
