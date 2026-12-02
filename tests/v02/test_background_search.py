"""Independent execution, atomic admission and fencing; no external integrations."""
import copy
import json
import multiprocessing
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'tests/v01'))
from test_search import FixtureLLM, FixtureSource, raw
from test_search_stream import CombinedClient
from test_dialogue import answer, intent, calls
from jobradar.config import load_settings
from jobradar.events import collect
from jobradar.profiles import ProfileManager, ProfileError
from jobradar.search.collector import Collector
from jobradar.search.service import SearchService
from jobradar.storage import Database, execution, search as tasks, vacancies
from jobradar.web.app import create_app


def race_reserve(path,state,barrier,output):
    db=Database(path);db.initialize()
    barrier.wait(10)
    try:
        with db.transaction() as connection:reservation=execution.reserve(connection,state,'race',1)
        output.put(('ok',reservation[0]))
    except ProfileError as exc:output.put((exc.code,None))


class GatedClient(CombinedClient):
    def __init__(self):
        super().__init__();self.entered=threading.Event();self.release=threading.Event()
        self.fail=False

    def complete(self,messages,**kwargs):
        try:data=json.loads(messages[1]['content']).get('input',{})
        except (ValueError,IndexError):data={}
        if data.get('mode')=='extract_and_assess':
            self.entered.set()
            if not self.release.wait(10):raise RuntimeError('Test gate timed out')
            if self.fail:
                from jobradar.llm.client import LLMError
                raise LLMError('Тестовый отказ')
        return super().complete(messages,**kwargs)


class BackgroundTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.db=Database(self.root/'test.sqlite3');self.db.initialize()
        self.manager=ProfileManager.start_session(self.db);self.manager.create_profile('Аналитик',authorized=True)
        self.settings=load_settings(ROOT/'config/v0.2.json')
        self.client=GatedClient();self.source=FixtureSource([raw(str(i)) for i in range(8)])
        self.service=SearchService(self.db,self.settings,self.client,{'hh':self.source})
        self.services=[self.service]

    def tearDown(self):
        self.client.release.set()
        for service in self.services:
            with service.background.guard:threads=list(service.background.threads.values())
            for thread in threads:
                thread.join(12)
                self.assertFalse(thread.is_alive(),'Background worker leaked')
        self.temp.cleanup()

    def wait(self,predicate,timeout=5):
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            value=predicate()
            if value:return value
            threading.Event().wait(.02)
        self.fail('Condition timed out')

    def task(self,task_id):
        with self.db.connection() as db:return dict(db.execute('SELECT * FROM search_tasks WHERE id=?',(task_id,)).fetchone())

    def start(self,manager=None,service=None):
        manager=manager or self.manager
        return (service or self.service).background.start(manager,{},manager.get_state())

    def finished(self,task_id):return self.wait(lambda:self.task(task_id)['state'] not in ('pending','running'))

    def test_collector_finishes_while_analysis_is_waiting_and_all_raws_are_saved(self):
        started=self.start();self.assertTrue(self.client.entered.wait(5))
        self.wait(lambda:self.source.closed==1)
        self.wait(lambda:json.loads(self.task(started['task_id'])['search_queries'])['execution']['collector']['state']=='completed')
        row=self.task(started['task_id']);runtime=json.loads(row['search_queries'])['execution']
        self.assertEqual(row['state'],'running')
        self.assertEqual(runtime['collector']['hh_saved'],8)
        self.assertEqual(runtime['collector']['state'],'completed')
        self.assertEqual(runtime['analysis']['state'],'running')
        with self.db.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM vacancies').fetchone()[0],8)
            self.assertEqual(db.execute('SELECT count(*) FROM vacancy_cards').fetchone()[0],0)
        self.client.release.set();self.finished(started['task_id'])
        self.assertEqual(self.task(started['task_id'])['state'],'completed')

    def test_bounded_buffer_applies_backpressure_without_losing_received_raw(self):
        self.source.items=[raw(str(i)) for i in range(15)]
        with patch.object(Collector,'BUFFER_SIZE',2):
            started=self.start();self.assertTrue(self.client.entered.wait(5))
            self.wait(lambda:json.loads(self.task(started['task_id'])['search_queries'])['execution']['collector']['hh_saved']>=3)
            with self.db.connection() as db:saved=db.execute('SELECT count(*) FROM vacancies').fetchone()[0]
            self.assertLessEqual(saved,5)
            self.assertEqual(self.source.closed,0)
            self.client.release.set();self.finished(started['task_id'])
        with self.db.connection() as db:self.assertEqual(db.execute('SELECT count(*) FROM vacancies').fetchone()[0],15)

    def test_admission_is_global_across_sessions_and_contexts(self):
        first=self.manager.get_state()['active_context_id']
        second=self.manager.create_context('Второй',authorized=True)['context_id']
        other=ProfileManager.start_session(self.db);other.switch_context(second,authorized=True)
        self.manager.switch_context(first,authorized=True)
        started=self.start();self.assertTrue(self.client.entered.wait(5))
        with self.assertRaises(ProfileError) as error:self.start(other)
        self.assertEqual(error.exception.code,'SEARCH_ALREADY_RUNNING')
        with self.db.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM search_tasks WHERE state IN ('pending','running')").fetchone()[0],1)
        self.client.release.set();self.finished(started['task_id'])

    def test_sql_trigger_rejects_bypassed_concurrent_insert(self):
        started=self.start();self.assertTrue(self.client.entered.wait(5))
        import sqlite3
        context_id=self.manager.get_state()['active_context_id']
        with self.assertRaisesRegex(sqlite3.IntegrityError,'SEARCH_ALREADY_RUNNING'):
            with self.db.transaction() as db:
                db.execute('INSERT INTO search_tasks(context_id) VALUES (?)',(context_id,))
        self.client.release.set();self.finished(started['task_id'])

    def test_concurrent_process_reservations_create_only_one_task(self):
        context=multiprocessing.get_context('spawn')
        barrier=context.Barrier(2);output=context.Queue()
        processes=[context.Process(target=race_reserve,args=(str(self.db.path),self.manager.get_state(),barrier,output)) for _ in range(2)]
        for process in processes:process.start()
        try:
            result=[output.get(timeout=15) for _ in processes]
            self.assertEqual(sorted(item[0] for item in result),['SEARCH_ALREADY_RUNNING','ok'])
        finally:
            for process in processes:
                process.join(15)
                if process.is_alive():process.terminate();process.join()
                self.assertEqual(process.exitcode,0)
        with self.db.connection() as db:self.assertEqual(db.execute('SELECT count(*) FROM search_tasks').fetchone()[0],1)

    def test_second_process_startup_does_not_finish_live_task(self):
        started=self.start();self.assertTrue(self.client.entered.wait(5))
        script="""from pathlib import Path
import sys
from jobradar.config import load_settings
from jobradar.storage import Database
from jobradar.web.app import create_app
db=Database(sys.argv[1]);db.initialize()
create_app(db,load_settings(Path(sys.argv[2])),secret_key='second-instance')
with db.connection() as connection:print(connection.execute('SELECT state FROM search_tasks WHERE id=?',(int(sys.argv[3]),)).fetchone()[0])
"""
        result=subprocess.run([sys.executable,'-c',script,str(self.db.path),str(ROOT/'config/v0.2.json'),str(started['task_id'])],capture_output=True,text=True,timeout=15,check=True)
        self.assertEqual(result.stdout.strip(),'running')
        self.client.release.set();self.finished(started['task_id'])

    def test_expired_lease_is_recovered_and_old_executor_cannot_write_card(self):
        started=self.start();self.assertTrue(self.client.entered.wait(5));self.wait(lambda:self.source.closed==1)
        with self.db.transaction() as db:
            db.execute("UPDATE search_tasks SET search_queries=json_set(search_queries,'$.execution.lease_until',0) WHERE id=?",(started['task_id'],))
        tasks.recover_interrupted(self.db)
        row=self.task(started['task_id'])
        self.assertEqual(row['state'],'completed');self.assertEqual(row['is_partial'],1)
        self.client.release.set()
        self.wait(lambda:not self.service.background.threads)
        with self.db.connection() as db:self.assertEqual(db.execute('SELECT count(*) FROM vacancy_cards').fetchone()[0],0)
        self.assertIn('INTERRUPTED',self.task(started['task_id'])['stop_reason'])
        # A new command can use the retained raw data. The old task is not resumed.
        next_task=self.start();self.finished(next_task['task_id'])
        self.assertNotEqual(next_task['task_id'],started['task_id'])

    def test_heartbeat_renews_a_live_executor_lease(self):
        with patch.object(execution,'HEARTBEAT_SECONDS',.05):
            started=self.start();self.assertTrue(self.client.entered.wait(5))
            initial=json.loads(self.task(started['task_id'])['search_queries'])['execution']['lease_until']
            self.wait(lambda:json.loads(self.task(started['task_id'])['search_queries'])['execution']['lease_until']>initial)
            self.assertEqual(tasks.recover_interrupted(self.db),0)
            self.client.release.set();self.finished(started['task_id'])

    def test_mutations_are_rejected_without_changing_or_deferring_criteria(self):
        started=self.start();self.assertTrue(self.client.entered.wait(5))
        state=self.manager.get_state()
        for action in (lambda:self.manager.update_context({'locations':['Москва']},authorized=True),
                       lambda:self.manager.update_profile({'notes':'Новый опыт'},authorized=True),
                       lambda:self.manager.return_to_general(authorized=True),
                       lambda:self.manager.create_context('Новый',authorized=True)):
            with self.assertRaises(ProfileError) as error:action()
            self.assertEqual(error.exception.code,'SEARCH_ALREADY_RUNNING')
            self.assertEqual(self.manager.get_state(),state)
        self.client.release.set();self.finished(started['task_id'])
        self.assertEqual(self.manager.get_state(),state)

    def test_llm_failure_preserves_raw_data_and_finishes_as_partial(self):
        self.client.fail=True
        started=self.start();self.assertTrue(self.client.entered.wait(5));self.wait(lambda:self.source.closed==1)
        self.client.release.set();self.finished(started['task_id'])
        row=self.task(started['task_id'])
        self.assertEqual((row['state'],row['is_partial']),('completed',1))
        with self.db.connection() as db:self.assertEqual(db.execute('SELECT count(*) FROM vacancies').fetchone()[0],8)

    def test_active_result_reads_do_not_start_extra_analysis_or_budget(self):
        started=self.start();self.assertTrue(self.client.entered.wait(5))
        before=len(self.client.calls)
        result=collect(self.service.get_results(self.manager,{},self.manager.get_state()))
        self.assertEqual(result['status'],'running');self.assertEqual(len(self.client.calls),before)
        self.client.release.set();self.finished(started['task_id'])

    def test_http_ack_dialogue_progress_and_disconnect_are_independent(self):
        app=create_app(self.db,self.settings,secret_key='test',client_factory=lambda:self.client)
        http=app.test_client();token=http.get('/api/state').get_json()['csrf_token']
        orchestrator=next(iter(app.extensions['jobradar_orchestrators'].values()))
        orchestrator.agent.manager.switch_context(self.manager.get_state()['active_context_id'],authorized=True)
        registry=orchestrator.agent.dispatcher.registry
        for name in ('search_vacancies','get_search_results','get_vacancy_details'):registry.handlers.pop(name)
        self.service.register(registry)
        self.client.dialogue.responses += [intent([('search_vacancies',{})],evidence='Найди'),calls(('s1','search_vacancies',{})),answer('Готово')]
        response=http.post('/api/chat',json={'message':'Найди вакансии'},headers={'X-JobRadar-CSRF':token})
        self.assertEqual(response.status_code,200);self.assertIn('запущен в фоне',response.get_json()['answer'])
        self.assertTrue(self.client.entered.wait(5))
        # A new turn completes while the search LLM is still held by the test gate.
        self.client.dialogue.responses += [intent(),answer('Можно обсуждать условия.')]
        reply=http.post('/api/chat',json={'message':'Давай обсудим условия'},headers={'X-JobRadar-CSRF':token})
        self.assertEqual(reply.status_code,200);self.assertIn('обсуждать',reply.get_json()['answer'])
        progress=http.get('/api/search-progress').get_json()['task']
        self.assertEqual(progress['status'],'running');self.assertIn('collector',progress['execution'])
        self.assertNotIn('owner',progress['execution'])
        self.assertFalse(self.client.release.is_set())
        history=http.get('/api/history').get_json()['messages']
        contents=[item['content'] for item in history]
        self.assertLess(contents.index('Найди вакансии'),contents.index('Давай обсудим условия'))
        self.client.release.set();self.finished(progress['task_id'])
        final=http.get('/api/search-progress').get_json()['task']
        self.assertEqual(final['result_count'],8)

    def test_http_stream_close_does_not_cancel_background_task(self):
        app=create_app(self.db,self.settings,secret_key='test',client_factory=lambda:self.client)
        http=app.test_client();token=http.get('/api/state').get_json()['csrf_token']
        orchestrator=next(iter(app.extensions['jobradar_orchestrators'].values()))
        orchestrator.agent.manager.switch_context(self.manager.get_state()['active_context_id'],authorized=True)
        registry=orchestrator.agent.dispatcher.registry
        for name in ('search_vacancies','get_search_results','get_vacancy_details'):registry.handlers.pop(name)
        self.service.register(registry)
        self.client.dialogue.responses += [intent([('search_vacancies',{})],evidence='Найди'),calls(('s1','search_vacancies',{})),answer('Готово')]
        response=http.post('/api/chat',json={'message':'Найди'},headers={'X-JobRadar-CSRF':token,'Accept':'application/x-ndjson'},buffered=False)
        iterator=iter(response.response)
        while True:
            event=json.loads(next(iterator))
            if event['event']=='answer':break
        response.close()
        self.assertTrue(self.client.entered.wait(5))
        task=http.get('/api/search-progress').get_json()['task']
        self.assertEqual(task['status'],'running')
        self.client.release.set();self.finished(task['task_id'])
        self.assertEqual(self.task(task['task_id'])['state'],'completed')

    def test_inflight_analysis_cannot_save_a_card_for_replaced_source(self):
        with self.db.transaction() as db:vacancies.upsert_raw(db,raw('same','Старые обязанности SQL.'))
        updated=threading.Event()
        class UpdatingSource(FixtureSource):
            def search(inner,*args,**kwargs):
                self.client.entered.wait(5)
                yield from super().search(*args,**kwargs)
                updated.set()
        self.source=UpdatingSource([raw('same','Новые обязанности PostgreSQL.')])
        self.service.sources={'hh':self.source}
        started=self.start();self.assertTrue(self.client.entered.wait(5));self.assertTrue(updated.wait(5))
        self.client.release.set();self.finished(started['task_id'])
        with self.db.connection() as db:
            source=vacancies.get_raw(db,1);card=vacancies.get_card(db,1)
            self.assertEqual(source['content_hash'],card['source_hash'])
        from jobradar.search.trace import TaskTrace
        trace=TaskTrace.load(self.db,started['task_id'])
        self.assertTrue(any(item['code']=='SOURCE_CHANGED' for item in trace['issues']))
        self.assertEqual(self.client.count('extract_and_assess'),2)

    def test_dialogue_lock_also_serializes_another_process(self):
        from jobradar.orchestration.lock import TurnLock
        lock=TurnLock(self.root/'dialogue.lock')
        script="""import sys
from jobradar.orchestration.lock import TurnLock
lock=TurnLock(sys.argv[1]);acquired=lock.acquire(blocking=False);print(acquired)
if acquired:lock.release()
"""
        with lock:
            result=subprocess.run([sys.executable,'-c',script,str(lock.path)],capture_output=True,text=True,timeout=10,check=True)
            self.assertEqual(result.stdout.strip(),'False')
        result=subprocess.run([sys.executable,'-c',script,str(lock.path)],capture_output=True,text=True,timeout=10,check=True)
        self.assertEqual(result.stdout.strip(),'True')

    def test_dialogue_turns_do_not_interleave_history_between_instances(self):
        from jobradar.orchestration.service import Orchestrator
        from test_dialogue import FakeClient
        first,second=FakeClient(),FakeClient()
        first.responses += [intent(),answer('Первый ответ')]
        second.responses += [intent(),answer('Второй ответ')]
        entered,release=threading.Event(),threading.Event()
        original=first.complete
        def complete(messages,**kwargs):
            try:payload=json.loads(messages[1]['content'])
            except (ValueError,IndexError):payload={}
            if payload.get('user_message')=='Первый запрос':
                entered.set();release.wait(5)
            return original(messages,**kwargs)
        first.complete=complete
        one=Orchestrator(self.db,self.settings,session_id=self.manager.session_id,client=first)
        two=Orchestrator(self.db,self.settings,session_id=self.manager.session_id,client=second)
        threads=[threading.Thread(target=one.chat,args=('Первый запрос',)),threading.Thread(target=two.chat,args=('Второй запрос',))]
        try:
            threads[0].start();self.assertTrue(entered.wait(5));threads[1].start()
            with self.db.connection() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM messages WHERE role='user'").fetchone()[0],1)
        finally:
            release.set()
            for thread in threads:
                if thread.ident:thread.join(8)
        history=[item['content'] for item in one.agent.history.dialogue_messages()]
        self.assertEqual(history,['Первый запрос','Первый ответ','Второй запрос','Второй ответ'])


    def test_active_search_does_not_store_a_mutation_for_later_confirmation(self):
        from jobradar.tools.dispatcher import ToolDispatcher
        from jobradar.dialogue.agent import DialogueAgent
        from test_dialogue import FakeClient
        state=self.manager.get_state()
        started=self.start();self.assertTrue(self.client.entered.wait(5))
        result=ToolDispatcher(self.manager).execute('update_context',{'changes':{'locations':['Москва']}},expected_state=state)
        self.assertEqual(result['error']['code'],'SEARCH_ALREADY_RUNNING')
        result=ToolDispatcher(self.manager).execute('search_vacancies',{},expected_state=state)
        self.assertEqual(result['error']['code'],'SEARCH_ALREADY_RUNNING')
        fake=FakeClient(intent(),answer('Предлагаю изменить город.'))
        fake.proposal={'name':'update_context','arguments':{'changes':{'locations':['Москва']}},'evidence':'изменить город'}
        agent=DialogueAgent(self.manager,fake,self.settings)
        agent.chat('Обсудим город')
        self.assertIsNone(agent.pending)
        self.client.release.set();self.finished(started['task_id'])
        fake.responses += [intent(accept=True),answer('Уточните действие.')]
        agent.chat('да')
        self.assertEqual(self.manager.get_state(),state)



if __name__=='__main__':unittest.main()
