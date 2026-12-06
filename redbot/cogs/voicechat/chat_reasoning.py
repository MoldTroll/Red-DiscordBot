"""일반 채팅에서 오너가 선택할 수 있는 모델별 추론 수준."""

_LEVELS = ("low", "medium", "high", "xhigh", "max")
_WITH_NONE = ("none", *_LEVELS)
# /v1/models에는 추론 단계가 없다. 모델 문서로 확인한 선택지와 기본값을 별도로 둔다.
_CATALOG = {
    **dict.fromkeys(("gpt-6.2-astra", "gpt-6.2-sol", "gpt-6-astra"), (_LEVELS, None)),
    "gpt-6.1-sol": (_LEVELS, "medium"),
    **dict.fromkeys(
        (
            "gpt-6.1-terra",
            "gpt-6-luna",
            "gpt-6-sol",
            "gpt-5.6-sol",
            "gpt-5.6-terra",
            "gpt-5.6-luna",
        ),
        (_WITH_NONE, "medium"),
    ),
    "gpt-5.5": (_WITH_NONE[:-1], "medium"),
    **dict.fromkeys(
        ("gpt-5.4", "gpt-5.4-mini", "gpt-5.4-nano", "gpt-5.2"), (_WITH_NONE[:-1], "none")
    ),
    "gpt-5.1": (_WITH_NONE[:-2], "none"),
    **dict.fromkeys(("gpt-4.1", "gpt-4.1-mini", "gpt-4o", "gpt-4o-mini"), ((), None)),
}


def listed_chat_models(ids: set[str], current: str) -> tuple[str, ...]:
    """현재 모델과 등록된 모델 중 키에서 조회된 이름만 반환한다."""
    return tuple(sorted(ids & (_CATALOG.keys() | {current}), reverse=True))


def supported_efforts(model: str) -> tuple[str, ...]:
    return _CATALOG.get(model, ((), None))[0]


def default_effort(model: str) -> str | None:
    return _CATALOG.get(model, ((), None))[1]


def effective_effort(model: str, override: dict | None) -> str | None:
    if isinstance(override, dict) and override.get("model") == model:
        effort = override.get("effort")
        if effort in supported_efforts(model):
            return effort
    return None
