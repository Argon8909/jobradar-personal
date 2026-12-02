"""Short-lived opaque capabilities; never tool arguments or LLM input."""
import copy
import secrets
import threading
import time

from .contracts import ProfileError

TTL_SECONDS=300
_LIMIT=1024
_guard=threading.Lock()
_pending={}


def issue(binding):
    with _guard:
        stamp=time.monotonic()
        for token,(until,_) in list(_pending.items()):
            if until<=stamp:_pending.pop(token,None)
        while len(_pending)>=_LIMIT:_pending.pop(next(iter(_pending)))
        token=secrets.token_urlsafe(32)
        _pending[token]=(stamp+TTL_SECONDS,copy.deepcopy(binding))
        return token


def consume(token,binding):
    with _guard:
        record=_pending.pop(token,None) if isinstance(token,str) else None
    if record is None:
        raise ProfileError('CONFIRMATION_REQUIRED','Сначала покажите последствия и подтвердите конкретное действие.')
    until,expected=record
    if until<=time.monotonic() or expected!=binding:
        raise ProfileError('REVISION_CONFLICT','Подтверждение устарело: контекст изменился. Просмотрите условия и подтвердите заново.')


def discard(token):
    with _guard:_pending.pop(token,None)
