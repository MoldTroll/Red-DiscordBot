"""로컬 DAVE 그룹과 Discord의 Opus 코덱으로 음성 송수신을 검증한다."""

import asyncio
import audioop
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from redbot.cogs.voicechat import transport


def _vector(value):
    """짧은 MLS 바이트열을 RFC 9420의 2.1.2절에 따라 길이와 함께 인코딩한다."""
    size = len(value)
    assert size < 16384
    prefix = bytes([size]) if size < 64 else struct.pack(">H", 0x4000 | size)
    return prefix + value


@pytest.fixture
def add_participant():
    """로컬 게이트웨이가 멤버를 추가할 때마다 임시 키로 MLS Add 제안에 서명한다."""
    davey = pytest.importorskip("davey")
    pytest.importorskip("nacl.secret")
    ec = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ec")
    from cryptography.hazmat.primitives import hashes, serialization

    channel_id = 123
    members = []
    gateway_key = ec.generate_private_key(ec.SECP256R1())
    public = gateway_key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    external_sender = _vector(public) + b"\x00\x01" + _vector(b"gateway")

    def add(user_id):
        newcomer = davey.DaveSession(1, user_id, channel_id)
        newcomer.set_external_sender(external_sender)
        if members:
            # RFC 9420의 6.1절과 12.1.8.1절에 따라 외부 송신자 0번이
            # 현재 에포크에서 새 멤버의 키 패키지를 제안한다.
            group = _vector(struct.pack(">Q", channel_id))
            public_message = struct.pack(">HH", 1, 1)
            sender = struct.pack(">QBI", members[0].epoch, 2, 0)
            proposal = struct.pack(">BH", 2, 1) + newcomer.get_serialized_key_package()
            content = public_message + group + sender + _vector(b"") + proposal
            signed = _vector(b"MLS 1.0 FramedContentTBS") + _vector(content)
            signature = gateway_key.sign(signed, ec.ECDSA(hashes.SHA256()))
            payload = _vector(content + _vector(signature))
            # 모든 기존 멤버가 제안을 받고 게이트웨이가 선택한 첫 커밋을 적용한다.
            commits = [
                member.process_proposals(davey.ProposalsOperationType.append, payload)
                for member in members
            ]
            for member in members:
                member.process_commit(commits[0].commit)
            newcomer.process_welcome(commits[0].welcome)
        members.append(newcomer)
        return newcomer

    return add


@pytest.fixture
def participants(add_participant):
    speaker = add_participant(456)
    receiver = add_participant(789)
    assert speaker.ready and receiver.ready
    return speaker.user_id, speaker, receiver


def _opus(amplitude=2000):
    # 스테레오 구형파 20 ms를 libopus로 인코딩한다.
    cycle = struct.pack("<hh", amplitude, amplitude) * 48
    cycle += struct.pack("<hh", -amplitude, -amplitude) * 48
    return discord.opus.Encoder().encode(cycle * 10, 960)


def _voice_client(session, key):
    client = object.__new__(transport._VoiceClient)
    guild = SimpleNamespace(voice_client=client)
    client.channel = client._join_channel = SimpleNamespace(guild=guild)
    guild.me = SimpleNamespace(
        voice=SimpleNamespace(channel=client.channel, mute=False, self_mute=False)
    )
    client.handle = SimpleNamespace(closing=None)
    client._connection = SimpleNamespace(
        ssrc=42, dave_session=session, dave_protocol_version=1, secret_key=key
    )
    client.sequence, client.timestamp, client._incr_nonce = 1, 960, 0
    return client


def test_native_dave_opus_round_trip(participants):
    speaker_id, speaker, receiver = participants
    key = bytes(range(32))
    client = _voice_client(speaker, key)
    opus = _opus()
    packet = client._get_voice_packet(opus)
    frame = transport._authenticate_packet(packet, key)
    received = transport._decrypt_frame(frame, receiver, speaker_id)
    assert received == opus
    decoded = discord.opus.Decoder().decode(received, fec=False)
    assert len(decoded) == 3840 and any(decoded)
    client.guild.me.voice.mute = True
    with pytest.raises(RuntimeError, match="cannot speak"):
        client._get_voice_packet(opus)
    client.guild.me.voice.mute = False
    client._connection.dave_protocol_version = 0
    with pytest.raises(RuntimeError, match="DAVE"):
        client._get_voice_packet(opus)


async def test_member_add_discards_finished_audio_and_preserves_two_way_opus(
    participants, add_participant
):
    speaker_id, speaker, listener = participants
    key = bytes(range(32))
    client = _voice_client(listener, key)
    client.speakers = {42: speaker_id}
    voice = SimpleNamespace(channel=client.channel, self_mute=False, mute=False, suppress=False)
    member = SimpleNamespace(bot=False, voice=voice)
    client.guild.get_member = {speaker_id: member}.get
    token = object()
    handle = SimpleNamespace(
        channel=client.channel,
        client=client,
        _can_listen=lambda: True,
        consent_for={speaker_id: token}.get,
    )
    callback = AsyncMock()
    receiver = transport._Receiver(handle, callback)
    try:
        now = asyncio.get_running_loop().time()
        previous_epoch = listener.epoch
        previous_auth = listener.get_epoch_authenticator()
        receiver.feed(receiver.source_for(42), 1, speaker.encrypt_opus(_opus(2000)), now)
        receiver.tick(now + 1)
        assert receiver.utterances.qsize() == 1

        newcomer = add_participant(987)
        auth = listener.get_epoch_authenticator()
        # 실패 시에도 인증값 자체가 테스트 출력에 표시되지 않게 비교 결과만 확인한다.
        changed = auth is not None and previous_auth is not None and auth != previous_auth
        assert changed
        assert all(
            session.epoch == previous_epoch + 1 and session.get_epoch_authenticator() == auth
            for session in (speaker, listener, newcomer)
        )

        fresh_opus = _opus(8000)
        receiver.feed(receiver.source_for(42), 2, speaker.encrypt_opus(fresh_opus), now + 2)
        receiver.tick(now + 3)
        await asyncio.wait_for(receiver.utterances.join(), 1)
        stereo = discord.opus.Decoder().decode(fresh_opus, fec=False)
        mono = audioop.tomono(stereo, 2, 0.5, 0.5)
        expected, _ = audioop.ratecv(mono, 2, 1, 48_000, 16_000, None)
        callback.assert_awaited_once_with(speaker_id, expected, token)

        reply = _opus(4000)
        packet = client._get_voice_packet(reply)
        frame = transport._authenticate_packet(packet, key)
        assert transport._decrypt_frame(frame, speaker, listener.user_id) == reply
    finally:
        await receiver.close()


def test_native_rtp_authentication_extensions_and_dave_attribution(participants):
    import nacl.exceptions
    from nacl.secret import Aead

    speaker_id, speaker, receiver = participants
    key = bytes(range(32))
    # 이 RTP 패킷은 패딩, 헤더 확장, CSRC 하나를 포함한다.
    # 확장 데이터와 패딩은 음성 프레임과 함께 전송 계층에서 암호화된다.
    header = struct.pack(">BBHIIIHH", 0xB1, 120, 1, 960, 42, 12, 0xBEDE, 1)

    def wrap(inner, counter):
        suffix = struct.pack(">I", counter)
        body = b"\x10\x10\x00\x00" + inner + b"\x00\x02"
        return header + Aead(key).encrypt(body, header, suffix + bytes(20)).ciphertext + suffix

    opus = _opus()
    frame = speaker.encrypt_opus(opus)
    packet = wrap(frame, 1)
    with pytest.raises(nacl.exceptions.CryptoError):
        transport._authenticate_packet(packet, bytes(32))
    with pytest.raises(ValueError):
        transport._authenticate_packet(wrap(opus, 2), key)
    assert transport._authenticate_packet(packet, key) == frame
    with pytest.raises(ValueError):
        transport._decrypt_frame(frame, receiver, speaker_id + 1)
    assert transport._decrypt_frame(frame, receiver, speaker_id) == opus


@pytest.mark.parametrize("first_sequence", [0, 65534])
async def test_native_initial_dave_frames_reordered_before_decryption(
    participants, first_sequence
):
    from nacl.secret import Aead

    speaker_id, speaker, receiver = participants
    key = bytes(range(32))
    state = SimpleNamespace(
        can_encrypt=True,
        dave_session=receiver,
        secret_key=key,
        remove_socket_listener=Mock(),
        stop_connecting=Mock(),
    )
    channel = Mock(spec=discord.VoiceChannel)
    voice = SimpleNamespace(
        channel=channel, self_deaf=False, deaf=False, self_mute=False, mute=False, suppress=False
    )
    member = SimpleNamespace(voice=voice, bot=False)
    client = SimpleNamespace(
        channel=channel,
        speakers={42: speaker_id},
        _connection=state,
        is_connected=lambda: True,
        stop=Mock(),
        disconnect=AsyncMock(),
    )
    channel.guild = SimpleNamespace(
        voice_client=client, me=SimpleNamespace(voice=voice), get_member={speaker_id: member}.get
    )
    packets = []
    decoder = discord.opus.Decoder()
    stereo = bytearray()
    for index, amplitude in enumerate((2000, 4000, 8000)):
        opus = _opus(amplitude)
        stereo.extend(decoder.decode(opus, fec=False))
        frame = speaker.encrypt_opus(opus)
        sequence = (first_sequence + index) % 65536
        header = struct.pack(">BBHII", 0x80, 120, sequence, 960 * index, 42)
        suffix = struct.pack(">I", index)
        ciphertext = Aead(key).encrypt(frame, header, suffix + bytes(20)).ciphertext
        packets.append(header + ciphertext + suffix)
    mono = audioop.tomono(stereo, 2, 0.5, 0.5)
    expected, _ = audioop.ratecv(mono, 2, 1, 48_000, 16_000, None)
    delivered = asyncio.Queue()

    async def on_utterance(user_id, pcm, token):
        await delivered.put((user_id, pcm))

    handle = transport.VoiceHandle(
        channel, client, on_utterance, consent_for={speaker_id: object()}.get
    )

    def deliver_packets():
        for index in (2, 0, 1):
            handle._from_socket(packets[index])

    try:
        await asyncio.to_thread(deliver_packets)
        assert await asyncio.wait_for(delivered.get(), timeout=3) == (speaker_id, expected)
        assert delivered.empty()
    finally:
        await handle.close()
