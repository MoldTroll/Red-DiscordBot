"""세션 수와 메모리 사용량을 제한하는 음성 세션 관리 모듈. 소켓의 동의 조회를 제외한 상태 변경은 asyncio 루프에서 수행한다."""

import asyncio
import hashlib
import logging
import os
import secrets
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from weakref import WeakValueDictionary

from .names import MAX_NAMES, match_name, normalize, valid_name
from .settings import DialogueTiming
from .services import (
    PlayedTurn,
    ServiceError,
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
ECHO_SECONDS = 2
TTS_CHECK_SECONDS = 5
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


@dataclass(frozen=True, repr=False)
class _Handled:
    completed: float
    order: int
    fingerprint: bytes
    next_call: float
    blocks_pending: bool


@dataclass(repr=False)
class _Utterance:
    received: float
    timestamp: str
    speaker: str
    pcm: bytes
    names: tuple[str, ...]
    consent: Consent
    followup: frozenset[Consent]
    cooldown: bool
    order: int
    ended: float | None = None
    delivered: float = 0.0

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
        timing,
        phonetic_names,
        session_id,
        audience,
        notice,
        present,
        can_participate,
        empty_disconnect_delay,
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
        self.empty_disconnect_delay = empty_disconnect_delay
        self.empty_since = None
        self.empty_elapsed = None
        self._empty_config_failed = False
        self.consents = {}
        self.paused = set()
        self.invitations = {}
        self.reconnecting = set()
        self.accounts = None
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
        self.timing = timing
        self.phonetic_names = frozenset(phonetic_names)
        self.arrived = asyncio.Event()
        self.receipts = 0
        self.incoming = WeakValueDictionary()
        self.frame_lag = 0.0
        self.clock_offset = self.loop.time() - time.monotonic()
        self.followups = {}
        self.handled = {}
        self.next_stt = self.stt_backoff_until = 0.0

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
            and self.recording is not None
            and tuple(self.current_names()) == self.recording.names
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
            self.paused.add(user_id)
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
        self.paused.discard(user_id)
        self.version(user_id)
        self.consents[user_id] = Consent(user_id, action == "record")
        # 토큰 게시 이전에 시작한 소켓 조회가 게시 뒤에 끝나도 이전 큐에만 쓰게 한다.
        self.handle.forget(user_id)
        return True

    def accept_invitation(self, user_id, version):
        """알림에 붙인 빠지기 버튼의 세대를 유지하며 기록 없는 참여를 시작한다."""
        current = self.versions.get(user_id)
        if (
            not current
            or current[0] != version
            or not current[1]
            or self.stamp(user_id) != current[1]
            or user_id in self.consents
            or user_id in self.paused
        ):
            return False
        self.consents[user_id] = Consent(user_id, False)
        self.handle.forget(user_id)
        return True

    def voice_disconnect(self, user_id):
        # 서버가 재입장을 먼저 알려도 음성 연결이 끊긴 시점에 기존 동의는 폐기한다.
        participating = user_id in self.consents or user_id in self.invitations
        self.invalidate(user_id)
        if participating and self.accounts and self.accounts.enabled(user_id):
            self.reconnecting.add(user_id)

    def voice_reconnect(self, user_id):
        if user_id in self.reconnecting:
            self.reconnecting.discard(user_id)
            self.accounts.schedule(self, user_id)

    def invalidate(self, user_id):
        invitation = self.invitations.pop(user_id, None)
        if invitation is not None and invitation is not asyncio.current_task():
            invitation.cancel()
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
            (entry for entry in self.history if token not in entry[2]), maxlen=MAX_TURNS
        )
        for incoming in tuple(self.incoming.values()):
            if incoming.consent is token:
                self.incoming.pop(incoming.order, None)
            elif token in incoming.followup:
                incoming.followup = frozenset()
        self.handled.pop(token, None)
        for recipient, (_, dependencies) in list(self.followups.items()):
            if token in dependencies:
                del self.followups[recipient]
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

    def audible(self):
        # 스트리밍 첫 블록을 기다릴 때는 아직 다른 화자의 목소리를 받을 수 있다.
        return self.playing and getattr(self.handle, "playback", True) is not None

    def capture(self, token, started=None, *, names=None):
        """첫 음성 프레임이 도착했을 때의 이름과 후속 자격을 고정한다."""
        if token is None or self.consent_for(token.user_id) is not token or self.audible():
            return None
        now = self.loop.time()
        received = now if started is None else min(now, started + self.clock_offset)
        if received < self.stt_backoff_until:
            return None
        speaker = hashlib.blake2s(
            token.user_id.to_bytes(8, "big"), key=self.speaker_key, digest_size=5
        ).hexdigest()
        until, dependencies = self.followups.get(token, (received, frozenset()))
        previous = self.handled.get(token)
        self.receipts += 1
        recording = _Utterance(
            received,
            (datetime.now(timezone.utc) - timedelta(seconds=now - received)).isoformat(),
            speaker,
            b"",
            consent=token,
            names=tuple(self.current_names()) if names is None else names,
            followup=dependencies
            if until - self.timing.followup_seconds <= received < until
            else frozenset(),
            cooldown=previous is not None and received < previous.next_call,
            order=self.receipts,
        )
        # 에포크 변경이나 큐 포화로 전달되지 않은 표지는 수신기와 함께 해제된다.
        self.incoming[recording.order] = recording
        self.arrived.set()
        return recording

    async def receive(self, user_id, pcm, token, *, receipt=None, ended=None):
        if (
            token is None
            or self.consent_for(user_id) is not token
            or self.audible()
            or self.queue.full()
            or self.loop.time() < self.stt_backoff_until
            or not isinstance(pcm, bytes)
            or not 0 < len(pcm) <= MAX_PCM_BYTES
            or len(pcm) % 2
        ):
            return
        recording = receipt if receipt is not None else self.capture(token)
        if (
            recording is None
            or recording.consent is not token
            or self.incoming.get(recording.order) is not recording
            or recording.ended is not None
            or recording.received + HISTORY_SECONDS <= self.loop.time()
        ):
            return
        recording.delivered = self.loop.time()
        recording.ended = (
            recording.received
            if ended is None
            else max(recording.received, min(recording.delivered, ended + self.clock_offset))
        )
        recording.pcm = pcm
        expiry = self.loop.call_at(recording.received + HISTORY_SECONDS, recording.forget_audio)
        self.queue.put_nowait((recording, expiry))
        self.arrived.set()

    async def run(self, connect_voice):
        if self.stopping or not self.is_allowed(self.channel.guild.id):
            return
        async with asyncio.timeout(CONNECT_TIMEOUT):
            self.handle = await connect_voice(
                self.channel,
                self.receive,
                consent_for=self.consent_for,
                on_leave=self.voice_disconnect,
                can_play=self.can_play,
            )
        if hasattr(self.handle, "track_utterances"):
            self.frame_lag = self.handle.track_utterances(self.capture, self.current_names)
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
            if await self.check_empty_channel():
                self.empty_elapsed = self.loop.time() - self.empty_since
                break
        if not self.stopping:
            self.runner.cancel()

    def track_presence(self, before, after):
        # 두 번의 점검 사이에 사람이 잠깐만 들어와도 마지막 퇴장부터 다시 잰다.
        if after == self.channel:
            self.empty_since = None
        elif before == self.channel and self.live():
            self.empty_since = self.loop.time() if self._only_bots() else None

    def _only_bots(self):
        guild = self.channel.guild
        me = guild.me
        states = self.channel.voice_states
        if guild.unavailable or me is None or me.id not in states:
            return False
        # 멤버 캐시에 없는 참가자를 봇으로 간주하면 사람이 남아 있어도 퇴장할 수 있다.
        for user_id in states:
            if user_id != me.id:
                member = guild.get_member(user_id)
                if member is None or not member.bot:
                    return False
        return True

    async def check_empty_channel(self):
        if self.empty_disconnect_delay is None or not self.live() or not self._only_bots():
            self.empty_since = None
            return False
        try:
            delay = await self.empty_disconnect_delay(self.channel.guild)
        except Exception as exc:
            if not self._empty_config_failed:
                log.warning("음성 자동 퇴장 설정 조회 실패 (%s)", type(exc).__name__)
            self._empty_config_failed = True
            self.empty_since = None
            return False
        self._empty_config_failed = False
        # 설정을 기다리는 동안 연결이나 채널 구성원이 바뀔 수 있다.
        if delay <= 0 or not self.live() or not self._only_bots():
            self.empty_since = None
            return False
        now = self.loop.time()
        if self.empty_since is None:
            self.empty_since = now
        return now - self.empty_since >= delay

    async def consume(self):
        while self.live():
            recording, expiry = await self.queue.get()
            self.incoming.pop(recording.order, None)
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
        turn = await self.transcribe(recording)
        if turn is None:
            return
        token = recording.consent
        names = recording.names
        match = match_name(turn.text, names, phonetic_names=self.phonetic_names)
        followup = bool(recording.followup)
        if not (match.mentioned or followup):
            return
        previous = self.handled.get(token)
        if not followup and (
            recording.cooldown
            or (previous is not None and recording.received < previous.next_call)
        ):
            return
        # 시계의 해상도가 낮아도 재생 직후 받은 발화와 처리 중 받은 발화를 구분한다.
        if previous is not None and recording.order <= previous.order and previous.blocks_pending:
            return
        self.active |= recording.followup
        first = turn
        if match.name_only and self.timing.split_wait_seconds:
            tail = await self.take_tail(recording)
            if tail is not None:
                extra, expiry = tail
                self.recording = extra
                try:
                    turn = await self.transcribe(extra)
                    if turn is None:
                        return
                finally:
                    expiry.cancel()
                    extra.forget_audio()
                    self.queue.task_done()
                    self.recording = recording
        fingerprint = self.fingerprint(turn.text)
        if (
            previous is not None
            and previous.fingerprint == fingerprint
            and recording.received
            < previous.completed + min(ECHO_SECONDS, self.timing.cooldown_seconds)
        ):
            return
        if any(
            recording.order <= request.order and request.fingerprint == fingerprint
            for request in self.handled.values()
        ):
            return
        await self.answer(recording, first, turn, names, followup, match.heard_name)

    def fingerprint(self, text):
        # 반복 판별에 원문을 추가로 보관하지 않는다.
        key = normalize(text).rstrip(" ,.?!…~")
        return hashlib.blake2s(key.encode(), key=self.speaker_key, digest_size=16).digest()

    async def take_tail(self, first):
        """STT가 늦어도 수신 기한 안에 이미 들어온 같은 화자의 뒷말을 먼저 처리한다."""
        deadline = first.ended + self.timing.split_wait_seconds
        # 무음 때문에 이미 지연된 만큼만 소켓·지터 처리를 기다린다.
        wait_until = min(
            deadline + self.frame_lag, first.delivered + self.timing.split_wait_seconds
        )

        def matches(recording):
            return (
                recording.consent is first.consent
                and recording.names == first.names
                and recording.order > first.order
                and first.ended <= recording.received <= deadline
            )

        while True:
            self.arrived.clear()
            found = None
            for _ in range(self.queue.qsize()):
                item = self.queue.get_nowait()
                recording, _ = item
                if found is None and matches(recording):
                    self.incoming.pop(recording.order, None)
                    found = item
                else:
                    self.queue.put_nowait(item)
                    self.queue.task_done()
            if found is not None:
                return found
            now = self.loop.time()
            if now >= wait_until:
                # 기한 안에 시작한 뒷말만 분절 완료까지 기다린다. 분절이 유실되면
                # 다음 점검에서 이름만 처리한다. 다른 사람의 발화는 기한을 늘리지 않는다.
                if now >= deadline + MAX_PCM_BYTES / 32000 + 1 or not any(
                    item.ended is None and matches(item) for item in self.incoming.values()
                ):
                    return None
                wake = now + 0.1
            else:
                wake = wait_until
            try:
                async with asyncio.timeout_at(wake):
                    await self.arrived.wait()
            except TimeoutError:
                # 만료와 수신 콜백이 겹쳤으면 대기열을 한 번 더 확인한다.
                pass

    def remember(self, received, turn, tokens):
        # 뒷말을 먼저 처리하거나 답을 재생하는 동안 다른 화자의 발화가
        # 대기할 수 있다. 처리 순서 대신 수신·재생 시각 순서로 보관한다.
        items = sorted([*self.history, (received, turn, tokens)], key=lambda item: item[0])
        self.history.clear()
        self.history.extend(items[-MAX_TURNS:])
        self.expire_history()

    def expire_history(self):
        if self.expiry:
            self.expiry.cancel()
            self.expiry = None
        now = self.loop.time()
        deadlines = []
        while self.history and self.history[0][0] + HISTORY_SECONDS <= now:
            self.history.popleft()
        if self.history:
            deadlines.append(self.history[0][0] + HISTORY_SECONDS)
        for token, (expires, _) in list(self.followups.items()):
            # 자격은 원래 기한에 닫고 아직 디코딩되지 않은 프레임의 판정만 유예한다.
            expires += self.frame_lag
            if expires <= now:
                del self.followups[token]
            else:
                deadlines.append(expires)
        for token, request in list(self.handled.items()):
            expires = max(request.next_call, request.completed + HISTORY_SECONDS)
            if expires <= now:
                del self.handled[token]
            else:
                deadlines.append(expires)
        if deadlines:
            self.expiry = self.loop.call_at(min(deadlines), self.expire_history)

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
        if recording.received + HISTORY_SECONDS <= self.loop.time():
            return
        key = self.fingerprint(text)
        if any(
            isinstance(item, PlayedTurn)
            and 0 <= recording.received - at < ECHO_SECONDS
            and key == self.fingerprint(item.text)
            for at, item, _ in self.history
        ):
            return
        turn = Turn(speaker=recording.speaker, timestamp=recording.timestamp, text=text)
        self.remember(recording.received, turn, frozenset((recording.consent,)))
        return turn

    async def answer(self, recording, first, current, names, followup, heard_name):
        if not await self.permitted() or tuple(self.current_names()) != names:
            return
        # 상태 확인을 기다리다 만료된 앞선 문맥은 요청을 구성하기 전에 뺀다.
        await self.services.tts.health()
        checked = self.loop.time()
        self.expire_history()
        turns = []
        dependencies = set(self.active)
        for _, turn, tokens in self.history:
            turns.append(turn)
            dependencies.update(tokens)
            if turn is current:
                break
        else:
            return
        if not any(turn is first for turn in turns):
            return
        token = recording.consent
        tokens = self.active = frozenset(dependencies)
        expires = self.history[0][0] + HISTORY_SECONDS

        async def permitted():
            return (
                await self.permitted(tokens)
                and self.active is tokens
                and tuple(self.current_names()) == names
            )

        async def can_send():
            nonlocal checked
            # 예산·연결을 기다리는 사이 동의, 서버 별명 또는 보관 기한이 바뀔 수 있다.
            if not await permitted() or self.loop.time() >= expires:
                return False
            if self.loop.time() - checked >= TTS_CHECK_SECONDS:
                try:
                    await self.services.tts.health()
                except ServiceError:
                    return False
                checked = self.loop.time()
                return await permitted() and self.loop.time() < expires
            return True

        if not await can_send():
            return
        previous = self.handled.get(token)
        next_call = previous.next_call if previous else 0.0
        if not followup and self.timing.cooldown_seconds:
            next_call = self.loop.time() + self.timing.cooldown_seconds
        played_through = None
        ended = False
        try:
            decision = await self.services.engine.respond_voice(
                self.character,
                turns,
                # 전사와 수신 시 이름은 보존하고 이 요청에서만 추정 표기를 별칭으로 알린다.
                names=(*names, heard_name) if heard_name else names,
                followup=followup,
                can_send=can_send,
            )
            if not await permitted():
                return
            if decision.end:
                ended = True
                self.followups.pop(token, None)
                for queued in self.incoming.values():
                    if queued.consent is token:
                        queued.followup = frozenset()
            reply = decision.reply
            if reply is None:
                return
            if hasattr(self.handle, "play_pcm") and hasattr(
                self.services.tts, "synthesize_stream"
            ):
                played = await self.stream_reply(reply, permitted)
            else:
                played = await self.play_reply(
                    await self.services.tts.synthesize(reply, can_send=permitted), permitted
                )
            if not played or not await permitted():
                return
            completed, timestamp, played_through = played
            if not decision.end and self.timing.followup_seconds:
                until = completed + self.timing.followup_seconds
                self.followups[token] = (until, tokens)
                # 스트림 정리·권한 확인 사이에 받은 즉시 후속 발화도 포함한다.
                for queued in self.incoming.values():
                    if (
                        queued.consent is token
                        and queued.order > played_through
                        and completed <= queued.received < until
                    ):
                        queued.followup = tokens
            self.remember(completed, PlayedTurn(recording.speaker, timestamp, reply.text), tokens)
        finally:
            if self.consent_for(token.user_id) is token:
                self.handled[token] = _Handled(
                    self.loop.time(),
                    self.receipts if played_through is None else played_through,
                    self.fingerprint(current.text),
                    next_call,
                    ended or played_through is not None,
                )
                self.expire_history()

    async def stream_reply(self, reply, permitted):
        async def receive_and_play():
            started = time.monotonic()
            async with self.services.tts.synthesize_stream(reply, can_send=permitted) as audio:
                return await self.play_reply(audio, permitted, started)

        task = asyncio.create_task(receive_and_play())
        try:
            # 첫 블록 대기 중이나 재생 중에 권한을 잃으면 HTTP 수신과 재생을 함께 중단한다.
            while not task.done():
                done, _ = await asyncio.wait((task,), timeout=PLAY_CHECK_INTERVAL)
                if not done and not await permitted():
                    return
            return await task
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def play_reply(self, audio, permitted, started=None):
        if not await permitted():
            return
        self.playing = True
        try:
            async with asyncio.timeout(PLAY_TIMEOUT):
                if started is None or isinstance(audio, bytes):
                    await self.handle.play_wav(audio)
                else:
                    await self.handle.play_pcm(audio, permitted, started)
            return self.loop.time(), datetime.now(timezone.utc).isoformat(), self.receipts
        finally:
            self.playing = False

    def discard(self):
        self.stopping = True
        for invitation in self.invitations.values():
            invitation.cancel()
        self.invitations.clear()
        self.reconnecting.clear()
        self.paused.clear()
        self.consents.clear()
        self.incoming.clear()
        self.followups.clear()
        self.handled.clear()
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
        self,
        is_allowed,
        connect_voice,
        *,
        can_process=None,
        present=None,
        can_participate=None,
        empty_disconnect_delay=None,
    ):
        self.present = present
        self.can_participate = can_participate
        self.empty_disconnect_delay = empty_disconnect_delay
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
        timing=DialogueTiming(),
        phonetic_names=(),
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
            timing=timing,
            phonetic_names=phonetic_names,
            session_id=session_id or secrets.token_hex(16),
            audience=audience,
            notice=notice,
            present=self.present,
            can_participate=self.can_participate,
            empty_disconnect_delay=self.empty_disconnect_delay,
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
            if session.empty_elapsed is not None:
                log.info(
                    "서버 %s의 음성 채널 %s에 %.1f초 동안 봇만 남아 연결을 종료했습니다.",
                    guild_id,
                    session.channel.id,
                    session.empty_elapsed,
                )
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
