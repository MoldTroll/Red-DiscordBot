"""세션 수와 메모리 사용량을 제한하는 음성 세션 관리 모듈. 소켓의 동의 조회를 제외한 상태 변경은 asyncio 루프에서 수행한다."""

import asyncio
import hashlib
import logging
import os
import secrets
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone

from .names import MAX_NAMES, match_name, valid_name
from .services import (
    MAX_CHARACTER_CHARS,
    MAX_PCM_BYTES,
    MAX_TRANSCRIPT_CHARS,
    MAX_WAV_SECONDS,
    TranscriptTooLong,
    Turn,
)

log = logging.getLogger("red.cogs.voicechat")

MAX_SESSIONS = 2
QUEUE_SIZE = 4
HISTORY_SECONDS = 120
MAX_TURNS = 20
CALL_COOLDOWN = 30
STT_INTERVAL = 0.5
STT_BACKOFF = 5
CONNECT_TIMEOUT = 30
PLAY_TIMEOUT = MAX_WAV_SECONDS + 15
PLAY_CHECK_INTERVAL = 1


class SessionError(Exception):
    """세션 작업에 실패했거나 요청한 세션을 사용할 수 없을 때 발생하는 예외."""


@dataclass(frozen=True, eq=False, repr=False)
class Consent:
    """한 세션의 한 참여 구간을 객체 동일성으로 구분한다."""

    user_id: int
    record_transcript: bool


@dataclass(repr=False)
class _Utterance:
    received: float
    timestamp: str
    speaker: str
    pcm: bytes
    names: tuple[str, ...]
    consent: Consent

    def forget_audio(self):
        self.pcm = b""


class _Session:
    def __init__(
        self,
        channel,
        names,
        character,
        services,
        is_allowed,
        can_process,
        previous_voice_state,
        *,
        session_id,
        audience,
        notice,
        present,
        can_participate,
    ):
        self.channel = channel
        self.current_names = names if callable(names) else lambda: tuple(names)
        initial = self.current_names()
        if not 1 <= len(initial) <= MAX_NAMES or not all(map(valid_name, initial)):
            raise SessionError("음성 호출 이름을 확인하세요.")
        self.session_id = session_id
        self.audience = audience
        self.notice = notice
        self.present = present
        self.can_participate = can_participate
        self.consents = {}
        self.versions = {}
        self.serial = 0
        self.processing = None
        self.active = frozenset()
        self.recording = None
        self.character = character
        self.services = services
        self.is_allowed = is_allowed
        self.can_process = can_process
        self.loop = asyncio.get_running_loop()
        self.queue = asyncio.Queue(maxsize=QUEUE_SIZE)
        self.history = deque(maxlen=MAX_TURNS)
        self.speaker_key = os.urandom(16)
        self.expiry = None
        self.ready = asyncio.Event()
        self.handle = None
        self.previous_voice_state = previous_voice_state
        self.runner = None
        self.cleanup = None
        self.stopping = False
        self.playing = False
        self.next_call = self.next_stt = self.stt_backoff_until = 0.0

    def live(self):
        return (
            not self.stopping
            and self.is_allowed(self.channel.guild.id)
            and self.handle is not None
            and getattr(self.handle, "closing", None) is None
            and getattr(self.handle.channel, "id", None) == self.channel.id
        )

    def stamp(self, user_id):
        if self.present is None or not self.live():
            return None
        return self.present(self.channel, user_id, self.audience)

    def version(self, user_id):
        if user_id not in self.versions:
            self.serial += 1
            self.versions[user_id] = (self.serial, self.stamp(user_id))
        return self.versions[user_id][0]

    def consent_for(self, user_id):
        # 소켓 스레드에서도 호출한다. 상태 변경은 이벤트 루프에서만 한다.
        if type(user_id) is not int or not self.live():
            return None
        token = self.consents.get(user_id)
        version = self.versions.get(user_id)
        if token is None or not version or not version[1] or self.stamp(user_id) != version[1]:
            return None
        return token

    def can_play(self):
        # Discord 재생 스레드가 프레임을 보낼 때마다 같은 문맥과 세대인지 확인한다.
        tokens = self.active
        return (
            self.playing
            and bool(tokens)
            and all(self.consent_for(t.user_id) is t for t in tokens)
            and self.active is tokens
        )

    async def eligible(self, user_id):
        if type(user_id) is not int or not 0 < user_id < 2**64 or not self.live():
            return False
        version = self.versions.get(user_id)
        try:
            stamp = self.stamp(user_id)
            allowed = (
                stamp
                and (version is None or version[1] == stamp)
                and self.can_participate is not None
                and await self.can_participate(self.channel, user_id, self.audience)
                and self.stamp(user_id) == stamp
            )
        except Exception:
            allowed = False
        if self.versions.get(user_id) is not version:
            return False
        if not allowed and version is not None:
            self.invalidate(user_id)
        return bool(allowed)

    async def change_consent(self, user_id, version, action):
        if type(user_id) is not int or type(version) is not int:
            return False
        current = self.versions.get(user_id)
        if not self.live() or current is None or current[0] != version:
            return False
        if action == "leave":
            self.invalidate(user_id)
            return True
        if action not in {"join", "record", "no_record"} or not await self.eligible(user_id):
            return False
        if self.versions.get(user_id) is not current:
            return False
        old = self.consents.get(user_id)
        if (action == "join") != (old is None):
            return False
        self.invalidate(user_id)
        self.version(user_id)
        self.consents[user_id] = Consent(user_id, action == "record")
        # 토큰 게시 이전에 시작한 소켓 조회가 게시 뒤에 끝나도 이전 큐에만 쓰게 한다.
        self.handle.forget(user_id)
        return True

    def invalidate(self, user_id):
        self.versions.pop(user_id, None)
        token = self.consents.pop(user_id, None)
        if self.handle is not None:
            self.handle.forget(user_id)
        if token is None:
            return
        for _ in range(self.queue.qsize()):
            recording, expiry = self.queue.get_nowait()
            if recording.consent is token:
                expiry.cancel()
                recording.forget_audio()
            else:
                self.queue.put_nowait((recording, expiry))
            self.queue.task_done()
        self.history = deque(
            (entry for entry in self.history if entry[2] is not token), maxlen=MAX_TURNS
        )
        self.expire_history()
        if token in self.active:
            self.recording.forget_audio()
            self.handle.stop_playback()
            if self.processing is not asyncio.current_task() and not self.processing.cancelling():
                self.processing.cancel()

    async def permitted(self, tokens=None):
        if not self.live():
            return False
        if self.can_process is not None and not await self.can_process(self.channel):
            self.discard()
            return False
        tokens = self.active if tokens is None else tokens
        for token in tokens:
            if self.consents.get(token.user_id) is not token or not await self.eligible(
                token.user_id
            ):
                return False
        # 다른 참여자의 권한을 기다리던 사이에 철회·재동의했을 수 있다.
        return self.live() and all(self.consent_for(t.user_id) is t for t in tokens)

    async def receive(self, user_id, pcm, token):
        if (
            token is None
            or self.consent_for(user_id) is not token
            or self.playing
            or self.queue.full()
            or self.loop.time() < self.stt_backoff_until
            or not isinstance(pcm, bytes)
            or not 0 < len(pcm) <= MAX_PCM_BYTES
            or len(pcm) % 2
        ):
            return
        speaker = hashlib.blake2s(
            user_id.to_bytes(8, "big"), key=self.speaker_key, digest_size=5
        ).hexdigest()
        recording = _Utterance(
            self.loop.time(),
            datetime.now(timezone.utc).isoformat(),
            speaker,
            pcm,
            names=tuple(self.current_names()),
            consent=token,
        )
        expiry = self.loop.call_at(recording.received + HISTORY_SECONDS, recording.forget_audio)
        self.queue.put_nowait((recording, expiry))

    async def run(self, connect_voice):
        if self.stopping or not self.is_allowed(self.channel.guild.id):
            return
        async with asyncio.timeout(CONNECT_TIMEOUT):
            self.handle = await connect_voice(
                self.channel,
                self.receive,
                consent_for=self.consent_for,
                on_leave=self.invalidate,
                can_play=self.can_play,
            )
        self.ready.set()
        async with asyncio.TaskGroup() as tasks:
            monitor = tasks.create_task(self.watch_permissions())
            try:
                await self.consume()
            finally:
                monitor.cancel()

    async def watch_permissions(self):
        while self.live():
            await asyncio.sleep(1)
            # 대화가 없어도 퇴장이나 정책 변경 전 메뉴와 동의를 만료시킨다.
            for user_id in tuple(self.versions):
                await self.eligible(user_id)
        if not self.stopping:
            self.runner.cancel()

    async def consume(self):
        while self.live():
            recording, expiry = await self.queue.get()
            self.recording = recording
            self.active = frozenset((recording.consent,))
            self.processing = asyncio.create_task(self.process(recording))
            try:
                await self.processing
            except asyncio.CancelledError:
                if self.stopping or asyncio.current_task().cancelling():
                    raise
            except Exception as exc:
                # 서비스 오류에 요청 내용이 포함될 수 있으므로 로그에는 예외 유형만 기록한다.
                log.warning("Voice utterance processing failed (%s)", type(exc).__name__)
            finally:
                expiry.cancel()
                recording.forget_audio()
                self.queue.task_done()
                self.active = frozenset()
                self.recording = self.processing = None

    async def process(self, recording):
        if await self.transcribe(recording):
            try:
                await self.answer()
            finally:
                # 응답 처리 중에 들어온 호출은 재호출 대기 시간이 지나도 건너뛴다.
                self.next_call = max(self.next_call, self.loop.time())

    def expire_history(self):
        if self.expiry:
            self.expiry.cancel()
            self.expiry = None
        now = self.loop.time()
        while self.history and self.history[0][0] + HISTORY_SECONDS <= now:
            self.history.popleft()
        if self.history:
            self.expiry = self.loop.call_at(
                self.history[0][0] + HISTORY_SECONDS, self.expire_history
            )

    async def transcribe(self, recording):
        now = self.loop.time()
        if now < self.stt_backoff_until:
            return
        await asyncio.sleep(max(0.0, self.next_stt - now))
        if (
            not await self.permitted()
            or not recording.pcm
            or recording.received + HISTORY_SECONDS <= self.loop.time()
        ):
            return
        self.next_stt = self.loop.time() + STT_INTERVAL

        async def check_consent():
            if (
                not await self.permitted((recording.consent,))
                or recording.received + HISTORY_SECONDS <= self.loop.time()
            ):
                raise SessionError("음성 참여 동의 또는 발화가 만료되었습니다.")

        try:
            text = (
                await self.services.stt.transcribe(
                    recording.pcm,
                    record_transcript=recording.consent.record_transcript,
                    check_consent=check_consent,
                )
            ).strip()
        except TranscriptTooLong:
            # 일부만 잘라 쓰면 호출문으로 오인할 수 있다. 다음 발화의 수신은 유지한다.
            log.info("Voice STT transcript discarded (over %d characters)", MAX_TRANSCRIPT_CHARS)
            return
        except Exception:
            self.stt_backoff_until = self.loop.time() + STT_BACKOFF
            raise
        finally:
            recording.forget_audio()
        if not await self.permitted() or not 0 < len(text) <= MAX_TRANSCRIPT_CHARS:
            return
        turn = Turn(speaker=recording.speaker, timestamp=recording.timestamp, text=text)
        self.history.append((recording.received, turn, recording.consent))
        self.expire_history()
        if (
            not self.history
            or recording.received <= self.next_call
            or not match_name(text, recording.names).explicit_call
        ):
            return
        # 대기열의 호출은 발화 수신 시각을 기준으로 판정한다. 응답 처리가 길어져도
        # 동시에 들어온 발화 때문에 요청을 두 번 보내지 않도록 한다.
        self.next_call = self.loop.time() + CALL_COOLDOWN
        return True

    async def answer(self):
        if not await self.permitted():
            return
        self.expire_history()
        if not self.history:
            return
        tokens = self.active = frozenset(token for _, _, token in self.history)
        expires = self.history[0][0] + HISTORY_SECONDS

        async def can_send():
            # 예산 잠금을 기다리는 동안 권한이 바뀌거나 전달할 기록이 만료될 수 있다.
            return await self.permitted(tokens) and self.loop.time() < expires

        if not await can_send():
            return
        reply = await self.services.engine.respond(
            self.character, [item for _, item, _ in self.history], can_send=can_send
        )
        if not await self.permitted():
            return
        if hasattr(self.handle, "play_pcm") and hasattr(self.services.tts, "synthesize_stream"):
            await self.stream_reply(reply)
        else:
            await self.play_reply(
                await self.services.tts.synthesize(reply, can_send=self.playback_guard())
            )

    def playback_guard(self):
        tokens = self.active

        async def can_send():
            return await self.permitted(tokens) and self.active is tokens

        return can_send

    async def stream_reply(self, reply):
        async def receive_and_play():
            started = time.monotonic()
            async with self.services.tts.synthesize_stream(
                reply, can_send=self.playback_guard()
            ) as audio:
                await self.play_reply(audio, started)

        task = asyncio.create_task(receive_and_play())
        try:
            # 첫 블록 대기 중이나 재생 중에 권한을 잃으면 HTTP 수신과 재생을 함께 중단한다.
            while not task.done():
                done, _ = await asyncio.wait((task,), timeout=PLAY_CHECK_INTERVAL)
                if not done and not await self.permitted():
                    return
            await task
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def play_reply(self, audio, started=None):
        if not await self.permitted():
            return
        self.playing = True
        try:
            async with asyncio.timeout(PLAY_TIMEOUT):
                if started is None or isinstance(audio, bytes):
                    await self.handle.play_wav(audio)
                else:
                    await self.handle.play_pcm(audio, self.permitted, started)
        finally:
            self.playing = False

    def discard(self):
        self.stopping = True
        self.consents.clear()
        self.versions.clear()
        if self.notice is not None:
            self.notice.stop()
        if self.recording is not None:
            self.recording.forget_audio()
            self.handle.stop_playback()
        self.ready.set()
        if self.expiry:
            self.expiry.cancel()
            self.expiry = None
        self.history.clear()
        while not self.queue.empty():
            recording, expiry = self.queue.get_nowait()
            expiry.cancel()
            recording.forget_audio()
            self.queue.task_done()


class SessionManager:
    """서버당 세션을 하나만 허용한다. 뒤늦게 연결된 경우에도 연결을 닫을 때까지 자리를 유지한다."""

    def __init__(
        self, is_allowed, connect_voice, *, can_process=None, present=None, can_participate=None
    ):
        self.present = present
        self.can_participate = can_participate
        self.is_allowed = is_allowed
        self.connect_voice = connect_voice
        self.can_process = can_process
        self.sessions = {}
        self.closed = False

    def active_channel(self, guild_id):
        session = self.sessions.get(guild_id)
        return session.channel if session is not None else None

    def should_stop_for_voice_state(self, guild_id, after):
        session = self.sessions.get(guild_id)
        if session is None or after.channel == session.channel:
            return False
        # discord.py는 퇴장 시 기존 VoiceState를 캐시에서 꺼내 after로 전달한다.
        # 새 클라이언트가 핸들을 받은 뒤 도착해도 이전 연결의 퇴장 확인만 건너뛴다.
        if after.channel is None and after is session.previous_voice_state:
            session.previous_voice_state = None
            return False
        return True

    async def start(
        self,
        channel,
        names,
        character,
        services,
        *,
        previous_voice_state=None,
        session_id=None,
        audience="owner",
        notice=None,
    ):
        guild_id = channel.guild.id
        if self.closed or not self.is_allowed(guild_id):
            raise SessionError("Voice sessions are disabled for this server.")
        if guild_id in self.sessions or len(self.sessions) >= MAX_SESSIONS:
            raise SessionError("A voice session is already active or the instance is full.")
        if not character.strip() or len(character) > MAX_CHARACTER_CHARS:
            raise SessionError("Character instructions are empty or too long.")
        session = _Session(
            channel,
            names,
            character,
            services,
            self.is_allowed,
            self.can_process,
            previous_voice_state,
            session_id=session_id or secrets.token_hex(16),
            audience=audience,
            notice=notice,
            present=self.present,
            can_participate=self.can_participate,
        )
        self.sessions[guild_id] = session
        session.runner = asyncio.create_task(session.run(self.connect_voice))

        def on_exit(_):
            # 중지 요청에서 퇴장에 실패했으면 늦은 콜백이 재시도하지 않도록 한다.
            if session.cleanup is None:
                self._begin_stop(guild_id, session)

        session.runner.add_done_callback(on_exit)
        try:
            await session.ready.wait()
        except asyncio.CancelledError:
            self._begin_stop(guild_id, session)
            raise
        if not session.live():
            await asyncio.shield(self._begin_stop(guild_id, session))
            raise SessionError("Voice connection failed or the session was stopped.")

    def _begin_stop(self, guild_id, session):
        if session.cleanup is None or (
            session.cleanup.done() and self.sessions.get(guild_id) is session
        ):
            session.discard()
            if not session.runner.done():
                session.runner.cancel()
            session.cleanup = asyncio.create_task(self._finish_stop(guild_id, session))
        return session.cleanup

    async def _finish_stop(self, guild_id, session):
        (result,) = await asyncio.gather(session.runner, return_exceptions=True)
        if isinstance(result, Exception):
            log.warning("Voice session failed (%s)", type(result).__name__)
        if session.handle is not None:
            try:
                async with asyncio.timeout(CONNECT_TIMEOUT):
                    await session.handle.close()
            except Exception as exc:
                # 중지 명령으로 연결 종료를 재시도할 수 있도록 비활성 세션과 연결 핸들을 유지한다.
                log.warning("Voice disconnect failed (%s)", type(exc).__name__)
                return False
        if self.sessions.get(guild_id) is session:
            del self.sessions[guild_id]
        return True

    async def stop(self, guild_id):
        session = self.sessions.get(guild_id)
        if session is None:
            return False
        if not await asyncio.shield(self._begin_stop(guild_id, session)):
            raise SessionError("Voice disconnect failed. Retry stopping the session.")
        return True

    async def close(self):
        self.closed = True
        tasks = [
            self._begin_stop(guild_id, session) for guild_id, session in self.sessions.items()
        ]
        if tasks and not all(await asyncio.shield(asyncio.gather(*tasks))):
            raise SessionError("One or more voice sessions failed to disconnect.")
