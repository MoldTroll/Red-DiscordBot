import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest

from redbot.cogs.voicechat import session as voice
from redbot.cogs.voicechat.names import match_name, spoken_names
from redbot.cogs.voicechat.services import Reply, WorkerClient


TRIGGER = "야, 레드 말 좀 해봐!"
PCM = b"\x00\x01"


async def until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.001)


def channel(guild_id):
    return SimpleNamespace(id=guild_id * 10, guild=SimpleNamespace(id=guild_id))


@pytest.fixture
async def voice_bot(monkeypatch):
    monkeypatch.setattr(voice, "STT_INTERVAL", 0)
    guild = channel(1)
    services = SimpleNamespace(
        stt=SimpleNamespace(transcribe=AsyncMock(return_value=TRIGGER)),
        engine=SimpleNamespace(respond=AsyncMock(return_value=Reply("그래.", "happy"))),
        tts=SimpleNamespace(synthesize=AsyncMock(return_value=b"wav")),
    )
    allowed = {1, 2, 3}
    can_process = AsyncMock(return_value=True)
    handles = []

    async def connect(target, receive, *, consent_for, on_leave, can_play):
        async def deliver(uid, pcm):
            await receive(uid, pcm, consent_for(uid))

        handle = SimpleNamespace(
            channel=target,
            play_wav=AsyncMock(),
            close=AsyncMock(),
            receive=deliver,
            forget=Mock(),
            stop_playback=Mock(),
        )
        handles.append(handle)
        return handle

    manager = voice.SessionManager(
        allowed.__contains__,
        connect,
        can_process=can_process,
        present=lambda *args: True,
        can_participate=AsyncMock(return_value=True),
    )

    async def start(target=guild):
        await manager.start(target, ["레드", "R.ed"], "한국어로 대답.", services)
        session = manager.sessions[target.guild.id]
        for uid in range(1, voice.QUEUE_SIZE + 1):
            assert await session.change_consent(uid, session.version(uid), "join")
        return handles[-1]

    yield SimpleNamespace(
        manager=manager,
        start=start,
        services=services,
        handles=handles,
        can_process=can_process,
        allowed=allowed,
        guild=guild,
        connect=connect,
    )
    await manager.close()


@pytest.mark.parametrize(
    "phrase, expected",
    [
        (TRIGGER, True),
        ("야레드 말좀 해봐", True),
        ("야레드, 말좀 해 봐", True),
        ("야레드 말좀 해봐라고 말해", False),
        ("  야 R.ED 말 좀 해 봐.  ", True),
        ("야， 레드 말  좀 해봐？", True),
        ("야 레드 말 좀 해봐 라고 해", False),
        ("누가 야 레드 말 좀 해봐", False),
        ("야 Rzed 말 좀 해봐", False),
        ("레드 말 좀 해봐", False),
        ("야 레드", False),
    ],
)
def test_whole_wake_phrase(phrase, expected):
    assert match_name(phrase, ["레드", "R.ed"]).explicit_call is expected


async def test_turn_limit_timestamps_pseudonyms_and_duplicate_calls(voice_bot):
    h = voice_bot
    first = await h.start()
    second = await h.start(channel(2))
    h.services.stt.transcribe.return_value = "오늘 날씨"
    for n in range(21):
        await first.receive(1 + n % 2, PCM)
        await until(lambda: len(h.manager.sessions[1].history) == min(n + 1, 20))
        await until(lambda: h.services.stt.transcribe.await_count == n + 1)
    await second.receive(1, PCM)
    await until(lambda: bool(h.manager.sessions[2].history))
    h.services.stt.transcribe.return_value = TRIGGER
    await asyncio.gather(*(first.receive(n, PCM) for n in (1, 2)))
    await until(lambda: h.services.stt.transcribe.await_count == 24)
    first.play_wav.assert_awaited_once_with(b"wav")
    h.services.tts.synthesize.assert_awaited_once_with(Reply("그래.", "happy"), can_send=ANY)
    h.services.engine.respond.assert_awaited_once()
    character, turns = h.services.engine.respond.await_args.args
    assert character == "한국어로 대답."
    assert len(turns) == 20
    assert turns[-1].text == TRIGGER
    assert len({t.speaker for t in turns}) == 2
    assert {t.speaker for t in turns}.isdisjoint({"1", "2"})
    assert turns[-1].speaker != h.manager.sessions[2].history[-1][1].speaker
    assert all(datetime.fromisoformat(t.timestamp).utcoffset() == timedelta(0) for t in turns)


async def test_oversized_transcript_after_playback_does_not_block_next_turn(voice_bot, caplog):
    caplog.set_level(logging.INFO, logger=voice.log.name)
    valid = "가" * 400
    oversized = "나" * 483
    # 앞 400자만 잘랐을 때 호출문으로 바뀌는 응답도 통째로 버려야 한다.
    answers = iter([TRIGGER, oversized, TRIGGER.ljust(400) + "!", valid, TRIGGER])

    async def transcribe(request):
        return web.json_response({"text": next(answers)})

    app = web.Application()

    async def health(request):
        return web.json_response({"status": "ok", "transcription": "redvoice-v2"})

    app.router.add_get("/health", health)
    app.router.add_post("/v2/transcribe", transcribe)
    h = voice_bot
    async with TestServer(app) as server, aiohttp.ClientSession() as client:
        h.services.stt = WorkerClient(client, str(server.make_url("/")), "test-token")
        handle = await h.start()
        session = h.manager.sessions[1]
        for i, expected_plays in enumerate((1, 1, 1, 1, 2)):
            if i == 1:
                # 첫 답변의 재호출 제한 시간이 지났다고 가정한다.
                session.next_call = 0
            await handle.receive(1, PCM)
            await asyncio.wait_for(session.queue.join(), 3)
            assert session.stt_backoff_until == 0
            assert handle.play_wav.await_count == expected_plays
        assert [turn.text for _, turn, _ in session.history] == [TRIGGER, valid, TRIGGER]
        assert h.services.engine.respond.await_count == h.services.tts.synthesize.await_count == 2
    assert caplog.text.count("Voice STT transcript discarded") == 2
    assert "Voice utterance processing failed" not in caplog.text
    assert all(text not in caplog.text for text in (TRIGGER, valid, oversized, "test-token"))


async def test_idle_expiry_and_stale_queued_recordings(voice_bot, monkeypatch):
    h = voice_bot
    monkeypatch.setattr(voice, "HISTORY_SECONDS", 0.04)
    handle = await h.start()
    h.services.stt.transcribe.return_value = "기록"
    await handle.receive(1, PCM)
    history = h.manager.sessions[1].history
    await until(lambda: bool(history))
    await until(lambda: not history)
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_transcribe(pcm, **kwargs):
        started.set()
        await release.wait()
        return TRIGGER

    h.services.stt.transcribe.side_effect = slow_transcribe
    await handle.receive(1, PCM)
    await started.wait()
    await handle.receive(2, PCM)
    await asyncio.sleep(0.06)
    release.set()
    await until(lambda: h.manager.sessions[1].queue.empty())
    assert h.services.stt.transcribe.await_count == 2
    assert not history
    h.services.engine.respond.assert_not_awaited()


async def test_bad_pcm_overload_and_closed_session(voice_bot):
    h = voice_bot
    h.services.stt.transcribe.return_value = "짧게"
    handle = await h.start()
    for data in (b"", b"\x00", bytes(voice.MAX_PCM_BYTES + 2), "audio"):
        await handle.receive(1, data)
    for uid in (0, -1, None, True, 2**64):
        await handle.receive(uid, PCM)
    for uid in range(1, 101):
        await handle.receive(uid, PCM)
    await until(lambda: h.services.stt.transcribe.await_count == voice.QUEUE_SIZE)
    await h.manager.stop(1)
    replacement = await h.start()
    await handle.receive(1, PCM)
    await replacement.receive(1, PCM)
    await until(lambda: h.services.stt.transcribe.await_count == voice.QUEUE_SIZE + 1)
    handle.close.assert_awaited_once()
    assert len(h.manager.sessions[1].history) == 1


async def test_quota_denial_and_service_backoff(voice_bot):
    h = voice_bot
    handle = await h.start()
    h.services.engine.respond.side_effect = RuntimeError("Budget exhausted")
    await handle.receive(1, PCM)
    await until(lambda: h.services.engine.respond.await_count == 1)
    h.services.tts.synthesize.assert_not_awaited()
    h.services.stt.transcribe.side_effect = RuntimeError("STT offline")
    await handle.receive(1, PCM)
    await until(lambda: h.manager.sessions[1].stt_backoff_until > 0)
    await handle.receive(1, PCM)
    assert h.services.stt.transcribe.await_count == 2
    assert h.manager.sessions[1].queue.empty()


@pytest.mark.parametrize("change", ["revoke", "disable", "move", "expire"])
async def test_permission_and_retention_checked_after_budget_wait(voice_bot, change):
    h = voice_bot
    handle = await h.start()
    reserved, resume = asyncio.Event(), asyncio.Event()
    decisions = []

    async def pending(*args, can_send):
        reserved.set()
        await resume.wait()
        decisions.append(await can_send())
        raise RuntimeError("전송 중단")

    h.services.engine.respond.side_effect = pending
    await handle.receive(1, PCM)
    await reserved.wait()
    if change == "revoke":
        h.allowed.clear()
    elif change == "disable":
        h.can_process.return_value = False
    elif change == "move":
        handle.channel = channel(2)
    else:
        session = h.manager.sessions[1]
        session.loop = SimpleNamespace(time=lambda: float("inf"))
    resume.set()
    await until(lambda: bool(decisions))
    assert decisions == [False]
    h.services.tts.synthesize.assert_not_awaited()


@pytest.mark.parametrize("boundary", ["stt", "gpt", "tts"])
@pytest.mark.parametrize("change", ["revoke", "disable", "move"])
async def test_permission_checked_after_each_await(voice_bot, boundary, change):
    h = voice_bot
    handle = await h.start()
    steps = {
        "stt": h.services.stt.transcribe,
        "gpt": h.services.engine.respond,
        "tts": h.services.tts.synthesize,
        "play": handle.play_wav,
    }
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args, **kwargs):
        entered.set()
        await release.wait()
        return steps[boundary].return_value

    steps[boundary].side_effect = delayed
    await handle.receive(1, PCM)
    await entered.wait()
    if change == "revoke":
        h.allowed.clear()
    elif change == "disable":
        h.can_process.return_value = False
    else:
        handle.channel = channel(2)
    release.set()
    await until(lambda: h.manager.active_channel(1) is None)
    for name in list(steps)[list(steps).index(boundary) + 1 :]:
        steps[name].assert_not_awaited()
    handle.close.assert_awaited_once()


async def test_preflight_capacity_revoke_connect_and_reconnect(voice_bot):
    h = voice_bot
    entered, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def late_connector(target, receive, **kwargs):
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            # 연결을 취소한 뒤에도 새 연결 핸들을 반환하는 경우를 재현한다.
            cancelled.set()
            await release.wait()
        return await h.connect(target, receive, **kwargs)

    h.manager.connect_voice = late_connector
    pending = asyncio.create_task(h.start())
    await entered.wait()
    with pytest.raises(voice.SessionError):
        await h.start()
    h.allowed.remove(1)
    stop = asyncio.create_task(h.manager.stop(1))
    await cancelled.wait()
    with pytest.raises(voice.SessionError):
        await h.start()
    h.allowed.add(1)
    with pytest.raises(voice.SessionError):
        await h.start()
    release.set()
    await stop
    with pytest.raises(voice.SessionError):
        await pending
    late_handle = h.handles[0]
    late_handle.close.assert_awaited_once()
    h.manager.connect_voice = h.connect
    await h.start()
    await h.start(channel(2))
    with pytest.raises(voice.SessionError):
        await h.start(channel(3))
    await late_handle.receive(1, PCM)
    assert h.manager.sessions[1].queue.empty()
    h.services.stt.transcribe.assert_not_awaited()


async def test_default_deny_and_disconnect_retry(voice_bot):
    h = voice_bot
    h.allowed.clear()
    with pytest.raises(voice.SessionError):
        await h.start()
    assert not h.handles
    h.allowed.add(1)
    handle = await h.start()
    handle.close.side_effect = [RuntimeError("disconnect failed"), None]
    with pytest.raises(voice.SessionError):
        await h.manager.stop(1)
    with pytest.raises(voice.SessionError):
        await h.start()
    await handle.receive(1, PCM)
    h.services.stt.transcribe.assert_not_awaited()
    assert await h.manager.stop(1)
    assert h.manager.active_channel(1) is None
    assert not await h.manager.stop(1)


@pytest.mark.parametrize("stop", ["disable", "stop", "timeout"])
async def test_streaming_session_closes_player_and_response(voice_bot, monkeypatch, stop):
    monkeypatch.setattr(voice, "PLAY_CHECK_INTERVAL", 0.01)
    if stop == "timeout":
        monkeypatch.setattr(voice, "PLAY_TIMEOUT", 0.1)
    h = voice_bot
    handle = await h.start()
    session = h.manager.sessions[1]
    entered, stopped, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def stream(reply, *, can_send):
        assert await can_send()
        try:
            yield object()
        finally:
            closed.set()

    async def play(blocks, permitted, started):
        assert await permitted()
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    h.services.tts.synthesize_stream = stream
    handle.play_pcm = play
    async with asyncio.timeout(3):
        await handle.receive(1, PCM)
        await entered.wait()
        assert session.playing
        await handle.receive(1, PCM)
        assert session.queue.empty()
        if stop == "disable":
            h.can_process.return_value = False
        elif stop == "stop":
            await h.manager.stop(1)
        await closed.wait()
        assert stopped.is_set()
        assert not session.playing
        h.services.tts.synthesize.assert_not_awaited()
        handle.play_wav.assert_not_awaited()


async def test_playback_echo_and_cancellation(voice_bot):
    h = voice_bot
    handle = await h.start()
    playing, cancelled = asyncio.Event(), asyncio.Event()

    async def play(wav):
        playing.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    handle.play_wav.side_effect = play
    await handle.receive(1, PCM)
    await playing.wait()
    await handle.receive(2, PCM)
    await h.manager.stop(1)
    assert cancelled.is_set()
    assert h.services.stt.transcribe.await_count == 1
    handle.close.assert_awaited_once()


async def test_duplicate_captured_during_slow_answer(voice_bot, monkeypatch):
    h = voice_bot
    monkeypatch.setattr(voice, "CALL_COOLDOWN", 0)
    handle = await h.start()
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_answer(*args, **kwargs):
        entered.set()
        await release.wait()
        return Reply("들었어.", "happy")

    h.services.engine.respond.side_effect = slow_answer
    await handle.receive(1, PCM)
    await entered.wait()
    await handle.receive(2, PCM)
    release.set()
    await asyncio.wait_for(h.manager.sessions[1].queue.join(), timeout=3)
    assert h.services.stt.transcribe.await_count == 2
    h.services.engine.respond.assert_awaited_once()
    handle.play_wav.assert_awaited_once()


async def test_pcm_released_during_a_long_response(voice_bot, monkeypatch):
    h = voice_bot
    monkeypatch.setattr(voice, "HISTORY_SECONDS", 0.1)
    recordings = []
    utterance = voice._Utterance

    def capture(*args, **kwargs):
        recording = utterance(*args, **kwargs)
        recordings.append(recording)
        return recording

    monkeypatch.setattr(voice, "_Utterance", capture)
    handle = await h.start()
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_answer(*args, **kwargs):
        entered.set()
        await release.wait()
        return Reply("좋아.", "happy")

    h.services.engine.respond.side_effect = slow_answer
    await handle.receive(1, PCM)
    await entered.wait()
    assert not recordings[0].pcm
    await handle.receive(2, PCM)
    assert recordings[1].pcm == PCM
    await until(lambda: not recordings[1].pcm)
    release.set()
    await asyncio.wait_for(h.manager.sessions[1].queue.join(), timeout=3)
    assert h.services.stt.transcribe.await_count == 1


def test_normalized_duplicate_invocation_names_keep_first_spelling():
    assert spoken_names("Ａ B", "a   b", ("예비", "a b")) == ("Ａ B",)


async def test_names_are_fixed_when_utterances_enter_the_queue(voice_bot):
    h = voice_bot
    handle = await h.start()
    active = h.manager.sessions[h.guild.guild.id]
    names = ["구름"]
    active.current_names = lambda: names
    entered = asyncio.Event()
    resume = asyncio.Event()

    async def transcribe(pcm, **kwargs):
        entered.set()
        await resume.wait()
        return "산호야!"

    h.services.stt.transcribe.side_effect = transcribe
    await handle.receive(1, PCM)
    await asyncio.wait_for(entered.wait(), 3)
    await handle.receive(1, PCM)
    names[0] = "산호"
    resume.set()
    await asyncio.wait_for(active.queue.join(), 3)
    assert h.services.stt.transcribe.await_count == 2
    h.services.engine.respond.assert_not_awaited()
    await handle.receive(1, PCM)
    await asyncio.wait_for(active.queue.join(), 3)
    h.services.engine.respond.assert_awaited_once()


async def test_consent_is_bound_to_speaker_session_and_generation(voice_bot):
    h = voice_bot
    await h.start()
    await h.start(channel(2))
    first, second = h.manager.sessions.values()
    original = first.consent_for(1)
    stale_menu = first.version(1)
    assert await first.change_consent(1, stale_menu, "leave")
    assert not await first.change_consent(1, stale_menu, "join")
    assert not await first.change_consent(1, first.version(1), "record")
    assert await first.change_consent(1, first.version(1), "join")
    for uid, token in (
        (1, original),
        (1, second.consent_for(1)),
        (None, original),
        (1, None),
        (2, first.consent_for(1)),
    ):
        await first.receive(uid, PCM, token)
    assert first.queue.empty()
    h.services.stt.transcribe.assert_not_awaited()
    assert await first.change_consent(1, first.version(1), "record")
    recording = first.consent_for(1)
    await first.receive(1, PCM, recording)
    assert not first.queue.empty()
    assert await first.change_consent(1, first.version(1), "no_record")
    await first.receive(1, PCM, recording)
    assert first.queue.empty()
    await first.receive(1, PCM, first.consent_for(1))
    await first.queue.join()
    assert h.services.stt.transcribe.await_args.kwargs["record_transcript"] is False
    assert second.consent_for(1)


async def test_withdrawal_drops_queued_audio_and_rechecks_upload(voice_bot):
    h = voice_bot
    handle = await h.start()
    session = h.manager.sessions[1]
    entered = asyncio.Event()
    checks = []

    async def delay(pcm, *, check_consent, record_transcript):
        checks.append(check_consent)
        if record_transcript:
            entered.set()
            await asyncio.Future()
        return "남은 사람"

    h.services.stt.transcribe.side_effect = delay
    assert await session.change_consent(1, session.version(1), "record")
    await handle.receive(1, PCM)
    await asyncio.wait_for(entered.wait(), 2)
    await handle.receive(1, PCM)
    await handle.receive(2, PCM)
    session.invalidate(1)
    assert await session.change_consent(1, session.version(1), "join")
    with pytest.raises(voice.SessionError):
        await checks[0]()
    await asyncio.wait_for(session.queue.join(), 2)
    assert len(checks) == 2
    assert [t.user_id for _, _, t in session.history] == [2]


@pytest.mark.parametrize("stage", ["gpt", "tts", "play"])
async def test_withdrawal_of_context_speaker_cancels_other_speakers_answer(voice_bot, stage):
    h = voice_bot
    handle = await h.start()
    session = h.manager.sessions[1]
    h.services.stt.transcribe.side_effect = ["지난 대화", TRIGGER]
    entered, stopped = asyncio.Event(), asyncio.Event()
    guards = []

    async def delay(*args, **kwargs):
        if "can_send" in kwargs:
            guards.append(kwargs["can_send"])
        entered.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    steps = {
        "gpt": h.services.engine.respond,
        "tts": h.services.tts.synthesize,
        "play": handle.play_wav,
    }
    steps[stage].side_effect = delay
    await handle.receive(1, PCM)
    await handle.receive(2, PCM)
    await asyncio.wait_for(entered.wait(), 2)
    assert await session.change_consent(1, session.version(1), "leave")
    assert await session.change_consent(1, session.version(1), "join")
    await asyncio.wait_for(session.queue.join(), 2)
    assert stopped.is_set() and session.live()
    assert [t.user_id for _, _, t in session.history] == [2]
    handle.stop_playback.assert_called_once()
    if guards:
        assert not await guards[0]()
    if stage != "play":
        handle.play_wav.assert_not_awaited()


async def test_concurrent_join_and_stale_policy_fail_closed(voice_bot):
    h = voice_bot
    await h.start()
    session = h.manager.sessions[1]
    version = session.version(99)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def check(*args):
        entered.set()
        await resume.wait()
        return True

    session.can_participate = check
    pending = asyncio.create_task(session.change_consent(99, version, "join"))
    await entered.wait()
    session.invalidate(99)
    resume.set()
    assert not await pending
    assert session.consent_for(99) is None
    token = session.consent_for(1)
    session.present = lambda *args: "정책 변경"
    assert session.consent_for(1) is None
    assert not await session.permitted((token,))
    session.present = lambda *args: True
    assert session.consent_for(1) is None
