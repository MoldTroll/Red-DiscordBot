"""봇별 출력 한도를 조회하고 확인한 용도의 값만 갱신한다."""

import re

DEFAULTS = {
    "output_chat": 4096,
    "output_lookup": 4096,
    "output_settings": 1024,
    "output_voice": 200,
}
LABELS = {
    "output_chat": "일반 채팅",
    "output_lookup": "검색·공지 요약",
    "output_settings": "DM 설정 해석",
    "output_voice": "음성 답변",
}
MIN_LIMIT = 64
MAX_LIMIT = 16384
RANGE = f"{MIN_LIMIT:,}~{MAX_LIMIT:,}토큰"
GUIDE = (
    f"한 번에 한 용도씩 {RANGE} 안에서 지정해 주세요.\n"
    "• 출력 토큰 한도 알려줘\n"
    "• 채팅 출력 한도를 2,048토큰으로 바꿔줘\n"
    "• 음성 출력 한도를 기본값으로 돌려줘"
)
SCOPE = (
    "이 봇의 모든 서버와 채널에서 해당 용도의 다음 AI 요청부터 적용돼요. 다른 봇은 그대로예요. "
    "한도에는 추론도 포함돼요. 낮추면 답변이 중단될 수 있고 높이면 예산 예약액과 비용이 늘 수 있어요. "
    "답변 글자 수 제한은 그대로예요."
)
DETAILS = {
    "output_lookup": "OpenAI 웹 검색과 공지·검색 요약에 각각 적용돼요.",
    "output_settings": "서버에서 비공개로 요청한 AI 설정 해석에도 적용돼요.",
}


def _valid(value):
    return type(value) is int and MIN_LIMIT <= value <= MAX_LIMIT


def parse_limit(value):
    from .settings import SettingsError

    if value == "default":
        return None
    if not re.fullmatch(r"[0-9]{1,5}", value) or not _valid(int(value)):
        raise SettingsError(f"출력 한도는 {RANGE} 사이의 정수로 지정해 주세요.")
    return int(value)


async def output_limit(cog, key):
    from .settings import SettingsError

    default = DEFAULTS[key]
    value = await getattr(cog.config, key)()
    if value is None:
        return default
    if not _valid(value):
        raise SettingsError(f"오너 DM에서 {LABELS[key]} 출력 한도를 다시 지정해 주세요.")
    return value


def _display(key, value):
    if value is None:
        return f"{DEFAULTS[key]:,}토큰 (기본값)"
    if not _valid(value):
        return "저장된 한도를 사용할 수 없어요. 값을 다시 지정해 주세요."
    return f"{value:,}토큰 (직접 지정, 기본값 {DEFAULTS[key]:,})"


async def inspect_limit(cog, guild, intent):
    key = intent.key
    if key == "output_limits":
        lines = [f"{LABELS[k]} · {_display(k, await getattr(cog.config, k)())}" for k in DEFAULTS]
        return "\n".join(lines), None, None
    current = await getattr(cog.config, key)()
    after = None if intent.value is None else _display(key, parse_limit(intent.value))
    return _display(key, current), after, current


async def apply_limit(cog, ctx, guild, intent, snapshot):
    from .settings import SettingsError

    key = intent.key
    if guild is not None or ctx.guild is not None or key not in DEFAULTS:
        raise SettingsError("출력 한도는 오너 DM에서만 바꿀 수 있어요.")
    value = parse_limit(intent.value)
    setting = getattr(cog.config, key)
    async with setting.get_lock():
        current = await setting()
        if type(current) is not type(snapshot) or current != snapshot:
            raise SettingsError("출력 한도가 먼저 바뀌었어요. 현재 값을 확인하고 다시 요청하세요.")
        await cog._require_owner(ctx)
        cog._check_open()
        if value is None:
            await setting.clear()
        else:
            await setting.set(value)
    return f"{LABELS[key]} 출력 한도를 저장했어요. {_display(key, value)}"
