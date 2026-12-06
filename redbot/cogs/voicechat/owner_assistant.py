"""소유자의 DM과 서버 멘션에서 설정을 비공개로 조회하고 확인한 변경만 적용한다."""

import asyncio
import logging
import re
import time
from contextlib import suppress
from functools import partial

import discord

from redbot.core import commands
from redbot.core.utils.chat_formatting import pagify

from .admin_intents import Intent, looks_like_setting, parse_intent
from .budget import BudgetError
from .services import MAX_TRANSCRIPT_CHARS, ServiceError
from .setting_tools import TOOLS, guild_name
from .settings import SettingsError, build_engine, read_settings
from .text import _dedicated_role, _question

log = logging.getLogger("red.cogs.voicechat")
_HELP = (
    "설정을 한 번에 하나씩 물어보거나 바꿔 달라고 해 주세요.\n"
    "• 설정 알려줘 / 서버 목록 보여줘 / 성격 보여줘\n"
    "• 앞으로 존댓말로 말해줘 / 성격을 “짧고 친절하게 답해.”로 교체해줘\n"
    "• 전역 접두사를 !로 바꿔줘 / 임베드 꺼줘 / 언어를 한국어로 바꿔줘\n"
    "• 별빛 서버에서 봇 별명을 루비로 바꿔줘 / 대화 허용해줘\n"
    "• 음성 참여 범위를 채널 참여자로 바꿔줘 / 대화 기록을 10분 6쌍으로 바꿔줘\n"
    "• 이번 달 사용량 알려줘 / 월 요청 한도를 500회로 바꿔줘 / 월 예산을 5달러로 설정해줘\n"
    "서버에서 멘션하면 서버별 설정은 그 서버에 적용돼요. ‘서버 123456789 …’처럼 ID도 쓸 수 있어요. "
    "다른 표현으로 요청할 때는 앞에 ‘봇 설정’을 붙여 보세요. "
    "변경은 2분 안에 ‘적용’을 눌러야 저장돼요. 비밀번호나 API 키는 보내지 마세요."
)
_EXPIRED = "이 메뉴를 사용할 수 없어요. 봇 소유자가 새로 요청해 주세요."
_LIFETIME = 120
_SECRET = re.compile(
    r"(?:api|에이피아이|비밀|개인|봇|bot|discord|디스코드|인증|access)[ _-]*(?:key|키|토큰|token)"
    r"|비밀번호|비번|password|인증정보|credentials?|bearer +[\w.-]+"
    r"|sk-[a-z0-9_-]{8,}|mfa\.[\w-]{20,}|[\w-]{20,}\.[\w-]{6}\.[\w-]{25,}|PRIVATE KEY",
    re.I,
)


def _scope(text):
    """서버를 추측하거나 이전 대화에서 가져오지 않는다."""
    text = re.sub(r"^(?:지금|현재) +", "", text)
    match = re.match(r"^(?:전역|봇 *기본값?|봇 *전체)(?:에서|의)? +(.+)$", text)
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
        await self.interaction.followup.send(content, ephemeral=True, **kwargs)


class _Menu(discord.ui.View):
    def __init__(self, assistant, ctx):
        super().__init__(timeout=_LIFETIME)
        self.assistant = assistant
        self.ctx = ctx
        self.deadline = time.monotonic() + _LIFETIME

    async def on_timeout(self):
        if self.assistant.menus.get(self.ctx.author.id) is self:
            self.assistant.forget(self.ctx.author.id)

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
            # 응답을 기다리기 전에 소비해 중복 클릭을 막는다.
            self.assistant.forget(self.ctx.author.id)
            await interaction.response.edit_message(view=None)
            if isinstance(self.ctx, _ChannelRequest):
                self.ctx.interaction = interaction
            await self.assistant.run(self.ctx, action)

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
        }:
            raise ValueError("설정 도구 이름이 중복됩니다.")
        self.menus = {}
        self._lock = asyncio.Lock()

    def forget(self, user_id=None):
        for uid in list(self.menus) if user_id is None else (user_id,):
            if menu := self.menus.pop(uid, None):
                menu.stop()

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

    async def _send(self, ctx, text, menu=None):
        pages = list(pagify(_safe(text), page_length=1900))
        for index, page in enumerate(pages):
            if not await self._owner(ctx):
                return
            options = {}
            if menu and index == len(pages) - 1:
                self.forget(ctx.author.id)
                self.menus[ctx.author.id] = menu
                menu.button(
                    "취소", partial(self._send, ctx, "취소했어요."), discord.ButtonStyle.secondary
                )
                options["view"] = menu
            try:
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

    async def run(self, ctx, action):
        async with self._lock:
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
            except ServiceError:
                message = "AI로 해석하지 못했어요. ‘설정 도움말’의 예시처럼 다시 보내 주세요."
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
        scope, target, question = _scope(text)
        intent = parse_intent(question)
        secret = _SECRET.search(text)
        if intent is None and not secret and not looks_like_setting(question):
            if not any(t.trigger and t.trigger(question) for t in self.tools.values()):
                return False
        if message.attachments or not await self._owner(request):
            return True
        if secret or re.search(r"토큰|token", question, re.I):
            action = partial(self._send, request, "인증 정보는 설정 도우미에서 다룰 수 없어요.")
        elif intent is None or intent.key == "unclear":
            action = partial(self._offer_ai, request, scope, target, question)
        else:
            action = partial(self._route, request, scope, target, intent)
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
            if not tool.ai:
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

    async def _offer_ai(self, ctx, scope, target, question):
        if len(question) > MAX_TRANSCRIPT_CHARS:
            return await self._send(ctx, _HELP)

        async def interpret():
            settings = await asyncio.to_thread(read_settings, self.cog.directory, text_only=True)
            engine = await asyncio.to_thread(
                build_engine, settings, self.cog._http, budget=self.cog._budget
            )
            tools = await self._offers(ctx, scope, target)
            intent = await engine.interpret_setting(
                question, tools=tools, can_send=partial(self._owner, ctx)
            )
            if intent.key in tools and self._tool(intent.key) is not tools[intent.key]:
                raise SettingsError("설정 도구가 바뀌었어요. 다시 요청해 주세요.")
            if await self._owner(ctx):
                await self._route(ctx, scope, target, intent)

        menu = _Menu(self, ctx)
        menu.button("AI로 해석", interpret)
        await self._send(
            ctx,
            "어떤 설정을 요청했는지 확실하지 않아요. ‘설정 도움말’을 보거나 아래 문장을 "
            "OpenAI에 보내 해석할 수 있어요. 공유 GPT 요청 한도와 비용이 적용돼요. "
            "비밀정보가 들어 있으면 취소하세요.\n\n" + question,
            menu,
        )

    async def _route(self, ctx, scope, target, intent):
        key = intent.key
        if key in ("help", "unclear"):
            help_text = _HELP
            if self.bot.get_command("voicechat lookup"):
                help_text += (
                    "\n• 웹 검색 켜줘 / 공식 공지 조회 꺼줘 / 검색 엔진을 SearXNG로 바꿔줘"
                    "\n• 요약 모델 알려줘 / 추론 수준을 높음으로 바꿔줘 / 일일 조회 한도를 15회로 바꿔줘"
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
        if len(options) > 25:
            raise SettingsError("문장 앞에 ‘전역’, ‘별빛 서버에서’ 또는 ‘서버 123456789’처럼 범위를 지정해 주세요.")
        menu = _Menu(self, ctx)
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

        async def choose():
            if tool and self._tool(key) is not tool:
                raise SettingsError("설정 도구가 바뀌었어요. 다시 요청해 주세요.")
            await self._preview(ctx, options[select.values[0]], intent)

        menu.add(select, choose)
        await self._send(ctx, "어느 범위의 설정을 볼까요? 선택만으로는 바뀌지 않아요.", menu)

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

    async def _preview(self, ctx, guild, intent):
        key = intent.key
        scope = "서버 " + guild_name(guild) if guild else "이 봇 전체"
        if key == "status":
            lines = [scope]
            for tool in self.tools.values():
                name = tool.guild_command if guild else tool.global_command
                if not tool.overview or not name or not self.bot.get_command(name):
                    continue
                try:
                    current, _, _ = await self._inspect(guild, Intent(tool.key), tool)
                except SettingsError:
                    current = "사용 불가"
                lines.append(f"{tool.label} · {current}")
            lines.append("다른 설정은 ‘설정 도움말’로 확인하세요.")
            return await self._send(ctx, "\n".join(lines))

        tool = self._tool(key)
        if not guild and tool.guild_command:
            scope = "봇 기본값 (서버별 설정 우선)"
        before, after, snapshot = await self._inspect(guild, intent, tool)
        if key in ("usage", "limit", "usd"):
            scope = "같은 예산 그룹의 모든 봇"
        title = f"{scope} · {tool.label}"
        if intent.value is None or after is None:
            return await self._send(ctx, f"{title}\n{before}")
        menu = _Menu(self, ctx)
        menu.button(
            "적용",
            partial(self._confirm, ctx, guild, intent, tool, snapshot),
            discord.ButtonStyle.success,
        )
        note = tool.note
        await self._send(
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
