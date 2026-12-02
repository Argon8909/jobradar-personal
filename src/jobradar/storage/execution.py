"""Atomic reservations and fenced leases in existing search_tasks JSON metadata."""
import json
import time
import uuid

from jobradar.profiles.contracts import ProfileError
from . import search as tasks

LEASE_SECONDS = 60
HEARTBEAT_SECONDS = 5


def active(db, user_id):
    row = db.execute("SELECT t.* FROM search_tasks t JOIN search_contexts c ON c.id=t.context_id "
                     "JOIN user_profiles p ON p.id=c.profile_id WHERE p.user_id=? AND t.state IN ('pending','running') "
                     "ORDER BY t.id LIMIT 1",(user_id,)).fetchone()
    return dict(row) if row else None


def assert_idle(db, user_id):
    current = active(db,user_id)
    if current:
        raise ProfileError('SEARCH_ALREADY_RUNNING',f"Поиск #{current['id']} уже выполняется. Дождитесь его завершения или остановите поиск; изменения сейчас не применены.")


def reserve(db, state, goal, target):
    owner = uuid.uuid4().hex
    task_id = tasks.create_task(db,state,goal,target)
    db.execute("UPDATE search_tasks SET state='pending',search_queries=? WHERE id=?",
               (json.dumps({'execution':{'owner':owner,'lease_until':time.time()+LEASE_SECONDS,
                   'collector':{'state':'pending'},'analysis':{'state':'pending'}}}),task_id))
    return task_id,owner


def check(db, task_id, owner):
    row = db.execute("SELECT state,search_queries FROM search_tasks WHERE id=?",(task_id,)).fetchone()
    execution = json.loads(row['search_queries'] or '{}').get('execution',{}) if row else {}
    if (not row or row['state'] not in ('pending','running') or execution.get('owner') != owner
            or execution.get('lease_until',0) <= time.time()):
        raise ProfileError('EXECUTOR_LOST','Исполнитель больше не владеет поисковой задачей.')
    return execution


def update(db, task_id, owner, **fields):
    execution = check(db,task_id,owner)
    execution.update(fields)
    db.execute("UPDATE search_tasks SET search_queries=json_set(search_queries,'$.execution',json(?)) WHERE id=?",
               (json.dumps(execution,ensure_ascii=False),task_id))


def recover(db):
    """Never touch another live executor. No checkpoint recovery or automatic resume."""
    stamp=time.time()
    rows=db.execute("SELECT id FROM search_tasks WHERE state IN ('pending','running') AND "
                    "coalesce(json_extract(search_queries,'$.execution.lease_until'),0)<=?",(stamp,)).fetchall()
    for row in rows:
        saved=db.execute('SELECT count(*) FROM task_vacancies WHERE task_id=?',(row['id'],)).fetchone()[0]
        tasks.finish(db,row['id'],partial=bool(saved),failed=not saved,reason='INTERRUPTED: исполнитель недоступен, задача не возобновлена')
    return len(rows)


def state_for_task(db, user_id, task_id=None):
    row=db.execute("SELECT t.id,t.context_id,c.title,c.criteria,c.criteria_revision,p.id AS profile_id,p.profile_data,p.revision "
                   "FROM search_tasks t JOIN search_contexts c ON c.id=t.context_id JOIN user_profiles p ON p.id=c.profile_id "
                   "WHERE p.user_id=? AND (? IS NULL OR t.id=?) "
                   "ORDER BY (t.state IN ('pending','running')) DESC,t.id DESC LIMIT 1",(user_id,task_id,task_id)).fetchone()
    if not row:
        if task_id is not None:raise ProfileError('TASK_NOT_FOUND','Поиск недоступен.')
        return None,None
    return row['id'],{'active_context_id':row['context_id'],
        'profile':{'profile_id':row['profile_id'],'revision':row['revision'],'profile_data':json.loads(row['profile_data'])},
        'context':{'context_id':row['context_id'],'name':row['title'],'criteria_revision':row['criteria_revision'],'criteria':json.loads(row['criteria'])}}


def admit(db, task_id, owner, operation):
    """Linearization point: admission and stop acceptance use the same SQLite writer lock."""
    current=check(db,task_id,owner)
    if current.get('stop_requested'):
        from jobradar.search.budget import SearchStop
        raise SearchStop('USER_CANCELLED','Пользователь запросил остановку поиска.')
    admissions=current.get('admissions',{})
    admissions[operation]=admissions.get(operation,0)+1
    update(db,task_id,owner,admissions=admissions)


def request_stop(db, user_id, task_id=None):
    if task_id is not None and (type(task_id) is not int or not 0<task_id<=2**63-1):
        raise ProfileError('VALIDATION_ERROR','Некорректный номер поисковой задачи.')
    recover(db)
    if task_id is not None:
        _,state=state_for_task(db,user_id,task_id)
        current=tasks.task(db,state['active_context_id'],task_id)
        if current['state'] not in ('pending','running'):
            return {'task_id':task_id,'status':current['state'],'outcome':'no_active',
                    'summary':f'Поиск #{task_id} уже завершён. Его статус и результаты не изменены.'}
    else:
        current=active(db,user_id)
    if not current:
        task_id,state=state_for_task(db,user_id)
        status=tasks.task(db,state['active_context_id'],task_id)['state'] if task_id else None
        return {'task_id':task_id,'status':status,'outcome':'no_active',
                'summary':'Активного поиска нет. Завершённые задачи и сохранённые результаты не изменены.'}
    metadata=json.loads(current['search_queries'] or '{}')
    runtime=metadata.get('execution',{})
    repeated=bool(runtime.get('stop_requested'))
    if not repeated:
        runtime.update(stop_requested=True,stop_requested_at=time.time())
        db.execute("UPDATE search_tasks SET search_queries=json_set(search_queries,'$.execution',json(?)) WHERE id=?",
                   (json.dumps(runtime,ensure_ascii=False),current['id']))
    return {'task_id':current['id'],'status':current['state'],'outcome':'already_requested' if repeated else 'requested',
            'summary':f"Остановка поиска #{current['id']} принята. Новые операции не допускаются; ждём завершения начатых. Сохранённые результаты останутся доступны."}


def offer_stop(db, user_id, session_id):
    current=active(db,user_id)
    if not current:return None
    runtime=json.loads(current['search_queries'] or '{}').get('execution',{})
    sessions=runtime.get('stop_offered_sessions',[])
    if session_id not in sessions:
        runtime['stop_offered_sessions']=[*sessions,session_id]
        db.execute("UPDATE search_tasks SET search_queries=json_set(search_queries,'$.execution',json(?)) WHERE id=?",
                   (json.dumps(runtime,ensure_ascii=False),current['id']))
    return current['id']


def finish_owned(db, task_id, owner, **finish_options):
    current=check(db,task_id,owner)
    if current.get('stop_requested'):
        analysis={**current.get('analysis',{}),'state':'cancelled'}
        collector=current.get('collector',{})
        if collector.get('state') in ('pending','running'):
            collector={**collector,'state':'cancelled'}
        update(db,task_id,owner,analysis=analysis,collector=collector)
        db.execute("UPDATE search_tasks SET state='cancelled',is_partial=0,stop_reason='USER_CANCELLED: остановлено пользователем',"
                   "completed_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",(task_id,))
    else:
        tasks.finish(db,task_id,**finish_options)
