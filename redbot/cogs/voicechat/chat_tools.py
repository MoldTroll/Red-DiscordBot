"""한 멘션에 제안할 도구와, 봇이 승인한 실행 경로를 묶는다."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from . import lookup
from .services import MAX_TRANSCRIPT_CHARS, ServiceError, ToolCall


@dataclass(frozen=True)
class ToolResult:
    text: str
    memory: str
    reference: tuple[str, str] | None = None


@dataclass(frozen=True)
class ChatTool:
    """도구를 추가할 때는 인자 검증과 실행 권한 확인도 함께 구현한다."""

    name: str
    description: str
    parameters: dict
    execute: Callable[[dict], Awaitable[ToolResult]]

    def specification(self):
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
            "strict": True,
        }


async def run_lookup(cog, guild, request, engine, character, can_send, *, progress=None):
    text, reference = await lookup.answer(
        cog, guild, request, engine, character, can_send, progress=progress
    )
    # 외부 자료·링크·긴 마크다운은 일반 채팅 문맥에 다시 넣지 않는다.
    memory = "공개 자료를 요약했어." if text.startswith("**") else text.split(" [")[0]
    return ToolResult(text, memory, reference)


async def lookup_tools(
    cog, guild, question, previous, engine, character, can_send, *, progress=None
):
    if lookup.declined(question):
        return []
    game = lookup.game_for(question)
    web = lookup.wants_search(question)
    if not game and not previous and not web:
        return []
    settings = await lookup.read_lookup(cog, guild)
    offers = []

    def offer(name, description, choices):
        async def execute(arguments):
            # 모델은 미리 정한 작업만 선택한다. 검색어, 서버, URL을 지정할 수 없다.
            action = arguments.get("action")
            if (
                set(arguments) != {"action"}
                or not isinstance(action, str)
                or action not in choices
            ):
                raise ServiceError("Invalid lookup operation.")
            return await run_lookup(
                cog, guild, choices[action], engine, character, can_send, progress=progress
            )

        offers.append(
            ChatTool(
                name,
                description,
                {
                    "type": "object",
                    "properties": {"action": {"type": "string", "enum": list(choices)}},
                    "required": ["action"],
                    "additionalProperties": False,
                },
                execute,
            )
        )

    if settings["official"] and (game or previous):
        game = game or previous[0]
        name = "마비노기 모바일" if game == "mabi" else "리그 오브 레전드"
        choices = {
            kind: lookup.Request(game, keyword + "\n" + question)
            for kind, keyword in (
                ("patch", "패치"),
                ("notice", "공지"),
                ("event", "이벤트"),
                ("maintenance", "점검"),
            )
        }
        if previous and previous[0] == game and previous[1]:
            choices["same_article"] = lookup.Request(game, question, previous[1])
        offer(
            "game_news",
            f"{name} 최신 변경 사항·공지·일정을 확인한다. "
            "직전 글의 다른 내용을 물으면 same_article을 선택한다. 게임 잡담에는 쓰지 않는다.",
            choices,
        )
    if settings["web"] and web:
        offer(
            "public_search",
            "사용자가 지금 웹에서 찾아달라고 요청한 공개 정보만 검색한다.",
            {"search": lookup.Request(None, web)},
        )
    return offers


# 이 목록에 등록된 코드만 실행한다. 외부 페이지나 캐릭터 파일은 도구를 추가할 수 없다.
_BUILDERS = (lookup_tools,)


async def respond(
    cog, guild, turns, previous, engine, character, can_send, *, effort=None, progress=None
):
    question = turns[-1].text
    if previous is None:
        # 다른 사람이 언급한 게임을 질문자의 게임으로 오해하지 않도록 직전 본인 발화만 쓴다.
        own = next((t for t in reversed(turns[:-1]) if t.speaker == turns[-1].speaker), None)
        if own and (game := lookup.game_for(own.text)):
            previous = game, None
    tools = {}
    for builder in _BUILDERS:
        for tool in await builder(
            cog, guild, question, previous, engine, character, can_send, progress=progress
        ):
            if tool.name in tools:
                raise ServiceError("Duplicate chat tool.")
            tools[tool.name] = tool
    options = {} if effort is None else {"effort": effort}
    if tools:
        if refusal := lookup.refusal_for(question):
            return ToolResult(refusal, refusal)
        options["tools"] = [tool.specification() for tool in tools.values()]
    if progress:
        progress("choose" if tools else "respond")
    reply = await engine.respond(character, turns, can_send=can_send, **options)
    if not isinstance(reply, ToolCall):
        memory = reply.text
        if len(memory) > MAX_TRANSCRIPT_CHARS:
            memory = memory[: MAX_TRANSCRIPT_CHARS - 1] + "…"
        return ToolResult(reply.text, memory)
    if reply.name not in tools:
        raise ServiceError("Invalid chat tool.")
    if not await can_send():
        raise ServiceError("Chat tool is no longer permitted.", code="permission")
    if progress:
        progress("tool")
    return await tools[reply.name].execute(reply.arguments)
