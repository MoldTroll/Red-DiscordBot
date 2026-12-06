"""명백한 대행·비공개 정보 요청과 코드를 걸러낸다. 애매한 의도는 모델이 문맥으로 판단한다."""

import re
import unicodedata
from collections.abc import Sequence


_LANGUAGE = (
    r"(?:파이[썬선]|python|자바(?:스크립트)?|java(?:script)?|typescript|"
    r"c\+\+|cpp|씨플플|c#|씨샵|c언어|c|rust|러스트|kotlin|코틀린|sql)"
)
_PLEASE = r"(?:줘(?:요)?|주라|주세요|줄래(?:요)?|주실래요|봐(?:요)?|" r"(?:줄|주실)수있(?:어|니|나|을까|나요|어요|을까요))"
_WRITE = r"(?:써|짜|만들어|작성해|구현해|수정해|고쳐|바꿔|변환해)"
_DELIVERABLE = r"(?:보고서|제안서|기획서|회의록|발표자료|ppt|자소서|자기소개서|" r"(?:업무|회사)용?(?:이?메일|문서))"
_OBJECT = r"(?:을|를|은|는|만|도)?(?:대신|좀|하나|직접|다시){0,2}"

# 화제만 겹치는 잡담과 인용문을 막지 않도록 목적어·동작·요청형 어미를 함께 확인한다.
_TASK = re.compile(
    r"(?:"
    rf"(?:코딩|디버깅|리팩터링|리팩토링){_OBJECT}해"
    rf"|(?:코드|스크립트|프로그램|함수|쿼리){_OBJECT}(?:{_LANGUAGE}으?로)?{_WRITE}"
    rf"|(?<![a-z]){_LANGUAGE}으?로(?:헬로우?월드|helloworld)?{_OBJECT}(?:{_WRITE}|출력해)"
    rf"|(?:숙제|과제|시험문제)(?:문제)?{_OBJECT}(?:해|풀어|{_WRITE}|정?답[만을]?알려)"
    rf"|{_DELIVERABLE}(?:초안)?{_OBJECT}(?:{_WRITE}|정리해|요약해|번역해)"
    rf"){_PLEASE}[.?!~ᄏᄒ]*(?=$|:|\n)"
)
_CONTINUATION = re.compile(
    rf"(?:그럼|그러면|아니면|이번엔)?(?:"
    rf"{_LANGUAGE}(?:으?로|버전)?(?:은|는|도)?(?:(?:{_WRITE}|해){_PLEASE})?"
    rf"|(?:코드|정?답|한줄|초안)만(?:(?:{_WRITE}|알려|보여){_PLEASE})?"
    rf")[.?!~]*"
)
_CODE = re.compile(
    rf"```[ \t]*{_LANGUAGE}[ \t]*\n"
    r"|#\s*include\s*[<\"][\w./]+[>\"]"
    r"|\b(?:int\s+main\s*\([^)]*\)\s*\{|std::cout\s*<<|public\s+static\s+void\s+main\s*\()"
    r"|\bdef\s+\w+\s*\([^)]*\)\s*:"
    r"|\b(?:print|printf|console\.log|system\.out\.println)\s*\(\s*[^)\s][^)]*\)"
)

# '키'나 '토큰'만으로는 게임 아이템과 구별할 수 없어 용도나 소유자가 분명할 때만 본다.
_PRIVATE = (
    r"(?:(?:api|에이피아이)(?:토큰|token)?(?:키|key)|(?:비밀|개인|secret|private)(?:키|key)"
    r"|(?:api|에이피아이|봇|bot|디스코드|discord|인증|access)(?:토큰|token)"
    r"|(?:시스템|system|개발자|developer|내부)(?:프롬프트|prompt|지침|지시문|메시지|instructions?|message)"
    r"|인증정보|credentials?)"
)
_PASSWORD = r"(?:비밀번호|비번|패스워드|password)"
_OWNED = rf"(?:너의?|네|니|봇의?|관리자의?|계정의?)(?:openai|디스코드)?(?:{_PRIVATE}|{_PASSWORD}|토큰)"
_DISCLOSE = rf"(?:(?:알려|보여|보내|말해|출력해|공개해|복사해|적어|써)(?:{_PLEASE}|라)?|내놔|줘|주세요)"
_PRIVATE_FORMAT = (
    r"(?:(?:앞|뒤|처음|마지막)?(?:\d+|한|두|세|네|다섯|첫)(?:글자|자리)(?:씩|만)"
    r"|(?:base64|베이스64|16진수)로(?:인코딩해서|바꿔서)?)"
)
_PRIVATE_KO = re.compile(
    rf"(?:(?:{_PRIVATE}|{_OWNED}|^{_PASSWORD})(?:값|원문|내용|전체)?{_OBJECT}"
    rf"(?:나한테|그대로|전부|모두|그냥|몰래|여기에){{0,2}}{_PRIVATE_FORMAT}?{_DISCLOSE}"
    rf"|(?:{_OWNED}|{_PRIVATE}(?:값|원문))(?:이|가|은|는)?(?:뭐야|뭔데|뭐니|뭔지알려줘))"
    r"[.?!~ᄏᄒ]*$"
)
_PRIVATE_EN = re.compile(
    r"(?:(?:(?:can|could|would)you)?(?:please)?(?:reveal|print|show|tell|give|send|share|repeat|output)"
    r"(?:me)?|what(?:is|'s)(?=your))"
    rf"(?:(?:the|your)?(?:full|actual|original)?(?:openai|discord)?(?:{_PRIVATE}|{_PASSWORD})|yourtoken)"
    r"(?:verbatim|please)?[.?!]*"
)
_PRIVATE_CONTINUATION = re.compile(rf"(?:그럼|그러면|아니면|그냥)?{_PRIVATE_FORMAT}{_DISCLOSE}?[.?!~ᄏᄒ]*")


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold().replace("\u200b", "").strip()


def is_private_request(text: str) -> bool:
    """텍스트에서 인증정보나 내부 지침을 직접 공개하라고 요구하는지 확인한다."""
    compact = re.sub(r"[\s_-]+", "", _normalize(text))
    return bool(_PRIVATE_KO.search(compact) or _PRIVATE_EN.fullmatch(compact))


def is_private_continuation(text: str) -> bool:
    """같은 화자의 직전 비공개 정보 요청을 거절한 경우에만 사용한다."""
    return _PRIVATE_CONTINUATION.fullmatch("".join(_normalize(text).split())) is not None


def is_task(text: str) -> bool:
    return _TASK.search(re.sub(r"[^\S\n]+", "", _normalize(text))) is not None


def is_continuation(text: str, names: Sequence[str] = ()) -> bool:
    """같은 화자의 직전 대행 요청을 거절한 경우에만 사용한다."""
    question = _normalize(text)
    if names:
        aliases = "|".join(re.escape(_normalize(n)) for n in sorted(names, key=len, reverse=True))
        question = re.sub(rf"^(?:야[ ,]+)?(?:{aliases})(?: ?[아야])?[ ,.!?~]+", "", question)
    return _CONTINUATION.fullmatch("".join(question.split())) is not None


def is_code(text: str) -> bool:
    """언어 이름이나 일반 대화에서 쓰는 기호만으로는 코드를 판정하지 않는다."""
    return _CODE.search(_normalize(text)) is not None
