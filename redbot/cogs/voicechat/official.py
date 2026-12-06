"""게임사가 공개한 한국어 게시판에서만 글을 읽는다. 질문과 검색어는 전송하지 않는다."""

import asyncio
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

import aiohttp


MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_EXCERPT = 3500
CACHE_SECONDS = 300
MAX_CACHE = 24
_KST = timezone(timedelta(hours=9))
_NEXON = "https://mabinogimobile.nexon.com"
_RIOT = "https://www.leagueoflegends.com"


@dataclass(frozen=True)
class Source:
    title: str
    url: str
    text: str


@dataclass(frozen=True)
class _Board:
    origin: str
    path: str
    article: str

    def link(self, path):
        if re.fullmatch(self.article, path):
            return self.origin + (path.rstrip("/") + "/" if self.origin == _RIOT else path)
        return None


_BOARDS = {
    "mabi": {
        "patch": _Board(_NEXON, "/News/Update", r"/News/Update/[0-9]{1,12}"),
        "notice": _Board(_NEXON, "/News/Notice", r"/News/Notice/[0-9]{1,12}"),
        "event": _Board(_NEXON, "/News/Events?headlineId=2501", r"/News/Events/[0-9]{1,12}"),
    },
    "lol": {
        "patch": _Board(
            _RIOT,
            "/ko-kr/news/tags/patch-notes/",
            r"/ko-kr/news/game-updates/(?:league-of-legends-)?patch-[a-z0-9-]{1,64}-notes/?",
        ),
        "notice": _Board(
            _RIOT,
            "/ko-kr/news/notices/",
            r"/ko-kr/news/(?:notices|announcements)/[a-z0-9-]{1,96}/?",
        ),
    },
}


def _clean(text):
    return " ".join(text.split())


class _Index(HTMLParser):
    def __init__(self, board):
        super().__init__()
        self.board = board
        self.entries = {}
        self.link = None
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag != "a" or len(self.entries) >= 40:
            return
        attrs = dict(attrs)
        self.link = self.board.link(attrs.get("href") or "")
        self.parts = []
        if self.link and self.board.origin == _RIOT:
            self.parts = [attrs.get("aria-label") or ""]

    def handle_data(self, data):
        if self.link and self.board.origin == _NEXON:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.link:
            title = _clean("".join(self.parts))
            if 0 < len(title) <= 160:
                self.entries[self.link] = title
            self.link = None


_BREAKS = {"p", "br", "li", "tr", "h2", "h3", "h4", "h5", "blockquote", "div"}
_VOID = set("area base br col embed hr img input link meta param source track wbr".split())


class _Article(HTMLParser):
    def __init__(self, board):
        super().__init__()
        self.board = board
        self.meta = {}
        self.date = ""
        self.parts = []
        self.capture = None
        self.stack = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if not self.capture:
            if tag == "meta":
                self.meta.setdefault(attrs.get("property"), attrs.get("content") or "")
            if self.board.origin == _NEXON and tag == "div":
                if attrs.get("data-type") == "thread" and "data-blockcontent" in attrs:
                    self.capture = "body"
                elif not self.parts and "date" in (attrs.get("class") or "").split():
                    self.capture = "date"
                    self.date = ""
            elif self.board.origin == _RIOT:
                if tag == "time" and not self.date and not self.parts:
                    self.date = attrs.get("datetime") or ""
                if tag == "section" and attrs.get("data-testid") in (
                    "RichTextPatchNotesBlade",
                    "ArticleRichTextBlade",
                ):
                    self.capture = "body"
        if not self.capture:
            return
        hidden = (
            (self.stack and self.stack[-1][1])
            or tag in {"script", "style", "svg", "iframe", "template", "noscript", "button"}
            or "hidden" in attrs
            or "display:none" in (attrs.get("style") or "").replace(" ", "").lower()
        )
        if not hidden and self.capture == "body":
            if tag in _BREAKS:
                self.parts.append("\n")
            elif tag in ("td", "th"):
                self.parts.append(" ")
            if tag in ("h2", "h3"):
                self.parts.append("# " if tag == "h2" else "## ")
        if tag not in _VOID:
            if len(self.stack) >= 128:
                raise ValueError("공식 글의 HTML이 너무 깊게 중첩됐습니다.")
            self.stack.append((tag, hidden))

    def handle_endtag(self, tag):
        for i in reversed(range(len(self.stack))):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                if self.capture == "body" and tag in _BREAKS:
                    self.parts.append("\n")
                if not self.stack:
                    self.capture = None
                break

    def handle_data(self, data):
        if not self.stack or self.stack[-1][1]:
            return
        if self.capture == "body":
            self.parts.append(data)
        elif len(self.date) < 200:
            self.date += data[:200]

    def source(self, url):
        title = _clean(self.meta.get("og:title", ""))
        if self.capture or self.meta.get("og:url") != url or not 0 < len(title) <= 160:
            raise ValueError("공식 글의 주소나 제목을 확인할 수 없습니다.")
        date = _clean(self.date)
        if self.board.origin == _RIOT:
            posted = datetime.fromisoformat(date)
            if posted.tzinfo is None:
                raise ValueError("공지 게시 시각의 시간대를 확인할 수 없습니다.")
            date = f"한국 게시일 {posted.astimezone(_KST):%Y-%m-%d}"
        elif self.board == _BOARDS["mabi"]["event"] and date:
            date = "일정 " + date
        else:
            posted = datetime.strptime(date[:10], "%Y.%m.%d")
            date = f"게시일 {posted:%Y-%m-%d}"
        body = "\n".join(s for line in "".join(self.parts).splitlines() if (s := _clean(line)))
        if not body or len(body) > 100_000:
            raise ValueError("공식 글의 본문을 읽을 수 없습니다.")
        return Source(title, url, date + "\n" + body)


def _keywords(query):
    words = re.findall(r"[가-힣a-z]{2,}", query.lower())
    return {re.sub(r"(?<=..)(?:은|는|이|가|을|를|도|에서|에는|에)$", "", word) for word in words} - {
        "마비노기",
        "모바일",
        "리그",
        "레전드",
        "패치",
        "노트",
        "업데이트",
        "내용",
        "공지",
        "최근",
    }


def _score(text, words):
    compact = "".join(text.lower().split())
    return sum(word in compact for word in words)


def _excerpt(source, query):
    if len(source.text) <= MAX_EXCERPT:
        return source
    date, body = source.text.split("\n", 1)
    # 헤더를 보존해야 다른 게임 모드나 챔피언의 변경 수치를 혼동하지 않는다.
    sections = []
    parent = heading = ""
    buf = ""
    for line in body.splitlines():
        if line.startswith(("# ", "## ")) or len(buf) >= 500:
            if buf:
                sections.append((heading, buf))
                buf = ""
        if line.startswith("# "):
            parent = heading = line[:100]
        elif line.startswith("## "):
            heading = parent + " / " + line[3:103]
        else:
            buf += line + "\n"
    if buf:
        sections.append((heading, buf))
    words = _keywords(query.rsplit("\n", 1)[-1])
    ranked = sorted(
        sections, key=lambda part: -(_score(part[0], words) * 2 + _score(part[1], words))
    )
    text = date + "\n본문 일부 발췌\n"
    for heading, paragraph in ranked:
        block = (heading + "\n" if heading else "") + paragraph
        room = MAX_EXCERPT - len(text)
        if len(block) > room:
            text += block[: room - 1].rsplit("\n", 1)[0] + "…"
            break
        text += block
        if len(text) >= MAX_EXCERPT:
            break
    return Source(source.title, source.url, text.strip())


def _board(game, query, previous_url):
    boards = _BOARDS.get(game, {})
    if previous_url is not None:
        for board in boards.values():
            if board.link(previous_url.removeprefix(board.origin)) == previous_url:
                return board
        return None
    if "점검" in query:
        return boards.get("notice")
    if not re.search(r"패치|업데이트|patch|update", query, re.I):
        if "이벤트" in query:
            return boards.get("event", boards.get("notice"))
        if "공지" in query or "소식" in query:
            return boards.get("notice")
    return boards.get("patch")


def _choose(entries, board, query):
    required = ""
    if "점검" in query:
        required = "점검"
    elif board == _BOARDS["lol"]["notice"] and "이벤트" in query:
        required = r"이벤트|혜택|event"
    elif board == _BOARDS["lol"]["patch"]:
        version = re.search(r"(?<![0-9])([0-9]{2}\.[0-9]{1,2})(?![0-9])", query)
        if version:
            required = re.escape(version[1]) + r"(?![0-9])"
    day = re.search(r"(?<![0-9])([0-9]{1,2})(?:/|월\s*)([0-9]{1,2})(?![0-9])", query)
    # 패치는 버전·날짜를 지정하지 않으면 제목의 단어와 무관하게 목록 순서를 따른다.
    words = (
        () if board in (_BOARDS["lol"]["patch"], _BOARDS["mabi"]["patch"]) else _keywords(query)
    )
    matches = {
        url: _score(title, words)
        for url, title in entries.items()
        if re.search(required, title + " " + url)
        and (not day or re.search(rf"(?<!\d){int(day[1])}/{int(day[2])}(?!\d)", title))
    }
    return max(matches, key=matches.get, default=None)


async def _fetch(url):
    # 공유 HTTP 클라이언트의 인증·쿠키를 사용하지 않는다. 리디렉션과 압축도 허용하지 않는다.
    async with aiohttp.ClientSession(
        auto_decompress=False,
        headers={"Accept-Encoding": "identity"},
        cookie_jar=aiohttp.DummyCookieJar(),
        timeout=aiohttp.ClientTimeout(total=8),
    ) as session:
        async with session.get(url, allow_redirects=False) as response:
            if (
                response.status != 200
                or response.content_type != "text/html"
                or response.headers.get("Content-Encoding", "identity") != "identity"
            ):
                raise ValueError("공식 게시판을 읽을 수 없습니다.")
            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                if len(data) + len(chunk) > MAX_PAGE_BYTES:
                    raise ValueError("공식 글의 크기 한도를 넘었습니다.")
                data.extend(chunk)
            return data.decode("utf-8")


def _parse(board, url, page, index):
    parser = _Index(board) if index else _Article(board)
    parser.feed(page)
    parser.close()
    return parser.entries if index else parser.source(url)


class OfficialNews:
    """질문과 무관한 공개 목록·본문만 잠시 재사용한다."""

    def __init__(self):
        self._cache = {}
        self._locks = {game: asyncio.Lock() for game in _BOARDS}

    async def _read(self, board, url, *, index=False):
        value = self._cache.get(url)
        if value and time.monotonic() < value[0]:
            return value[1]
        html = await _fetch(url)
        parsed = await asyncio.to_thread(_parse, board, url, html, index)
        self._cache.pop(url, None)
        if len(self._cache) >= MAX_CACHE:
            del self._cache[next(iter(self._cache))]
        self._cache[url] = (time.monotonic() + CACHE_SECONDS, parsed)
        return parsed

    async def lookup(self, game: str, query: str, *, previous_url=None) -> list[Source]:
        board = _board(game, query, previous_url)
        if board is None:
            return []
        try:
            async with asyncio.timeout(20), self._locks[game]:
                entries = await self._read(board, board.origin + board.path, index=True)
                # 후속 질문도 공식 목록에 있는 URL만 열고 다른 글로 조용히 바꾸지 않는다.
                url = previous_url or _choose(entries, board, query)
                if url not in entries:
                    return []
                source = await self._read(board, url)
                return [await asyncio.to_thread(_excerpt, source, query)]
        except (aiohttp.ClientError, TimeoutError, ValueError, OverflowError):
            return []
