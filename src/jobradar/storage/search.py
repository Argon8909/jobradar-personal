"""Search tasks and context-scoped read models, using the approved schema."""

import json

from jobradar.profiles.contracts import ProfileError
from .profiles import now
from . import vacancies
from jobradar.search.filters import preliminary_mismatch
from jobradar.search.period import date_state, availability_observed
from jobradar.search.availability import view_status
from jobradar.search.suitability import CATEGORIES, MAIN, UNCERTAIN, UNSUITABLE, category, category_known
from jobradar.search.locality import city_match


def create_task(db, state, goal, target_count):
    from .execution import assert_idle
    user = db.execute("SELECT p.user_id FROM search_contexts c JOIN user_profiles p ON p.id=c.profile_id WHERE c.id=?",(state["active_context_id"],)).fetchone()
    if user:
        assert_idle(db,user[0])
    context=db.execute("SELECT status FROM search_contexts WHERE id=?",(state["active_context_id"],)).fetchone()
    if context and context[0] not in (None,'','active'):
        raise ProfileError("CONTEXT_ARCHIVED","В архивном контексте поиск запрещён.")
    return db.execute("INSERT INTO search_tasks(context_id,goal,state,target_count) VALUES (?,?,'running',?)",
                      (state["active_context_id"],goal,target_count)).lastrowid


def save_plan(db, task_id, plan):
    previous=json.loads(db.execute("SELECT search_queries FROM search_tasks WHERE id=?",(task_id,)).fetchone()[0] or "{}")
    payload={**plan}
    if "execution" in previous:
        payload["execution"]=previous["execution"]
    db.execute("UPDATE search_tasks SET search_queries=? WHERE id=?",(vacancies.encode(payload),task_id))


def attach(db, task_id, vacancy_id, origin):
    db.execute("INSERT OR IGNORE INTO task_vacancies(task_id,vacancy_id,origin) VALUES (?,?,?)",(task_id,vacancy_id,origin))


def counts(db, task_id, state):
    found = db.execute("SELECT count(*) FROM task_vacancies WHERE task_id=?",(task_id,)).fetchone()[0]
    assessments = db.execute("SELECT cv.decision FROM task_vacancies tv JOIN context_vacancies cv ON cv.vacancy_id=tv.vacancy_id "
                           "JOIN vacancy_cards c ON c.vacancy_id=tv.vacancy_id JOIN vacancies v ON v.id=tv.vacancy_id "
                           "WHERE tv.task_id=? AND cv.context_id=? AND cv.profile_revision=? AND cv.criteria_revision=? "
                           "AND c.source_hash=v.content_hash AND c.extraction_version=1",
                           (task_id,state["active_context_id"],state["profile"]["revision"],state["context"]["criteria_revision"]))
    evaluated = sum(category_known(row) for row in map(dict, assessments))
    return {"found_count":found,"evaluated_count":evaluated}


def finish(db, task_id, *, partial=False, reason=None, failed=False):
    db.execute("UPDATE search_tasks SET state=?,is_partial=?,stop_reason=?,completed_at=? WHERE id=?",
               ("failed" if failed else "completed",int(partial and not failed),reason,now(),task_id))


def task(db, context_id, task_id=None):
    if task_id is None:
        row = db.execute("SELECT * FROM search_tasks WHERE context_id=? ORDER BY id DESC LIMIT 1",(context_id,)).fetchone()
    else:
        row = db.execute("SELECT * FROM search_tasks WHERE id=?",(task_id,)).fetchone()
    if row is None:
        raise ProfileError("TASK_NOT_FOUND","Поисковая задача не найдена.")
    if row["context_id"] != context_id:
        raise ProfileError("ACCESS_DENIED","Задача не относится к активному контексту.")
    return dict(row)


def assessment_current(vacancy, card, assessment, state):
    return bool(vacancies.card_current(vacancy,card) and category_known(assessment) and assessment["profile_revision"] == state["profile"]["revision"]
                and assessment["criteria_revision"] == state["context"]["criteria_revision"])


def vacancy_view(db, vacancy_id, state, *, details=False, availability_ttl=300):
    vacancy = vacancies.get_raw(db,vacancy_id)
    if not vacancy:
        raise ProfileError("VACANCY_NOT_FOUND","Вакансия не найдена.")
    card = vacancies.get_card(db,vacancy_id)
    assessment = vacancies.get_assessment(db,state["active_context_id"],vacancy_id)
    if assessment:
        assessment = {**assessment,"category":category(assessment),"category_is_known":category_known(assessment)}
    availability,warning=view_status(vacancy,availability_ttl)
    cities = vacancy["source_work_cities"]
    area = ", ".join(cities) if cities else (card.get("area") if card and cities is None else None)
    view = {"vacancy_id":vacancy_id,"title":vacancy["title"],"employer":vacancy["employer"],"url":vacancy["url"],
            "status":vacancy["status"],"published_at":vacancy["published_at"],
            "last_checked_at":vacancy["last_checked_at"],
            "availability":availability,"availability_warning":warning,
            "summary":card.get("summary") if card else None,"area":area,"source_work_cities":cities,
            "assessment":assessment,
            "assessment_is_current":assessment_current(vacancy,card,assessment,state),
            "source_checked_at":vacancy["fetched_at"]}
    if details:
        geography = city_match(state["context"]["criteria"], card if vacancies.card_current(vacancy,card) else None, vacancy)
        if geography == "conflict":
            view["geography_warning"] = "Место работы находится за пределами выбранных городов."
        elif geography == "unknown":
            view["geography_warning"] = "Место работы в выбранных городах не подтверждено."
        view.update(description=vacancy["description"],card=card,tags=vacancies.get_tags(db,vacancy_id),source_text_untrusted=True)
    return view


def results(db, state, task_id=None, limit=20, *, availability_ttl=300):
    current = task(db,state["active_context_id"],task_id)
    metadata = json.loads(current["search_queries"] or "{}")
    execution = {key:value for key,value in metadata.get("execution",{}).items() if key not in ("owner","stop_offered_sessions")}
    period = metadata.get("publication_period")
    ids = [row[0] for row in db.execute(
        "SELECT tv.vacancy_id FROM task_vacancies tv LEFT JOIN context_vacancies cv "
        "ON cv.vacancy_id=tv.vacancy_id AND cv.context_id=? WHERE tv.task_id=? "
        "ORDER BY (cv.profile_revision=? AND cv.criteria_revision=?) DESC,cv.relevance_score DESC,tv.vacancy_id",
        (state["active_context_id"],current["id"],state["profile"]["revision"],state["context"]["criteria_revision"]))]
    eligible = []
    unknown_geography = set()
    age_excluded, unknown_dates, unconfirmed = 0,0,0
    for vid in ids:
        raw, card = vacancies.get_raw(db,vid), vacancies.get_card(db,vid)
        age = date_state(raw,period)
        age_excluded += int(age == "excluded" and raw["status"] not in ("closed","archived"))
        unknown_dates += int(age == "unknown")
        unconfirmed += int(raw["status"] not in ("closed","archived") and not availability_observed(raw,period,current["completed_at"]))
        current_card = card if vacancies.card_current(raw,card) else None
        criteria = state["context"]["criteria"]
        if not preliminary_mismatch(raw,criteria,current_card,period,state["profile"]["profile_data"].get("profession")):
            eligible.append(vid)
            if city_match(criteria,current_card,raw) == "unknown":
                unknown_geography.add(vid)
    views = [vacancy_view(db,vid,state,availability_ttl=availability_ttl) for vid in eligible]
    for view in views:
        if not view["availability_warning"] and availability_observed(view,period,current["completed_at"]):
            view["availability"] = "observed_during_search"
    evaluated = [view for view in views if view["assessment_is_current"]]
    category_counts = {label:0 for label in CATEGORIES}
    for view in evaluated:
        if (view["vacancy_id"] in unknown_geography
                and view["assessment"]["category"] != UNSUITABLE):
            view["geography_warning"] = "Место работы в выбранных городах не подтверждено."
            view["assessment"]["category"] = UNCERTAIN
        category_counts[view["assessment"]["category"]] += 1
    visible = [view for view in evaluated if view["assessment"]["category"] in MAIN]
    uncertain = [view for view in evaluated if view["assessment"]["category"] == UNCERTAIN]
    unassessed = [{"vacancy_id":view["vacancy_id"],"title":view["title"],"url":view["url"],
                   "state":"stale" if view["assessment"] else "missing",
                   **({"reason":"Требуется переоценка: сохранённая категория устарела."}
                      if view["assessment"] and not view["assessment"]["category_is_known"] else {})}
                  for view in views if not view["assessment_is_current"]]
    return {"execution":execution,"publication_period":period,"eligibility_counts":{"age_excluded":age_excluded,
            "unknown_publication_date":unknown_dates,"availability_unconfirmed":unconfirmed,
            "geography_unconfirmed":len(unknown_geography)},"task_id":current["id"],"status":current["state"],"target_count":current["target_count"],"is_partial":bool(current["is_partial"]),
            "filtered_count":len(ids)-len(eligible),"result_count":len(visible),
            "category_counts":category_counts,"uncertain_count":len(uncertain),"uncertain_vacancies":uncertain[:limit],
            "unsuitable_count":category_counts[UNSUITABLE],"unassessed_count":len(unassessed),"unassessed":unassessed,
            "stop_reason":current["stop_reason"],"vacancies":visible[:limit],
            "eligible_evaluated_count":len(evaluated),
            "counts":counts(db,current["id"],state)}


def details(db, state, vacancy_id, *, availability_ttl=300):
    accessible = db.execute("SELECT 1 FROM task_vacancies tv JOIN search_tasks st ON st.id=tv.task_id "
                            "WHERE tv.vacancy_id=? AND st.context_id=? UNION SELECT 1 FROM context_vacancies "
                            "WHERE vacancy_id=? AND context_id=? LIMIT 1",
                            (vacancy_id,state["active_context_id"],vacancy_id,state["active_context_id"])).fetchone()
    if not accessible:
        raise ProfileError("ACCESS_DENIED","Вакансия не относится к активному контексту.")
    return vacancy_view(db,vacancy_id,state,details=True,availability_ttl=availability_ttl)


def recover_interrupted(database):
    from .execution import recover
    with database.transaction() as db:
        return recover(db)
