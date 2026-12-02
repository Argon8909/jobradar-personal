"""Run explicitly with an installed Playwright Chromium: unittest discover -s tests/browser."""

import os
import sys
import tempfile
import threading
import unittest
import json
import time
from contextlib import contextmanager
from unittest.mock import patch
from pathlib import Path

from playwright.sync_api import sync_playwright, expect
from werkzeug.serving import make_server

from jobradar.config import load_settings
from jobradar.storage import Database
from jobradar.web.app import create_app

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/v01"))
from test_dialogue import FakeClient, answer, calls, intent


class BrowserChatTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(args=["--no-sandbox"])

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        db = Database(Path(self.temp.name)/"browser.sqlite3")
        db.initialize()
        self.fake = FakeClient()
        app = create_app(db, load_settings(ROOT/"config/v0.1.json"),secret_key="browser-test",client_factory=lambda:self.fake)
        self.app, self.db = app, db
        self.server = make_server("127.0.0.1",0,app,threaded=True)
        self.thread = threading.Thread(target=self.server.serve_forever,daemon=True)
        self.thread.start()
        self.context = self.browser.new_context(viewport={"width":1440,"height":960})
        self.page = self.context.new_page()
        self.errors = []
        self.page.on("pageerror",lambda error:self.errors.append(str(error)))
        self.page.goto(f"http://127.0.0.1:{self.server.server_port}")
        expect(self.page.locator("#empty")).to_be_visible()
        expect(self.page.locator("#message")).to_be_enabled()

    def tearDown(self):
        self.context.close()
        self.server.shutdown()
        self.thread.join(3)
        self.server.server_close()
        self.temp.cleanup()
        self.assertEqual(self.errors,[])

    def screenshot(self,name):
        destination = os.environ.get("JOBRADAR_SCREENSHOTS")
        if destination:
            root = Path(destination)
            root.mkdir(parents=True,exist_ok=True)
            self.page.screenshot(path=str(root/name),full_page=True)

    def test_old_search_opens_only_on_request_and_does_not_hide_new_chat_answer(self):
        task = {"task_id": 77, "status": "cancelled", "execution": {},
                "counts": {"evaluated_count": 91},
                "summary": "Сохранённые результаты\n" + "Вакансия и подробное объяснение\n" * 180}
        self.page.route("**/api/search-progress", lambda route: route.fulfill(json={"task": task}))
        self.page.reload()
        results_button = self.page.get_by_role("button", name="Результаты последнего поиска")
        expect(results_button).to_be_visible()
        expect(self.page.locator("#search-panel")).to_be_hidden()
        expect(self.page.locator("#search-progress-label")).to_be_hidden()
        self.fake.responses += [intent(), answer("Ответ после остановки виден здесь.")]
        self.page.locator("#message").fill("Обсудим мой опыт")
        self.page.get_by_role("button", name="Отправить сообщение").click()
        reply = self.page.locator("#messages .assistant .message-content").last
        expect(reply).to_have_text("Ответ после остановки виден здесь.")
        expect(self.page.locator("#message")).to_be_enabled()
        expect(reply).to_be_in_viewport()
        expect(self.page.locator("#conversation")).not_to_contain_text("Сохранённые результаты")
        expect(self.page.locator("#search-panel")).to_be_hidden()
        results_button.click()
        dialog = self.page.get_by_role("dialog", name="Результаты поиска #77")
        expect(dialog).to_be_visible()
        expect(dialog).to_contain_text("Сохранённые результаты")
        dialog.get_by_role("button", name="Закрыть").click()
        expect(reply).to_be_in_viewport()
        for width, height in ((1440, 960), (390, 844)):
            self.page.set_viewport_size({"width": width, "height": height})
            stop = self.page.locator("#stop-search").bounding_box()
            send = self.page.locator("#send").bounding_box()
            self.assertGreaterEqual(stop["x"] - (send["x"] + send["width"]), 20)
            expect(self.page.locator("#stop-search")).to_be_in_viewport()
            self.assertTrue(self.page.evaluate("document.documentElement.scrollWidth <= innerWidth"))

    def test_selected_search_result_survives_polling_until_selection_clears(self):
        task = {"task_id": 77, "status": "running", "execution": {},
                "counts": {"evaluated_count": 1}, "summary": "Первая версия результатов"}
        self.page.route("**/api/search-progress", lambda route: route.fulfill(json={"task": task}))
        self.page.reload()
        self.page.get_by_role("button", name="Результаты последнего поиска").click()
        result = self.page.locator("#search-results")
        expect(result).to_have_text(task["summary"])
        result.evaluate("(el) => getSelection().selectAllChildren(el)")
        with self.page.expect_response("**/api/search-progress") as received:
            task["summary"] = "Обновлённые результаты"
        self.assertIn("Обновлённые результаты", received.value.text())
        expect(result).to_have_text("Первая версия результатов")
        self.assertEqual(self.page.evaluate("getSelection().toString()"), "Первая версия результатов")
        self.page.evaluate("getSelection().removeAllRanges()")
        expect(result).to_have_text(task["summary"])
        self.page.get_by_role("button", name="Закрыть").click()
        expect(self.page.locator("#stop-search")).to_be_enabled()

    def test_diagnostics_copies_json_and_keeps_selection_during_refresh(self):
        report = {"task_id": 15, "status": "running", "unassessed_count": 0, "unassessed": [],
                  "counts": {"found_count": 2, "evaluated_count": 1},
                  "search_plan": {"queries": [{"text": "водитель", "areas": ["Славянск-на-Кубани"]}]}}
        self.page.route("**/api/search-diagnostics/tasks", lambda route: route.fulfill(json={
            "tasks": [{"id": 15, "state": "running", "created_at": "2026-12-02"}]}))
        self.page.route("**/api/search-diagnostics", lambda route: route.fulfill(json=report))
        self.context.grant_permissions(["clipboard-read", "clipboard-write"])
        self.page.goto(f"http://127.0.0.1:{self.server.server_port}/diagnostics")
        self.page.get_by_role("button", name="Копировать JSON", exact=True).click()
        expect(self.page.locator("#copy-status")).to_have_text("JSON скопирован.")
        clipboard = self.page.evaluate("navigator.clipboard.readText()")
        self.assertEqual(json.loads(clipboard), report)
        self.page.get_by_role("button", name="Копировать план JSON").click()
        expect(self.page.locator("#copy-status")).to_have_text("JSON скопирован.")
        self.assertEqual(json.loads(self.page.evaluate("navigator.clipboard.readText()")), report["search_plan"])
        plan = self.page.locator("#plan")
        plan.evaluate("(el) => getSelection().selectAllChildren(el)")
        selected = self.page.evaluate("getSelection().toString()")
        report["search_plan"]["queries"][0]["text"] = "водитель-экспедитор"
        self.page.wait_for_timeout(3200)
        self.assertEqual(self.page.evaluate("getSelection().toString()"), selected)
        self.page.evaluate("getSelection().removeAllRanges()")
        expect(plan).to_contain_text("водитель-экспедитор")
        self.page.evaluate("() => { navigator.clipboard.writeText = () => Promise.reject(new Error('denied')); }")
        self.page.get_by_role("button", name="Копировать JSON", exact=True).click()
        expect(self.page.get_by_role("dialog", name="Копирование JSON")).to_be_visible()
        field = self.page.locator("#copy-text")
        self.assertEqual(json.loads(field.input_value()), report)
        self.assertTrue(field.evaluate("(el) => el.selectionStart === 0 && el.selectionEnd === el.value.length"))

    def test_idle_progress_backs_off_and_chat_refreshes_immediately(self):
        requests = []
        def progress(route):
            requests.append(time.monotonic())
            route.fulfill(json={"task": None})
        self.page.route("**/api/search-progress", progress)
        self.page.reload()
        expect(self.page.locator("#message")).to_be_enabled()
        self.page.wait_for_timeout(2300)
        self.assertEqual(len(requests), 1)
        self.fake.responses += [intent(), answer("Диалог доступен.")]
        self.page.locator("#message").fill("Привет")
        self.page.get_by_role("button", name="Отправить сообщение").click()
        expect(self.page.locator("#messages")).to_contain_text("Диалог доступен.")
        self.page.wait_for_timeout(100)
        self.assertEqual(len(requests), 2)

    def test_create_profile_and_refresh_restore_state(self):
        self.screenshot("desktop-empty.png")
        args = {"profession":"Аналитик"}
        self.fake.responses += [intent([("create_profile",args)]),calls(("c1","create_profile",args)),answer("Профиль готов.")]
        self.page.locator("#message").fill("создай профиль аналитика")
        self.page.get_by_role("button",name="Отправить сообщение").click()
        expect(self.page.locator("#context-title")).to_have_text("Аналитик")
        expect(self.page.locator("#messages .message")).to_have_count(2)
        expect(self.page.locator("#profiles .profile-name")).to_have_text("Аналитик")
        self.page.reload()
        expect(self.page.locator("#context-title")).to_have_text("Аналитик")
        expect(self.page.locator("#messages .message")).to_have_count(2)
        self.screenshot("desktop-chat.png")

    def test_mobile_keyboard_and_untrusted_content(self):
        self.page.set_viewport_size({"width":390,"height":844})
        self.page.get_by_role("button",name="Обсудить направление").click()
        expect(self.page.locator("#message")).to_have_value("Помоги разобраться, какая работа мне подойдёт")
        self.page.locator("#message").fill("Вопрос")
        self.page.locator("#message").press("Shift+Enter")
        self.page.locator("#message").press("End")
        self.page.locator("#message").type("вторая строка")
        expect(self.page.locator("#message")).to_have_value("Вопрос\nвторая строка")
        text = '<img src=x onerror="window.__xss=true">'
        self.fake.responses += [intent(),answer(text)]
        self.page.locator("#message").press("Enter")
        expect(self.page.locator(".assistant .message-content")).to_have_text(text)
        self.assertEqual(self.page.locator("#messages img").count(),0)
        self.assertFalse(self.page.evaluate("Boolean(window.__xss)"))
        self.assertTrue(self.page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        self.screenshot("mobile-chat.png")

    def test_network_failure_preserves_input_and_offers_history_refresh(self):
        self.page.route("**/api/chat",lambda route:route.abort())
        self.page.locator("#message").fill("Сообщение")
        self.page.get_by_role("button",name="Отправить сообщение").click()
        expect(self.page.locator("#error")).to_be_visible()
        expect(self.page.locator("#message")).to_have_value("Сообщение")
        expect(self.page.locator("#message")).to_be_enabled()
        self.assertEqual(self.fake.requests,[])
        self.page.get_by_role("button",name="Обновить историю").click()
        expect(self.page.locator("#error")).to_be_hidden()

    def test_readable_confirmation_accepts_plain_yes_without_model_regeneration(self):
        args = {"profession":"Системный аналитик","profile_data":{"competencies":["SQL","REST API"],"experience":[{"domain":"API","years":1.42}]}}
        self.fake.responses += [intent(),calls(("p1","create_profile",args)),answer("Создать профиль?")]
        self.page.locator("#message").fill("Обсудим мою профессию")
        self.page.get_by_role("button",name="Отправить сообщение").click()
        last = self.page.locator(".assistant .message-content").last
        expect(last).to_contain_text("Подтверждаете?")
        expect(last).to_contain_text("Навыки: SQL; REST API")
        expect(last).not_to_contain_text("profile_data")
        expect(last).not_to_contain_text("{")
        self.fake.responses.clear()
        before = len(self.fake.requests)
        self.page.locator("#message").fill("да")
        self.page.get_by_role("button",name="Отправить сообщение").click()
        expect(self.page.locator("#context-title")).to_have_text("Системный аналитик")
        expect(self.page.locator(".assistant .message-content").last).to_contain_text("Создан профиль")
        expect(self.page.locator(".assistant .message-content").last).not_to_contain_text("Подтверждаете?")
        self.assertEqual(len(self.fake.requests),before)

    def test_hh_parser_uses_full_description_and_safe_vacancy_links(self):
        from jobradar.sources.hh import extract, vacancy_links, challenge

        self.page.set_content('''<h1 data-qa="vacancy-title">Аналитик</h1>
          <div data-qa="vacancy-company-name">Компания</div><div data-qa="vacancy-salary">от 200 000 ₽</div>
          <div data-qa="vacancy-description">SQL<br>SQL<br>PostgreSQL</div>
          <a href="https://hh.ru/vacancy/123?from=search">Вакансия</a>
          <a href="https://evilhh.ru/vacancy/666">Чужая ссылка</a>''')
        vacancy = extract(self.page,"123")
        self.assertIn("от 200 000 ₽",vacancy.description)
        self.assertEqual(vacancy.description.count("SQL"),3)
        self.assertEqual(vacancy_links(self.page),["123"])
        self.assertFalse(challenge(self.page))
        self.page.set_content('<input name="captcha">')
        self.assertTrue(challenge(self.page))

    def test_search_status_and_results_arrive_through_stream(self):
        from jobradar.search.service import SearchService
        from test_search_stream import CombinedClient
        from test_search import FixtureSource, raw

        service = next(iter(self.app.extensions["jobradar_orchestrators"].values()))
        service.agent.manager.create_profile("Аналитик",authorized=True)
        combined = CombinedClient()
        combined.dialogue.responses += [intent([("search_vacancies",{})],evidence="Найди"),calls(("s1","search_vacancies",{})),answer("Готово")]
        service.agent.client = combined
        released = threading.Event()
        class DelayedSource(FixtureSource):
            def search(inner,query,**kwargs):
                released.wait(5)
                yield from super().search(query,**kwargs)
        registry = service.agent.dispatcher.registry
        for name in ("search_vacancies","get_search_results","get_vacancy_details"):
            registry.handlers.pop(name)
        SearchService(self.db,load_settings(ROOT/"config/v0.1.json"),combined,{"hh":DelayedSource([raw()])}).register(registry,background=False)
        self.page.locator("#message").fill("Найди одну вакансию")
        self.page.get_by_role("button",name="Отправить сообщение").click()
        try:
            expect(self.page.locator("#search-progress-label")).to_have_text("Поиск #1 выполняется.")
        finally:
            released.set()
        expect(self.page.locator("#messages")).to_contain_text("найдено 1, оценено 1")
        expect(self.page.locator('#messages a[href="https://hh.ru/vacancy/100"]')).to_be_visible()
        self.screenshot("desktop-search.png")

    def test_hh_jsonld_and_delayed_description_fallback(self):
        from jobradar.sources.hh import extract, HHAdapter
        adapter = HHAdapter(load_settings(ROOT/"config/v0.1.json"))
        self.page.set_content('<h1>Аналитик</h1><script type="application/ld+json">{"@type":"WebSite"}</script>')
        self.page.evaluate("setTimeout(() => {const el=document.createElement('div'); el.className='vacancy-description'; el.innerText='SQL\\nSQL\\nREST API'; document.body.append(el);}, 150)")
        adapter._wait_content(self.page,time.monotonic()+5)
        self.assertEqual(extract(self.page,"1").description.count("SQL"),2)
        payload = {"@context":"https://schema.org","@graph":[{"@type":"JobPosting","title":"Системный аналитик",
                   "hiringOrganization":{"name":"Компания"},"description":"<p>SQL</p><p>REST API &amp; JSON</p>"}]}
        self.page.set_content('<script type="application/ld+json">'+json.dumps(payload)+'</script>')
        adapter._wait_content(self.page,time.monotonic()+5)
        vacancy = extract(self.page,"2")
        self.assertEqual(vacancy.title,"Системный аналитик")
        self.assertIn("REST API & JSON",vacancy.description)

    def test_hh_keeps_the_work_city_as_source_data(self):
        from jobradar.sources.hh import extract

        posting = {"@type": "JobPosting",
                   "hiringOrganization": {"address": {"addressLocality": "Москва"}},
                   "jobLocation": {"@type": "Place", "address": {"addressLocality": "Минск"}}}
        prefix = '<h1>Водитель-курьер</h1><div data-qa="vacancy-description">Партнёр из Москвы</div>'
        cases = [
            ('<script type="application/ld+json">' + json.dumps(posting) + '</script>', ("Минск",)),
            ('<div data-qa="vacancy-view-location"><span itemprop="addressLocality">Минск</span></div>', ("Минск",)),
            ('<div data-qa="vacancy-view-raw-address">Минск, улица Примерная</div>', ("Минск",)),
            ('<div data-qa="vacancy-view-location">Минская область</div>', None),
        ]
        posting["jobLocation"] = [{"address": {"addressLocality": "Минск"}}, {"address": {"addressRegion": "Минская область"}}]
        cases.append(('<script type="application/ld+json">' + json.dumps(posting) + '</script>', ()))
        for html, expected in cases:
            with self.subTest(expected=expected):
                self.page.set_content(prefix + html)
                item = extract(self.page, "123")
                self.assertEqual(item.work_cities, expected)
                self.assertIn("Партнёр из Москвы", item.description)

    def test_publication_date_jsonld_offsets_fallbacks_and_diagnostics_panel(self):
        from jobradar.sources.hh import extract
        from jobradar.profiles import ProfileManager
        from jobradar.search.service import SearchService
        from jobradar.events import collect
        from dataclasses import replace
        from datetime import datetime, timezone, timedelta
        from test_search import FixtureLLM, FixtureSource, raw
        template = '<h1>Аналитик</h1><div data-qa="vacancy-description">SQL</div>'
        for date,expected in [('2026-03-01T01:00:00+03:00','2026-02-28T22:00:00+00:00'),
                              ('2026-03-01','2026-02-28T21:00:00+00:00'),('bad',None)]:
            payload={'@graph':[{'@type':['JobPosting'],'datePosted':date}]}
            self.page.set_content(template+'<script type="application/ld+json">'+json.dumps(payload)+'</script>')
            self.assertEqual(extract(self.page,'123').published_at,expected)
        self.page.set_content(template+'<meta itemprop="datePosted" content="2026-03-01T01:00:00Z">')
        self.assertEqual(extract(self.page,'123').published_at,'2026-03-01T01:00:00+00:00')
        self.page.set_content(template+'<time data-qa="vacancy-publication-date" datetime="2026-03-01"></time>')
        self.assertEqual(extract(self.page,'123').published_at,'2026-02-28T21:00:00+00:00')
        self.page.set_content(template+'<meta itemprop="dateModified" content="2026-03-01">')
        self.assertIsNone(extract(self.page,'123').published_at)
        # Same session as the UI; render actual diagnostic data through Flask.
        with self.db.connection() as db:
            session_id=db.execute('select id from user_sessions order by id desc limit 1').fetchone()[0]
        manager=ProfileManager(self.db,1,session_id);manager.create_profile('Аналитик',authorized=True)
        old=(datetime.now(timezone.utc)-timedelta(days=60)).isoformat()
        service=SearchService(self.db,load_settings(ROOT/'config/v0.2.json'),FixtureLLM(),{'hh':FixtureSource([replace(raw('100'),published_at=old),raw('101')])})
        report=collect(service.search(manager,{},manager.get_state()))
        self.page.goto(f'http://127.0.0.1:{self.server.server_port}/diagnostics')
        expect(self.page.locator('#summary')).to_contain_text('30 календарных дней')
        expect(self.page.locator('#summary')).to_contain_text('источник: конфигурация')
        expect(self.page.locator('#summary')).to_contain_text('Исключено по возрасту: 1')
        expect(self.page.locator('#summary')).to_contain_text('Дата публикации неизвестна: 1')

    def test_geography_panel_shows_active_context_proposal_and_applied_regions(self):
        from jobradar.profiles import ProfileManager
        from jobradar.search.service import SearchService
        from jobradar.events import collect
        from test_search import FixtureLLM, FixtureSource, raw
        with self.db.connection() as db:
            session_id=db.execute('select id from user_sessions order by id desc limit 1').fetchone()[0]
        manager=ProfileManager(self.db,1,session_id)
        manager.create_profile('Системный аналитик',authorized=True)
        manager.update_context({'locations':['Россия']},authorized=True)
        client=FixtureLLM();original=client.complete
        def proposal(messages,**kwargs):
            result=original(messages,**kwargs)
            if 'планирования' in messages[0]['content']:
                data=json.loads(result['content']);data['search_queries']['queries'][0]['areas']=['Казахстан']
                result['content']=json.dumps(data)
            return result
        client.complete=proposal
        service=SearchService(self.db,load_settings(ROOT/'config/v0.2.json'),client,{'hh':FixtureSource([raw('1')])})
        report=collect(service.search(manager,{'request':'давай снова поищем вакансии системного аналитика'},manager.get_state()))
        self.page.goto(f'http://127.0.0.1:{self.server.server_port}/diagnostics')
        expect(self.page.locator('#context')).to_contain_text('Системный аналитик')
        expect(self.page.locator('#context')).to_contain_text('сохранённая география: Россия')
        expect(self.page.locator('#summary')).to_contain_text('Казахстан')
        expect(self.page.locator('#plan')).to_contain_text('Россия')
        expect(self.page.locator('#plan')).not_to_contain_text('Казахстан')
        with self.page.expect_download() as info:
            self.page.locator('#export').click()
        payload=json.loads(Path(info.value.path()).read_text())
        self.assertEqual(payload['task_id'],report['task_id'])
        self.assertEqual(payload['active_context']['saved_locations'],['Россия'])
        self.assertEqual(payload['diagnostics']['context_at_start']['context_id'],manager.get_state()['active_context_id'])

    def test_hh_preserves_format_filter_and_deduplicates_across_queries(self):
        from urllib.parse import parse_qs,urlparse
        from jobradar.sources.hh import HHAdapter
        from jobradar.sources.base import RawVacancy,SourceEvent
        adapter=HHAdapter(load_settings(ROOT/"config/v0.1.json"))
        requests=[]
        def site(route):
            query=parse_qs(urlparse(route.request.url).query)
            if "/search/" in route.request.url:
                requests.append(query)
                if query.get("page")==["0"]:
                    ids=["10","11"] if query.get("text")==["first"] else ["11","12"]
                    body="".join(f'<a href="https://hh.ru/vacancy/{vid}">{vid}</a>' for vid in ids)
                else:
                    body='<div data-qa="vacancy-serp__no-vacancies">Empty</div>'
            else:
                body='<h1>Analyst</h1><div data-qa="vacancy-description">SQL</div>'
            route.fulfill(content_type="text/html; charset=utf-8",body=body)
        self.context.route("https://hh.ru/**",site)
        @contextmanager
        def browser_context():
            yield self.context
        seen=set()
        with patch.object(adapter,"_browser",browser_context):
            first=list(adapter.search({"text":"first","areas":["Москва"],"filters":{"work_formats":["remote"]}},limit=2,deadline=time.monotonic()+10,seen=seen))
            second=list(adapter.search({"text":"second","areas":["Москва"],"filters":{"work_formats":["remote"]}},limit=1,deadline=time.monotonic()+10,seen=seen))
        self.assertEqual([v.external_id for v in first+second if isinstance(v,RawVacancy)],["10","11","12"])
        self.assertTrue(any(isinstance(v,SourceEvent) and v.kind=="source_duplicate" for v in second))
        self.assertEqual(len(seen),3)
        self.assertTrue(all(q["area"]==["1"] and q["work_format"]==["REMOTE"] for q in requests))

    def test_partial_selection_is_available_outside_chat_before_end_without_duplicates(self):
        from jobradar.search.service import SearchService
        from test_search_stream import CombinedClient
        from test_search import FixtureSource,raw
        service=next(iter(self.app.extensions["jobradar_orchestrators"].values()))
        service.agent.manager.create_profile("Аналитик",authorized=True)
        combined=CombinedClient()
        combined.dialogue.responses += [intent([("search_vacancies",{})],evidence="Найди"),calls(("s1","search_vacancies",{})),answer("https://hh.ru/vacancy/100 https://hh.ru/vacancy/100")]
        service.agent.client=combined
        released=threading.Event()
        class PausedSource(FixtureSource):
            def search(inner,query,**kwargs):
                yield from super().search(query,**kwargs)
                released.wait(5)
                yield raw("100")
        registry=service.agent.dispatcher.registry
        for name in ("search_vacancies","get_search_results","get_vacancy_details"):
            registry.handlers.pop(name)
        SearchService(self.db,load_settings(ROOT/"config/v0.1.json"),combined,{"hh":PausedSource([raw(str(i)) for i in range(100,110)])}).register(registry,background=False)
        self.page.locator("#message").fill("Найди вакансии")
        self.page.get_by_role("button",name="Отправить сообщение").click()
        try:
            self.page.get_by_role("button", name="Результаты последнего поиска").click()
            expect(self.page.locator('#search-results a[href="https://hh.ru/vacancy/100"]')).to_have_count(1)
            expect(self.page.locator('#messages a[href="https://hh.ru/vacancy/100"]')).to_have_count(0)
            self.page.get_by_role("button", name="Закрыть").click()
        finally:
            released.set()
        expect(self.page.locator("#message")).to_be_enabled()
        expect(self.page.locator('#messages a[href="https://hh.ru/vacancy/100"]')).to_have_count(1)

    def test_hh_manual_challenge_emits_status_and_resumes_after_user_action(self):
        from jobradar.sources.hh import HHAdapter
        from jobradar.events import collect
        adapter = HHAdapter(load_settings(ROOT/"config/v0.1.json"))
        cleared = False
        def site(route):
            route.fulfill(body='<h1>HH fixture</h1>' + ('' if cleared else '<input name="captcha">'),content_type="text/html")
        self.page.route("https://hh.ru/**",site)
        iterator = adapter._navigate(self.page,"https://hh.ru/search/vacancy",time.monotonic()+5)
        event = next(iterator)
        self.assertEqual((event.kind,event.code),("source_action_required","CAPTCHA"))
        # Simulate a person completing a fixture, never solve a real CAPTCHA.
        cleared = True
        self.page.locator('input[name="captcha"]').evaluate("el => el.remove()")
        self.assertEqual(next(iterator).kind,"source_resumed")
        self.assertEqual(collect(iterator).status,200)

    def test_hh_region_is_resolved_from_visible_controls_without_api(self):
        from jobradar.sources.hh import HHAdapter
        from jobradar.events import collect
        adapter = HHAdapter(load_settings(ROOT/"config/v0.1.json"))
        requests = []
        def site(route):
            requests.append(route.request.url)
            route.fulfill(content_type="text/html; charset=utf-8",body='''<button data-qa="advanced-search-region-selectFromList" onclick="document.getElementById('regions').hidden=false">Регион</button>
            <div id="regions" role="dialog" hidden><input type="text" aria-label="Поиск региона"><label><input type="checkbox" value="104">Челябинск</label></div>''')
        self.context.route("https://hh.ru/**",site)
        area = collect(adapter._area(self.context,"Челябинск",time.monotonic()+5))
        self.assertEqual(area,"104")
        self.assertEqual(requests,["https://hh.ru/search/vacancy/advanced"])

    def test_hh_search_continues_after_unreadable_detail_page(self):
        from jobradar.sources.hh import HHAdapter
        from jobradar.sources.base import RawVacancy, SourceEvent
        settings = load_settings(ROOT/"config/v0.1.json")
        settings.values["source"]["content_timeout_seconds"] = 1
        adapter = HHAdapter(settings)
        def site(route):
            path = route.request.url
            body = ('<a href="https://hh.ru/vacancy/10">1</a><a href="https://hh.ru/vacancy/11">2</a>' if "/search/" in path else
                    '<h1>Analyst</h1>' + ('<div data-qa="vacancy-description">SQL and REST API</div>' if path.endswith("/11") else ''))
            route.fulfill(content_type="text/html; charset=utf-8",body=body)
        self.context.route("https://hh.ru/**",site)
        @contextmanager
        def browser_context():
            yield self.context
        with patch.object(adapter,"_browser",browser_context):
            items = list(adapter.search({"text":"analyst"},limit=2,deadline=time.monotonic()+10))
        discovered=[item for item in items if isinstance(item,SourceEvent) and item.kind == "source_discovered"]
        self.assertEqual(len(discovered),2)
        items=[item for item in items if not isinstance(item,SourceEvent) or item.kind != "source_discovered"]
        self.assertEqual(len(items),2)
        self.assertIsInstance(items[0],SourceEvent)
        self.assertEqual(items[0].code,"VACANCY_UNREADABLE")
        self.assertIsInstance(items[1],RawVacancy)
        self.assertEqual(items[1].external_id,"11")

    def test_unassessed_diagnostics_are_separate_and_safe_to_render(self):
        from jobradar.search.service import SearchService
        from test_search import FixtureSource, raw
        from test_search_stream import CombinedClient
        service = next(iter(self.app.extensions["jobradar_orchestrators"].values()))
        service.agent.manager.create_profile("Аналитик",authorized=True)
        combined = CombinedClient()
        combined.dialogue.responses += [intent([("search_vacancies",{})],evidence="Найди"),calls(("s1","search_vacancies",{})),answer("Готово")]
        original = combined.complete
        def invalid(messages,**kwargs):
            response = original(messages,**kwargs)
            try: data = json.loads(messages[1]["content"]).get("input",{})
            except (ValueError,TypeError): data = {}
            if data.get("mode") == "extract_and_assess":
                result = json.loads(response["content"]); result["assessment"]["reasoning"] = 0
                result["card"]["summary"] = '<img src=x onerror="window.__diagnosticXSS=true">'
                response["content"] = json.dumps(result)
            return response
        combined.complete = invalid
        service.agent.client = combined
        registry = service.agent.dispatcher.registry
        for name in ("search_vacancies","get_search_results","get_vacancy_details"):
            registry.handlers.pop(name)
        SearchService(self.db,load_settings(ROOT/"config/v0.1.json"),combined,{"hh":FixtureSource([raw()])}).register(registry,background=False)
        self.page.locator("#message").fill("Найди вакансию")
        self.page.get_by_role("button",name="Отправить сообщение").click()
        expect(self.page.locator("#messages")).to_contain_text("найдено 1, оценено 0")
        expect(self.page.locator("#messages")).not_to_contain_text("LLM_SCHEMA_INVALID")
        expect(self.page.locator("#messages")).not_to_contain_text("/assessment/reasoning")
        expect(self.page.get_by_role("link",name="Открыть диагностику поисков")).to_be_visible()
        self.page.goto(f"http://127.0.0.1:{self.server.server_port}/diagnostics")
        expect(self.page.locator("#summary")).to_contain_text("Поиск #1")
        expect(self.page.locator("#issues")).to_contain_text("LLM_SCHEMA_INVALID")
        expect(self.page.locator("#issues")).to_contain_text("/assessment/reasoning")
        expect(self.page.locator("#calls details").filter(has=self.page.locator("summary",has_text="vacancy_analyzer")).first).to_be_visible()
        self.assertEqual(self.page.locator("#calls img").count(),0)
        self.assertFalse(self.page.evaluate("Boolean(window.__diagnosticXSS)"))
        with self.page.expect_download() as download:
            self.page.get_by_role("button",name="Скачать диагностический JSON").click()
        destination=Path(self.temp.name)/"diagnostic-export.json"
        download.value.save_as(destination)
        exported=json.loads(destination.read_text())
        self.assertEqual(exported["task_id"],1)
        self.assertTrue(any(call["status"] == "error" for call in exported["diagnostics"]["llm_calls"]))
        self.assertFalse(any("response" in call or "request" in call for call in exported["diagnostics"]["llm_calls"]))


    def test_suitability_categories_in_stream_and_final_results(self):
        from dataclasses import replace
        from jobradar.search.service import SearchService
        from jobradar.storage import vacancies
        from test_search_stream import CombinedClient
        from test_search import FixtureSource, raw
        service=next(iter(self.app.extensions['jobradar_orchestrators'].values()))
        manager=service.agent.manager
        manager.create_profile('Аналитик',authorized=True)
        state=manager.get_state()
        with self.db.transaction() as db:
            for i,(title,category) in enumerate([('Основная вакансия','Перспективная'),
                    ('Требует уточнения','Неопределённая'),('Скрытая вакансия','Не подходит')]):
                vid=vacancies.upsert_raw(db,replace(raw(str(i)),title=title))
                vacancies.save_card_bundle(db,vacancies.get_raw(db,vid),{'structured_data':{'version':1}},[],
                    {'decision':category,'reasoning':'Объяснение','relevance_score':i},state,1)
        combined=CombinedClient()
        combined.dialogue.responses += [intent([('search_vacancies',{})],evidence='Найди'),calls(('s1','search_vacancies',{})),answer('Готово')]
        service.agent.client=combined
        release=threading.Event()
        class DelayedSource(FixtureSource):
            def search(inner,query,**kwargs):
                release.wait(10)
                yield from super().search(query,**kwargs)
        registry=service.agent.dispatcher.registry
        for name in ('search_vacancies','get_search_results','get_vacancy_details'):registry.handlers.pop(name)
        SearchService(self.db,load_settings(ROOT/'config/v0.2.json'),combined,{'hh':DelayedSource([])}).register(registry,background=False)
        self.page.locator('#message').fill('Найди вакансии')
        self.page.get_by_role('button',name='Отправить сообщение').click()
        try:
            self.page.get_by_role("button", name="Результаты последнего поиска").click()
            preview=self.page.locator('#search-results')
            expect(preview).to_contain_text('Основная вакансия — Перспективная')
            expect(preview).to_contain_text('Неопределённые — требуют уточнения, в цель не засчитаны')
            expect(preview).to_contain_text('Требует уточнения')
            expect(preview).not_to_contain_text('Скрытая вакансия')
            expect(self.page.locator('#conversation')).not_to_contain_text('Основная вакансия')
            self.page.get_by_role("button", name="Закрыть").click()
        finally:release.set()
        expect(self.page.locator('#messages')).to_contain_text('В цель засчитано: 1')
        expect(self.page.locator('#messages')).to_contain_text('Неопределённые — требуют уточнения')
        expect(self.page.locator('#search-panel')).to_be_hidden()
        expect(self.page.locator('#messages')).not_to_contain_text('Скрытая вакансия')
        self.page.goto(f'http://127.0.0.1:{self.server.server_port}/diagnostics')
        expect(self.page.locator('#summary')).to_contain_text('Категории пригодности')
        expect(self.page.locator('#summary')).to_contain_text('Не подходит')


    def test_background_search_keeps_chat_available_and_restores_progress_after_reload(self):
        from jobradar.search.service import SearchService
        from test_search_stream import CombinedClient
        from test_search import FixtureSource, raw
        service=next(iter(self.app.extensions['jobradar_orchestrators'].values()))
        service.agent.manager.create_profile('Аналитик',authorized=True)
        combined=CombinedClient();original=combined.complete
        entered,release=threading.Event(),threading.Event()
        def complete(messages,**kwargs):
            try:data=json.loads(messages[1]['content']).get('input',{})
            except (ValueError,IndexError):data={}
            if data.get('mode')=='extract_and_assess':
                entered.set();release.wait(10)
            return original(messages,**kwargs)
        combined.complete=complete
        combined.dialogue.responses += [intent([('search_vacancies',{})],evidence='Найди'),calls(('s1','search_vacancies',{})),answer('Готово')]
        service.agent.client=combined
        registry=service.agent.dispatcher.registry
        for name in ('search_vacancies','get_search_results','get_vacancy_details'):registry.handlers.pop(name)
        search=SearchService(self.db,load_settings(ROOT/'config/v0.2.json'),combined,{'hh':FixtureSource([raw(str(i)) for i in range(3)])})
        search.register(registry)
        try:
            self.page.locator('#message').fill('Найди вакансии')
            self.page.get_by_role('button',name='Отправить сообщение').click()
            expect(self.page.locator('#messages')).to_contain_text('запущен в фоне')
            self.assertTrue(entered.wait(5))
            expect(self.page.locator('#message')).to_be_enabled()
            expect(self.page.locator('#search-progress-label')).to_have_text('Поиск #1 выполняется.')
            combined.dialogue.responses += [intent(),answer('Можно обсуждать условия.')]
            self.page.locator('#message').fill('Обсудим условия')
            self.page.get_by_role('button',name='Отправить сообщение').click()
            expect(self.page.locator('#messages')).to_contain_text('Можно обсуждать условия.')
            self.page.reload()
            expect(self.page.locator('#message')).to_be_enabled()
            expect(self.page.locator('#search-progress-label')).to_have_text('Поиск #1 выполняется.')
            self.page.get_by_role("button", name="Результаты последнего поиска").click()
            release.set()
            expect(self.page.locator('#search-results')).to_contain_text('В цель засчитано: 3')
            self.page.get_by_role("button", name="Закрыть").click()
            expect(self.page.locator('#search-progress-label')).to_be_hidden()
        finally:
            release.set()
            with search.background.guard:threads=list(search.background.threads.values())
            for thread in threads:thread.join(12)


    def test_stop_button_remains_available_during_a_slow_dialogue_and_analysis(self):
        from jobradar.search.service import SearchService
        from test_search_stream import CombinedClient
        from test_search import FixtureSource, raw
        service=next(iter(self.app.extensions['jobradar_orchestrators'].values()))
        service.agent.manager.create_profile('Аналитик',authorized=True)
        combined=CombinedClient();original=combined.complete
        analysis_entered,analysis_release=threading.Event(),threading.Event()
        dialogue_entered,dialogue_release=threading.Event(),threading.Event()
        def complete(messages,**kwargs):
            try:payload=json.loads(messages[1]['content'])
            except (ValueError,IndexError):payload={}
            if payload.get('input',{}).get('mode')=='extract_and_assess':
                analysis_entered.set();analysis_release.wait(10)
            if payload.get('user_message')=='Обсудим профиль':
                dialogue_entered.set();dialogue_release.wait(10)
            return original(messages,**kwargs)
        combined.complete=complete
        combined.dialogue.responses += [intent([('search_vacancies',{})],evidence='Найди'),calls(('s1','search_vacancies',{})),answer('Готово'),intent(),answer('Можно обсуждать профиль.')]
        service.agent.client=combined
        registry=service.agent.dispatcher.registry
        for name in ('search_vacancies','get_search_results','get_vacancy_details'):registry.handlers.pop(name)
        search=SearchService(self.db,load_settings(ROOT/'config/v0.2.json'),combined,{'hh':FixtureSource([raw(str(i)) for i in range(3)])})
        search.register(registry)
        try:
            self.page.locator('#message').fill('Найди вакансии')
            self.page.get_by_role('button',name='Отправить сообщение').click()
            expect(self.page.locator('#messages')).to_contain_text('запущен в фоне')
            self.assertTrue(analysis_entered.wait(5))
            expect(self.page.locator('#stop-search')).to_be_enabled()
            self.page.locator('#conversation').evaluate('(el) => {el.scrollTop = 0}')
            expect(self.page.locator('#stop-search')).to_be_in_viewport()
            self.page.locator('#message').fill('Обсудим профиль')
            self.page.get_by_role('button',name='Отправить сообщение').click()
            self.assertTrue(dialogue_entered.wait(5))
            expect(self.page.locator('#message')).to_be_disabled()
            self.page.locator('#stop-search').click()
            expect(self.page.locator('#search-control-status')).to_contain_text('Остановка поиска #1 принята')
            expect(self.page.locator('#search-progress-label')).to_contain_text('остановка принята')
            self.assertFalse(analysis_release.is_set());self.assertFalse(dialogue_release.is_set())
            analysis_release.set()
            expect(self.page.locator('#search-control-status')).to_have_text('Поиск #1 остановлен.')
            expect(self.page.locator('#search-progress-label')).to_be_hidden()
            self.page.get_by_role("button", name="Результаты последнего поиска").click()
            expect(self.page.locator('#search-results')).to_contain_text('Сохранённые результаты доступны')
            self.page.get_by_role("button", name="Закрыть").click()
            dialogue_release.set()
            expect(self.page.locator('#messages')).to_contain_text('Можно обсуждать профиль.')
            self.page.locator('#message').fill('Прекрати поиск')
            self.page.get_by_role('button',name='Отправить сообщение').click()
            expect(self.page.locator('#search-control-status')).to_contain_text('Активного поиска нет')
            self.assertEqual(combined.count('extract_and_assess'),1)
        finally:
            analysis_release.set();dialogue_release.set()
            with search.background.guard:threads=list(search.background.threads.values())
            for thread in threads:thread.join(12)


    def test_context_reset_archive_restore_are_confirmed_and_sqlite_based(self):
        service=next(iter(self.app.extensions['jobradar_orchestrators'].values()))
        manager=service.agent.manager
        manager.create_profile('Аналитик',authorized=True)
        manager.update_context({'locations':['Россия'],'salary':{'min':180000,'currency':'RUB'}},authorized=True)
        identifier=manager.get_state()['active_context_id'];args={'context_id':identifier}
        self.page.reload()
        def submit(text,responses=()):
            self.fake.responses += list(responses)
            self.page.locator('#message').fill(text)
            self.page.get_by_role('button',name='Отправить сообщение').click()
            expect(self.page.locator('#message')).to_be_enabled()
        submit('Сбрось критерии',[intent([('reset_context',args)],evidence='Сбрось'),calls(('c1','reset_context',args)),answer('Сброс выполнен')])
        expect(self.page.locator('#messages')).to_contain_text('Подтверждаете?')
        expect(self.page.locator('#messages')).to_contain_text('180 000')
        self.assertEqual(manager.get_state()['context']['criteria']['salary']['min'],180000)
        submit('Нет, оставь',[intent(same=False),answer('Оставляем критерии.')])
        self.assertEqual(manager.get_state()['context']['criteria']['salary']['min'],180000)
        submit('Архивируй контекст',[intent([('archive_context',args)],evidence='Архивируй'),calls(('c2','archive_context',args)),answer('готово')])
        expect(self.page.locator('#messages')).to_contain_text('Все сессии, где он активен, перейдут в общий диалог')
        submit('да')
        expect(self.page.locator('#context-title')).to_have_text('Общий диалог')
        self.assertEqual(manager.get_context(identifier)['status'],'archived')
        submit('Покажи архивные контексты',[intent(),calls(('r1','list_contexts',{'status':'archived','all_profiles':True})),answer('Архива нет')])
        expect(self.page.locator('#messages')).to_contain_text('в архиве')
        expect(self.page.locator('#messages')).not_to_contain_text('Архива нет')
        submit('Восстанови контекст',[intent([('restore_context',args)],evidence='Восстанови'),calls(('c3','restore_context',args)),answer('Переключил')])
        expect(self.page.locator('#messages')).to_contain_text('Автоматическое переключение не выполнялось')
        expect(self.page.locator('#context-title')).to_have_text('Общий диалог')
        self.assertEqual(manager.get_context(identifier)['saved_criteria']['salary']['min'],180000)
        submit('Сбрось все критерии',[intent([('reset_context',args)],evidence='Сбрось'),calls(('c4','reset_context',args)),answer('готово')])
        expect(self.page.locator('#messages')).to_contain_text('Подтверждаете?')
        submit('да')
        self.assertEqual(manager.get_context(identifier)['saved_criteria'],{'schema_version':1})


    def test_repeat_recommendation_warns_if_unverified_and_excludes_confirmed_closed(self):
        from datetime import datetime, timedelta, timezone
        from test_search_stream import CombinedClient
        from test_search import FixtureSource, raw
        from jobradar.search.service import SearchService
        from jobradar.sources.base import SourceError
        service=next(iter(self.app.extensions['jobradar_orchestrators'].values()))
        service.agent.manager.create_profile('Аналитик',authorized=True)
        combined=CombinedClient();service.agent.client=combined
        class StatusSource(FixtureSource):
            status='available'
            checks=0
            def check_status(inner,identifier):
                inner.checks+=1
                if isinstance(inner.status,Exception):raise inner.status
                return inner.status
        source=StatusSource([raw('500')])
        registry=service.agent.dispatcher.registry
        for name in ('search_vacancies','get_search_results','get_vacancy_details'):registry.handlers.pop(name)
        search=SearchService(self.db,load_settings(ROOT/'config/v0.2.json'),combined,{'hh':source});search.register(registry)
        def submit():
            combined.dialogue.responses += [intent([('search_vacancies',{})],evidence='Найди'),calls(('s1','search_vacancies',{})),answer('Готово')]
            self.page.locator('#message').fill('Найди вакансии')
            self.page.get_by_role('button',name='Отправить сообщение').click()
            expect(self.page.locator('#message')).to_be_enabled()
        def expire():
            with self.db.transaction() as db:
                db.execute('UPDATE vacancies SET last_checked_at=?,fetched_at=?',((datetime.now(timezone.utc)-timedelta(days=2)).isoformat(),)*2)
        def open_finished(task_id):
            dialog = self.page.get_by_role("dialog", name=f"Результаты поиска #{task_id}")
            self.page.wait_for_function(
                """id => latestTask?.task_id === id && latestTask.status === "completed" """, arg=task_id)
            self.page.get_by_role("button", name="Результаты последнего поиска").click()
            expect(dialog).to_be_visible()
            return dialog
        try:
            submit()
            dialog = open_finished(1)
            expect(dialog).to_contain_text('В цель засчитано: 1')
            dialog.get_by_role("button", name="Закрыть").click()
            source.items=[];source.status=SourceError('CAPTCHA','Тест');expire()
            submit()
            dialog = open_finished(2)
            expect(dialog).to_contain_text('Доступность на HH.ru не подтверждена')
            dialog.get_by_role("button", name="Закрыть").click()
            source.status='closed';expire()
            submit()
            dialog = open_finished(3)
            expect(dialog).to_contain_text('В цель засчитано: 0')
            expect(dialog).not_to_contain_text('https://hh.ru/vacancy/500')
            self.assertEqual(source.checks,2);self.assertEqual(combined.count('extract_and_assess'),1)
        finally:
            with search.background.guard:threads=list(search.background.threads.values())
            for thread in threads:thread.join(12)


    def test_hh_200_archive_banner_is_closed_but_description_quote_is_not(self):
        from jobradar.sources.hh import HHAdapter, extract, confirmed_closed
        from jobradar.sources.base import SourceError
        self.page.goto('about:blank')
        self.page.set_content('<h1>Системный аналитик</h1><h2>Вакансия в архиве</h2><div class="vacancy-description">SQL</div>')
        self.assertTrue(confirmed_closed(self.page))
        with self.assertRaises(SourceError) as error:extract(self.page,'1')
        self.assertEqual(error.exception.code,'VACANCY_CLOSED')
        self.page.set_content('<h1>Системный аналитик</h1><div class="vacancy-description"><h2>Вакансия в архиве</h2>Это цитата. SQL</div>')
        self.assertFalse(confirmed_closed(self.page))
        self.assertIn('SQL',extract(self.page,'1').description)
        self.context.route('https://hh.ru/**',lambda route:route.fulfill(status=200,content_type='text/html; charset=utf-8',body='<h1>Вакансия в архиве</h1>'))
        @contextmanager
        def browser():yield self.context
        adapter=HHAdapter(load_settings(ROOT/'config/v0.2.json'))
        with patch.object(adapter,'_browser',browser):
            self.assertEqual(adapter.controlled_check_status('1',deadline=time.monotonic()+3,before_operation=lambda:None),'closed')



if __name__ == "__main__":
    unittest.main()
