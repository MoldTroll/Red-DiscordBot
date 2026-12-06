"""봇 계정별 자동 참여 설정과 세션별 동의 발급."""

import asyncio
import logging
from weakref import WeakValueDictionary

from .consent_menu import notify_auto

log = logging.getLogger("red.cogs.voicechat")
# 전송 대상이나 수집 범위가 넓어지면 버전을 바꿔 새 동의를 받는다.
POLICY = "v1"


class _Version:
    def __init__(self, bot_id):
        self.bot_id = bot_id


class AccountConsent:
    def __init__(self, cog, finish):
        self.cog = cog
        self.finish = finish
        self._preferences = {}
        self._versions = WeakValueDictionary()
        # 저장 실패 뒤 Cog만 다시 불러와도 이전 동의가 살아나지 않게 한다.
        self._blocked = (
            vars(cog.bot).setdefault("_voice_pending_revocations", {})
            if cog.bot is not None
            else {}
        )
        self._writes = asyncio.Lock()
        self._notices = asyncio.Semaphore(3)

    def _bot_id(self):
        return getattr(getattr(self.cog.bot, "user", None), "id", None)

    async def load(self):
        self._preferences.clear()
        for uid, data in (await self.cog.config.all_users()).items():
            saved = data.get("voice_opt_ins")
            if isinstance(saved, dict):
                self._preferences[uid] = saved

    async def close(self):
        # 다음 Cog가 설정을 읽기 전에 진행 중인 저장을 마친다.
        async with self._writes:
            self._versions.clear()
            self._preferences.clear()

    def enabled(self, user_id):
        bot_id = self._bot_id()
        return (
            type(bot_id) is int
            and 0 < bot_id < 2**64
            and not self.blocked(user_id)
            and self._preferences.get(user_id, {}).get(str(bot_id)) == POLICY
        )

    def blocked(self, user_id):
        pending = self._blocked.get(user_id, ())
        return None in pending or self._bot_id() in pending

    def version(self, user_id):
        bot_id = self._bot_id()
        current = self._versions.get(user_id)
        if current is None or current.bot_id != bot_id:
            current = self._versions[user_id] = _Version(bot_id)
        return current

    def _current(self, session, user_id, version):
        return (
            self.cog._sessions.sessions.get(session.channel.guild.id) is session
            and session.live()
            and type(version) is int
            and session.versions.get(user_id, (None,))[0] == version
        )

    def _invalidate(self, user_id, *, deleting=False):
        self._blocked.setdefault(user_id, set()).add(None if deleting else self._bot_id())
        self._versions.pop(user_id, None)
        for session in self.cog._sessions.sessions.values():
            session.invalidate(user_id)
            session.reconnecting.discard(user_id)
            if deleting:
                session.paused.discard(user_id)

    async def delete(self, user_id):
        self._invalidate(user_id, deleting=True)
        async with self._writes:
            self._invalidate(user_id, deleting=True)
            group = self.cog.config.user_from_id(user_id)
            async with group.get_lock():
                await group.voice_opt_ins.set({})
                await group.clear()
            self._preferences.pop(user_id, None)
            self._blocked.pop(user_id, None)

    async def change(self, user_id, account_version, action, *, session=None, version=None):
        if (
            self.cog._closing
            or type(user_id) is not int
            or not 0 < user_id < 2**64
            or type(self._bot_id()) is not int
            or not 0 < self._bot_id() < 2**64
            or self.version(user_id) is not account_version
            or (self.blocked(user_id) and action != "revoke")
            or (session is not None and not self._current(session, user_id, version))
        ):
            return False
        if action not in {"always", "revoke"}:
            return session is not None and await session.change_consent(user_id, version, action)
        if action == "revoke":
            if None in self._blocked.get(user_id, ()):
                await self.finish(self.delete(user_id))
                return True
            # 다른 설정의 저장을 기다리는 동안에도 기존 발화·재생·자동 참여는 즉시 차단한다.
            self._invalidate(user_id)
        elif self.enabled(user_id) or (
            session is not None and not await session.eligible(user_id)
        ):
            return False
        return await self.finish(self._save(user_id, account_version, action, session, version))

    async def _save(self, user_id, marker, action, session, version):
        async with self._writes:
            if action == "always" and (
                self.cog._closing
                or self.version(user_id) is not marker
                or (session is not None and not self._current(session, user_id, version))
            ):
                return False
            group = self.cog.config.user_from_id(user_id)
            async with group.get_lock():
                saved = await group.voice_opt_ins()
                if not isinstance(saved, dict):
                    raise ValueError("음성 참여 설정을 확인하세요.")
                key = str(marker.bot_id)
                if action == "always":
                    saved[key] = POLICY
                else:
                    saved.pop(key, None)
                # JSON 드라이버는 쓰기 실패 뒤 메모리만 바뀔 수 있다. 철회 재시도에서도
                # 빈 값을 먼저 저장해 디스크에 남은 이전 동의를 무효화한다.
                try:
                    await group.voice_opt_ins.set(saved)
                except Exception:
                    if action == "always":
                        saved.pop(key, None)
                        await group.voice_opt_ins.set(saved)
                    raise
                if not saved:
                    data = await group.all()
                    if data.get("owner_dm_ai") or data.keys() - {"voice_opt_ins", "owner_dm_ai"}:
                        await group.voice_opt_ins.clear()
                    else:
                        await group.clear()
            if action == "always" and self.version(user_id) is not marker:
                return False
            self._versions.pop(user_id, None)
            if action == "revoke" and user_id in self._blocked:
                self._blocked[user_id].discard(marker.bot_id)
                if not self._blocked[user_id]:
                    del self._blocked[user_id]
            if saved:
                self._preferences[user_id] = saved
            else:
                self._preferences.pop(user_id, None)
            next_marker = self.version(user_id)
        if action == "always" and not self.cog._closing:
            if session is not None and self._current(session, user_id, version):
                if session.consent_for(user_id) is None and user_id not in session.paused:
                    await session.change_consent(user_id, version, "join")
            if self.version(user_id) is next_marker:
                for active in self.cog._sessions.sessions.values():
                    self.schedule(active, user_id)
        return True

    def schedule(self, session, user_id):
        if (
            self.cog._closing
            or not self.enabled(user_id)
            or user_id in session.paused
            or user_id in session.consents
            or user_id in session.invitations
            or not session.stamp(user_id)
        ):
            return None
        task = asyncio.create_task(
            self._invite(session, user_id, session.version(user_id), self.version(user_id))
        )
        session.invitations[user_id] = task
        return task

    async def _invite(self, session, user_id, version, marker):
        def valid():
            return (
                not self.cog._closing
                and self.version(user_id) is marker
                and self.enabled(user_id)
                and self._current(session, user_id, version)
                and user_id not in session.paused
                and user_id not in session.consents
            )

        try:
            async with self._notices:
                if not await session.eligible(user_id) or not valid():
                    return
                member = session.channel.guild.get_member(user_id)
                async with asyncio.timeout(30):
                    await notify_auto(self.cog, session, member)
                if await session.eligible(user_id) and valid():
                    session.accept_invitation(user_id, version)
        except Exception as exc:
            log.warning("음성 자동 참여를 시작하지 못했습니다 (%s)", type(exc).__name__)
        finally:
            if session.invitations.get(user_id) is asyncio.current_task():
                session.invitations.pop(user_id)
