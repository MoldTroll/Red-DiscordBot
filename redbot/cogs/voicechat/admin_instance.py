"""일반 채팅 추론 수준, 캐릭터 파일, 공유 예산을 관리한다."""

import asyncio
import re

from .budget import BudgetError, dollar_limit_micros, validate_request_limit
from .budget_admin import budget_report, format_budget
from .chat_reasoning import default_effort, effective_effort, supported_efforts
from .services import ServiceError
from .settings import SettingsError, build_engine, parse_character, read_chat_model, read_settings


_LEVELS = {
    "none": "없음",
    "low": "낮음",
    "medium": "중간",
    "high": "높음",
    "xhigh": "매우 높음",
    "max": "최대",
}


def _effort_label(model, override):
    level = effective_effort(model, override)
    if level is not None:
        return f"{_LEVELS[level]} ({level}) · 직접 지정"
    default = default_effort(model)
    label = f"{_LEVELS[default]} ({default}) · " if default else ""
    label += "모델 기본값 (API 요청에서 미지정)"
    if override is not None:
        label += "\n저장된 추론 수준은 현재 모델에 적용되지 않아요."
    return label


def _effort_override(model, value):
    if value == "default":
        return None
    choices = supported_efforts(model)
    if not choices:
        raise SettingsError(f"{model}의 추론 수준은 모델 기본값만 사용할 수 있어요.")
    if value not in choices:
        raise SettingsError(f"{model}에서 선택할 수 있는 값은 기본값, {', '.join(choices)}예요.")
    return {"model": model, "effort": value}


def effort_options(model, override, direction):
    """알려진 현재 단계와 요청 방향에 맞는 선택지만 보여 준다."""
    levels = supported_efforts(model)
    if not levels:
        return f"{model}의 추론 수준은 모델 기본값만 사용할 수 있어요.", ()
    current = effective_effort(model, override) or default_effort(model)
    header = f"일반 채팅 · {model}\n현재 추론 수준 · {_effort_label(model, override)}"
    if direction and current in levels:
        index = levels.index(current)
        if direction == "up":
            options = levels[index + 1 :]
            edge, verb = "높은", "올릴까요"
        else:
            options = levels[:index]
            edge, verb = "낮은", "내릴까요"
        if not options:
            return f"{header}\n이미 가장 {edge} 단계예요.", ()
    else:
        options = levels if direction else ("default", *levels)
        verb = "바꿀까요"
        if direction:
            header += "\n모델 기본값이 어느 단계인지 확인할 수 없어 지원하는 단계를 모두 보여 드려요."
    return f"{header}\n어느 단계로 {verb}? 버튼을 누르거나 단계 이름만 보내 주세요.", options


async def _inspect_chat(cog, intent):
    model = await asyncio.to_thread(read_chat_model, cog.directory)
    override = await cog.config.chat_effort_override()
    level = _effort_label(model, override)
    if intent.value is None:
        choices = supported_efforts(model)
        current = f"{model}\n일반 채팅 추론 수준 · {level}"
        if choices:
            current += f"\n선택 가능 · 기본값 / {' / '.join(choices)}"
        return current, None, (model, override)
    new = _effort_override(model, intent.value)
    return f"{model} · {level}", _effort_label(model, new), (model, override)


async def _available_models(cog):
    try:
        settings = await asyncio.to_thread(read_settings, cog.directory, text_only=True)
        engine = await asyncio.to_thread(build_engine, settings, cog._http, budget=cog._budget)
        models = await engine.available_chat_models()
    except (ServiceError, SettingsError, OSError):
        raise SettingsError(
            "지금은 OpenAI 모델 목록을 확인할 수 없어요. 연결과 모델 목록 조회 권한을 확인해 주세요. "
            "‘채팅 모델 알려줘’로 현재 설정은 따로 볼 수 있어요."
        ) from None

    level = _effort_label(settings.model, await cog.config.chat_effort_override())
    lines = [f"현재 일반 채팅 · {settings.model}\n추론 수준 · {level}"]
    if settings.model not in models:
        lines.append("현재 모델은 이번 API 조회 결과에 없어요.")
        if not supported_efforts(settings.model):
            lines.append("현재 모델의 지원 단계를 확인하지 못해 기본값만 사용해요.")
    groups = {}
    for model in models:
        groups.setdefault(supported_efforts(model), []).append(model)
    if groups:
        lines.append("\n이 봇의 OpenAI API에서 조회된 채팅 모델과 선택 가능한 추론 수준")
        for levels, names in groups.items():
            choices = "기본값 / " + " / ".join(levels) if levels else "기본값만 사용 (지원 단계 미확인)"
            lines.append(f"\n• {', '.join(names)}\n↳ {choices}")
    else:
        lines.append("\n이 봇이 안내할 수 있는 채팅 모델이 API 목록에 없어요.")
    lines.extend(
        (
            "\n현재 모델과 봇에 등록된 채팅 모델만 표시해요. 실제 호출 가능 여부와 요금은 별도로 확인해야 해요.",
            "일반 채팅 모델 이름은 조회 전용이에요. 추론 수준은 바꿀 수 있어요.",
            "서버별 공지·검색 요약은 low / medium / high / xhigh 중에서 설정해요.",
        )
    )
    return "\n".join(lines)


def _character_change(intent, original):
    directive = intent.value.strip()
    if not directive:
        raise SettingsError("새 성격이나 말투를 입력해 주세요.")
    data = directive.encode("utf-8")
    if intent.key == "character_add":
        # 기존 문서의 BOM, 서식과 줄바꿈을 그대로 보존한다.
        data = original + (b"" if original.endswith(b"\n") else b"\n") + data
    parse_character(data)
    return data


def _budget_value(intent):
    if intent.key == "limit":
        if not re.fullmatch(r"[0-9]{1,5}", intent.value):
            raise BudgetError("월 요청 한도는 0~20000회로 지정하세요.")
        return validate_request_limit(int(intent.value))
    usd = None if intent.value == "off" else intent.value
    dollar_limit_micros(usd)
    return usd


def _budget_label(key, value):
    if key == "limit":
        return f"{value:,}회"
    return "달러 한도 없음" if value is None else f"${value}"


async def inspect_instance(cog, intent) -> tuple[str, str | None, object]:
    key = intent.key
    if key == "available_models" and intent.value is None:
        return await _available_models(cog), None, None
    if key == "chat_effort" or (key == "chat_model" and intent.value is None):
        return await _inspect_chat(cog, intent)
    if key in ("character", "character_add", "character_replace"):
        from .configure import read_character

        snapshot = await asyncio.to_thread(read_character, cog._character_directory)
        data, _ = snapshot
        before = parse_character(data)
        if intent.value is None:
            return before, None, snapshot
        if key != "character":
            proposed = _character_change(intent, data)
            if key == "character_add":
                return f"기존 성격 {len(before):,}자 유지", f"지침 추가\n{intent.value.strip()}", snapshot
            return before, parse_character(proposed), snapshot
    elif key in ("usage", "limit", "usd"):
        report = await asyncio.to_thread(budget_report, cog._budget, "usage")
        if key == "usage" and intent.value is None:
            return format_budget(report, detailed=True), None, None
        if key != "usage":
            current = report["limit" if key == "limit" else "dollar_limit"]
            before = f"공유 그룹 {report['group']} 전체 · UTC 월간 {_budget_label(key, current)}"
            after = None if intent.value is None else _budget_label(key, _budget_value(intent))
            return before, after, (report["group"], current)
    raise SettingsError("지원하지 않는 설정 요청입니다.")


async def write_instance(cog, ctx, intent, snapshot) -> str:
    key = intent.key
    if intent.value is None:
        raise SettingsError("변경할 값을 입력해 주세요.")
    if key == "chat_effort":
        setting = cog.config.chat_effort_override
        async with setting.get_lock():
            current = await setting()
            model = await asyncio.to_thread(read_chat_model, cog.directory)
            if (model, current) != snapshot:
                raise SettingsError("채팅 모델이나 추론 수준이 바뀌었어요. 현재 값을 확인하고 다시 요청하세요.")
            new = _effort_override(model, intent.value)
            await cog._require_owner(ctx)
            cog._check_open()
            await setting.set(new)
        return f"일반 채팅 추론 수준을 저장했어요.\n{model} · {_effort_label(model, new)}"
    if key in ("character_add", "character_replace"):
        from .configure import RevisionChanged, apply_character

        original, revision = snapshot
        data = _character_change(intent, original)
        async with cog._character_write_lock:
            await cog._require_owner(ctx)
            cog._check_open()
            try:
                await asyncio.to_thread(apply_character, cog._character_directory, data, revision)
            except RevisionChanged:
                raise SettingsError("성격이 먼저 바뀌었습니다. 현재 성격을 확인하고 다시 요청하세요.") from None
        return "성격을 저장했어요. 다음 텍스트 멘션과 다음 음성 수신 시작부터 적용돼요."
    if key in ("limit", "usd"):
        group, expected = snapshot
        value = _budget_value(intent)
        await cog._require_owner(ctx)
        cog._check_open()
        ledger = cog._budget
        if group != ledger.group:
            raise BudgetError("공유 예산 그룹이 바뀌었습니다. 다시 요청하세요.")
        setter = ledger.set_limit if key == "limit" else ledger.set_dollar_limit
        await asyncio.to_thread(setter, value, expected=expected)
        return f"공유 그룹 {group} 전체에 월간 한도를 적용했어요. {_budget_label(key, value)}"
    raise SettingsError("변경할 수 없는 설정입니다.")
