"""봇 소유자의 요청 한 문장에서 조회 대상이나 확인할 변경 제안을 추출한다."""

import re
from dataclasses import dataclass

from .budget import valid_model


@dataclass(frozen=True)
class Intent:
    key: str
    value: str | None = None


_MONTH = r"(?:(?:이번 *달|월간?) *(?:GPT *)?|GPT *(?:월간? *)?)?"
_REQUEST_COUNT = r"(?:요청|호출)(?: *횟수)?"
_LOOKUP = r"(?:(?:웹 *)?검색|(?:(?:공지|정보) *)?조회)"
_DAY = r"(?:일일|하루)"
_TOGGLE_INFO = r"설정|기능|상태|(?:허용|사용|활성화) *여부"
_TOGGLES = {"allowed", "embeds", "web", "official"}
_PROVIDERS = {
    "openai": "openai",
    "오픈에이아이": "openai",
    "gpt": "openai",
    "지피티": "openai",
    "chatgpt": "openai",
    "챗지피티": "openai",
    "searxng": "searxng",
    "자체 검색": "searxng",
}
_MODEL = r"(?:모델|모형)"
_EFFORT = r"(?:추론 *(?:강도|수준|노력|깊이|레벨)|생각의? *(?:깊이|수준))"
_CHAT = r"(?:(?:일반 *)?(?:채팅(?: *대화)?|대화)|일반)"
_SUMMARY = r"(?:(?:(?:웹 *)?검색|(?:공식 *)?공지(?: *조회)?|정보 *조회)(?: *요약)?|(?:조회 *)?요약)"
_FOLLOWUP = r"(?:(?:그럼|그러면) +)?(?:(?:너는?|너의|네) +)?(?:(?:현재|지금) +)?"
_JOIN = r" *(?:과|와|이?랑|하고|및|의|[,·/]|그리고)? *"
_MODEL_EFFORT = rf"(?:{_MODEL}{_JOIN}{_EFFORT}|{_EFFORT}{_JOIN}{_MODEL})"
_AVAILABLE = r"(?:(?:쓸|사용할|설정할|선택할) *수 *있는|(?:(?:사용|설정|선택|지원) *)?가능한|지원(?:하는|되는)?)"
_LIST = r"(?:목록|종류|리스트|옵션)"
_MODEL_OPTIONS = rf"(?:{_MODEL_EFFORT}|{_MODEL}|{_EFFORT})"
_TOPICS = {
    "guilds": r"(?:참여한 *|가입한 *)?서버 *목록",
    "available_models": (
        rf"{_FOLLOWUP}(?:(?:{_CHAT}|{_SUMMARY})(?:에서|용|의)? *)?"
        rf"(?:(?:{_AVAILABLE} *)?{_MODEL} *별로? *(?:{_AVAILABLE} *)?{_EFFORT}(?: *{_LIST})?"
        rf"|{_AVAILABLE} *(?:(?:{_CHAT}|{_SUMMARY}) *)?{_MODEL_OPTIONS}(?: *{_LIST})?"
        rf"|{_MODEL_OPTIONS} *{_LIST})"
    ),
    "status": r"(?:(?:전체|전역|모든|서버) *)?(?:설정|상태)",
    "prefix": r"(?:명령어? *)?(?:접두사|프리픽스)",
    "nickname": r"(?:서버 *)?(?:별명|닉네임)",
    "embeds": r"임베드(?: *(?:응답|출력|사용))?",
    "locale": r"(?:응답 *)?언어",
    "character": r"(?:캐릭터 *(?:성격|말투)|성격|말투|캐릭터)",
    "audience": r"(?:음성 *(?:대화 *)?)?참여 *(?:범위|대상)",
    "history": r"(?:텍스트 *(?:대화 *)?|대화 *)기록(?: *(?:한도|설정))?",
    "chat_model": (
        rf"{_FOLLOWUP}"
        rf"(?:(?:{_CHAT}(?:의|에서)? *)?(?:사용 *중인 *|쓰고 *있는 *)?"
        rf"(?:{_MODEL_EFFORT}|(?:무슨 *|어떤 *)?{_MODEL})"
        rf"|{_CHAT}의? *{_EFFORT})"
    ),
    "allowed": r"(?:대화|보이스챗|VoiceChat)(?: *허용 *여부)?",
    "daily": rf"(?:{_DAY} *(?:{_LOOKUP} *)?|{_LOOKUP} *{_DAY} *)(?:횟수 *)?(?:한도|제한|상한)",
    "model": rf"{_FOLLOWUP}{_SUMMARY}의? *(?:{_MODEL_EFFORT}|{_MODEL})",
    "effort": rf"{_FOLLOWUP}(?:{_SUMMARY}의? *)?{_EFFORT}",
    "provider": r"(?:웹 *)?검색 *(?:엔진|제공자)",
    "web": rf"웹 *검색(?: *(?:{_TOGGLE_INFO}))?",
    "official": rf"공식 *공지(?: *(?:조회|검색))?(?: *(?:{_TOGGLE_INFO}))?",
    "usd": _MONTH + r"(?:(?:달러|비용|금액|요금) *(?:상한|한도|제한)|예산)",
    "limit": _MONTH + rf"(?:(?:{_REQUEST_COUNT}|횟수) *)?(?:상한|한도|제한)",
    "usage": _MONTH + r"(?:사용량|요청 *횟수)",
}
_TOPIC = re.compile("|".join(f"(?P<{key}>{expr})" for key, expr in _TOPICS.items()), re.I)
_INTRO = re.compile(r"^(?:(?:현재|지금|봇의?) +)+")
_PLEASE = r"(?: *(?:줘요?|주세요|주실래요|줄래요?))?"
_CHANGE = rf"(?:좀 *)?(?:바꿔|설정해|변경해|해){_PLEASE}"
_UNLIMITED_REQUESTS = re.compile(
    rf"{_MONTH}{_REQUEST_COUNT}(?: *(?P<cap>상한|한도|제한))?(?:을|를|은|는)? *(?:좀 *)?"
    rf"(?:(?:무제한 *으?로|제한 *없이) *{_CHANGE}|(?P<remove>꺼|풀어|해제해|없애){_PLEASE})",
    re.I,
)
_QUERY = (
    rf"(?:(?:현재|지금|좀) *)?(?:(?:알려|보여|조회해|확인해){_PLEASE}|"
    r"(?:보고|알고) *싶(?:어|은데)요?|궁금해요?|어느 *정도(?:야|예요|지|인가요)?|"
    r"(?:뭐|몇 *회|얼마)(?:야|예요|지)|허용(?:됐어|돼|되나요)|"
    r"(?:(?:어떻게|뭐로) *(?:설정 *)?(?:되어|돼)|켜져|꺼져|허용돼) *있(?:어|어요|나요))?"
)
_QUOTES = {'"': '"', "'": "'", "`": "`", "“": "”", "‘": "’"}
_STYLE = r"(?:(?:좀 *더|항상) *)?(?:존댓말로|반말로|짧게|길게|[가-힣]{1,6}(?:하게|스럽게))"
_EFFORTS = {
    "낮음": "low",
    "보통": "medium",
    "중간": "medium",
    "높음": "high",
    "매우 높음": "xhigh",
    "최고": "xhigh",
    "최대": "xhigh",
}
_CHAT_EFFORTS = {
    **_EFFORTS,
    "기본": "default",
    "기본값": "default",
    "없음": "none",
    "매우높음": "xhigh",
    "최고": "max",
    "최대": "max",
}
_DM_LEVELS = {**_CHAT_EFFORTS, "높게": "high", "매우 높게": "xhigh", "낮게": "low"}
_LEVEL = "|".join(sorted(_DM_LEVELS.keys() | set(_DM_LEVELS.values())))
_DM_EFFORT = re.compile(
    r"(?:(?:그럼|그러면) *)?"
    rf"(?:(?:(?P<chat>{_CHAT})의? *)?(?:{_MODEL}의? *)?(?:[:：] *)?"
    rf"(?:(?P<before>{_LEVEL}) *으?로 *)?{_EFFORT}(?:을|를|은|는)? *(?:[:：] *)?)?"
    rf"(?:(?P<after>{_LEVEL})(?: *(?:이?나|또는|/) *(?P<other>{_LEVEL}))?(?: *으?로)? *)?"
    r"(?:(?:(?:(?:좀|조금|한 *단계만?) *)?(?:더 *)?"
    r"(?:(?P<up>올려|높여|더 *높게 *해|(?:올리|높이)자(?:고)?)"
    r"|(?P<down>내려|낮춰|더 *낮게 *해|(?:내리|낮추)자(?:고)?))"
    rf"|(?P<set>바꿔|(?:변경|설정|셋팅|세팅)해|바꾸자(?:고)?|해|되돌려|돌려)){_PLEASE})?"
)
_CONDITIONAL = re.compile(
    r"만약|가정하|다면|다고 *하면|(?:바꾸|바뀌|높이|낮추|올리|내리|켜|끄|쓰|되돌리|늘리|줄이|"
    r"(?:변경|설정|적용|사용|전환|허용|차단) *하|로 *하)(?:면|려면|게 *되면)"
    r"|(?:바꿔|올려|내려|높여|낮춰|켜|꺼)(?:도| *놓으면)"
    r"|(?:바꿀|바꿨을|올렸을|높였을|켰을|껐을|(?:변경|설정|적용|사용) *(?:할|했을)) *(?:때|경우)"
)
_DESTINATION = r"(?:채널|서버|봇|음성(?: *대화)?|채팅|검색|요약|공지|DM|디엠)"
_SCOPE_QUESTION = re.compile(
    rf"{_DESTINATION} *(?:별로|마다|(?:에서?)?(?:만|도)|까지)|전역(?:이야|인가)"
    r"|(?:적용|반영|변경) *범위|(?:적용|반영|공유) *(?:돼|되|안 *돼)|영향",
    re.I,
)
_EFFECT = re.compile(
    r"달라|바뀌|차이|효과|어디까지|어떻게 *[되돼]|비용|요금|과금|돈|(?:더 *)?비싸|"
    r"(?:(?:답변|응답|반응)(?:은|는|이|도)? *)?(?:더 *)?(?:느려|느리|빨라|속도|시간|오래 *걸)"
)
_OUTPUT_PURPOSES = {
    "output_chat": rf"(?:{_CHAT}|텍스트 *(?:채팅|대화))(?: *(?:답변|응답))?",
    "output_lookup": rf"(?:검색 *(?:[·/]|및|과) *공지|공지 *(?:[·/]|및|와) *검색)(?: *요약)?|{_SUMMARY}|조회",
    "output_settings": (
        r"(?:(?:봇 *)?(?:오너|소유자) *)?"
        r"(?:(?:DM|디엠)(?: *설정)?(?: *(?:자동 *)?해석)?|(?:AI *)?설정 *(?:해석|도우미))"
    ),
    "output_voice": r"음성(?: *대화)?(?: *(?:답변|응답))?",
}
_OUTPUT_PURPOSE = "|".join(f"(?P<{key}>{expr})" for key, expr in _OUTPUT_PURPOSES.items())
_OUTPUT_ALL = r"(?:용도 *별로?|모든 *용도의?|전체)"
_OUTPUT_LIMIT = r"(?:한도|제한|상한)"
_OUTPUT_AMOUNT = (
    r"(?:최대 *)?(?:몇 *(?:토큰|개)?|얼마)"
    r"(?:야|이야|지|이지|예요|이에요|인가요|으?로 *(?:설정 *)?(?:돼|되어) *있(?:어|어요|나요))?"
    r"|(?:어떻게|얼마나|몇 *토큰(?:까지)?) *(?:돼요?|되나요)"
)
_OUTPUT_REQUEST = re.compile(
    rf"{_FOLLOWUP}(?:(?:오너 *)?(?:DM|디엠)에서 *)?"
    rf"(?:(?:(?:{_OUTPUT_PURPOSE})(?:용|의|은|는)?|(?P<all>{_OUTPUT_ALL})) *)?"
    r"(?:(?P<capacity>(?:최대 *)?몇 *토큰(?:까지)? *(?:답할|답변할|응답할|출력할) *수 *있(?:어|어요|나요))"
    rf"|(?:(?:최대 *)?출력 *(?:토큰(?: *수)?(?: *{_OUTPUT_LIMIT})?|{_OUTPUT_LIMIT})"
    rf"|(?P<short>토큰 *{_OUTPUT_LIMIT}|(?=[0-9,]+ *토큰)))"
    r"(?:을|를|은|는|이|가|도)? *(?P<request>.*))",
    re.I,
)
_OUTPUT_FOLLOWUP = re.compile(
    rf"{_FOLLOWUP}(?:(?:{_OUTPUT_PURPOSE})(?:을|를|은|는|도)? *)?(?P<request>.*)", re.I
)
_OUTPUT_ACTION = rf"(?:{_CHANGE}|(?:올려|늘려|높여|내려|줄여|낮춰){_PLEASE})"


_REPLY_PURPOSES = {
    "reply_voice": r"음성(?: *채팅| *대화)?",
    "reply_chat": rf"{_CHAT}|텍스트(?: *채팅| *대화)?",
    "reply_lookup": _OUTPUT_PURPOSES["output_lookup"],
}
_REPLY_PURPOSE = "|".join(f"(?P<{key}>{expr})" for key, expr in _REPLY_PURPOSES.items())
_REPLY_REQUEST = re.compile(
    rf"{_FOLLOWUP}(?:앞으로는? *)?(?:(?:{_REPLY_PURPOSE})(?:의|은|는|을|를|도)? *)?"
    r"(?:(?P<answer>답변|응답|대답|답장)(?:의|은|는|을|를)? *)?"
    r"(?:(?:최대 *)?(?P<length>글자 *수|글자 *(?:한도|제한)|분량|길이)"
    rf"(?: *{_OUTPUT_LIMIT})?(?:을|를|은|는|이|가)? *)?(?P<request>.*)"
)
_REPLY_NUMBER = r"[0-9]{1,9}|[1-9][0-9]{0,2}(?:,[0-9]{3}){1,2}"
_REPLY_UNIT = r"(?:글자|자)"
_REPLY_VALUE = re.compile(
    rf"(?:최대 *)?(?P<number>{_REPLY_NUMBER}) *(?P<unit>{_REPLY_UNIT})? *"
    rf"(?:(?:이내|까지|이하) *)?(?:으?로 *)?(?:{_OUTPUT_ACTION}|제한해{_PLEASE})?"
)
_REPLY_RESET = re.compile(
    rf"(?:기본값?|default)(?: *으?로 *(?:{_CHANGE}|(?:되돌려|돌려|복구해){_PLEASE})?)?|초기화해{_PLEASE}",
    re.I,
)


def reply_length_intent(
    text: str, recent_key: str | None = None, *, in_chat: bool = False
) -> Intent | None:
    """글자 수와 출력 토큰은 서로 다른 설정이다. 단위 생략은 문맥이 분명할 때만 허용한다."""
    body = text.strip().rstrip(" .!?。！？~")
    match = _REPLY_REQUEST.fullmatch(body)
    if not match or not body:
        return None
    purpose = next((key for key in _REPLY_PURPOSES if match[key]), None)
    recent = recent_key == "reply_lengths" or recent_key in _REPLY_PURPOSES
    request = match["request"]
    if recent and not match["length"] and not purpose:
        limit = re.fullmatch(rf"(?:그 *)?{_OUTPUT_LIMIT}(?:을|를|은|는|이|가|도)? *(.*)", request)
        if limit:
            request = limit[1]
            if re.search(r"회|달러|토큰", request):
                return Intent(recent_key)
    change = _REPLY_VALUE.fullmatch(request)
    amount = re.fullmatch(rf"(?:최대 *)?몇 *{_REPLY_UNIT}(?:까지)?(?:야|지|예요|인가요| *가능해요?)?", request)
    direction = re.fullmatch(
        rf"(?:항상 *)?(?:좀 *)?(?:더 *)?(?:길게|짧게) *(?:{_CHANGE}|(?:말해|답해|답변해|대답해){_PLEASE})?",
        request,
    )
    explicit = match["length"] and (purpose or match["answer"] or "글자" in match["length"])
    with_unit = (purpose or match["answer"]) and (amount or (change and change["unit"]))
    # 서버에서 이번 답변의 분량만 지정하면 일반 대화로 넘긴다.
    if (
        in_chat
        and (direction or change)
        and not match["length"]
        and not re.search(r"앞으로|항상|설정|변경|바꿔", body)
    ):
        return None
    if not (recent or explicit or direction or with_unit):
        return None
    if not purpose and not explicit and recent_key in _REPLY_PURPOSES:
        purpose = recent_key
    key = purpose or "reply_lengths"
    if amount or direction or re.fullmatch(rf"{_QUERY}|조회|확인|{_OUTPUT_ACTION}", request):
        return Intent(key)
    if is_hypothetical(request):
        return Intent("explain", key) if explicit else None
    if re.search(r"[?？]", text.strip()[len(body) :]) and not request.endswith(
        ("줘", "줘요", "주세요", "줄래", "줄래요", "주실래요")
    ):
        return None
    if change:
        return Intent(key, change["number"].replace(",", ""))
    if _REPLY_RESET.fullmatch(request):
        return Intent(key, "default")
    return None


def checked_reply_proposal(question: str, intent: Intent) -> Intent:
    """AI가 문장에 없는 길이를 만들어내면 현재 값을 보여 주고 글자 수를 다시 묻는다."""
    if intent.key == "needs_value" and intent.value in _REPLY_PURPOSES:
        return Intent(intent.value)
    if intent.key not in _REPLY_PURPOSES or intent.value is None:
        return intent
    request = re.sub(r"(?:넘기?|초과하)지 *않(?:게|도록)", "", question.strip())
    if re.search(r"지 *마|지 *말|지 *않|(?:^| )안(?!에)|말고", request):
        return Intent("unclear")
    # 하한이나 범위, 현재 값의 의미를 물을 때 나온 숫자는 새 상한이 아니다.
    if re.search(
        r"최소|하한|적어도|이상|초과|미만|짧아도|[0-9] *[~～–-] *[0-9]|"
        r"자(?:를|는)? *(?:넘|보다|부터|만큼)|"
        r"확인|조회해|알려|설명|무슨 *(?:뜻|말)|의미|아니야|이었지",
        request,
    ) or is_hypothetical(request):
        return Intent(intent.key)
    body = request.rstrip(" .!?。！？~")
    if re.search(r"[?？]", request[len(body) :]) and not body.endswith(
        ("줘", "줘요", "주세요", "줄래", "줄래요", "주실래요")
    ):
        return Intent(intent.key)
    numbers = re.findall(rf"(?<![-+\d.,])({_REPLY_NUMBER}) *{_REPLY_UNIT}", question)
    if not numbers and intent.value == "default" and re.search(r"기본|초기화|원래", question):
        return intent
    if len(numbers) == 1 and intent.value == numbers[0].replace(",", ""):
        return intent
    return Intent(intent.key)


def looks_like_output_limit(text: str) -> bool:
    """불완전한 출력 한도 요청도 AI에 보내지 않고 로컬에서 안내한다."""
    return bool(
        re.search(
            rf"(?:몇|출력|[0-9])\s*토큰|(?:출력|토큰)\s*{_OUTPUT_LIMIT}|최대\s*출력|max_output_tokens",
            text,
            re.I,
        )
    )


def _output_intent(text: str, recent_key: str | None) -> Intent | None:
    sentence = text.strip()
    body = sentence.rstrip(" .!?。！？~")
    match = (_OUTPUT_FOLLOWUP if recent_key else _OUTPUT_REQUEST).fullmatch(body)
    if not match:
        return None
    purpose = next((key for key in _OUTPUT_PURPOSES if match[key]), None)
    request = match["request"]
    if recent_key:
        if purpose and (not request or re.fullmatch(_OUTPUT_AMOUNT, request)):
            return Intent(purpose)
        if not purpose and recent_key in _OUTPUT_PURPOSES:
            purpose = recent_key
        if re.fullmatch(rf"(?:좀 *)?(?:바꿔|변경해|올려|내려|높여|낮춰){_PLEASE}", request):
            return Intent(purpose or "output_limits")
    else:
        # '토큰 한도'만으로는 인증 정보와 구분하기 어려워 용도가 있어야 한다.
        if match["short"] is not None and not purpose:
            return None
        if match["capacity"] or re.fullmatch(
            rf"(?:(?:{_OUTPUT_ALL}|모두|전부) *)?(?:{_QUERY}|확인|조회|{_OUTPUT_AMOUNT}|{_OUTPUT_ACTION})",
            request,
        ):
            return Intent(purpose or "output_limits")
    # 조건이나 효과를 묻는 문장은 숫자가 있어도 설명만 한다.
    if re.fullmatch(
        r"(?:(?:[0-9,]+ *(?:토큰 *)?으?로 *)?(?:바꾸|올리|높이|낮추|줄이|늘리)면 *)?"
        r"(?:(?:어디(?:까지|에)|(?:다른|모든) *(?:서버|채널|봇)에(?:도)?) *"
        r"(?:모두 *)?(?:적용|반영)(?:돼요?|되나요)|"
        r"(?:비용|요금|돈)(?:도|이|은)? *(?:더 *)?(?:늘어|들어|올라)요?|"
        r"(?:뭐가 *달라져|어떻게 *돼)요?)",
        request,
    ) or re.fullmatch(r"(?:[0-9,]+ *(?:토큰 *)?으?로 *)?(?:바꾸|올리|높이|낮추)면", request):
        return Intent("explain", purpose or "output_limits")

    # 일괄 변경과 명시적인 부탁이 아닌 질문은 변경으로 해석하지 않는다.
    question = "?" in sentence[len(body) :] or "？" in sentence[len(body) :]
    if (not recent_key and match["all"]) or (
        question and not request.endswith(("줘", "줘요", "주세요", "줄래", "줄래요", "주실래요"))
    ):
        return None
    if re.fullmatch(
        rf"(?:기본값?|default) *으?로 *(?:{_CHANGE}|(?:되돌려|돌려|복구해|초기화해){_PLEASE})|초기화해{_PLEASE}",
        request,
        re.I,
    ):
        return Intent(purpose or "output_scope", "default")
    change = re.fullmatch(
        r"([0-9]{1,9}|[1-9][0-9]{0,2}(?:,[0-9]{3}){1,2}) *(?:토큰 *)?"
        rf"(?:으?로 *(?:{_OUTPUT_ACTION})?)?",
        request,
    )
    if change:
        return Intent(purpose or "output_scope", change[1].replace(",", ""))
    return None


def output_limit_intent(text: str) -> Intent | None:
    """오너 DM에서 한 문장 전체가 맞을 때만 출력 한도로 해석한다."""
    return _output_intent(text, None)


def output_limit_followup(text: str, recent_key: str | None) -> Intent | None:
    """같은 오너가 방금 출력 한도를 확인했다면 짧은 답변도 해석한다."""
    if recent_key == "output_limits" or recent_key in _OUTPUT_PURPOSES:
        return linked_limit(text, recent_key) or _output_intent(text, recent_key)
    return None


def explanation_intent(text: str) -> Intent | None:
    """변경의 범위나 효과를 묻는 문장에서 설명할 설정만 찾는다."""
    sentence = re.sub(rf"^{_FOLLOWUP}", "", text.strip())
    topic = _TOPIC.match(sentence)
    condition = _CONDITIONAL.search(sentence)
    scope = _SCOPE_QUESTION.search(sentence)
    effect = _EFFECT.search(sentence, topic.end() if topic else 0)
    tail = sentence.rstrip(" .!?。！？~")
    if not (
        scope
        or (effect and (condition or topic or effect.start() == 0))
        or (condition and tail.endswith(("면", "때는", "경우는")))
    ):
        return None
    # '모든 채널에 적용해 줘'와 '모든 채널에 적용돼?'를 구분한다.
    if re.search(rf"(?:바꿔|올려|내려|높여|낮춰|켜|꺼|적용해|설정해|변경해){_PLEASE}$", tail):
        return None
    if not (
        condition
        or re.search(r"[?？]", sentence)
        or re.search(r"(?:돼|어|야|지|나|까|줘|도|만|까지|져|니|죠)요?$", tail)
    ):
        return None

    # '웹 검색에도 적용돼?'의 웹 검색은 변경 대상이 아니다.
    key = None
    if topic and not re.match(r" *(?:에|도|까지)", sentence[topic.end() :]):
        key = topic.lastgroup
        if key == "chat_model" and re.search(_EFFORT, topic[0]):
            key = "chat_effort"
        elif key == "effort" and not re.search(_SUMMARY, topic[0]):
            key = None
        elif key in ("status", "guilds"):
            key = None
    return Intent("explain", key)


def is_hypothetical(text: str) -> bool:
    """가정이나 효과 질문에 AI가 설정 변경을 제안하지 못하게 한다."""
    return bool(_CONDITIONAL.search(text) or explanation_intent(text))


def is_unqualified_effort(text: str) -> bool:
    """대화나 요약을 명시하지 않은 추론 수준 조회에만 범위 문맥을 사용한다."""
    return bool(re.search(_EFFORT, text) and not re.search(rf"{_CHAT}|{_SUMMARY}", text))


def is_chat_model_request(text: str) -> bool:
    """일반 대화 모델·추론 요청을 요약 설정 변경으로 해석하지 않는다."""
    return bool(
        (re.search(_MODEL, text) or (re.search(_CHAT, text) and re.search(r"추론|생각", text)))
        and not re.search(_SUMMARY, text)
    )


def is_chat_effort_request(text: str) -> bool:
    """일반 대화의 추론 수준만 명시한 요청에 변경 도구를 제공한다."""
    return bool(
        re.search(_CHAT, text)
        and re.search(_EFFORT, text)
        and not re.search(rf"{_MODEL}|{_SUMMARY}|음성", text)
        and all(
            word in _CHAT_EFFORTS.values() for word in re.findall(r"[a-z0-9_-]+", text.lower())
        )
    )


def chat_effort_intent(text: str, *, recent: bool) -> Intent | None:
    """오너 DM에서 채팅 추론만 바꾸는 문장을 읽는다. 직전 조회가 있어야 주어를 생략한다."""
    sentence = text.strip().lower()
    body = sentence.rstrip(" .!?。！？~")
    if ("?" in sentence or "？" in sentence) and not body.endswith(
        ("줘", "줘요", "주세요", "줄래", "줄래요", "주실래요")
    ):
        return None
    match = _DM_EFFORT.fullmatch(body)
    if not match or not (match["chat"] or recent) or (match["before"] and match["after"]):
        return None
    level = match["before"] or match["after"]
    if level and not match["other"]:
        return Intent("chat_effort", _DM_LEVELS.get(level, level))
    # '올려'나 '한 단계 내려'에서는 모델별로 지원하는 단계를 직접 고르게 한다.
    if match["up"] or match["down"]:
        return Intent("choose_effort", "up" if match["up"] else "down")
    if match["other"] or (match["set"] and match["set"] != "해"):
        return Intent("choose_effort")
    return None


def _lookup_setting(topic: str, rest: str) -> bool:
    # '공식 공지 알려줘', '웹 검색해줘'는 조회 기능을 사용하려는 요청이다.
    return bool(
        re.search(_TOGGLE_INFO, topic)
        or re.match(r"^[을를이가은는]? *(?:(?:좀|지금|현재) *)?(?:켜|꺼|끄|허용|차단|비?활성화|어떻게 *설정)", rest)
    )


def looks_like_setting(text: str) -> bool:
    """일반 질문에 흔한 단어는 설정을 가리키는 문맥에서만 인식한다."""
    text = _INTRO.sub("", text.strip())
    for match in _TOPIC.finditer(text):
        if match.lastgroup in ("web", "official"):
            if _lookup_setting(match[0], text[match.end() :]):
                return True
        elif match.lastgroup in ("prefix", "embeds", "daily", "model", "effort"):
            return True
        elif match.start() == 0 and match[0] not in ("대화", "상태", "캐릭터"):
            return True
    return bool(
        re.search(
            r"(?:봇|볼 수 있는|바꿀 수 있는) *설정|봇 *상태|너의 *말투|대화[를는]? *(?:허용|차단)|존댓말|반말",
            text,
        )
    )


def _quoted(value: str) -> str | None:
    closing = _QUOTES.get(value[:1])
    if closing and value.endswith(closing) and closing not in value[1:-1]:
        return value[1:-1] if value[1:-1].strip() else None
    return None


def named_provider(text: str) -> str | None:
    """AI가 제안한 엔진 이름을 요청에서 하나로 확인할 수 있는지 검사한다."""
    names = {
        provider
        for name, provider in _PROVIDERS.items()
        if re.search(rf"(?<![a-z0-9_-]){re.escape(name)}(?![a-z0-9_-])", text, re.I)
    }
    return names.pop() if len(names) == 1 else None


def _target(key: str, value: str) -> str | None:
    if key in ("nickname", "prefix"):
        # 여러 단어, 조사와 혼동되는 값은 따옴표로 경계를 명시해야 한다.
        quoted = _quoted(value)
        if quoted is not None:
            return quoted
        if re.fullmatch(r"""[^\s"'“”‘’`]+""", value) and not re.search(
            r"뭐|뭘|무엇|어떻|어떤|원래|기본|다른|만약|말고|않|바꾸|바꿔|설정|변경", value
        ):
            return value
    if key == "locale":
        return {
            "한국어": "ko-KR",
            "한글": "ko-KR",
            "ko-KR": "ko-KR",
            "영어": "en-US",
            "en-US": "en-US",
        }.get(value)
    if key == "audience":
        if re.fullmatch(r"(?:봇 *)?(?:오너|소유자)만?", value):
            return "owner"
        if re.fullmatch(r"(?:음성 *)?(?:채널 *)?참여자(?: *전체)?", value):
            return "participants"
    if key == "model":
        value = _quoted(value) or value
        if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", value):
            return value
    if key == "provider":
        value = (_quoted(value) or value).lower()
        return _PROVIDERS.get(value)
    if key in ("effort", "chat_effort"):
        levels = _CHAT_EFFORTS if key == "chat_effort" else _EFFORTS
        value = value.lower()
        return value if value in levels.values() else levels.get(value)
    if key == "history":
        match = re.fullmatch(r"(?:최근 *)?([0-9]+) *분(?:간|에|,)? *(?:최대 *)?([0-9]+) *쌍", value)
        if match:
            return f"{match[1]},{match[2]}"
    if key in ("limit", "daily"):
        match = re.fullmatch(r"([0-9]+|[0-9]{1,3}(?:,[0-9]{3})+) *(?:회|건|번)?", value)
        if match:
            return match[1].replace(",", "")
    if key == "usd":
        match = re.fullmatch(r"\$?([0-9]+(?:\.[0-9]+)?) *(?:달러|USD|불)?", value, re.I)
        if match:
            return match[1]
    if key in _TOGGLES:
        return {"켜짐": "on", "꺼짐": "off", "활성화": "on", "비활성화": "off"}.get(value)
    return None


def _change(key: str, request: str) -> Intent | None:
    if key == "provider" and re.fullmatch(_CHANGE, request):
        return Intent("needs_value", key)
    if key in _TOGGLES or key == "usd":
        if re.fullmatch(rf"(?:꺼|비활성화해){_PLEASE}", request):
            return Intent(key, "off")
        if key != "usd" and re.fullmatch(rf"(?:켜|활성화해){_PLEASE}", request):
            return Intent(key, "on")
        if key in ("allowed", "web", "official"):
            if re.fullmatch(rf"허용해{_PLEASE}", request):
                return Intent(key, "on")
            if re.fullmatch(rf"(?:차단해|허용을? *(?:취소|해제)해){_PLEASE}", request):
                return Intent(key, "off")
        if key == "usd" and re.fullmatch(rf"해제해{_PLEASE}", request):
            return Intent(key, "off")
    if key == "character":
        match = re.fullmatch(rf"(.+?)(?:을|를)? *추가해{_PLEASE}", request)
        if match and (value := _quoted(match[1])):
            return Intent("character_add", value)
        match = re.fullmatch(rf"(.+?) *으?로 *(?:완전히 *)?교체해{_PLEASE}", request)
        if match and (value := _quoted(match[1])):
            return Intent("character_replace", value)
        match = re.fullmatch(rf"({_STYLE}) *{_CHANGE}", request)
        if match:
            return Intent("character_add", f"{match[1]} 말하세요.")
        return None

    if key == "chat_effort" and re.fullmatch(
        rf"(?:기본값?|default) *으?로 *(?:되돌려|돌려){_PLEASE}", request, re.I
    ):
        return Intent(key, "default")
    if key in ("effort", "chat_effort"):
        match = re.fullmatch(rf"(낮|높|매우 높)게 *{_CHANGE}", request)
        if match:
            return Intent(key, _EFFORTS[match[1] + "음"])
    match = re.fullmatch(rf"(.+?) *으?로 *{_CHANGE}", request)
    if match and (value := _target(key, match[1])) is not None:
        return Intent(key, value)
    return None


_NUMERIC_SETTINGS = {"history", "daily", "limit", "usd", "usage", "effort"}
_LITERAL_SETTINGS = {"prefix", "nickname", "model"}
_CHARACTER_ACTIONS = {"character_add", "character_replace"}
_FOLLOWUP_SETTINGS = (
    _NUMERIC_SETTINGS
    | _LITERAL_SETTINGS
    | _CHARACTER_ACTIONS
    | _TOGGLES
    | {"character", "provider", "locale", "audience"}
)
_SET_VALUE = rf"(?:바꿔|(?:변경|설정|셋팅|세팅)해|바꾸자(?:고)?){_PLEASE}"
_ADJUST_VALUE = rf"(?:올려|높여|늘려|내려|낮춰|줄여|(?:올리|높이|늘리|내리|낮추|줄이)자){_PLEASE}"


def missing_setting_value(text: str) -> Intent | None:
    """기본 해석기에 없는 변경 동사나 불완전한 값도 명시한 설정 안에서만 읽는다."""
    text = _INTRO.sub("", re.sub(r"^(?:그럼|그러면) +", "", text.strip()))
    topic = _TOPIC.match(text)
    if not topic:
        return None
    key = topic.lastgroup
    if (key == "effort" and is_unqualified_effort(text)) or (
        key == "model" and re.search(_EFFORT, topic[0])
    ):
        return None
    if key == "limit" and not re.search(r"요청|호출|횟수", topic[0]):
        return None
    rest = text[topic.end() :]
    if key in _LITERAL_SETTINGS and not re.match(r"^(?:을|를|은|는|도)? +", rest):
        return None
    request = re.sub(r"^(?:을|를|은|는|에|도)? *", "", rest)
    return setting_followup(request, key)


def linked_limit(text: str, key: str) -> Intent | None:
    """주기·용도 없이 '한도'라고만 한 경우 직전에 확인한 항목을 따른다."""
    output = key == "output_limits" or key in _OUTPUT_PURPOSES
    if not output and key not in ("daily", "limit", "usd", "usage"):
        return None
    match = re.fullmatch(
        rf"{_FOLLOWUP}(?:그 *)?{_OUTPUT_LIMIT}(?:을|를|은|는|이|가|도)? *(.*)", text.strip()
    )
    if not match:
        return None
    request = match[1]
    if re.fullmatch(
        rf"{_QUERY}|{_OUTPUT_AMOUNT}|얼마나 *돼요?|몇 *달러(?:야|지|예요)?",
        request.rstrip(" .!?。！？~"),
    ):
        return Intent(key)
    intent = _output_intent(request, key) if output else setting_followup(request, key)
    if intent is None and setting_followup(request, "usage"):
        # 단위가 맞지 않으면 다른 한도를 변경 대상으로 추측하지 않는다.
        return Intent(key)
    return intent


def setting_followup(text: str, key: str, *, waiting: bool = False) -> Intent | None:
    """오너 DM의 직전 설정 하나에 맞는 값만 읽는다. 자유 문장을 새 값으로 추측하지 않는다."""
    if key not in _FOLLOWUP_SETTINGS or not text.strip().isprintable():
        return None
    sentence = text.strip()
    body = sentence.rstrip(" .!?。！？~")
    if re.search(r"[?？]", sentence[len(body) :]) and not body.endswith(
        ("줘", "줘요", "주세요", "줄래", "줄래요", "주실래요")
    ):
        return None
    request = re.sub(
        r"^(?:(?:그럼|그러면) +)?(?:(?:그걸|그거(?:를|는)?|그 *설정(?:을|은)?) +)?(?:좀 +)?",
        "",
        body,
    )
    action = _SET_VALUE
    if key in _NUMERIC_SETTINGS:
        action = rf"(?:{action}|{_ADJUST_VALUE})"
    if re.fullmatch(action, request):
        return Intent("needs_value", key)
    if key == "character" or key in _CHARACTER_ACTIONS:
        if re.fullmatch(rf"(?:지침(?:을)? *)?추가(?:해{_PLEASE})?", request):
            return Intent("needs_value", "character_add")
        if re.fullmatch(rf"(?:(?:완전히|전체) *)?교체(?:해{_PLEASE})?", request):
            return Intent("needs_value", "character_replace")
        change = re.fullmatch(rf"(.+?) *으?로 *{_SET_VALUE}", request)
        if value := _quoted(change[1] if change else request):
            if waiting and key in _CHARACTER_ACTIONS:
                return Intent(key, value)
            return Intent("character_action", value)
        if request[:1] in _QUOTES:
            return _change("character", request)
        return None

    if key in _TOGGLES or key == "usd":
        if change := _change(key, request):
            return change
    if key == "limit" and _UNLIMITED_REQUESTS.fullmatch("요청 한도 " + request):
        return Intent("limit", "off")
    change = re.fullmatch(rf"(.+?) *으?로 *(?:{action}|해{_PLEASE})", request)
    value = change[1] if change else request
    if key in _LITERAL_SETTINGS:
        quoted = _quoted(value)
        if key == "model":
            model = quoted or value
            if (
                not valid_model(model)
                or model.lower() in _DM_LEVELS.values()
                or model.lower() in _PROVIDERS
            ):
                return None
        if not quoted:
            # 다른 설정을 지목하는 단어나 의문·부정 표현은 별명이나 접두사로 쓰지 않는다.
            if (
                _TOPIC.search(value)
                or _CONDITIONAL.search(value)
                or re.search(r"그거|그걸|이거|저거|아니|말고|않|하지마|[?？].+|[가-힣][,;/]", value)
            ):
                return None
            if not change and not (
                waiting and key == "model" and re.fullmatch(r"(?:gpt-|o[0-9])[a-z0-9.-]*", value)
            ):
                return None
    else:
        if not change:
            value = re.sub(r" *으?로$", "", value)
        value = _quoted(value) or value

    if key == "history":
        part = re.fullmatch(r"(?:최근 *|최대 *)?([0-9]+) *(분|쌍)(?:만)?", value)
        if part:
            return Intent("history_minutes" if part[2] == "분" else "history_pairs", part[1])
    if key == "usage":
        # 사용량은 읽기 전용이다. 단위가 없으면 횟수와 달러 중 하나를 직접 고르게 한다.
        if re.search(r"(?:회|건|번)$", value):
            key = "limit"
        elif re.search(r"^\$|(?:달러|USD|불)$", value, re.I):
            key = "usd"
        elif number := _target("limit", value) or _target("usd", value):
            return Intent("usage_unit", number)
        else:
            return None
    if key == "limit" and value == "무제한":
        return Intent(key, "off")
    if key in _TOGGLES:
        if value.lower() in ("on", "켜기") or (key == "allowed" and value == "허용"):
            return Intent(key, "on")
        if value.lower() in ("off", "끄기") or (key == "allowed" and value == "차단"):
            return Intent(key, "off")
    if target := _target(key, value):
        return Intent(key, target)
    return None


def parse_intent(text: str) -> Intent | None:
    """설정과 무관한 메시지는 무시하고 해석이 애매한 요청은 따로 분류한다."""
    sentence = _INTRO.sub("", text.strip())
    text = sentence.rstrip(" .!?。！？~")
    question = "?" in sentence[len(text) :] or "？" in sentence[len(text) :]
    if re.fullmatch(r"(?:설정 *)?도움말|(?:어떤|무슨) *설정(?:을)? *바꿀 *수 *있(?:어|어요|나요)", text):
        return Intent("help")
    if re.fullmatch(r"(?:어떤|어느) *서버에 *있(?:어|어요|나요)", text):
        return Intent("guilds")
    if re.fullmatch(_MONTH + r"(?:얼마나|몇 *번) *(?:썼어|사용했어|남았어)", text, re.I):
        return Intent("usage")
    if re.fullmatch(r"(?:음성 *대화에? *)?누가 *참여할 *수 *있(?:어|어요|나요)", text):
        return Intent("audience")

    # 물음표로 끝나는 문장에서는 '바꿔줄래?'처럼 명시적인 부탁만 제안한다.
    can_change = not question or text.endswith(("줘", "줘요", "주세요", "줄래", "줄래요", "주실래요"))
    if can_change:
        match = _UNLIMITED_REQUESTS.fullmatch(text)
        # '요청 꺼줘'와 '요청 한도 꺼줘'는 반대 의미다.
        if match and (match["cap"] or not match["remove"]):
            return Intent("limit", "off")
        match = re.fullmatch(rf"앞으로는? *({_STYLE}) *(?:말해|대답해|답해){_PLEASE}", text)
        if match:
            return Intent("character_add", f"{match[1]} 말하세요.")

    topic = _TOPIC.match(text)
    if topic is None:
        return None
    key = topic.lastgroup
    rest = text[topic.end() :]
    if key in ("web", "official") and not _lookup_setting(topic[0], rest):
        return None
    tail = re.sub(r"^(?:을|를|이|가|은|는|에)? *(?:좀 +)?", "", rest)
    if key in ("chat_model", "model", "effort", "available_models") and re.fullmatch(
        r"(?:(?:뭘|뭐|어떤 *걸) *)?(?:쓸|사용할|선택할) *수 *있(?:어|어요|나요)" r"|(?:뭐가|어떤 *게) *있(?:어|어요|나요)",
        tail,
    ):
        return Intent("available_models")
    if key in ("chat_model", "model", "effort") and re.fullmatch(
        r"(?:야|예요|(?:뭐 *)?(?:써|사용해|(?:쓰고|사용하고) *있어)요?)", tail
    ):
        return Intent(key)
    if re.fullmatch(rf"(?:(?:까지|도|둘 *다|함께|같이) *)?{_QUERY}", tail):
        return Intent(key)
    # 두 값을 한 번에 읽을 수 있어도 변경 대상은 하나여야 한다.
    if key == "model" and re.search(_EFFORT, topic[0]):
        return Intent("unclear")
    if key == "chat_model" and is_chat_effort_request(text):
        key = "chat_effort"
    if key in ("prefix", "nickname") and not re.match(r"^(?:을|를|은|는)? +", rest):
        return Intent("unclear")
    if can_change and (intent := _change(key, tail)):
        return intent
    return Intent("unclear") if looks_like_setting(text) else None
