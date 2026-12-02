"""The v0.2 subset of FR-043, using existing status/criteria/revision columns."""
import json
from datetime import datetime, timedelta, timezone

from jobradar.storage import profiles as repository
from jobradar.storage.execution import assert_idle
from .contracts import ProfileError, validate
from . import confirmations

ACTIONS=frozenset(('clear_context','reset_context','archive_context','restore_context'))
REQUIRE_CONFIRMATION=frozenset(('reset_context','archive_context'))
READS=frozenset(('list_contexts','get_context'))


def status(row):
    return 'active' if row['status'] in (None,'','active') else row['status']


def usable(row):
    if status(row)!='active':raise ProfileError('CONTEXT_ARCHIVED','Контекст недоступен для поиска. Восстановите архивный контекст и выберите его явно.')


def _version(row):
    return (row['id'],row['profile_id'],row['criteria_revision'],row['updated_at'],status(row),row['criteria'])


def _binding(db,manager,action,arguments,row):
    session=repository.session(db,manager.session_id)
    epoch=db.execute("SELECT coalesce(max(t.id),0) FROM search_tasks t JOIN search_contexts c ON c.id=t.context_id "
                     "JOIN user_profiles p ON p.id=c.profile_id WHERE p.user_id=?",(manager.user_id,)).fetchone()[0]
    return (str(manager.database.path),manager.user_id,manager.session_id,action,arguments,_version(row),session['active_context_id'],session['updated_at'],epoch)


def _touch(row):
    stamp=datetime.now(timezone.utc)
    try:
        previous=datetime.fromisoformat(row['updated_at'].replace('Z','+00:00'))
        if previous.tzinfo is None:previous=previous.replace(tzinfo=timezone.utc)
        if stamp<=previous:stamp=previous+timedelta(microseconds=1)
    except (TypeError,ValueError,AttributeError):pass
    return stamp.isoformat()


def _criteria_after(action,old,fields):
    updated=json.loads(json.dumps(old,ensure_ascii=False))
    if action=='reset_context':return {'schema_version':1}
    if action!='clear_context':return updated
    for field in fields:
        root,_,child=field.partition('.')
        if not child:updated.pop(root,None)
        elif root=='salary':
            if isinstance(updated.get(root),dict):
                updated[root].pop(child,None)
                if not updated[root]:updated.pop(root)
        elif isinstance(updated.get(root),list):
            updated[root]=[item for item in updated[root] if item.get('attribute')!=child]
    return updated


class ContextOperations:
    def get_context(self,context_id):
        validate('get_context',{'context_id':context_id})
        with self.database.transaction() as db:
            session=self._session(db);row=self._owned_context(db,context_id)
            result=self._context_summary(row,session['active_context_id'])
            result.update(source='SQLite',active_context_id=session['active_context_id'],
                saved_criteria=json.loads(row['criteria'] or '{}'),criteria_revision=row['criteria_revision'])
            profile=repository.profile(db,row['profile_id'])
            result['profession']=json.loads(profile['profile_data'] or '{}').get('profession')
            result['history_counts']={name:db.execute(f'SELECT count(*) FROM {table} WHERE context_id=?',(context_id,)).fetchone()[0]
                for name,table in (('messages','messages'),('tasks','search_tasks'),('assessments','context_vacancies'))}
            return result

    def prepare_context_action(self,action,context_id,fields=None):
        if action not in ACTIONS:raise ProfileError('VALIDATION_ERROR','Неизвестная операция контекста.')
        arguments={'context_id':context_id,**({'fields':fields} if action=='clear_context' else {})}
        arguments=validate(action,arguments)
        with self.database.transaction() as db:
            self._session(db);row=self._owned_context(db,context_id)
            assert_idle(db,self.user_id)
            if action in ('clear_context','reset_context'):usable(row)
            old=json.loads(row['criteria'] or '{}')
            after=_criteria_after(action,old,arguments.get('fields',[]))
            affected=[r[0] for r in db.execute('SELECT id FROM user_sessions WHERE active_context_id=?',(context_id,))]
            preview={'action':action,'context_id':context_id,'name':row['title'],'status':status(row),
                'before':old,'after':after,'fields':arguments.get('fields',[]),
                'will_leave_context':action=='archive_context' and bool(affected),
                'preserved':['профессиональный профиль','история диалога и поиска','вакансии','универсальные карточки','сохранённые оценки'],
                'assessments_will_be_stale':old!=after,'restores_without_activation':action=='restore_context'}
            binding=_binding(db,self,action,arguments,row)
            return {'confirmation':confirmations.issue(binding),'preview':preview}

    def _context_action(self,action,context_id,fields=None,*,authorized=False,confirmation=None):
        arguments={'context_id':context_id,**({'fields':fields} if action=='clear_context' else {})}
        arguments=validate(action,arguments)
        self._authorize(authorized)
        with self.database.transaction() as db:
            session=self._session(db);row=self._owned_context(db,context_id)
            assert_idle(db,self.user_id)
            if action in REQUIRE_CONFIRMATION or confirmation is not None:
                confirmations.consume(confirmation,_binding(db,self,action,arguments,row))
            if action in ('clear_context','reset_context'):usable(row)
            old=json.loads(row['criteria'] or '{}')
            after=_criteria_after(action,old,arguments.get('fields',[]))
            changed=False
            if action in ('clear_context','reset_context') and old!=after:
                repository.update_context(db,context_id,after);changed=True
            elif action=='archive_context':
                if status(row)!='archived':
                    db.execute("UPDATE search_contexts SET status='archived',updated_at=? WHERE id=?",(_touch(row),context_id));changed=True
                # All sessions are detached in the same transaction, not just this tab.
                db.execute("UPDATE user_sessions SET active_context_id=NULL,updated_at=? WHERE active_context_id=?",(repository.now(),context_id))
            elif action=='restore_context':
                if status(row)=='archived':
                    db.execute("UPDATE search_contexts SET status='active',updated_at=? WHERE id=?",(_touch(row),context_id));changed=True
                elif status(row)!='active':raise ProfileError('CONTEXT_ARCHIVED','Неизвестный статус контекста; восстановление не выполнено.')
            current=repository.context(db,context_id)
            active=repository.session(db,self.session_id)['active_context_id']
            return {**self._context_summary(current,active),'source':'SQLite','saved_criteria':json.loads(current['criteria'] or '{}'),
                'criteria_revision':current['criteria_revision'],'active_context_id':active,'changed':changed,
                'action':action,'preserved_history':True}

    def clear_context(self,context_id,fields,*,authorized=False,confirmation=None):
        return self._context_action('clear_context',context_id,fields,authorized=authorized,confirmation=confirmation)

    def reset_context(self,context_id,*,authorized=False,confirmation=None):
        return self._context_action('reset_context',context_id,authorized=authorized,confirmation=confirmation)

    def archive_context(self,context_id,*,authorized=False,confirmation=None):
        return self._context_action('archive_context',context_id,authorized=authorized,confirmation=confirmation)

    def restore_context(self,context_id,*,authorized=False,confirmation=None):
        return self._context_action('restore_context',context_id,authorized=authorized,confirmation=confirmation)
