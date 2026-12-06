"""오너 DM에서 미완성인 설정 요청을 한 항목씩 완성한다."""

import re

from .admin_intents import Intent, _quoted, chat_effort_intent, linked_limit, setting_followup
from .services import MAX_TEXT_PAIRS
from .settings import SettingsError
from .text import MAX_TEXT_MINUTES

PARTS = {
    "history_minutes": "history",
    "history_pairs": "history",
    "usage_unit": "usage",
    "count_kind": "usage",
    "limit_kind": "usage",
    "character_action": "character",
}
_BRANCHES = {
    "usage": (("월 요청 횟수", "limit"), ("월 달러 예산", "usd")),
    "character": (("지침 추가", "character_add"), ("전체 교체", "character_replace")),
}


def subject(intent):
    if intent.key == "needs_value":
        return intent.value
    return PARTS.get(intent.key, intent.key)


def reference(text, key):
    """설정명을 생략한 조회나 여러 설정이 공유하는 단어의 의미를 좁힌다."""
    if re.fullmatch(
        r"(?:(?:그거|그 *설정|현재 *값)(?:을|를|은|는)? *)?(?:다시 *)?(?:보여줘|알려줘)"
        r"|(?:지금은|현재 *값은|지금 *값은)[?？]?",
        text,
    ):
        return Intent("character" if key in ("character_add", "character_replace") else key)
    if key in ("model", "effort") and not chat_effort_intent(text, recent=False):
        if proposal := chat_effort_intent(text, recent=True):
            if proposal.key == "chat_effort":
                return Intent("effort", proposal.value)
            if key == "effort" or proposal.value or re.search(r"추론|생각", text):
                return Intent("needs_value", "effort")
    return linked_limit(text, key)


def ambiguous_limit(text, scope):
    """주기가 빠진 수치를 곧바로 월 요청 횟수로 간주하지 않는다."""
    count = linked_limit(text, "daily")
    if count and count.key == "daily" and count.value is not None:
        if scope not in (None, "global"):
            return count
        kind = "count_kind" if re.search(r"회|건|번", text) else "limit_kind"
        if scope == "global":
            return Intent("limit" if kind == "count_kind" else "usage_unit", count.value)
        return Intent(kind, count.value)


def _history_prompt(part):
    minutes = part.key == "history_minutes"
    minimum, maximum = (1, MAX_TEXT_MINUTES) if minutes else (0, MAX_TEXT_PAIRS)
    unit = "분" if minutes else "쌍"
    if not minimum <= int(part.value) <= maximum:
        raise SettingsError(f"기록 한도는 {minimum}~{maximum}{unit} 사이로 지정해 주세요.")
    if minutes:
        return f"최근 {part.value}분 동안 최대 몇 쌍을 참고할까요? (0~{MAX_TEXT_PAIRS}쌍, 0은 기록 끄기)"
    return f"최대 {part.value}쌍까지 최근 몇 분을 참고할까요? (1~{MAX_TEXT_MINUTES}분)"


def value_prompt(tool, part):
    """질문과 버튼에서 제안할 변경을 만든다. 설정값은 선택 후 별도로 검증한다."""
    key = tool.key
    if part and part.key in ("count_kind", "limit_kind"):
        options = {"일일 조회 횟수": "daily", "월 요청 횟수": "limit"}
        if part.key == "limit_kind":
            options.update({"월 달러 예산": "usd", "출력 한도": "output_scope"})
        return "어느 한도를 바꿀까요? " + ", ".join(options) + " 중 골라 주세요.", {
            label: Intent(ref, part.value) for label, ref in options.items()
        }
    if key in _BRANCHES:
        if key == "usage":
            prompt = "월 요청 횟수와 월 달러 예산 중 어느 한도를 바꿀까요?"
        else:
            prompt = "기존 성격에 지침을 추가할까요, 성격 전체를 교체할까요?"
        choices = {
            label: Intent(ref, part.value) if part else Intent("needs_value", ref)
            for label, ref in _BRANCHES[key]
        }
        return prompt, choices
    if key == "history" and part:
        return _history_prompt(part), {}
    prompt = tool.ask or f"‘{tool.label}’에 어떤 새 값을 쓸까요?"
    if tool.choices:
        prompt += " 버튼을 누르거나 값만 보내 주세요."
        if tool.note:
            prompt += "\n" + tool.note
    return prompt, {label: Intent(key, value) for label, value in tool.choices}


def value_reply(tool, part, choices, text):
    answer = text.strip()
    for label, intent in choices.items():
        if label.casefold() == answer.casefold():
            return intent
    if tool.key == "usage":
        if "일일 조회 횟수" in choices:
            if re.fullmatch(r"(?:하루|일일)(?: *조회)?(?: *한도)?", answer):
                return choices["일일 조회 횟수"]
            if answer in ("월", "월간"):
                return choices["월 요청 횟수"]
            if answer == "출력":
                return choices.get("출력 한도")
            if answer in ("횟수", "회"):
                return part
        if re.fullmatch(r"(?:월 *)?(?:요청 *(?:횟수|한도)|횟수|회)", answer):
            return choices["월 요청 횟수"]
        if re.fullmatch(r"(?:월 *)?(?:예산|달러|금액)", answer):
            return choices.get("월 달러 예산")
    if (
        tool.literal
        and tool.key not in ("model", "prefix", "nickname")
        and (value := _quoted(answer))
    ):
        return Intent(tool.key, value)
    if part and tool.key == "history" and re.fullmatch(r"[0-9]{1,2}", answer):
        answer += "쌍" if part.key == "history_minutes" else "분"
    reply = linked_limit(answer, tool.key) or setting_followup(answer, tool.key, waiting=True)
    if part and reply:
        if (
            part.key == "character_action"
            and reply.key == "needs_value"
            and reply.value in ("character_add", "character_replace")
        ):
            return Intent(reply.value, part.value)
        if {part.key, reply.key} == {"history_minutes", "history_pairs"}:
            values = {part.key: part.value, reply.key: reply.value}
            return Intent("history", f"{values['history_minutes']},{values['history_pairs']}")
    return reply
