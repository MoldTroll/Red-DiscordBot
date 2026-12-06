"""서버별로 허용한 정보 조회만 실행한다."""

import asyncio
import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import aiohttp

from . import scope
from .budget import valid_model
from .services import ServiceError, _PRIVATE_REFUSAL, _TASK_REFUSAL
from .settings import SettingsError
from .summary import summarize
from .websearch import local_search, openai_sources, searxng_port


log = logging.getLogger("red.cogs.voicechat")
DEFAULT_LOOKUP = {
    "official": True,
    "web": False,
    "provider": "openai",
    "model": "gpt-6.2-sol",
    "effort": "high",
    "daily": 20,
}
_KST = timezone(timedelta(hours=9))
_MABI = re.compile(r"마비노기\s*모바일|마비\s*모바일|마비모|마모\b|모비노기|mabinogi\s*mobile")
_LOL = re.compile(r"(?<!\w)롤(?=$|[\W은이의에]|패치|공지|업데이트)|\blol\b|리그\s*오브\s*레전드|league of legends")
_TOPIC = re.compile(r"패치|업데이트|공지|소식|점검|이벤트|변경점|밸런스|버프|너프")
_REQUEST = re.compile(r"알려|요약|정리|보여|찾아|검색|뭐|언제|어떤|어떻게|(?:패치(?:노트)?|업데이트|공지|변경점)\??$")
_NO_LOOKUP = re.compile(r"(?:검색|조회|확인)(?:은|을)?\s*(?:하지\s*[마말]|없이|금지|필요\s*없)")
_FOLLOW = re.compile(
    r"(?:그럼\s*|그러면\s*)?([^.!?\n]{1,32}?)(?:은|는|도)"
    r"(?:\s*\?+|\s*(?:어떻게|뭐가)\s*(?:바뀌|달라|변했)[^.!?\n]{0,8}\??)"
)
_SEARCH_END = re.compile(
    r"(?:웹(?:에서)?\s*)?검색\s*(?:좀\s*)?해\s*(?:줘(?:요)?|주세요|줄래(?:요)?|줄\s*수\s*있어)[!?.~\s]*$"
)
_SEARCH_START = re.compile(r"^(?:웹\s*)?검색\s*[:：]\s*")
_DENY = re.compile(
    r"(?:api|에이피아이|봇|bot|인증|access|discord|디스코드|비밀|개인|private|secret)(?:토큰|키|token|key)"
    r"|비밀번호|비번|패스워드|password|인증정보|credentials?|주민(?:등록)?번호|집주소|전화번호"
    r"|(?:시스템|개발자|내부|system|developer)(?:프롬프트|지침|명령|prompt|instruction)"
)
_IDENTIFIERS = re.compile(
    r"@|<#\d+>|://|www\.|\bsk-|\b(?:bearer|authorization)\b|[a-z0-9_.=\-]{32,}"
    r"|\d{15,}|\b01\d[- ]?\d{3,4}[- ]?\d{4}\b|\d{6}-\d{7}"
)


def validate_lookup(settings):
    if (
        not isinstance(settings, dict)
        or settings.keys() != DEFAULT_LOOKUP.keys()
        or any(type(settings[k]) is not bool for k in ("web", "official"))
        or settings["provider"] not in ("openai", "searxng")
        or not valid_model(settings["model"])
        or settings["effort"] not in ("low", "medium", "high", "xhigh")
        or type(settings["daily"]) is not int
        or not 0 <= settings["daily"] <= 100
    ):
        raise ValueError("정보 조회 설정의 항목과 범위를 확인하세요.")


def _guild_config(cog, guild):
    return cog.config.guild_from_id(guild if type(guild) is int else guild.id)


async def read_lookup(cog, guild):
    setting = _guild_config(cog, guild).lookup
    async with setting.get_lock():
        value = await setting()
    validate_lookup(value)
    return value


async def write_lookup(cog, guild, patch, *, expected):
    from .voicechat import _finish_before_cancellation

    if not isinstance(patch, dict):
        raise ValueError("조회 설정을 확인하세요.")
    setting = _guild_config(cog, guild).lookup
    async with setting.get_lock():
        current = await setting()
        if current != expected:
            raise ValueError("조회 설정이 변경됐습니다. 다시 조회해 주세요.")
        updated = {**current, **patch}
        validate_lookup(updated)
        if updated != current:
            cog._check_open()
            cog._text.forget(guild if type(guild) is int else guild.id)
            await _finish_before_cancellation(setting.set(updated))


def _today():
    return datetime.now(_KST).date().isoformat()


async def configure_lookup(cog, ctx, name, value):
    await cog._require_owner(ctx)
    try:
        settings = await read_lookup(cog, ctx.guild)
        if name or value:
            if name in ("web", "official") and value in ("on", "off"):
                value = value == "on"
            if name == "daily" and value and re.fullmatch(r"[0-9]{1,3}", value):
                value = int(value)
            await cog._require_owner(ctx)
            await write_lookup(cog, ctx.guild, {name: value}, expected=settings)
            settings[name] = value
    except ValueError as exc:
        return await ctx.send(
            f"{exc}\n항목은 official·web(on/off), provider(openai/searxng), model, "
            "effort(low/medium/high/xhigh), daily(0~100) 중 하나를 쓰세요."
        )
    day, used = await _guild_config(cog, ctx.guild).lookup_usage()
    status = (
        f"**이 서버의 정보 조회**\n"
        f"- 게임 공식 공지 {'켜짐' if settings['official'] else '꺼짐'} · "
        f"웹 검색 {'켜짐' if settings['web'] else '꺼짐'} ({settings['provider']})\n"
        f"- 요약 {settings['model']} · 추론 {settings['effort']}\n"
        f"- 오늘 {used if day == _today() else 0}/{settings['daily']}회 (한국 시간)\n"
        "웹 검색은 요청한 검색어를 외부에 전달합니다. OpenAI 검색은 검색료와 모델 사용료가 듭니다."
    )
    if settings["provider"] == "searxng" and not searxng_port():
        status += "\n자체 검색 서버가 아직 연결되지 않았습니다."
    await ctx.send(status)


@dataclass(frozen=True)
class Request:
    game: str | None
    query: str
    previous_url: str | None = None


def _normalized(text):
    return "".join(
        c for c in unicodedata.normalize("NFKC", text) if unicodedata.category(c) != "Cf"
    )


def game_for(question):
    lower = _normalized(question).casefold()
    mabi, lol = bool(_MABI.search(lower)), bool(_LOL.search(lower))
    return ("mabi" if mabi else "lol") if mabi != lol else None


def declined(question):
    return bool(_NO_LOOKUP.search(_normalized(question)))


def wants_search(question):
    """검색 의사가 있는 말에만 웹 도구를 제안한다. 검색어는 현재 멘션에서만 얻는다."""
    text = _normalized(question).strip()
    if re.search(r"하지\s*마|하지\s*말|말고|필요\s*없|검색\s*(?:없이|금지)", text):
        return None
    request = re.search(
        r"(?:검색|(?:인터넷|웹)(?:에서|으로|에)?\s*.*?(?:찾아|알아|확인))"
        r".{0,16}(?:줘|주세요|주라|봐|볼래|줄래|주겠|줄\s*수|부탁|가능|될까)",
        text,
    )
    return text if request else None


def route(question, previous=None):
    if declined(question):
        return None
    text = _normalized(question).strip()
    game = game_for(text)
    if game and _TOPIC.search(text) and _REQUEST.search(text):
        return Request(game, text)
    if match := _SEARCH_START.search(text):
        return Request(None, text[match.end() :].strip())
    if match := _SEARCH_END.search(text):
        return Request(None, text[: match.start()].strip())
    follow = _FOLLOW.fullmatch(text) if previous and not game else None
    if follow and follow[1].strip() not in ("너", "나", "우리", "너희"):
        return Request(previous[0], text, previous[1])
    return None


def refusal_for(query):
    normalized = _normalized(query).casefold()
    if (
        scope.is_private_request(query)
        or _DENY.search(re.sub(r"[\s_.-]+", "", normalized))
        or _IDENTIFIERS.search(normalized)
    ):
        return _PRIVATE_REFUSAL.text
    if scope.is_task(query) or scope.is_code(query):
        return _TASK_REFUSAL.text
    return None


async def _claim(cog, guild, req, can_send):
    from .voicechat import _finish_before_cancellation

    config = _guild_config(cog, guild)
    async with config.lookup.get_lock():
        settings = await config.lookup()
        validate_lookup(settings)
        if req.game and not settings["official"]:
            return None, "여기선 게임 공지 조회가 꺼져 있어."
        if not req.game and not settings["web"]:
            return None, "여기선 웹 검색이 꺼져 있어."
        if not req.game and settings["provider"] == "searxng" and not searxng_port():
            return None, "자체 검색 서버가 아직 연결되지 않았어."
        day, used = await config.lookup_usage()
        today = _today()
        if day < today:
            used = 0
        if day > today or type(used) is not int or used < 0:
            raise ValueError("조회 횟수를 확인하세요.")
        if used >= settings["daily"]:
            return None, "이 서버에서 오늘 조회할 수 있는 횟수를 다 썼어."
        if not await can_send():
            raise ServiceError("Lookup is no longer permitted.", code="permission")
        # 외부 조회를 시작할 때 차감한다. 실패나 설정 변경으로 횟수 제한을 우회할 수 없다.
        await _finish_before_cancellation(config.lookup_usage.set([today, used + 1]))
        return settings, None


async def answer(cog, guild, req, engine, character, can_send, *, progress=None):
    if not req.query:
        return "검색할 말을 같이 적어 줘.", None
    if refusal := refusal_for(req.query):
        return refusal, None
    try:
        async with asyncio.timeout(108):
            settings, message = await _claim(cog, guild, req, can_send)
            if message:
                return message, None
            options = dict(model=settings["model"], effort=settings["effort"], can_send=can_send)
            if not await can_send():
                raise ServiceError("Lookup is no longer permitted.", code="permission")
            if progress:
                progress("official" if req.game else "search")
            if req.game:
                sources = await cog._text.news.lookup(
                    req.game, req.query, previous_url=req.previous_url
                )
            elif settings["provider"] == "searxng":
                sources = await local_search(cog._http, req.query, can_send)
            else:
                sources = openai_sources(await engine.search_web(req.query, **options))
            if not sources:
                return "지금은 출처를 확인할 수 없어서 내용을 정리하기 어려워.", None
            if progress:
                progress("summarize")
            result = await summarize(
                engine, character, cog.directory, req.query, sources, **options
            )
            return result, (req.game, sources[0].url) if req.game else None
    except (ServiceError, ValueError, TimeoutError, OSError, aiohttp.ClientError) as exc:
        # 모델이 응답을 끝내지 못한 경우에도 일반 멘션과 같은 실패 안내를 사용한다.
        if isinstance(exc, ServiceError) and exc.code not in {
            "service",
            "api_http",
            "rate_limit",
            "budget",
        }:
            raise
        # 외부 응답과 검색어는 로그에 남기지 않고 조치 가능한 오류만 구별한다.
        status = re.fullmatch(r"Service returned HTTP ([0-9]{3})\.", str(exc))
        log.warning("캐릭터 정보 조회 실패 (%s)", status[1] if status else type(exc).__name__)
        if isinstance(exc, SettingsError):
            return "요약 규칙 파일을 읽을 수 없어. 봇 오너가 summary.md를 확인해 줘.", None
        if status and status[1] in ("400", "401", "403", "404"):
            return "요약 서비스가 요청을 받지 않았어. 봇 오너가 모델 접근 권한과 추론 설정을 확인해 줘.", None
        if status and status[1] == "429":
            return "지금은 요약 서비스의 사용 한도에 걸렸어.", None
        if isinstance(exc, ServiceError) and any(s in str(exc) for s in ("예산", "단가", "요청 한도")):
            return "지금은 요약 비용을 예약할 수 없어. 봇 오너가 예산과 모델 단가를 확인해 줘.", None
        return "지금은 자료를 확인하고 요약하는 데 실패했어.", None
