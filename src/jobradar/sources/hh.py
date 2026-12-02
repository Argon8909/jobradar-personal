"""HH.ru adapter. Browser-only collection and bounded manual challenge recovery."""

import json
import re
import threading
import time
from contextlib import contextmanager
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlencode, urlparse

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout, sync_playwright

from .base import RawVacancy, SourceError, SourceEvent
from jobradar.search.locality import city_label, normalize_place
from jobradar.search.period import normalize_date

_browser_lock = threading.Lock()
AREA_IDS = {"россия":"113","москва":"1","санкт-петербург":"2","казань":"88",
            "новосибирск":"4","екатеринбург":"3","нижний новгород":"66"}
FORMAT_IDS = {"remote":"REMOTE","hybrid":"HYBRID","office":"ON_SITE"}


def vacancy_links(page):
    links, seen = [], set()
    for href in page.locator('a[href*="/vacancy/"]').evaluate_all("els => els.map(el => el.href)"):
        parsed = urlparse(href)
        match = re.fullmatch(r"/vacancy/(\d+)/?",parsed.path)
        if match and (parsed.hostname == "hh.ru" or (parsed.hostname or "").endswith(".hh.ru")) and match[1] not in seen:
            seen.add(match[1]); links.append(match[1])
    return links


def challenge(page):
    return (any(word in page.url.lower() for word in ("captcha","challenge")) or
            page.locator('input[name="captcha"], [data-qa="captcha"], iframe[src*="captcha"]').count() > 0)


def authentication_required(page):
    return urlparse(page.url).path.startswith(("/account/login","/applicant/login"))


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__(); self.parts = []; self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script","style"):
            self.hidden += 1
        if tag in ("br","p","div","li"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script","style") and self.hidden:
            self.hidden -= 1
        if tag in ("p","div","li"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def job_posting(page):
    for content in page.locator('script[type="application/ld+json"]').all_text_contents():
        try:
            queue = [json.loads(content)]
        except (ValueError,TypeError):
            continue
        while queue:
            item = queue.pop()
            if isinstance(item,list):
                queue.extend(item)
            elif isinstance(item,dict):
                types = item.get("@type",[])
                if types == "JobPosting" or isinstance(types,list) and "JobPosting" in types:
                    return item
                graph = item.get("@graph")
                if isinstance(graph,list):
                    queue.extend(graph)
    return {}


def text(page, selectors):
    for selector in selectors:
        locator = page.locator(selector).first
        if locator.count():
            value = locator.inner_text(timeout=3000).strip()
            if value:
                return value
    return None


_LOCATION_WIDGETS = '[data-qa="vacancy-view-location"], [data-qa="vacancy-view-raw-address"]'
_STREET_PREFIX = re.compile(r"^(?:ул\.|улица\b|проспект\b|пр-т\b|переулок\b|пер\.|бульвар\b|шоссе\b)",
                            re.IGNORECASE)


def _typed_city(value):
    if isinstance(value, str) and value.strip():
        return city_label(value) or city_label(f"г. {value}")
    return None


def _explicit_address_city(value):
    # A standalone bare region/name can be a city, country or region.
    # A city identified in the address, or followed by a street, is stronger evidence.
    first, separator, remainder = (value or "").partition(",")
    if not separator or _STREET_PREFIX.match(remainder.strip()):
        return city_label(first) or (_typed_city(first) if separator else None)
    return None


def work_cities(page, posting):
    """Read the actual job location rather than the employer or city mentions."""
    location = posting.get("jobLocation")
    places = location if isinstance(location, list) else [location] if location else []
    cities = {}
    for place in places:
        address = place.get("address") if isinstance(place, dict) else None
        city = (_typed_city(address.get("addressLocality")) if isinstance(address, dict)
                else _explicit_address_city(address) if isinstance(address, str) else None)
        if not city:
            if len(places) > 1:
                return ()
            break
        cities.setdefault(normalize_place(city), city)
    if cities:
        return tuple(cities.values())

    fields = page.locator(
        ':is([itemprop~="jobLocation"], ' + _LOCATION_WIDGETS + ') [itemprop~="addressLocality"], '
        ':is(' + _LOCATION_WIDGETS + ')[itemprop~="addressLocality"]'
    ).evaluate_all("nodes => nodes.map(node => node.getAttribute('content') || node.textContent)")
    for value in fields:
        city = _typed_city(value)
        if not city:
            return ()
        cities.setdefault(normalize_place(city), city)
    if cities:
        return tuple(cities.values())
    widgets = page.locator(_LOCATION_WIDGETS).all_inner_texts()
    for value in widgets:
        city = _explicit_address_city(value)
        if city:
            cities.setdefault(normalize_place(city), city)
    # Distinct untyped header widgets can represent inconsistent places.
    return (tuple(cities.values()) if len(cities) == 1 else ()) if cities else None


def confirmed_closed(page):
    # Site status banners/headings are proof; a mention inside the job description is not.
    return page.evaluate(r"""() => [...document.querySelectorAll(
      '[data-qa="vacancy-archive-warning"], [data-qa="vacancy-archive-title"], [data-qa="vacancy-archived"], [data-qa="vacancy-status"], h1, h2'
    )].some(el => !el.closest('[data-qa="vacancy-description"], .vacancy-description') &&
      /^(?:эта\s+)?вакансия\s+(?:находится\s+)?(?:в архиве|закрыта|больше не активна)(?:$|[\s.!:])/iu.test((el.innerText || '').trim()))""")


def extract(page, external_id):
    if confirmed_closed(page):
        raise SourceError("VACANCY_CLOSED","Объявление подтверждённо закрыто или находится в архиве.")
    fallback = job_posting(page)
    title = text(page,['[data-qa="vacancy-title"]','h1'])
    description = text(page,['[data-qa="vacancy-description"]','.vacancy-description'])
    title = title or fallback.get("title") or fallback.get("name")
    if not description and isinstance(fallback.get("description"),str):
        parser = PlainText(); parser.feed(fallback["description"])
        description = "".join(parser.parts).strip()
    if not isinstance(title,str) or not title.strip() or not isinstance(description,str) or not description.strip():
        raise SourceError("VACANCY_UNREADABLE","Не удалось прочитать полное объявление HH.ru.")
    employer = text(page,['[data-qa="vacancy-company-name"]','[data-qa="vacancy-company-name-link"]'])
    if not employer and isinstance(fallback.get("hiringOrganization"),dict):
        employer = fallback["hiringOrganization"].get("name")
    if not isinstance(employer,str):
        employer = None
    # Keep original header facts along with the full, unmodified description.
    metadata = []
    for selector in ('[data-qa="vacancy-salary"]','[data-qa="vacancy-view-raw-address"]',
                     '[data-qa="vacancy-view-location"]','[data-qa="vacancy-view-work-formats"]',
                     '[data-qa="vacancy-experience"]'):
        value = text(page,[selector])
        if value and value not in metadata:
            metadata.append(value)
    original = "\n\n".join([title,*([employer] if employer else []),*metadata,description])
    published_at = normalize_date(fallback.get("datePosted"))
    if not published_at:
        # Machine-readable publication fields only; never a page-modified date,
        # download time, arbitrary date in duties or a guessed relative label.
        for selector,attribute in (('[itemprop="datePosted"]',"content"),
                                   ('[itemprop="datePosted"]',"datetime"),
                                   ('time[data-qa="vacancy-publication-date"]',"datetime")):
            locator = page.locator(selector).first
            if locator.count():
                published_at = normalize_date(locator.get_attribute(attribute))
                if published_at:
                    break
    return RawVacancy("hh",str(external_id),f"https://hh.ru/vacancy/{external_id}",title,employer,original,
                      published_at, work_cities(page, fallback))


class HHAdapter:
    name = "hh"

    def __init__(self, settings):
        self.settings = settings
        self.profile_path = settings.database_path.parent / "browser-hh"
        self.areas = dict(AREA_IDS)
        self._operations = threading.local()

    @contextmanager
    def _browser(self, *, headless=None):
        if not _browser_lock.acquire(blocking=False):
            raise SourceError("SOURCE_BUSY","Браузер HH.ru уже используется другой задачей.")
        try:
            with sync_playwright() as playwright:
                context = playwright.chromium.launch_persistent_context(
                    str(self.profile_path),headless=self.settings.values.get("hh",{}).get("headless",False) if headless is None else headless,
                    locale="ru-RU",viewport={"width":1280,"height":900})
                try:
                    yield context
                finally:
                    context.close()
        except BrowserTimeout:
            raise SourceError("SOURCE_TIMEOUT","Превышено время ожидания страницы HH.ru.",retryable=True) from None
        except BrowserError as error:
            if "ERR_CERT_" in str(error):
                raise SourceError("SOURCE_TLS","Chromium не доверяет TLS-сертификату HH.ru. Проверьте доверенные сертификаты системы.") from None
            raise SourceError("SOURCE_UNAVAILABLE","Не удалось открыть HH.ru. Проверьте установку Chromium и доступ к сайту.") from None
        finally:
            _browser_lock.release()

    def _goto(self, page, url, deadline=None):
        retries = self.settings.values["retries"]["max_safe_retries"]
        for attempt in range(retries + 1):
            try:
                return self._goto_once(page,url,deadline)
            except BrowserTimeout:
                if attempt == retries or (deadline is not None and time.monotonic() >= deadline):
                    raise

    def _admit(self):
        callback=getattr(self._operations,"before",None)
        if callback:callback()

    def _goto_once(self, page, url, deadline=None):
        timeout = self.settings.values["source"]["page_timeout_seconds"] * 1000
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SourceError("TIMEOUT","Достигнут предел времени поиска.")
            timeout = min(timeout,max(1,int(remaining * 1000)))
        self._admit()
        response = page.goto(url,wait_until="domcontentloaded",timeout=timeout)
        if challenge(page):
            raise SourceError("CAPTCHA","HH.ru запросил проверку пользователя.")
        if authentication_required(page):
            raise SourceError("AUTH_REQUIRED","HH.ru запросил вход в учётную запись.")
        if response and response.status in (403,429):
            raise SourceError("SOURCE_BLOCKED","HH.ru временно ограничил доступ.")
        return response

    def _navigate(self, page, url, deadline):
        try:
            return self._goto(page,url,deadline)
        except SourceError as exc:
            if exc.code not in ("CAPTCHA","AUTH_REQUIRED"):
                raise
            code, message = exc.code, str(exc)
        if self.settings.values.get("hh",{}).get("headless",False):
            raise SourceError(code,message + " Откройте видимый браузер командой hh-login и повторите поиск.")
        page.bring_to_front()
        seconds = self.settings.values.get("hh",{}).get("manual_action_timeout_seconds",120)
        until = min(deadline,time.monotonic()+seconds)
        yield SourceEvent("source_action_required",code,message + " Завершите проверку или вход в открытом окне HH.ru; поиск продолжится автоматически.",stage="source_navigation")
        while time.monotonic() < until:
            self._admit()
            if not challenge(page) and not authentication_required(page):
                response = self._goto(page,url,deadline)
                yield SourceEvent("source_resumed","SOURCE_RESUMED","Проверка завершена, продолжаем поиск.",stage="source_navigation")
                return response
            page.wait_for_timeout(min(500,max(1,int((until-time.monotonic())*1000))))
        raise SourceError(code + "_WAIT_EXPIRED",message + " Время ожидания ручного действия истекло; собранные результаты сохранены.")

    def _content_timeout(self, deadline):
        return max(1,min(self.settings.values["source"].get("content_timeout_seconds",15)*1000,int((deadline-time.monotonic())*1000)))

    def _wait_content(self, page, deadline):
        try:
            page.wait_for_function("""() => {
              const el = document.querySelector('[data-qa="vacancy-description"], .vacancy-description');
              if (el && el.innerText.trim()) return true;
              if (document.querySelector('input[name="captcha"], [data-qa="captcha"], iframe[src*="captcha"]') || /captcha|challenge/.test(location.href)) return true;
              return [...document.querySelectorAll('script[type="application/ld+json"]')].some(el => {
                try { const queue = [JSON.parse(el.textContent)]; while (queue.length) {
                  const item = queue.pop(); if (Array.isArray(item)) queue.push(...item);
                  else if (item && typeof item === 'object') {
                    if ((item['@type'] === 'JobPosting' || (Array.isArray(item['@type']) && item['@type'].includes('JobPosting'))) && item.description) return true;
                    if (Array.isArray(item['@graph'])) queue.push(...item['@graph']);
                  }
                }} catch (_) {} return false;
              });
            }""",timeout=self._content_timeout(deadline))
        except BrowserTimeout:
            pass  # extract supplies an explicit per-vacancy failure.
        if challenge(page):
            raise SourceError("CAPTCHA","HH.ru запросил проверку пользователя.")

    def _area(self, context, name, deadline):
        normalized = " ".join(name.split()).casefold()
        if normalized.isdecimal():
            raise SourceError("AREA_UNSUPPORTED","Укажите название региона HH.ru, а не числовой идентификатор.")
        if normalized in self.areas:
            return self.areas[normalized]
        page = context.new_page()
        # Resolve unknown regions through the visible site controls only.
        try:
            yield from self._navigate(page,"https://hh.ru/search/vacancy/advanced",deadline)
            control = page.locator('[data-qa="advanced-search-region-selectFromList"], [data-qa="serp__novafilter-regions"]').first
            self._admit()
            control.click(timeout=self._content_timeout(deadline))
            dialog = page.get_by_role("dialog")
            field = dialog.get_by_role("textbox").first
            if field.count():
                self._admit()
                field.fill(name,timeout=self._content_timeout(deadline))
            choice = dialog.get_by_role("checkbox",name=name,exact=True)
            choice.first.wait_for(state="attached",timeout=self._content_timeout(deadline))
            if choice.count() == 1:
                value = choice.get_attribute("value")
                self._admit()
                choice.check(timeout=self._content_timeout(deadline))
                if value and value.isdecimal():
                    self.areas[normalized] = value
                else:
                    self._admit()
                    dialog.get_by_role("button",name=re.compile("Выбрать|Применить|Готово")).first.click(timeout=self._content_timeout(deadline))
                    self._admit()
                    page.locator('[data-qa="advanced-search-submit-button"]').click(timeout=self._content_timeout(deadline))
                    page.wait_for_url("**/search/vacancy?**",timeout=self._content_timeout(deadline))
                    ids = parse_qs(urlparse(page.url).query).get("area",[])
                    if len(ids) == 1 and ids[0].isdecimal():
                        self.areas[normalized] = ids[0]
        except BrowserTimeout:
            pass
        finally:
            page.close()
        if normalized not in self.areas:
            # No silent claim that an unrecognized hard filter was applied.
            raise SourceError("AREA_UNSUPPORTED",f"Не удалось определить географию HH.ru: {name}. Уточните название региона.")
        return self.areas[normalized]

    def controlled_search(self, query, *, before_operation, **options):
        from jobradar.search.budget import SearchStop

        self._operations.before=before_operation
        self._operations.stage = "browser_start"
        try:
            self._admit()
            yield from self.search(query,**options)
        except SourceError as exc:
            exc.stage = exc.stage or self._operations.stage
            raise
        except SearchStop:
            raise
        except Exception as exc:
            raise SourceError("COLLECTOR_ERROR", "Сбор HH.ru прерван неожиданной ошибкой.",
                              stage=self._operations.stage, exception_type=type(exc).__name__) from None
        finally:
            self._operations.before=None
            self._operations.stage=None

    def search(self, query, *, limit, deadline, seen=None):
        task_seen = seen if seen is not None else set()
        with self._browser() as context:
            self._operations.stage = "area_selection"
            areas = []
            for name in query.get("areas",[]):
                areas.append((yield from self._area(context,name,deadline)))
            page = context.pages[0] if context.pages else context.new_page()
            detail_page = context.new_page()
            count, query_seen = 0, set()
            page_number = 0
            while count < limit and time.monotonic() < deadline:
                self._operations.stage = "search_results"
                parameters = [("text",query["text"]),("items_on_page",20),("page",page_number)]
                parameters += [("area",area) for area in areas]
                parameters += [("work_format",FORMAT_IDS[value]) for value in query.get("filters",{}).get("work_formats",[])]
                search_url = "https://hh.ru/search/vacancy?"+urlencode(parameters)
                yield from self._navigate(page,search_url,deadline)
                for attempt in range(2):
                    try:
                        page.wait_for_function("""() => !!document.querySelector('a[href*="/vacancy/"], [data-qa="vacancy-serp__no-vacancies"], [data-qa="vacancy-serp__vacancy_not_found"], input[name="captcha"], [data-qa="captcha"], iframe[src*="captcha"]') || /captcha|challenge/.test(location.href)""",timeout=self._content_timeout(deadline))
                    except BrowserTimeout:
                        raise SourceError("SEARCH_LAYOUT_UNREADABLE","Не удалось прочитать выдачу HH.ru; пустая выдача не подтверждена.") from None
                    if challenge(page) and attempt == 0:
                        yield from self._navigate(page,search_url,deadline)
                    else:
                        break
                if challenge(page):
                    raise SourceError("CAPTCHA","HH.ru повторно запросил проверку; сбор остановлен.")
                candidates = vacancy_links(page)
                if not candidates and not page.locator('[data-qa="vacancy-serp__no-vacancies"], [data-qa="vacancy-serp__vacancy_not_found"]').count():
                    raise SourceError("SEARCH_LAYOUT_UNREADABLE","Не удалось подтвердить список вакансий или пустую выдачу HH.ru.")
                links = [vid for vid in candidates if vid not in query_seen]
                if not links:
                    break
                for external_id in links:
                    if count >= limit or time.monotonic() >= deadline:
                        return
                    query_seen.add(external_id)
                    key = (self.name,external_id)
                    if key in task_seen:
                        yield SourceEvent("source_duplicate","SOURCE_DUPLICATE","Объявление уже обнаружено в этой задаче.",external_id,stage="source_discovery")
                        continue
                    task_seen.add(key)
                    count += 1
                    url = f"https://hh.ru/vacancy/{external_id}"
                    self._operations.stage = "vacancy_details"
                    yield SourceEvent("source_discovered","SOURCE_DISCOVERED","Обнаружено объявление HH.ru.",external_id,url,"source_discovery")
                    try:
                        response = yield from self._navigate(detail_page,url,deadline)
                        if response and response.status in (404,410):
                            raise SourceError("VACANCY_CLOSED","Объявление недоступно или удалено.")
                        if confirmed_closed(detail_page):
                            raise SourceError("VACANCY_CLOSED","Объявление находится в архиве.")
                        try:
                            self._wait_content(detail_page,deadline)
                        except SourceError as exc:
                            if exc.code != "CAPTCHA":
                                raise
                            yield from self._navigate(detail_page,url,deadline)
                            self._wait_content(detail_page,deadline)
                        yield extract(detail_page,external_id)
                    except BrowserTimeout:
                        yield SourceEvent("source_warning","VACANCY_TIMEOUT","Превышено время чтения объявления; оно пропущено.",external_id,url,"source_extraction")
                    except SourceError as exc:
                        if exc.code not in ("VACANCY_CLOSED","VACANCY_UNREADABLE"):
                            raise
                        yield SourceEvent("source_warning",exc.code,str(exc),external_id,url,"source_extraction")
                page_number += 1

    def fetch_details(self, external_id, *, deadline=None):
        if not str(external_id).isdigit():
            raise SourceError("VALIDATION_ERROR","Некорректный ID вакансии HH.ru.")
        with self._browser() as context:
            page = context.new_page()
            response = self._goto(page,f"https://hh.ru/vacancy/{external_id}",deadline)
            if response and response.status in (404,410):
                raise SourceError("VACANCY_CLOSED","Объявление недоступно.")
            if confirmed_closed(page):
                raise SourceError("VACANCY_CLOSED","Объявление находится в архиве.")
            self._wait_content(page,deadline or time.monotonic()+self.settings.values["source"]["page_timeout_seconds"])
            return extract(page,external_id)

    def controlled_fetch_details(self, external_id, *, deadline, before_operation):
        self._operations.before=before_operation
        try:
            self._admit()
            return self.fetch_details(external_id,deadline=deadline)
        finally:
            self._operations.before=None

    def controlled_check_status(self,external_id,*,deadline,before_operation):
        try:
            self.controlled_fetch_details(external_id,deadline=deadline,before_operation=before_operation)
            return "available"
        except SourceError as exc:
            if exc.code=="VACANCY_CLOSED":return "closed"
            raise

    def check_status(self, external_id):
        try:
            self.fetch_details(external_id)
            return "available"
        except SourceError as exc:
            if exc.code == "VACANCY_CLOSED":
                return "closed"
            raise

    def login(self, wait=input):
        """Let the local user sign in/check the site manually in the same profile."""
        with self._browser(headless=False) as context:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto("https://hh.ru",wait_until="domcontentloaded",timeout=self.settings.values["source"]["page_timeout_seconds"]*1000)
            wait("Войдите в HH.ru в открытом браузере. После завершения нажмите Enter здесь: ")
