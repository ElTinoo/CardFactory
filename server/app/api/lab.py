"""Laboratory API (session required): drafts, test sets, trials, blind rating (app/lab.py)."""

import sqlite3
from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app import lab
from app.api import protected
from app.api.generation import available_note_types
from app.config import Settings
from app.deps import Clock, db_conn, get_app_settings, get_clock

Conn = Annotated[sqlite3.Connection, Depends(db_conn)]
AppSettings = Annotated[Settings, Depends(get_app_settings)]
Now = Annotated[Clock, Depends(get_clock)]


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except lab.LabError as exc:
        raise HTTPException(exc.status, str(exc)) from None


class DraftNew(BaseModel):
    profile_id: int
    label: str | None = Field(default=None, max_length=120)


class DraftEdit(BaseModel):
    label: str | None = Field(default=None, max_length=120)
    spec: dict


class TestSetNew(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    mode: Literal["random", "manual"]
    size: int = 0
    document_ids: list[int] = []
    chunk_ids: list[int] = []


class VariantRef(BaseModel):
    kind: Literal["profile", "draft"]
    id: int
    lessons: bool = True  # with the lessons of the profile (a draft: of its profile), as a real generation (app/lessons.py)


class TrialNew(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    test_set_id: int
    variants: list[VariantRef] = Field(min_length=1, max_length=2)


class Rating(BaseModel):
    item_id: int
    variant: int
    card: int
    rating: Literal["keep", "edit", "reject"] | None


class Preference(BaseModel):
    item_id: int
    preference: Literal["0", "1", "tie"] | None = None
    note: str | None = Field(default=None, max_length=2000)


@protected.get("/lab/drafts", tags=["lab"])
def drafts(conn: Conn) -> list[dict]:
    return lab.list_drafts(conn)


@protected.post("/lab/drafts", status_code=201, tags=["lab"])
def new_draft(body: DraftNew, conn: Conn, clock: Now) -> dict:
    return _call(lab.create_draft, conn, body.profile_id, body.label, clock())


@protected.get("/lab/drafts/{draft_id}", tags=["lab"])
def get_draft(draft_id: int, conn: Conn) -> dict:
    return _call(lab.get_draft, conn, draft_id)


@protected.put("/lab/drafts/{draft_id}", tags=["lab"])
def edit_draft(draft_id: int, body: DraftEdit, conn: Conn, clock: Now) -> dict:
    return _call(lab.update_draft, conn, draft_id, body.label, body.spec, clock())


@protected.delete("/lab/drafts/{draft_id}", status_code=204, tags=["lab"])
def delete_draft(draft_id: int, conn: Conn) -> None:
    _call(lab.delete_draft, conn, draft_id)


@protected.post("/lab/drafts/{draft_id}/adopt", tags=["lab"])
def adopt_draft(draft_id: int, conn: Conn, clock: Now) -> dict:
    return {"profile_id": _call(lab.adopt_draft, conn, draft_id, clock())}


@protected.get("/lab/sets", tags=["lab"])
def test_sets(conn: Conn) -> list[dict]:
    return lab.list_test_sets(conn)


@protected.post("/lab/sets", status_code=201, tags=["lab"])
def new_test_set(body: TestSetNew, conn: Conn, clock: Now) -> dict:
    return _call(lab.create_test_set, conn, name=body.name, mode=body.mode, now=clock(), size=body.size,
                 document_ids=body.document_ids, chunk_ids=body.chunk_ids)


@protected.get("/lab/sets/{set_id}", tags=["lab"])
def get_test_set(set_id: int, conn: Conn) -> dict:
    return _call(lab.get_test_set, conn, set_id)


@protected.delete("/lab/sets/{set_id}", status_code=204, tags=["lab"])
def delete_test_set(set_id: int, conn: Conn) -> None:
    _call(lab.delete_test_set, conn, set_id)


@protected.get("/lab/trials", tags=["lab"])
def trials(conn: Conn) -> list[dict]:
    return lab.list_trials(conn)


@protected.post("/lab/trials", status_code=201, tags=["lab"])
def new_trial(body: TrialNew, request: Request, conn: Conn, settings: AppSettings, clock: Now) -> dict:
    available = available_note_types(request)
    return _call(lab.start_trial, conn, name=body.name, test_set_id=body.test_set_id,
                 variants=[v.model_dump() for v in body.variants], available=available, settings=settings, now=clock())


@protected.get("/lab/trials/{trial_id}", tags=["lab"])
def get_trial(trial_id: int, conn: Conn) -> dict:
    return _call(lab.get_trial, conn, trial_id)


@protected.put("/lab/trials/{trial_id}/rating", status_code=204, tags=["lab"])
def rate(trial_id: int, body: Rating, conn: Conn) -> None:
    _call(lab.rate, conn, trial_id, body.item_id, body.variant, body.card, body.rating)


@protected.put("/lab/trials/{trial_id}/preference", status_code=204, tags=["lab"])
def prefer(trial_id: int, body: Preference, conn: Conn) -> None:
    _call(lab.prefer, conn, trial_id, body.item_id, body.preference, body.note)


@protected.post("/lab/trials/{trial_id}/reveal", tags=["lab"])
def reveal(trial_id: int, conn: Conn) -> dict:
    return _call(lab.reveal, conn, trial_id)


@protected.delete("/lab/trials/{trial_id}", status_code=204, tags=["lab"])
def delete_trial(trial_id: int, conn: Conn) -> None:
    _call(lab.delete_trial, conn, trial_id)
