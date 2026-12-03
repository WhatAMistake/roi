"""
Конвертация датасета из xlsx в структурированный JSON для RAG.
"""

import json
import logging
import re
from pathlib import Path
from typing import Optional

import pandas as pd

logger = logging.getLogger(__name__)

MIN_AGE = 18

# Free-text ages the parser cannot read: raw value (lowercase, stripped) -> age.
AGE_OVERRIDES: dict[str, float] = {}

_RU_NUMBER_WORDS = {
    "ноль": 0, "один": 1, "одна": 1, "одно": 1, "два": 2, "две": 2, "три": 3, "четыре": 4,
    "пять": 5, "шесть": 6, "семь": 7, "восемь": 8, "девять": 9, "десять": 10,
    "одиннадцать": 11, "двенадцать": 12, "тринадцать": 13, "четырнадцать": 14,
    "пятнадцать": 15, "шестнадцать": 16, "семнадцать": 17, "восемнадцать": 18,
    "девятнадцать": 19, "двадцать": 20, "тридцать": 30, "сорок": 40, "пятьдесят": 50,
    "шестьдесят": 60, "семьдесят": 70, "восемьдесят": 80, "девяносто": 90, "сто": 100,
}


def parse_age(raw) -> Optional[float]:
    """Parse a free-form age ("23", "16.5", "двадцать девять лет"); None if unreadable."""
    if raw is None or (not isinstance(raw, str) and pd.isna(raw)):
        return None
    text = str(raw).strip().lower().replace("ё", "е")
    if not text:
        return None
    if text in AGE_OVERRIDES:
        return float(AGE_OVERRIDES[text])
    numbers = re.findall(r"\d+(?:[.,]\d+)?", text)
    if len(numbers) == 1:
        return float(numbers[0].replace(",", "."))
    if numbers:
        return None  # "17-18", "20 или 21": ambiguous, needs an override
    total, seen = 0, False
    for word in re.findall(r"[а-я]+", text):
        if word in _RU_NUMBER_WORDS:
            total += _RU_NUMBER_WORDS[word]
            seen = True
    if not seen:
        return None
    if "половин" in text:
        total += 0.5
    return float(total)


def parse_associations(assoc_str: str) -> list[str]:
    """Парсинг строки ассоциаций в список слов."""
    if pd.isna(assoc_str) or not assoc_str.strip():
        return []
    
    # Разделители: запятая, пробел, точка с запятой
    associations = []
    for sep in [',', ';', ' ']:
        if sep in assoc_str:
            associations = [a.strip().lower() for a in assoc_str.split(sep) if a.strip()]
            break
    
    if not associations:
        associations = [assoc_str.strip().lower()]
    
    return associations


def convert_dataset(input_path: str, output_path: str, report: Optional[dict] = None):
    """Конвертация xlsx в JSON.

    Rows whose age parses below MIN_AGE are excluded. If `report` is given, it
    receives the excluded and unparsed-age record ids (ids only, no content).
    """

    # Читаем xlsx
    df = pd.read_excel(input_path)

    # Нормализуем названия колонок
    df.columns = [str(c).strip() for c in df.columns]

    records = []
    excluded_minor_ids: list[int] = []
    age_unparsed_ids: list[int] = []

    for idx, row in df.iterrows():
        record = {
            "id": idx + 1,
            "timestamp": str(row.get("Отметка времени", "")),
            
            # Ассоциации к четырём данностям
            "associations": {
                "freedom": parse_associations(row.get("Подберите 5 слов-ассоциаций к слову свобода (желательно через запятую с маленькой буквы):", "")),
                "nonsense": parse_associations(row.get("Подберите 5 слов-ассоциаций к слову бессмысленность:", "")),
                "solitude": parse_associations(row.get("Подберите 5 слов-ассоциаций к слову одиночество:", "")),
                "death": parse_associations(row.get("Подберите 5 слов-ассоциаций к слову смерть:", ""))
            },
            
            # Свободные ответы
            "narratives": {
                "about_self": str(row.get("Расскажите о себе (в свободной форме, можно без конкретики):", "")).strip() if pd.notna(row.get("Расскажите о себе (в свободной форме, можно без конкретики):", "")) else "",
                "school_story": str(row.get("Расскажите забавную историю из ваших школьных времён:", "")).strip() if pd.notna(row.get("Расскажите забавную историю из ваших школьных времён:", "")) else "",
                "first_therapist": str(row.get("Расскажите о вашем первом психологе (если был таковой):", "")).strip() if pd.notna(row.get("Расскажите о вашем первом психологе (если был таковой):", "")) else "",
                "first_death": str(row.get("Помните ли вы, когда впервые столкнулись со смертью? Расскажите:", "")).strip() if pd.notna(row.get("Помните ли вы, когда впервые столкнулись со смертью? Расскажите:", "")) else "",
                "free_form": str(row.get("Здесь можно написать что угодно в свободной форме (желательно связный текст):", "")).strip() if pd.notna(row.get("Здесь можно написать что угодно в свободной форме (желательно связный текст):", "")) else ""
            },
            
            # Демография
            "demographics": {
                "is_lonely": str(row.get("Вы одиноки? ", "")).strip() if pd.notna(row.get("Вы одиноки? ", "")) else "",
                "is_happy": str(row.get("Вы скорее счастливы?", "")).strip() if pd.notna(row.get("Вы скорее счастливы?", "")) else "",
                "age": str(row.get("Напишите свой возраст (цифрами):", "")).strip() if pd.notna(row.get("Напишите свой возраст (цифрами):", "")) else "",
                "gender": str(row.get("Выберите пол:", "")).strip() if pd.notna(row.get("Выберите пол:", "")) else ""
            }
        }
        
        age = parse_age(record["demographics"]["age"])
        if age is None:
            age_unparsed_ids.append(record["id"])
        elif age < MIN_AGE:
            excluded_minor_ids.append(record["id"])
            continue

        # Добавляем только если есть хотя бы одна ассоциация
        if any(record["associations"].values()):
            records.append(record)

    if excluded_minor_ids:
        logger.warning("Excluded %d record(s) with age < %d: ids=%s",
                       len(excluded_minor_ids), MIN_AGE, excluded_minor_ids)
    if age_unparsed_ids:
        logger.warning("Age could not be parsed (kept; add to AGE_OVERRIDES if needed): ids=%s",
                       age_unparsed_ids)
    if report is not None:
        report["excluded_minor_ids"] = excluded_minor_ids
        report["age_unparsed_ids"] = age_unparsed_ids

    # Сохраняем JSON
    with open(output_path, 'w', encoding='utf-8') as f:
        json.dump(records, f, ensure_ascii=False, indent=2)

    print(f"Конвертировано {len(records)} записей")
    print(f"Сохранено в: {output_path}")
    
    return records


if __name__ == "__main__":
    import argparse
    from crowd_artifacts import build_artifacts

    root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="Convert an XLSX and build the canonical crowd artifacts")
    parser.add_argument("--input", type=Path, default=root.parent / "AI-Existential Helper (crowd source) (Ответы).xlsx")
    parser.add_argument("--data-dir", type=Path, default=root / "data")
    parser.add_argument("--force", action="store_true", help="Allow replacing existing canonical artifacts")
    args = parser.parse_args()
    names = ("dataset.json", "association_index.json", "association_items.json", "narrative_chunks.json")
    existing = [name for name in names if (args.data_dir / name).exists()]
    if existing and not args.force:
        parser.error(f"Refusing to overwrite existing files: {', '.join(existing)}; use --force")
    if not args.input.is_file():
        parser.error(f"Input file does not exist: {args.input}")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args.data_dir.mkdir(parents=True, exist_ok=True)
    dataset = args.data_dir / "dataset.json"
    report: dict = {}
    convert_dataset(str(args.input), str(dataset), report=report)
    build_artifacts(dataset, args.data_dir, excluded_by_reason={
        "age_under_18": len(report["excluded_minor_ids"]),
    })
