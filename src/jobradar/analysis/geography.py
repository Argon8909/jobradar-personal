"""Intent evidence needs a geographic speech act, not just a matching quotation."""
import re

_QUOTED=re.compile(r'```[\s\S]*?```|`[^`]*`|«[^»]*»|“[^”]*”|"[^"]*"|\'[^\']*\'')
_GEO=re.compile(r'\b(?:географ(?:ия|ию|ии|ией)|регион(?:а|у|е|ы|ов|ах|ам|ом)?|стран(?:а|у|е|ы|ой|ах)?|город(?:а|у|е|ы|ов|ах|ом)?|территори(?:я|ю|и|ей))\b',re.I)
_ACTION=re.compile(r'измени\w*|изменить|смени\w*|сменить|поменя\w*|убери\w*|убрать|сними\w*|снять|расшир\w*|ищи|искать|найди\w*|найти|поиск\w*|давай',re.I)
_NEGATIVE=re.compile(r'не\s+(?:надо\s+|нужно\s+)?(?:меня\w*|изменя\w*|смен\w*|расшир\w*|трога\w*)\s+(?:(?:текущ\w*|сохран\w*|мои|эти|эту)\s+){0,3}(?:географ\w*|регион\w*|стран\w*|город\w*)|(?:географ\w*|регион\w*|стран\w*|город\w*)\s+не\s+(?:меня\w*|изменя\w*|трога\w*)',re.I)
_CHANGE_ACTION=re.compile(r'измени\w*|изменить|смени\w*|сменить|поменя\w*|убери\w*|убрать|сними\w*|снять|расшир\w*',re.I)


def _words(value):return re.findall(r'[а-яёa-z]+',value.casefold())
def _matches(value,phrase):
    words=_words(phrase)
    if not words:return False
    pattern=r'\s+'.join(re.escape(word[:max(4,len(word)-2)])+r'\w*' for word in words)
    return bool(re.search(r'\b'+pattern+r'\b',value,re.I))


def change_intent(request,change,profile,criteria):
    if not request:return False
    text=_QUOTED.sub(' ',request)
    if _NEGATIVE.search(text):return False
    if not _ACTION.search(text):return False
    # Geographic nouns must be part of an unquoted request, not the LLM's rationale.
    if _GEO.search(text) and _CHANGE_ACTION.search(text):return True
    roles=[profile.get('profession',''),*criteria.get('target_roles',[])]
    proposed=change.get('locations',[])
    if proposed and all(any(_matches(location,role) for role in roles if role) for location in proposed):return False
    # A quoted location value is allowed only with an unquoted locative speech act.
    for match in _QUOTED.finditer(request):
        if re.search(r'\b(?:в|во)\s*$',request[:match.start()],re.I):
            value=match[0].strip('«»“”"\'`')
            if any(_matches(value,location) for location in proposed):return True
    # A locative clause can name a new region. Without it, a role/citation is no change.
    for match in re.finditer(r'\b(?:в|во|по|из)\s+([^,;.!?\n]+)',text,re.I):
        if any(_matches(match[1],location) for location in proposed):return True
    # Explicit removal of geography can use an empty location list.
    return not proposed and bool(re.search(r'без\s+ограничени\w*|люб\w*\s+регион\w*|везде',text,re.I))
