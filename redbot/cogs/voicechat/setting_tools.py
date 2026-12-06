"""봇 소유자에게 제공하는 설정 도구와 기존 명령의 설정 처리 함수."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any

import discord

from redbot.core.core_commands import MAX_PREFIX_LENGTH

from . import output_limits, reply_lengths
from .admin_instance import inspect_instance, write_instance
from .admin_intents import Intent
from .admin_settings import (
    COMMANDS,
    GLOBAL_COMMANDS,
    proposed_setting,
    read_setting,
    write_setting,
)
from .settings import SettingsError
from .text import MAX_TEXT_MINUTES, MAX_TEXT_PAIRS, valid_history_limits

if TYPE_CHECKING:
    from .voicechat import VoiceChat


@dataclass(frozen=True)
class SettingTool:
    """inspect는 현재 값, 변경 제안, 확인용 원본을 반환하고 apply만 저장한다.

    명령이 없는 범위는 지원하지 않는다. apply가 없으면 조회만 가능하며,
    ai가 비어 있으면 모델에 공개하지 않는다. trigger는 해석을 제안할 문장을 고른다.
    새 값이 빠졌을 때 choices는 버튼 이름과 제안할 값을, ask는 입력 안내를 제공한다.
    """

    key: str
    label: str
    inspect: Callable[
        [VoiceChat, discord.Guild | None, Intent], Awaitable[tuple[str, str | None, object]]
    ]
    apply: Callable[
        [VoiceChat, Any, discord.Guild | None, Intent, object], Awaitable[str]
    ] | None = None
    guild_command: str = ""
    global_command: str = ""
    off_command: str = ""
    ai: str = ""
    literal: bool = False
    note: str = ""
    overview: bool = False
    trigger: Callable[[str], bool] | None = None
    choices: tuple[tuple[str, str], ...] = ()
    ask: str = ""


def guild_name(guild):
    return f"{guild.name!r} ({guild.id})"


_CHAT_SCOPE = (
    "추론 수준을 바꾸면 이 봇이 답하는 모든 서버와 채널에서 다음 일반 채팅부터 적용돼요. "
    "채널별로 따로 설정할 수는 없어요.\n"
    "다른 봇, 음성 대화, DM 해석, 공지·검색 요약은 그대로예요."
)


async def chat_cost(cog):
    limit = await output_limits.output_limit(cog, "output_chat")
    return (
        "추론 수준을 높이면 응답 시간과 비용이 늘 수 있어요. "
        f"일반 채팅 한 건의 출력 한도는 추론을 포함해 {limit:,}토큰이며 "
        "추론 수준을 바꿔도 한도는 같아요."
    )


async def explain_setting(
    cog, tool: SettingTool, guild: discord.Guild | None, question: str
) -> str:
    """등록된 도구의 적용 범위와 현재 한도가 비용에 미치는 영향을 설명한다."""
    server = f"{guild_name(guild)} 서버" if guild else "선택한 서버"
    cost = re.search(
        r"비용|요금|과금|돈|비싸|가격|토큰|한도|예산|속도|시간|느려|느리|오래|빠르|빨라|지연|차이|달라",
        question,
    )
    if tool.key in ("chat_model", "chat_effort", "available_models"):
        text = _CHAT_SCOPE
        if "모델" in question:
            text += "\n일반 채팅 모델 이름은 조회만 할 수 있어요. 추론 수준은 현재 모델에만 적용돼요."
        if cost:
            text += "\n" + await chat_cost(cog)
    elif tool.key in ("model", "effort"):
        text = (
            f"요약 모델과 추론 수준은 이 봇이 {server}의 모든 채널에서 공지·검색을 요약할 때만 적용돼요.\n"
            "다른 서버와 다른 봇, 일반 채팅, 음성 대화, DM 해석은 그대로예요."
        )
        if cost:
            limit = await output_limits.output_limit(cog, "output_lookup")
            text += f"\n추론 수준을 높이면 응답 시간과 비용이 늘 수 있어요. 요약 한 건의 출력 한도는 추론을 포함해 {limit:,}토큰이에요."
    elif tool.key in output_limits.DEFAULTS or tool.key == "output_limits":
        text = f"{tool.label} · {tool.note}"
    else:
        if tool.key in ("limit", "usd", "usage"):
            scope = "같은 예산 그룹의 모든 봇이 월 요청 한도와 예산을 공유해요."
        elif tool.key in ("character", "character_add", "character_replace"):
            scope = "이 봇의 모든 서버에서 다음 텍스트 멘션과 다음 음성 수신부터 적용돼요."
        elif tool.guild_command and (guild or not tool.global_command):
            scope = f"{server}에서 이 봇에만 적용돼요."
        elif tool.guild_command:
            scope = "이 봇의 기본값이에요. 서버별로 지정한 값이 있으면 그 값이 우선해요."
        else:
            scope = "이 봇 전체에 적용돼요."
        text = f"{tool.label} · {scope}"
        if tool.note:
            text += "\n" + tool.note
    return text + "\n이 질문으로 설정을 바꾸지는 않았어요."


async def _inspect_core(cog, guild, intent):
    key, value = intent.key, intent.value
    current = await read_setting(cog.bot, guild, key)
    if (
        key == "prefix"
        and value
        and guild is None
        and cog.bot._prefix_cache._global_prefix_override
    ):
        raise SettingsError("실행 옵션으로 고정된 기본 접두사는 바꿀 수 없어요.")
    try:
        after = None if value is None else proposed_setting(key, value)
    except ValueError as exc:
        raise SettingsError(str(exc)) from None
    return current, after, current


async def _apply_core(label, cog, ctx, guild, intent, snapshot):
    await write_setting(cog.bot, guild, intent.key, intent.value)
    scope = guild_name(guild) if guild else "봇 기본값"
    return f"{scope}의 {label} 설정을 저장했어요. {proposed_setting(intent.key, intent.value)}"


def _core(key, label, ai, **options):
    return SettingTool(
        key,
        label,
        _inspect_core,
        partial(_apply_core, label),
        guild_command=COMMANDS[key],
        global_command=GLOBAL_COMMANDS.get(key, ""),
        overview=True,
        ai=ai,
        **options,
    )


_TOGGLE_CHOICES = (("켜기", "on"), ("끄기", "off"))
_ALLOWED_CHOICES = (("허용", "on"), ("차단", "off"))
_AUDIENCE_CHOICES = (("봇 소유자만", "owner"), ("음성 채널 참여자", "participants"))


async def _inspect_policy(cog, guild, intent):
    if intent.key == "allowed":
        state = "on" if cog._is_allowed(guild.id) else "off"
        options = _ALLOWED_CHOICES
    else:
        state = await cog.config.guild(guild).audience()
        options = _AUDIENCE_CHOICES
    choices = {value: label for label, value in options}
    if intent.value is not None and intent.value not in choices:
        raise SettingsError("사용할 수 없는 설정값이에요.")
    return choices[state], choices.get(intent.value), state


async def _apply_policy(cog, ctx, guild, intent, snapshot):
    if intent.key == "allowed":
        return await cog._set_allowed(
            ctx, guild.id, intent.value == "on", expected=snapshot == "on"
        )
    return await cog._set_audience(ctx, guild.id, intent.value, expected=snapshot)


async def _inspect_history(cog, guild, intent):
    current = await cog.config.guild(guild).text_history()
    before = f"{current['minutes']}분 · {current['pairs']}쌍"
    after = None
    if intent.value is not None:
        if not re.fullmatch(r"[0-9]{1,2},[0-9]{1,2}", intent.value):
            raise SettingsError("대화 기록 시간을 분으로, 개수를 쌍으로 지정해 주세요.")
        minutes, pairs = map(int, intent.value.split(","))
        if not valid_history_limits(minutes, pairs):
            raise SettingsError("지원하지 않는 기록 시간이나 개수예요.")
        after = f"{minutes}분 · {pairs}쌍" if pairs else "텍스트 기록 끄기"
    return before, after, current


async def _apply_history(cog, ctx, guild, intent, snapshot):
    minutes, pairs = map(int, intent.value.split(","))
    return await cog._set_history(ctx, guild.id, minutes, pairs, expected=snapshot)


def _lookup_value(key, value):
    if key in ("official", "web"):
        if value not in ("on", "off"):
            raise SettingsError("켜짐 또는 꺼짐을 선택해 주세요.")
        return value == "on"
    if key == "daily":
        if not re.fullmatch(r"[0-9]{1,3}", value):
            raise SettingsError("하루 조회 한도는 0~100회로 지정해 주세요.")
        return int(value)
    return value


def _display(value):
    if type(value) is bool:
        return "켜짐" if value else "꺼짐"
    return str(value)


async def _inspect_lookup(cog, guild, intent):
    from .lookup import read_lookup, validate_lookup

    current = await read_lookup(cog, guild)
    if intent.key == "model" and intent.value is None:
        return f"{current['model']}\n요약 추론 수준 · {current['effort']}", None, current
    after = None
    if intent.value is not None:
        new = _lookup_value(intent.key, intent.value)
        try:
            validate_lookup({**current, intent.key: new})
        except ValueError:
            raise SettingsError("지원하지 않는 조회 설정값이에요.") from None
        after = _display(new)
    return _display(current[intent.key]), after, current


async def _apply_lookup(label, cog, ctx, guild, intent, snapshot):
    from .lookup import write_lookup

    new = _lookup_value(intent.key, intent.value)
    try:
        await write_lookup(cog, guild, {intent.key: new}, expected=snapshot)
    except ValueError:
        raise SettingsError("조회 설정을 저장할 수 없어요. 현재 값을 확인해 주세요.") from None
    return f"{guild_name(guild)}의 {label} 설정을 저장했어요. {_display(new)}"


def _lookup(key, label, argument, *, overview=True, **options):
    return SettingTool(
        key,
        label,
        _inspect_lookup,
        partial(_apply_lookup, label),
        guild_command="voicechat lookup",
        overview=overview,
        ai=f"{label}({argument})",
        **options,
    )


async def _inspect_instance(cog, guild, intent):
    return await inspect_instance(cog, intent)


async def _apply_instance(cog, ctx, guild, intent, snapshot):
    return await write_instance(cog, ctx, intent, snapshot)


def _instance(key, label, subcommand, ai="", *, writable=True, **options):
    return SettingTool(
        key,
        label,
        _inspect_instance,
        _apply_instance if writable else None,
        global_command=f"voicechat {subcommand}",
        ai=ai,
        **options,
    )


TOOLS = (
    _core(
        "prefix",
        "명령 접두사",
        "명령 접두사(원문)",
        literal=True,
        ask=f"어떤 접두사를 쓸까요? /로 시작하지 않는 1~{MAX_PREFIX_LENGTH}자를 “!”처럼 따옴표로 감싸 보내 주세요.",
        note="선택한 범위의 접두사 목록을 이 값 하나로 교체해요.",
    ),
    _core(
        "nickname",
        "봇 별명",
        "서버 별명(원문)",
        literal=True,
        ask="어떤 별명을 쓸까요? 앞뒤 공백 없이 1~32자를 “별빛 봇”처럼 따옴표로 감싸 보내 주세요.",
    ),
    _core("embeds", "임베드 응답", "임베드(on/off)", choices=_TOGGLE_CHOICES),
    _core(
        "locale",
        "명령 응답 언어",
        "명령 응답 언어(ko-KR/en-US)",
        choices=(("한국어", "ko-KR"), ("영어", "en-US")),
    ),
    SettingTool(
        "allowed",
        "텍스트 멘션과 음성 대화",
        _inspect_policy,
        _apply_policy,
        guild_command="voicechat allow",
        off_command="voicechat revoke",
        overview=True,
        ai="서버 텍스트·음성 대화 허용(on/off)",
        choices=_ALLOWED_CHOICES,
        note="서버 전체에 적용돼요. 차단하면 진행 중인 텍스트·음성 대화도 종료해요.",
    ),
    SettingTool(
        "audience",
        "음성 참여 범위",
        _inspect_policy,
        _apply_policy,
        guild_command="voicechat audience",
        overview=True,
        ai="음성 참여 범위(owner/participants)",
        choices=_AUDIENCE_CHOICES,
        note="범위가 바뀌면 연결이 종료돼요. 다음 연결에서도 각자 동의해야 해요.",
    ),
    SettingTool(
        "history",
        "텍스트 대화 기록",
        _inspect_history,
        _apply_history,
        guild_command="voicechat history",
        overview=True,
        ai="텍스트 대화 기록(분,쌍)",
        ask=(
            f"몇 분 동안 몇 쌍을 기억할까요? 1~{MAX_TEXT_MINUTES}분, 0~{MAX_TEXT_PAIRS}쌍 안에서 "
            "‘10분 6쌍’처럼 보내 주세요. 0쌍이면 기록을 꺼요."
        ),
        note="한도를 바꾸면 이 서버의 임시 대화 기록을 비우고 진행 중인 답변을 중단해요.",
    ),
    _lookup(
        "web",
        "웹 검색",
        "on/off",
        choices=_TOGGLE_CHOICES,
        note="켜면 검색어가 외부 검색 서비스로 전송되고 비용이 발생할 수 있어요.",
    ),
    _lookup("official", "공식 공지 조회", "on/off", choices=_TOGGLE_CHOICES),
    SettingTool(
        "available_models",
        "채팅 모델 목록과 추론 수준",
        _inspect_instance,
        global_command="voicechat",
        ai="사용 가능한 일반 채팅 모델 목록과 모델별 추론 수준 선택지 조회 전용",
    ),
    SettingTool(
        "chat_model",
        "일반 채팅 모델",
        _inspect_instance,
        global_command="voicechat",
        overview=True,
        ai="일반 채팅 모델과 추론 수준(생각 깊이)을 함께 조회하는 도구. 모델 변경 불가",
    ),
    SettingTool(
        "chat_effort",
        "일반 채팅 추론 수준",
        _inspect_instance,
        _apply_instance,
        global_command="voicechat",
        ai="일반 채팅 추론 수준 변경(default/none/low/medium/high/xhigh/max)",
        note=f"{_CHAT_SCOPE}\n현재 모델에만 적용돼요.",
    ),
    SettingTool(
        "reply_lengths",
        "용도별 답변 길이",
        reply_lengths.inspect_length,
        global_command="voicechat",
        ai="답변의 최대 글자 수 조회. 용도가 빠졌으면 이 도구로 조회",
        note=reply_lengths.SCOPE,
        overview=True,
    ),
    *(
        SettingTool(
            key,
            f"{label} 답변 길이",
            reply_lengths.inspect_length,
            reply_lengths.apply_length,
            global_command="voicechat",
            ai=f"{label} 최대 글자 수({reply_lengths.length_range(key)}). 숫자 또는 default. "
            "길게/짧게 등 숫자 없는 변경은 needs_value.",
            note=reply_lengths.SCOPE,
        )
        for key, label in reply_lengths.LABELS.items()
    ),
    SettingTool(
        "output_limits",
        "용도별 출력 토큰 한도",
        output_limits.inspect_limit,
        global_command="voicechat",
        ai="답변 한 번당 최대 출력량, 용도별 출력 한도 조회 전용. 변경을 원해도 조회로 안내",
        note=output_limits.SCOPE,
        overview=True,
    ),
    *(
        SettingTool(
            key,
            f"{label} 출력 한도",
            output_limits.inspect_limit,
            output_limits.apply_limit,
            global_command="voicechat",
            note=(output_limits.SCOPE + " " + output_limits.DETAILS.get(key, "")).strip(),
        )
        for key, label in output_limits.LABELS.items()
    ),
    _lookup(
        "model",
        "요약 모델",
        "서버별 공지·검색 요약, 추론 수준도 함께 조회, 원문",
        literal=True,
        ask="어떤 모델로 요약할까요? ‘gpt-6.2-sol’처럼 모델 ID를 보내 주세요.",
    ),
    _lookup(
        "effort",
        "요약 추론 수준",
        "서버별 공지·검색 요약, low/medium/high/xhigh",
        overview=False,
        choices=tuple((level, level) for level in ("low", "medium", "high", "xhigh")),
    ),
    _lookup(
        "daily",
        "하루 정보 조회 한도 (한국 시간)",
        "정수",
        ask="하루에 몇 회까지 조회할까요? 0~100회 중 ‘15회’처럼 보내 주세요. 0회면 조회를 막아요.",
    ),
    _lookup(
        "provider",
        "웹 검색 엔진",
        "OpenAI/GPT/ChatGPT/지피티 검색은 openai, 자체 검색은 searxng",
        choices=(("OpenAI (GPT)", "openai"), ("SearXNG", "searxng")),
        note=(
            "OpenAI 검색은 검색어를 OpenAI로 보내며 비용이 발생할 수 있어요. "
            "SearXNG는 별도로 연결된 검색 서버를 사용해요. 웹 검색 켜짐·꺼짐은 그대로예요."
        ),
    ),
    _instance(
        "limit",
        "공유 월 요청 한도",
        "limit",
        "월 GPT 요청 횟수(0~20000 정수, 0은 새 요청 차단). "
        "횟수 제한 해제나 무제한을 명시적으로 요청한 경우에만 off. 부정·모호한 요청은 unclear.",
        overview=True,
        ask="한 달에 몇 회까지 허용할까요? 0~20,000회 중 ‘500회’처럼 보내 주세요. 횟수 제한을 없애려면 ‘무제한’이라고 해 주세요.",
        note="0회는 새 요청을 차단해요. 무제한으로 바꿔도 사용량 집계와 달러 상한은 유지돼요. API 비용이 늘 수 있어요.",
    ),
    _instance(
        "usd",
        "공유 월 달러 한도",
        "usd",
        "월 달러 한도(숫자/off)",
        overview=True,
        ask="월 예산을 얼마로 정할까요? 0~10억 달러 안에서 ‘5.50달러’처럼 소수점 아래 여섯 자리까지 쓸 수 있어요. 상한을 없애려면 ‘꺼줘’라고 해 주세요.",
        note="달러 한도가 켜져 있으면 단가나 사용 금액을 모를 때 새 요청이 차단될 수 있어요.",
    ),
    _instance("usage", "공유 사용량", "usage", "월 사용량 조회", writable=False),
    _instance("character", "성격", "character download", "성격 조회", writable=False),
    _instance(
        "character_add",
        "성격에 지침 추가",
        "character upload",
        "말투 지침 추가(짧은 한국어 지침)",
        ask="어떤 지침을 추가할까요? “친절하게 답해.”처럼 추가할 내용을 따옴표로 감싸 보내 주세요.",
        note="추가한 지침은 다음 캐릭터 대화 때 OpenAI에 전송돼요.",
    ),
    _instance(
        "character_replace",
        "성격 전체 교체",
        "character upload",
        ask="어떤 성격으로 교체할까요? “짧고 친절하게 답해.”처럼 새 지침 전체를 따옴표로 감싸 보내 주세요.",
        note="기존 성격 전체를 덮어써요. 새 성격은 캐릭터 대화 때 OpenAI에 전송돼요.",
    ),
)
