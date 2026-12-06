"""음성 채널 공지와 개인별 참여·기록 동의 메뉴."""

import logging
from contextlib import suppress

import discord

log = logging.getLogger("red.cogs.voicechat")
_EXPIRED = "이 메뉴는 더 이상 사용할 수 없어요. 음성 채널에서 최신 공지의 버튼을 눌러 주세요."
_UNAVAILABLE = "현재 참여할 수 없어요. 음성 채널 입장 여부와 권한을 확인해 주세요. " "봇 오너 전용 세션에서는 오너만 참여할 수 있어요."


def _name(item):
    # 서버에서 정한 이름이 안내 문구나 식별자를 덮어쓰지 못하게 한다.
    label = "".join(
        ch for ch in (getattr(item, "name", None) or "")[:100] if ch.isprintable() and ch != "`"
    )
    return f"`{label or '이름 없음'}` ({item.id})"


def _description(bot, session, token):
    scope = "봇 오너만" if session.audience == "owner" else "채널 참여자"
    seconds = session.timing.followup_seconds
    followup = (
        f"답을 받은 사람은 재생 후 {seconds:g}초 안에 이름 없이 말해도 전송 대상이에요."
        if seconds
        else "이름 없는 후속 대화는 꺼져 있어요."
    )
    state = "미참여" if token is None else "참여 중"
    recording = "허용" if token and token.record_transcript else "허용 안 함"
    return (
        f"**내 음성 참여 설정**\n봇 {_name(bot)}\n서버 {_name(session.channel.guild)}\n"
        f"채널 {_name(session.channel)} · {scope}\n"
        f"**{state} · 내 전사 원문 기록 {recording}**\n\n"
        "**참여하면** 호출 전에도 내 발화를 STT 서버에 보내 글로 바꿔요. "
        "최근 2분의 전사와 재생한 봇 답변을 합해 최대 20개를 임시 화자 표시·시각과 함께 기억해요.\n"
        "**다른 참여자가** 봇 이름을 언급하거나 이어 말해도 내 말이 포함된 대화와 "
        "호출 이름·캐릭터 설정을 OpenAI에 보낼 수 있어요. "
        "비슷한 발음으로 불러도 전송될 수 있어요. 허용한 이름은 voicechat names로 확인할 수 있어요. "
        f"{followup}\n"
        "답변과 감정은 TTS 서버로, CLOVA 사용 시 NAVER Cloud CLOVA Dubbing으로도 전송돼요. "
        "운영자에게 API 비용이 발생할 수 있고 **채널에 있는 누구나 답변을 들어요.**\n\n"
        "**원문 기록은 선택**이에요. 별도로 허용하면 운영자가 공용 STT 서버에서 "
        "진단 기록을 켠 동안(한 번에 최대 10분) 내 전사 원문·시각·음성 길이가 다른 채널의 "
        "기록과 같은 파일에 저장될 수 있어요. 운영자가 삭제할 때까지 파일은 남아요.\n\n"
        "기록 설정을 바꾸거나 참여를 철회하면 봇은 이전에 받은 내 발화와 대화 기억을 지우고 "
        "관련 답변을 중단해요. "
        "참여를 철회하거나 채널을 떠나거나 권한을 잃거나 세션이 끝나면 두 동의 모두 만료돼요. "
        "이미 보낸 내용과 저장된 기록은 철회해도 회수할 수 없어요.\n"
        "버튼이 만료되면 음성 채널 공지에서 다시 열어 주세요."
    )


class _SessionView(discord.ui.View):
    def __init__(self, cog, channel, session_id, *, timeout):
        super().__init__(timeout=timeout)
        self.cog = cog
        self.bot_id = cog.bot.user.id
        self.guild_id = channel.guild.id
        self.channel_id = channel.id
        self.session_id = session_id

    def _session(self):
        session = self.cog._sessions.sessions.get(self.guild_id)
        if (
            getattr(self.cog.bot.user, "id", None) != self.bot_id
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
            await send("음성 채널 공지에서 메뉴를 다시 열어 현재 상태를 확인해 주세요.", ephemeral=True)


class NoticeView(_SessionView):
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
            menu["content"] = "DM을 보내지 못했어요. 이 메뉴는 나에게만 보여요.\n" + menu["content"]
            return await interaction.edit_original_response(**menu)
        await interaction.edit_original_response(content="DM으로 내 음성 참여 메뉴를 보냈어요.")


class _PersonalView(_SessionView):
    def __init__(self, cog, session, user_id, token):
        super().__init__(cog, session.channel, session.session_id, timeout=900)
        self.user_id = user_id
        self.version = session.version(user_id)
        if token is None:
            self._button("join", "동의하고 참여", discord.ButtonStyle.success)
        else:
            self._button("leave", "참여 철회", discord.ButtonStyle.danger)
            if token.record_transcript:
                self._button("no_record", "원문 기록 철회")
            else:
                self._button("record", "원문 기록에 별도 동의")
        self._button("refresh", "상태 새로고침")

    def _button(self, action, label, style=discord.ButtonStyle.secondary):
        async def callback(interaction):
            await self._apply(interaction, action)

        button = discord.ui.Button(label=label, style=style)
        button.callback = callback
        self.add_item(button)

    async def _apply(self, interaction, action):
        private = interaction.guild_id is None or (
            self._in_channel(interaction) and interaction.message.flags.ephemeral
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
        session = self._session()
        if session is None:
            return await interaction.edit_original_response(content=_EXPIRED, view=None)
        changed = action == "refresh" or await session.change_consent(
            self.user_id, self.version, action
        )
        if not await session.eligible(self.user_id) or session is not self._session():
            return await interaction.edit_original_response(content=_UNAVAILABLE, view=None)
        # 기존 버튼의 버전을 갱신하면 지연 도착한 클릭이 새 동의에 적용될 수 있다.
        menu = _menu(self.cog, session, self.user_id)
        if not changed:
            menu["content"] = "상태가 바뀌어 요청을 적용하지 않았어요. 다시 선택해 주세요.\n" + menu["content"]
        await interaction.edit_original_response(**menu)


def _menu(cog, session, user_id):
    token = session.consent_for(user_id)
    return {
        "content": _description(cog.bot.user, session, token),
        "view": _PersonalView(cog, session, user_id, token),
        "allowed_mentions": discord.AllowedMentions.none(),
    }


async def open_menus(cog, ctx):
    """개인 DM에서 참여 가능한 세션을 서버별로 보여 준다."""
    if ctx.guild is not None or not isinstance(ctx.channel, discord.DMChannel):
        return await ctx.send("음성 채널 공지의 **내 음성 참여 설정** 버튼을 눌러 주세요.")
    found = False
    for session in tuple(cog._sessions.sessions.values()):
        if (
            await session.eligible(ctx.author.id)
            and session.live()
            and cog._sessions.sessions.get(session.channel.guild.id) is session
        ):
            await ctx.send(**_menu(cog, session, ctx.author.id))
            found = True
    if not found:
        await ctx.send(_UNAVAILABLE)
