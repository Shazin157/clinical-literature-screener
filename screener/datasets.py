"""Validate and manage the dataset used by new local retrieval runs."""

import json
import re
from pathlib import Path

from pydantic import BaseModel, Field, StringConstraints, ValidationError
from typing import Annotated

from .core import ROOT, Failure, Record
from .settings import configured, save

SETTING = "LOCAL_DATASET"
DEFAULT_NAME = "synthetic_clinical_abstracts.json"
DEFAULT_PATH = ROOT / "data" / DEFAULT_NAME
MAX_BYTES = 2 * 1024 * 1024
MAX_RECORDS = 40
ID = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9_.:-]{1,100}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class LocalAbstract(BaseModel):
    record_id: ID
    title: Text
    publication_year: int | None = Field(default=None, ge=1000, le=9999, strict=True)
    abstract: Text
    publication_types: list[Text] = Field(default_factory=list)


class Dataset(BaseModel):
    records: list[LocalAbstract] = Field(min_length=1, max_length=MAX_RECORDS)

    def as_records(self):
        return [
            Record(id=item.record_id, origin="Synthetic", via="Local RAG", title=item.title,
                   year=item.publication_year, abstract=item.abstract, url="local#"+item.record_id,
                   types=", ".join(item.publication_types))
            for item in self.records
        ]


def parse(raw):
    if len(raw) > MAX_BYTES:
        raise Failure("The dataset exceeds the 2 MB upload limit.")
    try:
        dataset = Dataset.model_validate_json(raw.decode("utf-8-sig"))
    except (UnicodeError, ValidationError) as exc:
        field = ".".join(str(part) for part in exc.errors(include_input=False)[0]["loc"]) if isinstance(exc, ValidationError) else ""
        detail = f" Check {field}." if field else ""
        raise Failure(f"Use the supplied UTF-8 JSON format with 1–{MAX_RECORDS} records.{detail}") from None
    ids = {record.record_id.casefold() for record in dataset.records}
    if len(ids) != len(dataset.records):
        raise Failure("Each local record needs a unique record_id.")
    if not any(re.search(r"\b\w{2,}\b", record.title + " " + record.abstract) for record in dataset.records):
        raise Failure("The dataset needs indexable text in its titles or abstracts.")
    return dataset


def active_dataset(path=None):
    if path is not None:
        path = Path(path)
        return path.name, parse(path.read_bytes())
    saved = configured(SETTING, None)
    if saved is None:
        return DEFAULT_NAME, parse(DEFAULT_PATH.read_bytes())
    if not saved:
        return None, None
    entry = json.loads(saved)
    return entry["name"], parse(entry["dataset"].encode("utf8"))


def replace_dataset(name, raw):
    dataset = parse(raw)
    name = re.sub(r"[^\w .-]", "_", name)[-140:] or "Uploaded dataset"
    save({SETTING: json.dumps({"name": name, "dataset": raw.decode("utf-8-sig")})})
    return name, dataset


def remove_dataset():
    # An explicit empty selection prevents the bundled dataset from reappearing.
    save({SETTING: ""})


def restore_dataset():
    return replace_dataset(DEFAULT_NAME, DEFAULT_PATH.read_bytes())
