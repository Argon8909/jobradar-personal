"""Bounded, browser-only status checks of displayed saved candidates; never a crawl."""
import time
from datetime import datetime, timezone

from jobradar.sources.base import SourceError
from jobradar.profiles.contracts import ProfileError
from jobradar.storage import vacancies
from jobradar.storage.profiles import now
from .period import publication_date
from .budget import SearchStop

DEFAULT_TTL=300
UNCONFIRMED='Доступность на HH.ru не подтверждена. Объявление может быть закрыто; проверьте его по ссылке.'


def recently_checked(raw,ttl=DEFAULT_TTL):
    stamp=publication_date(raw.get('last_checked_at'))
    return bool(stamp and 0<=(datetime.now(timezone.utc)-stamp).total_seconds()<=ttl)


def view_status(raw,ttl=DEFAULT_TTL):
    if raw.get('status') in ('closed','archived'):return 'closed','Объявление подтверждённо закрыто; как действующее не рекомендуется.'
    if raw.get('status')=='available' and recently_checked(raw,ttl):return 'verified_recently',None
    return 'unconfirmed',UNCONFIRMED


class AvailabilityChecks:
    def __init__(self,database,settings,sources,*,lease=None,budget=None,trace=None):
        self.database,self.sources=database,sources
        options=settings.values['source']
        self.limit=min(options.get('status_check_limit',3),settings.values['results']['max_limit'])
        self.ttl=options.get('status_check_ttl_seconds',DEFAULT_TTL)
        self.timeout=options.get('status_check_timeout_seconds',10)
        self.lease,self.budget,self.trace=lease,budget,trace
        self.checked=set();self.attempts=0

    def verify(self,ids):
        for vid in dict.fromkeys(ids):
            if self.attempts>=self.limit:break
            if vid in self.checked:continue
            self.checked.add(vid)
            with self.database.connection() as db:raw=vacancies.get_raw(db,vid)
            if not raw or raw['status'] in ('closed','archived') or recently_checked(raw,self.ttl):continue
            if self.budget:self.budget.check()
            if self.lease:self.lease.admit('availability')
            self.attempts+=1
            source=self.sources.get(raw['source'])
            fetch_details=getattr(source,'controlled_fetch_details',None)
            controlled=getattr(source,'controlled_check_status',None)
            checker=controlled or getattr(source,'check_status',None)
            status='unknown';code='AVAILABILITY_UNCONFIRMED'
            cities = None
            try:
                if fetch_details or checker:
                    options={}
                    if fetch_details or controlled:
                        options={'deadline':min(time.monotonic()+self.timeout,self.budget.deadline) if self.budget else time.monotonic()+self.timeout,
                                 'before_operation':(lambda:self.lease.admit('availability_navigation')) if self.lease else lambda:None}
                    if fetch_details:
                        details = fetch_details(raw['external_id'], **options)
                        cities, status = details.work_cities, 'available'
                    else:
                        status=checker(raw['external_id'],**options)
                    if status not in ('available','closed'):status='unknown'
                    code={'available':'AVAILABILITY_CONFIRMED','closed':'VACANCY_CLOSED'}.get(status,code)
            except SourceError as exc:
                code=exc.code
                if code == 'VACANCY_CLOSED':
                    status = 'closed'
            except (SearchStop,ProfileError):
                raise
            except Exception:
                code="AVAILABILITY_CHECK_ERROR"
            with self.database.transaction() as db:
                if self.lease:self.lease.check_db(db)
                current=vacancies.get_raw(db,vid)
                # A concurrent Collector observation is stronger than an older in-flight check.
                if (current['content_hash']!=raw['content_hash'] or current['last_checked_at']!=raw['last_checked_at']
                        or current['source_work_cities']!=raw['source_work_cities']):continue
                if current['status'] in ('closed','archived'):continue
                db.execute('UPDATE vacancies SET status=?,last_checked_at=? WHERE id=?',(status,now(),vid))
                geography_changed = vacancies.save_source_work_cities(db, current, cities)
            if self.trace:
                self.trace.issue({'code':code,'stage':'availability','vacancy_id':vid,
                    'severity':'info' if status=='available' else 'warning',
                    'message':'Доступность объявления подтверждена.' if status=='available' else
                              'Объявление подтверждённо закрыто.' if status=='closed' else UNCONFIRMED})
                if geography_changed:
                    self.trace.issue({'code':'SOURCE_WORK_CITIES_OBSERVED','stage':'availability','vacancy_id':vid,
                                      'severity':'info','message':'География сохранена из полей объявления.',
                                      'details':{'cities':cities}})
