"""AUD-02/03/08/10 regressions: temporary SQLite, deterministic local boundaries."""
import copy
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'tests/v01'))
from test_search import FixtureLLM, FixtureSource, raw
from jobradar.analysis.modules import StructuredLLM
from jobradar.config import load_settings
from jobradar.events import collect
from jobradar.profiles import ProfileManager
from jobradar.search.budget import TaskBudget
from jobradar.search.filters import preliminary_mismatch
from jobradar.search.locality import city_match
from jobradar.search.professions import ProfessionRules, profession_rules
from jobradar.search.service import SearchService
from jobradar.search.suitability import CATEGORIES, SUITABLE, PROMISING, UNCERTAIN, UNSUITABLE
from jobradar.search.trace import TaskTrace
from jobradar.storage import Database, vacancies, search as tasks


class SearchFixTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.db=Database(Path(self.temp.name)/'test.sqlite3');self.db.initialize()
        self.manager=ProfileManager.start_session(self.db)
        self.manager.create_profile('Водитель',authorized=True)
        self.settings=load_settings(ROOT/'config/v0.2.json')
        self.client=FixtureLLM();self.source=FixtureSource([])

    def tearDown(self):self.temp.cleanup()

    def run_search(self):
        return collect(SearchService(self.db,self.settings,self.client,{'hh':self.source}).search(self.manager,{},self.manager.get_state()))

    def seed(self, rows):
        state=self.manager.get_state()
        with self.db.transaction() as db:
            task=tasks.create_task(db,state,'test',2)
            ids=[]
            for i,(title,decision,score) in enumerate(rows):
                vid=vacancies.upsert_raw(db,replace(raw(str(i)),title=title))
                source=vacancies.get_raw(db,vid)
                vacancies.save_card_bundle(db,source,{'structured_data':{'version':1}},[],
                    {'decision':decision,'reasoning':'Объяснение','relevance_score':score},state,1)
                tasks.attach(db,task,vid,'local');ids.append(vid)
            tasks.finish(db,task)
        return state,task,ids

    def test_foreign_profession_rejected_before_paid_analysis_and_raw_preserved(self):
        self.source.items=[replace(raw(),title='Системный аналитик')]
        report=self.run_search()
        self.assertEqual(self.client.count('extract_and_assess'),0)
        self.assertEqual(report['result_count'],0)
        issue=next(i for i in report['diagnostics']['issues'] if i['code']=='PRE_FILTERED')
        self.assertEqual(issue['stage'],'pre_filter');self.assertIn('профессион',issue['message'].lower())
        with self.db.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM vacancies').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT count(*) FROM vacancy_cards').fetchone()[0],0)
            self.assertIsNotNone(vacancies.get_raw(db,issue['vacancy_id']))

    def test_adjacent_role_is_analyzed_and_reused_without_duplicate(self):
        item=replace(raw(description='Нужен водитель, категория B.'),title='Водитель-экспедитор')
        self.source.items=[item,item]
        first=self.run_search();second=self.run_search()
        self.assertEqual(first['result_count'],1);self.assertEqual(second['result_count'],1)
        self.assertEqual(self.client.count('extract_and_assess'),1)
        self.assertEqual(self.client.count('assessment_only'),0)
        self.assertGreaterEqual(second['diagnostics']['metrics']['cache_hits'],1)
        with self.db.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM vacancies').fetchone()[0],1)

    def test_unknown_ambiguous_and_missing_titles_are_not_rejected(self):
        rules=profession_rules()
        for title in (None,'Специалист','Водитель / системный аналитик'):
            with self.subTest(title=title):self.assertIsNone(rules.mismatch({'title':title},{},'Водитель'))
        self.assertIsNone(rules.mismatch({'title':'Системный аналитик'},{'target_roles':['Водитель','Специалист']},'Водитель'))
        self.assertIsNone(rules.mismatch({'title':'Системный аналитик'},{},'Водитель',{'profession':'Водитель'}))

    def test_explicit_context_roles_override_profile_and_rules_are_extensible(self):
        self.assertIsNone(profession_rules().mismatch({'title':'Системный аналитик'},
            {'target_roles':['Системный аналитик']},'Водитель'))
        rules=ProfessionRules({'version':1,'families':{'a':['Пекарь'],'b':['Программист']},'incompatible_pairs':[['a','b']]})
        self.assertIsNotNone(rules.mismatch({'title':'Программист Python'},{},'Пекарь'))
        self.assertIsNone(rules.mismatch({'title':'Помощник пекаря'},{},'Пекарь'))
        with self.assertRaises(ValueError):ProfessionRules({'version':1,'families':{'a':['Пекарь']},'incompatible_pairs':[['a','unknown']]})

    def test_categories_order_goal_and_negative_storage_are_independent_of_score(self):
        state,task,ids=self.seed([('Водитель',SUITABLE,1),('Водитель-экспедитор',PROMISING,9),
            ('Специалист',UNCERTAIN,10),('Специалист',UNSUITABLE,10)])
        with self.db.connection() as db:
            result=tasks.results(db,state,task,1)
            self.assertEqual(result['result_count'],2)
            self.assertEqual([v['vacancy_id'] for v in result['vacancies']],[ids[1]])
            self.assertEqual([v['vacancy_id'] for v in result['uncertain_vacancies']],[ids[2]])
            self.assertEqual(result['category_counts'],dict.fromkeys(CATEGORIES,1))
            self.assertEqual(vacancies.get_assessment(db,state['active_context_id'],ids[3])['decision'],UNSUITABLE)
            self.assertEqual(result['counts']['evaluated_count'],4)
        rendered=SearchService.render_report(result)
        self.assertIn('Неопределённые',rendered);self.assertNotIn('Не подходит',rendered)

    def test_unknown_legacy_decision_is_reassessed_without_reextracting_card(self):
        state, old_task, ids = self.seed([('Водитель','Возможно, подходит',9),
                                        ('Водитель','Не соответствует обязательным условиям',9)])
        with self.db.connection() as db:
            original_card = vacancies.get_card(db, ids[0])
            previous = tasks.results(db, state, old_task)
            self.assertEqual(previous['uncertain_count'], 0)
            self.assertEqual(previous['unassessed'][0]['state'], 'stale')
            self.assertEqual(previous['counts']['evaluated_count'], 1)
        result=self.run_search()
        self.assertEqual(result['result_count'],1)
        self.assertEqual(result['uncertain_count'],0)
        self.assertEqual(self.client.count('extract_and_assess'),0)
        self.assertEqual(self.client.count('assessment_only'),1)
        self.assertFalse(result['is_partial'])
        with self.db.connection() as db:
            self.assertEqual(vacancies.get_card(db, ids[0]), original_card)
        self.run_search()
        self.assertEqual(self.client.count('assessment_only'),1)

    def test_city_filters_cached_and_source_vacancies_and_preserves_old_cards(self):
        self.manager.update_context({'locations':['г. Славянск‑на‑Кубани']}, authorized=True)
        state, _, ids = self.seed([('Водитель','Частично соответствует',9),
                                   ('Водитель',SUITABLE,8), ('Водитель',PROMISING,7)])
        with self.db.transaction() as db:
            for vid, area in zip(ids, ('г. Минск','г. Славянск‑на‑Кубани','Московская область')):
                db.execute("UPDATE vacancy_cards SET area=?, work_format='office' WHERE vacancy_id=?", (area, vid))
        self.source.items = [replace(raw("101", "Место работы: г. Омск\nНужен водитель."), title="Водитель")]
        report = self.run_search()
        self.assertEqual(self.source.requests[0]['areas'], ['Славянск-на-Кубани'])
        self.assertEqual([v['vacancy_id'] for v in report['vacancies']], [ids[1]])
        self.assertEqual([v['vacancy_id'] for v in report['uncertain_vacancies']], [ids[2]])
        self.assertIn("не подтверждено", report['uncertain_vacancies'][0]['geography_warning'])
        self.assertEqual(report['filtered_count'], 2)
        self.assertEqual(self.client.count('assessment_only'), 0)
        self.assertEqual(self.client.count('extract_and_assess'), 0)
        with self.db.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM vacancies').fetchone()[0], 4)
            self.assertEqual(vacancies.get_assessment(db, state['active_context_id'], ids[0])['decision'],
                             'Частично соответствует')

    def test_new_offsite_source_city_is_filtered_before_card_extraction(self):
        self.manager.update_context({'locations':['г. Славянск-на-Кубани']}, authorized=True)
        self.source.items = [replace(raw("139735289", "Доставка на личном автомобиле."),
                                     title="Водитель-курьер", work_cities=("Минск",))]
        report = self.run_search()
        self.assertEqual(report["filtered_count"], 1)
        self.assertEqual(report["uncertain_vacancies"], [])
        self.assertEqual(self.client.count("extract_and_assess"), 0)
        issue = next(item for item in report["diagnostics"]["issues"] if item["code"] == "PRE_FILTERED")
        self.assertEqual(issue["details"]["source_work_cities"], ("Минск",))
        with self.db.connection() as db:
            self.assertEqual(vacancies.get_raw(db, 1)["source_work_cities"], ("Минск",))

    def test_existing_availability_check_reads_city_for_cached_empty_area(self):
        self.manager.update_context({'locations':['г. Славянск-на-Кубани']}, authorized=True)
        state, old_task, ids = self.seed([("Водитель-курьер", UNCERTAIN, 10)])
        vid = ids[0]
        with self.db.transaction() as db:
            db.execute("UPDATE vacancies SET last_checked_at=NULL WHERE id=?", (vid,))
            old_raw = vacancies.get_raw(db, vid)
            original_card = vacancies.get_card(db, vid)
            self.assertEqual(tasks.results(db, state, old_task)["uncertain_count"], 1)
            self.assertIsNone(original_card["area"])

        class ObservedSource(FixtureSource):
            checks = []

            def controlled_fetch_details(self, identifier, *, deadline, before_operation):
                before_operation()
                self.checks.append(identifier)
                return replace(raw(identifier, "Доставка на личном автомобиле."),
                               title="Водитель-курьер", work_cities=("Минск",))

        self.source = ObservedSource([])
        new_report = self.run_search()
        self.assertEqual(self.source.checks, ["0"])
        self.assertEqual(new_report["filtered_count"], 1)
        self.assertEqual(new_report["uncertain_count"], 0)
        self.assertEqual(self.client.count("assessment_only"), 0)
        self.assertEqual(self.client.count("extract_and_assess"), 0)
        self.assertTrue(any(event["code"] == "SOURCE_WORK_CITIES_OBSERVED"
                            for event in new_report["diagnostics"]["issues"]))
        with self.db.connection() as db:
            saved_raw = vacancies.get_raw(db, vid)
            self.assertEqual(saved_raw["source_work_cities"], ("Минск",))
            self.assertEqual(saved_raw["content_hash"], old_raw["content_hash"])
            self.assertEqual(saved_raw["description"], old_raw["description"])
            self.assertEqual(vacancies.get_card(db, vid), original_card)
            self.assertEqual(tasks.results(db, state, old_task)["uncertain_count"], 0)
        self.run_search()
        self.assertEqual(self.source.checks, ["0"])

    def test_source_location_has_priority_without_hiding_a_second_city(self):
        criteria = {"locations": ["г. Славянск-на-Кубани"]}
        wrong_card = {"area": "г. Славянск-на-Кубани", "work_format": "office"}
        self.assertEqual(city_match(criteria, wrong_card, {"source_work_cities":("Минск",)}), "conflict")
        self.assertEqual(city_match(criteria, wrong_card, {"source_work_cities":()}), "unknown")
        self.assertEqual(city_match(criteria, wrong_card, {"source_work_cities":("Минск","Славянск-на-Кубани")}),
                         "match")

    def test_city_comparison_keeps_broad_ambiguous_and_remote_cases(self):
        office = {'area':'г. Минск', 'work_format':'office'}
        self.assertIsNone(preliminary_mismatch({}, {'locations':['Беларусь']}, office))
        self.assertEqual(city_match({'locations':['г. Славянск-на-Кубани', 'Беларусь']}, office), 'unknown')
        self.assertEqual(city_match({'locations':['г. Минск', 'г. Брест']}, office), 'match')
        self.assertEqual(city_match({'locations':['г. Орёл']}, {'area':'город: Орел'}), 'match')
        self.assertEqual(city_match({'locations':['г. Москва']}, {'area':'г. Минск и г. Москва'}), 'unknown')
        self.assertEqual(city_match({'locations':['г. Москва']}, {'area':'г. Минск или Москва'}), 'unknown')
        remote_criteria = {'locations':['г. Москва'], 'work_formats':['remote','office']}
        remote = {'area':'г. Минск', 'work_format':'remote'}
        self.assertIsNone(preliminary_mismatch({}, remote_criteria, remote))
        self.assertEqual(city_match(remote_criteria, remote), 'unknown')
        self.assertIsNotNone(preliminary_mismatch({}, {'locations':['г. Москва']}, office))

    def test_reassessment_with_no_remaining_budget_stays_out_of_results(self):
        state, _, ids = self.seed([('Водитель', 'Частично соответствует', 9)])
        options = copy.deepcopy(self.settings.values)
        options['search']['max_llm_calls'] = 1  # Planner uses the only slot.
        self.settings = replace(self.settings, values=options)
        report = self.run_search()
        self.assertEqual(report['result_count'], 0)
        self.assertEqual(report['uncertain_count'], 0)
        item = report['unassessed'][0]
        self.assertEqual((item['vacancy_id'], item['state'], item['error_code']), (ids[0], 'stale', 'LLM_LIMIT'))
        self.assertEqual(self.client.count('assessment_only'), 0)
        with self.db.connection() as db:
            old = vacancies.get_assessment(db, state['active_context_id'], ids[0])
            self.assertEqual(old['decision'], 'Частично соответствует')

    def test_foreign_city_extracted_by_model_overrides_positive_assessment_before_tag_calls(self):
        self.manager.update_context({'locations':['г. Славянск-на-Кубани']}, authorized=True)
        self.source.items = [replace(raw("101", "Работа в Минске. Нужен водитель, категория B."),
                                     title="Водитель")]
        with self.db.transaction() as db:
            db.execute("INSERT INTO tags(category,canonical_name) VALUES ('license','C')")
        original = self.client.complete

        def complete(messages, **kwargs):
            response = original(messages, **kwargs)
            if json.loads(messages[1]['content'])['input'].get('mode') == 'extract_and_assess':
                payload = json.loads(response['content'])
                payload['card'].update(area='г. Минск', work_format='office')
                response['content'] = json.dumps(payload)
            return response

        self.client.complete = complete
        report = self.run_search()
        self.assertEqual(self.client.count('extract_and_assess'), 1)
        self.assertEqual(len(self.client.calls), 2)  # Planner and extraction.
        self.assertEqual(report['filtered_count'], 1)
        self.assertEqual(report['result_count'] + report['uncertain_count'], 0)
        state = self.manager.get_state()
        with self.db.connection() as db:
            self.assertEqual(vacancies.get_card(db, 1)['area'], 'г. Минск')
            self.assertEqual(vacancies.get_assessment(db, state['active_context_id'], 1)['decision'], UNSUITABLE)

    def test_goal_excludes_uncertain_and_unsuitable_in_real_pipeline(self):
        self.source.items=[replace(raw(str(i)),title=f'Водитель {i}') for i in range(4)]
        original=self.client.complete
        def complete(messages,**kwargs):
            response=original(messages,**kwargs)
            data=json.loads(messages[1]['content'])['input']
            if data.get('mode')=='extract_and_assess':
                body=json.loads(response['content'])
                body['assessment']['decision']=CATEGORIES[int(data['vacancy']['external_id'])]
                response['content']=json.dumps(body)
            return response
        self.client.complete=complete;self.client.target=3
        events=[];iterator=SearchService(self.db,self.settings,self.client,{'hh':self.source}).search(self.manager,{},self.manager.get_state())
        while True:
            try:events.append(next(iterator))
            except StopIteration as done:result=done.value;break
        self.assertEqual(result['result_count'],2);self.assertTrue(result['is_partial'])
        self.assertEqual(result['uncertain_count'],1);self.assertEqual(result['unsuitable_count'],1)
        snapshots=[e['data'] for e in events if e['event']=='search_results']
        self.assertTrue(any(e['uncertain_vacancies'] for e in snapshots))
        self.assertTrue(all(v['assessment']['category'] in (SUITABLE,PROMISING) for e in snapshots for v in e['vacancies']))
        self.assertLessEqual(len(self.client.calls),self.settings.values['search']['max_llm_calls'])

    def test_result_limit_is_applied_after_more_than_1000_filtered_rows(self):
        state,task,ids=self.seed([('Системный аналитик',SUITABLE,10)]*1001 + [('Водитель',PROMISING,1)])
        with self.db.connection() as db:
            result=tasks.results(db,state,task,1)
        self.assertEqual(result['filtered_count'],1001)
        self.assertEqual(result['result_count'],1)
        self.assertEqual(result['vacancies'][0]['vacancy_id'],ids[-1])

    def test_categories_beyond_1000_are_counted_before_display_limit(self):
        state,task,ids=self.seed([('Водитель',UNCERTAIN,10)]*1001 + [('Водитель',SUITABLE,1)]*2)
        with self.db.connection() as db:result=tasks.results(db,state,task,1)
        self.assertEqual(result['result_count'],2);self.assertEqual(result['uncertain_count'],1001)
        self.assertEqual(len(result['vacancies']),1);self.assertEqual(len(result['uncertain_vacancies']),1)
        self.assertEqual(result['counts']['found_count'],1003)

    def test_default_diagnostics_never_capture_personal_payload_on_failure_or_repair(self):
        private='PRIVATE_RESUME_AND_PROFILE_731'
        class Client:
            replies=iter([json.dumps({'value':private}),json.dumps({'value':12})])
            def complete(inner,*args,**kwargs):return {'content':next(inner.replies),'usage':{'total_tokens':10}}
        trace=TaskTrace(self.db,1,self.settings)
        schema={'type':'object','properties':{'value':{'type':'integer'}},'required':['value']}
        llm=StructuredLLM(Client(),self.settings,TaskBudget(self.settings),observer=trace.issue,recorder=trace)
        self.assertEqual(llm.call('vacancy_analyzer',{'profile':private,'resume':private},schema),{'value':12})
        saved=trace.path.read_text();self.assertNotIn(private,saved)
        data=json.loads(saved)
        self.assertEqual(data['llm_calls'][0]['error']['code'],'LLM_SCHEMA_INVALID')
        self.assertEqual(data['llm_calls'][0]['error']['path'],'/value')
        self.assertEqual(data['llm_calls'][0]['error']['rule'],'type')
        self.assertEqual(data['llm_calls'][0]['usage']['total_tokens'],10)
        for call in data['llm_calls']:
            self.assertFalse({'request','response','schema','system_prompt'} & call.keys())

    def test_default_strips_legacy_payloads_and_tag_evidence_before_resaving(self):
        trace=TaskTrace(self.db,1,self.settings)
        trace.data['llm_calls']=[{'request':'PRIVATE','response':'PRIVATE','schema':{'default':'PRIVATE'},
            'error':{'code':'LLM_SCHEMA_INVALID','details':{'explanation':'PRIVATE','expected':'PRIVATE','lineno':2}}}]
        trace.data['issues']=[{'code':'TAG_INVALID','stage':'tag_validation','message':'Неверный тег',
            'details':{'tag':{'evidence':'PRIVATE'}}}]
        trace.save()
        self.assertNotIn('PRIVATE',trace.path.read_text())
        self.assertEqual(json.loads(trace.path.read_text())['llm_calls'][0]['error']['details'],{'lineno':2})

    def test_foreign_profession_cached_card_does_not_trigger_reassessment(self):
        self.seed([('Системный аналитик',SUITABLE,10)])
        self.manager.update_profile({'notes':'Новый опыт'},authorized=True)
        result=self.run_search()
        self.assertEqual(result['result_count'],0)
        self.assertEqual(self.client.count('assessment_only'),0)
        self.assertEqual(self.client.count('extract_and_assess'),0)
        self.assertEqual(result['diagnostics']['metrics']['filtered'],1)

    def test_noncategory_model_decision_is_repaired_within_shared_budget(self):
        from jobradar.analysis.contracts import ASSESSMENT
        class Client:
            replies=iter([json.dumps({'decision':'Почти подходит','reasoning':'Объяснение'}),
                          json.dumps({'decision':PROMISING,'reasoning':'Частичное соответствие'})])
            def complete(inner,*args,**kwargs):return {'content':next(inner.replies)}
        budget=TaskBudget(self.settings);trace=TaskTrace(self.db,1,self.settings)
        llm=StructuredLLM(Client(),self.settings,budget,observer=trace.issue,recorder=trace)
        result=llm.call('vacancy_analyzer',{'mode':'assessment_only'},ASSESSMENT)
        self.assertEqual(result['decision'],PROMISING);self.assertEqual(budget.calls,2)
        self.assertEqual(trace.data['llm_calls'][0]['error']['rule'],'enum')
        self.assertEqual(trace.data['llm_calls'][0]['error']['path'],'/decision')

    def test_default_json_error_preserves_position_without_input_or_response(self):
        class Client:
            replies=iter(['{"resume":"PRIVATE_RESUME_731",','{"value":12}'])
            def complete(inner,*args,**kwargs):return {'content':next(inner.replies)}
        trace=TaskTrace(self.db,1,self.settings)
        llm=StructuredLLM(Client(),self.settings,TaskBudget(self.settings),observer=trace.issue,recorder=trace)
        llm.call('vacancy_analyzer',{'profile':'PRIVATE_PROFILE_731'}, {'type':'object'})
        text=trace.path.read_text();self.assertNotIn('PRIVATE_',text)
        error=json.loads(text)['llm_calls'][0]['error']
        self.assertEqual(error['code'],'LLM_JSON_INVALID')
        self.assertEqual(error['details']['lineno'],1);self.assertGreater(error['details']['colno'],1)


if __name__=='__main__':unittest.main()
