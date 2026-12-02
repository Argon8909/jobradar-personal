"""FR-043 subset: real SQLite, opaque confirmations, no live source/model calls."""
import copy
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'tests/v01'))
from test_dialogue import FakeClient, intent, calls, answer
from test_search import FixtureLLM, FixtureSource, raw
from jobradar.config import load_settings
from jobradar.dialogue.agent import DialogueAgent
from jobradar.events import collect
from jobradar.profiles import ProfileManager, ProfileError
from jobradar.profiles import confirmations
from jobradar.search.service import SearchService
from jobradar.storage import Database, vacancies, search as tasks, execution
from jobradar.tools.dispatcher import ToolDispatcher, canonical


class ContextTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.db=Database(Path(self.temp.name)/'test.sqlite3');self.db.initialize()
        self.manager=ProfileManager.start_session(self.db)
        self.manager.create_profile('Аналитик',{'competencies':['SQL']},authorized=True)
        self.context=self.manager.get_state()['active_context_id']
        self.criteria={'locations':['Россия'],'work_formats':['remote'],'salary':{'min':180000,'currency':'RUB','strict':True},
            'restrictions':[{'attribute':'publication_period','operator':'within','value':'days:14'},
                            {'attribute':'employment','operator':'equals','value':'full_time'}],
            'notes':'Условия из SQLite'}
        self.manager.update_context(self.criteria,authorized=True)
        self.settings=load_settings(ROOT/'config/v0.2.json')

    def tearDown(self):self.temp.cleanup()
    def preview(self,action='reset_context',context=None,**arguments):
        return self.manager.prepare_context_action(action,context or self.context,**arguments)
    def reset(self,context=None):
        context=context or self.context
        return self.manager.reset_context(context,authorized=True,confirmation=self.preview(context=context)['confirmation'])
    def archive(self,context=None):
        context=context or self.context
        return self.manager.archive_context(context,authorized=True,confirmation=self.preview('archive_context',context)['confirmation'])
    def state(self):return self.manager.get_state()
    def seed(self):
        state=self.state()
        with self.db.transaction() as db:
            task=tasks.create_task(db,state,'history',1)
            vacancy=vacancies.upsert_raw(db,raw())
            source=vacancies.get_raw(db,vacancy)
            vacancies.save_card_bundle(db,source,{'work_format':'remote','structured_data':{'version':1}},[],
                {'decision':'Подходит','reasoning':'SQL','relevance_score':3},state,1)
            tasks.attach(db,task,vacancy,'database');tasks.finish(db,task)
            db.execute("INSERT INTO messages(user_id,session_id,context_id,role,content) VALUES (1,?,?,'user','Сохранённая история')",(self.manager.session_id,self.context))
        return task,vacancy

    def test_details_are_exact_sqlite_criteria_and_active_context(self):
        detail=self.manager.get_context(self.context)
        self.assertEqual(detail['saved_criteria'],self.state()['context']['criteria'])
        self.assertEqual(detail['source'],'SQLite');self.assertEqual(detail['status'],'active');self.assertTrue(detail['is_active'])
        detail['saved_criteria']['salary']['min']=1
        self.assertEqual(self.state()['context']['criteria']['salary']['min'],180000)

    def test_list_general_all_profiles_and_archived_filters(self):
        self.manager.return_to_general(authorized=True)
        self.manager.create_profile('Водитель',authorized=True)
        self.assertEqual(len(self.manager.list_contexts()['contexts']),1)
        self.assertEqual(len(self.manager.list_contexts(all_profiles=True)['contexts']),2)
        self.archive(self.context)
        self.assertEqual([x['context_id'] for x in self.manager.list_contexts(all_profiles=True,status='archived')['contexts']],[self.context])
        self.manager.return_to_general(authorized=True)
        self.assertEqual(len(self.manager.list_contexts()['contexts']),1)
        self.assertEqual(len(self.manager.list_contexts(status='all')['contexts']),2)

    def test_clear_salary_threshold_preserves_currency_and_other_criteria(self):
        before=self.state();result=self.manager.clear_context(self.context,['salary.min'],authorized=True)
        expected=copy.deepcopy(before['context']['criteria']);expected['salary'].pop('min')
        self.assertEqual(result['saved_criteria'],expected)
        self.assertEqual(result['criteria_revision'],before['context']['criteria_revision']+1)
        again=self.manager.clear_context(self.context,['salary.min'],authorized=True)
        self.assertFalse(again['changed']);self.assertEqual(again['criteria_revision'],result['criteria_revision'])

    def test_clear_only_period_preserves_other_restrictions(self):
        result=self.manager.clear_context(self.context,['restrictions.publication_period'],authorized=True)
        self.assertEqual(result['saved_criteria']['restrictions'],[self.criteria['restrictions'][1]])
        self.assertEqual(result['saved_criteria']['salary'],self.criteria['salary'])

    def test_reset_requires_consequence_confirmation_even_for_authorized_domain_call(self):
        before=self.state()
        with self.assertRaises(ProfileError) as error:self.manager.reset_context(self.context,authorized=True)
        self.assertEqual(error.exception.code,'CONFIRMATION_REQUIRED');self.assertEqual(self.state(),before)
        preview=self.preview();self.assertEqual(preview['preview']['after'],{'schema_version':1})
        self.assertTrue(preview['preview']['assessments_will_be_stale'])
        result=self.manager.reset_context(self.context,authorized=True,confirmation=preview['confirmation'])
        self.assertEqual(result['saved_criteria'],{'schema_version':1})

    def test_reset_does_not_delete_history_or_cards_and_reassesses_only(self):
        task,vid=self.seed()
        with self.db.connection() as db:
            profile=dict(db.execute('SELECT * FROM user_profiles').fetchone());card=vacancies.get_card(db,vid)
        self.reset()
        with self.db.connection() as db:
            self.assertEqual(dict(db.execute('SELECT * FROM user_profiles').fetchone()),profile)
            self.assertEqual(vacancies.get_card(db,vid),card)
            self.assertFalse(tasks.assessment_current(vacancies.get_raw(db,vid),card,vacancies.get_assessment(db,self.context,vid),self.state()))
            for table in ('messages','search_tasks','vacancies','vacancy_cards','context_vacancies'):
                self.assertEqual(db.execute(f'SELECT count(*) FROM {table}').fetchone()[0],1)
        client=FixtureLLM();service=SearchService(self.db,self.settings,client,{'hh':FixtureSource([])})
        result=collect(service.get_results(self.manager,{'task_id':task},self.state()))
        self.assertEqual(result['result_count'],1)
        self.assertEqual(client.count('assessment_only'),1);self.assertEqual(client.count('extract_and_assess'),0)

    def test_noop_reset_preserves_assessment_revision_and_consumes_confirmation(self):
        self.reset();before=self.state()
        prepared=self.preview()
        result=self.manager.reset_context(self.context,authorized=True,confirmation=prepared['confirmation'])
        self.assertFalse(result['changed']);self.assertEqual(self.state(),before)
        with self.assertRaises(ProfileError):self.manager.reset_context(self.context,authorized=True,confirmation=prepared['confirmation'])

    def test_archive_detaches_every_session_and_restore_does_not_activate(self):
        other=ProfileManager.start_session(self.db);other.switch_context(self.context,authorized=True)
        before=self.state()['context'];self.seed()
        self.archive()
        self.assertIsNone(self.state()['active_context_id']);self.assertIsNone(other.get_state()['active_context_id'])
        self.assertEqual(self.manager.list_contexts()['contexts'],[])
        self.assertEqual(self.manager.list_profiles()['profiles'][0]['contexts'],[])
        self.assertEqual(self.manager.get_context(self.context)['status'],'archived')
        restored=self.manager.restore_context(self.context,authorized=True)
        self.assertEqual(restored['saved_criteria'],before['criteria'])
        self.assertEqual(restored['criteria_revision'],before['criteria_revision'])
        self.assertIsNone(self.state()['active_context_id'])
        self.manager.switch_context(self.context,authorized=True)
        with self.db.connection() as db:
            self.assertTrue(tasks.assessment_current(vacancies.get_raw(db,1),vacancies.get_card(db,1),vacancies.get_assessment(db,self.context,1),self.state()))
            self.assertEqual(db.execute('SELECT count(*) FROM messages').fetchone()[0],1)

    def test_archived_context_cannot_be_activated_searched_or_edited(self):
        state=self.state();self.archive()
        for action in (lambda:self.manager.switch_context(self.context,authorized=True),
                       lambda:self.manager.clear_context(self.context,['locations'],authorized=True),
                       lambda:self.manager.update_context({'locations':[]},authorized=True)):
            with self.assertRaises(ProfileError):action()
        with self.assertRaises(ProfileError):
            with self.db.transaction() as db:tasks.create_task(db,state,'forbidden',1)

    def test_restoring_inactive_context_keeps_current_selection(self):
        self.archive();self.manager.restore_context(self.context,authorized=True);self.manager.switch_context(self.context,authorized=True)
        other=self.manager.create_context('Другой',authorized=True)['context_id']
        self.archive(self.context)
        self.manager.restore_context(self.context,authorized=True)
        self.assertEqual(self.state()['active_context_id'],other)

    def test_archive_requires_confirmation_and_replay_cannot_mutate(self):
        with self.assertRaises(ProfileError):self.manager.archive_context(self.context,authorized=True)
        prepared=self.preview('archive_context')
        self.manager.archive_context(self.context,authorized=True,confirmation=prepared['confirmation'])
        with self.assertRaises(ProfileError):self.manager.archive_context(self.context,authorized=True,confirmation=prepared['confirmation'])
        self.assertEqual(self.manager.get_context(self.context)['status'],'archived')

    def test_foreign_context_is_inaccessible_for_every_operation(self):
        with self.db.transaction() as db:db.execute("INSERT INTO users(id,name) VALUES (2,'Другой')")
        other=ProfileManager.start_session(self.db,2);other.create_profile('Другая профессия',authorized=True)
        identifier=other.get_state()['active_context_id']
        for action in (lambda:self.manager.get_context(identifier),lambda:self.preview(context=identifier),
                       lambda:self.manager.clear_context(identifier,['salary'],authorized=True),
                       lambda:self.manager.reset_context(identifier,authorized=True),
                       lambda:self.manager.archive_context(identifier,authorized=True),
                       lambda:self.manager.restore_context(identifier,authorized=True)):
            with self.assertRaises(ProfileError) as error:action()
            self.assertEqual(error.exception.code,'ACCESS_DENIED')

    def test_token_binds_operation_fields_user_and_session(self):
        prepared=self.preview()
        with self.assertRaises(ProfileError):self.manager.archive_context(self.context,authorized=True,confirmation=prepared['confirmation'])
        prepared=self.preview('clear_context',fields=['salary.min'])
        with self.assertRaises(ProfileError):self.manager.clear_context(self.context,['locations'],authorized=True,confirmation=prepared['confirmation'])
        prepared=self.preview();other=ProfileManager.start_session(self.db);other.switch_context(self.context,authorized=True)
        with self.assertRaises(ProfileError):other.reset_context(self.context,authorized=True,confirmation=prepared['confirmation'])

    def test_stale_target_change_even_when_other_context_is_active(self):
        other=self.manager.create_context('Другой',authorized=True)['context_id']
        prepared=self.preview()
        self.manager.switch_context(self.context,authorized=True);self.manager.update_context({'notes':'Новое значение'},authorized=True)
        self.manager.switch_context(other,authorized=True)
        with self.assertRaises(ProfileError) as error:self.manager.reset_context(self.context,authorized=True,confirmation=prepared['confirmation'])
        self.assertEqual(error.exception.code,'REVISION_CONFLICT')
        self.assertEqual(self.manager.get_context(self.context)['saved_criteria']['notes'],'Новое значение')

    def test_confirmation_expiry(self):
        with patch.object(confirmations,'TTL_SECONDS',-1):prepared=self.preview()
        with self.assertRaises(ProfileError) as error:self.manager.reset_context(self.context,authorized=True,confirmation=prepared['confirmation'])
        self.assertEqual(error.exception.code,'REVISION_CONFLICT')

    def test_all_context_mutations_are_blocked_by_active_task_and_old_token_stays_stale(self):
        prepared=self.preview();archive=self.preview('archive_context');state=self.state()
        with self.db.transaction() as db:task,owner=execution.reserve(db,state,'active',1)
        for action in (lambda:self.manager.clear_context(self.context,['salary'],authorized=True),
                       lambda:self.manager.reset_context(self.context,authorized=True,confirmation=prepared['confirmation']),
                       lambda:self.manager.archive_context(self.context,authorized=True,confirmation=archive['confirmation']),
                       lambda:self.manager.restore_context(self.context,authorized=True)):
            with self.assertRaises(ProfileError) as error:action()
            self.assertEqual(error.exception.code,'SEARCH_ALREADY_RUNNING')
        self.assertEqual(self.manager.get_context(self.context)['saved_criteria'],state['context']['criteria'])
        with self.db.transaction() as db:execution.finish_owned(db,task,owner)
        with self.assertRaises(ProfileError) as error:self.manager.reset_context(self.context,authorized=True,confirmation=prepared['confirmation'])
        self.assertEqual(error.exception.code,'REVISION_CONFLICT')

    def test_concurrent_confirmations_commit_only_one_reset(self):
        tokens=[self.preview()['confirmation'] for _ in range(2)]
        barrier=threading.Barrier(2);outcomes=[]
        def run(token):
            barrier.wait(5)
            try:self.manager.reset_context(self.context,authorized=True,confirmation=token);outcomes.append('ok')
            except ProfileError as exc:outcomes.append(exc.code)
        threads=[threading.Thread(target=run,args=(token,)) for token in tokens]
        for thread in threads:thread.start()
        for thread in threads:thread.join(8)
        self.assertEqual(sorted(outcomes),['REVISION_CONFLICT','ok'])

    def test_archive_rolls_back_if_detaching_sessions_fails(self):
        prepared=self.preview('archive_context');state=self.state()
        with self.db.transaction() as db:
            db.execute("CREATE TRIGGER test_detach_failure BEFORE UPDATE OF active_context_id ON user_sessions WHEN NEW.active_context_id IS NULL BEGIN SELECT RAISE(ABORT,'test'); END")
        import sqlite3
        with self.assertRaises(sqlite3.IntegrityError):self.manager.archive_context(self.context,authorized=True,confirmation=prepared['confirmation'])
        self.assertEqual(self.state(),state);self.assertEqual(self.manager.get_context(self.context)['status'],'active')

    def test_authoritative_dialogue_read_does_not_show_model_invented_criteria(self):
        fake=FakeClient(intent(),calls(('r1','get_context',{'context_id':self.context})),answer('У вас зарплата 999999 и офис в выдуманном городе.'))
        result=DialogueAgent(self.manager,fake,self.settings).chat('Покажи реальные критерии')
        self.assertIn('SQLite',result['answer']);self.assertIn('180 000',result['answer'])
        self.assertNotIn('999999',result['answer']);self.assertNotIn('выдуманном',result['answer'])

    def reset_agent(self):
        args={'context_id':self.context}
        fake=FakeClient(intent([('reset_context',args)],evidence='Сбрось'),calls(('c1','reset_context',args)),answer('Сброс выполнен'))
        return DialogueAgent(self.manager,fake,self.settings),fake

    def test_dialogue_full_reset_shows_consequences_and_waits_for_yes(self):
        agent,fake=self.reset_agent();before=self.state()
        result=agent.chat('Сбрось все критерии')
        self.assertEqual(self.state(),before);self.assertIn('Подтверждаете?',result['answer'])
        self.assertIn('180 000',result['answer']);self.assertIn('не удаляются',result['answer'])
        self.assertNotIn('Сброс выполнен',result['answer'])
        result=agent.chat('да')
        self.assertEqual(self.state()['context']['criteria'],{'schema_version':1})
        self.assertIn('Сбросить все критерии',result['answer'])
        self.assertIsNone(agent.pending)
        self.assertFalse(any('confirmation' in json.dumps(messages,ensure_ascii=False) for messages,kwargs in fake.requests))

    def test_rejection_revokes_confirmation_without_writing(self):
        agent,fake=self.reset_agent();agent.chat('Сбрось критерии');token=agent.pending['confirmation'];before=self.state()
        fake.responses += [intent(same=False),answer('Сброс отменён.')]
        agent.chat('Нет, оставь как есть')
        self.assertEqual(self.state(),before);self.assertIsNone(agent.pending)
        with self.assertRaises(ProfileError):self.manager.reset_context(self.context,authorized=True,confirmation=token)

    def test_archive_and_restore_through_dialogue_including_general_mode(self):
        args={'context_id':self.context}
        fake=FakeClient(intent([('archive_context',args)],evidence='Архивируй'),calls(('c1','archive_context',args)),answer('готово'))
        agent=DialogueAgent(self.manager,fake,self.settings)
        result=agent.chat('Архивируй контекст');self.assertIn('Подтверждаете?',result['answer'])
        agent.chat('да');self.assertIsNone(self.state()['active_context_id'])
        fake.responses += [intent([('restore_context',args)],evidence='Восстанови'),calls(('c2','restore_context',args)),answer('готово')]
        result=agent.chat('Восстанови контекст')
        self.assertIsNone(self.state()['active_context_id']);self.assertIn('не выполнялось',result['answer'])
        self.assertEqual(self.manager.get_context(self.context)['status'],'active')

    def test_destructive_dispatcher_grant_alone_does_not_bypass_confirmation(self):
        args={'context_id':self.context};state=self.state()
        for name in ('reset_context','archive_context'):
            result=ToolDispatcher(self.manager).execute(name,args,expected_state=state,grant=canonical(name,args))
            self.assertEqual(result['error']['code'],'CONFIRMATION_REQUIRED')
        self.assertEqual(self.state(),state)

    def test_illegal_paths_and_authorization_fail_without_changes(self):
        before=self.state()
        for fields in (['schema_version'],['salary.password'],['not_a_field'],[]):
            with self.assertRaises(ProfileError):self.manager.clear_context(self.context,fields,authorized=True)
        with self.assertRaises(ProfileError):self.manager.restore_context(self.context)
        self.assertEqual(self.state(),before)

    def test_legacy_null_status_requires_no_migration_and_defaults_to_active(self):
        with self.db.transaction() as db:db.execute('UPDATE search_contexts SET status=NULL WHERE id=?',(self.context,))
        self.assertEqual(self.manager.get_context(self.context)['status'],'active')
        self.assertEqual(len(self.manager.list_contexts()['contexts']),1)
        self.manager.switch_context(self.context,authorized=True)
        with self.db.connection() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0],1)
            self.assertIsNone(db.execute('SELECT status FROM search_contexts WHERE id=?',(self.context,)).fetchone()[0])

    def test_archive_restore_cycle_invalidates_old_confirmation_without_changing_criteria_revision(self):
        self.manager.create_context('Активный другой',authorized=True)
        prepared=self.preview();before=self.manager.get_context(self.context)
        self.archive(self.context);self.manager.restore_context(self.context,authorized=True)
        restored=self.manager.get_context(self.context)
        self.assertEqual(restored['saved_criteria'],before['saved_criteria'])
        self.assertEqual(restored['criteria_revision'],before['criteria_revision'])
        with self.assertRaises(ProfileError) as error:self.manager.reset_context(self.context,authorized=True,confirmation=prepared['confirmation'])
        self.assertEqual(error.exception.code,'REVISION_CONFLICT')

    def test_archive_and_search_reservation_cannot_both_succeed(self):
        state=self.state();prepared=self.preview('archive_context');barrier=threading.Barrier(2);outcomes=[]
        service=SearchService(self.db,self.settings,FixtureLLM(),{'hh':FixtureSource([])})
        def archive():
            barrier.wait(5)
            try:self.manager.archive_context(self.context,authorized=True,confirmation=prepared['confirmation']);outcomes.append(('archived',None))
            except ProfileError as exc:outcomes.append((exc.code,None))
        def reserve():
            barrier.wait(5)
            try:outcomes.append(('reserved',service.reserve(self.manager,{},state)))
            except ProfileError as exc:outcomes.append((exc.code,None))
        threads=[threading.Thread(target=archive),threading.Thread(target=reserve)]
        for thread in threads:thread.start()
        for thread in threads:thread.join(8)
        self.assertEqual(len(outcomes),2)
        self.assertFalse({'reserved','archived'} <= {name for name,_ in outcomes})
        if self.manager.get_context(self.context)['status']=='archived':
            with self.db.connection() as db:self.assertEqual(db.execute("SELECT count(*) FROM search_tasks WHERE state IN ('pending','running')").fetchone()[0],0)
        else:
            self.assertIn('SEARCH_ALREADY_RUNNING',[name for name,_ in outcomes])
            reservation=next(value for name,value in outcomes if name=='reserved')
            with self.db.transaction() as db:execution.finish_owned(db,*reservation)


    def test_mutating_preview_cannot_change_what_confirmation_authorizes(self):
        prepared=self.preview('clear_context',fields=['salary.min']);before=self.state()
        prepared['preview']['fields'][:]=['locations']
        with self.assertRaises(ProfileError) as error:
            self.manager.clear_context(self.context,['locations'],authorized=True,confirmation=prepared['confirmation'])
        self.assertEqual(error.exception.code,'REVISION_CONFLICT');self.assertEqual(self.state(),before)



if __name__=='__main__':unittest.main()
