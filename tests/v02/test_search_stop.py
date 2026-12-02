"""Soft cancellation and linearizable admission, entirely local test boundaries."""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import URLError

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'tests/v01'))
from test_search import FixtureSource, raw
from test_background_search import GatedClient
from test_dialogue import FakeClient, answer, intent, calls
from jobradar.analysis.modules import StructuredLLM
from jobradar.config import load_settings
from jobradar.events import collect
from jobradar.llm.client import DeepSeekClient
from jobradar.profiles import ProfileManager, ProfileError
from jobradar.search import control
from jobradar.search.budget import TaskBudget, SearchStop
from jobradar.search.executor import TaskLease
from jobradar.search.service import SearchService
from jobradar.search.trace import TaskTrace
from jobradar.sources.base import SourceError
from jobradar.storage import Database, execution, search as tasks, vacancies
from jobradar.tools.dispatcher import ToolDispatcher, canonical
from jobradar.web.app import create_app


class StopTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.db=Database(self.root/'test.sqlite3');self.db.initialize()
        self.manager=ProfileManager.start_session(self.db);self.manager.create_profile('Аналитик',authorized=True)
        self.settings=load_settings(ROOT/'config/v0.2.json')
        self.client=GatedClient();self.source=FixtureSource([raw(str(i)) for i in range(8)])
        self.service=SearchService(self.db,self.settings,self.client,{'hh':self.source})
        self.gates=[]

    def tearDown(self):
        self.client.release.set()
        for gate in self.gates:gate.set()
        with self.service.background.guard:threads=list(self.service.background.threads.values())
        for thread in threads:
            thread.join(12);self.assertFalse(thread.is_alive(),'Executor did not finish')
        self.temp.cleanup()

    def wait(self,condition,timeout=5):
        until=time.monotonic()+timeout
        while time.monotonic()<until:
            value=condition()
            if value:return value
            threading.Event().wait(.02)
        self.fail('Condition timed out')

    def start(self):return self.service.background.start(self.manager,{},self.manager.get_state())['task_id']
    def task(self,task_id):
        with self.db.connection() as db:return dict(db.execute('SELECT * FROM search_tasks WHERE id=?',(task_id,)).fetchone())
    def runtime(self,task_id):return json.loads(self.task(task_id)['search_queries'])['execution']
    def finished(self,task_id):self.wait(lambda:self.task(task_id)['state'] not in ('running','pending'))
    def web(self):
        app=create_app(self.db,self.settings,secret_key='test',client_factory=lambda:self.client)
        http=app.test_client();token=http.get('/api/state').get_json()['csrf_token']
        service=next(iter(app.extensions['jobradar_orchestrators'].values()))
        service.agent.manager.switch_context(self.manager.get_state()['active_context_id'],authorized=True)
        return http,token,service

    def test_stop_during_slow_llm_preserves_inflight_card_and_all_received_raw(self):
        task=self.start();self.assertTrue(self.client.entered.wait(5))
        self.wait(lambda:self.runtime(task)['collector']['state']=='completed')
        admitted=self.runtime(task)['admissions']['llm']
        result=control.stop(self.manager)
        self.assertEqual(result['outcome'],'requested');self.assertEqual(self.task(task)['state'],'running')
        self.client.release.set();self.finished(task)
        self.assertEqual(self.task(task)['state'],'cancelled');self.assertEqual(self.task(task)['is_partial'],0)
        self.assertEqual(self.runtime(task)['admissions']['llm'],admitted)
        self.assertEqual(self.client.count('extract_and_assess'),1)
        with self.db.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM vacancies').fetchone()[0],8)
            self.assertEqual(db.execute('SELECT count(*) FROM vacancy_cards').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT count(*) FROM context_vacancies').fetchone()[0],1)
        before=len(self.client.calls)
        report=collect(self.service.get_results(self.manager,{},self.manager.get_state()))
        collect(self.service.get_details(self.manager,{'vacancy_id':1},self.manager.get_state()))
        self.assertEqual(len(self.client.calls),before);self.assertEqual(report['result_count'],1)
        self.assertIn('USER_CANCELLED',report['stop_reason'])
        self.assertIn('Остановлен пользователем',SearchService.render_report(report))

    def test_collector_error_is_available_before_and_after_user_stop(self):
        self.source.items = [raw("first"), SourceError("AREA_UNSUPPORTED", "Не удалось выбрать регион.",
                                                       stage="area_selection")]
        task = self.start()
        self.assertTrue(self.client.entered.wait(5))
        error = self.wait(lambda: self.runtime(task).get("collector", {}).get("error"))
        self.assertEqual(error["code"], "AREA_UNSUPPORTED")
        self.assertEqual(error["stage"], "area_selection")
        self.assertEqual(error["query_number"], 1)
        control.stop(self.manager)
        self.client.release.set()
        self.finished(task)
        self.assertEqual(self.task(task)["state"], "cancelled")
        self.assertIn("USER_CANCELLED", self.task(task)["stop_reason"])
        self.assertEqual(self.runtime(task)["collector"]["error"], error)
        trace = TaskTrace.load(self.db, task)
        self.assertTrue(any(event["code"] == error["code"] and event["stage"] == error["stage"]
                            for event in trace["issues"]))

    def test_stop_during_collector_saves_last_started_read_without_next_read(self):
        entered,release=threading.Event(),threading.Event();self.gates.append(release)
        class Source:
            reads=0
            def search(inner,*args,**kwargs):
                inner.reads+=1;yield raw('first')
                inner.reads+=1;entered.set();release.wait(8);yield raw('second')
                inner.reads+=1;yield raw('third')
        source=Source();self.service.sources={'hh':source};self.client.release.set()
        task=self.start();self.assertTrue(entered.wait(5))
        self.wait(lambda:self.runtime(task).get('analysis',{}).get('evaluated_count',0)==1)
        control.stop(self.manager);release.set();self.finished(task)
        self.assertEqual(self.task(task)['state'],'cancelled');self.assertEqual(source.reads,2)
        with self.db.connection() as db:self.assertEqual(db.execute('SELECT count(*) FROM vacancies').fetchone()[0],2)

    def test_pending_stop_prevents_planner_and_collector(self):
        reservation=self.service.reserve(self.manager,{},self.manager.get_state())
        control.stop(self.manager)
        report=collect(self.service.search(self.manager,{},self.manager.get_state(),reservation=reservation))
        self.assertEqual(report['status'],'cancelled')
        self.assertEqual(self.client.calls,[]);self.assertEqual(self.source.requests,[])

    def test_repeat_stop_is_idempotent_before_and_after_completion(self):
        task=self.start();self.assertTrue(self.client.entered.wait(5))
        control.stop(self.manager);stamp=self.runtime(task)['stop_requested_at']
        second=control.stop(self.manager)
        self.assertEqual(second['outcome'],'already_requested');self.assertEqual(self.runtime(task)['stop_requested_at'],stamp)
        self.client.release.set();self.finished(task)
        before=self.task(task)
        self.assertEqual(control.stop(self.manager)['outcome'],'no_active')
        self.assertEqual(self.task(task),before)

    def test_stop_after_natural_completion_never_changes_completed_to_cancelled(self):
        self.client.release.set();task=self.start();self.finished(task)
        before=self.task(task)
        result=control.stop(self.manager)
        self.assertEqual(result['status'],'completed');self.assertEqual(self.task(task),before)

    def test_stop_and_natural_finish_are_serialized(self):
        state=self.manager.get_state()
        for _ in range(12):
            with self.db.transaction() as db:task,owner=execution.reserve(db,state,'race',1)
            barrier=threading.Barrier(2);outcomes=[];errors=[]
            def cancel():
                try:
                    barrier.wait(5);outcomes.append(control.stop(self.manager))
                except Exception as exc:errors.append(exc)
            def finish():
                try:
                    barrier.wait(5)
                    with self.db.transaction() as db:execution.finish_owned(db,task,owner)
                except Exception as exc:errors.append(exc)
            threads=[threading.Thread(target=cancel),threading.Thread(target=finish)]
            for thread in threads:thread.start()
            for thread in threads:thread.join(8)
            self.assertEqual(errors,[])
            self.assertEqual(self.task(task)['state'],'cancelled' if outcomes[0]['outcome']=='requested' else 'completed')

    def test_expired_lease_wins_over_user_cancel_and_cannot_be_renewed(self):
        reservation=self.service.reserve(self.manager,{},self.manager.get_state());task,owner=reservation
        with self.db.transaction() as db:db.execute("UPDATE search_tasks SET search_queries=json_set(search_queries,'$.execution.lease_until',0) WHERE id=?",(task,))
        result=control.stop(self.manager)
        self.assertEqual(result['outcome'],'no_active');self.assertEqual(self.task(task)['state'],'failed')
        self.assertIn('INTERRUPTED',self.task(task)['stop_reason'])
        with self.assertRaises(ProfileError):
            with self.db.transaction() as db:execution.update(db,task,owner,lease_until=time.time()+60)

    def test_heartbeat_continues_while_stop_waits_for_inflight_call(self):
        with patch.object(execution,'HEARTBEAT_SECONDS',.05):
            task=self.start();self.assertTrue(self.client.entered.wait(5));control.stop(self.manager)
            stamp=self.runtime(task)['lease_until']
            self.wait(lambda:self.runtime(task)['lease_until']>stamp)
            self.assertTrue(self.runtime(task)['stop_requested']);self.assertEqual(tasks.recover_interrupted(self.db),0)
            self.client.release.set();self.finished(task)
        self.assertEqual(self.task(task)['state'],'cancelled')

    def test_context_mutations_are_blocked_until_cancelled_and_new_search_can_start(self):
        state=self.manager.get_state();task=self.start();self.assertTrue(self.client.entered.wait(5))
        control.stop(self.manager)
        with self.assertRaises(ProfileError):self.manager.update_context({'locations':['Москва']},authorized=True)
        self.assertEqual(self.manager.get_state(),state)
        self.client.release.set();self.finished(task)
        self.manager.update_context({'locations':['Москва']},authorized=True)
        following=self.start();self.finished(following)
        self.assertNotEqual(following,task)

    def test_stop_offer_yes_cancels_only_task_without_applying_requested_change(self):
        state=self.manager.get_state();task=self.start();self.assertTrue(self.client.entered.wait(5))
        dispatcher=ToolDispatcher(self.manager)
        result=dispatcher.execute('update_context',{'changes':{'locations':['Москва']}},expected_state=state)
        self.assertIn('Остановить поиск?',result['error']['message'])
        result=control.intercept(self.manager,'да')
        self.assertEqual(result['task_control']['outcome'],'requested')
        self.client.release.set();self.finished(task)
        self.assertEqual(self.manager.get_state(),state)
        self.client.release.clear();self.client.entered.clear()
        following=self.start();self.assertTrue(self.client.entered.wait(5))
        self.assertIsNone(control.intercept(self.manager,'да'))
        self.assertFalse(self.runtime(following).get('stop_requested'))
        self.client.release.set();self.finished(following)

    def test_control_from_general_session_and_other_user_isolation(self):
        other=ProfileManager.start_session(self.db)
        with self.db.transaction() as db:db.execute("INSERT INTO users(id,name) VALUES (2,'Тест')")
        stranger=ProfileManager.start_session(self.db,2)
        task=self.start();self.assertTrue(self.client.entered.wait(5))
        self.assertEqual(control.stop(stranger)['outcome'],'no_active');self.assertFalse(self.runtime(task).get('stop_requested'))
        self.assertEqual(control.stop(other)['task_id'],task)
        self.client.release.set();self.finished(task)

    def test_http_stop_bypasses_a_busy_dialogue_lock_and_checks_csrf(self):
        http,token,orchestrator=self.web()
        task=self.start();self.assertTrue(self.client.entered.wait(5))
        held,release=threading.Event(),threading.Event();self.gates.append(release)
        def hold():
            with orchestrator.lock:held.set();release.wait(8)
        thread=threading.Thread(target=hold);thread.start();self.assertTrue(held.wait(5))
        try:
            self.assertEqual(http.post('/api/search-stop',json={}).status_code,403)
            self.assertEqual(http.post('/api/search-stop',json={'task_id':99},headers={'X-JobRadar-CSRF':token}).status_code,403)
            result=http.post('/api/chat',json={'message':'Останови поиск'},headers={'X-JobRadar-CSRF':token}).get_json()
            self.assertTrue(result['control']);self.assertEqual(result['task_control']['outcome'],'requested')
            progress=http.get('/api/search-progress').get_json()['task']
            self.assertTrue(progress['execution']['stop_requested']);self.assertEqual(progress['status'],'running')
            result=http.post('/api/search-stop',json={},headers={'X-JobRadar-CSRF':token}).get_json()
            self.assertEqual(result['outcome'],'already_requested')
        finally:release.set();thread.join(10)
        self.client.release.set();self.finished(task)

    def test_semantic_stop_intent_has_evidence_and_needs_no_confirmation(self):
        from jobradar.dialogue.agent import DialogueAgent
        task=self.start();self.assertTrue(self.client.entered.wait(5))
        value=json.loads(intent()['content']);value.update(stop_search=True,stop_evidence='хватит искать')
        fake=FakeClient(answer(json.dumps(value)))
        agent=DialogueAgent(self.manager,fake,self.settings)
        result=agent.chat('На сегодня хватит искать вакансии')
        self.assertIn('Остановка поиска',result['answer']);self.assertEqual(len(fake.requests),1)
        self.assertIsNone(agent.pending)
        self.client.release.set();self.finished(task)

    def test_negative_or_quoted_stop_is_not_a_control_command(self):
        for text in ('не останавливай поиск','как остановить поиск?','«Останови поиск»','останови поиск если ничего не найдёшь','да, но измени регион'):
            self.assertFalse(control.direct_stop(text),text)
        for text in ('Останови поиск','Прекрати поиск!','Пожалуйста, остановите текущий поиск','Отмени поиск, пожалуйста'):
            self.assertTrue(control.direct_stop(text),text)

    def test_transport_retry_is_not_started_after_stop(self):
        reservation=self.service.reserve(self.manager,{},self.manager.get_state());task,owner=reservation
        with TaskLease(self.db,task,owner) as lease:
            budget=TaskBudget(self.settings);budget.guard=lease.check;budget.admit=lambda:lease.admit('llm')
            requests=[]
            def opener(*args,**kwargs):
                requests.append(1);control.stop(self.manager);raise URLError('test')
            client=DeepSeekClient(self.settings,api_key='test',opener=opener,sleeper=lambda _:None)
            llm=StructuredLLM(client,self.settings,budget)
            with self.assertRaises(SearchStop) as error:llm.call('vacancy_analyzer',{}, {'type':'object'})
            self.assertEqual(error.exception.code,'USER_CANCELLED');self.assertEqual(len(requests),1)
        self.assertEqual(self.task(task)['state'],'cancelled')

    def test_json_repair_is_not_started_after_stop(self):
        reservation=self.service.reserve(self.manager,{},self.manager.get_state());task,owner=reservation
        with TaskLease(self.db,task,owner) as lease:
            budget=TaskBudget(self.settings);budget.guard=lease.check;budget.admit=lambda:lease.admit('llm')
            requests=[]
            class Client:
                def complete(inner,*args,**kwargs):
                    requests.append(1);control.stop(self.manager);return {'content':'bad JSON'}
            with self.assertRaises(SearchStop):StructuredLLM(Client(),self.settings,budget).call('vacancy_analyzer',{}, {'type':'object'})
            self.assertEqual(len(requests),1)

    def test_hh_retry_checks_stop_before_another_navigation(self):
        from jobradar.sources.hh import HHAdapter, BrowserTimeout
        reservation=self.service.reserve(self.manager,{},self.manager.get_state());task,owner=reservation
        with TaskLease(self.db,task,owner) as lease:
            adapter=HHAdapter(self.settings);adapter._operations.before=lambda:lease.admit('hh')
            def goto(*args,**kwargs):
                control.stop(self.manager);raise BrowserTimeout('test')
            page=Mock();page.goto.side_effect=goto
            with self.assertRaises(SearchStop):adapter._goto(page,'https://hh.ru/test',time.monotonic()+10)
            self.assertEqual(page.goto.call_count,1)

    def test_tag_resolution_does_not_start_paid_call_after_inflight_extraction(self):
        with self.db.transaction() as db:db.execute("INSERT INTO tags(category,canonical_name) VALUES ('skill','SQL')")
        task=self.start();self.assertTrue(self.client.entered.wait(5));control.stop(self.manager)
        self.client.release.set();self.finished(task)
        self.assertEqual(self.runtime(task)['admissions']['llm'],2)
        with self.db.connection() as db:self.assertEqual(db.execute('SELECT count(*) FROM vacancy_cards').fetchone()[0],1)

    def test_late_mutation_from_a_turn_started_during_search_is_rejected(self):
        state=self.manager.get_state();task=self.start();self.assertTrue(self.client.entered.wait(5))
        control.stop(self.manager);self.client.release.set();self.finished(task)
        arguments={'changes':{'locations':['Москва']}}
        result=collect(ToolDispatcher(self.manager).events('update_context',arguments,expected_state=state,
            grant=canonical('update_context',arguments),blocked_task_id=task))
        self.assertEqual(result['error']['code'],'SEARCH_WAS_ACTIVE')
        self.assertEqual(self.manager.get_state(),state)

    def test_generator_cleanup_after_stop_uses_cancelled_not_interrupted(self):
        iterator=self.service.search(self.manager,{},self.manager.get_state())
        task=next(iterator)['data']['task_id'];control.stop(self.manager);iterator.close()
        self.assertEqual(self.task(task)['state'],'cancelled')

    def test_stop_with_full_buffer_does_not_deadlock_or_start_another_analysis(self):
        from jobradar.search.collector import Collector
        self.source.items=[raw(str(i)) for i in range(20)]
        with patch.object(Collector,'BUFFER_SIZE',2):
            task=self.start();self.assertTrue(self.client.entered.wait(5))
            self.wait(lambda:self.runtime(task)['collector'].get('hh_saved',0)>=3)
            control.stop(self.manager);self.client.release.set();self.finished(task)
        self.assertEqual(self.task(task)['state'],'cancelled')
        self.assertEqual(self.client.count('extract_and_assess'),1)

    def test_admission_race_cannot_increase_counter_after_accepted_stop(self):
        state=self.manager.get_state()
        for _ in range(12):
            with self.db.transaction() as db:task,owner=execution.reserve(db,state,'race',1)
            barrier=threading.Barrier(2);snapshot=[];errors=[]
            def admit():
                try:
                    barrier.wait(5)
                    with self.db.transaction() as db:execution.admit(db,task,owner,'llm')
                except SearchStop as exc:
                    if exc.code!='USER_CANCELLED':errors.append(exc)
                except Exception as exc:errors.append(exc)
            def cancel():
                try:
                    barrier.wait(5)
                    with self.db.transaction() as db:
                        execution.request_stop(db,self.manager.user_id)
                        snapshot.append(execution.check(db,task,owner).get('admissions',{}).get('llm',0))
                except Exception as exc:errors.append(exc)
            threads=[threading.Thread(target=admit),threading.Thread(target=cancel)]
            for thread in threads:thread.start()
            for thread in threads:thread.join(8)
            self.assertEqual(errors,[])
            self.assertEqual(self.runtime(task).get('admissions',{}).get('llm',0),snapshot[0])
            with self.db.transaction() as db:execution.finish_owned(db,task,owner)

    def test_another_process_can_request_stop_while_lease_stays_with_executor(self):
        import subprocess
        task=self.start();self.assertTrue(self.client.entered.wait(5))
        owner=self.runtime(task)['owner']
        script="""import sys
from jobradar.storage import Database
from jobradar.profiles import ProfileManager
from jobradar.search.control import stop
manager=ProfileManager.start_session(Database(sys.argv[1]))
print(stop(manager)['outcome'])
"""
        result=subprocess.run([sys.executable,'-c',script,str(self.db.path)],capture_output=True,text=True,timeout=10,check=True)
        self.assertEqual(result.stdout.strip(),'requested');self.assertEqual(self.runtime(task)['owner'],owner)
        self.client.release.set();self.finished(task)
        self.assertEqual(self.task(task)['state'],'cancelled')

    def test_late_dialogue_model_does_not_apply_change_after_cancel(self):
        from jobradar.orchestration.service import Orchestrator
        state=self.manager.get_state();task=self.start();self.assertTrue(self.client.entered.wait(5))
        arguments={'changes':{'locations':['Москва']}}
        fake=FakeClient(intent([('update_context',arguments)],evidence='Измени регион'),calls(('c1','update_context',arguments)),answer('Готово'))
        entered,release=threading.Event(),threading.Event();self.gates.append(release)
        original=fake.complete
        def complete(messages,**kwargs):
            try:payload=json.loads(messages[1]['content'])
            except (ValueError,IndexError):payload={}
            if payload.get('user_message')=='Измени регион':entered.set();release.wait(8)
            return original(messages,**kwargs)
        fake.complete=complete
        orchestrator=Orchestrator(self.db,self.settings,session_id=self.manager.session_id,client=fake)
        answers=[];errors=[]
        def turn():
            try:answers.append(orchestrator.chat('Измени регион'))
            except Exception as exc:errors.append(exc)
        thread=threading.Thread(target=turn);thread.start();self.assertTrue(entered.wait(5))
        try:
            control.stop(self.manager);self.client.release.set();self.finished(task)
        finally:release.set();thread.join(10)
        self.assertEqual(errors,[]);self.assertEqual(self.manager.get_state(),state)
        self.assertIn('повторите',answers[0]['answer'])


    def test_repeated_stop_target_cannot_cancel_a_new_task(self):
        task=self.start();self.assertTrue(self.client.entered.wait(5))
        control.stop(self.manager,task);self.client.release.set();self.finished(task)
        self.client.release.clear();self.client.entered.clear()
        following=self.start();self.assertTrue(self.client.entered.wait(5))
        result=control.stop(self.manager,task)
        self.assertEqual(result['outcome'],'no_active')
        self.assertFalse(self.runtime(following).get('stop_requested'))
        control.stop(self.manager,following);self.client.release.set();self.finished(following)



if __name__=='__main__':unittest.main()
