import contextvars
import json
import os
import re
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

import requests
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"
SCOPE = "metformin and clinical cardiovascular outcomes in adults with type 2 diabetes"
_active = contextvars.ContextVar("trace", default=None)


class Failure(Exception):
    """Sanitized operational failure safe to display or trace."""


class RequestFailure(Failure):
    def __init__(self, message, http_status=None):
        super().__init__(message)
        self.http_status = http_status


class ScreeningStopped(Exception):
    """The operator requested cancellation of the active screening."""


class Record(BaseModel):
    id: str
    origin: Literal["Public", "Synthetic"]
    via: str
    title: str
    year: int | None
    abstract: str
    url: str
    doi: str = ""
    types: str = ""
    publication_date: str | None = None

    @property
    def publication_label(self):
        return self.publication_date or (str(self.year) if self.year else "Unreported")

    def source(self):
        return "\n".join([self.title, str(self.year or ""), self.types, self.abstract])


class Source(BaseModel):
    name: str
    status: str
    note: str
    records: list[Record] = Field(default_factory=list)
    candidates_checked: int | None = Field(default=None, ge=0)
    publication_window: tuple[date, date] | None = None
    searched_on: date | None = None

    @property
    def candidate_count(self):
        return len(self.records) if self.candidates_checked is None else self.candidates_checked


class Scope(BaseModel):
    population: str = Field(min_length=3, max_length=200)
    treatment: str = Field(min_length=2, max_length=150)
    outcome: str = Field(min_length=2, max_length=200)


DEFAULT = Scope(population="adults with type 2 diabetes", treatment="metformin",
                outcome="clinical cardiovascular events")
SGLT2_MEMBERS = ("dapagliflozin", "empagliflozin", "canagliflozin", "ertugliflozin")
CARDIOVASCULAR_EVENTS = r"\b(?:cardiovascular|cardiac|vascular)\s+(?:events?|outcomes?)\b"
CARDIOVASCULAR_TERMS = ("cardiovascular events", "major adverse cardiovascular events", "mace",
                        "vascular events", "myocardial infarction", "stroke", "cardiovascular death", "heart failure")
RCT_PUBLICATION_TYPE = "Randomized Controlled Trial"


def nontrial_publication(record):
    types = {label.strip().casefold() for label in record.types.split(",")}
    return RCT_PUBLICATION_TYPE.casefold() not in types and bool(types & {
        "review", "systematic review", "meta-analysis", "meta analysis", "case reports", "case report",
        "case-report", "observational study", "editorial",
    })


def is_type2_diabetes(text):
    return bool(re.search(r"\b(?:type\s*(?:2|ii)\s+(?:diabetes|dm)|t2dm|t2d)\b", text, re.I))


def is_sglt2_class(text):
    return bool(re.fullmatch(
        r"(?:sglt[- ]?2|sodium[- ]glucose cotransporter[- ]?2)(?: \(sglt[- ]?2\))? inhibitors?",
        text.strip(), re.I))


def concept_words(text):
    return tuple(dict.fromkeys(word for word in re.findall(r"\w+",text.casefold())
                               if word not in {"a","an","and","for","in","of","or","the","to","with"}))


def validate_question(question):
    if not 8 <= len(question.strip()) <= 1200 or not re.search(r"[A-Za-z]", question):
        raise Failure("Enter a research question between 8 and 1200 characters.")


class Trace:
    def __init__(self, run_id, provider, model, stop_event=None):
        self.run_id = run_id
        self.stop_event = stop_event
        self.meta = {"run_id": run_id, "provider": provider, "model": model}
        self.started = datetime.now(timezone.utc)
        self.spans = []
        self.client = None
        self.warning = ""
        try:
            self.client = opik_client()
            if self.client:
                from opik.id_helpers import generate_id
                self.span_id = generate_id
        except Exception:
            self.client = None
            self.warning = "Opik connection failed. Local trace retained."

    def check_stopped(self):
        if self.stop_event is not None and self.stop_event.is_set():
            raise ScreeningStopped()

    def wait(self, seconds):
        if self.stop_event is None:
            time.sleep(seconds)
        elif self.stop_event.wait(seconds):
            raise ScreeningStopped()

    def emit(self, name, status, elapsed=0, *, _remote=True, **fields):
        event = dict(self.meta, stage=name, status=status, duration_ms=round(elapsed*1000),
                     time=time.time(), **fields)
        folder = RUNTIME / "traces"
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / (self.run_id + ".jsonl")).open("a", encoding="utf8") as out:
            out.write(json.dumps(event) + "\n")
        if _remote and self.client:
            end = datetime.fromtimestamp(event["time"], timezone.utc)
            self.spans.append({"name": name, "parent_span_id": _active.get(),
                               "start_time": end-timedelta(seconds=elapsed), "end_time": end,
                               "metadata": {"status": status, **fields}})

    @contextmanager
    def span(self, name, **fields):
        self.check_stopped()
        start = time.monotonic()
        remote = None
        if self.client:
            remote = {"id": self.span_id(), "name": name, "parent_span_id": _active.get(),
                      "start_time": datetime.now(timezone.utc), "metadata": dict(fields)}
            self.spans.append(remote)
        token = _active.set(remote["id"] if remote else None)
        status = "ok"
        try:
            yield
        except ScreeningStopped:
            status = "cancelled"
            raise
        except Exception as exc:
            status = "error"
            fields["error_type"] = type(exc).__name__
            if isinstance(exc, RequestFailure) and exc.http_status is not None:
                fields["http_status"] = exc.http_status
            raise
        finally:
            _active.reset(token)
            self.emit(name, status, time.monotonic()-start, _remote=False, **fields)
            if remote:
                remote.update(end_time=datetime.now(timezone.utc),output={"status": status, **fields})

    def finish(self):
        if self.client:
            try:
                # Create the trace and each span once, with all data present.
                # Separate create and end messages can arrive out of order when batched.
                trace = self.client.trace(name="literature_screen", metadata=self.meta,
                                          start_time=self.started, end_time=datetime.now(timezone.utc))
                for span in self.spans:
                    trace.span(**span)
                if not self.client.flush(timeout=10):
                    self.warning = "Opik flush failed. Local trace retained."
            except Exception:
                self.warning = "Opik flush failed. Local trace retained."


def opik_client():
    from .settings import configured

    if os.getenv("SCREENER_DEMO") == "1":
        return None
    key = configured("OPIK_API_KEY")
    workspace = configured("OPIK_WORKSPACE")
    if not (key and workspace) and os.getenv("OPIK_ENABLED", "").lower() != "true":
        return None
    from opik import Opik

    return Opik(project_name=os.getenv("OPIK_PROJECT_NAME", "clinical-literature-screener"),
                workspace=workspace or None, api_key=key or None)


RETRYABLE_HTTP = {
    408: "request timed out",
    429: "rate limit or quota reached",
    500: "server error",
    502: "bad gateway",
    503: "service temporarily unavailable",
    504: "gateway timeout",
}


def request(trace, label, method, url, *, timeout=20, **kwargs):
    for attempt in range(1, 4):
        wait = 2 ** (attempt-1)
        try:
            with trace.span(label, attempt=attempt):
                response = requests.request(method, url, timeout=(5, timeout), **kwargs)
                status = response.status_code
                if status in RETRYABLE_HTTP:
                    delay = response.headers.get("Retry-After", "")
                    if delay.isdigit():
                        wait = max(wait, int(delay))
                    raise RequestFailure(f"HTTP {status} ({RETRYABLE_HTTP[status]})", status)
                if status >= 400:
                    detail = {
                        400: "request rejected as invalid",
                        401: "credentials rejected",
                        403: "access denied",
                        404: "requested resource or model unavailable",
                    }.get(status, "check configuration or access")
                    raise RequestFailure(f"HTTP {status} ({detail})", status)
                return response
        except (RequestFailure, requests.Timeout, requests.ConnectionError, TimeoutError) as exc:
            status = exc.http_status if isinstance(exc, RequestFailure) else None
            if status is not None and status not in RETRYABLE_HTTP:
                raise RequestFailure(f"{label}: {exc}.", status) from None
            detail = str(exc) if status else type(exc).__name__
            if attempt == 3 or wait > 15:
                raise RequestFailure(f"{label}: transient failure, retry budget exhausted ({detail}).",
                                     status) from None
            fields = {"http_status": status} if status else {}
            trace.emit(label, "retry", attempt=attempt, backoff_seconds=wait, **fields)
            trace.wait(wait)
        except requests.RequestException:
            raise RequestFailure(f"{label}: invalid network request.") from None
