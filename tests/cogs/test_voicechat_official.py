import asyncio
from unittest.mock import AsyncMock, MagicMock, call

import pytest

from redbot.cogs.voicechat import official


NEXON = "https://mabinogimobile.nexon.com"
RIOT = "https://www.leagueoflegends.com"
PATCH = NEXON + "/News/Update/123"
PATCH_INDEX = """
<a href="//other.example/News/Update/88">다른 도메인</a>
<a href="/News/Update/123?preview">미리보기</a>
<a href="/News/Update/../Notice/123">다른 경로</a>
<a href="/News/Update/123"><span>12/3(목) 업데이트 노트</span></a>
"""


def article(url, body):
    return (
        f'<meta property="og:url" content="{url}"><meta property="og:title" content="공식 제목">{body}'
    )


def nexon(url, date="2026.12.02 18:00"):
    return article(
        url,
        f"""
        <div class="date"><span>{date}</span></div>
        <div class="content" data-type="thread" data-blockmsg>차단 안내</div>
        <div class="content" data-type="thread" data-blockcontent>
          <p><b>12월 3일</b> 적용</p><p>필드 보스 미션 수정</p>
          <script>실행</script><iframe>외부 자료</iframe>
          <span style="display: none">숨긴 글</span><i hidden>숨긴 문장</i>
        </div>
        <div class="content" data-type="comment" data-blockcontent>댓글</div>
        <div class="date">2026.12.05</div>
        """,
    )


@pytest.fixture
def fetch(monkeypatch):
    request = AsyncMock()
    monkeypatch.setattr(official, "_fetch", request)
    return request


async def test_fetch_only_listed_articles_and_share_public_cache(fetch):
    fetch.side_effect = [PATCH_INDEX, nexon(PATCH)]
    news = official.OfficialNews()
    a, b = await asyncio.gather(
        news.lookup("mabi", "내 부캐 마비노기 모바일 최근 패치"),
        news.lookup("mabi", "12월 3일 업데이트"),
    )
    assert a == b == [official.Source("공식 제목", PATCH, "게시일 2026-12-02\n12월 3일 적용\n필드 보스 미션 수정")]
    assert await news.lookup("mabi", "필드 보스는?", previous_url=PATCH) == a
    assert not await news.lookup("mabi", "12/4 패치")
    assert not await news.lookup("mabi", "후속 질문", previous_url=PATCH + "4")
    assert fetch.await_args_list == [call(NEXON + "/News/Update"), call(PATCH)]
    assert "부캐" not in repr(news._cache)


@pytest.mark.parametrize(
    ("game", "url"),
    [
        ("mabi", PATCH + "?from=123"),
        ("mabi", NEXON + "@other.example/News/Update/1"),
        ("mabi", "http://127.0.0.1/News/Update/1"),
        ("mabi", "/News/Update/1"),
        ("lol", PATCH),
        ("lol", RIOT + "/ko-kr/news/announcements/../other/"),
        ("other", None),
    ],
)
async def test_untrusted_previous_url_is_never_opened(game, url, fetch):
    assert not await official.OfficialNews().lookup(game, "최근 공지", previous_url=url)
    fetch.assert_not_awaited()


async def test_riot_followup_selects_header_and_numbers_from_same_patch(fetch):
    prefix = "/ko-kr/news/game-updates/league-of-legends-patch-"
    url = RIOT + prefix + "26-23-notes/"
    index = "".join(
        f'<a aria-label="26.{n} 패치 노트" href="{prefix}26-{n}-notes"></a>' for n in (24, 23)
    )
    body = (
        '<time dateTime="2026-11-17T19:00:00.000Z"></time>'
        '<section data-testid="RichTextPatchNotesBlade">'
        + "<p>겨울 맵이 적용됩니다.</p>" * 400
        + '<h2>챔피언</h2><h3><a href="https://other.example">애니</a></h3>'
        "<h4>R - 소환: 티버</h4><ul><li>체력 3,500 ⇒ 4,000</li></ul>"
        "</section><section>관련 게시글</section>"
    )
    fetch.side_effect = [index, article(url, body)]
    news = official.OfficialNews()
    first = (await news.lookup("lol", "롤26.23 패치"))[0]
    assert first.url == url and len(first.text) <= official.MAX_EXCERPT
    second = (await news.lookup("lol", "롤 패치\n그럼 애니는?", previous_url=url))[0]
    assert second.text.startswith("한국 게시일 2026-11-18")
    assert "챔피언 / 애니\nR - 소환: 티버\n체력 3,500 ⇒ 4,000" in second.text
    assert "other.example" not in second.text and "관련 게시글" not in second.text
    assert not await news.lookup("lol", "26.2 패치")
    assert fetch.await_args_list == [call(RIOT + "/ko-kr/news/tags/patch-notes/"), call(url)]


async def test_maintenance_and_event_boards(fetch):
    notice = NEXON + "/News/Notice/3"
    event = NEXON + "/News/Events/5"
    fetch.side_effect = [
        '<a href="/News/Notice/4">상점 안내</a><a href="/News/Notice/3">정기점검</a>',
        nexon(notice),
        '<a href="/News/Events/5">이벤트</a>',
        nexon(event, date="12월 4일 ~ 12월 6일"),
        '<a aria-label="PC방 혜택" href="/ko-kr/news/announcements/pcb-event/"></a>',
    ]
    news = official.OfficialNews()
    assert (await news.lookup("mabi", "정기점검"))[0].url == notice
    assert (await news.lookup("mabi", "이벤트"))[0].text.startswith("일정 12월 4일")
    assert not await news.lookup("lol", "점검")
    assert fetch.await_args_list == [
        call(NEXON + "/News/Notice"),
        call(notice),
        call(NEXON + "/News/Events?headlineId=2501"),
        call(event),
        call(RIOT + "/ko-kr/news/notices/"),
    ]


@pytest.mark.parametrize(
    "response",
    [nexon(PATCH + "1"), article(PATCH, "댓글만"), nexon(PATCH, date=""), TimeoutError()],
)
async def test_incomplete_or_unavailable_article(fetch, response):
    fetch.side_effect = [PATCH_INDEX, response]
    assert not await official.OfficialNews().lookup("mabi", "최근 패치")


async def test_cache_expiry_and_pinned_article_removed(fetch, monkeypatch):
    monkeypatch.setattr(official, "CACHE_SECONDS", 0)
    monkeypatch.setattr(official, "MAX_CACHE", 2)
    newer = PATCH_INDEX.replace("123", "456")
    new_url = PATCH.replace("123", "456")
    fetch.side_effect = [PATCH_INDEX, nexon(PATCH), newer, newer, nexon(new_url)]
    news = official.OfficialNews()
    assert (await news.lookup("mabi", "최근 패치"))[0].url == PATCH
    assert not await news.lookup("mabi", "관련 질문", previous_url=PATCH)
    assert (await news.lookup("mabi", "최근 패치"))[0].url == new_url
    assert len(news._cache) == 2


@pytest.mark.parametrize("status,encoding", [(302, "identity"), (200, "gzip"), (200, "identity")])
async def test_reject_redirect_compression_or_excess_bytes(monkeypatch, status, encoding):
    factory = MagicMock()
    session = factory.return_value.__aenter__.return_value
    session.get = MagicMock()
    reply = session.get.return_value.__aenter__.return_value
    reply.status = status
    reply.content_type = "text/html"
    reply.headers = {"Content-Encoding": encoding}

    async def chunks(size):
        yield b"12"
        yield b"34"

    reply.content.iter_chunked = chunks
    monkeypatch.setattr(official.aiohttp, "ClientSession", factory)
    monkeypatch.setattr(official, "MAX_PAGE_BYTES", 3)
    with pytest.raises(ValueError):
        await official._fetch(PATCH)
    session.get.assert_called_once_with(PATCH, allow_redirects=False)
    assert not factory.call_args.kwargs["auto_decompress"]
