"""합성 음성으로 화자별 발화 분리와 PCM 재생을 검증한다."""

import asyncio
import io
import struct
import wave
from importlib.metadata import requires
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from packaging.requirements import Requirement

from redbot.cogs.voicechat import transport


@pytest.fixture
def channel():
    channel = Mock(spec=discord.VoiceChannel)
    members = {}
    guild = SimpleNamespace(id=600, get_member=members.get, voice_client=None)
    channel.guild = guild
    for user_id in range(1, 6):
        voice = SimpleNamespace(channel=channel, self_mute=False, mute=False, suppress=False)
        members[user_id] = SimpleNamespace(id=user_id, bot=user_id == 3, voice=voice)
    guild.me = SimpleNamespace(id=900, bot=True, voice=None)
    channel.connect = AsyncMock()
    return channel


@pytest.fixture
async def receive(channel, monkeypatch):
    class Decoder:
        def decode(self, packet, *, fec=False):
            # 주어진 진폭으로 48 kHz 스테레오 프레임 20 ms를 만든다.
            return (packet if packet is not None else bytes(2)) * (960 * 2)

    monkeypatch.setattr(discord.opus, "Decoder", Decoder)
    monkeypatch.setattr(transport, "_decrypt_frame", lambda frame, session, user_id: frame)
    delivered = asyncio.Queue()

    async def on_utterance(user_id, pcm, token):
        assert token is handle.consent_for(user_id)
        delivered.put_nowait((user_id, pcm))

    session = SimpleNamespace(get_epoch_authenticator=lambda: b"epoch")
    client = SimpleNamespace(speakers={}, _connection=SimpleNamespace(dave_session=session))
    consents = {user_id: object() for user_id in range(1, 6)}
    handle = SimpleNamespace(
        channel=channel, client=client, _can_listen=lambda: True, consent_for=consents.get
    )
    receiver = transport._Receiver(handle, on_utterance)
    try:
        yield receiver, delivered
    finally:
        await receiver.close()


def push(receiver, user_id, ssrc, sequence, sample, now):
    receiver.handle.client.speakers[ssrc] = user_id
    source = receiver.source_for(ssrc)
    if source is not None:
        receiver.feed(source, sequence % 65536, struct.pack("<h", sample), now)


def flush_utterance(receiver, now):
    receiver.tick(now + 0.2)
    receiver.tick(now + 2)


async def take(delivered):
    return await asyncio.wait_for(delivered.get(), timeout=1)


async def test_overlapping_speakers_jitter_duplicate_and_sequence_wrap(receive):
    receiver, delivered = receive
    now = asyncio.get_running_loop().time()
    for seq in (0, 1, 3, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11):
        push(receiver, 1, 100, 65534 + seq, 1000 + seq, now)
        push(receiver, 2, 200, 100 + seq, -1000 - seq, now)
    flush_utterance(receiver, now)
    results = dict([await take(delivered), await take(delivered)])
    assert results.keys() == {1, 2}
    for user_id, sign in ((1, 1), (2, -1)):
        pcm = results[user_id]
        assert len(pcm) == 12 * 320 * 2
        for seq in range(12):
            value = struct.unpack_from("<h", pcm, (seq * 320 + 160) * 2)[0]
            assert value == sign * (1000 + seq)
    assert delivered.empty()


async def test_reset_discards_prior_voice_session(receive):
    receiver, delivered = receive
    now = asyncio.get_running_loop().time()
    for seq in range(12):
        push(receiver, 1, 100, seq, 1000, now)
    receiver.tick(now + 0.2)
    receiver.reset()
    for seq in range(12):
        push(receiver, 2, 100, seq, -2000, now + 0.3)
    flush_utterance(receiver, now + 0.3)
    member_id, pcm = await take(delivered)
    assert member_id == 2
    assert struct.unpack_from("<h", pcm, 100)[0] == -2000
    assert delivered.empty()


@pytest.mark.parametrize(
    "change", ["session", "epoch", "ssrc", "ownership", "speaker", "withdraw", "renew"]
)
async def test_queued_frames_require_current_session_owner_and_speaker(
    receive, monkeypatch, change
):
    receiver, delivered = receive
    decrypt = Mock()
    monkeypatch.setattr(transport, "_decrypt_frame", decrypt)
    now = asyncio.get_running_loop().time()
    push(receiver, 1, 100, 0, 1000, now)
    assert len(receiver.streams[1].pending) == 1
    client = receiver.handle.client
    if change == "session":
        client._connection.dave_session = SimpleNamespace(get_epoch_authenticator=lambda: b"epoch")
    elif change == "epoch":
        client._connection.dave_session.get_epoch_authenticator = lambda: b"new epoch"
    elif change == "ssrc":
        client.speakers[100] = 2
    elif change == "withdraw":
        receiver.handle.consent_for = {}.get
    elif change == "renew":
        receiver.handle.consent_for = {1: object()}.get
    elif change == "ownership":
        receiver.handle._can_listen = lambda: False
    else:
        receiver.channel.guild.get_member(1).voice.self_mute = True
    flush_utterance(receiver, now)
    decrypt.assert_not_called()
    assert not receiver.streams
    assert delivered.empty()


@pytest.mark.parametrize("change", ["session", "epoch", "ssrc", "renew"])
async def test_finished_utterance_requires_its_original_session_epoch_and_ssrc(receive, change):
    receiver, delivered = receive
    started = asyncio.Event()
    release = asyncio.Event()

    async def callback(user_id, pcm, token):
        assert token is receiver.handle.consent_for(user_id)
        if user_id == 2:
            started.set()
            await release.wait()
        else:
            delivered.put_nowait((user_id, pcm))

    receiver.callback = callback
    now = asyncio.get_running_loop().time()
    push(receiver, 2, 200, 0, 2000, now)
    flush_utterance(receiver, now)
    await asyncio.wait_for(started.wait(), 1)
    push(receiver, 1, 100, 0, 1000, now + 3)
    flush_utterance(receiver, now + 3)
    assert receiver.utterances.qsize() == 1 and not receiver.streams

    client = receiver.handle.client
    ssrc = 100
    if change == "session":
        client._connection.dave_session = SimpleNamespace(get_epoch_authenticator=lambda: b"epoch")
    elif change == "epoch":
        client._connection.dave_session.get_epoch_authenticator = lambda: b"next epoch"
    elif change == "renew":
        receiver.handle.consent_for = {1: object()}.get
    else:
        client.speakers[100] = 2
        ssrc = 101
    push(receiver, 1, ssrc, 1, 3000, now + 6)
    flush_utterance(receiver, now + 6)
    release.set()
    assert await take(delivered) == (1, struct.pack("<h", 3000) * 320)
    assert delivered.empty()


async def test_receiver_ignores_bots_unknown_muted_and_departed_members(channel, receive):
    receiver, delivered = receive
    channel.guild.get_member(4).voice.self_mute = True
    channel.guild.get_member(5).voice.channel = None
    now = asyncio.get_running_loop().time()
    for user_id in (3, 4, 5, 99, 1):
        for seq in range(12):
            push(receiver, user_id, 100 + user_id, seq, 2000, now)
    flush_utterance(receiver, now)
    member_id, _ = await take(delivered)
    assert member_id == 1
    assert delivered.empty()


async def test_renewed_consent_discards_pending_and_decoded_samples(receive):
    receiver, delivered = receive
    now = asyncio.get_running_loop().time()
    push(receiver, 1, 10, 3, 2000, now)
    receiver.tick(now + 0.1)
    push(receiver, 1, 10, 4, 3000, now + 0.12)
    old = receiver.streams[1]
    assert old.pcm and old.pending

    receiver.handle.consent_for = {1: object()}.get
    push(receiver, 1, 10, 5, 4000, now + 0.14)
    assert receiver.streams[1].decoder is not old.decoder
    flush_utterance(receiver, now + 0.14)
    assert await take(delivered) == (1, struct.pack("<h", 4000) * 320)
    assert delivered.empty()


async def test_segment_split_keeps_exact_audio(receive, monkeypatch):
    receiver, delivered = receive
    monkeypatch.setattr(transport, "_MAX_SEGMENT", 3 * 640)
    now = asyncio.get_running_loop().time()
    for seq in range(5):
        push(receiver, 1, 10, seq, 1200 + seq, now)
    flush_utterance(receiver, now)
    first, second = await take(delivered), await take(delivered)
    assert (first[0], second[0]) == (1, 1)
    assert (len(first[1]), len(second[1])) == (3 * 640, 2 * 640)
    pcm = first[1] + second[1]
    assert [struct.unpack_from("<h", pcm, n * 640 + 320)[0] for n in range(5)] == list(
        range(1200, 1205)
    )


async def test_receive_backlog_and_speaker_slots_are_bounded(receive, monkeypatch):
    receiver, delivered = receive
    monkeypatch.setattr(transport, "_MAX_SPEAKERS", 1)
    monkeypatch.setattr(transport, "_MAX_SEGMENT", 640)
    now = asyncio.get_running_loop().time()
    for seq in range(32):
        push(receiver, 1, 10, seq, 1400, now)
        push(receiver, 2, 20, seq, -1400, now)
    flush_utterance(receiver, now)
    assert receiver.utterances.qsize() == transport._MAX_UTTERANCES
    for _ in range(transport._MAX_UTTERANCES):
        user_id, pcm = await take(delivered)
        assert user_id == 1 and len(pcm) == 640
    assert delivered.empty()


def make_wav(rate, channels, sample, frames):
    wav = io.BytesIO()
    with wave.open(wav, "wb") as writer:
        writer.setparams((channels, 2, rate, frames, "NONE", "not compressed"))
        writer.writeframes(struct.pack("<h", sample) * channels * frames)
    return wav.getvalue()


@pytest.mark.parametrize(("rate", "channels"), [(16000, 1), (24000, 1), (48000, 2)])
def test_pcm_wav_playback_has_stereo_48khz_frames_and_padded_tail(rate, channels):
    source = transport._WavSource(make_wav(rate, channels, 2500, rate * 30 // 1000))
    try:
        assert not source.is_opus()
        first, tail = source.read(), source.read()
        assert len(first) == len(tail) == 3840
        assert struct.unpack_from("<hh", first, 1920) == (2500, 2500)
        assert struct.unpack_from("<hh", tail, 400) == (2500, 2500)
        assert tail[-400:] == bytes(400)
        assert source.read() == b""
    finally:
        source.cleanup()


@pytest.mark.parametrize("owner", ["discord", "member voice state", "lavalink"])
async def test_connect_refuses_existing_voice_owner(channel, monkeypatch, owner):
    existing = Mock()
    existing.disconnect = AsyncMock()
    if owner == "discord":
        channel.guild.voice_client = existing
    elif owner == "lavalink":
        monkeypatch.setattr(transport.lavalink, "get_player", lambda _: existing)
    else:
        channel.guild.me.voice = SimpleNamespace(channel=channel)
    with pytest.raises(RuntimeError, match="in use"):
        await transport.connect_voice(channel, AsyncMock())
    channel.connect.assert_not_awaited()
    existing.disconnect.assert_not_awaited()
    existing.stop.assert_not_called()


def test_truncated_pcm_wav_propagates_read_error():
    source = transport._WavSource(make_wav(16000, 1, 2500, 320)[:-2])
    try:
        with pytest.raises(ValueError, match="Truncated"):
            source.read()
    finally:
        source.cleanup()


def test_native_voice_packages_require_explicit_extra():
    dependencies = [Requirement(spec) for spec in requires("Red-DiscordBot")]

    def installed_with(extra):
        return {
            req.name.lower()
            for req in dependencies
            if req.marker is None or req.marker.evaluate({"extra": extra})
        }

    native = {"davey", "pynacl"}
    assert native <= installed_with("voicechat")
    assert not native.intersection(installed_with("dev"))


async def test_voice_receipt_excludes_trailing_vad_silence(receive):
    receiver, _ = receive
    receipt = object()
    receiver.capture = Mock(return_value=receipt)
    receiver.callback = AsyncMock()
    token = receiver.handle.consent_for(1)
    push(receiver, 1, 100, 1, 1200, 10)
    push(receiver, 1, 100, 2, 1200, 10.02)
    push(receiver, 1, 100, 3, 0, 10.04)
    flush_utterance(receiver, 10.1)
    await receiver.utterances.join()
    receiver.capture.assert_called_once_with(token, 10, names=None)
    assert receiver.callback.await_args.kwargs == {"receipt": receipt, "ended": 10.02}


async def test_name_change_drops_frames_waiting_in_jitter_buffer(receive):
    receiver, _ = receive
    names = ["예전 별명"]
    receiver.names = lambda: names
    receiver.capture = Mock(return_value=object())
    receiver.callback = AsyncMock()
    push(receiver, 1, 100, 1, 1200, 10)
    assert receiver.streams[1].source.names == ("예전 별명",)
    names[0] = "새 별명"
    flush_utterance(receiver, 10)
    receiver.capture.assert_not_called()
    push(receiver, 1, 100, 2, 1200, 13)
    flush_utterance(receiver, 13)
    await receiver.utterances.join()
    receiver.callback.assert_awaited_once()
    assert receiver.capture.call_args.kwargs["names"] == ("새 별명",)
