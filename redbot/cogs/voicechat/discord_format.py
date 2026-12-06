"""도구 선택이나 모델 호출과 독립적인 Discord 메시지 서식."""

import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

import discord

from . import scope
from .reply_lengths import MAXIMUMS
from .services import ServiceError

MAX_MESSAGE = MAXIMUMS["reply_lookup"]
MAX_HEADING_CHARS = 60
MAX_POINT_CHARS = 240
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_LINK = re.compile(r"://|www\.|(?:[a-z0-9-]+\.)+[a-z]{2,63}\b", re.ASCII | re.I)
_NEXON = re.compile(r"https://mabinogimobile\.nexon\.com/News/(?:Update|Notice|Events)/[0-9]+")
_RIOT = re.compile(r"https://www\.leagueoflegends\.com/ko-kr/news/[a-z-]+/[a-z0-9-]+/?")


def citation(url: str) -> str | None:
    # 주소를 다시 열지 않는다. 모델이 링크 문법이나 링크 대상을 고를 수도 없다.
    if not url.startswith("https://") or len(url) > 600 or re.search(r"[\s<>\\\x00-\x1f]", url):
        return None
    try:
        host = urlsplit(url).netloc.lower()
        link = quote(url, safe=":/?#&=;+,-._~%")
    except ValueError:
        return None
    if (
        not _HOST.fullmatch(host)
        or len(host) > 253
        or len(link) > 600
        or host.endswith((".local", ".localhost", ".internal", ".lan", ".arpa", ".onion"))
    ):
        return None
    label = host
    if _NEXON.fullmatch(url):
        label = "넥슨 공식 공지"
    elif _RIOT.fullmatch(url):
        label = "라이엇 공식 공지"
    return f"[{label}](<{link}>)"


def _plain(value: str, limit: int) -> str:
    if not isinstance(value, str) or len(value) > limit:
        raise ServiceError("표시할 항목의 길이를 확인하세요.")
    line = " ".join(value.split())
    line = "".join(c for c in line if unicodedata.category(c) not in ("Cc", "Cf", "Cs"))
    if not line or _LINK.search(unicodedata.normalize("NFKC", line)) or scope.is_code(line):
        raise ServiceError("게시문에 사용할 수 없는 내용입니다.")
    line = line.replace("@", "＠").replace("<", "〈").replace(">", "〉")
    return discord.utils.escape_markdown(line)


@dataclass(frozen=True)
class _Section:
    title: str
    source: str
    points: tuple[str, ...]


def section(heading: str, points: list[str], *, link: str | None = None) -> _Section:
    """표시 길이에 따라 생략될 항목도 먼저 검사한다. link는 citation()의 결과다."""
    return _Section(
        f"**{_plain(heading, MAX_HEADING_CHARS)}**",
        f" · {link}" if link else "",
        tuple(_plain(point, MAX_POINT_CHARS) for point in points),
    )


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def compose(blocks: list[_Section], *, body_limit: int = MAX_MESSAGE) -> str:
    parts = []
    message_left = MAX_MESSAGE
    body_left = body_limit
    for block in blocks:
        # 링크는 Discord 게시 길이에만 포함한다. 조건이나 결론이 잘리지 않도록 항목 전체를 남긴다.
        gap = 2 if parts else 0
        source_size = _units(block.source)
        available = min(body_left, message_left - source_size) - gap
        size = _units(block.title)
        lines = [block.title + block.source]
        for point in block.points:
            cost = _units(point) + len("\n- ")
            if size + cost > available:
                break
            lines.append("- " + point)
            size += cost
        if len(lines) == 1:
            # 제목을 뺀 첫 항목만으로도 짧은 답변과 출처를 함께 제공할 수 있다.
            if not parts and block.points and _units(block.points[0]) <= available:
                return block.points[0] + block.source
            continue
        parts.append("\n".join(lines))
        message_left -= gap + size + source_size
        body_left -= gap + size
    if parts:
        return "\n\n".join(parts)
    if blocks and blocks[0].source:
        return "설정한 답변 길이 안에 요약을 담지 못했어. 검색 요약 길이를 늘리거나 질문을 좁혀 줘." + blocks[0].source
    raise ServiceError("게시문에 표시할 수 있는 항목이 없습니다.")
