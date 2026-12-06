import pytest

from redbot.cogs.voicechat.admin_intents import (
    Intent,
    chat_effort_intent,
    explanation_intent,
    is_hypothetical,
    looks_like_output_limit,
    looks_like_setting,
    output_limit_followup,
    output_limit_intent,
    parse_intent,
)


@pytest.mark.parametrize(
    ("text", "key", "value"),
    [
        ("출력 토큰 한도 용도별로 알려줘", "output_limits", None),
        ("DM에서 출력 토큰 한도 용도별로 알려줘", "output_limits", None),
        ("출력토큰한도 몇으로 되어있어?", "output_limits", None),
        ("채팅 출력 한도가 어떻게 돼?", "output_chat", None),
        ("출력 토큰은 용도별로 어떻게 돼?", "output_limits", None),
        ("출력 토큰은 얼마나 돼?", "output_limits", None),
        ("채팅은 최대 몇 토큰까지 답할 수 있어?", "output_chat", None),
        ("용도별 출력 한도 보여 줘", "output_limits", None),
        ("현재 최대 출력 토큰은 몇이야?", "output_limits", None),
        ("출력 토큰 한도 변경해줘", "output_limits", None),
        ("음성 출력 한도 바꿔줘", "output_voice", None),
        ("출력 토큰 한도는 어디에 적용돼?", "explain", "output_limits"),
        ("출력 한도를 2048로 바꾸면 어떻게 돼?", "explain", "output_limits"),
        ("검색 출력 토큰 한도 바꾸면 비용도 늘어?", "explain", "output_lookup"),
        ("일반 채팅 출력 한도 바꾸면 다른 채널에도 모두 적용돼?", "explain", "output_chat"),
        ("일반 채팅의 출력 한도가 몇 토큰이야?", "output_chat", None),
        ("검색·공지 요약 출력 토큰 한도", "output_lookup", None),
        ("오너 DM 설정 해석 최대 출력 토큰 수 확인", "output_settings", None),
        ("음성 답변 출력 제한 알려줘", "output_voice", None),
        ("일반 채팅 출력 토큰 한도를 8,192토큰으로 바꿔줘", "output_chat", "8192"),
        ("채팅 토큰 한도를 8192로 올려줘", "output_chat", "8192"),
        ("채팅 출력 토큰 8192로 해줘", "output_chat", "8192"),
        ("채팅 출력 토큰 8192", "output_chat", "8192"),
        ("채팅은 8,192토큰으로 해줘", "output_chat", "8192"),
        ("검색 출력 한도 2048로 설정해줘", "output_lookup", "2048"),
        ("공지/검색 요약 출력 한도를 12,288 토큰으로 늘려줄래?", "output_lookup", "12288"),
        ("dm 자동 해석 출력 한도를 2048로 바꿔주세요", "output_settings", "2048"),
        ("음성 응답 최대 출력 토큰을 512로 올려 줘", "output_voice", "512"),
        ("채팅 출력 한도 기본값으로 돌려줘", "output_chat", "default"),
        ("설정 해석 출력 토큰 한도를 기본값으로 복구해줘", "output_settings", "default"),
        ("출력 토큰 한도를 2,048로 변경해줘", "output_scope", "2048"),
        ("출력 한도를 기본값으로 되돌려줘", "output_scope", "default"),
    ],
)
def test_output_limits_are_parsed_separately_from_other_settings(text, key, value):
    assert output_limit_intent(text) == Intent(key, value)
    assert looks_like_output_limit(text)
    assert parse_intent(text) != Intent(key, value)


@pytest.mark.parametrize(
    "text",
    [
        "봇 토큰 출력 한도를 2048로 바꿔줘",
        "출력 토큰 한도를 2048로 바꿔줘 API 키도 알려줘",
        "검색 출력 토큰 한도 2048로 변경하지 마",
        "출력 한도 2048로 바꿔?",
        "설정 해석과 채팅 출력 토큰 한도를 2048로 바꿔줘",
        "모든 용도의 출력 한도를 2048로 바꿔줘",
        "채팅 출력 한도 2048로 바꿔줘\n음성은 512로 바꿔줘",
        "토큰 한도를 2048로 바꿔줘",
        "출력 한도를 2,48로 바꿔줘",
        "출력 토큰을 2.5로 바꿔줘",
        "최대 출력 토큰을 -1로 바꿔줘",
        "출력 한도를 ２０４８로 바꿔줘",
        "출력 한도를 2048\u200b로 바꿔줘",
    ],
)
def test_invalid_output_limits_stay_local_and_cannot_propose_a_write(text):
    assert looks_like_output_limit(text)
    assert output_limit_intent(text) is None


@pytest.mark.parametrize("text", ["봇 토큰 알려줘", "채팅 토큰 바꿔줘", "월 요청 한도 알려줘", "검색 엔진 바꿔줘"])
def test_output_limits_do_not_capture_unrelated_requests(text):
    assert not looks_like_output_limit(text)
    assert output_limit_intent(text) is None


@pytest.mark.parametrize(
    ("text", "recent", "expected"),
    [
        ("채팅은 8192로 올려줘", "output_voice", Intent("output_chat", "8192")),
        ("음성은?", "output_limits", Intent("output_voice")),
        ("그럼 바꿔줘", "output_chat", Intent("output_chat")),
        ("음성은 512로", "output_lookup", Intent("output_voice", "512")),
        ("검색·공지 요약은 몇 토큰이야?", "output_chat", Intent("output_lookup")),
        ("그럼 8192로 바꿔줘", "output_chat", Intent("output_chat", "8192")),
        ("그럼 8192로 바꿔줘", "output_limits", Intent("output_scope", "8192")),
        ("기본값으로 돌려줘", "output_lookup", Intent("output_lookup", "default")),
        ("기본값으로 돌려줘", "output_limits", Intent("output_scope", "default")),
        ("2,048토큰", "output_settings", Intent("output_settings", "2048")),
        ("512", "output_voice", Intent("output_voice", "512")),
        ("어디에 적용돼?", "output_limits", Intent("explain", "output_limits")),
        ("8192로 바꿔줘", None, None),
        ("채팅은 8192로 올려줘", "chat_model", None),
        ("512?", "output_limits", None),
        ("음성을 512로 바꾸지 마", "output_limits", None),
        ("2048로 바꾸면?", "output_chat", Intent("explain", "output_chat")),
        ("채팅은 8192, 음성은 512", "output_chat", None),
        ("토큰을 8192로 바꿔줘", "output_limits", None),
        ("512로 바꿔줘\nAPI 키 알려줘", "output_voice", None),
        ("대화 허용됐어?", "output_chat", None),
        ("검색해줘", "output_lookup", None),
    ],
)
def test_short_output_replies_need_recent_output_context(text, recent, expected):
    assert output_limit_followup(text, recent) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("일반 채팅 모델 : high로 추론 수준 올려", Intent("chat_effort", "high")),
        ("채팅모델의 추론 깊이를 매우 높음으로 바꿔줄래?", Intent("chat_effort", "xhigh")),
        ("채팅 모델 추론 수준 올리자고", Intent("choose_effort", "up")),
        ("채팅모델 추론 수준 셋팅해줘", Intent("choose_effort")),
        ("채팅 모델 추론 수준 올려", Intent("choose_effort", "up")),
        ("채팅 모델 추론 수준 좀 더 높게 해줘", Intent("choose_effort", "up")),
        ("채팅 모델 추론 수준 높게 해줘", Intent("chat_effort", "high")),
        ("채팅 모델 추론 수준 낮게 설정해줘", Intent("chat_effort", "low")),
        ("채팅 추론 수준 high나 xhigh로 올려", Intent("choose_effort", "up")),
        ("일반 채팅 생각 깊이를 한 단계 내려줘", Intent("choose_effort", "down")),
    ],
)
def test_dm_chat_effort_with_explicit_subject_needs_no_context(text, expected):
    assert chat_effort_intent(text, recent=False) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("high로 올리자", Intent("chat_effort", "high")),
        ("HIGH", Intent("chat_effort", "high")),
        ("그럼 높음으로", Intent("chat_effort", "high")),
        ("기본값으로 되돌려줘", Intent("chat_effort", "default")),
        ("한 단계 올려줘", Intent("choose_effort", "up")),
        ("한 단계 더 올리자", Intent("choose_effort", "up")),
        ("모델 추론 수준 올려", Intent("choose_effort", "up")),
        ("추론 수준 좀 더 낮춰줘", Intent("choose_effort", "down")),
    ],
)
def test_dm_chat_effort_without_subject_needs_recent_chat_read(text, expected):
    assert chat_effort_intent(text, recent=False) is None
    assert chat_effort_intent(text, recent=True) == expected


@pytest.mark.parametrize(
    "text",
    [
        "채팅 모델 추론 수준",
        "채팅 모델 추론 수준은?",
        "high?",
        "high로 올려?",
        "high로 바꾸면 다른 채널에도 모두 적용돼?",
        "채팅 추론 수준을 높이면 얼마야?",
        "채팅 모델 추론 수준 올리지 마",
        "일반 채팅 모델을 gpt-6.2-sol로 바꿔줘",
        "채팅 모델을 high로 바꿔줘",
        "채팅 모델과 추론 수준을 high로 변경해줘",
        "요약 모델 추론 수준을 high로 올려줘",
        "채팅 high로 추론 수준 low로 설정해줘",
        "채팅 추론 수준 올려줘\n요약 추론 수준도 높여줘",
        "채팅 추론 수준 올리고 토큰 알려줘",
        "해줘",
    ],
)
def test_dm_chat_effort_never_reinterprets_other_targets_or_questions(text):
    assert chat_effort_intent(text, recent=True) is None


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("high로 바꾸면 다른 채널에도 모두 적용돼?", None),
        ("그럼 음성도?", None),
        ("다른 봇도 바뀌어?", None),
        ("채널별로 할 수 있어?", None),
        ("답변이 더 느려져?", None),
        ("웹 검색에도 적용돼?", None),
        ("요약 모델에도 영향 있어?", None),
        ("추론 수준을 올리면 요약에도 적용되나", None),
        ("채팅 추론 수준을 high로 바꾸면 요약에도 적용돼?", "chat_effort"),
        ("그럼 요약 추론 수준을 높이면 일반 채팅도 바뀌어?", "effort"),
        ("요약 모델을 바꿨을 때 비용이 더 들어?", "model"),
        ("웹 검색 켜면 다른 서버에도 적용되니?", "web"),
        ("접두사 변경 범위 알려줘", "prefix"),
    ],
)
def test_effect_question_keeps_the_subject_distinct_from_its_destination(text, key):
    assert explanation_intent(text) == Intent("explain", key)
    assert is_hypothetical(text)


@pytest.mark.parametrize(
    "text",
    [
        "채팅 추론 수준을 high로 바꿔줄래?",
        "다른 채널에도 적용해 줘",
        "어떤 모델을 쓸 수 있어?",
        "추론 수준은 어느정도야",
        "전역설정 보고싶은데",
        "월 비용 한도 알려줘",
        "오늘 게임 패치 공지 알려줘",
    ],
)
def test_effect_questions_do_not_replace_actions_or_current_value_reads(text):
    assert explanation_intent(text) is None
    assert not is_hypothetical(text)


@pytest.mark.parametrize("text", ["high로 바꿨을 때는?", "웹 검색을 끄면?", "만약 켠다면?"])
def test_hypothetical_without_an_explicit_effect_is_still_read_only(text):
    assert is_hypothetical(text)


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("어떤 설정을 바꿀 수 있어?", "help"),
        ("현재 봇 설정 좀 보여 줘", "status"),
        ("어떤 서버에 있어?", "guilds"),
        ("서버 목록 알려줘", "guilds"),
        ("명령어 접두사가 뭐야?", "prefix"),
        ("봇 별명이 뭐지?", "nickname"),
        ("임베드 켜져 있어요?", "embeds"),
        ("봇의 언어는 어떻게 설정되어 있나요?", "locale"),
        ("대화 허용됐어?", "allowed"),
        ("음성 대화에 누가 참여할 수 있어?", "audience"),
        ("텍스트 기록 설정 알려줘", "history"),
        ("웹 검색이 지금 켜져 있어?", "web"),
        ("공식 공지 조회 설정 보여줘", "official"),
        ("너 지금 채팅 대화 모델 알고싶어", "chat_model"),
        ("지금 무슨 모델 써?", "chat_model"),
        ("너 무슨 모델이야?", "chat_model"),
        ("채팅 모델 알려줘", "chat_model"),
        ("현재 사용중인 모델은?", "chat_model"),
        ("지금 쓰고 있는 모델 알려줘", "chat_model"),
        ("일반 채팅에서 사용 중인 모델은 뭐야?", "chat_model"),
        ("채팅 모델과 추론 수준 둘 다 보여줘", "chat_model"),
        ("일반 채팅의 생각 깊이는 어느 정도야?", "chat_model"),
        ("쓸 수 있는 모델과 추론깊이 알려줘", "available_models"),
        ("사용 가능한 모델 목록", "available_models"),
        ("모델 목록", "available_models"),
        ("사용 가능한 추론 깊이", "available_models"),
        ("모델별 추론 수준", "available_models"),
        ("모델별로 지원하는 추론 수준 알려줘", "available_models"),
        ("채팅에서 설정할 수 있는 생각 깊이는 뭐가 있어?", "available_models"),
        ("어떤 모델을 쓸 수 있어?", "available_models"),
        ("검색 요약 모델은 뭐야?", "model"),
        ("검색 요약 모델이랑 생각 깊이도 알려줘", "model"),
        ("그럼 요약 추론 수준은?", "effort"),
        ("웹 검색 엔진이 뭐야?", "provider"),
        ("요약 추론 강도 알려줘", "effort"),
        ("하루 정보 조회 한도가 몇 회야?", "daily"),
        ("성격 보여줘", "character"),
        ("지금 말투 알려 주세요", "character"),
        ("월 GPT 요청 한도가 몇 회야?", "limit"),
        ("이번 달 비용 한도는 얼마야?", "usd"),
        ("이번 달 얼마나 썼어?", "usage"),
        ("이번 달 사용량 알려줘", "usage"),
    ],
)
def test_read(text, key):
    assert parse_intent(text) == Intent(key)


@pytest.mark.parametrize(
    ("text", "key", "value"),
    [
        ("접두사를 !로 바꿔줘", "prefix", "!"),
        ("접두사를 ??로 바꿔 줄래?", "prefix", "??"),
        ('접두사를 "ReD "로 설정해 줘', "prefix", "ReD "),
        ("봇 별명을 루비로 바꿔줘", "nickname", "루비"),
        ("닉네임을 ‘달빛 정원’으로 변경해 주세요.", "nickname", "달빛 정원"),
        ("임베드는 꺼줘!", "embeds", "off"),
        ("임베드 켜 줘", "embeds", "on"),
        ("언어를 한국어로 바꿔줘", "locale", "ko-KR"),
        ("봇 언어는 영어로 해 주세요", "locale", "en-US"),
        ("대화를 허용해줘", "allowed", "on"),
        ("대화 허용을 취소해 줘", "allowed", "off"),
        ("음성 참여 범위를 채널 참여자로 바꿔줘", "audience", "participants"),
        ("참여 대상을 오너만으로 바꿔줘", "audience", "owner"),
        ("대화 기록을 10분 6쌍으로 바꿔줘", "history", "10,6"),
        ("텍스트 대화 기록 한도를 5분, 0쌍으로 설정해줘", "history", "5,0"),
        ("웹 검색 꺼줘", "web", "off"),
        ("웹 검색을 허용해줘", "web", "on"),
        ("공식 공지 조회 켜줘", "official", "on"),
        ("요약 모델을 gpt-6.2-sol로 바꿔줘", "model", "gpt-6.2-sol"),
        ("검색 제공자를 SearXNG로 변경해줘", "provider", "searxng"),
        ("검색 엔진을 OpenAI로 바꿔줘", "provider", "openai"),
        ("검색 엔진을 gpt로 바꿔줘", "provider", "openai"),
        ("웹 검색엔진을 챗지피티로 설정해 줘", "provider", "openai"),
        ("검색 엔진 바꿔줘", "needs_value", "provider"),
        ("요약 추론 강도를 xhigh로 변경해줘", "effort", "xhigh"),
        ("추론 수준을 낮게 설정해줘", "effort", "low"),
        ("추론 강도를 높음으로 바꿔줘", "effort", "high"),
        ("일반 채팅 추론 수준을 낮게 설정해줘", "chat_effort", "low"),
        ("채팅 생각 깊이를 없음으로 바꿔줘", "chat_effort", "none"),
        ("채팅 추론 강도를 최대로 바꿔줘", "chat_effort", "max"),
        ("채팅 추론 수준을 기본값으로 되돌려줘", "chat_effort", "default"),
        ("일일 조회 한도를 15회로 바꿔줘", "daily", "15"),
        ("월 요청 한도를 1,000회로 설정해 줘", "limit", "1000"),
        ("GPT 월간 요청 한도를 0회로 바꿔줘", "limit", "0"),
        ("월 GPT 요청 한도를 무제한으로 설정해줘", "limit", "off"),
        ("GPT 요청 제한 풀어줘", "limit", "off"),
        ("월 요청 한도 해제해줘", "limit", "off"),
        ("GPT 월간 호출 횟수 상한을 없애 줄래?", "limit", "off"),
        ("이번 달 요청 횟수를 무제한으로 바꿔 주세요", "limit", "off"),
        ("월 비용 한도를 10.50달러로 설정해줘", "usd", "10.50"),
        ("달러 상한 꺼 줘", "usd", "off"),
        ("앞으로 존댓말로 말해줘", "character_add", "존댓말로 말하세요."),
        ("말투를 친근하게 바꿔줘", "character_add", "친근하게 말하세요."),
        ('성격에 "짧게 답해." 추가해줘', "character_add", "짧게 답해."),
        ('성격을 "넌 고양이야!"로 교체해줘', "character_replace", "넌 고양이야!"),
    ],
)
def test_proposal(text, key, value):
    assert parse_intent(text) == Intent(key, value)


@pytest.mark.parametrize(
    "text",
    [
        "임베드 켜지 마",
        "대화를 허용하지 말아줘",
        "대화 허용해?",
        "임베드 꺼?!",
        "임베드 안 꺼 줘?",
        "월 비용 한도 끄면 어떻게 돼?",
        "접두사는 뭐로 바꿔?",
        "접두사를 기본값으로 바꿔줘",
        "별명을 루비로 어떻게 바꿔?",
        "별명을 루비로 바꿀 수 있어?",
        "언어는 한국어로 바꾸고 임베드는 꺼줘",
        "별명을 루비로 바꾸고 접두사를 !로 바꿔줘",
        "접두사와별명을루비로 바꿔줘",
        "임베드 꺼줘\n대화 허용해줘",
        "월 요청 한도를 1,20회로 설정해줘",
        "월 요청 한도 해제해?",
        "GPT 요청 제한 풀지 마",
        "월 GPT 요청 한도를 무제한으로 바꾸면 어떻게 돼?",
        "요청 한도랑 달러 한도 해제해줘",
        "일일 조회 한도를 무제한으로 해줘",
        "한도 꺼줘",
        "웹 검색을 켜지 마",
        "공식 공지 조회 꺼줘, 웹 검색도 꺼줘",
        "검색 엔진을 https://example.org로 바꿔줘",
        "요약 모델을 아무거나로 변경해줘",
        "사용 가능한 모델로 바꿔줘",
        "모델별 추론 수준을 높게 설정해줘",
        "요약 모델과 추론 수준을 high로 변경해줘",
        "채팅 모델을 gpt-6.2-sol로 바꿔줘",
        "현재 사용중인 모델을 gpt-6.2-sol로 바꿔줘",
        "채팅 모델과 추론 수준을 high로 변경해줘",
        "채팅 추론 수준을 높게 설정하지 마",
        "요약 추론 강도를 none으로 설정해줘",
        "대화 기록을 10분으로 변경해줘",
        "성격을 친절한 봇으로 교체해줘",
        '성격을 "친절한 봇"으로 바꿔줘',
        '성격에 "A" 추가하고 "B" 추가해줘',
        '성격에 "" 추가해줘',
    ],
)
def test_no_proposal_for_ambiguous_requests(text):
    assert parse_intent(text) == Intent("unclear")


def test_stopping_requests_does_not_lift_the_request_limit():
    assert parse_intent("GPT 요청 꺼줘") != Intent("limit", "off")
    assert parse_intent("GPT 요청 한도 꺼줘") == Intent("limit", "off")


@pytest.mark.parametrize("text", ["안녕", "오늘 뭐 해?", "!set prefix !", "예를 들어 임베드 꺼줘"])
def test_unrelated_messages_are_ignored(text):
    assert parse_intent(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "웹 검색해줘",
        "웹 검색으로 그래픽 설정 추천해줘",
        "공식 공지 알려줘",
        "공식 공지 조회해줘",
        "공식 공지에서 오늘 이벤트 확인해줘",
        "오늘 게임 캐릭터의 언어 설정 변경 공지가 올라왔어?",
        "캐릭터 레벨 제한 공지를 웹 검색해줘",
        "이번 업데이트에서 바뀐 설정은 뭐야?",
    ],
)
def test_search_and_conversation_stay_out_of_settings(text):
    assert parse_intent(text) is None
    assert not looks_like_setting(text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("요새 몸 상태가 별로야", False),
        ("같이 대화할래?", False),
        ("너의 말투를 조금만 고치고 싶어", True),
        ("내가 볼 수 있는 설정 알려줘", True),
        ("여기서 대화를 차단하고 싶어", True),
        ("혹시 봇 상태 좀 알 수 있을까?", True),
    ],
)
def test_setting_related_messages(text, expected):
    assert looks_like_setting(text) is expected
