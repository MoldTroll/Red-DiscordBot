"""봇 소유자에게 채팅 모델을 알리고 캐릭터 파일과 공유 예산을 관리한다."""

import asyncio
import re

from .budget import BudgetError, dollar_limit_micros, validate_request_limit
from .budget_admin import budget_report, format_budget
from .settings import SettingsError, parse_character, read_chat_model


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
    if key == "chat_model" and intent.value is None:
        model = await asyncio.to_thread(read_chat_model, cog.directory)
        return model, None, None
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
