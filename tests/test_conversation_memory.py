"""Cumulative conversation memory: generated every 8 exchanges, cleared by /reset."""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from cryptography.fernet import Fernet

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import telegram_bot as tb
from therapist_bot import ExistentialTherapistBot

SUMMARY = "Человек рассказал о ссоре с отцом и решил сначала написать ему письмо. Просил не давать советов."
TURN = "Мне снова тяжело говорить с отцом после нашей ссоры"


@pytest.fixture
def owner(tmp_path, monkeypatch):
    monkeypatch.setenv("USER_PREFS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    bot = tb.TelegramTherapistBot.__new__(tb.TelegramTherapistBot)
    for name in (
        "sessions", "user_langs", "user_states", "user_consents", "user_ask_prob",
        "user_meaning_enabled", "user_meaning_history", "user_meaning_last_time",
        "user_meaning_last_skip", "user_meaning_count", "user_first_seen", "user_last_active", "user_summaries",
        "user_message_counts", "user_usernames", "user_recent_messages", "blocked_users",
        "user_consecutive_messages", "message_queue",
    ):
        setattr(bot, name, {})
    bot.bot = SimpleNamespace(id=123, send_chat_action=AsyncMock())
    bot.prefs_path = tmp_path / "data" / "prefs.json"
    bot._prefs_loaded = True
    bot.user_langs[7] = "ru"
    bot.llm_model = "chat"

    async def smooth_stream(therapist, text, **kwargs):
        return "Я слышу, как это тяжело.", ["Я слышу, как это тяжело."]

    bot._smooth_stream = smooth_stream
    return bot


def message():
    return SimpleNamespace(
        from_user=SimpleNamespace(id=7, username="alice"),
        chat=SimpleNamespace(id=7),
        answer=AsyncMock(return_value=SimpleNamespace(edit_text=AsyncMock())),
    )


def therapist():
    obj = ExistentialTherapistBot(api_key="TEST", use_rag=False, language="ru")
    obj.client = MagicMock()
    obj.generate_response = Mock(return_value=SUMMARY)
    return obj


def memory_messages(messages):
    return [m for m in messages if "<conversation_memory>" in m["content"]]


@pytest.mark.asyncio
async def test_summary_after_eight_exchanges_reaches_prompt_and_reset_clears_it(owner):
    session = therapist()
    owner.sessions[7] = session

    for _ in range(7):
        await owner._handle_chat(message(), TURN)
    session.generate_response.assert_not_called()
    assert memory_messages(session._build_messages(TURN)) == []

    await owner._handle_chat(message(), TURN)
    session.generate_response.assert_called_once()
    prompt = session.generate_response.call_args.args[0]
    assert "700" in prompt and "Предыдущий конспект" in prompt
    assert owner.user_summaries[7] == SUMMARY
    assert owner.user_message_counts[7] == 0

    messages = session._build_messages(TURN)
    memory = memory_messages(messages)
    assert len(memory) == 1
    assert memory[0]["role"] == "system"
    assert messages.index(memory[0]) == 1  # right after the system prompt
    assert f"<conversation_memory>{SUMMARY}</conversation_memory>" in memory[0]["content"]
    assert "верь текущим словам человека" in memory[0]["content"]

    # A rebuilt session (e.g. after restart) receives the stored summary.
    del owner.sessions[7]
    owner.sessions[7] = therapist()
    assert owner._get_therapist(7).memory_summary == SUMMARY

    await owner._handle_reset(message())
    assert owner.user_summaries[7] == ""
    assert owner.sessions[7].memory_summary == ""
    assert memory_messages(owner._get_therapist(7)._build_messages(TURN)) == []


def test_memory_not_added_for_minimal_register():
    session = therapist()
    session.memory_summary = SUMMARY
    assert session.classify_reply_register("ок") == "minimal"
    assert memory_messages(session._build_messages("ок")) == []
    assert len(memory_messages(session._build_messages(TURN))) == 1


@pytest.mark.asyncio
async def test_failed_summary_is_not_stored(owner):
    session = therapist()
    session.generate_response = Mock(return_value="Ошибка: API failure")
    owner.sessions[7] = session
    for _ in range(8):
        await owner._handle_chat(message(), TURN)
    assert owner.user_summaries.get(7, "") == ""
    assert session.memory_summary == ""
