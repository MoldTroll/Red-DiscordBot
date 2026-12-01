"""Discord voice transport for the VoiceChat cog (discord.py 2.7.1)."""

from __future__ import annotations

import asyncio
import audioop
import io
import logging
import queue
import struct
import time
import wave
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version

import discord
import lavalink
from discord.voice_state import VoiceConnectionState

log = logging.getLogger("red.voicechat.transport")
_MODE = "aead_xchacha20_poly1305_rtpsize"
_JITTER = 0.060
_SILENCE = 0.55
_MAX_SPEAKERS = 12
_MAX_SEGMENT = 15 * 16_000 * 2
_MAX_UTTERANCES = 8
_MAX_PENDING = 12
_FRAME = 960 * 2 * 2  # discord.py consumes 20 ms of stereo 48 kHz PCM per read.
UtteranceCallback = Callable[[int, bytes], Awaitable[None]]


def _omit_voice_frames(record: logging.LogRecord) -> bool:
    # In discord.py 2.7.1 these DEBUG dumps include IDENTIFY/RESUME tokens
    # and SESSION_DESCRIPTION's transport key. Keep other gateway diagnostics.
    if record.msg in ("Sending voice websocket frame: %s.", "Voice websocket frame received: %s"):
        return False
    if record.msg == "For Shard ID %s: WebSocket Event: %s":
        event = record.args[1]
        return event.get("t") not in ("VOICE_SERVER_UPDATE", "VOICE_STATE_UPDATE")
    return True


def _decrypt_packet(packet: bytes, key: bytes, session, user_id: int) -> bytes:
    """Authenticate the RTP header/payload, then decrypt the sender's DAVE frame."""
    import davey
    from nacl.secret import Aead

    if len(packet) < 12 or packet[0] >> 6 != 2 or packet[1] & 0x7F != 120:
        raise ValueError("Expected an Opus RTP packet")
    header_len = 12 + (packet[0] & 15) * 4
    extension_len = 0
    if packet[0] & 0x10:
        if len(packet) < header_len + 4:
            raise ValueError("Truncated RTP extension")
        extension_len = 4 * int.from_bytes(packet[header_len + 2 : header_len + 4], "big")
        header_len += 4
    if len(packet) <= header_len + 16 + 4:
        raise ValueError("Truncated RTP payload")
    payload = Aead(key).decrypt(
        packet[header_len:-4], packet[:header_len], packet[-4:] + bytes(20)
    )
    if packet[0] & 0x20:
        padding = payload[-1]
        if not 0 < padding <= len(payload):
            raise ValueError("Invalid RTP padding")
        payload = payload[:-padding]
    frame = payload[extension_len:]
    if not session.ready or not frame.endswith(b"\xfa\xfa"):
        raise ValueError("Expected a DAVE audio frame")
    opus = session.decrypt(user_id, davey.MediaType.audio, frame)
    # davey can pass non-protocol frames through unchanged during transitions.
    if not opus or opus == frame:
        raise ValueError("DAVE did not decrypt the frame")
    return opus


def _human_in_channel(channel, user_id):
    member = channel.guild.get_member(user_id)
    if member is None or member.bot:
        return False
    voice = member.voice
    return (
        voice is not None
        and voice.channel == channel
        and not (voice.mute or voice.self_mute or voice.suppress)
    )


@dataclass
class _Stream:
    ssrc: int
    last_received: float
    highest: int
    decoder: discord.opus.Decoder = field(default_factory=lambda: discord.opus.Decoder())
    pending: dict[int, tuple[float, bytes]] = field(default_factory=dict)
    played: int | None = None
    pcm: bytearray = field(default_factory=bytearray)
    last_voice: float = 0
    rate_state: tuple | None = None


class _Receiver:
    """All codec, jitter and segmentation state is owned by the event loop."""

    def __init__(self, channel, on_utterance: UtteranceCallback):
        self.channel = channel
        self.callback = on_utterance
        self.streams: dict[int, _Stream] = {}
        self.utterances = asyncio.Queue(maxsize=_MAX_UTTERANCES)
        self.worker = asyncio.create_task(self._deliver(), name="VoiceChat utterances")

    async def _deliver(self):
        while True:
            user_id, pcm = await self.utterances.get()
            try:
                if _human_in_channel(self.channel, user_id):
                    await self.callback(user_id, pcm)
            except Exception:
                log.warning("VoiceChat utterance callback failed")

    def _finish(self, user_id, stream):
        if stream.pcm:
            if not self.utterances.full():
                self.utterances.put_nowait((user_id, bytes(stream.pcm)))
            stream.pcm.clear()

    def feed(self, user_id, ssrc, sequence, opus, now):
        if not _human_in_channel(self.channel, user_id):
            self.streams.pop(user_id, None)
            return
        stream = self.streams.get(user_id)
        if stream is None or stream.ssrc != ssrc or now - stream.last_received >= _SILENCE:
            if stream is None and len(self.streams) >= _MAX_SPEAKERS:
                return
            if stream is not None and stream.ssrc == ssrc:
                self._drain(user_id, stream, now)
                self._finish(user_id, stream)
            stream = self.streams[user_id] = _Stream(ssrc, now, sequence)
        # Unwrap uint16 relative to this speaker's most recent sequence.
        pos = stream.highest + ((sequence - stream.highest + 32768) % 65536 - 32768)
        if (stream.played is not None and pos <= stream.played) or pos in stream.pending:
            return
        stream.highest = max(pos, stream.highest)
        stream.pending[pos] = (now, opus)
        stream.last_received = now
        self._drain(user_id, stream, now)

    def _drain(self, user_id, stream, now):
        while stream.pending:
            pos = min(stream.pending)
            received, opus = stream.pending[pos]
            if now - received < _JITTER and len(stream.pending) < _MAX_PENDING:
                return
            del stream.pending[pos]
            gap = 0 if stream.played is None else pos - stream.played - 1
            stream.played = pos
            try:
                if gap > 5:
                    self._finish(user_id, stream)
                    stream.decoder = discord.opus.Decoder()
                    stream.rate_state = None
                elif gap and stream.pcm:
                    for _ in range(gap):
                        self._append(
                            user_id,
                            stream,
                            stream.decoder.decode(None, fec=False),
                            received,
                            plc=True,
                        )
                self._append(user_id, stream, stream.decoder.decode(opus, fec=False), received)
            except (discord.opus.OpusError, ValueError):
                # A bad packet only affects this speaker.
                continue

    def _append(self, user_id, stream, stereo, now, *, plc=False):
        mono = audioop.tomono(stereo, 2, 0.5, 0.5)
        pcm, stream.rate_state = audioop.ratecv(mono, 2, 1, 48_000, 16_000, stream.rate_state)
        if not plc and audioop.rms(pcm, 2) >= 64:
            stream.last_voice = now
        elif not stream.pcm or now - stream.last_voice >= _SILENCE:
            self._finish(user_id, stream)
            return
        available = _MAX_SEGMENT - len(stream.pcm)
        stream.pcm.extend(pcm[:available])
        if len(stream.pcm) == _MAX_SEGMENT:
            self._finish(user_id, stream)
            stream.pcm.extend(pcm[available:])

    def tick(self, now):
        for user_id, stream in list(self.streams.items()):
            if not _human_in_channel(self.channel, user_id):
                del self.streams[user_id]
                continue
            self._drain(user_id, stream, now)
            if now - stream.last_voice >= _SILENCE:
                self._finish(user_id, stream)
            if now - stream.last_received >= _SILENCE:
                del self.streams[user_id]

    def reset(self):
        self.streams.clear()
        while not self.utterances.empty():
            self.utterances.get_nowait()

    async def close(self):
        self.reset()
        self.worker.cancel()
        await asyncio.gather(self.worker, return_exceptions=True)


class _WavSource(discord.AudioSource):
    """Convert bounded in-memory PCM16 WAV incrementally on the audio thread."""

    def __init__(self, wav_bytes: bytes):
        if len(wav_bytes) > 24 * 1024 * 1024:
            raise ValueError("WAV exceeds 24 MiB")
        try:
            self.wav = wave.open(io.BytesIO(wav_bytes), "rb")
        except (EOFError, wave.Error) as exc:
            raise ValueError("Invalid PCM16 WAV") from exc
        self.channels = self.wav.getnchannels()
        self.rate = self.wav.getframerate()
        self.remaining = self.wav.getnframes()
        if (
            self.channels not in (1, 2)
            or self.wav.getsampwidth() != 2
            or not 8_000 <= self.rate <= 192_000
            or not 0 < self.remaining <= self.rate * 120
        ):
            self.cleanup()
            raise ValueError("Expected up to 120 seconds of mono/stereo PCM16 WAV at 8–192 kHz")
        self.buffer = bytearray()
        self.rate_state = None

    def read(self):
        while len(self.buffer) < _FRAME and self.remaining:
            count = min(self.remaining, self.rate // 50 + 1)
            data = self.wav.readframes(count)
            if len(data) != count * 2 * self.channels:
                raise ValueError("Truncated PCM16 WAV")
            self.remaining -= count
            if self.channels == 1:
                data = audioop.tostereo(data, 2, 1.0, 1.0)
            pcm, self.rate_state = audioop.ratecv(data, 2, 2, self.rate, 48_000, self.rate_state)
            self.buffer.extend(pcm)
        frame = bytes(self.buffer[:_FRAME])
        del self.buffer[:_FRAME]
        return frame.ljust(_FRAME, b"\0") if frame else b""

    def cleanup(self):
        if hasattr(self, "wav"):
            self.wav.close()


class _VoiceState(VoiceConnectionState):
    async def _voice_connect(self, **kwargs):
        if self.guild.voice_client is not self.voice_client:
            raise RuntimeError("Guild voice connection changed during handshake")
        await super()._voice_connect(**kwargs)

    async def _voice_disconnect(self):
        # discord.py also disconnects internally from the gateway poller. A
        # stale protocol may close its sockets but must not leave another VC.
        if self.guild.voice_client is self.voice_client:
            if self.voice_client.channel is None:
                # discord.py resolved an external move to an uncached channel.
                self.voice_client.channel = self.voice_client._join_channel
            await super()._voice_disconnect()
        else:
            self._expecting_disconnect = True


class _VoiceClient(discord.VoiceClient):
    supported_modes = (_MODE,)

    def __init__(self, client, channel):
        self._join_channel = channel
        self.speakers: dict[int, int] = {}
        self.handle: VoiceHandle | None = None
        self.gateway = None
        super().__init__(client, channel)

    @property
    def guild(self):
        return self._join_channel.guild

    def create_connection_state(self):
        return _VoiceState(self, hook=self._voice_event)

    async def _voice_event(self, ws, message):
        if self.gateway is not ws:
            self.speakers.clear()
            if self.handle:
                self.handle._start_close()
            self.gateway = ws
        op, data = message["op"], message["d"]
        if op == ws.CLIENT_DISCONNECT:
            self._forget(int(data["user_id"]))
        elif op == ws.SPEAKING:
            user_id, ssrc = int(data["user_id"]), data["ssrc"]
            previous = self.speakers.get(ssrc)
            if previous == user_id:
                return
            if previous is not None:
                self._forget(previous)
            self._forget(user_id)
            # Gateway mapping and guild member/voice caches arrive independently.
            # Check current membership, bot and mute flags when consuming audio.
            if len(self.speakers) < 256:
                self.speakers[ssrc] = user_id

    def _forget(self, user_id):
        for ssrc, mapped in tuple(self.speakers.items()):
            if mapped == user_id:
                del self.speakers[ssrc]
        if self.handle:
            self.handle.receiver.streams.pop(user_id, None)

    def _can_speak(self):
        member = self.guild.me
        voice = member.voice if member else None
        return (
            self.guild.voice_client is self
            and self.channel == self._join_channel
            and voice is not None
            and voice.channel == self._join_channel
            and not (voice.mute or voice.self_mute)
            and self.handle is not None
            and self.handle.closing is None
        )

    def _get_voice_packet(self, opus):
        if not self._can_speak():
            raise RuntimeError("VoiceChat cannot speak in this channel")
        # Stock 2.7.1 sends clear Opus inside the outer encryption when DAVE is
        # unavailable. Require DAVE even if readiness changes during playback.
        state = self._connection
        session = state.dave_session
        if not state.dave_protocol_version or not session or not session.ready:
            raise RuntimeError("DAVE session is not ready for playback")
        encrypted = session.encrypt_opus(opus)
        header = struct.pack(">BBHII", 0x80, 120, self.sequence, self.timestamp, self.ssrc)
        return self._encrypt_aead_xchacha20_poly1305_rtpsize(header, encrypted)

    async def disconnect(self, *, force=False):
        if self.guild.voice_client is self:
            await super().disconnect(force=force)
        else:
            await self._connection.disconnect(force=True, wait=False)

    def cleanup(self):
        if self.guild.voice_client is self:
            # VoiceProtocol.cleanup derives the cache key from .channel, which
            # may be None after an external move to an uncached channel.
            key, _ = self._join_channel._get_voice_client_key()
            self._state._remove_voice_client(key)
        if self.handle:
            self.handle._start_close()


class VoiceHandle:
    def __init__(self, channel, client, on_utterance):
        self.channel = channel
        self.client = client
        self.receiver = _Receiver(channel, on_utterance)
        self.packets = queue.Queue(maxsize=128)
        self.closing = None
        self.playback = None
        self.loop = asyncio.get_running_loop()
        client.handle = self
        self.pump = asyncio.create_task(self._receive(), name="VoiceChat packet receiver")

    def _from_socket(self, data):
        # SocketReader is a thread. Never enqueue an unbounded series of
        # call_soon_threadsafe callbacks when the event loop is busy.
        if 12 <= len(data) <= 2048 and data[0] >> 6 == 2 and data[1] & 0x7F == 120:
            try:
                self.packets.put_nowait((time.monotonic(), data))
            except queue.Full:
                pass

    def _owned(self):
        return (
            self.channel.guild.voice_client is self.client and self.client.channel == self.channel
        )

    async def _receive(self):
        try:
            while self._owned() and self.client.is_connected():
                now = time.monotonic()
                state = self.client._connection
                own_voice = self.channel.guild.me.voice
                if own_voice is not None and own_voice.channel != self.channel:
                    break
                listening = (
                    own_voice is not None
                    and not (own_voice.deaf or own_voice.self_deaf)
                    and state.can_encrypt
                )
                if not listening:
                    self.receiver.reset()
                for _ in range(128):
                    try:
                        received, data = self.packets.get_nowait()
                    except queue.Empty:
                        break
                    if not listening or now - received >= _SILENCE:
                        continue
                    sequence, _, ssrc = struct.unpack_from(">HII", data, 2)
                    user_id = self.client.speakers.get(ssrc)
                    if user_id is None or not _human_in_channel(self.channel, user_id):
                        continue
                    try:
                        opus = _decrypt_packet(
                            data, bytes(state.secret_key), state.dave_session, user_id
                        )
                    except Exception:
                        # Includes unauthenticated packets and keys changing mid-call.
                        continue
                    self.receiver.feed(user_id, ssrc, sequence, opus, received)
                self.receiver.tick(now)
                await asyncio.sleep(0.02)
        except Exception:
            log.error("Discord voice receiver stopped")
        finally:
            self._start_close()

    async def play_wav(self, wav_bytes: bytes) -> None:
        """Play a PCM16 WAV to completion. Cancelling the wait stops playback."""
        if self.playback is not None:
            raise RuntimeError("VoiceChat is already playing")
        if self.closing or not self._owned() or not self.client.is_connected():
            raise RuntimeError("VoiceChat is disconnected")
        if not self.client._can_speak():
            raise RuntimeError("VoiceChat cannot speak in this channel")
        if not self.client._connection.can_encrypt:
            raise RuntimeError("DAVE session is not ready for playback")
        future = self.loop.create_future()
        source = _WavSource(wav_bytes)

        def finished(error):
            if not future.done():
                if error is None:
                    future.set_result(None)
                else:
                    future.set_exception(error)

        try:
            self.client.play(
                source, after=lambda exc: self.loop.call_soon_threadsafe(finished, exc)
            )
        except BaseException:
            source.cleanup()
            raise
        self.playback = future
        try:
            await future
        except asyncio.CancelledError:
            self.client.stop()
            raise
        finally:
            self.playback = None

    def _start_close(self):
        if self.closing is None:
            operation = self._close()
        elif self.closing.done() and (
            self.closing.cancelled() or self.closing.exception() is not None
        ):
            operation = self._retry_disconnect()
        else:
            return self.closing
        self.closing = asyncio.create_task(operation, name="VoiceChat disconnect")
        self.closing.add_done_callback(self._report_close_failure)
        return self.closing

    @staticmethod
    def _report_close_failure(task):
        if not task.cancelled() and task.exception() is not None:
            log.warning("VoiceChat disconnect failed")

    async def _retry_disconnect(self):
        # The worker, listener and player have already been stopped. Retry
        # only the Discord leave, and only while this client owns the guild.
        if self.channel.guild.voice_client is self.client:
            await self.client.disconnect(force=True)

    async def close(self) -> None:
        """Stop capture and playback and release this handle's guild connection."""
        await asyncio.shield(self._start_close())

    async def _close(self):
        self.pump.cancel()
        if self.playback and not self.playback.done():
            self.playback.set_exception(RuntimeError("VoiceChat closed during playback"))
        try:
            self.client._connection.remove_socket_listener(self._from_socket)
            self.client.stop()
        finally:
            try:
                await self.receiver.close()
                await asyncio.gather(self.pump, return_exceptions=True)
            finally:
                self.client.handle = None
                self.client.speakers.clear()
                await self.client.disconnect(force=True)


async def connect_voice(
    channel: discord.VoiceChannel, on_utterance: UtteranceCallback
) -> VoiceHandle:
    """Join a free guild voice connection and deliver per-user mono 16 kHz s16le."""
    if not isinstance(channel, discord.VoiceChannel):
        raise ValueError("VoiceChat requires a regular guild voice channel")
    guild = channel.guild
    if guild.me is None:
        raise RuntimeError("The bot member is unavailable")
    if guild.voice_client is not None or guild.me.voice is not None:
        raise RuntimeError("Guild voice connection is in use")
    try:
        lavalink.get_player(guild.id)
    except (lavalink.NodeNotFound, lavalink.PlayerNotFound):
        pass
    else:
        raise RuntimeError("Guild voice connection is in use by Lavalink")
    permissions = channel.permissions_for(guild.me)
    if not (permissions.view_channel and permissions.connect and permissions.speak):
        raise RuntimeError("VoiceChat requires View Channel, Connect and Speak")
    try:
        if version("davey") != "0.1.7" or discord.__version__ != "2.7.1":
            raise RuntimeError("Install the matching Red-DiscordBot[voicechat] extra")
        discord.opus.Decoder.get_opus_version()
    except (PackageNotFoundError, discord.opus.OpusNotLoaded) as exc:
        raise RuntimeError("Install Red-DiscordBot[voicechat] and libopus") from exc

    # The main gateway may deliver a late VOICE_SERVER_UPDATE after a failed
    # join. Keep this specific filter for the lifetime of the process.
    logging.getLogger("discord.gateway").addFilter(_omit_voice_frames)
    client = None

    def create_client(bot, target):
        nonlocal client
        client = _VoiceClient(bot, target)
        return client

    try:
        await channel.connect(
            cls=create_client, self_deaf=False, self_mute=False, reconnect=False, timeout=20
        )
        if not client or guild.voice_client is not client or client.channel != channel:
            raise RuntimeError("Guild voice connection changed during join")
        if client.mode != _MODE or not client._connection.dave_protocol_version:
            raise RuntimeError("Discord did not negotiate DAVE voice")
        handle = VoiceHandle(channel, client, on_utterance)
        client._connection.add_socket_listener(handle._from_socket)
        return handle
    except BaseException:
        if client and client.handle:
            await client.handle.close()
        elif client:
            await asyncio.shield(client.disconnect(force=True))
        raise
