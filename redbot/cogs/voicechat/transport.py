"""VoiceChat 코그에서 사용하는 discord.py 2.7.1 음성 전송 계층."""

from __future__ import annotations

import asyncio
import audioop
import io
import logging
import queue
import struct
import threading
import time
import wave
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version

import discord
import lavalink
from discord.voice_state import ConnectionFlowState, VoiceConnectionState

from .services import MAX_PCM_BLOCK, MAX_WAV_SECONDS, PCM_RATE

log = logging.getLogger("red.voicechat.transport")
_MODE = "aead_xchacha20_poly1305_rtpsize"
_JITTER = 0.060
_SILENCE = 0.55
_MAX_SPEAKERS = 12
_MAX_SEGMENT = 15 * 16_000 * 2
_MAX_UTTERANCES = 8
_MAX_PENDING = 12
_FRAME = 960 * 2 * 2  # discord.py가 한 번에 읽는 48 kHz 스테레오 PCM 20 ms의 바이트 수
UtteranceCallback = Callable[[int, bytes, object], Awaitable[None]]


def _omit_voice_frames(record: logging.LogRecord) -> bool:
    # discord.py 2.7.1의 이 DEBUG 메시지에 IDENTIFY·RESUME 토큰과
    # SESSION_DESCRIPTION의 전송 키가 포함된다.
    if record.msg in ("Sending voice websocket frame: %s.", "Voice websocket frame received: %s"):
        return False
    if record.msg == "For Shard ID %s: WebSocket Event: %s":
        event = record.args[1]
        return event.get("t") not in ("VOICE_SERVER_UPDATE", "VOICE_STATE_UPDATE")
    return True


def _authenticate_packet(packet: bytes, key: bytes) -> bytes:
    """RTP 헤더와 페이로드를 인증하고 지터 버퍼에 넣을 DAVE 프레임을 추출한다."""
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
    if not frame.endswith(b"\xfa\xfa"):
        raise ValueError("Expected a DAVE audio frame")
    return frame


def _decrypt_frame(frame: bytes, session, user_id: int) -> bytes:
    """지터 버퍼가 정렬한 프레임을 해당 화자의 키로 복호화한다."""
    import davey

    opus = session.decrypt(user_id, davey.MediaType.audio, frame)
    # 키 전환 중에는 davey가 DAVE 형식이 아닌 프레임을 그대로 반환할 수 있다.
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


@dataclass(frozen=True, eq=False, repr=False)
class _Source:
    user_id: int
    ssrc: int
    session: object
    epoch_authenticator: bytes
    consent: object
    names: tuple[str, ...] | None = None

    def matches(self, other):
        # 같은 화자의 재동의나 같은 세션 객체의 MLS 그룹 재초기화도 구분한다.
        return (
            other is not None
            and self.consent is other.consent
            and self.names == other.names
            and self.user_id == other.user_id
            and self.ssrc == other.ssrc
            and self.session is other.session
            and self.epoch_authenticator == other.epoch_authenticator
        )


@dataclass(repr=False)
class _Stream:
    source: _Source
    last_received: float
    highest: int
    decoder: discord.opus.Decoder = field(default_factory=lambda: discord.opus.Decoder())
    pending: dict[int, tuple[float, bytes]] = field(default_factory=dict)
    played: int | None = None
    pcm: bytearray = field(default_factory=bytearray)
    receipt: object = None
    last_voice: float = 0
    rate_state: tuple | None = None


class _Receiver:
    """이벤트 루프에서 화자별 코덱, 지터 버퍼와 발화 분할 상태를 관리한다."""

    def __init__(self, handle, on_utterance: UtteranceCallback):
        self.handle = handle
        self.channel = handle.channel
        self.callback = on_utterance
        self.capture = None
        self.names = None
        self.streams: dict[int, _Stream] = {}
        self.utterances = asyncio.Queue(maxsize=_MAX_UTTERANCES)
        self.closed = False
        self.worker = asyncio.create_task(self._deliver(), name="VoiceChat utterances")

    async def _deliver(self):
        while not self.closed:
            source, pcm, receipt, end = await self.utterances.get()
            try:
                if source.matches(self.source_for(source.ssrc)):
                    if self.capture is None:
                        await self.callback(source.user_id, pcm, source.consent)
                    elif receipt is not None:
                        await self.callback(
                            source.user_id, pcm, source.consent, receipt=receipt, ended=end
                        )
            except asyncio.CancelledError:
                # 콜백이 기다리던 하위 작업만 취소됐으면 다음 발화를 계속 처리한다.
                if self.worker.cancelling():
                    raise
            except Exception:
                log.warning("VoiceChat utterance callback failed")
            finally:
                del source, pcm, receipt
                self.utterances.task_done()

    def _finish(self, stream):
        if stream.pcm:
            if not self.utterances.full():
                self.utterances.put_nowait(
                    (stream.source, bytes(stream.pcm), stream.receipt, stream.last_voice)
                )
            stream.receipt = None
            stream.pcm.clear()

    def source_for(self, ssrc):
        client = self.handle.client
        user_id = client.speakers.get(ssrc)
        if type(user_id) is not int or not 0 < user_id < 2**64:
            return None
        if self.handle.consent_for is None:
            return None
        token = self.handle.consent_for(user_id)
        if (
            token is None
            or not self.handle._can_listen()
            or not _human_in_channel(self.channel, user_id)
        ):
            return None
        session = client._connection.dave_session
        epoch = session.get_epoch_authenticator()
        if not epoch:
            return None
        # 지터 버퍼에 남아 있는 프레임에 새 별명이 소급되지 않도록 소켓에서도 고정한다.
        names = None if self.names is None else tuple(self.names())
        return _Source(user_id, ssrc, session, epoch, token, names)

    def feed(self, source, sequence, frame, now):
        user_id = source.user_id
        stream = self.streams.get(user_id)
        if stream is not None and not stream.source.matches(source):
            del self.streams[user_id]
            stream = None
        if stream is None or now - stream.last_received >= _SILENCE:
            if stream is None and len(self.streams) >= _MAX_SPEAKERS:
                return
            if stream is not None:
                self._drain(stream, now)
                self._finish(stream)
            stream = self.streams[user_id] = _Stream(source, now, sequence)
        # 화자의 최근 순번을 기준으로 16비트 RTP 순번의 순환을 보정한다.
        pos = stream.highest + ((sequence - stream.highest + 32768) % 65536 - 32768)
        if (stream.played is not None and pos <= stream.played) or pos in stream.pending:
            return
        stream.highest = max(pos, stream.highest)
        stream.pending[pos] = (now, frame)
        stream.last_received = now
        self._drain(stream, now)

    def _drain(self, stream, now):
        while stream.pending:
            pos = min(stream.pending)
            received, frame = stream.pending[pos]
            if now - received < _JITTER and len(stream.pending) < _MAX_PENDING:
                return
            del stream.pending[pos]
            try:
                opus = _decrypt_frame(frame, stream.source.session, stream.source.user_id)
            except Exception:
                # 해당 화자와 현재 에포크로 복호화할 수 없는 프레임을 버린다.
                continue
            gap = 0 if stream.played is None else pos - stream.played - 1
            stream.played = pos
            try:
                if gap > 5:
                    self._finish(stream)
                    stream.decoder = discord.opus.Decoder()
                    stream.rate_state = None
                elif gap and stream.pcm:
                    for _ in range(gap):
                        self._append(
                            stream,
                            stream.decoder.decode(None, fec=False),
                            received,
                            plc=True,
                        )
                self._append(stream, stream.decoder.decode(opus, fec=False), received)
            except (discord.opus.OpusError, ValueError):
                # 손상된 패킷은 이 화자의 디코더에서 건너뛴다.
                continue

    def _append(self, stream, stereo, now, *, plc=False):
        mono = audioop.tomono(stereo, 2, 0.5, 0.5)
        pcm, stream.rate_state = audioop.ratecv(mono, 2, 1, 48_000, 16_000, stream.rate_state)
        if not plc and audioop.rms(pcm, 2) >= 64:
            # VAD 무음과 STT 지연이 발화 시작 시각을 늦추지 않게 한다.
            if not stream.pcm and self.capture is not None:
                stream.receipt = self.capture(
                    stream.source.consent, now, names=stream.source.names
                )
            stream.last_voice = max(stream.last_voice, now)
        elif not stream.pcm or now - stream.last_voice >= _SILENCE:
            self._finish(stream)
            return
        available = _MAX_SEGMENT - len(stream.pcm)
        stream.pcm.extend(pcm[:available])
        if len(stream.pcm) == _MAX_SEGMENT:
            self._finish(stream)
            if len(pcm) > available and self.capture is not None:
                stream.receipt = self.capture(
                    stream.source.consent, now, names=stream.source.names
                )
            stream.pcm.extend(pcm[available:])

    def tick(self, now):
        for user_id, stream in list(self.streams.items()):
            source = stream.source
            if not source.matches(self.source_for(source.ssrc)):
                del self.streams[user_id]
                continue
            self._drain(stream, now)
            if now - stream.last_voice >= _SILENCE:
                self._finish(stream)
            if now - stream.last_received >= _SILENCE:
                del self.streams[user_id]

    def forget(self, user_id):
        self.streams.pop(user_id, None)
        # 화자가 같은 SSRC로 재입장해도 퇴장 전의 발화를 전달하지 않는다.
        for _ in range(self.utterances.qsize()):
            item = self.utterances.get_nowait()
            if item[0].user_id != user_id:
                self.utterances.put_nowait(item)
            self.utterances.task_done()

    def reset(self):
        self.streams.clear()
        while not self.utterances.empty():
            self.utterances.get_nowait()
            self.utterances.task_done()

    async def close(self):
        self.closed = True
        self.reset()
        self.worker.cancel()
        await asyncio.gather(self.worker, return_exceptions=True)


class _WavSource(discord.AudioSource):
    """오디오 스레드에서 메모리의 PCM16 WAV를 프레임 단위로 변환한다."""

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
        self.exhausted = False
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
        if not frame:
            self.exhausted = True
            return b""
        return frame.ljust(_FRAME, b"\0")

    def cleanup(self):
        if hasattr(self, "wav"):
            self.wav.close()


class _PCMSource(discord.AudioSource):
    """루프가 20 ms 분량씩 넣고 Discord 스레드가 대기 없이 꺼낸다."""

    frame_size = PCM_RATE * 2 // 50

    def __init__(self):
        # 긴 음성도 HTTP 시간 제한 안에 받을 수 있도록 원래 24 kHz 모노로 보관한다.
        self.frames = queue.Queue(maxsize=MAX_WAV_SECONDS * 50 + 1)
        self.tail = b""
        self.total = 0
        self.rate_state = None
        self.exhausted = False
        self.first_read = None
        self.underruns = 0

    def feed(self, data: bytes):
        self.total += len(data)
        if (
            not 0 < len(data) <= MAX_PCM_BLOCK
            or len(data) % 2
            or self.total > MAX_WAV_SECONDS * PCM_RATE * 2
        ):
            raise ValueError("Invalid or oversized PCM stream")
        data = self.tail + data
        end = len(data) - len(data) % self.frame_size
        for start in range(0, end, self.frame_size):
            self.frames.put_nowait(data[start : start + self.frame_size])
        self.tail = data[end:]

    def finish(self):
        if not self.total:
            raise ValueError("Empty PCM stream")
        if self.tail:
            self.frames.put_nowait(self.tail)
            self.tail = b""
        self.frames.put_nowait(b"")

    def read(self):
        if self.exhausted:
            return b""
        try:
            data = self.frames.get_nowait()
        except queue.Empty:
            # 합성이 늦으면 무음으로 연결을 유지한다. 빈 바이트는 재생 종료 신호다.
            self.underruns += 1
            return bytes(_FRAME)
        if not data:
            self.exhausted = True
            return b""
        mono, self.rate_state = audioop.ratecv(data, 2, 1, PCM_RATE, 48_000, self.rate_state)
        if self.first_read is None:
            self.first_read = time.monotonic()
            # 첫 샘플 앞에는 보간할 이전 값이 없어 한 샘플이 부족하다.
            mono = mono[:2] + mono
        return audioop.tostereo(mono, 2, 1.0, 1.0).ljust(_FRAME, b"\0")


class _VoiceState(VoiceConnectionState):
    def send_packet(self, packet: bytes) -> None:
        # discord.py 2.7.1은 Opus 인코딩과 DAVE 암호화를 마친 뒤 이 메서드에서
        # UDP 소켓에 쓴다. 먼저 읽은 프레임도 송신 직전에 현재 권한을 확인한다.
        handle = self.voice_client.handle
        if handle is None:
            return
        with handle._send_lock:
            if not handle._sending:
                return
            try:
                permitted = (
                    self.voice_client._can_speak()
                    and handle.can_play is not None
                    and handle.can_play() is True
                )
            except (Exception, asyncio.CancelledError):
                permitted = False
            if not permitted:
                # 권한이 돌아와도 같은 플레이어에서 다시 보내지 않는다.
                handle._sending = False
                raise RuntimeError("VoiceChat playback is no longer permitted")
            try:
                super().send_packet(packet)
            except OSError:
                # discord.py는 OSError를 삼킨다. 송신 실패를 재생 종료 콜백까지 전파한다.
                handle._sending = False
                raise RuntimeError("Voice packet transmission failed") from None

    async def _voice_connect(self, **kwargs):
        if self._gateway_closed is not None:
            raise asyncio.CancelledError
        if self.guild.voice_client is not self.voice_client:
            raise RuntimeError("Guild voice connection changed during handshake")
        await super()._voice_connect(**kwargs)

    def __init__(self, client, *, hook=None):
        super().__init__(client, hook=hook)
        self._leave_lock = asyncio.Lock()
        self._leave_error = None
        self._gateway_updates = set()
        self._gateway_closed = None
        self._stopped_connecting = None

    async def _gateway_update(self, handler, data):
        if self._gateway_closed is not None or self.guild.voice_client is not self.voice_client:
            return
        task = asyncio.current_task()
        self._gateway_updates.add(task)
        try:
            await handler(data)
        finally:
            self._gateway_updates.discard(task)

    async def voice_server_update(self, data):
        await self._gateway_update(super().voice_server_update, data)

    async def voice_state_update(self, data):
        if data["channel_id"] is not None:
            await self._gateway_update(super().voice_state_update, data)
        elif self._gateway_closed is not None:
            # 퇴장 확인은 진행 중인 종료 작업을 깨운다. 중복 이벤트도 재입장시키지 않는다.
            self._disconnected.set()
        else:
            await super().voice_state_update(data)

    def _stop_gateway_updates(self):
        if self._gateway_closed is None:
            # 메인 게이트웨이는 서버 변경과 이동 처리를 각각 별도 작업으로 예약한다.
            for task in self._gateway_updates:
                task.cancel()
            self._gateway_closed = asyncio.gather(*self._gateway_updates, return_exceptions=True)
        return self._gateway_closed

    def stop_connecting(self):
        if self._stopped_connecting is None:
            tasks = [self._stop_gateway_updates()]
            # 외부 종료 요청에서만 커넥터와 폴러를 회수한다. 이미 SDK가 퇴장
            # 확인을 기다리면 그 결과를 보존하고, 재연결 중이면 즉시 중단한다.
            for task in (self._connector, self._runner):
                if task is not None:
                    if not self._leave_lock.locked():
                        task.cancel()
                    tasks.append(task)
            self._stopped_connecting = asyncio.gather(*tasks, return_exceptions=True)
        return self._stopped_connecting

    async def disconnect(self, *, force=True, cleanup=True, wait=False):
        async with self._leave_lock:
            if not force and not self.is_connected():
                return
            self._leave_error = None
            try:
                if cleanup:
                    await self._stop_gateway_updates()
                if cleanup and self._runner is not None and not self._inside_runner():
                    # 4015를 받은 폴러는 reconnect=False여도 입장을 다시 요청한다.
                    # 퇴장 요청 전에 진행 중인 재입장까지 종료한다.
                    self._runner.cancel()
                    await asyncio.gather(self._runner, return_exceptions=True)
            finally:
                # 폴러 대기가 취소돼도 길드에 퇴장을 요청하고 소켓을 닫는다.
                await super().disconnect(force=force, cleanup=cleanup, wait=False)
            # 내부 폴러나 핸드셰이크가 종료를 요청하면 기존 작업의 결과를 보존한다.
            # cleanup은 확인 실패 시 소유권을 유지하므로 핸들이 퇴장을 재시도할 수 있다.
            if self._leave_error is not None and (
                wait or isinstance(self._leave_error, asyncio.CancelledError)
            ):
                raise self._leave_error

    async def _voice_disconnect(self):
        self._expecting_disconnect = True
        if self.guild.voice_client is not self.voice_client:
            return
        self.state = ConnectionFlowState.disconnected
        # 퇴장 전부터 확인 이벤트를 받아 빠른 응답도 놓치지 않는다.
        self._disconnected.clear()
        try:
            await self.guild.change_voice_state(channel=None)
            # 확인 응답은 별도 길드 게이트웨이에서 온다. 음성 폴러도 이를 기다릴 수 있다.
            if self.guild.me is not None and self.guild.me.voice is not None:
                await asyncio.wait_for(self._disconnected.wait(), self.timeout)
        except (Exception, asyncio.CancelledError) as exc:
            # 여기서 예외가 전파되면 discord.py가 웹소켓 닫기를 건너뛴다.
            self._leave_error = exc


class _VoiceClient(discord.VoiceClient):
    supported_modes = (_MODE,)

    def __init__(self, client, channel):
        self._join_channel = channel
        self.speakers: dict[int, int] = {}
        self.handle: VoiceHandle | None = None
        self.gateway = None
        self.failed_join = False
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
            user_id = int(data["user_id"])
            self._map_speaker(user_id, None)
            if self.handle and self.handle.on_leave is not None:
                self.handle.on_leave(user_id)
        elif op == getattr(ws, "CLIENTS_CONNECT", 11):
            # 같은 음성 연결에서 재접속을 확인한 뒤 서버 권한·동의를 새로 확인한다.
            ids = data.get("user_ids") if isinstance(data, dict) else None
            if self.handle and self.handle.on_reconnect and isinstance(ids, list):
                for value in ids:
                    if (
                        isinstance(value, str)
                        and len(value) <= 20
                        and value.isascii()
                        and value.isdecimal()
                    ):
                        self.handle.on_reconnect(int(value))
        elif op == ws.SPEAKING:
            user_id, ssrc = int(data["user_id"]), data["ssrc"]
            previous = self.speakers.get(ssrc)
            if previous == user_id:
                return
            if previous is not None:
                self._map_speaker(previous, None)
            self._map_speaker(user_id, ssrc)

    def _map_speaker(self, user_id, ssrc):
        for old, mapped in tuple(self.speakers.items()):
            if mapped == user_id:
                del self.speakers[old]
        if ssrc is not None and len(self.speakers) < 256:
            self.speakers[ssrc] = user_id
        # 새 매핑을 게시한 뒤 큐를 교체해야 소켓 콜백이 매핑 변경을 가로질러도
        # 변경 전에 도착한 패킷을 새 화자의 음성으로 처리하지 않는다.
        if self.handle:
            self.handle.forget(user_id)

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
        # discord.py 2.7.1은 DAVE가 준비되지 않으면 Opus에 전송 암호화만 적용한다.
        # 재생 도중에도 매 프레임에서 DAVE 사용 가능 여부를 확인한다.
        state = self._connection
        session = state.dave_session
        if not state.dave_protocol_version or not session or not session.ready:
            raise RuntimeError("DAVE session is not ready for playback")
        encrypted = session.encrypt_opus(opus)
        header = struct.pack(">BBHII", 0x80, 120, self.sequence, self.timestamp, self.ssrc)
        return self._encrypt_aead_xchacha20_poly1305_rtpsize(header, encrypted)

    async def disconnect(self, *, force=False):
        try:
            if force or self.is_connected():
                await asyncio.shield(self._connection.stop_connecting())
        finally:
            if self.guild.voice_client is self:
                await super().disconnect(force=force)
            else:
                await self._connection.disconnect(force=True, wait=False)

    def cleanup(self):
        if self.guild.voice_client is self and self._connection._leave_error is None:
            # VoiceProtocol.cleanup은 현재 채널에서 캐시 키를 구한다.
            # 외부 이동으로 채널이 None이 될 수 있어 입장 당시의 키를 쓴다.
            key, _ = self._join_channel._get_voice_client_key()
            self._state._remove_voice_client(key)
        if self.handle:
            self.handle._start_close()


class VoiceHandle:
    def __init__(
        self,
        channel,
        client,
        on_utterance,
        *,
        consent_for=None,
        on_leave=None,
        can_play: Callable[[], bool] | None = None,
    ):
        self.channel = channel
        self.client = client
        self.consent_for = consent_for
        self.on_leave = on_leave
        self.on_reconnect = None
        self.can_play = can_play
        self._send_lock = threading.Lock()
        self._sending = False
        self._play_generation = object()
        self.receiver = _Receiver(self, on_utterance)
        self.packets = queue.Queue(maxsize=128)
        self.closing = None
        self.playback = None
        self._listen_after = float("-inf")
        self.loop = asyncio.get_running_loop()
        client.handle = self
        self.pump = asyncio.create_task(self._receive(), name="VoiceChat packet receiver")

    def track_utterances(self, capture, names):
        """첫 유음에 받은 표지를 분절 완료 때 그대로 전달한다."""
        self.receiver.names = names
        self.receiver.capture = capture
        # 소켓 큐가 허용하는 최대 지연에 지터 버퍼와 수신 루프 간격을 더한다.
        return _SILENCE + _JITTER + 0.02

    def _from_socket(self, data):
        # 동의나 SSRC 변경과 겹치면 교체 전 큐에만 쓰여 폐기된다.
        packets = self.packets
        received = time.monotonic()
        if 12 <= len(data) <= 2048 and data[0] >> 6 == 2 and data[1] & 0x7F == 120:
            sequence, _, ssrc = struct.unpack_from(">HII", data, 2)
            try:
                source = self.receiver.source_for(ssrc)
            except Exception:
                # 게이트웨이 캐시 갱신 중 조회에 실패하면 오디오와 예외를 남기지 않는다.
                return
            if source is not None:
                try:
                    packets.put_nowait((received, source, sequence, data))
                except queue.Full:
                    pass

    def forget(self, user_id):
        """해당 화자의 암호화된 패킷, 디코더, 부분 발화와 대기 발화를 버린다."""
        previous = self.packets
        keep = queue.Queue(maxsize=previous.maxsize)
        for _ in range(previous.qsize()):
            packet = previous.get_nowait()
            if packet[1].user_id != user_id:
                keep.put_nowait(packet)
        self.packets = keep
        self.receiver.forget(user_id)

    def stop_playback(self):
        """진행 중인 송신이 끝나면 추가 송신을 막고 재생 스레드를 중단한다."""
        self._play_generation = object()
        with self._send_lock:
            sending, self._sending = self._sending, False
        if sending:
            self.client.stop()

    def _owned(self):
        return (
            self.channel.guild.voice_client is self.client and self.client.channel == self.channel
        )

    def _can_listen(self):
        member = self.channel.guild.me
        voice = member.voice if member else None
        return (
            self.closing is None
            and self.playback is None
            and self._owned()
            and self.client.is_connected()
            and voice is not None
            and voice.channel == self.channel
            and not (voice.deaf or voice.self_deaf)
            and self.client._connection.can_encrypt
        )

    async def _receive(self):
        try:
            while self._owned() and self.client.is_connected():
                now = time.monotonic()
                state = self.client._connection
                member = self.channel.guild.me
                if member is None or (
                    member.voice is not None and member.voice.channel != self.channel
                ):
                    break
                listening = self._can_listen()
                if not listening:
                    self.receiver.reset()
                for _ in range(128):
                    try:
                        packet = self.packets.get_nowait()
                    except queue.Empty:
                        break
                    if listening:
                        self._process_packet(*packet, now, state)
                    del packet
                self.receiver.tick(now)
                await asyncio.sleep(0.02)
        except Exception:
            log.error("Discord voice receiver stopped")
        finally:
            self._start_close()

    def _process_packet(self, received, source, sequence, data, now, state):
        # 재생 중 소켓 스레드가 받고 종료 후 이벤트 루프에 전달한 패킷도 버린다.
        if (
            received <= self._listen_after
            or now - received >= _SILENCE
            or not source.matches(self.receiver.source_for(source.ssrc))
        ):
            return
        try:
            frame = _authenticate_packet(data, bytes(state.secret_key))
        except Exception:
            # 인증에 실패했거나 통화 중 키가 바뀐 패킷을 버린다.
            return
        self.receiver.feed(source, sequence, frame, received)

    async def play_wav(self, wav_bytes: bytes) -> None:
        """PCM16 WAV 재생이 끝날 때까지 기다린다. 호출을 취소하면 재생도 중단한다."""
        await self._play(lambda: _WavSource(wav_bytes))

    async def play_pcm(
        self,
        blocks: AsyncIterator[bytes],
        can_play: Callable[[], Awaitable[bool]],
        requested_at: float,
    ) -> None:
        """60 ms 또는 짧은 발화 전체가 준비되면 수신과 재생을 병행한다."""
        generation = self._play_generation
        source = _PCMSource()
        async for block in blocks:
            source.feed(block)
            if source.total >= 3 * source.frame_size:
                break

        if not await can_play():
            raise RuntimeError("PCM playback is no longer permitted")

        async def fill():
            async for block in blocks:
                source.feed(block)
            source.finish()
            return time.monotonic()

        async def play():
            if self._play_generation is not generation:
                raise asyncio.CancelledError
            if receiver.done():
                receiver.result()
            await self._play(lambda: source)

        # HTTP 오류나 Discord 재생 중단 중 어느 쪽이 먼저 발생해도 다른 작업을 회수한다.
        receiver = asyncio.create_task(fill())
        tasks = [receiver, asyncio.create_task(play())]
        try:
            received, _ = await asyncio.gather(*tasks)
            log.info(
                "Voice PCM playback complete first_ms=%.0f received_ms=%.0f audio_ms=%.0f "
                "underruns=%d",
                (source.first_read - requested_at) * 1000,
                (received - requested_at) * 1000,
                source.total * 1000 / (2 * PCM_RATE),
                source.underruns,
            )
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _play(self, make_source: Callable[[], _WavSource | _PCMSource]):
        if self.playback is not None:
            raise RuntimeError("VoiceChat is already playing")
        if self.closing or not self._owned() or not self.client.is_connected():
            raise RuntimeError("VoiceChat is disconnected")
        if not self.client._can_speak():
            raise RuntimeError("VoiceChat cannot speak in this channel")
        if not self.client._connection.can_encrypt:
            raise RuntimeError("DAVE session is not ready for playback")
        future = self.loop.create_future()
        source = make_source()

        def finished(error):
            # stop()은 종료를 요청할 뿐이다. 스레드의 마지막 송신 뒤에 재생 슬롯을 비운다.
            if self.playback is future:
                self._sending = False
                self._listen_after = time.monotonic()
                self.playback = None
            if not future.done():
                if error is None:
                    future.set_result(None)
                else:
                    future.set_exception(error)

        self._sending = True
        try:
            self.client.play(
                source, after=lambda exc: self.loop.call_soon_threadsafe(finished, exc)
            )
        except BaseException:
            self._sending = False
            source.cleanup()
            raise
        self.playback = future
        # 짧은 재생이 수신 루프의 두 점검 사이에 끝나도 이전 발화와 뒷말을 섞지 않는다.
        self.receiver.reset()
        try:
            await future
            # discord.py는 중도 정지에도 after(None)을 호출할 수 있다.
            if not source.exhausted:
                raise RuntimeError("VoiceChat playback ended prematurely")
        except asyncio.CancelledError:
            if self.playback is future:
                self.stop_playback()
            raise

    def _start_close(self):
        if self.closing is None:
            self.stop_playback()
            self.client._connection.stop_connecting()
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
        # 수신과 재생은 이미 종료됐다. 이 클라이언트가 길드 연결을 소유하고
        # 있을 때만 Discord 퇴장 요청을 다시 보낸다.
        if self.channel.guild.voice_client is self.client:
            await self.client.disconnect(force=True)

    async def close(self) -> None:
        """수신·재생을 중단하고 이 핸들이 소유한 길드 연결을 해제한다."""
        await asyncio.shield(self._start_close())

    async def _close(self):
        self.pump.cancel()
        self.packets = queue.Queue(maxsize=self.packets.maxsize)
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
    channel: discord.VoiceChannel,
    on_utterance: UtteranceCallback,
    *,
    consent_for: Callable[[int], object | None] | None = None,
    on_leave: Callable[[int], None] | None = None,
    can_play: Callable[[], bool] | None = None,
) -> VoiceHandle:
    """비어 있는 길드 음성 연결을 획득해 동의한 화자의 16 kHz 모노 s16le를 전달한다."""
    if not isinstance(channel, discord.VoiceChannel):
        raise ValueError("VoiceChat requires a regular guild voice channel")
    guild = channel.guild
    if guild.me is None:
        raise RuntimeError("The bot member is unavailable")
    try:
        lavalink.get_player(guild.id)
    except (lavalink.NodeNotFound, lavalink.PlayerNotFound):
        pass
    else:
        raise RuntimeError("Guild voice connection is in use by Lavalink")
    previous = guild.voice_client
    if isinstance(previous, _VoiceClient) and previous.failed_join:
        # 입장과 뒤이은 퇴장이 모두 실패하면 호출자에게 핸들이 없다.
        # 다음 입장 시 반환하지 못했던 연결의 퇴장을 먼저 재시도한다.
        await previous.disconnect(force=True)
    if guild.voice_client is not None or guild.me.voice is not None:
        raise RuntimeError("Guild voice connection is in use")
    permissions = channel.permissions_for(guild.me)
    if not (permissions.view_channel and permissions.connect and permissions.speak):
        raise RuntimeError("VoiceChat requires View Channel, Connect and Speak")
    try:
        if version("davey") != "0.1.7" or discord.__version__ != "2.7.1":
            raise RuntimeError("Install the matching Red-DiscordBot[voicechat] extra")
        discord.opus.Decoder.get_opus_version()
    except (PackageNotFoundError, discord.opus.OpusNotLoaded) as exc:
        raise RuntimeError("Install Red-DiscordBot[voicechat] and libopus") from exc

    # 입장에 실패한 뒤에도 메인 게이트웨이의 VOICE_SERVER_UPDATE가 도착할 수
    # 있어 이 로그 필터를 프로세스 수명 동안 유지한다.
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
        handle = VoiceHandle(
            channel,
            client,
            on_utterance,
            consent_for=consent_for,
            on_leave=on_leave,
            can_play=can_play,
        )
        client._connection.add_socket_listener(handle._from_socket)
        return handle
    except BaseException:
        if client:
            try:
                if client.handle:
                    await client.handle.close()
                else:
                    await asyncio.shield(client.disconnect(force=True))
            except asyncio.CancelledError:
                client.failed_join = True
                raise
            except Exception:
                client.failed_join = True
        raise
