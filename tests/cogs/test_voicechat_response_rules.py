import os
from contextlib import closing

import pytest

from redbot.cogs.voicechat import configure, settings
from redbot.cogs.voicechat.character_directory import (
    CharacterDirectory,
    character_management_supported,
)
from redbot.cogs.voicechat.response_rules import KINDS, read_rules


@pytest.mark.parametrize("kind", KINDS)
def test_each_feature_has_bundled_shared_and_per_bot_rules(tmp_path, monkeypatch, kind):
    shared, bot = tmp_path / "shared", tmp_path / "bot"
    shared.mkdir()
    bot.mkdir()
    monkeypatch.setenv("RED_VOICECHAT_RULES_DIR", str(shared))
    bundled = read_rules(None, kind)
    assert read_rules(bot, kind) == bundled
    name = f"{kind}.md"
    (shared / name).write_text("공통 규칙", encoding="utf-8-sig")
    assert read_rules(bot, kind) == "공통 규칙"
    (bot / name).write_text("봇별 규칙", encoding="utf-8")
    assert read_rules(bot, kind) == "봇별 규칙"
    (bot / name).write_bytes(b"")
    with pytest.raises(settings.SettingsError):
        read_rules(bot, kind)


@pytest.mark.parametrize("kind", KINDS)
def test_policy_cannot_disclose_a_credential_or_link(tmp_path, kind):
    rule = tmp_path / f"{kind}.md"
    rule.write_text("비공개", encoding="utf-8")
    config = tmp_path / "voicechat.json"
    config.write_text(f'{{"openai_key_file": "{rule.name}"}}', encoding="utf-8")
    with pytest.raises(settings.SettingsError):
        read_rules(tmp_path, kind)
    config.write_text("{}", encoding="utf-8")
    os.link(rule, tmp_path / "second-name")
    with pytest.raises(settings.SettingsError):
        read_rules(tmp_path, kind)


@pytest.mark.parametrize("alias", [False, True])
def test_existing_voice_policy_named_voice_md_remains_a_session_snapshot(
    tmp_path, monkeypatch, alias
):
    settings.initialize(tmp_path)
    policy = tmp_path / "voice.md"
    (tmp_path / "sub").mkdir()
    source = tmp_path / "sub" / ".." / policy.name if alias else policy
    monkeypatch.setenv("RED_VOICECHAT_POLICY_FILE", str(source))
    policy.write_text("기존 음성 지침", encoding="utf-8")
    assert settings.read_settings(tmp_path).voice_policy == "기존 음성 지침"
    assert read_rules(tmp_path, "voice") == read_rules(None, "voice")
    os.link(policy, tmp_path / "linked")
    with pytest.raises(settings.SettingsError):
        read_rules(tmp_path, "voice")


@pytest.mark.parametrize("text_only", [True, False])
@pytest.mark.parametrize("credential", settings.CREDENTIAL_FILES)
def test_character_cannot_disclose_a_credential_during_conversation(
    tmp_path, text_only, credential
):
    settings.initialize(tmp_path)
    values = {**settings.DEFAULT_SETTINGS, credential: "character.md"}
    with pytest.raises(settings.SettingsError, match="인증 파일"):
        settings.read_settings(tmp_path, values=values, text_only=text_only)


@pytest.mark.skipif(not character_management_supported(), reason="캐릭터 관리 미지원")
def test_only_the_unchanged_legacy_character_is_migrated(tmp_path):
    settings.initialize(tmp_path)
    character = tmp_path / "character.md"
    default = character.read_text("utf-8")
    assert "짧게" not in default
    legacy = "당신은 레드입니다. 다정하고 짧게 한국어로 답하세요."
    with closing(CharacterDirectory(tmp_path)) as directory:
        character.write_text(legacy + "\n", encoding="utf-8")
        configure.migrate_default_character(directory)
        assert character.read_text("utf-8") == default
        custom = (legacy + "\r\n친한 사이에는 반말을 써.").encode("utf-8-sig")
        character.write_bytes(custom)
        configure.migrate_default_character(directory)
        assert character.read_bytes() == custom
