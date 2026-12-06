"""서버별 음성 호출 이름과 발화 판별 규칙."""

import re
import unicodedata
from dataclasses import dataclass

MAX_NAMES = 17
_HANGUL_NAME = re.compile(r"[가-힣]{3,32}")
# 초성이나 음절 수가 다르면 검색하지 않는다. 호격 뒤에도 단어 경계를 요구한다.
_ADDRESS = re.compile(r"^(?:야[ ,]+)?([가-힣]{3,33})(?=$|[ ,?!~]|\.(?=$|[ .?!~]))")
_VOWELS = "ㅏㅐㅑㅒㅓㅔㅕㅖㅗㅘㅙㅚㅛㅜㅝㅞㅟㅠㅡㅢㅣ"
_VOWEL_GROUPS = ("ㅐㅔㅣㅡ", "ㅒㅖ", "ㅙㅚㅞ")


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


def valid_phonetic_name(name) -> bool:
    return isinstance(name, str) and bool(_HANGUL_NAME.fullmatch(name))


def _parts(syllable):
    initial_vowel, final = divmod(ord(syllable) - ord("가"), 28)
    initial, vowel = divmod(initial_vowel, 21)
    return initial, _VOWELS[vowel], final


def _similar(name, heard):
    if len(name) != len(heard) or name[0] != heard[0]:
        return False
    changed_vowel = False
    for pos, (left, right) in enumerate(zip(name, heard)):
        if left == right:
            continue
        initial, vowel, final = _parts(left)
        other_initial, other_vowel, other_final = _parts(right)
        if initial != other_initial:
            return False
        if vowel != other_vowel:
            if changed_vowel or not any(vowel in g and other_vowel in g for g in _VOWEL_GROUPS):
                return False
            changed_vowel = True
        # 전사 끝에 ㄱ 받침이 덧붙는 경우만 허용한다.
        if final != other_final and not (pos == len(name) - 1 and final == 0 and other_final == 1):
            return False
    return True


def _heard_name(text, names, enabled):
    address = _ADDRESS.match(text)
    if not address:
        return None
    word = address[1]
    forms = (word, word[:-1]) if word.endswith(("아", "야")) else (word,)
    candidates = {
        (name, heard)
        for name in names
        if valid_phonetic_name(name)
        for heard in forms
        if _similar(name, heard)
    }
    # 한 표기가 다른 호출명으로도 해석되면 추측하지 않는다.
    if len(candidates) == 1:
        name, heard = candidates.pop()
        if name in enabled:
            return heard
    return None


@dataclass(frozen=True)
class NameMatch:
    mentioned: bool = False
    name_only: bool = False
    explicit_call: bool = False
    heard_name: str | None = None


def match_name(text: str, names, *, phonetic_names=()) -> NameMatch:
    """일반 언급, 이름만 나온 발화, 단독 호격 또는 완전한 호출문을 구분한다."""
    if not 1 <= len(names) <= MAX_NAMES:
        return NameMatch()
    text = normalize(text)
    normalized = [normalize(n) for n in names if valid_name(n)]
    hits = [re.escape(n) for n in normalized if n in text]
    heard = None
    if not hits:
        if phonetic_names:
            heard = _heard_name(text, normalized, phonetic_names)
        if heard is None:
            return NameMatch()
        hits = [re.escape(heard)]
    name = "(?:" + "|".join(hits) + ")"
    end = r"[ ,.?!…~]*"
    request = r"[ ,]*말 ?좀 ?해 ?봐"
    vocative = rf"(?:야[ ,]*)?{name} ?[아야]"
    explicit = re.fullmatch(rf"(?:야[ ,]*{name}{request}|{vocative}(?:{request})?){end}", text)
    only = re.fullmatch(rf"(?:야[ ,]*)?{name}(?: ?[아야])?{end}", text)
    return NameMatch(True, bool(only), bool(explicit), heard)


def name_report(names, members, own_id, *, phonetic_names=()) -> str:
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
        phonetic = key in phonetic_names
        collision = any(
            key in other
            or other in key
            or (phonetic and valid_phonetic_name(other) and _similar(key, other))
            for other in public
        )
        label = name.replace("`", "｀")
        line = f"• `{label}`" + (" (기본)" if index == 0 else "")
        if phonetic:
            line += " (비슷한 발음 허용)"
        if collision:
            line += " ⚠ 다른 봇의 공개 이름과 겹칩니다."
        lines.append(line)
    lines.append("서버 캐시에 있는 봇만 비교합니다. 다른 인스턴스의 비공개 별칭은 확인할 수 없습니다.")
    return "\n".join(lines)
