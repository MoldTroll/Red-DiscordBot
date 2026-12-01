"""Offline round trip through two native DAVE endpoints and Discord's Opus codec."""

import struct
from types import SimpleNamespace

import discord
import pytest

from redbot.cogs.voicechat import transport


def _vector(value):
    """Encode a short MLS opaque vector (RFC 9420 section 2.1.2)."""
    size = len(value)
    assert size < 16384
    prefix = bytes([size]) if size < 64 else struct.pack(">H", 0x4000 | size)
    return prefix + value


@pytest.fixture
def participants():
    """The local gateway signs one external MLS Add proposal with an ephemeral key."""
    davey = pytest.importorskip("davey")
    pytest.importorskip("nacl.secret")
    ec = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ec")
    from cryptography.hazmat.primitives import hashes, serialization

    channel_id, speaker_id, receiver_id = 123, 456, 789
    speaker = davey.DaveSession(1, speaker_id, channel_id)
    receiver = davey.DaveSession(1, receiver_id, channel_id)
    gateway_key = ec.generate_private_key(ec.SECP256R1())
    public = gateway_key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    external_sender = _vector(public) + b"\x00\x01" + _vector(b"gateway")
    for participant in (speaker, receiver):
        participant.set_external_sender(external_sender)

    # RFC 9420 sections 6.1 and 12.1.8.1. External sender zero proposes adding
    # the receiver's fresh key package to the group's initial epoch.
    group = _vector(struct.pack(">Q", channel_id))
    public_message = struct.pack(">HH", 1, 1)
    sender = struct.pack(">QBI", 0, 2, 0)
    proposal = struct.pack(">BH", 2, 1) + receiver.get_serialized_key_package()
    content = public_message + group + sender + _vector(b"") + proposal
    signed = _vector(b"MLS 1.0 FramedContentTBS") + _vector(content)
    signature = gateway_key.sign(signed, ec.ECDSA(hashes.SHA256()))
    add = _vector(content + _vector(signature))
    result = speaker.process_proposals(davey.ProposalsOperationType.append, add)
    speaker.process_commit(result.commit)
    receiver.process_welcome(result.welcome)
    assert speaker.ready and receiver.ready
    return speaker_id, speaker, receiver


def _opus():
    # Twenty milliseconds of a stereo square wave, encoded by real libopus.
    cycle = struct.pack("<hh", 2000, 2000) * 48 + struct.pack("<hh", -2000, -2000) * 48
    return discord.opus.Encoder().encode(cycle * 10, 960)


def test_native_dave_opus_round_trip(participants):
    speaker_id, speaker, receiver = participants
    key = bytes(range(32))
    client = object.__new__(transport._VoiceClient)
    guild = SimpleNamespace(voice_client=client)
    client.channel = client._join_channel = SimpleNamespace(guild=guild)
    guild.me = SimpleNamespace(
        voice=SimpleNamespace(channel=client.channel, mute=False, self_mute=False)
    )
    client.handle = SimpleNamespace(closing=None)
    client._connection = SimpleNamespace(
        ssrc=42, dave_session=speaker, dave_protocol_version=1, secret_key=key
    )
    client.sequence, client.timestamp, client._incr_nonce = 1, 960, 0
    opus = _opus()
    packet = client._get_voice_packet(opus)
    received = transport._decrypt_packet(packet, key, receiver, speaker_id)
    assert received == opus
    decoded = discord.opus.Decoder().decode(received, fec=False)
    assert len(decoded) == 3840 and any(decoded)
    guild.me.voice.mute = True
    with pytest.raises(RuntimeError, match="cannot speak"):
        client._get_voice_packet(opus)
    guild.me.voice.mute = False
    client._connection.dave_protocol_version = 0
    with pytest.raises(RuntimeError, match="DAVE"):
        client._get_voice_packet(opus)


def test_native_rtp_authentication_extensions_and_dave_attribution(participants):
    import nacl.exceptions
    from nacl.secret import Aead

    speaker_id, speaker, receiver = participants
    key = bytes(range(32))
    # Padding, extension preamble and one CSRC. Only the extension contents
    # and the padding travel inside the transport ciphertext.
    header = struct.pack(">BBHIIIHH", 0xB1, 120, 1, 960, 42, 12, 0xBEDE, 1)

    def wrap(inner, counter):
        suffix = struct.pack(">I", counter)
        body = b"\x10\x10\x00\x00" + inner + b"\x00\x02"
        return header + Aead(key).encrypt(body, header, suffix + bytes(20)).ciphertext + suffix

    opus = _opus()
    frame = speaker.encrypt_opus(opus)
    packet = wrap(frame, 1)
    with pytest.raises(nacl.exceptions.CryptoError):
        transport._decrypt_packet(packet, bytes(32), receiver, speaker_id)
    with pytest.raises(ValueError):
        transport._decrypt_packet(wrap(opus, 2), key, receiver, speaker_id)
    with pytest.raises(ValueError):
        transport._decrypt_packet(packet, key, receiver, speaker_id + 1)
    assert transport._decrypt_packet(packet, key, receiver, speaker_id) == opus
