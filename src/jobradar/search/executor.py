"""Bounded local execution, detached from HTTP; SQLite is the ownership authority."""
import threading

from jobradar.diagnostics import record
from jobradar.events import collect
from jobradar.profiles import ProfileError
from jobradar.storage import execution, search as tasks
from .budget import SearchStop


class TaskLease:
    def __init__(self, database, task_id, owner):
        self.database,self.task_id,self.owner=database,task_id,owner
        self.closed=threading.Event()
        self.stop_operations=threading.Event()  # Internal fail-closed signal; user stop is persisted in SQLite.
        self.heartbeat=threading.Thread(target=self._renew,name=f'jobradar-lease-{task_id}',daemon=True)

    def __enter__(self):
        with self.database.transaction() as db:
            self.check_db(db)
            db.execute("UPDATE search_tasks SET state='running' WHERE id=?",(self.task_id,))
        self.heartbeat.start()
        return self

    def check_db(self,db):
        return execution.check(db,self.task_id,self.owner)

    def check(self):
        if self.stop_operations.is_set():
            raise SearchStop('EXECUTION_STOPPED','Новые операции исполнителя прекращены.')
        try:
            with self.database.connection() as db:
                current=self.check_db(db)
                if current.get("stop_requested"):
                    raise SearchStop("USER_CANCELLED","Пользователь запросил остановку поиска.")
        except ProfileError:
            raise SearchStop('EXECUTOR_LOST','Исполнитель больше не владеет поисковой задачей.') from None

    def admit(self,operation):
        with self.database.transaction() as db:
            execution.admit(db,self.task_id,self.owner,operation)

    def progress(self,stage,**fields):
        with self.database.transaction() as db:
            current=self.check_db(db).get(stage,{})
            execution.update(db,self.task_id,self.owner,**{stage:{**current,**fields}})

    def _renew(self):
        import time
        while not self.closed.wait(execution.HEARTBEAT_SECONDS):
            try:
                with self.database.transaction() as db:
                    execution.update(db,self.task_id,self.owner,lease_until=time.time()+execution.LEASE_SECONDS)
            except Exception:
                # Never resurrect an expired lease. All writes are fenced as well.
                self.stop_operations.set()
                return

    def __exit__(self,exc_type,*args):
        self.closed.set()
        self.heartbeat.join()
        with self.database.transaction() as db:
            try:self.check_db(db)
            except ProfileError:return
            saved=db.execute('SELECT count(*) FROM task_vacancies WHERE task_id=?',(self.task_id,)).fetchone()[0]
            unexpected=exc_type is not None and exc_type is not GeneratorExit
            code='EXECUTOR_ERROR' if unexpected else 'INTERRUPTED'
            execution.update(db,self.task_id,self.owner,analysis={**self.check_db(db).get('analysis',{}),'state':'failed','error_code':code})
            execution.finish_owned(db,self.task_id,self.owner,partial=bool(saved),failed=not saved,reason=code + ': исполнитель завершился до окончания задачи')


class BackgroundSearch:
    def __init__(self, service):
        self.service=service
        self.guard=threading.Lock()
        self.threads={}

    def start(self,manager,arguments,state):
        reservation=self.service.reserve(manager,arguments,state)
        task_id,owner=reservation
        def run():
            try:
                collect(self.service.search(manager,arguments,state,reservation=reservation))
            except Exception:
                record('search','background_failed',task_id=task_id)
            finally:
                with self.guard:self.threads.pop(task_id,None)
        thread=threading.Thread(target=run,name=f'jobradar-analysis-{task_id}',daemon=True)
        try:
            with self.guard:
                self.threads[task_id]=thread
                thread.start()
        except Exception:
            with self.guard:self.threads.pop(task_id,None)
            with self.service.database.transaction() as db:
                execution.check(db,task_id,owner)
                tasks.finish(db,task_id,failed=True,reason='EXECUTOR_START_FAILED: не удалось запустить поиск')
            raise ProfileError('EXECUTOR_START_FAILED','Не удалось запустить фоновый поиск. Повторите команду.') from None
        return {'task_id':task_id,'status':'pending','background':True,
                'summary':f'Поиск #{task_id} запущен в фоне. Можно продолжать диалог; прогресс и результаты доступны в панели поиска.'}
