"""오너 DM과 답변 생성기가 공유하는 용도별 글자 수 상한."""

import re

LABELS = {"reply_chat": "일반 채팅", "reply_voice": "음성", "reply_lookup": "검색·공지 요약"}
DEFAULTS = {"reply_chat": 1900, "reply_voice": 160, "reply_lookup": 1400}
MINIMUMS = {"reply_chat": 100, "reply_voice": 60, "reply_lookup": 100}
MAXIMUMS = {"reply_chat": 1900, "reply_voice": 200, "reply_lookup": 1900}
KEYS = frozenset(DEFAULTS) | {"reply_lengths"}
SCOPE = "이 봇의 모든 서버에 다음 답변부터 적용돼요. 실제 답변은 상한보다 짧을 수 있어요. 출력 토큰과 월 요청 횟수 한도는 그대로예요."


def length_range(key):
    return f"{MINIMUMS[key]:,}~{MAXIMUMS[key]:,}자"


def valid_length(key, value):
    return type(value) is int and MINIMUMS[key] <= value <= MAXIMUMS[key]


def parse_length(key, value):
    from .settings import SettingsError

    if value == "default":
        return None
    if not re.fullmatch(r"[0-9]{1,5}", value) or not valid_length(key, int(value)):
        raise SettingsError(f"{LABELS[key]} 답변 길이는 {length_range(key)} 안에서 지정해 주세요.")
    return int(value)


async def reply_limit(cog, key):
    from .settings import SettingsError

    value = await getattr(cog.config, key)()
    if value is None:
        return DEFAULTS[key]
    if not valid_length(key, value):
        raise SettingsError(f"오너 DM에서 {LABELS[key]} 답변 길이를 다시 지정해 주세요.")
    return value


def _display(key, value):
    if value is None:
        return f"{DEFAULTS[key]:,}자 (기본값)"
    if not valid_length(key, value):
        return "저장된 길이를 사용할 수 없어요. 값을 다시 지정해 주세요."
    return f"{value:,}자 (직접 지정, 기본값 {DEFAULTS[key]:,}자)"


async def inspect_length(cog, guild, intent):
    key = intent.key
    if key == "reply_lengths":
        lines = [
            f"{label} · {_display(k, await getattr(cog.config, k)())} · 범위 {length_range(k)}"
            for k, label in LABELS.items()
        ]
        return "\n".join(lines), None, None
    current = await getattr(cog.config, key)()
    after = None if intent.value is None else _display(key, parse_length(key, intent.value))
    return _display(key, current), after, current


async def apply_length(cog, ctx, guild, intent, snapshot):
    from .settings import SettingsError

    key = intent.key
    if guild is not None or ctx.guild is not None or key not in DEFAULTS:
        raise SettingsError("답변 길이는 오너 DM에서만 바꿀 수 있어요.")
    value = parse_length(key, intent.value)
    setting = getattr(cog.config, key)
    async with setting.get_lock():
        current = await setting()
        if type(current) is not type(snapshot) or current != snapshot:
            raise SettingsError("답변 길이가 먼저 바뀌었어요. 현재 값을 확인하고 다시 요청하세요.")
        await cog._require_owner(ctx)
        cog._check_open()
        if value is None:
            await setting.clear()
        else:
            await setting.set(value)
    return f"{LABELS[key]} 답변 길이를 저장했어요. 최대 {_display(key, value)}"
