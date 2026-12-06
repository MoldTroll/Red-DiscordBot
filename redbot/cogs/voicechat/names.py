"""서버별 음성 호출 이름과 발화 판별 규칙."""

import re
import unicodedata
from dataclasses import dataclass

MAX_NAMES = 17


def normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def valid_name(name) -> bool:
    if not isinstance(name, str) or not 1 <= len(name) <= 32:
        return False
    # 방향 제어 문자와 줄바꿈이 서버의 이름 안내를 변조하지 못하게 한다.
    if any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in name):
        return False
    return any(
        (c.isalnum() or unicodedata.category(c).startswith("S")) and c not in "~\u115f\u1160\u2800"
        for c in normalize(name)
    )


def spoken_names(nick, username, configured_names) -> tuple[str, ...]:
    """서버 별명, 계정 이름(없으면 예비 이름), 등록 별칭 순으로 중복을 제거한다."""
    fallback, *aliases = configured_names
    names = {}
    for name in (nick, username if valid_name(username) else fallback, *aliases):
        if valid_name(name):
            names.setdefault(normalize(name), name.strip())
    return tuple(names.values())


@dataclass(frozen=True)
class NameMatch:
    mentioned: bool = False
    name_only: bool = False
    explicit_call: bool = False


def match_name(text: str, names) -> NameMatch:
    """일반 언급, 이름만 나온 발화, 단독 호격 또는 완전한 호출문을 구분한다."""
    if not 1 <= len(names) <= MAX_NAMES:
        return NameMatch()
    text = normalize(text)
    hits = [normalize(n) for n in names if valid_name(n)]
    hits = [re.escape(n) for n in hits if n in text]
    if not hits:
        return NameMatch()
    name = "(?:" + "|".join(hits) + ")"
    end = r"[ ,.?!…~]*"
    request = r"[ ,]*말 ?좀 ?해 ?봐"
    vocative = rf"(?:야[ ,]*)?{name} ?[아야]"
    explicit = re.fullmatch(rf"(?:야[ ,]*{name}{request}|{vocative}(?:{request})?){end}", text)
    only = re.fullmatch(rf"(?:야[ ,]*)?{name}(?: ?[아야])?{end}", text)
    return NameMatch(True, bool(only), bool(explicit))


def name_report(names, members, own_id) -> str:
    """다른 봇의 공개 이름과 겹치는 내 호출 이름만 표시한다."""
    public = {
        normalize(value)
        for member in members
        if member.bot and member.id != own_id
        for value in (member.nick, member.name, member.global_name)
        if valid_name(value)
    }
    lines = ["이 서버에서 인식하는 음성 호출 이름"]
    for index, name in enumerate(names):
        key = normalize(name)
        collision = any(key in other or other in key for other in public)
        label = name.replace("`", "｀")
        line = f"• `{label}`" + (" (기본)" if index == 0 else "")
        if collision:
            line += " ⚠ 다른 봇의 공개 이름과 겹칩니다."
        lines.append(line)
    lines.append("서버 캐시에 있는 봇만 비교합니다. 다른 인스턴스의 비공개 별칭은 확인할 수 없습니다.")
    return "\n".join(lines)
