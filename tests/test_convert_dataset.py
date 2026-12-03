import json
import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import convert_dataset as cd
from crowd_artifacts import build_artifacts

AGE_COL = "Напишите свой возраст (цифрами):"
FREEDOM_COL = "Подберите 5 слов-ассоциаций к слову свобода (желательно через запятую с маленькой буквы):"
FREE_FORM_COL = "Здесь можно написать что угодно в свободной форме (желательно связный текст):"


@pytest.mark.parametrize("raw,expected", [
    ("23", 23.0), (" 18 ", 18.0), ("16.5", 16.5), ("16,5", 16.5), (17, 17.0), (29.0, 29.0),
    ("двадцать девять лет", 29.0), ("Семнадцать", 17.0), ("сорок пять", 45.0),
    ("шестнадцать с половиной", 16.5), ("23 года", 23.0),
    ("", None), (None, None), (float("nan"), None), ("не скажу", None), ("17-18", None),
])
def test_parse_age(raw, expected):
    assert cd.parse_age(raw) == expected


def test_age_overrides(monkeypatch):
    monkeypatch.setattr(cd, "AGE_OVERRIDES", {"почти совершеннолетний": 17})
    assert cd.parse_age("Почти совершеннолетний") == 17.0


def test_minors_are_excluded_and_logged_by_id(tmp_path, caplog):
    rows = [
        {AGE_COL: "16.5", FREEDOM_COL: "полет", FREE_FORM_COL: "текст несовершеннолетнего"},
        {AGE_COL: "17", FREEDOM_COL: "ветер", FREE_FORM_COL: "ещё один"},
        {AGE_COL: "двадцать девять лет", FREEDOM_COL: "выбор", FREE_FORM_COL: "взрослый"},
        {AGE_COL: "18", FREEDOM_COL: "небо", FREE_FORM_COL: ""},
        {AGE_COL: "не скажу", FREEDOM_COL: "простор", FREE_FORM_COL: ""},
    ]
    xlsx = tmp_path / "in.xlsx"
    pd.DataFrame(rows).to_excel(xlsx, index=False)
    out = tmp_path / "dataset.json"
    report = {}
    with caplog.at_level("WARNING", logger="convert_dataset"):
        records = cd.convert_dataset(str(xlsx), str(out), report=report)

    assert [r["id"] for r in records] == [3, 4, 5]
    assert report == {"excluded_minor_ids": [1, 2], "age_unparsed_ids": [5]}
    saved = out.read_text(encoding="utf-8")
    assert "несовершеннолетнего" not in saved and "ещё один" not in saved
    assert "ids=[1, 2]" in caplog.text
    assert "несовершеннолетнего" not in caplog.text

    metrics = build_artifacts(out, tmp_path, excluded_by_reason={"age_under_18": 2})
    assert metrics["excluded_by_reason"] == {"age_under_18": 2}
    assert json.loads((tmp_path / "build_metrics.json").read_text(encoding="utf-8"))[
        "excluded_by_reason"] == {"age_under_18": 2}
