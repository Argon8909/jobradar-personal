"""Small, extensible proof rules. Unrecognised or ambiguous roles always pass."""

import json
import re
from functools import lru_cache
from importlib.resources import files


class ProfessionRules:
    def __init__(self, data):
        if not isinstance(data,dict) or data.get("version") != 1:
            raise ValueError("profession_rules: expected version 1")
        families = data.get("families")
        if not isinstance(families,dict) or not families:
            raise ValueError("profession_rules.families must be a nonempty object")
        self.patterns = {}
        for name,aliases in families.items():
            if not isinstance(name,str) or not name or not isinstance(aliases,list) or not aliases:
                raise ValueError("profession_rules: every family needs aliases")
            if any(not isinstance(alias,str) or not alias.strip() for alias in aliases):
                raise ValueError("profession_rules: aliases must be nonempty strings")
            self.patterns[name] = [re.compile(r"(?<!\w)" + r"\s+".join(re.escape(word) for word in alias.casefold().split()) + r"(?!\w)") for alias in aliases]
        pairs = data.get("incompatible_pairs")
        if not isinstance(pairs,list):
            raise ValueError("profession_rules.incompatible_pairs must be an array")
        self.pairs = set()
        for pair in pairs:
            if (not isinstance(pair,list) or len(pair) != 2 or any(not isinstance(name,str) or name not in families for name in pair)
                    or pair[0] == pair[1]):
                raise ValueError("profession_rules: incompatible pair must reference two different families")
            self.pairs.add(frozenset(pair))

    def family(self, title):
        if not isinstance(title,str):
            return None
        matches = [name for name,patterns in self.patterns.items() if any(pattern.search(title.casefold()) for pattern in patterns)]
        return matches[0] if len(matches) == 1 else None

    def mismatch(self, raw, criteria, profession=None, card=None):
        targets = criteria.get("target_roles") or ([profession] if profession else [])
        families = [self.family(target) for target in targets]
        # An unknown additional target may legitimately cover the candidate.
        if not families or None in families:
            return None
        observed = self.family(raw.get("title"))
        if observed is None:
            return None
        if card and card.get("profession") and self.family(card["profession"]) not in (None,observed):
            return None
        if all(frozenset((target,observed)) in self.pairs for target in families):
            return "Профессиональная группа объявления доказанно несовместима с направлениями текущего поиска."
        return None


@lru_cache(maxsize=1)
def profession_rules():
    return ProfessionRules(json.loads(files("jobradar.search").joinpath("profession_rules.json").read_text(encoding="utf-8")))
