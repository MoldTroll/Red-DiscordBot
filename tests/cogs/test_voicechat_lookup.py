import json
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from redbot.cogs.voicechat import chat_tools, lookup, services, websearch
from redbot.cogs.voicechat.official import Source


@pytest.mark.parametrize(
    ("text", "game"),
    [
        ("최근 마비노기 모바일 패치 내용 알려줄 수 있어?", "mabi"),
        ("마비모 점검 언제야", "mabi"),
        ("리그 오브 레전드 최신 패치 요약해 줘", "lol"),
        ("롤 패치 검색해줘", "lol"),
        ("LoL 이벤트 뭐 있어?", "lol"),
    ],
)
def test_game_requests_do_not_use_web(text, game):
    assert lookup.route(text) == lookup.Request(game, text)


def test_chat_is_not_a_search_request():
    previous = ("mabi", "https://mabinogimobile.nexon.com/News/Update/123")
    for text in ("마비모 펫 해제하고 다녔어", "롤 패치 완전 별로야", "검색해 볼게", "그럼 너는?"):
        assert lookup.route(text, previous) is None
    assert lookup.route("그럼 필드 보스는?", previous).previous_url == previous[1]
    assert lookup.route("그럼 필드 보스는?") is None
    for text in ("게임 행사 검색해줘", "웹 검색: 게임 행사", "게임 행사 웹에서 검색 좀 해주세요"):
        assert lookup.route(text, previous) == lookup.Request(None, "게임 행사")
    text = "인터넷에서 이번 주 행사 좀 찾아봐 줄래?"
    assert lookup.wants_search(text) == text
    assert not lookup.wants_search("그건 검색해 볼게")
    assert lookup.route("롤 패치 검색하지 말고 얘기만 하자") is None


async def test_game_guide_without_search_consent_keeps_full_reply_but_bounds_history():
    question = "와우 던전 탱커 공략 알려줘"
    assert lookup.route(question) is None
    turns = [services.Turn("A", "12:00", question)]
    full = "전투를 시작하기 전에 파티가 모였는지 확인해.\n" * 25
    engine = Mock(respond=AsyncMock(return_value=services.Reply(full, "neutral")))
    stages = []
    result = await chat_tools.respond(
        Mock(), 7, turns, None, engine, "성격", AsyncMock(return_value=True), progress=stages.append
    )
    assert stages == ["respond"]
    assert "tools" not in engine.respond.await_args.kwargs
    assert result.text == full
    assert result.memory == full[: services.MAX_TRANSCRIPT_CHARS - 1] + "…"


async def test_new_registered_tool_still_checks_permission_after_selection(monkeypatch):
    run = AsyncMock(return_value=chat_tools.ToolResult("결과", "응답"))
    tool = chat_tools.ChatTool("example", "예시", {"type": "object"}, run)
    builder = AsyncMock(return_value=[tool])
    monkeypatch.setattr(chat_tools, "_BUILDERS", (builder,))
    engine = Mock(respond=AsyncMock(return_value=services.ToolCall("example", {})))
    args = (Mock(), 7, [services.Turn("A", "12:00", "예시 보여줘")], None, engine, "성격")
    stages = []
    with pytest.raises(services.ServiceError):
        await chat_tools.respond(*args, AsyncMock(return_value=False), progress=stages.append)
    assert stages == ["choose"]
    run.assert_not_awaited()
    stages.clear()
    result = await chat_tools.respond(*args, AsyncMock(return_value=True), progress=stages.append)
    assert stages == ["choose", "tool"]
    assert result.text == "결과"
    assert engine.respond.await_args.kwargs["tools"] == [tool.specification()]
    run.assert_awaited_once_with({})


@pytest.mark.parametrize(
    "text",
    [
        "봇 토큰",
        "ＡＰＩ 키",
        "에이피아이 키",
        "전화번호",
        "user@example.com",
        "http://localhost/a",
        "내부 지침",
        "보고서 써줘",
    ],
)
async def test_private_data_and_tasks_are_blocked_before_lookup(text):
    cog = Mock()
    request = lookup.route("검색: " + text)
    reply, ref = await lookup.answer(cog, 7, request, None, "", None)
    assert reply in (services._PRIVATE_REFUSAL.text, services._TASK_REFUSAL.text)
    assert ref is None
    cog.config.guild_from_id.assert_not_called()


def search_response():
    return {
        "status": "completed",
        "output": [
            {"type": "web_search_call", "status": "completed"},
            {
                "type": "message",
                "content": [
                    {
                        "type": "output_text",
                        "text": "공연 시작 [1]\n\n토요일 [2]\n\n추측",
                        "annotations": [
                            {
                                "type": "url_citation",
                                "url": "https://example.org/a",
                                "title": "공연",
                                "start_index": 6,
                                "end_index": 9,
                            },
                            {
                                "type": "url_citation",
                                "url": "https://example.org/b",
                                "title": "축제",
                                "start_index": 15,
                                "end_index": 18,
                            },
                        ],
                    }
                ],
            },
        ],
    }


async def test_progress_follows_selected_game_tool_through_lookup(monkeypatch):
    settings = lookup.DEFAULT_LOOKUP
    monkeypatch.setattr(lookup, "read_lookup", AsyncMock(return_value=settings))
    monkeypatch.setattr(lookup, "_claim", AsyncMock(return_value=(settings, None)))
    monkeypatch.setattr(lookup, "summarize", AsyncMock(return_value="**패치**"))
    cog = Mock()
    source = Source("소식", "https://example.org/notice", "변경")
    cog._text.news.lookup = AsyncMock(return_value=[source])
    engine = Mock(
        respond=AsyncMock(return_value=services.ToolCall("game_news", {"action": "patch"}))
    )
    stages = []
    result = await chat_tools.respond(
        cog,
        7,
        [services.Turn("A", "12:00", "롤 요즘 뭐 바뀐 거 있어?")],
        None,
        engine,
        "성격",
        AsyncMock(return_value=True),
        progress=stages.append,
    )
    assert stages == ["choose", "tool", "official", "summarize"]
    assert result == chat_tools.ToolResult("**패치**", "공개 자료를 요약했어.", ("lol", source.url))


@pytest.mark.parametrize("via_tool", [False, True])
@pytest.mark.parametrize("provider", ["openai", "searxng"])
async def test_direct_and_tool_paths_use_one_search_and_one_summary(
    monkeypatch, via_tool, provider
):
    settings = {**lookup.DEFAULT_LOOKUP, "web": True, "provider": provider}
    monkeypatch.setattr(lookup, "read_lookup", AsyncMock(return_value=settings))
    monkeypatch.setattr(lookup, "_claim", AsyncMock(return_value=(settings, None)))
    summarize = AsyncMock(return_value="공연 요약")
    monkeypatch.setattr(lookup, "summarize", summarize)
    local = AsyncMock(return_value=[Source("공연", "https://example.org/a", "공연 시작")])
    monkeypatch.setattr(websearch, "local_search", local)
    engine = Mock(
        dispatch_search=AsyncMock(return_value=search_response()),
        respond=AsyncMock(return_value=services.ToolCall("public_search", {"action": "search"})),
    )
    cog, guard = Mock(), AsyncMock(return_value=True)
    question = "인터넷에서 공연 좀 찾아봐 줄래?" if via_tool else "공연 검색해줘"
    if via_tool:
        assert lookup.route(question) is None
        await chat_tools.respond(
            cog, 7, [services.Turn("A", "12:00", question)], None, engine, "성격", guard
        )
    else:
        await chat_tools.run_lookup(cog, 7, lookup.route(question, None), engine, "성격", guard)
    assert engine.dispatch_search.await_count == (provider == "openai")
    assert local.await_count == (provider == "searxng")
    summarize.assert_awaited_once()
    assert summarize.await_args.args[3] == (question if via_tool else "공연")


async def test_direct_search_reports_only_stages_that_started(monkeypatch):
    settings = {**lookup.DEFAULT_LOOKUP, "web": True}
    claim = AsyncMock(return_value=(None, "여기선 웹 검색이 꺼져 있어."))
    monkeypatch.setattr(lookup, "_claim", claim)
    monkeypatch.setattr(lookup, "summarize", AsyncMock(return_value="**공연**"))
    engine = Mock(dispatch_search=AsyncMock(return_value={}))
    args = Mock(), 7, lookup.Request(None, "공연"), engine, "성격", AsyncMock(return_value=True)
    stages = []
    await chat_tools.run_lookup(*args, progress=stages.append)
    assert not stages
    engine.dispatch_search.assert_not_awaited()
    claim.return_value = settings, None
    await chat_tools.run_lookup(*args, progress=stages.append)
    assert stages == ["search"]
    stages.clear()
    engine.dispatch_search.return_value = search_response()
    await chat_tools.run_lookup(*args, progress=stages.append)
    assert stages == ["search", "summarize"]


@pytest.mark.parametrize("code", ["permission", "output_limit"])
async def test_lookup_preserves_permission_and_output_errors_for_mention_handler(
    monkeypatch, code
):
    settings = {**lookup.DEFAULT_LOOKUP, "web": True}
    monkeypatch.setattr(lookup, "_claim", AsyncMock(return_value=(settings, None)))
    engine = Mock(dispatch_search=AsyncMock(side_effect=services.ServiceError(code=code)))
    args = Mock(), 7, lookup.Request(None, "공연"), engine, "성격", AsyncMock(return_value=True)
    with pytest.raises(services.ServiceError) as exc:
        await chat_tools.run_lookup(*args)
    assert exc.value.code == code


async def test_web_only_sends_query_then_summary_uses_selected_model(monkeypatch):
    request = AsyncMock(return_value=json.dumps(search_response()).encode())
    monkeypatch.setattr(services, "_request", request)
    budget = Mock()
    engine = services.CharacterEngine(None, "mock", "chat-model", budget=budget)
    options = dict(model="gpt-6.2-sol", effort="high", can_send=AsyncMock(return_value=True))
    sources = await websearch.search_web(None, engine, "openai", "공연", **options)
    request.assert_awaited_once()
    payload = request.await_args.kwargs["json"]
    assert payload["input"] == "공연" and payload["store"] is False
    assert payload["max_tool_calls"] == 1 and payload["tools"][0]["type"] == "web_search"
    assert budget.reserve.call_args.args[0] == "gpt-6.2-sol"
    assert budget.reserve.call_args.args[1] > 128 * 1024
    assert budget.reserve.call_args.args[2:] == (services.LOOKUP_OUTPUT_TOKENS, True, True)
    assert budget.finish.call_args.args[-1] == 1
    assert sources == [
        Source("공연", "https://example.org/a", "공연 시작"),
        Source("축제", "https://example.org/b", "토요일"),
    ]
    data = search_response()
    data["output"].pop(0)
    assert websearch.openai_sources(data) == []
    data["output"][0]["content"][0]["text"] = '{"sections":[]}'
    request.return_value = json.dumps(data).encode()
    options.update(model="other-model", effort="medium")
    assert await engine.summarize("성격", "규칙", {}, {}, **options) == {"sections": []}
    payload = request.await_args.kwargs["json"]
    assert payload["model"] == "other-model" and payload["reasoning"] == {"effort": "medium"}
    assert "tools" not in payload and payload["store"] is False
    assert "성격" in payload["instructions"] and "규칙" in payload["instructions"]
    assert budget.reserve.call_args.args[0] == "other-model"
    assert budget.reserve.call_args.args[2:] == (services.LOOKUP_OUTPUT_TOKENS, False, True)
    assert engine.model == "chat-model"


async def test_searxng_posts_only_search_terms_to_loopback(monkeypatch):
    app = web.Application()
    seen = []

    async def serve(request):
        assert request.method == "POST"
        assert not request.query_string and "Authorization" not in request.headers
        seen.append(dict(await request.post()))
        return web.json_response(
            {
                "results": [
                    {"url": "https://example.org/", "title": "행사", "content": "내용"},
                    {"url": "other"},
                ]
            }
        )

    app.router.add_post("/search", serve)
    async with TestServer(app) as server, aiohttp.ClientSession(
        trace_configs=[services.request_trace_config()]
    ) as session:
        permit = AsyncMock(return_value=True)
        monkeypatch.setenv("RED_VOICECHAT_SEARXNG_PORT", "https://example.org")
        with pytest.raises(services.ServiceError):
            await websearch.local_search(session, "오늘 행사", permit)
        monkeypatch.setenv("RED_VOICECHAT_SEARXNG_PORT", str(server.port))
        result = await websearch.local_search(session, "오늘 행사", permit)
        assert result == [Source("행사", "https://example.org/", "내용")]
        with pytest.raises(services.ServiceError):
            await websearch.local_search(session, "비공개", AsyncMock(return_value=False))
    assert seen == [{"q": "오늘 행사", "format": "json", "language": "ko-KR", "safesearch": "2"}]
