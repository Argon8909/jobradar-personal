"""Stable suitability labels; scores order results, never assign categories."""

SUITABLE = "Подходит"
PROMISING = "Перспективная"
UNCERTAIN = "Неопределённая"
UNSUITABLE = "Не подходит"
CATEGORIES = (SUITABLE, PROMISING, UNCERTAIN, UNSUITABLE)
MAIN = (SUITABLE, PROMISING)

_LABELS = {label.casefold():label for label in CATEGORIES}
# Previous versions wrote this deterministic hard-filter verdict.
_LABELS["не соответствует обязательным условиям"] = UNSUITABLE


def category(assessment):
    value = (assessment or {}).get("decision")
    return _LABELS.get(value.strip().casefold(), UNCERTAIN) if isinstance(value,str) else UNCERTAIN


def category_known(assessment):
    value = (assessment or {}).get("decision")
    return isinstance(value,str) and value.strip().casefold() in _LABELS
