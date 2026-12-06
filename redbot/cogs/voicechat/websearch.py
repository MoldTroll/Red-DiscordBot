"""공개 검색어만 전달한다. 검색 결과 URL에는 봇이 접속하지 않는다."""

import json
import os
import re

import aiohttp

from .official import Source
from .services import SendGuard, ServiceError, _body


def openai_sources(result):
    """검색을 실제로 수행하고 URL 인용이 붙은 구간만 자료로 사용한다."""
    output = result.get("output")
    if result.get("status") != "completed" or not isinstance(output, list):
        return []
    calls = [
        item for item in output if isinstance(item, dict) and item.get("type") == "web_search_call"
    ]
    if len(calls) != 1 or calls[0].get("status") != "completed":
        return []
    sources = {}
    for item in output:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for part in item.get("content") or []:
            if not isinstance(part, dict) or part.get("type") != "output_text":
                continue
            text = part.get("text")
            if not isinstance(text, str):
                continue
            previous = 0
            for ref in part.get("annotations") or []:
                if not isinstance(ref, dict) or ref.get("type") != "url_citation":
                    continue
                start, end = ref.get("start_index"), ref.get("end_index")
                if (
                    type(start) is not int
                    or type(end) is not int
                    or not previous <= start < end <= len(text)
                ):
                    continue
                # 인용 사이의 마지막 단락을 해당 URL과 묶는다. 링크는 모델이 쓴 본문에서 찾지 않는다.
                excerpt = text[previous:start].rstrip().rsplit("\n\n", 1)[-1].strip(" \n()[]")
                previous = end
                url, title = ref.get("url"), ref.get("title")
                if not isinstance(url, str) or not isinstance(title, str) or not excerpt:
                    continue
                if url in sources:
                    excerpt = sources[url].text + "\n" + excerpt
                sources[url] = Source(title, url, excerpt[:1500])
    return list(sources.values())[:5]


def searxng_port():
    value = os.environ.get("RED_VOICECHAT_SEARXNG_PORT", "")
    if re.fullmatch(r"[0-9]{4,5}", value) and 1024 <= int(value) <= 65535:
        return int(value)
    return None


async def local_search(session, query, can_send):
    port = searxng_port()
    if not port:
        raise ServiceError("자체 검색 서버의 포트가 설정되어 있지 않습니다.")
    # 호스트 관리자가 지정한 루프백 포트만 허용한다. 검색어가 접근 로그 URL에 남지 않게 POST한다.
    if not await can_send():
        raise ServiceError("Search is no longer permitted.")
    async with session.post(
        f"http://127.0.0.1:{port}/search",
        data={"q": query, "format": "json", "language": "ko-KR", "safesearch": "2"},
        headers={"Accept-Encoding": "identity"},
        allow_redirects=False,
        timeout=aiohttp.ClientTimeout(total=12),
        trace_request_ctx=SendGuard(can_send),
    ) as response:
        if response.status != 200 or response.content_type != "application/json":
            raise ServiceError("자체 검색 결과를 확인할 수 없습니다.")
        data = json.loads(await _body(response, 256 * 1024))
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        return []
    return [
        Source(row["title"][:200], row["url"], row["content"][:1500])
        for row in data["results"][:10]
        if isinstance(row, dict)
        and all(isinstance(row.get(k), str) and row[k] for k in ("title", "url", "content"))
    ][:5]
