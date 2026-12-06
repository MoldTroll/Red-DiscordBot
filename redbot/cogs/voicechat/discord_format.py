"""도구 선택이나 모델 호출과 독립적인 Discord 메시지 서식."""

import re
import unicodedata
from urllib.parse import quote, urlsplit

import discord

from . import scope
from .services import ServiceError

MAX_MESSAGE = 1900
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


def section(heading: str, points: list[str], *, link: str | None = None) -> str:
    """제목과 목록을 만든다. link에는 citation()이 확인한 링크만 전달한다."""
    title = f"**{_plain(heading, 60)}**"
    if link:
        title += f" · {link}"
    return "\n".join([title, *("- " + _plain(point, 240) for point in points)])


def compose(blocks: list[str]) -> str:
    message = ""
    for block in blocks:
        # 제목·출처와 첫 항목은 함께 두고, 넘치는 뒷부분만 항목 단위로 덜어낸다.
        lines = block.split("\n")
        while lines:
            combined = (message + "\n\n" + "\n".join(lines)).strip()
            if len(combined.encode("utf-16-le")) // 2 <= MAX_MESSAGE:
                message = combined
                break
            if len(lines) <= 2:
                break
            lines.pop()
    if not message:
        raise ServiceError("게시문에 표시할 수 있는 항목이 없습니다.")
    return message
