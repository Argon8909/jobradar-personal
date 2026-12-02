"""Small shared contract for vacancy sources."""

from dataclasses import dataclass
from typing import Iterator, Protocol


class SourceError(RuntimeError):
    def __init__(self, code, message, *, retryable=False, stage=None, exception_type=None):
        super().__init__(message)
        self.code, self.retryable = code, retryable
        self.stage, self.exception_type = stage, exception_type


@dataclass(frozen=True)
class RawVacancy:
    source: str
    external_id: str
    url: str
    title: str
    employer: str | None
    description: str
    published_at: str | None = None
    # None means the source did not expose a typed place; an empty tuple
    # means it exposed ambiguous or incomplete work locations.
    work_cities: tuple[str, ...] | None = None


@dataclass(frozen=True)
class SourceEvent:
    kind: str
    code: str
    message: str
    external_id: str | None = None
    url: str | None = None
    stage: str = "source"


class SourceAdapter(Protocol):
    name: str

    def search(self, query: dict, *, limit: int, deadline: float,
               seen: set[tuple[str,str]] | None = None) -> Iterator[RawVacancy | SourceEvent]: ...
    def fetch_details(self, external_id: str) -> RawVacancy: ...
    def check_status(self, external_id: str) -> str: ...
