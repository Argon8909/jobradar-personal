"""User-level cancellation, independent of dialogue and executor ownership."""
import json
import re

from jobradar.storage import execution

_COMMAND=re.compile(r'(?:(?:останови(?:те)?|прекрати(?:те)?|отмени(?:те)?|заверши(?:те)?) (?:текущий |активный |этот )?поиск|стоп(?: поиск)?|stop(?: search)?)')
_CONFIRM={'да','давай','давайте','да, останови','да останови','да, останови поиск','да останови поиск','подтверждаю остановку'}


def direct_stop(text):
    value=' '.join(text.casefold().split()).strip(' .!?')
    value=re.sub(r'^пожалуйста[, ]+|[, ]+пожалуйста$','',value)
    return bool(_COMMAND.fullmatch(value))


def offered(manager):
    with manager.database.connection() as db:
        manager._session(db)
        current=execution.active(db,manager.user_id)
        runtime=json.loads(current['search_queries'] or '{}').get('execution',{}) if current else {}
        return manager.session_id in runtime.get('stop_offered_sessions',[])


def stop(manager, task_id=None):
    with manager.database.transaction() as db:
        manager._session(db)
        return execution.request_stop(db,manager.user_id,task_id)


def intercept(manager,text):
    value=' '.join(text.casefold().split()).strip(' .!?')
    if not direct_stop(text) and not (value in _CONFIRM and offered(manager)):
        return None
    # Affirmation is bound to the exact active task inside the same transaction.
    with manager.database.transaction() as db:
        manager._session(db)
        if not direct_stop(text):
            current=execution.active(db,manager.user_id)
            runtime=json.loads(current['search_queries'] or '{}').get('execution',{}) if current else {}
            if manager.session_id not in runtime.get('stop_offered_sessions',[]):return None
        data=execution.request_stop(db,manager.user_id)
    return {'answer':data['summary'],'calls':[],'control':True,'task_control':data}
