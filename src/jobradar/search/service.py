"""Search coordinator with independently persisted Collector and one LLM consumer."""

import re
import json
import sqlite3
import queue

from jobradar.analysis.modules import SearchPlanner, StructuredLLM, TagResolver, VacancyAnalyzer
from jobradar.analysis.errors import AnalysisError
from jobradar.diagnostics import record
from jobradar.llm.client import LLMError
from jobradar.profiles import ProfileError
from jobradar.sources.base import SourceError, SourceEvent
from jobradar.storage import search as tasks, vacancies, execution
from jobradar.storage.profiles import now
from .budget import SearchStop, TaskBudget
from .filters import hard_mismatch, preliminary_mismatch, candidate_priority
from .locality import city_label, normalize_place, REMOTE
from .trace import TaskTrace, attach_diagnostics, context_snapshot
from .period import resolve_period, date_state, period_label, availability_observed
from .suitability import UNSUITABLE
from .availability import AvailabilityChecks
from .collector import Collector
from .executor import BackgroundSearch, TaskLease

class SearchService:
    def __init__(self, database, settings, client, sources, *, budget_factory=TaskBudget):
        self.database, self.settings, self.client, self.sources = database, settings, client, sources
        self.budget_factory = budget_factory
        self.background = BackgroundSearch(self)

    def register(self, registry, *, background=True):
        registry.register("search_vacancies",self.background.start if background else self.search)
        registry.register("get_search_results",self.get_results)
        registry.register("get_vacancy_details",self.get_details)
        registry.diagnostics_reader = self.diagnostics

    def _valid_state(self, manager, state):
        if manager.get_state() != state:
            raise SearchStop("CONTEXT_CHANGED","Профиль или критерии изменились во время поиска.")

    # Bounded in-memory portion, not a persistent queue or a new business limit.
    BATCH_SIZE = 10

    def reserve(self, manager, arguments, state):
        try:self._valid_state(manager,state)
        except SearchStop:
            raise ProfileError("REVISION_CONFLICT","Контекст изменился; повторите поиск.") from None
        goal = arguments.get("request") or "Поиск: " + state["profile"]["profile_data"]["profession"]
        with self.database.transaction() as db:
            execution.recover(db)
            current=manager._active(db)
            profile=db.execute("SELECT revision FROM user_profiles WHERE id=?",(current["profile_id"],)).fetchone()
            if current["criteria_revision"]!=state["context"]["criteria_revision"] or profile[0]!=state["profile"]["revision"]:
                raise ProfileError("REVISION_CONFLICT","Критерии изменились; повторите поиск.")
            return execution.reserve(db,state,goal,self.settings.values["search"].get("target_count",20))

    def search(self, manager, arguments, state, *, reservation=None):
        task_id,owner=reservation or self.reserve(manager,arguments,state)
        with TaskLease(self.database,task_id,owner) as lease:
            return (yield from self._search(manager,arguments,state,task_id,lease))

    def _search(self, manager, arguments, state, task_id, lease):
        budget = self.budget_factory(self.settings)
        budget.guard = lease.check
        budget.admit = lambda: lease.admit("llm")
        budget.on_consume = lambda calls: lease.progress("analysis",llm_calls=calls)
        request = arguments.get("request")
        limits = self.settings.values["search"]
        target = limits.get("target_count",20)
        trace = TaskTrace(self.database,task_id,self.settings)
        trace.data["context_at_start"] = context_snapshot(state)
        trace.prune()
        structured = StructuredLLM(self.client,self.settings,budget,observer=trace.issue,recorder=trace)
        planner, analyzer, resolver = SearchPlanner(structured), VacancyAnalyzer(structured), TagResolver(self.database,structured)
        period = resolve_period(state["context"]["criteria"],limits,trace.data["started_at"])
        trace.data["publication_period"] = period
        age_excluded, unknown_dates, availability_unknown = set(),set(),set()
        processed, attempted, filtered, deferred = set(), set(), set(), set()
        collector = None
        coverage = {"planned_queries":0,"completed_queries":0,"source_complete":False,
                    "hh_limit_reached":False,"stages_completed":[]}
        trace.data["coverage"] = coverage
        reasons, clarification = [], None
        last_snapshot = None
        last_visible_ids = set()
        availability=AvailabilityChecks(self.database,self.settings,self.sources,lease=lease,budget=budget,trace=trace)
        record("search","task_started",task_id=task_id,context_id=state["active_context_id"])

        def issue(code, message, stage, severity="info"):
            trace.issue({"code":code,"stage":stage,"message":message,"severity":severity})

        def defer(vacancy_id, code, message):
            deferred.add(vacancy_id)
            trace.data["metrics"]["deferred"] = len(deferred)
            reasons.append(code + ": " + message)
            issue(code,message,"deferred")

        def reject(vacancy_id, message, raw):
            filtered.add(vacancy_id)
            trace.data["metrics"]["filtered"] = len(filtered)
            details = {}
            if raw.get("source_work_cities") is not None:
                details = {"details":{"source_work_cities":raw["source_work_cities"]}}
            trace.issue({"code":"PRE_FILTERED","message":message,"stage":"pre_filter","severity":"info",**details})

        def process(vacancy_id):
            budget.check(); self._valid_state(manager,state)
            with self.database.connection() as db:
                raw = vacancies.get_raw(db,vacancy_id)
                card = vacancies.get_card(db,vacancy_id)
                assessment = vacancies.get_assessment(db,state["active_context_id"],vacancy_id)
                tags = vacancies.get_tags(db,vacancy_id)
            key = (vacancy_id,raw["content_hash"],analyzer.VERSION,raw["status"],raw["published_at"],raw["source_work_cities"])
            if key in attempted:
                trace.count("duplicate_skipped")
                return
            attempted.add(key)
            processed.discard(vacancy_id); filtered.discard(vacancy_id); deferred.discard(vacancy_id)
            current = vacancies.card_current(raw,card,analyzer.VERSION)
            age_excluded.discard(vacancy_id); unknown_dates.discard(vacancy_id); availability_unknown.discard(vacancy_id)
            age_state = date_state(raw,period)
            if age_state == "unknown":
                unknown_dates.add(vacancy_id)
            if age_state == "excluded" and raw["status"] not in ("closed","archived"):
                age_excluded.add(vacancy_id)
            if raw["status"] not in ("closed","archived") and not availability_observed(raw,period):
                availability_unknown.add(vacancy_id)
            mismatch = preliminary_mismatch(raw,state["context"]["criteria"],card if current else None,period,state["profile"]["profile_data"].get("profession"))
            if mismatch:
                reject(vacancy_id,mismatch,raw)
                return
            reusable = tasks.assessment_current(raw,card,assessment,state)
            if current and reusable:
                trace.count("cache_hits")
            else:
                if not raw.get("description") and not current:
                    defer(vacancy_id,"SOURCE_INCOMPLETE","Для извлечения карточки нужен полный исходный текст.")
                    return
                if budget.calls >= budget.max_calls:
                    defer(vacancy_id,"LLM_LIMIT","Достигнут предел обращений к модели; сбор исходников продолжается.")
                    return
                if current:
                    trace.count("reassessments")
                    assessment = analyzer.assess(card,tags,state,source_work_cities=raw["source_work_cities"])
                    self._valid_state(manager,state)
                    with self.database.transaction() as db:
                        lease.check_db(db)
                        manager._active(db)
                        self._unchanged_source(db,raw)
                        vacancies.save_assessment(db,vacancy_id,assessment,state)
                else:
                    if trace.data["metrics"]["analysis_attempts"] >= limits["max_new_analyses"]:
                        defer(vacancy_id,"ANALYSIS_LIMIT","Достигнут предел новых анализов; сбор исходников продолжается.")
                        return
                    trace.count("analysis_attempts")
                    result = analyzer.extract(raw,state)
                    mismatch = hard_mismatch(result["card"],state["context"]["criteria"],raw=raw)
                    if mismatch:
                        result["assessment"] = {"decision":UNSUITABLE,"reasoning":mismatch,"relevance_score":None}
                        reject(vacancy_id,mismatch,raw)
                    tags, uncertain = resolver.resolve(result["tags"],allow_llm=not mismatch)
                    if uncertain:
                        result["card"]["structured_data"].setdefault("uncertainties",[]).extend(uncertain)
                    self._valid_state(manager,state)
                    with self.database.transaction() as db:
                        lease.check_db(db)
                        manager._active(db)
                        self._unchanged_source(db,raw)
                        vacancies.save_card_bundle(db,raw,result["card"],tags,result["assessment"],state,analyzer.VERSION)
                    trace.count("analysis_succeeded")
            processed.add(vacancy_id)

        def process_safely(vacancy_id):
            lease.progress("analysis",state="running",vacancy_id=vacancy_id,llm_calls=budget.calls)
            trace.context = {"vacancy_id":vacancy_id}
            try:
                process(vacancy_id)
            except LLMError as exc:
                trace.issue(exc.diagnostic() if isinstance(exc,AnalysisError) else
                            {"code":exc.code,"stage":"vacancy_analysis","message":str(exc),"severity":"error"})
                reasons.append(exc.code + ": " + str(exc))
            except SearchStop as exc:
                if exc.code != "LLM_LIMIT":
                    raise
                defer(vacancy_id,exc.code,str(exc))
            except (ProfileError,sqlite3.Error):
                issue("DATA_ERROR","Не удалось сохранить карточку или оценку.","persistence","error")
                raise
            finally:
                trace.context = {}
                metrics = trace.data["metrics"]
                metrics["analysis_failed"] = metrics["analysis_attempts"] - metrics["analysis_succeeded"]
                metrics["filtered"], metrics["deferred"] = len(filtered),len(deferred)
                metrics.update(age_excluded=len(age_excluded),unknown_publication_date=len(unknown_dates),
                               availability_unconfirmed=len(availability_unknown))
                trace.save()

        def progress():
            if collector:
                trace.data["metrics"].update(collector.metrics)
            with self.database.connection() as db:
                evaluated = tasks.counts(db,task_id,state)["evaluated_count"]
            lease.progress("analysis",state="running",evaluated_count=evaluated,llm_calls=budget.calls,
                           analysis_attempts=trace.data["metrics"]["analysis_attempts"],
                           analysis_succeeded=trace.data["metrics"]["analysis_succeeded"],
                           analysis_failed=trace.data["metrics"]["analysis_failed"],
                           cache_hits=trace.data["metrics"]["cache_hits"],reassessments=trace.data["metrics"]["reassessments"])
            return {"event":"search_progress","data":{"task_id":task_id,"evaluated_count":len(processed),
                     "collected_count":trace.data["metrics"]["hh_discovered"],"saved_count":trace.data["metrics"]["hh_saved"]}}

        def snapshot():
            nonlocal last_snapshot, last_visible_ids
            with self.database.connection() as db:
                result = tasks.results(db,state,task_id,self.settings.values["results"]["default_limit"],availability_ttl=self.settings.values["source"].get("status_check_ttl_seconds",300))
            trace.data["metrics"]["visible_results"] = result["result_count"]
            signature = vacancies.encode([result["vacancies"],result["uncertain_vacancies"]])
            if signature != last_snapshot and (result["vacancies"] or result["uncertain_vacancies"] or last_snapshot is not None):
                last_snapshot = signature
                last_visible_ids = {item["vacancy_id"] for item in result["vacancies"] + result["uncertain_vacancies"]}
                yield {"event":"search_results","data":{"task_id":task_id,"vacancies":result["vacancies"],
                        "result_count":result["result_count"],"uncertain_vacancies":result["uncertain_vacancies"],
                        "uncertain_count":result["uncertain_count"],"replace":True}}

        def process_batch(ids):
            # Save the whole available portion first; route existing cards before
            # raw candidates within a newly collected portion as well.
            with self.database.connection() as db:
                rows = [(vid,vacancies.get_raw(db,vid),vacancies.get_card(db,vid)) for vid in dict.fromkeys(ids)]
            rows.sort(key=lambda item:(not vacancies.card_current(item[1],item[2],analyzer.VERSION),
                                       -candidate_priority(item[1],terms)))
            for vid,raw,card in rows:
                process_safely(vid)
                yield progress()
                yield from snapshot()

        try:
            yield {"event":"search_started","data":{"task_id":task_id,"message":"Поиск запущен"}}
            lease.progress("analysis",state="planning",llm_calls=budget.calls)
            output = planner.plan(state,request,self.sources)
            override = output.get("publication_period")
            period = resolve_period(state["context"]["criteria"],limits,trace.data["started_at"],
                                    {key:override[key] for key in ("unit","value")} if override else None)
            trace.data["publication_period"] = period
            plan = output["search_queries"]
            locations = state["context"]["criteria"].get("locations") or []
            if any(normalize_place(name) not in REMOTE for name in locations) and not any(
                    city_label(name) for name in locations):
                issue("GEOGRAPHY_SCOPE_UNSPECIFIED",
                      "Для строгого сопоставления по конкретному городу сохраните его как «г. Название».",
                      "geography")
            plan["publication_period"] = period
            trace.data["search_plan"] = plan
            coverage["planned_queries"] = len(plan["queries"])
            target = output["target_count"] or target
            with self.database.transaction() as db:
                lease.check_db(db)
                tasks.save_plan(db,task_id,plan)
                db.execute("UPDATE search_tasks SET target_count=? WHERE id=?",(target,task_id))
            terms = list(dict.fromkeys(word for query in plan["queries"] for word in re.findall(r"[\w+#.-]{3,}",query["text"])))
            budget.check()
            # Select cached recommendations only; do not visit the whole saved database.
            with self.database.transaction() as db:
                lease.check_db(db)
                for vid in vacancies.local_candidate_ids(db,terms,current=True,version=analyzer.VERSION):
                    tasks.attach(db,task_id,vid,"database")
                cached=tasks.results(db,state,task_id,self.settings.values["results"]["default_limit"],availability_ttl=self.settings.values["source"].get("status_check_ttl_seconds",300))
            availability.verify([item["vacancy_id"] for item in cached["vacancies"]+cached["uncertain_vacancies"]])
            budget.check()
            collector = Collector(self,manager,task_id,plan["queries"],budget,lease).start()
            for current,stage in ((True,"cards"),(False,"raw")):
                budget.check(); self._valid_state(manager,state)
                with self.database.connection() as db:
                    ids = vacancies.local_candidate_ids(db,terms,current=current,version=analyzer.VERSION)
                trace.count("local_candidates",len(ids))
                for offset in range(0,len(ids),self.BATCH_SIZE):
                    batch = ids[offset:offset+self.BATCH_SIZE]
                    with self.database.transaction() as db:
                        lease.check_db(db)
                        manager._active(db)
                        for vid in batch:
                            tasks.attach(db,task_id,vid,"database")
                    yield from process_batch(batch)
                coverage["stages_completed"].append(stage)
            while not collector.done.is_set() or not collector.items.empty():
                budget.check()
                try:
                    kind,value=collector.items.get(timeout=.1)
                except queue.Empty:
                    yield progress()
                    continue
                if kind=="vacancy":
                    yield from process_batch([value])
                else:
                    if value.kind=="source_warning":
                        reasons.append(value.code + ": " + value.message)
                    trace.issue({"code":value.code,"stage":value.stage,"message":value.message,
                                 "external_id":value.external_id,"url":value.url,
                                 "severity":"error" if value.kind=="source_warning" else "info"})
                    yield {"event":value.kind,"data":{"task_id":task_id,"message":value.message}}
                    yield from snapshot()
            collector.thread.join()
            trace.data["metrics"].update(collector.metrics)
            coverage.update(collector.coverage)
            if collector.error:
                raise collector.error
            coverage["stages_completed"].append("source")
            if coverage["hh_limit_reached"]:
                reasons.append("SOURCE_LIMIT: достигнут предел уникальных обнаружений HH")
            with self.database.connection() as db:
                visible = tasks.results(db,state,task_id,self.settings.values["results"]["default_limit"],availability_ttl=self.settings.values["source"].get("status_check_ttl_seconds",300))["result_count"]
            if visible < target:
                reasons.append("RESULTS_EXHAUSTED: цель по количеству не достигнута")
        except (SearchStop,SourceError) as exc:
            if exc.code in ("LOCATION_CLARIFICATION","PERIOD_CLARIFICATION"):
                clarification = str(exc)
            elif exc.code == "AREA_UNSUPPORTED":
                clarification = "Уточните конкретные страны или города поиска: один из регионов не удалось выбрать на HH.ru."
            reasons.append(exc.code + ": " + str(exc))
            if not (collector and exc is collector.error and collector.failure):
                issue(exc.code,str(exc),"search","info" if exc.code=="USER_CANCELLED" else "error")
        except LLMError as exc:
            reasons.append(exc.code + ": " + str(exc))
            trace.issue(exc.diagnostic() if isinstance(exc,AnalysisError) else
                        {"code":exc.code,"stage":"search","message":str(exc),"severity":"error"})
        except (ProfileError,sqlite3.Error):
            reasons.append("DATA_ERROR: данные изменились или не удалось их сохранить")
            issue("DATA_ERROR","Данные изменились или не удалось сохранить результат.","persistence","error")
        except GeneratorExit:
            # HTTP never closes a background generator. Direct callers still get safe cleanup.
            issue("INTERRUPTED","Исполнитель закрыт до завершения поиска.","search","error")
            raise
        finally:
            if collector:
                collector.close()
                if collector.failure:
                    trace.issue({**collector.failure, "severity": "error"})
                trace.data["metrics"].update(collector.metrics)
                coverage.update(collector.coverage)
        reason = "; ".join(dict.fromkeys(reasons)) or None
        with self.database.connection() as db:
            final_counts = tasks.counts(db,task_id,state)
            saved = final_counts["found_count"]
        useful = bool(processed or saved)
        failed = bool(not useful and reason and not all(item.startswith("RESULTS_EXHAUSTED") for item in reasons))
        # SQLite's completed/non-partial state requires a NULL stop_reason.
        # Retain the target shortfall in the diagnostic trace instead.
        diagnostic_reason = reason
        if not useful and not failed:
            reason = None
        lease.progress("analysis",state="failed" if failed else "completed",evaluated_count=final_counts["evaluated_count"],llm_calls=budget.calls,
                       analysis_attempts=trace.data["metrics"]["analysis_attempts"],
                       analysis_succeeded=trace.data["metrics"]["analysis_succeeded"],
                       analysis_failed=trace.data["metrics"]["analysis_failed"],
                       cache_hits=trace.data["metrics"]["cache_hits"],reassessments=trace.data["metrics"]["reassessments"])
        with self.database.transaction() as db:
            lease.check_db(db)
            execution.finish_owned(db,task_id,lease.owner,partial=bool(reason and useful),reason=reason,failed=failed)
            report = tasks.results(db,state,task_id,self.settings.values["results"]["default_limit"],availability_ttl=self.settings.values["source"].get("status_check_ttl_seconds",300))
            trace.data["metrics"]["analysis_failed"] = trace.data["metrics"]["analysis_attempts"] - trace.data["metrics"]["analysis_succeeded"]
            trace.data["metrics"]["visible_results"] = report["result_count"]
            trace.data["metrics"]["specialized_llm_calls"] = budget.calls
            trace.data["metrics"].update(report["eligibility_counts"])
            trace.data["category_counts"] = report["category_counts"]
            trace.data["stop_reason"] = report["stop_reason"] if report["status"] == "cancelled" else diagnostic_reason
            trace.data["final_counts"] = {**report["counts"],"result_count":report["result_count"],"filtered_count":report["filtered_count"]}
            trace.save()
        attach_diagnostics(report,trace.data)
        report.update(clarification=clarification,coverage=coverage)
        report["hh_counts"] = {key:trace.data["metrics"][key] for key in ("hh_discovered","hh_duplicates","hh_read","hh_saved","hh_incomplete")}
        report["summary"] = self.render_report(report)
        record("search","task_finished",task_id=task_id,state=report["status"],partial=report["is_partial"],
               found=report["counts"]["found_count"],evaluated=report["counts"]["evaluated_count"],llm_calls=budget.calls,
               stop_codes=list(dict.fromkeys(item.split(":",1)[0] for item in reasons)))
        yield {"event":"search_finished","data":{"task_id":task_id,"status":report["status"],"is_partial":report["is_partial"],"message":report["summary"].split("\n")[0]}}
        return report

    @staticmethod
    def _unchanged_source(db, raw):
        current=vacancies.get_raw(db,raw["id"])
        if (current["content_hash"]!=raw["content_hash"]
                or current["source_work_cities"]!=raw["source_work_cities"]):
            raise AnalysisError("SOURCE_CHANGED","persistence","Исходник обновился во время анализа; устаревший результат не сохранён.")

    @staticmethod
    def render_report(report):
        counts = report["counts"]
        header = f"Поиск #{report['task_id']}: найдено {counts['found_count']}, оценено {counts['evaluated_count']}."
        header += f" Цель: {report.get('target_count', 'не задана')}."
        if "result_count" in report:
            header += f" В цель засчитано: {report['result_count']}."
        if report["status"] == "cancelled":
            header += " Остановлен пользователем. Сохранённые результаты доступны."
        elif report["status"] in ("pending","running") and report.get("execution",{}).get("stop_requested"):
            header += " Остановка принята; завершаем начатые операции."
        if report["is_partial"]:
            header += " Выполнен частично."
        if report["status"] == "failed":
            header += " Поиск завершился с ошибкой."
        lines = [header]
        if "hh_counts" in report:
            lines.append(f"В этом поиске с HH.ru прочитано объявлений: {report['hh_counts']['hh_read']}.")
            if not report["coverage"]["source_complete"]:
                lines.append("Источник просмотрен не полностью.")
        if report.get("clarification"):
            lines.append(report["clarification"])
        if report.get("publication_period"):
            lines.append("Период публикации: " + period_label(report["publication_period"]) + ".")
            if report["result_count"] < report["target_count"] and report["publication_period"].get("cutoff"):
                lines.append("Можно увеличить период поиска, если нужны дополнительные варианты.")
        if report.get("unassessed_count") or report["status"] == "failed":
            lines.append("Подробности доступны в отдельной панели диагностики.")
        if report.get("unassessed_count"):
            lines.append(f"Без актуальной оценки: {report['unassessed_count']}.")
        for index,item in enumerate(report["vacancies"],1):
            assessment = item["assessment"] or {}
            decision = assessment.get('category',assessment.get('decision','Не оценена'))
            if assessment and not item["assessment_is_current"]:
                decision = "Сохранённая оценка устарела"
            lines.append(f"{index}. {item['title']} — {decision}")
            if assessment.get("reasoning"):
                lines.append(assessment["reasoning"][:500])
            if item.get("availability_warning"):
                lines.append(item["availability_warning"])
            lines.append(item["url"] or "Ссылка не указана")
        if report.get("uncertain_vacancies"):
            lines.append("Неопределённые — требуют уточнения, в цель не засчитаны:")
            for index,item in enumerate(report["uncertain_vacancies"],1):
                lines.append(f"{index}. {item['title']} — Неопределённая")
                if item.get("geography_warning"):
                    lines.append(item["geography_warning"])
                lines.append(item["assessment"].get("reasoning","")[:500])
                if item.get("availability_warning"):
                    lines.append(item["availability_warning"])
                lines.append(item["url"] or "Ссылка не указана")
        if any(item.get("availability_warning") for item in report["vacancies"]+report.get("uncertain_vacancies",[])):
            lines.append("Неподтверждённая доступность отмечена у соответствующих объявлений.")
        return "\n".join(lines)

    @staticmethod
    def render_details(item):
        lines=[item["title"],item.get("employer") or "Работодатель не указан"]
        if item.get("availability_warning"):
            lines.append(item["availability_warning"])
        else:
            lines.append("Доступность подтверждалась: " + str(item.get("last_checked_at")) + ". Статус может измениться.")
        if item.get("summary"):lines.append(item["summary"])
        if item.get("source_work_cities"):
            lines.append("Место работы по данным HH.ru: " + ", ".join(item["source_work_cities"]))
        assessment=item.get("assessment") or {}
        if assessment:
            if item.get("assessment_is_current"):
                lines.append("Сохранённая оценка пригодности: " + str(assessment.get("category",assessment.get("decision"))))
            else:
                lines.append("Сохранённая оценка устарела, требуется переоценка.")
            lines.append(assessment.get("reasoning", ""))
        if item.get("geography_warning"):
            lines.append(item["geography_warning"])
        if item.get("description"):
            lines.append(item["description"][:8000])
            if len(item["description"])>8000:lines.append("Полный текст объявления доступен по ссылке.")
        lines.append(item.get("url") or "Ссылка не указана")
        return "\n".join(lines)

    def diagnostics(self, manager, state, task_id=None):
        with self.database.transaction() as db:
            manager._active(db)
            current = tasks.task(db,state["active_context_id"],task_id)
            result = tasks.results(db,state,current["id"],self.settings.values["results"]["max_limit"],availability_ttl=self.settings.values["source"].get("status_check_ttl_seconds",300))
            result["search_plan"] = json.loads(current["search_queries"]) if current["search_queries"] else None
            if result["search_plan"]:
                result["search_plan"].pop("execution",None)
                result["search_plan"] = result["search_plan"] or None
            result["created_at"] = current["created_at"]
            result["completed_at"] = current["completed_at"]
            result["active_context"] = context_snapshot(state)
            result["task_context_id"] = current["context_id"]
        return attach_diagnostics(result,TaskTrace.load(self.database,result["task_id"]))

    def _refresh_assessments(self, manager, state, ids, trace=None, period=None):
        with self.database.connection() as db:
            if execution.active(db,manager.user_id):
                return []
        budget = self.budget_factory(self.settings)
        analyzer = VacancyAnalyzer(StructuredLLM(self.client,self.settings,budget,observer=trace.issue if trace else None,recorder=trace))
        warnings = []
        for index,vacancy_id in enumerate(ids):
            if trace:
                trace.context = {"vacancy_id":vacancy_id}
            try:
                budget.check(); self._valid_state(manager,state)
                with self.database.connection() as db:
                    raw = vacancies.get_raw(db,vacancy_id)
                    card = vacancies.get_card(db,vacancy_id)
                    old = vacancies.get_assessment(db,state["active_context_id"],vacancy_id)
                    tags = vacancies.get_tags(db,vacancy_id)
                if not vacancies.card_current(raw,card,analyzer.VERSION) or preliminary_mismatch(raw,state["context"]["criteria"],card,period,state["profile"]["profile_data"].get("profession")):
                    continue
                if not tasks.assessment_current(raw,card,old,state):
                    if trace:
                        trace.count("reassessments")
                    assessment = analyzer.assess(card,tags,state,source_work_cities=raw["source_work_cities"])
                    self._valid_state(manager,state)
                    with self.database.transaction() as db:
                        manager._active(db)
                        self._unchanged_source(db,raw)
                        vacancies.save_assessment(db,vacancy_id,assessment,state)
                    yield {"event":"assessment_progress","data":{"message":"Обновляем оценки по текущим условиям","evaluated_count":index+1}}
            except (SearchStop,LLMError) as exc:
                warnings.append(f"Вакансия #{vacancy_id}: {exc.code}: {exc}")
                if trace:
                    trace.issue(exc.diagnostic() if isinstance(exc,AnalysisError) else {"code":exc.code,"stage":"assessment_only","message":str(exc),"severity":"error"})
                if isinstance(exc,SearchStop):
                    break
            finally:
                if trace:
                    trace.context = {}
                    trace.save()
        return warnings

    def _verify_displayed(self,manager,state,task,ids):
        with self.database.connection() as db:
            if execution.active(db,manager.user_id) or task and task["state"]=="cancelled":return
        self._valid_state(manager,state)
        AvailabilityChecks(self.database,self.settings,self.sources).verify(ids)

    def get_results(self, manager, arguments, state):
        limit = min(arguments.get("limit",self.settings.values["results"]["default_limit"]),self.settings.values["results"]["max_limit"])
        with self.database.transaction() as db:
            manager._active(db)
            task = tasks.task(db,state["active_context_id"],arguments.get("task_id"))
            ids = [row[0] for row in db.execute("SELECT vacancy_id FROM task_vacancies WHERE task_id=? ORDER BY vacancy_id",
                                               (task["id"],))]
        trace = TaskTrace.existing(self.database,task["id"],self.settings)
        period = json.loads(task["search_queries"] or "{}").get("publication_period")
        warnings = [] if task["state"]=="cancelled" else (yield from self._refresh_assessments(manager,state,ids,trace,period))
        with self.database.transaction() as db:
            result = tasks.results(db,state,task["id"],limit,availability_ttl=self.settings.values["source"].get("status_check_ttl_seconds",300))
        self._verify_displayed(manager,state,task,[item["vacancy_id"] for item in result["vacancies"]+result["uncertain_vacancies"]])
        with self.database.connection() as db:
            result=tasks.results(db,state,task["id"],limit,availability_ttl=self.settings.values["source"].get("status_check_ttl_seconds",300))
        attach_diagnostics(result,TaskTrace.load(self.database,task["id"]))
        result["warnings"] = warnings
        return result

    def get_details(self, manager, arguments, state):
        with self.database.transaction() as db:
            manager._active(db)
            tasks.details(db,state,arguments["vacancy_id"],availability_ttl=self.settings.values["source"].get("status_check_ttl_seconds",300))
            task = db.execute("SELECT st.id,st.state,st.search_queries FROM search_tasks st JOIN task_vacancies tv ON tv.task_id=st.id WHERE st.context_id=? AND tv.vacancy_id=? ORDER BY st.id DESC LIMIT 1",
                              (state["active_context_id"],arguments["vacancy_id"])).fetchone()
        trace = TaskTrace.existing(self.database,task["id"],self.settings) if task else None
        period = (json.loads(task["search_queries"] or "{}").get("publication_period") if task else None) or resolve_period(
            state["context"]["criteria"],self.settings.values["search"],now())
        self._verify_displayed(manager,state,task,[arguments["vacancy_id"]])
        warnings = [] if task and task["state"]=="cancelled" else (yield from self._refresh_assessments(manager,state,[arguments["vacancy_id"]],trace,period))
        with self.database.transaction() as db:
            result = tasks.details(db,state,arguments["vacancy_id"],availability_ttl=self.settings.values["source"].get("status_check_ttl_seconds",300))
        result["warnings"] = warnings
        return result
