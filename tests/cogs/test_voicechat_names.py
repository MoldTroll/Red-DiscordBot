from types import SimpleNamespace

import pytest

from redbot.cogs.voicechat.names import NameMatch, match_name, name_report, spoken_names


@pytest.mark.parametrize(
    "text,only,explicit",
    [
        ("야, 루비 말 좀 해 봐!", False, True),
        ("루비야，말좀해봐？", False, True),
        ("루비야…", True, True),
        ("루비 아!", True, True),
        ("루비", True, False),
        ("야 루비", True, False),
        ("루비오늘 점심 추천 좀", False, False),
        ("오늘은 루비한테 물어볼까?", False, False),
        ("루비야말로", False, False),
        ("야 루비 말 좀 해봐라고 해", False, False),
        ("어떻게 생각해, 루비?", False, False),
    ],
)
def test_mention_and_name_only_are_distinct_from_calls(text, only, explicit):
    assert match_name(text, ["루비"]) == NameMatch(True, only, explicit)


def test_empty_invalid_and_regex_names_cannot_widen_matches():
    invalid = ("", " ", "\u200b", "\u3164", "\u202ea", "...", "x" * 33, None)
    for name in invalid:
        assert spoken_names(name, name, ("예비", "루비")) == ("예비", "루비")
    assert match_name("야 말 좀 해봐", invalid) == NameMatch()
    assert not match_name("야 " + "a" * 1000 + " 말 좀 해봐", ["(a+)+", "a.*"]).mentioned
    assert match_name("야 (A+)+ 말 좀 해봐", ["(a+)+"]).explicit_call
    assert match_name("야 ++ 말 좀 해봐", ["++"]).explicit_call
    assert not match_name("야 + 말 좀 해봐", ["++"]).mentioned
    assert match_name("앞R.ed뒤", ["Ｒ.ＥＤ"]).mentioned
    assert not match_name("앞Rxed뒤", ["Ｒ.ＥＤ"]).mentioned


def test_full_alias_list_and_unusable_account_keep_fallback():
    aliases = tuple(f"별칭{n}" for n in range(15))
    names = spoken_names("서버", None, ("예비", *aliases))
    assert names == ("서버", "예비", *aliases)
    for name in names:
        assert match_name(f"{name}야", names) == NameMatch(True, True, True)
    assert spoken_names(None, "계정", ("예비",)) == ("계정",)


def test_collisions_only_compare_other_public_bot_names():
    def member(uid, name, nick=None, global_name=None, bot=True):
        return SimpleNamespace(id=uid, name=name, nick=nick, global_name=global_name, bot=bot)

    members = [
        member(1, "본인"),
        member(2, "본인", bot=False),
        member(3, "Ｒ.ED", nick="구름봇", global_name="산호"),
    ]
    report = name_report(["본인", "r.ed", "구름", "산호", "\x60@everyone"], members, 1)
    assert report.count("⚠") == 3
    assert "기본" in report and "⚠" not in report.splitlines()[1]
    assert "｀@everyone" in report and "비공개 별칭" in report and "캐시" in report


@pytest.mark.parametrize(
    "text,heard,only",
    [
        ("별름비", "별름비", True),
        ("별름비…", "별름비", True),
        ("별림빅", "별림빅", True),
        ("야, 별렘비야!", "별렘비", True),
        ("별림빅아，뭐 먹을까?", "별림빅", False),
        ("별름비 오늘은 어때?", "별름비", False),
    ],
)
def test_phonetic_address_is_opt_in(text, heard, only):
    assert not match_name(text, ["별램비"]).mentioned
    match = match_name(text, ["별램비"], phonetic_names=["별램비"])
    assert match.mentioned and match.heard_name == heard and match.name_only == only


@pytest.mark.parametrize(
    "text",
    [
        "정말 별름비야?",
        "별름비야말로",
        "별름비에게",
        "별름비가",
        "별름비오늘 뭐 먹지?",
        "별름비2",
        "별름비.txt",
        "별름비.한국",
        "별름비_",
        "뻘름비",
        "별늠비",
        "별름피",
        "별름브",
        "별롬비",
        "별른비",
        "별림빈",
        "별림",
    ],
)
def test_phonetic_address_rejects_non_calls_and_distant_sounds(text):
    assert not match_name(text, ["별램비"], phonetic_names=["별램비"]).mentioned


def test_phonetic_names_do_not_create_or_override_call_names():
    enabled = ["별램비"]
    assert not match_name("별름비", ["교체봇"], phonetic_names=enabled).mentioned
    assert not match_name("별름비", ["별램비", "별렘비"], phonetic_names=enabled).mentioned
    assert not match_name("별름", ["별램"], phonetic_names=["별램"]).mentioned
    for text in ["별름비", "전에 별램비한테 물어봤어"]:
        result = match_name(text, ["별램비", "별름비"], phonetic_names=enabled)
        assert result.mentioned and result.heard_name is None
    other = match_name("초혜봄이", ["초햬봄이"], phonetic_names=["초햬봄이"])
    assert other.name_only and other.heard_name == "초혜봄이"


def test_similar_public_bot_name_warns_only_when_enabled():
    members = [SimpleNamespace(id=2, bot=True, nick="별름비", name="다른봇", global_name=None)]
    assert "⚠" not in name_report(["별램비"], members, 1)
    assert "⚠" in name_report(["별램비"], members, 1, phonetic_names=["별램비"])
