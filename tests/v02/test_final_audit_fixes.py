"""AUD-09 / R-01 / R-02: isolated SQLite and deterministic source/model boundaries."""
import copy
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'tests/v01'))
from test_search import FixtureLLM, FixtureSource, raw
from test_dialogue import FakeClient, intent, calls, answer
from jobradar.config import load_settings
from jobradar.dialogue.agent import DialogueAgent
from jobradar.dialogue.history import select_turns, token_upper_estimate
from jobradar.events import collect
from jobradar.profiles import ProfileManager
from jobradar.search.availability import AvailabilityChecks
from jobradar.search.service import SearchService
from jobradar.sources.base import SourceError
from jobradar.storage import Database, vacancies, search as tasks
from jobradar.storage.chat import ChatHistory


class StatusSource(FixtureSource):
    def __init__(self,status='available'):
        super().__init__([]);self.status=status;self.checks=[]
    def check_status(self,identifier):
        self.checks.append(identifier)
        if isinstance(self.status,Exception):raise self.status
        return self.status


class FinalAuditTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.db=Database(Path(self.temp.name)/'test.sqlite3');self.db.initialize()
        self.manager=ProfileManager.start_session(self.db);self.manager.create_profile('Системный аналитик',authorized=True)
        self.manager.update_context({'locations':['Россия']},authorized=True)
        self.settings=load_settings(ROOT/'config/v0.2.json');self.client=FixtureLLM();self.source=StatusSource()
        self.service=SearchService(self.db,self.settings,self.client,{'hh':self.source})

    def tearDown(self):self.temp.cleanup()
    def state(self):return self.manager.get_state()
    def search(self,request='Снова найди вакансии системного аналитика'):
        return collect(self.service.search(self.manager,{'request':request},self.state()))
    def seed(self,count=1):
        state=self.state()
        old=(datetime.now(timezone.utc)-timedelta(days=2)).isoformat()
        with self.db.transaction() as db:
            task=tasks.create_task(db,state,'saved',count)
            ids=[]
            for i in range(count):
                vid=vacancies.upsert_raw(db,replace(raw(str(i)),title='Системный аналитик'))
                source=vacancies.get_raw(db,vid)
                vacancies.save_card_bundle(db,source,{'work_format':'remote','structured_data':{'version':1}},[],
                    {'decision':'Подходит','reasoning':'Соответствует','relevance_score':count-i},state,1)
                db.execute('UPDATE vacancies SET last_checked_at=?,fetched_at=? WHERE id=?',(old,old,vid))
                tasks.attach(db,task,vid,'database');ids.append(vid)
            tasks.finish(db,task)
        return task,ids

    def test_closed_saved_vacancy_is_excluded_before_paid_analysis_and_not_deleted(self):
        _,ids=self.seed();self.source.status='closed'
        report=self.search()
        self.assertEqual(self.source.checks,['0']);self.assertEqual(report['result_count'],0)
        self.assertEqual(self.client.count('extract_and_assess'),0);self.assertEqual(self.client.count('assessment_only'),0)
        with self.db.connection() as db:
            self.assertEqual(vacancies.get_raw(db,ids[0])['status'],'closed')
            self.assertIsNotNone(vacancies.get_card(db,ids[0]));self.assertIsNotNone(vacancies.get_assessment(db,self.state()['active_context_id'],ids[0]))
        self.assertTrue(any(i['code']=='VACANCY_CLOSED' for i in report['diagnostics']['issues']))

    def test_successful_selective_check_reuses_card_and_assessment(self):
        _,ids=self.seed()
        with self.db.connection() as db:card=vacancies.get_card(db,ids[0]);assessment=vacancies.get_assessment(db,self.state()['active_context_id'],ids[0])
        report=self.search()
        self.assertEqual(report['result_count'],1);self.assertFalse(report['vacancies'][0]['availability_warning'])
        self.assertEqual(self.client.count('extract_and_assess'),0);self.assertEqual(self.client.count('assessment_only'),0)
        with self.db.connection() as db:
            self.assertEqual(vacancies.get_card(db,ids[0]),card)
            self.assertEqual(vacancies.get_assessment(db,self.state()['active_context_id'],ids[0]),assessment)

    def test_unavailable_site_marks_unknown_and_warns_in_report(self):
        self.seed();self.source.status=SourceError('CAPTCHA','Проверка')
        report=self.search()
        self.assertEqual(report['result_count'],1)
        self.assertEqual(report['vacancies'][0]['status'],'unknown')
        self.assertIn('не подтверждена',report['summary'])
        self.assertTrue(report['vacancies'][0]['availability_warning'])

    def test_selection_limit_does_not_scan_entire_saved_database(self):
        self.seed(8);report=self.search()
        self.assertEqual(len(self.source.checks),3);self.assertEqual(report['result_count'],8)
        self.assertEqual(sum(bool(v['availability_warning']) for v in report['vacancies']),5)

    def test_recent_checks_are_reused_without_site_access(self):
        self.seed();first=self.search();second=self.search()
        self.assertEqual(len(self.source.checks),1);self.assertEqual(first['result_count'],second['result_count'])

    def test_unknown_check_is_not_retried_on_every_view_poll(self):
        task,ids=self.seed();self.source.status=SourceError('SOURCE_BUSY','Занято')
        AvailabilityChecks(self.db,self.settings,{'hh':self.source}).verify(ids)
        result=collect(self.service.get_results(self.manager,{'task_id':task},self.state()))
        self.assertEqual(len(self.source.checks),1);self.assertTrue(result['vacancies'][0]['availability_warning'])

    def test_result_read_checks_only_displayed_items(self):
        task,ids=self.seed(6)
        report=collect(self.service.get_results(self.manager,{'task_id':task,'limit':1},self.state()))
        self.assertEqual(self.source.checks,['0']);self.assertFalse(report['vacancies'][0]['availability_warning'])

    def test_detail_check_can_discover_closed_vacancy_without_losing_card(self):
        _,ids=self.seed();self.source.status='closed'
        result=collect(self.service.get_details(self.manager,{'vacancy_id':ids[0]},self.state()))
        self.assertEqual(result['availability'],'closed');self.assertIsNotNone(result['card'])
        self.assertIn('закрыто',result['availability_warning'])

    def test_view_of_active_or_cancelled_task_does_not_start_browser_checks(self):
        task,ids=self.seed()
        with self.db.transaction() as db:db.execute("UPDATE search_tasks SET state='cancelled',stop_reason='USER_CANCELLED' WHERE id=?",(task,))
        result=collect(self.service.get_results(self.manager,{'task_id':task},self.state()))
        self.assertEqual(self.source.checks,[]);self.assertTrue(result['vacancies'][0]['availability_warning'])

    def test_concurrent_collector_observation_is_not_overwritten_by_check(self):
        _,ids=self.seed()
        def check(identifier):
            with self.db.transaction() as db:vacancies.upsert_raw(db,replace(raw(identifier),title='Системный аналитик',description='Новая версия объявления'))
            return 'closed'
        self.source.check_status=check
        AvailabilityChecks(self.db,self.settings,{'hh':self.source}).verify(ids)
        with self.db.connection() as db:self.assertEqual(vacancies.get_raw(db,ids[0])['status'],'available')

    def test_unexpected_status_check_failure_warns_instead_of_losing_results(self):
        self.seed();self.source.status=RuntimeError('test')
        report=self.search();self.assertEqual(report['result_count'],1)
        self.assertTrue(report['vacancies'][0]['availability_warning'])

    def planner_change(self,change):
        original=self.client.complete
        def complete(messages,**kwargs):
            response=original(messages,**kwargs)
            if 'планирования' in messages[0]['content']:
                value=json.loads(response['content']);value['geography_change']=change
                for query in value['search_queries']['queries']:query['areas']=change['locations']
                response['content']=json.dumps(value)
            return response
        self.client.complete=complete

    def assert_saved_geography(self,request,locations,evidence):
        before=self.state();self.planner_change({'locations':locations,'evidence':evidence})
        report=self.search(request)
        self.assertEqual(self.source.requests[0]['areas'],['Россия'])
        self.assertEqual(self.state(),before)
        self.assertTrue(any(i['code']=='LOCATION_CHANGE_IGNORED' for i in report['diagnostics']['issues']))

    def test_profession_citation_is_not_geographic_change(self):
        self.assert_saved_geography('Снова найди вакансии системного аналитика',['Системный аналитик'],'системного аналитика')

    def test_quoted_old_geographic_command_is_not_current_intent(self):
        self.assert_saved_geography('Раньше говорил «Найди в Казахстане», теперь просто повтори поиск',['Казахстан'],'Найди в Казахстане')

    def test_quoted_profession_does_not_change_region(self):
        self.assert_saved_geography('Ищи по профессии «Системный аналитик»',['Системный аналитик'],'Системный аналитик')

    def test_regional_role_adjective_is_not_region_change(self):
        self.assert_saved_geography('Найди вакансии регионального аналитика',['Региональный аналитик'],'регионального аналитика')

    def test_explicit_preserve_geography_overrides_model(self):
        self.assert_saved_geography('Не меняй географию, просто повтори поиск',['Казахстан'],'географию')

    def test_explicit_region_change_still_asks_scope_without_widening(self):
        self.planner_change({'locations':['Казахстан'],'evidence':'в Казахстане'})
        before=self.state();report=self.search('Найди вакансии в Казахстане')
        self.assertEqual(self.source.requests,[]);self.assertIn('LOCATION_CLARIFICATION',report['stop_reason'])
        self.assertEqual(self.state(),before)

    def test_common_chat_ui_is_preserved_but_model_window_does_not_cross_contexts(self):
        history=ChatHistory(self.manager);first=self.state()['active_context_id']
        history.append([{'role':'user','content':'Только Казахстан, от 900000'}, {'role':'assistant','content':'Обсуждаем эти условия'}],first)
        self.manager.create_context('Второй',{'locations':['Россия']},authorized=True)
        self.assertEqual(history.model_messages(),[])
        self.assertIn('Казахстан',history.public_page()['messages'][0]['content'])
        second=self.state()['active_context_id']
        history.append([{'role':'user','content':'Во втором контексте другая задача'},{'role':'assistant','content':'Понятно'}],second)
        self.assertEqual(len(history.model_messages()),2)
        self.manager.switch_context(first,authorized=True)
        self.assertEqual(history.model_messages(),[])
        self.assertEqual(len(history.public_page()['messages']),4)

    def test_revision_change_excludes_outdated_conditions(self):
        history=ChatHistory(self.manager);ctx=self.state()['active_context_id']
        history.append([{'role':'user','content':'От 900000'},{'role':'assistant','content':'Пожелание обсуждалось'}],ctx)
        self.manager.update_context({'salary':{'min':100000}},authorized=True)
        self.assertEqual(history.model_messages(),[])
        self.assertEqual(len(history.public_page()['messages']),2)

    def test_legacy_history_is_visible_but_not_guessed_into_model_scope(self):
        history=ChatHistory(self.manager)
        ctx=self.state()['active_context_id']
        with self.db.transaction() as db:
            db.execute("INSERT INTO messages(user_id,session_id,context_id,role,content) VALUES (1,?,?,'user','Старые неизвестные условия')",(self.manager.session_id,ctx))
        self.assertEqual(history.model_messages(),[]);self.assertEqual(len(history.public_page()['messages']),1)

    def test_utf8_token_budget_keeps_whole_newest_turns(self):
        messages=[{'role':'user','content':'Длинное резюме '*500},{'role':'assistant','content':'Прочитано'},
                  {'role':'user','content':'Короткий вопрос'},{'role':'assistant','content':'Короткий ответ'}]
        budget=sum(token_upper_estimate(m) for m in messages[-2:])
        selected=select_turns(messages,budget)
        self.assertEqual(selected,messages[-2:]);self.assertLessEqual(sum(map(token_upper_estimate,selected)),budget)
        self.assertEqual(select_turns(messages,1),[])

    def test_history_does_not_replay_tool_protocol_or_duplicate_current_message(self):
        history=ChatHistory(self.manager);ctx=self.state()['active_context_id']
        history.append([{'role':'user','content':'Ранее был вопрос'},{'role':'assistant','content':'Ранее был ответ'}],ctx)
        fake=FakeClient(intent(),answer('Новый ответ'))
        agent=DialogueAgent(self.manager,fake,self.settings);agent.chat('Текущий вопрос')
        intent_payload=json.loads(fake.requests[0][0][1]['content'])
        self.assertNotIn('Текущий вопрос',str(intent_payload['recent_dialogue']))
        generation=fake.requests[1][0]
        self.assertEqual(sum(m.get('content')=='Текущий вопрос' for m in generation),1)
        self.assertFalse(any('scope' in m or 'tool_calls' in m for m in intent_payload['recent_dialogue']))

    def test_other_session_history_does_not_enter_current_window(self):
        ctx=self.state()['active_context_id'];other=ProfileManager.start_session(self.db);other.switch_context(ctx,authorized=True)
        ChatHistory(other).append([{'role':'user','content':'Чужая сессия той же учётной записи'},{'role':'assistant','content':'Ответ'}],ctx)
        self.assertEqual(ChatHistory(self.manager).model_messages(),[])
        self.assertEqual(len(ChatHistory(self.manager).public_page()['messages']),2)

    def test_profile_revision_change_also_invalidates_history_window(self):
        history=ChatHistory(self.manager);ctx=self.state()['active_context_id']
        history.append([{'role':'user','content':'Старый опыт'},{'role':'assistant','content':'Обсуждали'}],ctx)
        self.manager.update_profile({'notes':'Новый опыт'},authorized=True)
        self.assertEqual(history.model_messages(),[])

    def test_explicit_quoted_location_value_is_not_confused_with_old_quoted_command(self):
        self.planner_change({'locations':['Казахстан'],'evidence':'Казахстане'})
        report=self.search('Найди вакансии в «Казахстане»')
        self.assertEqual(self.source.requests,[]);self.assertIn('LOCATION_CLARIFICATION',report['stop_reason'])

    def test_cancel_during_inflight_status_check_preserves_status_without_new_search_operations(self):
        from jobradar.search.control import stop
        self.seed()
        class Controlled(StatusSource):
            def controlled_check_status(inner,identifier,*,deadline,before_operation):
                before_operation();stop(self.manager);return 'closed'
        self.source=Controlled();self.service.sources={'hh':self.source}
        report=self.search()
        self.assertEqual(report['status'],'cancelled');self.assertEqual(self.source.requests,[])
        self.assertEqual(self.client.count('extract_and_assess'),0)
        with self.db.connection() as db:self.assertEqual(vacancies.get_raw(db,1)['status'],'closed')

    def test_custom_check_ttl_controls_result_projection(self):
        task,ids=self.seed()
        stamp=(datetime.now(timezone.utc)-timedelta(seconds=5)).isoformat()
        with self.db.transaction() as db:db.execute('UPDATE vacancies SET last_checked_at=? WHERE id=?',(stamp,ids[0]))
        with self.db.connection() as db:
            self.assertTrue(tasks.results(db,self.state(),task,availability_ttl=1)['vacancies'][0]['availability_warning'])
            self.assertFalse(tasks.results(db,self.state(),task,availability_ttl=60)['vacancies'][0]['availability_warning'])

    def test_read_during_active_search_is_nonblocking_and_does_not_start_status_check(self):
        from jobradar.storage import execution
        task,ids=self.seed();state=self.state()
        with self.db.transaction() as db:active,owner=execution.reserve(db,state,'active',1)
        result=collect(self.service.get_results(self.manager,{'task_id':task},state))
        self.assertEqual(self.source.checks,[]);self.assertTrue(result['vacancies'][0]['availability_warning'])
        with self.db.transaction() as db:execution.finish_owned(db,active,owner)

    def test_dialogue_cannot_recommend_closed_result_from_model_fiction(self):
        from jobradar.tools.dispatcher import ToolDispatcher
        from jobradar.tools.registry import ToolRegistry
        task,ids=self.seed();self.source.status='closed'
        fake=FakeClient(intent(),calls(('r1','get_search_results',{'task_id':task})),answer('Рекомендую актуальную https://hh.ru/vacancy/0'))
        registry=ToolRegistry();self.service.register(registry)
        result=DialogueAgent(self.manager,fake,self.settings,ToolDispatcher(self.manager,registry)).chat('Покажи результаты')
        self.assertNotIn('https://hh.ru/vacancy/0',result['answer']);self.assertIn('В цель засчитано: 0',result['answer'])

    def test_reading_another_context_does_not_replay_its_conditions_as_current_history(self):
        first=self.state()['active_context_id']
        second=self.manager.create_context('Второй',{'salary':{'min':987654},'notes':'OTHER_CONTEXT_CONDITIONS'},authorized=True)['context_id']
        self.manager.switch_context(first,authorized=True)
        fake=FakeClient(intent(),calls(('r1','get_context',{'context_id':second})),answer('Ответ'),intent(),answer('Продолжим'))
        agent=DialogueAgent(self.manager,fake,self.settings)
        agent.chat('Покажи другой контекст');agent.chat('Давай обсудим работу')
        for messages,kwargs in fake.requests[3:5]:
            self.assertNotIn('987654',json.dumps(messages,ensure_ascii=False))
            self.assertNotIn('OTHER_CONTEXT_CONDITIONS',json.dumps(messages,ensure_ascii=False))
        self.assertEqual(len(agent.history.public_page()['messages']),4)

    def test_configured_history_budget_applies_to_both_model_requests(self):
        values=copy.deepcopy(self.settings.values);values['dialogue']['history_token_budget']=32
        history=ChatHistory(self.manager);ctx=self.state()['active_context_id']
        history.append([{'role':'user','content':'OLD_LARGE_CONTEXT'*50},{'role':'assistant','content':'Ответ'}],ctx)
        fake=FakeClient(intent(),answer('Новый ответ'))
        DialogueAgent(self.manager,fake,replace(self.settings,values=values)).chat('Новый вопрос')
        self.assertEqual(json.loads(fake.requests[0][0][1]['content'])['recent_dialogue'],[])
        self.assertNotIn('OLD_LARGE_CONTEXT',json.dumps(fake.requests[1][0]))
        self.assertEqual(len(history.public_page()['messages']),4)


    def test_reference_to_unchanged_region_is_not_a_change(self):
        self.assert_saved_geography('География прежняя, просто повтори поиск',['Казахстан'],'География')

    def test_negative_profession_change_does_not_hide_explicit_region_change(self):
        self.planner_change({'locations':['Казахстан'],'evidence':'в Казахстане'})
        report=self.search('Не меняй профессию, найди вакансии в Казахстане')
        self.assertEqual(self.source.requests,[]);self.assertIn('LOCATION_CLARIFICATION',report['stop_reason'])



if __name__=='__main__':unittest.main()
