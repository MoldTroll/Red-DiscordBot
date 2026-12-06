"""discord.py 연결, 소켓과 오디오 플레이어의 상호작용을 오프라인에서 검증한다."""

import asyncio
import io
import logging
import struct
import threading
import time
import wave
from operator import attrgetter
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import discord
import pytest

from redbot.cogs.voicechat import transport
from redbot.cogs.voicechat.services import PCM_TYPE, Reply, ServiceError, WorkerClient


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
    guild.get_member = lambda _: SimpleNamespace(
        bot=False,
        voice=SimpleNamespace(channel=channel, self_mute=False, mute=False, suppress=False),
    )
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
        voice.failed_join = False
        voice.gateway = None
        voice.speakers = {}
        voice._connection = SimpleNamespace(
            mode=transport._MODE,
            dave_protocol_version=1,
            dave_session=SimpleNamespace(get_epoch_authenticator=lambda: b"epoch"),
            can_encrypt=True,
            is_connected=lambda: True,
            add_socket_listener=Mock(),
            remove_socket_listener=Mock(),
            stop_connecting=Mock(return_value=asyncio.gather()),
            disconnect=AsyncMock(),
        )

        async def release(*, force, wait):
            if guild.voice_client is voice:
                guild.voice_client = None
                guild.me.voice = None

        voice._connection._leave_error = None
        voice._connection.disconnect.side_effect = release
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
        assert source.read() == b""
        await asyncio.to_thread(voice.play.call_args.kwargs["after"], None)
        await asyncio.wait_for(playing, 1)
        source.cleanup()
    finally:
        await asyncio.gather(handle.close(), handle.close())
    voice._connection.remove_socket_listener.assert_called_once_with(handle._from_socket)
    assert endpoint.guild.voice_client is None
    assert handle.pump.done() and handle.receiver.worker.done()


@pytest.mark.parametrize("ending", ["clean", "truncated", "cancel"])
async def test_pcm_plays_before_http_ends_and_aborts_on_failure(endpoint, ending, caplog):
    caplog.set_level(logging.INFO, logger=transport.log.name)
    handle = await transport.connect_voice(endpoint, AsyncMock())
    voice = handle.client
    started = asyncio.Event()
    resume = asyncio.Event()
    voice.play.side_effect = lambda *args, **kwargs: started.set()
    requests = []

    async def synthesize(request):
        requests.append(request.headers["Accept"])
        assert request.headers["Authorization"] == "Bearer mock"
        assert await request.json() == {"text": "반가워요!", "tone": "happy"}
        response = web.StreamResponse(headers={"Content-Type": PCM_TYPE})
        await response.prepare(request)
        pcm = struct.pack("<h", 1234) * 1440
        for chunk in [pcm[:2], pcm[2:]]:
            header = len(chunk).to_bytes(4, "big")
            await response.write(header[:1])
            await response.write(header[1:] + chunk)
        # 앞부분을 실제로 읽을 때까지 나머지 응답을 보내지 않는다.
        await resume.wait()
        if ending == "clean":
            await response.write(b"\x00\x00\x00\x02" + pcm[:2] + bytes(4))
        return response

    app = web.Application()
    app.router.add_post("/synthesize", synthesize)
    async with TestServer(app) as server, aiohttp.ClientSession() as http:
        tts = WorkerClient(http, str(server.make_url("/")), "mock")

        async def play():
            now = time.monotonic()
            async with tts.synthesize_stream(Reply("반가워요!", "happy")) as blocks:
                await handle.play_pcm(blocks, AsyncMock(return_value=True), now)

        task = asyncio.create_task(play())
        try:
            async with asyncio.timeout(3):
                await started.wait()
                source = voice.play.call_args.args[0]
                after = voice.play.call_args.kwargs["after"]
                for _ in range(3):
                    assert await asyncio.to_thread(source.read) == struct.pack("<h", 1234) * 1920
                assert await asyncio.to_thread(source.read) == bytes(3840)
                if ending == "cancel":
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                else:
                    resume.set()
                    if ending == "truncated":
                        with pytest.raises(ServiceError, match="Truncated"):
                            await task
                    else:
                        while source.frames.empty():
                            await asyncio.sleep(0.001)
                        assert source.read() == struct.pack("<h", 1234) * 4 + bytes(3832)
                        assert source.read() == b""
                if ending != "clean":
                    voice.stop.assert_called_once()
                after(None)
                if ending == "clean":
                    await task
                    assert "underruns=1" in caplog.text
                assert caplog.text.count("Voice PCM playback complete") == (ending == "clean")
                assert "반가워요" not in caplog.text
        finally:
            task.cancel()
            resume.set()
            await asyncio.gather(task, return_exceptions=True)
            await handle.close()
    assert requests == [PCM_TYPE]


async def test_play_pcm_rechecks_permission_after_initial_buffer(endpoint):
    handle = await transport.connect_voice(endpoint, AsyncMock())
    permitted = AsyncMock(return_value=True)

    async def blocks():
        yield b"\x01\x00"
        assert not handle.client.play.called
        permitted.return_value = False
        yield bytes(2880)

    try:
        with pytest.raises(RuntimeError, match="no longer permitted"):
            await handle.play_pcm(blocks(), permitted, time.monotonic())
        permitted.assert_awaited_once()
        handle.client.play.assert_not_called()
    finally:
        await handle.close()


@pytest.mark.parametrize("stream", [False, True])
async def test_player_stop_without_source_eof_is_not_success(endpoint, stream):
    handle = await transport.connect_voice(endpoint, AsyncMock())

    async def blocks():
        yield bytes(2880)

    def stop_early(source, *, after):
        assert source.read()
        after(None)

    handle.client.play.side_effect = stop_early
    try:
        with pytest.raises(RuntimeError, match="ended prematurely"):
            if stream:
                await handle.play_pcm(blocks(), AsyncMock(return_value=True), time.monotonic())
            else:
                await handle.play_wav(wav_sample())
        assert handle.playback is None
    finally:
        await handle.close()


async def test_playback_discards_partial_utterances_and_late_packets(endpoint, monkeypatch):
    handle = await transport.connect_voice(endpoint, AsyncMock(), consent_for={8: object()}.get)
    voice = handle.client
    voice.speakers[12] = 8
    voice._connection.secret_key = bytes(32)
    authenticate = Mock(return_value=b"frame")
    monkeypatch.setattr(transport, "_authenticate_packet", authenticate)
    handle.receiver.feed = Mock()
    packet = struct.pack(">BBHII", 0x80, 120, 13, 42, 12) + b"payload"
    try:
        handle._from_socket(packet)
        delayed = handle.packets.get_nowait()
        # 재생이 시작될 때 수신 버퍼에 있던 발화가 다음 발화에 합쳐지지 않아야 한다.
        voice.play.side_effect = lambda *args, **kwargs: handle.receiver.streams.update(
            {8: Mock()}
        )
        playing = asyncio.create_task(handle.play_wav(wav_sample()))
        await asyncio.sleep(0)
        assert not handle.receiver.streams
        assert not handle._can_listen()
        handle._from_socket(packet)
        assert handle.packets.empty()
        delayed = (time.monotonic(), *delayed[1:])
        source = voice.play.call_args.args[0]
        assert source.read() and not source.read()
        voice.play.call_args.kwargs["after"](None)
        await asyncio.wait_for(playing, 1)
        assert handle._can_listen()
        # 수신 스레드가 재생 중 받은 패킷을 종료 뒤에 큐에 넣는 순서를 재현한다.
        handle.packets.put_nowait(delayed)
        await asyncio.sleep(0.05)
        authenticate.assert_not_called()
        handle._from_socket(packet)
        await asyncio.sleep(0.05)
        authenticate.assert_called_once_with(packet, bytes(32))
        handle.receiver.feed.assert_called_once()
    finally:
        await handle.close()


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
        after(None)  # 이전 플레이어의 종료 통지는 취소 뒤에 도착할 수 있다.
        playing = asyncio.create_task(handle.play_wav(wav_sample()))
        await asyncio.sleep(0)
        voice.play.call_args.kwargs["after"](ValueError("broken source"))
        with pytest.raises(ValueError, match="broken source"):
            await playing
    finally:
        await handle.close()


def mock_udp(voice):
    # 실제 SDK의 패킷 송신 경로를 사용하되 암호화와 소켓은 메모리로 대체한다.
    sent = []
    state = object.__new__(transport._VoiceState)
    state.voice_client = voice
    state.socket = SimpleNamespace(sendall=sent.append)
    voice._connection.send_packet = state.send_packet
    voice.sequence = voice.timestamp = 0
    voice._get_voice_packet = lambda opus: opus
    return sent


@pytest.mark.parametrize("denial", ["lost", "error", "missing"])
async def test_udp_checks_permission_after_encoding_and_blocks_until_player_exits(
    endpoint, denial
):
    allowed = True

    def permit():
        if not allowed and denial == "error":
            raise ValueError("private")
        return allowed

    handle = await transport.connect_voice(
        endpoint, AsyncMock(), can_play=None if denial == "missing" else permit
    )
    voice = handle.client
    sent = mock_udp(voice)

    def encode(opus):
        nonlocal allowed
        if opus == b"revoked":
            allowed = False
        return opus

    voice._get_voice_packet = encode
    playing = asyncio.create_task(handle.play_wav(wav_sample()))
    try:
        await asyncio.sleep(0)
        after = voice.play.call_args.kwargs["after"]
        if denial != "missing":
            await asyncio.to_thread(voice.send_audio_packet, b"first", encode=False)
            assert sent == [b"first"]
            sent.clear()
        with pytest.raises(RuntimeError, match="no longer permitted") as exc:
            await asyncio.to_thread(voice.send_audio_packet, b"revoked", encode=False)
        assert exc.value.__context__ is None

        # 다음 응답의 참여자가 유효해도 이전 플레이어는 남은 프레임을 보낼 수 없다.
        allowed = True
        handle.can_play = permit
        await asyncio.to_thread(voice.send_audio_packet, b"old", encode=False)
        assert sent == []
        with pytest.raises(RuntimeError, match="already playing"):
            await handle.play_wav(wav_sample())
        after(exc.value)
        with pytest.raises(RuntimeError, match="no longer permitted"):
            await playing

        playing = asyncio.create_task(handle.play_wav(wav_sample()))
        await asyncio.sleep(0)
        await asyncio.to_thread(voice.send_audio_packet, b"new", encode=False)
        assert sent == [b"new"]
        source = voice.play.call_args.args[0]
        assert source.read() and not source.read()
        voice.play.call_args.kwargs["after"](None)
        await playing
    finally:
        playing.cancel()
        await asyncio.gather(playing, return_exceptions=True)
        await handle.close()


async def test_cancelled_audio_thread_finishes_sending_before_next_play(endpoint, monkeypatch):
    handle = await transport.connect_voice(endpoint, AsyncMock(), can_play=lambda: True)
    voice = handle.client
    # 재생과 중단은 discord.py의 실제 스레드에서 실행한다.
    del voice.play, voice.stop
    voice._player = None
    loop = asyncio.get_running_loop()
    voice.client = SimpleNamespace(loop=loop)
    voice._connection.ws = SimpleNamespace(speak=AsyncMock())
    sent = mock_udp(voice)
    reading = asyncio.Event()
    release = threading.Event()

    class Source(discord.AudioSource):
        def __init__(self, marker):
            self.marker = marker

        def is_opus(self):
            return True

        def read(self):
            marker, self.marker = self.marker, b""
            self.exhausted = not marker
            if marker == b"first":
                loop.call_soon_threadsafe(reading.set)
                assert release.wait(3)
            return marker

    monkeypatch.setattr(transport, "_WavSource", Source)
    try:
        first = asyncio.create_task(handle.play_wav(b"first"))
        await asyncio.wait_for(reading.wait(), 2)
        player = voice._player
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        with pytest.raises(RuntimeError, match="already playing"):
            await handle.play_wav(b"next")

        release.set()
        await asyncio.to_thread(player.join, 2)
        assert not player.is_alive()
        first_packets = list(sent)
        await asyncio.wait_for(handle.play_wav(b"next"), 2)
        assert not first_packets
        assert sent[len(first_packets) :] == [b"next", *([discord.player.OPUS_SILENCE] * 5)]
    finally:
        release.set()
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
    handle = await transport.connect_voice(endpoint, AsyncMock(), consent_for={8: object()}.get)
    voice = handle.client
    ws = SimpleNamespace(CLIENT_DISCONNECT=13, SPEAKING=5)
    voice.gateway = ws  # connect_voice가 반환될 때 게이트웨이 협상은 끝난 상태다.
    try:
        for user in [7, 8, 9, 8]:
            await voice._voice_event(ws, {"op": 5, "d": {"user_id": str(user), "ssrc": 12}})
        assert voice.speakers == {12: 8}
        await voice._voice_event(ws, {"op": 13, "d": {"user_id": "8"}})
        assert not voice.speakers
        await voice._voice_event(ws, {"op": 5, "d": {"user_id": "8", "ssrc": 12}})
        packet = struct.pack(">BBHII", 0x80, 120, 13, 42, 12) + b"payload"
        authenticate = Mock(return_value=b"frame")
        monkeypatch.setattr(transport, "_authenticate_packet", authenticate)
        voice._connection.secret_key = bytes(32)
        handle.receiver.feed = Mock()

        async def receive():
            handle._from_socket(packet)
            # 수신 작업이 패킷 큐를 두 번 확인할 시간을 준다.
            await asyncio.sleep(0.05)

        guild.me.voice.self_deaf = True
        await receive()
        authenticate.assert_not_called()
        guild.me.voice.self_deaf = False
        await receive()
        authenticate.assert_called_once_with(packet, bytes(32))
        source, sequence, frame, _ = handle.receiver.feed.call_args.args
        assert (source.user_id, source.ssrc, sequence, frame) == (8, 12, 13, b"frame")
        assert source.consent is handle.consent_for(8)
        voice._connection.can_encrypt = False
        await receive()
        handle.receiver.feed.assert_called_once()
        with pytest.raises(RuntimeError, match="DAVE"):
            await handle.play_wav(wav_sample())
    finally:
        await handle.close()


async def test_socket_admission_and_queued_packets_require_same_consent(endpoint, monkeypatch):
    handle = await transport.connect_voice(endpoint, AsyncMock())
    packet = struct.pack(">BBHII", 0x80, 120, 13, 42, 12) + b"payload"
    authenticate = Mock(return_value=b"frame")
    monkeypatch.setattr(transport, "_authenticate_packet", authenticate)
    handle.client._connection.secret_key = bytes(32)
    handle.receiver.feed = Mock()
    try:
        handle.client.speakers[12] = 8
        handle._from_socket(packet)
        assert handle.packets.empty()

        # 값이 같은 객체도 재동의 전후로 교환해서 쓸 수 없다.
        tokens = {7: ["join"]}
        handle.consent_for = tokens.get
        handle._from_socket(packet)
        del handle.client.speakers[12]
        tokens[8] = ["join"]
        handle._from_socket(packet)
        assert handle.packets.empty()

        handle.client.speakers[12] = 8
        handle._from_socket(packet)
        assert handle.packets.qsize() == 1
        del tokens[8]
        handle._from_socket(packet)
        assert handle.packets.qsize() == 1
        tokens[8] = ["join"]
        handle._from_socket(packet)
        await asyncio.sleep(0.05)
        authenticate.assert_called_once()
        handle.receiver.feed.assert_called_once()
        assert handle.receiver.feed.call_args.args[0].consent is tokens[8]
    finally:
        await handle.close()


async def test_mapping_changed_during_socket_callback_drops_old_packet(endpoint):
    tokens = {7: object(), 8: object()}
    left = Mock()
    handle = await transport.connect_voice(
        endpoint, AsyncMock(), consent_for=tokens.get, on_leave=left
    )
    voice = handle.client
    ws = voice.gateway = SimpleNamespace(CLIENT_DISCONNECT=13, SPEAKING=5)
    voice.speakers[12] = 8
    captured = threading.Event()
    resume = threading.Event()

    def pause(user_id):
        captured.set()
        assert resume.wait(3)
        return tokens[user_id]

    handle.consent_for = pause
    packet = struct.pack(">BBHII", 0x80, 120, 13, 42, 12) + b"payload"
    try:
        thread = threading.Thread(target=handle._from_socket, args=(packet,))
        thread.start()
        assert captured.wait(1)
        await voice._voice_event(ws, {"op": 13, "d": {"user_id": "8"}})
        left.assert_called_once_with(8)
        for user_id in (7, 8):
            await voice._voice_event(ws, {"op": 5, "d": {"user_id": str(user_id), "ssrc": 12}})
        tokens[8] = object()
        resume.set()
        thread.join(1)
        assert not thread.is_alive()
        assert handle.packets.empty()
        handle._from_socket(packet)
        assert handle.packets.qsize() == 1
        handle.forget(8)
        assert handle.packets.empty()
    finally:
        resume.set()
        await handle.close()


async def test_stop_between_pcm_permission_and_player_start(endpoint):
    handle = await transport.connect_voice(endpoint, AsyncMock())

    async def blocks():
        yield bytes(2880)

    async def permit():
        asyncio.get_running_loop().call_soon(handle.stop_playback)
        return True

    try:
        with pytest.raises(asyncio.CancelledError):
            await handle.play_pcm(blocks(), permit, time.monotonic())
        handle.client.play.assert_not_called()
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


def queue_utterance(handle, user_id, pcm):
    # 연결 테스트에서 지터·Opus 단계를 건너뛰고 실제 발화 완료 경로를 사용한다.
    handle.client.speakers[user_id] = user_id
    source = handle.receiver.source_for(user_id)
    assert source is not None
    stream = transport._Stream(source, 0, 0, decoder=Mock(), pcm=bytearray(pcm))
    handle.receiver._finish(stream)


async def test_cancelled_callback_child_keeps_delivering(endpoint):
    delivered = []
    done = asyncio.Event()

    async def callback(user, pcm, token):
        delivered.append((user, pcm))
        if pcm == b"first":
            child = asyncio.create_task(asyncio.sleep(0))
            child.cancel()
            await child
        else:
            done.set()

    handle = await transport.connect_voice(
        endpoint, callback, consent_for={7: object(), 8: object(), 9: object()}.get
    )
    try:
        for user_id, pcm in [(7, b"first"), (8, b"second")]:
            queue_utterance(handle, user_id, pcm)
        await asyncio.wait_for(done.wait(), 1)
        assert delivered == [(7, b"first"), (8, b"second")]
        assert not handle.receiver.worker.done()
    finally:
        await handle.close()


async def test_close_completes_when_callback_handles_cancellation(endpoint):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def callback(user, pcm, token):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()

    handle = await transport.connect_voice(
        endpoint, callback, consent_for={7: object(), 8: object(), 9: object()}.get
    )
    try:
        queue_utterance(handle, 7, b"first")
        await asyncio.wait_for(started.wait(), 1)
        await asyncio.wait_for(handle.close(), 1)
        assert cancelled.is_set() and handle.receiver.worker.done()
        assert endpoint.guild.voice_client is None
    finally:
        if not handle.receiver.worker.done():
            handle.receiver.worker.cancel()
        await handle.close()


@pytest.mark.parametrize(
    ("owner", "field", "value"),
    [
        ("channel.guild.me.voice", "deaf", True),
        ("channel.guild.me.voice", "self_deaf", True),
        ("channel.guild.me.voice", "channel", None),
        ("channel.guild", "voice_client", None),
        ("client", "channel", None),
        ("client._connection", "is_connected", lambda: False),
        ("client._connection", "can_encrypt", False),
    ],
)
async def test_queued_utterance_rechecks_listening_state(
    endpoint, monkeypatch, owner, field, value
):
    first_started = asyncio.Event()
    release = asyncio.Event()
    changed = asyncio.Event()
    delivered = []

    async def callback(user, pcm, token):
        delivered.append((user, pcm))
        if pcm == b"first":
            first_started.set()
            await release.wait()
            # 수신 루프의 다음 점검 전에 대기 발화 전달이 재개되는 순서를 재현한다.
            state.setattr(attrgetter(owner)(handle), field, value)
            changed.set()

    handle = await transport.connect_voice(
        endpoint, callback, consent_for={7: object(), 8: object(), 9: object()}.get
    )
    try:
        with monkeypatch.context() as state:
            queue_utterance(handle, 7, b"first")
            await asyncio.wait_for(first_started.wait(), 1)
            queue_utterance(handle, 8, b"second")
            release.set()
            await asyncio.wait_for(changed.wait(), 1)
            assert handle.receiver.utterances.empty()
            assert delivered == [(7, b"first")]
    finally:
        await handle.close()


async def test_same_ssrc_rejoin_discards_only_departed_speakers_queued_audio(endpoint):
    delivered = []
    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    async def callback(user_id, pcm, token):
        delivered.append((user_id, pcm))
        if pcm == b"first":
            started.set()
            await release.wait()
        elif pcm == b"new":
            finished.set()

    handle = await transport.connect_voice(
        endpoint, callback, consent_for={7: object(), 8: object(), 9: object()}.get
    )
    voice = handle.client
    ws = voice.gateway = SimpleNamespace(CLIENT_DISCONNECT=13, SPEAKING=5)
    try:
        queue_utterance(handle, 7, b"first")
        await asyncio.wait_for(started.wait(), 1)
        queue_utterance(handle, 8, b"old")
        queue_utterance(handle, 7, b"second")
        queue_utterance(handle, 9, b"third")
        await voice._voice_event(ws, {"op": ws.CLIENT_DISCONNECT, "d": {"user_id": "8"}})
        await voice._voice_event(ws, {"op": ws.SPEAKING, "d": {"user_id": "8", "ssrc": 8}})
        assert voice.speakers[8] == 8
        queue_utterance(handle, 8, b"new")
        release.set()
        await asyncio.wait_for(finished.wait(), 1)
        assert delivered == [(7, b"first"), (7, b"second"), (9, b"third"), (8, b"new")]
    finally:
        await handle.close()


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

    async def callback(user, pcm, token):
        callback_done.set()
        raise ValueError(secret)

    handle = await transport.connect_voice(
        endpoint, callback, consent_for={7: object(), 8: object(), 9: object()}.get
    )
    try:
        # 테스트용 키로 discord.py 2.7.1 웹소켓의 실제 로깅 경로를 실행한다.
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
        queue_utterance(handle, 7, b"pcm")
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


def sdk_state(voice):
    # 로컬 길드 캐시와 실제 SDK 연결 상태를 묶어 퇴장과 소켓 정리를 검증한다.
    guild = voice.guild
    voice.channel._get_voice_client_key.return_value = (guild.id, "guild_id")
    voice._state = SimpleNamespace(
        _remove_voice_client=lambda key: setattr(guild, "voice_client", None)
    )
    state = voice._connection = transport._VoiceState(voice)
    return state


@pytest.mark.parametrize("failure", ["gateway", "timeout"])
@pytest.mark.parametrize("replaced", [False, True])
async def test_failed_close_retries_only_owned_disconnect(endpoint, replaced, failure):
    handle = await transport.connect_voice(endpoint, AsyncMock())
    voice = handle.client
    guild = endpoint.guild
    state = sdk_state(voice)
    state.state = transport.ConnectionFlowState.connected
    state.timeout = 0.05
    state.ws = SimpleNamespace(close=AsyncMock())
    attempts = 0

    async def leave(*, channel):
        nonlocal attempts
        assert channel is None
        attempts += 1
        if attempts == 1:
            if failure == "gateway":
                raise OSError("temporary gateway failure")
            return
        guild.me.voice = None
        await state.voice_state_update({"channel_id": None})

    guild.change_voice_state = AsyncMock(side_effect=leave)
    with pytest.raises(OSError if failure == "gateway" else asyncio.TimeoutError):
        await handle.close()
    assert handle.pump.done() and handle.receiver.worker.done()
    state.ws.close.assert_awaited_once()
    await asyncio.to_thread(state._socket_reader.join, 1)
    assert not state._socket_reader.is_alive()
    assert guild.voice_client is voice
    if replaced:
        guild.voice_client = replacement = Mock()
    await asyncio.gather(handle.close(), handle.close())
    await handle.close()
    if replaced:
        assert attempts == 1 and guild.voice_client is replacement
        replacement.disconnect.assert_not_called()
    else:
        assert attempts == 2 and guild.voice_client is None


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


async def test_poller_close_without_gateway_confirmation_retains_owner(endpoint):
    guild = endpoint.guild
    voice = await endpoint.connect(cls=transport._VoiceClient)
    state = sdk_state(voice)
    state.timeout = 0.05
    state.state = transport.ConnectionFlowState.connected
    state.ws = SimpleNamespace(
        close=AsyncMock(),
        poll_event=AsyncMock(side_effect=discord.ConnectionClosed(None, shard_id=None, code=1000)),
    )
    guild.change_voice_state = AsyncMock()
    try:
        state._runner = asyncio.create_task(state._poll_voice_ws(reconnect=False))
        await asyncio.wait_for(state._runner, 1)
        assert isinstance(state._leave_error, asyncio.TimeoutError)
        assert guild.voice_client is voice

        async def acknowledge(*, channel):
            assert channel is None
            guild.me.voice = None
            await state.voice_state_update({"channel_id": None})

        guild.change_voice_state.side_effect = acknowledge
        await voice.disconnect(force=True)
        assert guild.voice_client is None
        assert guild.change_voice_state.await_count == 2
    finally:
        state._socket_reader.stop()
        await asyncio.to_thread(state._socket_reader.join, 1)


async def test_final_disconnect_prevents_poller_resume_during_leave(endpoint):
    guild = endpoint.guild
    handle = await transport.connect_voice(endpoint, AsyncMock())
    voice = handle.client
    state = sdk_state(voice)
    state.timeout = 2
    state.state = transport.ConnectionFlowState.connected
    polling = asyncio.Event()
    leave_sent = asyncio.Event()
    joined = asyncio.get_running_loop().create_future()

    async def poll_event():
        polling.set()
        await leave_sent.wait()
        raise discord.ConnectionClosed(None, shard_id=None, code=4015)

    async def change_voice_state(*, channel, **kwargs):
        if channel is None:
            leave_sent.set()
        else:
            joined.set_result(channel)

    guild.change_voice_state = AsyncMock(side_effect=change_voice_state)
    state.ws = SimpleNamespace(close=AsyncMock(), poll_event=poll_event)
    poller = state._runner = asyncio.create_task(state._poll_voice_ws(reconnect=False))
    try:
        await asyncio.wait_for(polling.wait(), 1)
        closing = asyncio.create_task(handle.close())
        await asyncio.wait_for(leave_sent.wait(), 1)
        # 퇴장 응답을 보류한 상태에서 실제 폴러가 종료되거나 재입장을 보낼 때까지 기다린다.
        done, _ = await asyncio.wait(
            (poller, joined), timeout=1, return_when=asyncio.FIRST_COMPLETED
        )
        assert poller in done and not joined.done()
        assert guild.voice_client is voice and not closing.done()
    finally:
        poller.cancel()
        await asyncio.gather(poller, return_exceptions=True)
        joined.cancel()
        guild.me.voice = None
        await state.voice_state_update({"channel_id": None})
        await asyncio.wait_for(handle.close(), 1)
        await asyncio.to_thread(state._socket_reader.join, 1)
    guild.change_voice_state.assert_awaited_once_with(channel=None)
    assert guild.voice_client is None


@pytest.mark.parametrize("worker", ["poller", "connector"])
async def test_public_close_preserves_sdk_leave_already_waiting_for_ack(endpoint, worker):
    handle = await transport.connect_voice(endpoint, AsyncMock())
    voice = handle.client
    guild = endpoint.guild
    state = sdk_state(voice)
    state.state = transport.ConnectionFlowState.connected
    state.ws = SimpleNamespace(
        close=AsyncMock(),
        poll_event=AsyncMock(side_effect=discord.ConnectionClosed(None, shard_id=None, code=1000)),
    )
    waiting = asyncio.Event()
    guild.change_voice_state = AsyncMock(side_effect=lambda **kwargs: waiting.set())
    if worker == "poller":
        expected = None
        task = state._runner = asyncio.create_task(state._poll_voice_ws(reconnect=False))
    else:
        expected = asyncio.TimeoutError("handshake timed out")
        state._connect = AsyncMock(side_effect=expected)
        task = state._connector = asyncio.create_task(
            state._wrap_connect(False, 1, False, False, False)
        )
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        handle._start_close()
        assert not task.cancelling()
    finally:
        guild.me.voice = None
        await voice.on_voice_state_update({"channel_id": None})
        await asyncio.wait_for(handle.close(), 1)
        await asyncio.to_thread(state._socket_reader.join, 1)
    assert (await asyncio.gather(task, return_exceptions=True))[0] is expected
    guild.change_voice_state.assert_awaited_once_with(channel=None)
    assert guild.voice_client is None


@pytest.mark.parametrize("flow", ["server", "connected", "move", "connector"])
async def test_final_close_stops_gateway_updates_and_connectors(endpoint, flow):
    guild = endpoint.guild
    handle = await transport.connect_voice(endpoint, AsyncMock())
    voice = handle.client
    voice.loop = asyncio.get_running_loop()
    endpoint.id = 2
    guild.get_channel = lambda _: endpoint
    state = sdk_state(voice)
    # 수신 루프가 먼저 종료하지 않게 해 공개 close와 게이트웨이의 실행 순서를 고정한다.
    voice.is_connected = lambda: True
    state.state = (
        transport.ConnectionFlowState.connected
        if flow == "connected"
        else transport.ConnectionFlowState.websocket_connected
    )
    state.reconnect = False
    state.timeout = 3
    update_started = asyncio.Event()
    resume = asyncio.Event()
    leave_sent = asyncio.Event()
    join_sent = asyncio.Event()
    sends = []

    async def close_ws(*args):
        if not update_started.is_set():
            update_started.set()
            await resume.wait()

    async def change_voice_state(*, channel, **kwargs):
        sends.append(channel)
        if channel is None:
            leave_sent.set()
        else:
            join_sent.set()

    state.ws = SimpleNamespace(close=AsyncMock(side_effect=close_ws))
    state.socket = Mock()
    state._create_socket = Mock(wraps=state._create_socket)
    state._connect_websocket = AsyncMock(side_effect=AssertionError("Unexpected voice handshake"))
    guild.change_voice_state = AsyncMock(side_effect=change_voice_state)
    server = {"guild_id": str(guild.id), "endpoint": "voice.invalid", "token": "test"}
    move = {"channel_id": "3", "session_id": "test"}
    update = asyncio.create_task(
        voice.on_voice_state_update(move)
        if flow == "move"
        else voice.on_voice_server_update(server)
    )
    try:
        await asyncio.wait_for(update_started.wait(), 1)
        if flow == "connector":
            # SDK가 커넥터를 만든 뒤 핸드셰이크에서 다음 게이트웨이 이벤트를 기다린다.
            resume.set()
            await asyncio.wait_for(asyncio.shield(update), 1)
            await asyncio.wait_for(join_sent.wait(), 1)
            assert sends == [endpoint]
            sends.clear()
        closing = asyncio.create_task(handle.close())
        await asyncio.wait_for(leave_sent.wait(), 1)
        resume.set()
        await asyncio.gather(update, return_exceptions=True)
        # 퇴장 확인 전후에 이전 클라이언트에 늦게 배달되는 메인 게이트웨이 이벤트다.
        for acknowledged in (False, True):
            if acknowledged:
                guild.me.voice = None
                await voice.on_voice_state_update({"channel_id": None})
                await asyncio.wait_for(closing, 1)
            await voice.on_voice_server_update({**server, "endpoint": "late.invalid"})
            await voice.on_voice_state_update({**move, "session_id": "late"})
            assert state.state is transport.ConnectionFlowState.disconnected
            assert state.endpoint != "late.invalid" and state.session_id != "late"
        assert state._connector is None or state._connector.done()
        assert state._runner is None or state._runner.done()
        assert state._create_socket.call_count == (1 if flow == "connector" else 0)
        if flow == "connector":
            assert state.socket.fileno() == -1
        else:
            state.socket.close.assert_called()
        state._connect_websocket.assert_not_awaited()
        assert sends == [None] and guild.voice_client is None
        assert handle.pump.done() and handle.receiver.worker.done()
    finally:
        resume.set()
        update.cancel()
        await asyncio.gather(update, return_exceptions=True)
        guild.me.voice = None
        await voice.on_voice_state_update({"channel_id": None})
        if state._connector is not None:
            state._connector.cancel()
            await asyncio.gather(state._connector, return_exceptions=True)
        await handle.close()
        await asyncio.to_thread(state._socket_reader.join, 1)
        assert not state._socket_reader.is_alive()


@pytest.mark.parametrize("deadline", [False, True])
async def test_interrupted_join_keeps_original_cancellation_on_leave_error(
    endpoint, monkeypatch, deadline
):
    guild = endpoint.guild
    endpoint._get_voice_client_key.return_value = (guild.id, "guild_id")
    endpoint._state = SimpleNamespace(
        _get_client=lambda: None,
        _get_voice_client=lambda _: guild.voice_client,
        _add_voice_client=lambda _, voice: setattr(guild, "voice_client", voice),
    )

    async def sdk_connect(**options):
        return await discord.abc.Connectable.connect(endpoint, **options)

    endpoint.connect.side_effect = sdk_connect
    started = asyncio.Event()

    async def interruptible_join(voice, **options):
        voice._connection.disconnect.side_effect = OSError("temporary leave failure")
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(transport._VoiceClient, "connect", interruptible_join)
    if deadline:
        with pytest.raises(asyncio.TimeoutError):
            async with asyncio.timeout(0.05):
                await transport.connect_voice(endpoint, AsyncMock())
    else:
        joining = asyncio.create_task(transport.connect_voice(endpoint, AsyncMock()))
        await asyncio.wait_for(started.wait(), 1)
        joining.cancel()
        with pytest.raises(asyncio.CancelledError):
            await joining
        assert joining.cancelled()
    assert started.is_set() and guild.voice_client.failed_join
    guild.voice_client._connection.disconnect.assert_awaited_once()


async def test_uncached_external_move_keeps_original_guild_ownership(endpoint):
    handle = await transport.connect_voice(endpoint, AsyncMock())
    handle.client.channel = None
    try:
        with pytest.raises(RuntimeError, match="disconnected"):
            await handle.play_wav(wav_sample())
    finally:
        await handle.close()
    assert endpoint.guild.voice_client is None


async def test_failed_join_without_handle_can_release_its_own_client_on_next_join(endpoint):
    connect = endpoint.connect.side_effect
    first_client = None

    async def join(**options):
        nonlocal first_client
        voice = await connect(**options)
        if first_client is None:
            first_client = voice
            release = voice._connection.disconnect.side_effect

            async def fail_once(**kwargs):
                voice._connection.disconnect.side_effect = release
                raise OSError("temporary leave failure")

            voice._connection.disconnect.side_effect = fail_once
            raise ValueError("join failed")
        return voice

    endpoint.connect.side_effect = join
    with pytest.raises(ValueError, match="join failed"):
        await transport.connect_voice(endpoint, AsyncMock())
    assert endpoint.guild.voice_client is first_client
    handle = await transport.connect_voice(endpoint, AsyncMock())
    try:
        assert handle.client is endpoint.guild.voice_client and handle.client is not first_client
        assert first_client._connection.disconnect.await_count == 2
    finally:
        await handle.close()


async def test_socket_error_fails_actual_audio_thread_and_next_play_recovers(
    endpoint, monkeypatch
):
    handle = await transport.connect_voice(endpoint, AsyncMock(), can_play=lambda: True)
    voice = handle.client
    del voice.play, voice.stop
    voice._player = None
    voice.client = SimpleNamespace(loop=asyncio.get_running_loop())
    voice._connection.ws = SimpleNamespace(speak=AsyncMock())
    sent = mock_udp(voice)
    socket = voice._connection.send_packet.__self__.socket
    socket.sendall = Mock(side_effect=OSError("private"))
    # 인코더와 UDP만 대체하고 오디오 스레드·완료 콜백·오류 처리는 SDK를 사용한다.
    monkeypatch.setattr(transport._WavSource, "is_opus", lambda _: True)
    try:
        with pytest.raises(RuntimeError, match="Voice packet transmission failed"):
            await asyncio.wait_for(handle.play_wav(wav_sample()), 3)
        socket.sendall.assert_called_once()
        assert not sent and handle.playback is None
        socket.sendall = sent.append
        await asyncio.wait_for(handle.play_wav(wav_sample()), 3)
        assert sent and handle.playback is None
    finally:
        await handle.close()
