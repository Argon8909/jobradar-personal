"""One Playwright owner thread; save raw data before bounded handoff to analysis."""
import queue
import threading

from jobradar.diagnostics import record
from jobradar.sources.base import SourceError, SourceEvent
from jobradar.storage import search as tasks, vacancies
from .budget import SearchStop


class Collector:
    BUFFER_SIZE=32

    def __init__(self, service, manager, task_id, queries, budget, lease):
        self.service,self.manager,self.task_id=service,manager,task_id
        self.queries,self.budget,self.lease=queries,budget,lease
        self.items=queue.Queue(maxsize=self.BUFFER_SIZE)
        self.done,self.stopped=threading.Event(),threading.Event()
        self.thread=threading.Thread(target=self._run,name=f'jobradar-collector-{task_id}',daemon=True)
        self.error=None
        self.failure = None
        self.query_number = None
        self.stage = "collector"
        self.metrics=dict.fromkeys(('hh_discovered','hh_duplicates','hh_read','hh_saved','hh_incomplete','source_skipped'),0)
        self.coverage={'completed_queries':0,'source_complete':False,'hh_limit_reached':False}
        self.discovered,self.seen,self.read_keys=set(),set(),set()
        self.state='pending'
        self.notice=None

    def start(self):
        self.thread.start()
        return self

    def _check(self):
        self.budget.check()
        if self.stopped.is_set():raise SearchStop('EXECUTION_STOPPED','Сбор прекращён.')

    def _progress(self):
        self.lease.progress('collector',state=self.state,**self.metrics,**self.coverage,
                            buffered=self.items.qsize(),notice=self.notice,error=self.failure)

    def _failed(self, error):
        self.error = error
        self.state = "failed"
        self.failure = {"code": error.code, "stage": error.stage or self.stage,
                        "query_number": self.query_number, "message": str(error)}
        if error.exception_type:
            self.failure["exception_type"] = error.exception_type
        record("search", "collector_failed", task_id=self.task_id,
               **{key: value for key, value in self.failure.items() if key != "message"})

    def _put(self,kind,value):
        while not self.stopped.is_set():
            self._check()
            try:
                self.items.put((kind,value),timeout=.1)
                return
            except queue.Full:pass
        self.budget.check()
        raise SearchStop('EXECUTION_STOPPED','Сбор прекращён.')

    def _discover(self,source,external_id):
        key=(source,str(external_id))
        if key in self.discovered:return True
        if len(self.discovered)>=self.service.settings.values['search']['max_source_vacancies']:return False
        self.discovered.add(key);self.seen.add(key)
        self.metrics['hh_discovered']=len(self.discovered)
        return True

    def _run(self):
        self.state='running'
        try:
            self._progress()
            for self.query_number, query in enumerate(self.queries, start=1):
                self._check()
                self.stage = "source_search"
                remaining=self.service.settings.values['search']['max_source_vacancies']-len(self.discovered)
                if remaining<=0:break
                source=self.service.sources[query['source']]
                controlled=getattr(source,'controlled_search',None)
                search=controlled or source.search
                options={'before_operation':lambda:self.lease.admit('hh')} if controlled else {}
                iterator=iter(search(query,limit=remaining,deadline=self.budget.deadline,seen=self.seen,**options))
                try:
                    # No browser objects cross this thread boundary.
                    while True:
                        self._check()
                        self.lease.admit('collector_next')
                        try:item=next(iterator)
                        except StopIteration:break
                        if isinstance(item,SourceEvent):
                            self._check()
                            if item.kind=='source_discovered':
                                if not self._discover(query['source'],item.external_id):break
                                self._progress();continue
                            if item.kind=='source_duplicate':
                                self.metrics['hh_duplicates']+=1;self._progress();continue
                            if item.kind=='source_warning':
                                if item.external_id and not self._discover(query['source'],item.external_id):break
                                self.metrics['source_skipped']+=1
                                if item.code=='VACANCY_CLOSED' and item.external_id:
                                    with self.service.database.transaction() as db:
                                        self.lease.check_db(db)
                                        vacancies.mark_closed(db,query['source'],item.external_id)
                            self.notice={'event':item.kind,'code':item.code,'message':item.message}
                            self._progress();self._put('event',item)
                            continue
                        # An already-read source is saved even if the read used the last time slice.
                        if item.source!=query['source'] or not item.external_id:
                            self.metrics['source_skipped']+=1
                            self._put('event',SourceEvent('source_warning','SOURCE_DATA_ERROR','Источник вернул некорректный идентификатор.'))
                            continue
                        key=(item.source,str(item.external_id))
                        if not self._discover(*key):break
                        if key in self.read_keys:
                            self.metrics['hh_duplicates']+=1;self._progress();continue
                        self.read_keys.add(key)
                        self.metrics['hh_read' if item.description else 'hh_incomplete']+=1
                        self.stage = "source_persistence"
                        with self.service.database.transaction() as db:
                            self.lease.check_db(db)
                            self.manager._active(db)
                            vid=vacancies.upsert_raw(db,item)
                            tasks.attach(db,self.task_id,vid,'source')
                        self.metrics['hh_saved']+=1
                        self.stage = "source_search"
                        self._progress()
                        self._put('vacancy',vid)
                        self._check()
                finally:
                    close=getattr(iterator,'close',None)
                    if close:close()
                self._check()
                self.coverage['completed_queries']+=1
            self.coverage['hh_limit_reached']=len(self.discovered)>=self.service.settings.values['search']['max_source_vacancies']
            self.coverage['source_complete']=self.coverage['completed_queries']==len(self.queries) and not self.coverage['hh_limit_reached']
            self.state='completed'
        except SearchStop as exc:
            self.error = exc
            self.state = "cancelled" if exc.code in ("USER_CANCELLED", "EXECUTION_STOPPED") else "failed"
        except SourceError as exc:
            self._failed(exc)
        except Exception as exc:
            self._failed(SourceError("COLLECTOR_ERROR", "Не удалось продолжить сбор источника.",
                                     exception_type=type(exc).__name__))
        finally:
            try:self._progress()
            except Exception:pass  # Lost ownership must not create an unhandled thread failure.
            finally:self.done.set()

    def close(self):
        self.stopped.set()
        self.thread.join()
