"""음성 채널 공지와 개인별 참여·기록 동의 메뉴."""

import logging
from contextlib import suppress

import discord

log = logging.getLogger("red.cogs.voicechat")
_REOPEN = "음성 채널 공지나 봇 DM의 `[p]voicechat consent`로 다시 열 수 있어요. `[p]`는 봇의 명령 접두사예요."
_EXPIRED = "이 메뉴는 더 이상 사용할 수 없어요. " + _REOPEN
_NAMES = "비슷한 발음으로 불러도 전송될 수 있어요. 허용한 이름은 서버에서 `[p]voicechat names`로 확인하세요."
_UNAVAILABLE = "현재 참여할 수 없어요. 음성 채널 입장 여부와 권한을 확인해 주세요. " "봇 오너 전용 세션에서는 오너만 참여할 수 있어요."


def _name(item):
    # 서버에서 정한 이름이 안내 문구나 식별자를 덮어쓰지 못하게 한다.
    label = "".join(
        ch for ch in (getattr(item, "name", None) or "")[:100] if ch.isprintable() and ch != "`"
    )
    return f"`{label or '이름 없음'}` ({item.id})"


def _description(view, session, token, automatic):
    if view.blocked:
        return (
            f"**내 음성 참여 설정**\n봇 {_name(view.cog.bot.user)}\n"
            "**이 봇에 항상 참여 · 철회 저장 대기**\n\n"
            "내 음성 참여는 현재 차단됐어요. 철회 저장을 확인하기 전에 봇을 재시작하면 "
            "이전 동의가 적용될 수 있어요. **상태 새로고침** 후에도 이 안내가 보이면 "
            "**모든 서버에서 동의 철회**를 다시 눌러 주세요. 재시작 전에 저장 결과를 확인해 주세요.\n"
            f"{_REOPEN}"
        )
    heading = (
        f"**내 음성 참여 설정**\n봇 {_name(view.cog.bot.user)}\n"
        f"**이 봇에 항상 참여 · {'켜짐' if view.always else '꺼짐'}**\n"
    )
    if session is not None:
        scope = "봇 오너만" if session.audience == "owner" else "채널 참여자"
        state = "참여 중" if token else "미참여"
        if automatic:
            state = "자동 참여 예정"
        elif view.user_id in session.paused:
            state = "미참여 (이번 대화에서 빠짐)"
        recording = "허용" if token and token.record_transcript else "꺼짐"
        seconds = session.timing.followup_seconds
        followup = (
            f"답을 받은 사람은 재생 후 {seconds:g}초 안에 이름 없이 이어 말할 수 있어요."
            if seconds
            else "이름 없는 후속 대화는 꺼져 있어요."
        )
        heading += (
            f"서버 {_name(session.channel.guild)}\n채널 {_name(session.channel)} · {scope}\n"
            f"**{state} · 내 전사 원문 기록 {recording}**\n{followup}\n"
        )
    else:
        heading += "음성 채널에 없어도 이 봇의 계정 동의를 바꿀 수 있어요.\n"
    if automatic:
        return (
            f"{heading}\n"
            "이 알림을 보낸 뒤 권한을 확인하고 참여를 시작해요. 호출 전에도 내 발화가 STT로 전송되고 "
            f"다른 참여자의 호출에도 내 말이 OpenAI로 전달될 수 있어요. {_NAMES} 답변은 채널 전체에 들려요.\n\n"
            "아래에서 바로 **이번 대화에서 빠지기** 또는 **모든 서버에서 동의 철회**를 선택할 수 있어요. "
            "이미 전송한 내용은 회수할 수 없어요. 원문 기록은 **상태 새로고침** 후 별도로 동의해야 해요.\n"
            f"{_REOPEN}"
        )
    return (
        f"{heading}\n"
        "**참여 범위**\n"
        "• **이번 대화만** 참여하면 퇴장·권한 상실·대화 종료 시 동의가 만료돼요.\n"
        "• DM에서 **항상 참여**를 켜면 나와 이 봇의 계정 ID로 동의를 저장해요. "
        "다른 서버에서도 이 봇이 음성 대화 중인 채널에 있고 참여 권한이 있으면 자동 참여해요. "
        "자동 참여 전 DM을 보내며, 읽기 전에도 시작돼요. DM을 보내지 못하면 자동 참여하지 않아요.\n"
        "• **이번 대화에서 빠지면** 재입장해도 직접 참여하기 전까지 제외돼요.\n"
        "• **모든 서버에서 철회하면** 이 봇에 저장한 동의를 지우고 모든 참여를 끝내요.\n\n"
        "**내 음성이 쓰이는 곳**\n"
        "호출 전에도 내 음성을 STT 서버에 보내요. 최근 2분의 전사와 재생한 봇 답변을 "
        "합해 최대 20개를 임시 화자 표시·시각과 함께 기억해요.\n"
        "나 또는 **다른 참여자**가 봇 이름을 언급하거나 이름 없이 이어 말하면 내 말이 포함된 대화와 "
        f"호출 이름·캐릭터 설정을 OpenAI에 보낼 수 있어요. {_NAMES} 대화 기억은 서버 간에 공유하지 않아요.\n"
        "답변과 감정은 TTS 서버로, CLOVA 사용 시 NAVER Cloud CLOVA Dubbing으로도 전송돼요. "
        "운영자에게 API 비용이 발생할 수 있고 **채널에 있는 누구나 답변을 들어요.**\n\n"
        "**원문 기록은 참여할 때마다 별도 동의**가 필요해요. 허용하면 운영자가 공용 STT 진단을 "
        "켠 동안(한 번에 최대 10분) 내 전사 원문·시각·음성 길이가 다른 채널 기록과 "
        "같은 파일에 저장될 수 있어요. 파일은 운영자가 삭제할 때까지 남아요.\n\n"
        "기록 설정을 바꾸거나 참여를 철회하면 봇은 이전에 받은 내 발화와 대화 기억을 지우고 "
        "관련 답변을 중단해요. "
        "이미 보낸 내용과 저장된 기록은 철회해도 회수할 수 없어요.\n"
        f"{_REOPEN}"
    )


class _ConsentView(discord.ui.View):
    def __init__(self, cog, channel, session_id, *, timeout):
        super().__init__(timeout=timeout)
        self.cog = cog
        self.bot_id = cog.bot.user.id
        self.guild_id = channel.guild.id if channel else None
        self.channel_id = channel.id if channel else None
        self.session_id = session_id

    def _current(self):
        return not self.cog._closing and getattr(self.cog.bot.user, "id", None) == self.bot_id

    def _session(self):
        session = self.cog._sessions.sessions.get(self.guild_id)
        if (
            not self._current()
            or session is None
            or session.session_id != self.session_id
            or session.channel.guild.id != self.guild_id
            or session.channel.id != self.channel_id
            or not session.live()
        ):
            return None
        return session

    def _in_channel(self, interaction):
        return interaction.guild_id == self.guild_id and interaction.channel_id == self.channel_id

    async def on_error(self, interaction, error, item):
        log.warning("음성 참여 메뉴 처리 실패 (%s)", type(error).__name__)
        send = (
            interaction.followup.send
            if interaction.response.is_done()
            else interaction.response.send_message
        )
        with suppress(discord.HTTPException):
            await send(
                "설정 저장 여부를 확인하지 못했어요. 저장에 실패하면 봇 재시작 후 이전 동의가 적용될 수 있어요. "
                "메뉴를 다시 열어 상태를 확인해 주세요. 전체 철회를 요청했다면 **모든 서버에서 동의 철회**를 "
                f"다시 눌러 주세요. {_REOPEN}",
                ephemeral=True,
            )


class NoticeView(_ConsentView):
    """현재 채널의 공지에서 본인의 비공개 메뉴를 연다."""

    def __init__(self, cog, channel, session_id):
        super().__init__(cog, channel, session_id, timeout=None)

    @discord.ui.button(label="내 음성 참여 설정", style=discord.ButtonStyle.primary)
    async def open(self, interaction, button):
        if (
            self.is_finished()
            or interaction.client is not self.cog.bot
            or not self._in_channel(interaction)
        ):
            return await interaction.response.send_message(_EXPIRED, ephemeral=True)
        await interaction.response.defer(thinking=True, ephemeral=True)
        session = self._session()
        if session is None:
            return await interaction.edit_original_response(content=_EXPIRED)
        user = interaction.user
        if not await session.eligible(user.id) or session is not self._session():
            return await interaction.edit_original_response(content=_UNAVAILABLE)
        menu = _menu(self.cog, session, user.id)
        try:
            await user.send(**menu)
        except discord.HTTPException:
            if not await session.eligible(user.id) or session is not self._session():
                return await interaction.edit_original_response(content=_UNAVAILABLE)
            menu = _menu(self.cog, session, user.id, ephemeral=True)
            menu["content"] = "DM을 보내지 못했어요. 이 메뉴는 나에게만 보여요.\n" + menu["content"]
            return await interaction.edit_original_response(**menu)
        await interaction.edit_original_response(content="DM으로 내 음성 참여 메뉴를 보냈어요.")


class _PersonalView(_ConsentView):
    def __init__(self, cog, session, user_id, token, *, ephemeral, automatic):
        super().__init__(
            cog,
            session.channel if session else None,
            session.session_id if session else None,
            timeout=900,
        )
        self.user_id = user_id
        self.ephemeral = ephemeral
        self.version = session.version(user_id) if session else None
        self.account_version = cog._accounts.version(user_id)
        self.blocked = cog._accounts.blocked(user_id)
        self.always = cog._accounts.enabled(user_id)
        if session and not self.blocked:
            if not token and not automatic:
                label = "이번 대화에 참여" if self.always else "이번 대화만 참여"
                self._button("join", label, discord.ButtonStyle.success)
            # 자동 알림을 보내는 동안 메뉴를 새로 열어도 참여를 막을 수 있다.
            if token or automatic or (self.always and user_id not in session.paused):
                self._button("leave", "이번 대화에서 빠지기", discord.ButtonStyle.danger)
        if not self.always and not ephemeral and not self.blocked:
            self._button("always", "이 봇에 항상 참여", discord.ButtonStyle.primary)
        self._button("revoke", "모든 서버에서 동의 철회", discord.ButtonStyle.danger, row=1)
        if token and not self.blocked:
            if token.record_transcript:
                self._button("no_record", "원문 기록 철회", row=2)
            else:
                self._button("record", "원문 기록에 별도 동의", row=2)
        self._button("refresh", "상태 새로고침", row=2)

    def _button(self, action, label, style=discord.ButtonStyle.secondary, *, row=0):
        async def callback(interaction):
            await self._apply(interaction, action)

        button = discord.ui.Button(label=label, style=style, row=row)
        button.callback = callback
        self.add_item(button)

    async def _apply(self, interaction, action):
        private = (
            self._in_channel(interaction) and interaction.message.flags.ephemeral
            if self.ephemeral
            else interaction.guild_id is None
            and isinstance(interaction.channel, discord.DMChannel)
        )
        if (
            not private
            or interaction.client is not self.cog.bot
            or interaction.user.id != self.user_id
            or self.is_finished()
        ):
            return await interaction.response.send_message(_EXPIRED, ephemeral=True)
        self.stop()
        await interaction.response.defer()
        # 개인 DM의 전체 철회는 계정 세대에만 묶어 퇴장·서버 이동 뒤에도 허용한다.
        account_revoke = action == "revoke" and not self.ephemeral
        session = self._session() if self.session_id else None
        if not self._current() or (self.session_id and session is None and not account_revoke):
            return await interaction.edit_original_response(content=_EXPIRED, view=None)
        changed = action == "refresh" or await self.cog._accounts.change(
            self.user_id,
            self.account_version,
            action,
            session=None if account_revoke else session,
            version=None if account_revoke else self.version,
        )
        if session and (
            not await session.eligible(self.user_id) or session is not self._session()
        ):
            if self.ephemeral:
                return await interaction.edit_original_response(content=_UNAVAILABLE, view=None)
            session = None
        if not self._current():
            return await interaction.edit_original_response(content=_EXPIRED, view=None)
        # 기존 버튼의 버전을 갱신하면 지연 도착한 클릭이 새 동의에 적용될 수 있다.
        menu = _menu(self.cog, session, self.user_id, ephemeral=self.ephemeral)
        if not changed:
            menu["content"] = "상태가 바뀌어 요청을 적용하지 않았어요. 다시 선택해 주세요.\n" + menu["content"]
        elif action == "revoke":
            menu["content"] = "이 봇의 모든 서버에서 참여 동의를 철회했어요.\n" + menu["content"]
        await interaction.edit_original_response(**menu)


def _menu(cog, session, user_id, *, ephemeral=False, automatic=False):
    token = session.consent_for(user_id) if session else None
    view = _PersonalView(cog, session, user_id, token, ephemeral=ephemeral, automatic=automatic)
    return {
        "content": _description(view, session, token, automatic),
        "view": view,
        "allowed_mentions": discord.AllowedMentions.none(),
    }


async def notify_auto(cog, session, member):
    """자동 참여를 시작하기 전에 알린다. DM 전송 실패는 호출자에게 전달한다."""
    await member.send(**_menu(cog, session, member.id, automatic=True))


async def open_menus(cog, ctx):
    """개인 DM에 현재 대화별 참여 메뉴 또는 계정 동의 메뉴를 표시한다."""
    if ctx.guild is not None or not isinstance(ctx.channel, discord.DMChannel):
        return await ctx.send("음성 채널 공지의 **내 음성 참여 설정** 버튼을 눌러 주세요.")
    found = False
    for session in tuple(cog._sessions.sessions.values()):
        if (
            await session.eligible(ctx.author.id)
            and session.live()
            and not cog._closing
            and cog._sessions.sessions.get(session.channel.guild.id) is session
        ):
            await ctx.send(**_menu(cog, session, ctx.author.id))
            found = True
    if not found and not cog._closing:
        await ctx.send(**_menu(cog, None, ctx.author.id))
