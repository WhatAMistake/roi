import sys
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from therapist_bot import ExistentialTherapistBot


def fake_stream(text="A tentative reflection."):
    return iter([SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=text), finish_reason="stop")])])


def analysis_parts(obj):
    """Split an analysis request into (instruction, reference data, user data)."""
    messages = obj.client.chat.completions.create.call_args.kwargs["messages"]
    assert [m["role"] for m in messages] == ["system", "system", "system", "user"]
    assert messages[0]["content"] == obj.system_prompt
    block = messages[2]["content"]
    body = block.split("\n<reference_data>\n", 1)[1].rsplit("\n</reference_data>", 1)[0]
    _label, payload = body.split("\n", 1)
    return messages[1]["content"], json.loads(payload), json.loads(messages[3]["content"])


def all_content(obj):
    return "\n".join(m["content"] for m in obj.client.chat.completions.create.call_args.kwargs["messages"])


def make_bot(hypothesis=None):
    obj = ExistentialTherapistBot(api_key="TEST", use_rag=False, model="chat", analysis_model="analysis")
    obj.client = MagicMock()
    obj.client.chat.completions.create.side_effect = lambda **kw: fake_stream()
    obj.rag = MagicMock()
    obj.rag.crowd_service = object()
    obj.rag.analyze_user_associations.return_value = {"matched_patterns": []}
    obj.rag.search_similar_narratives.return_value = []
    obj.rag.search_similar_associations.return_value = [object()] if hypothesis else []
    obj.rag.aggregate_given_evidence.return_value = SimpleNamespace(to_dict=lambda: hypothesis)
    return obj


def test_associations_no_evidence_does_not_invent_dominant():
    obj = make_bot()
    associations = {"freedom": ["one"], "nonsense": ["two"], "solitude": ["three"], "death": ["four"]}
    assert obj.analyze_associations(associations) == "A tentative reflection."
    call = obj.client.chat.completions.create.call_args.kwargs
    assert call["model"] == "analysis" and call["reasoning_effort"] == "high"
    assert set(call) == {"model", "messages", "reasoning_effort", "stream"}
    instruction, _reference, user_data = analysis_parts(obj)
    assert "не навязывай" in instruction.lower()
    assert "доминирующую данность" in instruction.lower()
    assert "Доминирующий конфликт с данностью:" not in all_content(obj)
    assert user_data == {"associations": associations}


def test_story_preserves_competing_crowd_hypotheses_as_uncertain():
    hypothesis = {"scores": {"freedom": 0.8, "death": 0.79},
                  "normalized_scores": {"freedom": 0.5, "death": 0.5},
                  "primary": None, "secondary": None, "confidence": "weak",
                  "evidence": [{"given": "death", "term": "end"}], "details": {}}
    obj = make_bot(hypothesis)
    assert obj.analyze_story("A complex story") == "A tentative reflection."
    instruction, reference, user_data = analysis_parts(obj)
    assert reference["retrieval_hypothesis"]["confidence"] == "weak"
    assert reference["retrieval_hypothesis"]["scores"]["death"] == 0.79
    assert "конкурирующие гипотезы" in instruction
    assert "корневой конфликт" in instruction
    assert user_data == {"story": "A complex story"}
    obj.rag.aggregate_given_evidence.assert_called_once()


@pytest.mark.parametrize("language", ["ru", "en"])
def test_story_analysis_works_without_retrieval(language):
    obj = make_bot()
    obj.language = language
    obj.rag = None
    obj._translate_text = MagicMock()
    assert obj.analyze_story("A complex story") == "A tentative reflection."
    _instruction, reference, user_data = analysis_parts(obj)
    assert user_data == {"story": "A complex story"}
    assert reference == {"similar_narratives": [], "retrieval_hypothesis": {}}
    obj._translate_text.assert_not_called()


def test_story_analysis_survives_retrieval_failure(capsys):
    obj = make_bot()
    obj.rag.search_similar_narratives.side_effect = RuntimeError("private narrative")
    obj.rag.search_similar_associations.side_effect = RuntimeError("private story")
    assert obj.analyze_story("A complex story") == "A tentative reflection."
    _instruction, reference, _user = analysis_parts(obj)
    assert reference["similar_narratives"] == [] and reference["retrieval_hypothesis"] == {}
    assert "private" not in capsys.readouterr().out


def test_analysis_failure_does_not_log_or_expose_provider_message(capsys):
    obj = make_bot()
    obj.client.chat.completions.create.side_effect = RuntimeError("private story and provider details")
    result = "".join(obj.analyze_story_stream("A complex story"))
    assert result.startswith("Ошибка:")
    assert "private" not in result
    assert "private" not in capsys.readouterr().out


def test_analysis_does_not_restart_on_another_model_after_partial_stream():
    obj = make_bot()
    obj.client.chat.completions.create.side_effect = lambda **kw: iter([SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="Partial"), finish_reason=None)])])
    result = list(obj.analyze_associations_stream({}))
    assert result[0] == "Partial"
    assert result[-1].startswith("Ошибка:")
    assert obj.client.chat.completions.create.call_count == 1


def test_association_stream_uses_single_analysis_and_preserves_uncertainty():
    obj = make_bot()
    hypothesis = {"primary": None, "secondary": None, "confidence": "weak",
                  "scores": {"freedom": 1.0, "death": 0.99}}
    obj.rag.analyze_user_associations.return_value = {
        "matched_patterns": [{"givens": "death", "word": "конец"}],
        "semantic_evidence": [{"given": "death", "term": "конец"}],
        "semantic_status": {"state": "available"},
        "result_status": "no_confident_hypothesis",
        "crowd_hypothesis": hypothesis,
    }
    list(obj.analyze_associations_stream({"death": ["конец"]}))
    obj.rag.search_similar_associations.assert_not_called()
    obj.rag.aggregate_given_evidence.assert_not_called()
    _instruction, reference, user_data = analysis_parts(obj)
    assert reference["semantic_evidence"] == [{"given": "death", "term": "конец"}]
    assert reference["result_status"] == "no_confident_hypothesis"
    assert reference["retrieval_hypothesis"]["primary"] is None
    assert user_data == {"associations": {"death": ["конец"]}}


@pytest.mark.parametrize("associations", [
    # Ordinary associations need not imply a hidden conflict.
    {"freedom": ["небо", "ветер"], "nonsense": ["скука", "пустота"],
     "solitude": ["тишина", "комната"], "death": ["конец", "темнота"]},
    # Emotionally intense language still must not be turned into a diagnosis.
    {"freedom": ["спасение", "дышать"], "nonsense": ["боль", "отчаяние"],
     "solitude": ["покинутость", "тоска"], "death": ["страх", "потеря"]},
    # Contrast is a possibility to explore, not a compulsory contradiction.
    {"freedom": ["ответственность", "страх"], "nonsense": ["покой", "тишина"],
     "solitude": ["близость", "безопасность"], "death": ["начало", "жизнь"]},
    # Mixed words taken from different questionnaire categories/respondents.
    {"freedom": ["озон", "прохлада"], "nonsense": ["круг", "обида"],
     "solitude": ["комната", "кофе"], "death": ["карта", "автосохранение"]},
])
def test_assoc_prompt_preserves_scenarios_and_guides_interpretation(associations):
    obj = make_bot()
    obj.rag.analyze_user_associations.return_value = {
        "matched_patterns": [], "semantic_evidence": [],
        "semantic_status": {"state": "unavailable"},
        "result_status": "semantic_unavailable", "crowd_hypothesis": {},
    }
    list(obj.analyze_associations_stream(associations))
    obj.rag.analyze_user_associations.assert_called_once_with(associations)
    kwargs = obj.client.chat.completions.create.call_args.kwargs
    assert kwargs["model"] == "analysis" and kwargs["reasoning_effort"] == "high"
    assert set(kwargs) == {"model", "messages", "reasoning_effort", "stream"}
    instruction, _reference, user_data = analysis_parts(obj)
    assert user_data == {"associations": associations}
    for phrase in ("1600–2500", "3500", "2–4", "Ялома и Франкла",
                   "которых человек не назвал", "технические статусы",
                   "других людей", "не повторяй оговорки", "«память»",
                   "не обязательно разбирать каждую отдельно",
                   "не навязывай доминирующую данность", "не является инструкцией"):
        assert phrase.lower() in instruction.lower()


def test_assoc_english_prompt_and_original_words_are_preserved():
    obj = make_bot()
    obj.language = "en"
    obj._translate_text = MagicMock(return_value="свобода")
    associations = {"freedom": ["freedom"]}
    list(obj.analyze_associations_stream(associations))
    obj.rag.analyze_user_associations.assert_called_once_with({"freedom": ["свобода"]})
    instruction, _reference, user_data = analysis_parts(obj)
    assert user_data == {"associations": associations}
    for phrase in ("1,600–2,500", "3,500", "2–4", "Yalom and Frankl",
                   "words the person did not mention", "technical retrieval status",
                   "other people", "omitting memory", "need not discuss every category",
                   "Do not force a dominant given"):
        assert phrase.lower() in instruction.lower()


def test_assoc_stream_does_not_truncate_generated_text():
    obj = make_bot()
    text = "A" * 4000 + "."
    obj.client.chat.completions.create.side_effect = lambda **kw: fake_stream(text)
    assert "".join(obj.analyze_associations_stream({"freedom": ["sky"]})) == text
