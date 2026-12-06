"""소유자의 DM과 서버 멘션에서 설정을 비공개로 조회하고 확인한 변경만 적용한다."""

import asyncio
import logging
import re
import secrets
import time
import unicodedata
from collections import deque
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from functools import partial
from hashlib import blake2b

import discord

from redbot.core import commands
from redbot.core.utils.chat_formatting import pagify

from . import dm_dialogue, output_limits, reply_lengths
from .admin_instance import effort_options
from .admin_intents import (
    Intent,
    chat_effort_intent,
    checked_reply_proposal,
    explanation_intent,
    is_chat_effort_request,
    is_chat_model_request,
    is_unqualified_effort,
    looks_like_output_limit,
    looks_like_setting,
    missing_setting_value,
    output_limit_followup,
    output_limit_intent,
    parse_intent,
    reply_length_intent,
    setting_followup,
)
from .budget import BudgetError
from .services import MAX_TRANSCRIPT_CHARS, ServiceError
from .setting_tools import TOOLS, chat_cost, explain_setting, guild_name
from .settings import SettingsError, build_engine, read_settings
from .text import _MentionReply, _dedicated_role, _delete_invalid_reply, _question

log = logging.getLogger("red.cogs.voicechat")
_HELP = (
    "설정을 한 번에 하나씩 물어보거나 바꿔 달라고 해 주세요.\n"
    "• 전역 설정 보여줘 / 서버 목록 보여줘 / 성격 보여줘 / 채팅 모델과 생각 깊이 알려줘\n"
    "• 쓸 수 있는 모델과 추론 깊이 알려줘\n"
    "• 채팅 추론 수준을 높음으로 바꿔줘 / 채팅 추론 수준을 기본값으로 돌려줘\n"
    "• 출력 토큰 한도 알려줘 / 채팅 출력 한도를 2,048토큰으로 바꿔줘 (오너 DM 전용)\n"
    "• 답변 길이 알려줘 / 음성 답변을 180자로 해줘 / 검색 요약 길이를 기본값으로 돌려줘 (오너 DM 전용)\n"
    "• DM 자동 해석 켜줘 / DM 자동 해석 꺼줘 (이 봇에 DM으로만 요청)\n"
    "• 앞으로 존댓말로 말해줘 / 성격을 “장난기 많고 다정한 말투를 써.”로 교체해줘\n"
    "• 전역 접두사를 !로 바꿔줘 / 임베드 꺼줘 / 언어를 한국어로 바꿔줘\n"
    "• 별빛 서버에서 봇 별명을 루비로 바꿔줘 / 대화 허용해줘\n"
    "• 음성 참여 범위를 채널 참여자로 바꿔줘 / 대화 기록을 10분 6쌍으로 바꿔줘\n"
    "• 이번 달 사용량 알려줘 / 월 요청 한도를 500회로 바꿔줘 / 월 예산을 5달러로 설정해줘\n"
    "• 월 GPT 요청 한도를 무제한으로 설정해줘 (0회는 새 요청 차단)\n"
    "서버에서 멘션하면 서버별 설정은 그 서버에 적용돼요. ‘서버 123456789 …’처럼 ID도 쓸 수 있어요. "
    "다른 표현으로 요청할 때는 앞에 ‘봇 설정’을 붙여 보세요. "
    "변경은 2분 안에 ‘적용’을 눌러야 저장돼요. 비밀번호나 API 키는 보내지 마세요."
)
_EXPIRED = "이 메뉴를 사용할 수 없어요. 봇 소유자가 새로 요청해 주세요."
_LIFETIME = 120
_READ_TTL = 120
_CLARIFY = "어떤 설정을 말씀하시는지 알려 주세요. 설정 이름과 원하시는 동작을 함께 적어 주세요."
_EFFORT_SCOPE = "일반 채팅과 공지·검색 요약 중 어느 쪽인가요? ‘채팅 추론 수준’ 또는 ‘요약 추론 수준’처럼 대상과 원하는 단계를 함께 적어 주세요."
_AUTO = re.compile(
    r"(?:dm|디엠)?\s*(?:ai\s*)?자동\s*해석(?:을|은)?\s*"
    r"(?:(?P<on>켜|켜기|활성화해|on)|(?P<off>꺼|끄기|끄고\s*싶어|해제해|중지해|off)|상태|조회)?"
    r"(?:\s*(?:줘요?|주세요|알려줘))?[.!?~]*",
    re.I,
)
_AUTO_NOTICE = (
    "이 봇에 보내는 내 DM 중 바로 이해하지 못한 문장(최대 400자)을 OpenAI에 자동 전송해 "
    "허용된 설정 도구를 고릅니다. 설정과 무관한 DM도 전송될 수 있고, 공유 GPT 요청 한도와 "
    "비용이 적용돼요. 비밀정보는 보내지 마세요.\n"
    "‘적용’을 누르면 다음 DM부터 켜져요. 설정 변경은 매번 확인을 받고, "
    "‘DM 자동 해석 꺼줘’로 언제든 동의를 철회할 수 있어요."
)
_SECRET = re.compile(
    r"(?:api|에이피아이|비밀|개인|봇|bot|discord|디스코드|인증|access)[ _-]*(?:key|키|토큰|token)"
    r"|비밀번호|비번|password|인증정보|credentials?|bearer +[\w.-]+"
    r"|sk-[a-z0-9_-]{8,}|mfa\.[\w-]{20,}|[\w-]{20,}\.[\w-]{6}\.[\w-]{25,}|PRIVATE KEY",
    re.I,
)


@dataclass(frozen=True)
class _RecentSetting:
    key: str
    guild_id: int | None
    expiry: asyncio.TimerHandle
    read: bool | None = None


def _sensitive(text):
    normal = "".join(
        c for c in unicodedata.normalize("NFKC", text) if unicodedata.category(c) != "Cf"
    )
    return bool(
        _SECRET.search(normal)
        or _SECRET.search("".join(normal.split()))
        or re.search(r"토큰|token|authorization|[\w.-]{32,}", normal, re.I | re.ASCII)
    )


def _scope(text):
    """문장 앞에 명시된 범위를 설정 요청에서 분리한다."""
    text = re.sub(r"^(?:지금|현재) +", "", text)
    match = re.match(r"^(?:전역|봇 *기본값?|봇 *전체)(?:에서|의)?(?: +|(?=설정))(.+)$", text)
    if match:
        return "global", None, match[1]
    match = re.match(r"^서버 *(?:ID *)?([0-9]{1,20})(?:에서|의|에)? +(.+)$", text, re.I)
    if match:
        return "id", match[1], match[2]
    if not text.startswith(("서버 목록", "서버목록")):
        match = re.match(r"^(?:(?:이|내|우리) *)?서버(?:에서|의|에)? +(.+)$", text)
        if match:
            return "guild", None, match[1]
    match = re.match(r"^(.{1,102}?) *서버(?:에서|의|에)? +(.+)$", text)
    if match and parse_intent(text) in (None, Intent("unclear")):
        target = match[1].strip().strip("\"'“”‘’")
        return "name", target, match[2]
    return None, None, text


def _safe(text):
    text = "".join(c if c == "\n" or c.isprintable() else ascii(c)[1:-1] for c in text)
    return discord.utils.escape_markdown(text, ignore_links=False)


class _ChannelRequest:
    """공개 채널에는 결과를 전송할 경로가 없는 요청 객체."""

    def __init__(self, message, role):
        self.message = message
        self.author = message.author
        self.channel = message.channel
        self.guild = message.guild
        self.role = role
        self.uncached_author = (
            self.author if self.guild.get_member(self.author.id) is None else None
        )
        self.interaction = None

    async def send(self, content, **kwargs):
        return await self.interaction.followup.send(content, ephemeral=True, wait=True, **kwargs)


class _Menu(discord.ui.View):
    def __init__(self, assistant, ctx):
        super().__init__(timeout=_LIFETIME)
        self.assistant = assistant
        self.ctx = ctx
        self.deadline = time.monotonic() + _LIFETIME
        self.reply = None

    def text_action(self, ctx, text, scope, target, question):
        if (
            self.reply is None
            or self.ctx.guild is not None
            or ctx.channel.id != self.ctx.channel.id
            or self.is_finished()
            or time.monotonic() >= self.deadline
        ):
            return None
        action = self.reply(ctx, text, scope, target, question)
        if action is None:
            return None

        async def respond():
            if (
                self.assistant.menus.get(ctx.author.id) is not self
                or self.is_finished()
                or time.monotonic() >= self.deadline
            ):
                raise SettingsError(_EXPIRED)
            await action()

        return respond

    async def on_timeout(self):
        if self.assistant.menus.get(self.ctx.author.id) is self:
            self.assistant._close_menu(self.ctx.author.id)

    def add(self, item, action):
        async def clicked(interaction):
            if (
                interaction.guild_id != getattr(self.ctx.guild, "id", None)
                or interaction.channel_id != self.ctx.channel.id
                or interaction.client is not self.assistant.bot
                or interaction.user.id != self.ctx.author.id
                or self.is_finished()
                or time.monotonic() >= self.deadline
                or self.assistant.menus.get(self.ctx.author.id) is not self
            ):
                return await interaction.response.send_message(_EXPIRED, ephemeral=True)
            # 중복 클릭은 막되, Discord 응답을 기다리는 동안 철회된 메뉴도 식별한다.
            user_id = self.ctx.author.id
            self.stop()

            async def run_current():
                if (
                    self.assistant.menus.get(user_id) is not self
                    or time.monotonic() >= self.deadline
                ):
                    raise SettingsError(_EXPIRED)
                await action()

            try:
                await interaction.response.edit_message(view=None)
                if isinstance(self.ctx, _ChannelRequest):
                    self.ctx.interaction = interaction
                await self.assistant.run(self.ctx, run_current)
            finally:
                if self.assistant.menus.get(user_id) is self:
                    self.assistant._close_menu(user_id)

        item.callback = clicked
        self.add_item(item)

    def button(self, label, action, style=discord.ButtonStyle.primary):
        self.add(discord.ui.Button(label=label, style=style), action)


class OwnerAssistant:
    def __init__(self, cog):
        self.cog = cog
        self.bot = cog.bot
        self.tools = {tool.key: tool for tool in TOOLS}
        if len(self.tools) != len(TOOLS) or self.tools.keys() & {
            "help",
            "unclear",
            "guilds",
            "status",
            "explain",
            "needs_value",
            "choose_effort",
            "output_scope",
            *dm_dialogue.PARTS,
        }:
            raise ValueError("설정 도구 이름이 중복됩니다.")
        self.menus = {}
        self._recent_settings = {}
        self._lock = asyncio.Lock()
        self._auto_blocked = set()
        self._reply = None
        self._dm_hash_key = secrets.token_bytes(16)
        self._seen_dms = deque(maxlen=128)

    def _close_menu(self, user_id):
        if menu := self.menus.pop(user_id, None):
            menu.stop()

    def _clear_recent(self, user_id):
        if read := self._recent_settings.pop(user_id, None):
            read.expiry.cancel()

    def _recent(self, ctx):
        if ctx.guild is None and (read := self._recent_settings.get(ctx.author.id)):
            if asyncio.get_running_loop().time() < read.expiry.when():
                return read

    def forget(self, user_id=None):
        for uid in (
            self.menus.keys() | self._recent_settings.keys() if user_id is None else (user_id,)
        ):
            self._close_menu(uid)
            self._clear_recent(uid)

    async def drain(self):
        async with self._lock:
            self.forget()

    async def _owner(self, ctx):
        if isinstance(ctx, _ChannelRequest):
            if not await self.cog._text._permitted(ctx.message, ctx.uncached_author):
                return False
            if ctx.role is not None and not _dedicated_role(self.bot, ctx.guild, ctx.role):
                return False
        return (
            await self.bot.is_owner(ctx.author)
            and not self.cog._closing
            and self.bot.get_cog("VoiceChat") is self.cog
            and self.cog.voicechat.is_enabled(ctx.guild)
        )

    async def _auto_enabled(self, ctx):
        if ctx.guild is not None or ctx.author.id in self._auto_blocked:
            return False
        bot_id = getattr(self.bot.user, "id", None)
        saved = await self.cog.config.user_from_id(ctx.author.id).owner_dm_ai()
        return (
            type(saved) is int
            and 0 < saved < 2**64
            and saved == bot_id
            and ctx.author.id not in self._auto_blocked
        )

    async def _auto_setting(self, ctx, mode):
        from .voicechat import _finish_before_cancellation

        user_id = ctx.author.id
        group = self.cog.config.user_from_id(user_id)
        if mode == "off":
            self.forget(user_id)
            async with group.get_lock():
                await _finish_before_cancellation(group.owner_dm_ai.clear())
            return await self._send(ctx, "이 봇에 보내는 내 DM의 자동 해석을 껐어요.")
        if await self._auto_enabled(ctx):
            return await self._send(ctx, "DM 자동 해석이 켜져 있어요. ‘DM 자동 해석 꺼줘’로 끌 수 있어요.")
        if mode != "on":
            return await self._send(ctx, "DM 자동 해석이 꺼져 있어요. ‘DM 자동 해석 켜줘’로 켤 수 있어요.")
        bot_id = getattr(self.bot.user, "id", None)

        async def enable():
            async with group.get_lock():
                if (
                    not await self._owner(ctx)
                    or not bot_id
                    or self.bot.user.id != bot_id
                    or self.menus.get(user_id) is not menu
                ):
                    raise SettingsError(_EXPIRED)
                self._auto_blocked.add(user_id)
                await _finish_before_cancellation(group.owner_dm_ai.set(bot_id))
                if self.menus.get(user_id) is not menu:
                    await _finish_before_cancellation(group.owner_dm_ai.clear())
                    raise SettingsError(_EXPIRED)
                self._auto_blocked.discard(user_id)
            await self._send(ctx, "이 봇에 보내는 내 DM의 자동 해석을 켰어요.")

        menu = _Menu(self, ctx)
        menu.button("적용", enable, discord.ButtonStyle.success)
        await self._send(ctx, _AUTO_NOTICE, menu)

    @asynccontextmanager
    async def _progress_session(self):
        # 잠금 안에서 현재 요청만 진행 메시지를 사용한다. 취소되면 남은 표시도 지운다.
        try:
            yield
        finally:
            reply, self._reply = self._reply, None
            if reply is not None:
                try:
                    await reply.stop()
                finally:
                    if reply.posted is not None:
                        await _delete_invalid_reply(reply.posted)

    def _progress(self, ctx, stage, permitted=None):
        if self._reply is None:
            self._reply = _MentionReply(
                ctx, permitted or partial(self._owner, ctx), suppress_embeds=True
            )
        self._reply.progress(stage)

    async def _send(self, ctx, text, menu=None):
        reply = self._reply
        if reply is not None:
            await reply.stop()
        permitted = reply.permitted if reply is not None else partial(self._owner, ctx)
        pages = list(pagify(_safe(text), page_length=1900))
        for index, page in enumerate(pages):
            if not await permitted():
                return
            options = {}
            if menu and index == len(pages) - 1:
                self._close_menu(ctx.author.id)
                self.menus[ctx.author.id] = menu
                menu.button(
                    "취소", partial(self._send, ctx, "취소했어요."), discord.ButtonStyle.secondary
                )
                options["view"] = menu
            try:
                if reply is not None:
                    await reply.write(page, **options)
                    if not await permitted():
                        if options:
                            self.forget(ctx.author.id)
                        return
                    reply.posted = None
                else:
                    await ctx.send(
                        page,
                        allowed_mentions=discord.AllowedMentions.none(),
                        suppress_embeds=True,
                        **options,
                    )
            except BaseException:
                if options:
                    self.forget(ctx.author.id)
                raise
        return True

    async def run(self, ctx, action):
        async with self._lock, self._progress_session():
            if not await self._owner(ctx):
                return
            try:
                await action()
                return
            except (SettingsError, BudgetError) as exc:
                message = str(exc)
            except commands.CheckFailure:
                message = _EXPIRED
            except discord.Forbidden:
                message = "Discord에서 거부했어요. 대상 서버에서 봇의 권한을 확인해 주세요."
            except ServiceError as exc:
                log.warning("소유자 설정 도구 응답 실패 (%s)", exc.code)
                message = {
                    "budget": (
                        f"{exc}\nGPT 호출 없이 ‘이번 달 사용량 알려줘’로 확인할 수 있어요. "
                        "횟수 제한을 풀려면 ‘월 GPT 요청 한도를 무제한으로 설정해줘’라고 보내 주세요."
                    ),
                    "output_limit": (
                        "AI가 해석을 끝내기 전에 출력 한도에 도달했어요. 요청을 나누거나 "
                        "DM에서 ‘DM 설정 해석 출력 한도 알려줘’로 한도를 확인해 주세요."
                    ),
                    "timeout": "AI 응답 시간이 초과됐어요. 잠시 후 다시 요청해 주세요.",
                    "rate_limit": "AI 서비스의 요청 한도에 도달했어요. 잠시 후 다시 요청해 주세요.",
                }.get(exc.code, "AI 해석 결과를 확인할 수 없어요. 잠시 후 다시 요청해 주세요.")
            except Exception as exc:
                log.warning("소유자 설정 처리 실패 (%s)", type(exc).__name__)
                message = "처리를 마치지 못했어요. 현재 설정을 다시 확인해 주세요."
            with suppress(discord.HTTPException):
                await self._send(ctx, message)

    async def handle(self, ctx):
        message = ctx.message
        if (
            message.author.bot
            or message.webhook_id is not None
            or message.type not in (discord.MessageType.default, discord.MessageType.reply)
            or ctx.command
            or not await self.bot.is_owner(message.author)
        ):
            return False
        if message.guild is None:
            if (
                not isinstance(message.channel, discord.DMChannel)
                or ctx.prefix
                or message.attachments
            ):
                return False
            text = message.content.strip()
            request = ctx
        else:
            addressed = _question(message, settings=True)
            if addressed is None:
                return False
            text, role = addressed
            request = _ChannelRequest(message, role)
        if not text or len(text) > 2000:
            return False
        dm = message.guild is None
        if dm:
            # 재연결 후 재전달된 DM은 다시 처리하지 않는다. 메시지 ID의 해시만 메모리에 둔다.
            digest = blake2b(
                str(message.id).encode(), key=self._dm_hash_key, digest_size=16
            ).digest()
            if digest in self._seen_dms:
                return True
            self._seen_dms.append(digest)
        if dm and (mode := _AUTO.fullmatch(text)):
            if mode.lastgroup == "off":
                # 대기 중인 해석이 있다면 실제 송신 직전의 동의 검사에서 즉시 막는다.
                self._auto_blocked.add(ctx.author.id)
                self.forget(ctx.author.id)
            await self.run(ctx, partial(self._auto_setting, ctx, mode.lastgroup))
            return True
        utterance = re.sub(r"^(?:그럼|그러면) +", "", text) if dm else text
        scope, target, question = _scope(utterance)
        # 인증정보 차단의 예외는 허용된 용도와 숫자로 문장 전체를 해석한 오너 DM뿐이다.
        local = re.sub(r"^봇 *설정 +", "", text)
        output = output_limit_intent(local)
        if output is not None:
            scope, target = None, None
        elif scope:
            local = question
            output = output_limit_intent(local)
        recent = self._recent(request)
        length = reply_length_intent(local, in_chat=not dm and local == text)
        linked = None
        if scope is None and recent and recent.key in reply_lengths.KEYS:
            contextual = reply_length_intent(local, recent.key)
            if contextual and contextual != length:
                length, linked = contextual, recent
        if dm and length and not _sensitive(text):
            await self.run(ctx, partial(self._reply_length, request, scope, length, linked))
            return True
        followup = None
        if dm and scope is None and recent and output is None:
            followup = output_limit_followup(local, recent.key)
        if (
            dm
            and not _SECRET.search(text)
            and (output or followup or looks_like_output_limit(text))
        ):

            async def handle_limit():
                if scope not in (None, "global"):
                    return await self._send(request, "출력 한도는 이 봇 전체 설정이에요. 서버 이름을 빼고 요청해 주세요.")
                if followup and recent is not self._recent(request):
                    return await self._send(request, "직전 설정을 다시 확인해 주세요.\n" + output_limits.GUIDE)
                if not (output or followup):
                    # 불완전한 표현에도 실제 한도를 보여 주고, 다음 DM에서 용도와 숫자를 받는다.
                    return await self._preview(request, None, Intent("output_limits"))
                await self._route(request, scope, target, output or followup, local)

            await self.run(ctx, handle_limit)
            return True
        if dm and not _sensitive(text):
            action = self._setting_action(
                request, utterance, scope, target, question, recent, connected=utterance != text
            )
            if not action and scope in (None, "global"):
                action = self._effort_action(request, local, scope, recent)
            if action:
                await self.run(ctx, action)
                return True
        intent = parse_intent(question)
        if dm and intent in (None, Intent("unclear")):
            # '다른 서버에 적용돼?' 속 서버는 조회 대상 서버 이름이 아니다.
            if (
                scope == "name"
                and re.search(r"(?:다른|모든|전체|각|그|같은|어느|모두)$", target)
                and not self._guilds(request, scope, target)
                and explanation_intent(text)
            ):
                scope, target, question = None, None, text
            if explanation := explanation_intent(question):
                intent = explanation
        if scope == "global" and is_unqualified_effort(question):
            global_intent = parse_intent("채팅 " + question)
            if global_intent and global_intent.key == "chat_effort":
                intent = global_intent
        unclear = intent is None or intent.key == "unclear"
        secret = _SECRET.search(text)
        auto = dm and unclear and await self._auto_enabled(request)
        if (
            intent is None
            and not secret
            and not auto
            and not output
            and not length
            and not looks_like_setting(question)
        ):
            dm_question = dm and re.search(r"(?:[?？]|줘요?|고 *싶어(?:요)?|궁금해(?:요)?)[.!~]*$", question)
            if not dm_question and not any(
                t.trigger and t.trigger(question) for t in self.tools.values()
            ):
                return False
        if message.attachments or not await self._owner(request):
            return True
        if not dm and length and not secret:
            action = partial(self._send, request, "답변 길이는 이 봇에 DM으로 요청해 주세요.")
        elif not dm and output and not secret:
            action = partial(self._send, request, "출력 한도는 이 봇에 DM으로 요청해 주세요.")
        elif secret or re.search(r"토큰|token", question, re.I) or (unclear and _sensitive(text)):
            action = partial(self._send, request, "인증 정보는 설정 도우미에서 다룰 수 없어요.")
        elif (
            unclear
            and is_chat_model_request(question)
            and not is_chat_effort_request(question)
            and re.search(r"바꿔|설정해|변경|높여|낮춰", question)
        ):
            action = partial(
                self._send,
                request,
                "일반 채팅 모델은 조회만 할 수 있어요. 추론 수준은 ‘채팅 추론 수준을 높음으로 바꿔줘’처럼 요청하세요.",
            )
        elif unclear:
            action = partial(self._offer_ai, request, scope, target, question, auto=auto)
        else:
            action = partial(self._route, request, scope, target, intent, question)
        if message.guild is None:
            await self.run(ctx, action)
        else:
            # 일반 메시지에는 비공개로 답할 수 없어 버튼 상호작용을 먼저 연다.
            menu = _Menu(self, request)
            menu.button("설정 열기", action)
            self.forget(ctx.author.id)
            self.menus[ctx.author.id] = menu
            try:
                await ctx.send("요청한 사람만 2분 안에 열 수 있어요.", view=menu, delete_after=_LIFETIME)
            except BaseException:
                await menu.on_timeout()
                raise
        return True

    def _setting_action(self, ctx, text, scope, target, question, recent, *, connected):
        menu = self.menus.get(ctx.author.id)
        if text in ("취소", "취소해줘", "그만") and (menu or recent):

            async def cancel():
                self.forget(ctx.author.id)
                await self._send(ctx, "취소했어요.")

            return cancel
        if menu and (action := menu.text_action(ctx, text, scope, target, question)):
            return action

        # '그럼 서버 123은?'처럼 범위만 되물으면 같은 항목을 조회한다.
        if recent and re.fullmatch(
            r"(?:서버 *(?:ID *)?[0-9]{1,20}|.{1,102} *서버|전역|봇 *기본값)(?:은|는)[?？]", text, re.I
        ):
            new_scope, new_target, _ = _scope(text[:-2] + " 현재 값은?")
            if new_scope in ("id", "global") or (
                new_scope == "name" and self._guilds(ctx, new_scope, new_target)
            ):
                scope, target, question = new_scope, new_target, "현재 값은?"

        # '한도'처럼 여러 설정에 걸치는 말은 명시한 용도가 없을 때만 직전 항목에 연결한다.
        direct = parse_intent(question)
        explicit = (
            direct if direct and direct.key != "unclear" else missing_setting_value(question)
        )
        reference = (
            dm_dialogue.reference(question, recent.key)
            if recent and (scope != "global" or question == "현재 값은?")
            else None
        )
        if reference is None and (limit := dm_dialogue.ambiguous_limit(question, scope)):
            explicit = limit
        intent = reference or explicit or (recent and setting_followup(question, recent.key))
        if intent is None:
            return None
        key = dm_dialogue.subject(intent)
        tool = self.tools.get(key)
        if not tool or (
            not reference and key in ("chat_model", "chat_effort", "available_models")
        ):
            return None
        if not reference and explicit and key == "effort" and is_unqualified_effort(question):
            return None

        linked = bool(reference) or not explicit
        if recent and tool.guild_command:
            same_server = (
                scope == "name" and target in ("그", "같은") and not self._guilds(ctx, scope, target)
            )
            reuse = scope is None and (
                linked or connected or (recent.read and recent.key in (key, "status"))
            )
            if same_server or reuse:
                if recent.guild_id is not None:
                    scope, target, linked = "id", str(recent.guild_id), True
                elif (
                    reuse and tool.global_command and recent.key == key and recent.read is not None
                ):
                    scope, target, linked = "global", None, True
        if not linked and explicit == direct:
            return None

        async def proceed():
            if linked and recent is not self._recent(ctx):
                raise SettingsError("앞서 확인한 설정이 만료됐어요. 설정 이름과 범위를 다시 알려 주세요.")
            if self._tool(key) is not tool:
                raise SettingsError(_EXPIRED)
            await self._route(ctx, scope, target, intent, question)

        return proceed

    def _effort_action(self, ctx, question, scope, recent):
        intent = chat_effort_intent(question, recent=True)
        if intent is None:
            return None
        explicit = chat_effort_intent(question, recent=False) or (
            scope == "global" and is_unqualified_effort(question)
        )
        if not explicit and not (recent and recent.key in ("chat_model", "chat_effort")):
            if is_unqualified_effort(question) or intent.value in (
                "low",
                "medium",
                "high",
                "xhigh",
                "max",
            ):
                return partial(self._send, ctx, _EFFORT_SCOPE)
            return None

        async def handle_effort():
            # 잠금을 기다리는 사이 만료되거나 다른 설정으로 바뀐 문맥은 쓰지 않는다.
            if not explicit and recent is not self._recent(ctx):
                return await self._send(ctx, _EFFORT_SCOPE)
            if intent.key == "choose_effort":
                return await self._ask_effort(ctx, intent.value)
            return await self._preview(ctx, None, intent)

        return handle_effort

    def _guilds(self, ctx, scope, target):
        if scope == "global":
            return []
        if scope == "id":
            return [g for g in self.bot.guilds if str(g.id) == target]
        if scope == "name":
            return [g for g in self.bot.guilds if g.name == target]
        return [ctx.guild] if ctx.guild else self.bot.guilds

    async def _offers(self, ctx, scope, target):
        guilds = [
            g
            for g in self._guilds(ctx, scope, target)
            if not g.unavailable
            and self.cog.voicechat.is_enabled(g)
            and not await self.bot.cog_disabled_in_guild(self.cog, g)
        ]
        offers = {}
        for tool in self.tools.values():
            if not tool.ai or (
                ctx.guild is not None
                and (tool.key == "output_limits" or tool.key in reply_lengths.KEYS)
            ):
                continue
            global_scope = scope == "global" or (
                scope is None and (not ctx.guild or not tool.guild_command)
            )
            if global_scope and self._enabled(tool.global_command, None):
                offers[tool.key] = tool
            elif tool.guild_command and any(
                self._enabled(tool.guild_command, g) or self._enabled(tool.off_command, g)
                for g in guilds
            ):
                offers[tool.key] = tool
        return offers

    async def _reply_length(self, ctx, scope, intent, recent):
        if scope not in (None, "global"):
            return await self._send(ctx, "답변 길이는 이 봇 전체 설정이에요. 서버 이름을 빼고 요청해 주세요.")
        if recent and recent is not self._recent(ctx):
            return await self._send(ctx, "‘답변 길이 알려줘’로 직전 설정을 다시 확인해 주세요.")
        if intent.key != "reply_lengths" or intent.value is None:
            return await self._route(ctx, scope, None, intent)

        def reply(request, text, new_scope, new_target, question):
            if new_scope is not None:
                return None
            name = re.sub(r"(?:이?요|으?로(?: *해 *줘)?)$", "", text)
            choice = reply_length_intent(f"{name} 길이")
            if choice and choice.key in reply_lengths.LABELS and choice.value is None:
                return partial(self._preview, request, None, Intent(choice.key, intent.value))

        menu = _Menu(self, ctx)
        menu.reply = reply
        for key, label in reply_lengths.LABELS.items():
            menu.button(label, partial(self._preview, ctx, None, Intent(key, intent.value)))
        self._clear_recent(ctx.author.id)
        value = "기본값으로" if intent.value == "default" else f"{int(intent.value):,}자로"
        return await self._send(
            ctx,
            f"어느 용도의 답변 길이를 {value} 바꿀까요? ‘음성’처럼 답하거나 버튼을 고르세요. ‘적용’을 눌러야 저장돼요.",
            menu,
        )

    async def _offer_ai(self, ctx, scope, target, question, *, auto=False):
        if len(question) > MAX_TRANSCRIPT_CHARS:
            return await self._send(ctx, "AI로 해석할 문장은 400자 이내로 보내 주세요.")

        recent = self._recent(ctx)

        async def permitted():
            return await self._owner(ctx) and (not auto or await self._auto_enabled(ctx))

        async def interpret():
            if not await permitted():
                return
            self._progress(ctx, "settings", permitted)
            settings = await asyncio.to_thread(read_settings, self.cog.directory, text_only=True)
            engine = await asyncio.to_thread(
                build_engine,
                settings,
                self.cog._http,
                budget=self.cog._budget,
                output_limit=self.cog._output_limit,
            )
            tools = await self._offers(ctx, scope, target)
            if is_chat_model_request(question):
                tools.pop("model", None)
                tools.pop("effort", None)
            if not is_chat_effort_request(question):
                tools.pop("chat_effort", None)
            intent = await engine.interpret_setting(question, tools=tools, can_send=permitted)
            intent = checked_reply_proposal(question, intent)
            key = intent.value if intent.key in ("explain", "needs_value") else intent.key
            if key in tools and self._tool(key) is not tools[key]:
                raise SettingsError("설정 도구가 바뀌었어요. 다시 요청해 주세요.")
            if await permitted():
                self._progress(ctx, "settings_result")
                if intent == Intent("explain") and recent is not self._recent(ctx):
                    return await self._send(ctx, _CLARIFY)
                if (
                    scope is None
                    and recent
                    and recent.read
                    and recent.key == key
                    and recent is self._recent(ctx)
                    and key in tools
                    and tools[key].guild_command
                ):
                    if recent.guild_id is not None:
                        return await self._route(ctx, "id", str(recent.guild_id), intent, question)
                    if tools[key].global_command:
                        return await self._route(ctx, "global", None, intent, question)
                await self._route(ctx, scope, target, intent, question)

        if auto:
            return await interpret()
        menu = _Menu(self, ctx)
        menu.button("AI로 해석", interpret)
        if ctx.guild is None:
            menu.button("자동 해석 설정", partial(self._auto_setting, ctx, "on"))
        await self._send(
            ctx,
            "어떤 설정을 요청했는지 확실하지 않아요. ‘설정 도움말’을 보거나 아래 문장을 "
            "OpenAI에 보내 해석할 수 있어요. 공유 GPT 요청 한도와 비용이 적용돼요. "
            "비밀정보가 들어 있으면 취소하세요.\n\n" + question,
            menu,
        )

    async def _ask_effort(self, ctx, direction=None):
        key = "chat_effort"
        tool = self._tool(key)
        _, _, snapshot = await self._inspect(None, Intent(key), tool)
        prompt, levels = effort_options(*snapshot, direction)

        async def choose(level):
            _, _, current = await self._inspect(None, Intent(key), tool)
            if current != snapshot:
                raise SettingsError("채팅 모델이나 추론 수준이 바뀌었어요. 다시 요청해 주세요.")
            await self._preview(ctx, None, Intent(key, level))

        menu = None
        if levels:
            menu = _Menu(self, ctx)
            for level in levels:
                menu.button("기본값" if level == "default" else level, partial(choose, level))
        return await self._reply_about(ctx, None, key, partial(self._send, ctx, prompt, menu))

    async def _ask_dm_value(self, ctx, scope, target, tool, part):
        if not tool.guild_command:
            if scope not in (None, "global"):
                raise SettingsError("서버별로 지정할 수 없는 설정이에요. 서버 이름을 빼고 다시 요청해 주세요.")
            await self._check(None, Intent(tool.key), tool)
        elif (await self._offers(ctx, scope, target)).get(tool.key) is not tool:
            raise SettingsError("이 범위에서 변경할 수 없는 설정이에요.")
        if tool.key == "chat_effort":
            return await self._ask_effort(ctx)
        if not tool.apply and tool.key not in ("character", "usage"):
            raise SettingsError("조회만 할 수 있는 설정이에요.")
        prompt, choices = dm_dialogue.value_prompt(tool, part)
        if scope in ("name", "id"):
            matches = self._guilds(ctx, scope, target)
            if len(matches) == 1:
                scope, target = "id", str(matches[0].id)
                prompt = f"{guild_name(matches[0])}\n{prompt}"

        async def choose(request, intent, new_scope=scope, new_target=target):
            if self._tool(tool.key) is not tool:
                raise SettingsError(_EXPIRED)
            await self._route(request, new_scope, new_target, intent, tool.label)

        def reply(request, text, new_scope, new_target, question):
            intent = dm_dialogue.value_reply(tool, part, choices, question)
            if intent is None:
                direct = parse_intent(question)
                if direct and direct.key == tool.key and direct.value is not None:
                    intent = direct
            if intent is not None:
                if new_scope is None:
                    return partial(choose, request, intent)
                return partial(choose, request, intent, new_scope, new_target)
            if (
                new_scope is None
                and not direct
                and not looks_like_setting(question)
                and re.fullmatch(r"[\w.-]{1,32}", question)
            ):
                return partial(self._send, request, prompt)

        menu = _Menu(self, ctx)
        menu.reply = reply
        for label, intent in choices.items():
            menu.button(label, partial(choose, ctx, intent))
        self._clear_recent(ctx.author.id)
        return await self._send(ctx, prompt, menu)

    async def _ask_value(self, ctx, scope, target, key, part=None):
        tool = self._tool(key)
        if scope == "global" and not tool.global_command:
            raise SettingsError("서버별 설정이에요. 서버를 지정해 주세요.")
        if ctx.guild is None:
            return await self._ask_dm_value(ctx, scope, target, tool, part)
        if tool.apply is None or (await self._offers(ctx, scope, target)).get(key) is not tool:
            raise SettingsError("이 범위에서 변경할 수 없는 설정이에요.")
        if not tool.choices:
            return await self._send(ctx, f"‘{tool.label}’에 어떤 값을 쓸까요? 설정 이름과 새 값을 함께 보내 주세요.")

        async def choose(value):
            if self._tool(key) is not tool:
                raise SettingsError("설정 도구가 바뀌었어요. 다시 요청해 주세요.")
            await self._route(ctx, scope, target, Intent(key, value))

        menu = _Menu(self, ctx)
        for label, value in tool.choices:
            menu.button(label, partial(choose, value))
        self._clear_recent(ctx.author.id)
        return await self._send(ctx, f"‘{tool.label}’에 어떤 값을 쓸까요?\n{tool.note}", menu)

    async def _route(self, ctx, scope, target, intent, question=""):
        if intent.key in dm_dialogue.PARTS:
            return await self._ask_value(ctx, scope, target, dm_dialogue.subject(intent), intent)
        if intent.key == "output_scope":
            value = output_limits.parse_limit(intent.value)
            label = "기본값" if value is None else f"{value:,}토큰"

            def reply(request, text, new_scope, new_target, question):
                if new_scope is not None:
                    return None
                # 용도 이름만 답했을 때만 직전 숫자를 쓴다. 질문과 새 요청은 가로채지 않는다.
                name = re.sub(r"(?:이?요|으?로(?: *해 *줘)?)$", "", text)
                choice = output_limit_intent(f"{name} 출력 한도")
                if choice and choice.key in output_limits.LABELS and choice.value is None:
                    return partial(self._preview, request, None, Intent(choice.key, intent.value))

            menu = _Menu(self, ctx)
            menu.reply = reply
            for key, purpose in output_limits.LABELS.items():
                menu.button(purpose, partial(self._preview, ctx, None, Intent(key, intent.value)))
            self._clear_recent(ctx.author.id)
            return await self._send(
                ctx,
                f"어느 용도의 출력 한도를 {label}으로 바꿀까요? " "버튼을 누르거나 ‘채팅’처럼 용도만 보내 주세요. ‘적용’을 눌러야 저장돼요.",
                menu,
            )
        if intent.key == "needs_value":
            return await self._ask_value(ctx, scope, target, intent.value)
        if intent.key == "explain":
            return await self._explain(ctx, scope, target, intent.value, question)
        if (
            ctx.guild is None
            and scope is None
            and intent.key == "effort"
            and intent.value is not None
            and not re.search(r"요약|검색|공지", question)
        ):
            return await self._send(ctx, _EFFORT_SCOPE)
        # 범위를 생략한 후속 조회에만 직전 요약 서버를 사용한다. 변경 대상은 추측하지 않는다.
        if (
            intent.value is None
            and intent.key in ("effort", "chat_model")
            and is_unqualified_effort(question)
            and (scope == "global" or (scope is None and ctx.guild is None))
        ):
            read = self._recent(ctx) if scope is None else None
            if read and read.guild_id and read.key in ("model", "effort", "status"):
                scope, target = "id", str(read.guild_id)
                intent = Intent("model" if intent.key == "chat_model" else "effort")
            else:
                intent = Intent("chat_model")
        key = intent.key
        if key == "unclear":
            return await self._send(ctx, "AI로도 요청을 해석하지 못했어요. " + _CLARIFY)
        if key == "help":
            help_text = _HELP
            if self.bot.get_command("voicechat lookup"):
                help_text += (
                    "\n• 웹 검색 켜줘 / 공식 공지 조회 꺼줘 / 검색 엔진을 SearXNG로 바꿔줘"
                    "\n• 요약 모델 알려줘 / 요약 추론 수준을 높음으로 바꿔줘 / 일일 조회 한도를 15회로 바꿔줘"
                )
            return await self._send(ctx, help_text)
        if key == "guilds":
            names = "\n".join(guild_name(g) for g in self.bot.guilds)
            return await self._send(ctx, names or "참여한 서버가 없어요.")
        tool = None if key == "status" else self._tool(key)
        if tool and not tool.guild_command:
            if scope not in (None, "global"):
                raise SettingsError("서버별로 지정할 수 없는 설정이에요. 서버 이름을 빼고 다시 요청해 주세요.")
            return await self._preview(ctx, None, intent)
        supports_global = tool is None or bool(tool.global_command)
        if ctx.guild is not None and scope in (None, "guild"):
            return await self._preview(ctx, ctx.guild, intent)
        if scope == "global" or (key == "status" and scope is None):
            if not supports_global:
                raise SettingsError("서버별 설정이에요. 서버를 지정해 주세요.")
            return await self._preview(ctx, None, intent)

        options = {str(g.id): g for g in self._guilds(ctx, scope, target)}
        if scope is None and supports_global:
            options = {"global": None, **options}
        if not options:
            raise SettingsError("대상 서버가 없어요. ‘서버 목록 보여줘’로 이름이나 ID를 확인해 주세요.")
        if len(options) == 1:
            return await self._preview(ctx, next(iter(options.values())), intent)
        if len(options) > 25 and ctx.guild is not None:
            raise SettingsError("문장 앞에 ‘전역’, ‘별빛 서버에서’ 또는 ‘서버 123456789’처럼 범위를 지정해 주세요.")
        menu = _Menu(self, ctx)

        async def choose(reply_ctx, ref):
            if tool and self._tool(key) is not tool:
                raise SettingsError("설정 도구가 바뀌었어요. 다시 요청해 주세요.")
            if ref not in options:
                return await self._send(reply_ctx, "선택할 수 있는 범위가 아니에요. 서버 이름이나 ID를 확인해 주세요.")
            await self._preview(reply_ctx, options[ref], intent)

        if len(options) <= 25:
            select = discord.ui.Select(
                placeholder="적용 범위 선택",
                options=[
                    discord.SelectOption(
                        label=repr(g.name)[:96] if g else "봇 기본값",
                        description=f"서버 ID {g.id}" if g else "서버별 설정이 없을 때 적용",
                        value=ref,
                    )
                    for ref, g in options.items()
                ],
            )
            menu.add(select, lambda: choose(ctx, select.values[0]))

        def reply(reply_ctx, text, scope, target, question):
            if re.fullmatch(r"(?:전역|봇 *기본값)(?:으?로(?: *해 *줘)?)?", text):
                return partial(choose, reply_ctx, "global")
            if match := re.fullmatch(
                r"(?:서버 *)?(?:ID *)?([0-9]{1,20})(?:으?로(?: *해 *줘)?)?", text, re.I
            ):
                return partial(choose, reply_ctx, match[1])
            # 설정 이름을 다시 명시했다면 대기 중인 메뉴가 새 요청을 가로채지 않는다.
            if (
                scope in ("global", "name", "id")
                or parse_intent(question)
                or looks_like_setting(question)
            ):
                return None
            names = {text, text.removesuffix("서버").rstrip()}
            if scope == "guild":
                names.add(question)
            matches = [ref for ref, g in options.items() if g and g.name in names]
            if len(matches) == 1:
                return partial(choose, reply_ctx, matches[0])
            if matches:
                return partial(self._send, reply_ctx, "같은 이름의 서버가 여러 개예요. 서버 ID를 보내 주세요.")
            return None

        self._clear_recent(ctx.author.id)
        prompt = "어느 범위의 설정을 볼까요?"
        if key == "provider" and intent.value is not None:
            label = next(label for label, value in tool.choices if value == intent.value)
            prompt = f"어느 서버에서 {label} 검색을 쓸까요?"
        if ctx.guild is None:
            menu.reply = reply
            prompt += "\n" + ("목록에서 고르거나 " if len(options) <= 25 else "")
            prompt += "2분 안에 서버 이름이나 ID를 보내 주세요."
            if "global" in options:
                prompt += " 봇 기본값을 선택하려면 ‘전역’이라고 해 주세요."
        await self._send(ctx, prompt + " 선택만으로는 바뀌지 않아요.", menu)

    def _enabled(self, name, guild):
        cmd = self.bot.get_command(name) if name else None
        return cmd is not None and all(c.is_enabled(guild) for c in (cmd, *cmd.parents))

    def _tool(self, key):
        tool = self.tools.get(key)
        if tool is None:
            raise SettingsError("이 설정 도구를 사용할 수 없어요.")
        return tool

    async def _check(self, guild, intent, tool):
        if guild is not None and (
            self.bot.get_guild(guild.id) is not guild
            or guild.unavailable
            or await self.bot.cog_disabled_in_guild(self.cog, guild)
            or not self.cog.voicechat.is_enabled(guild)
        ):
            raise SettingsError("이 서버에서 설정 도우미를 사용할 수 없어요.")
        if self._tool(intent.key) is not tool:
            raise SettingsError("설정 도구가 바뀌었어요. 새로 요청해 주세요.")
        name = tool.guild_command if guild else tool.global_command
        if not name or (intent.value is not None and tool.apply is None):
            raise SettingsError("이 범위에서 지원하지 않는 요청이에요.")
        if tool.off_command and intent.value == "off":
            name = tool.off_command
        if name == "voicechat lookup" and not self.bot.get_command(name):
            raise SettingsError("아직 이 봇에서 정보 조회 기능을 사용할 수 없어요.")
        if not self._enabled(name, guild):
            raise SettingsError("이 설정의 명령이 비활성화돼 있어요.")

    async def _inspect(self, guild, intent, tool):
        await self._check(guild, intent, tool)
        if intent.value and _SECRET.search(intent.value):
            raise SettingsError("인증 정보는 설정 도우미에서 다룰 수 없어요.")
        return await tool.inspect(self.cog, guild, intent)

    async def _explain(self, ctx, scope, target, key, question):
        recent = self._recent(ctx)
        summary = recent and recent.guild_id and recent.key in ("model", "effort", "status")
        if key is None:
            level = re.match(
                r"(?i)^(?:그럼 *)?(?:low|medium|high|xhigh|max|none)(?![a-z])", question
            )
            if level and not (
                recent
                and recent.key
                in ("chat_model", "chat_effort", "available_models", "model", "effort")
            ):
                # 문맥이 만료됐으면 특정 설정을 추측하지 않고 두 범위의 차이만 설명한다.
                offered = await self._offers(ctx, scope, target)
                if "chat_model" in offered and "effort" in offered:
                    return await self._send(
                        ctx,
                        "일반 채팅 추론 수준이라면 이 봇이 답하는 모든 서버와 채널에 적용돼요.\n"
                        "공지·검색 요약 추론 수준이라면 선택한 서버의 요약에만 적용돼요.\n"
                        "수준을 높이면 응답이 느려지거나 비용이 늘 수 있어요.\n"
                        "다른 봇과 음성 대화는 그대로예요. 설정을 바꾸지는 않았어요.",
                    )
                return await self._send(ctx, _CLARIFY)
            if is_unqualified_effort(question):
                server = scope not in (None, "global") or (scope is None and summary)
                key = "effort" if server else "chat_effort"
            elif recent and recent.key != "status":
                key = recent.key
            else:
                return await self._send(ctx, _CLARIFY)
        tool = self._tool(key)
        guild = None
        if tool.guild_command and scope != "global":
            if scope in ("name", "id"):
                matches = self._guilds(ctx, scope, target)
                if len(matches) != 1:
                    raise SettingsError("서버를 구분할 수 없어요. 서버 ID를 적어 주세요.")
                guild = matches[0]
            elif ctx.guild:
                guild = ctx.guild
            elif (
                recent
                and recent.guild_id
                and (key == recent.key or (key in ("model", "effort") and summary))
            ):
                guild = self.bot.get_guild(recent.guild_id)
                if guild is None:
                    raise SettingsError("이 서버에서 설정 도우미를 사용할 수 없어요.")
        if guild is None and not tool.global_command:
            # 특정 서버를 고르지 않고도 일반적인 적용 범위를 설명할 수 있다.
            if key not in await self._offers(ctx, None, None):
                raise SettingsError("이 설정 도구를 사용할 수 없어요.")
        else:
            await self._check(guild, Intent(key), tool)
        answer = partial(self._send, ctx, await explain_setting(self.cog, tool, guild, question))
        return await self._reply_about(ctx, guild, key, answer)

    async def _preview(self, ctx, guild, intent):
        return await self._reply_about(
            ctx,
            guild,
            intent.key,
            partial(self._preview_setting, ctx, guild, intent),
            read=intent.value is None,
        )

    async def _reply_about(self, ctx, guild, key, answer, *, read=None):
        uid = ctx.author.id
        menu = self.menus.get(uid)
        self._clear_recent(uid)
        if ctx.guild is not None:
            return await answer()

        # 응답 중 삭제 요청이 들어와도 문맥을 복원하지 않는다. 원문과 설정값은 보관하지 않는다.
        timer = asyncio.get_running_loop().call_later(_READ_TTL, self._clear_recent, uid)
        self._recent_settings[uid] = _RecentSetting(key, guild.id if guild else None, timer, read)
        sent = False
        try:
            sent = await answer()
            if menu and menu.reply is not None and self.menus.get(uid) is menu:
                self._close_menu(uid)
        finally:
            if not sent:
                self._clear_recent(uid)

    async def _preview_setting(self, ctx, guild, intent):
        key = intent.key
        scope = "서버 " + guild_name(guild) if guild else "이 봇 전체"
        if key == "status":
            lines = [scope]
            has_summary = False
            for tool in self.tools.values():
                if ctx.guild is not None and tool.key in ("output_limits", "reply_lengths"):
                    continue
                name = tool.guild_command if guild else tool.global_command
                if not tool.overview or not name or not self.bot.get_command(name):
                    continue
                try:
                    current, _, _ = await self._inspect(guild, Intent(tool.key), tool)
                    if tool.key == "model":
                        has_summary = True
                except SettingsError:
                    current = "사용 불가"
                lines.append(f"{tool.label} · {current}")
            lines.append("다른 설정은 ‘설정 도움말’로 확인하세요.")
            return await self._send(ctx, "\n".join(lines)) and has_summary

        tool = self._tool(key)
        if not guild and tool.guild_command:
            scope = "봇 기본값 (서버별 설정 우선)"
        if key == "available_models":
            self._progress(ctx, "models")
        before, after, snapshot = await self._inspect(guild, intent, tool)
        if key in ("usage", "limit", "usd"):
            scope = "같은 예산 그룹의 모든 봇"
        title = f"{scope} · {tool.label}"
        if intent.value is None or after is None:
            if key == "reply_lengths":
                before += (
                    f"\n{tool.note}\n어느 용도의 답변을 최대 몇 자로 할까요? "
                    "2분 안에 ‘채팅은 800자로’ 또는 ‘검색 요약은 기본값으로’처럼 보내 주세요."
                )
            elif key in reply_lengths.DEFAULTS:
                before += (
                    f"\n{tool.note}\n최대 몇 자로 할까요? 2분 안에 글자 수"
                    f"({reply_lengths.length_range(key)})나 ‘기본값으로 돌려줘’를 보내 주세요."
                )
            elif key == "output_limits":
                before += (
                    "\n한도에는 추론도 포함돼요. OpenAI 웹 검색은 요약과 같은 한도를 써요.\n"
                    f"바꾸려면 2분 안에 ‘채팅은 8192로 올려줘’처럼 용도와 새 값({output_limits.RANGE})을 보내 주세요. "
                    "‘음성은 기본값으로 돌려줘’처럼 초기화할 수도 있어요."
                )
            elif key in output_limits.DEFAULTS:
                before += (
                    f"\n{tool.note}\n바꾸려면 2분 안에 새 값({output_limits.RANGE})이나 "
                    "‘기본값으로 돌려줘’를 보내 주세요."
                )
            return await self._send(ctx, f"{title}\n{before}")
        menu = _Menu(self, ctx)
        menu.button(
            "적용",
            partial(self._confirm, ctx, guild, intent, tool, snapshot),
            discord.ButtonStyle.success,
        )
        note = tool.note
        if key == "chat_effort":
            note += "\n" + await chat_cost(self.cog)
        if key == "provider" and not snapshot["web"]:
            note += "\n이 서버는 웹 검색이 꺼져 있어요. 사용하려면 별도로 ‘웹 검색 켜줘’를 요청하세요."
        return await self._send(
            ctx, f"{title}\n현재 값\n{before}\n\n변경 후\n{after}\n\n{note}\n2분 안에 적용할까요?", menu
        )

    async def _confirm(self, ctx, guild, intent, tool, snapshot):
        from .voicechat import _finish_before_cancellation

        _, _, latest = await self._inspect(guild, intent, tool)
        if latest != snapshot:
            raise SettingsError("확인하는 동안 설정이 바뀌었어요. 현재 값을 보고 다시 요청해 주세요.")
        await _finish_before_cancellation(self._apply(ctx, guild, intent, tool, snapshot))

    async def _apply(self, ctx, guild, intent, tool, snapshot):
        await self._check(guild, intent, tool)
        if not await self._owner(ctx):
            return
        message = await tool.apply(self.cog, ctx, guild, intent, snapshot)
        await self._send(ctx, message)
