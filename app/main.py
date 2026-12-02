"""FastAPI application for single-trial lag-correlation analysis."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import service
from .db import Store
from .service import Reading, TrialExists, TrialNotFound


class TrialCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trial_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._-]+$")
    max_lag: int = Field(ge=1, le=30, description="max lag L in minutes, 1..30")


class ReadingIn(BaseModel):
    """One minute reading: either a value or an explicit missing marker."""

    model_config = ConfigDict(extra="forbid")

    minute: datetime
    value: float | None = None
    missing: bool = False

    @field_validator("minute")
    @classmethod
    def _minute_aligned(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        value = value.astimezone(timezone.utc)
        if value.second or value.microsecond:
            raise ValueError("minute must be aligned to the minute")
        return value

    @model_validator(mode="after")
    def _value_xor_missing(self) -> "ReadingIn":
        if self.missing:
            if self.value is not None:
                raise ValueError("a missing reading must not carry a value")
        elif self.value is None:
            raise ValueError("a non-missing reading requires a value")
        elif not (-1e9 < self.value < 1e9):
            raise ValueError("value out of range")
        return self

    def to_reading(self) -> Reading:
        return Reading(
            minute=self.minute, value=self.value, missing=self.missing
        )


class ReadingsIn(BaseModel):
    """Backfill, value change and mark-as-missing all use this payload."""

    model_config = ConfigDict(extra="forbid")

    steam_flow: list[ReadingIn] = Field(default_factory=list)
    moisture: list[ReadingIn] = Field(default_factory=list)

    @model_validator(mode="after")
    def _no_duplicate_minutes(self) -> "ReadingsIn":
        for name, readings in (("steam_flow", self.steam_flow),
                               ("moisture", self.moisture)):
            minutes = [reading.minute for reading in readings]
            if len(minutes) != len(set(minutes)):
                raise ValueError(f"{name} contains duplicate minutes")
        return self


class Correlation(BaseModel):
    lag: int
    pearson: float | None


class SummaryOut(BaseModel):
    trial_id: str
    max_lag: int
    sample_count: int
    correlations: list[Correlation]
    updated_at: str


class TrialOut(BaseModel):
    trial_id: str
    max_lag: int
    created_at: str


class ReadingsOut(SummaryOut):
    applied: dict[str, int]


def get_store(request: Request) -> Store:
    return request.app.state.store


StoreDep = Annotated[Store, Depends(get_store)]


def create_app(store: Store | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if store is not None:
            app.state.store = store
            app.state.owns_store = False
        else:
            app.state.store = Store(
                os.environ.get("DB_PATH", "./data/trial.db")
            )
            app.state.owns_store = True
        try:
            yield
        finally:
            if app.state.owns_store:
                app.state.store.close()

    app = FastAPI(
        title="Paper machine trial lag analysis",
        version="1.0.0",
        lifespan=lifespan,
    )

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/trials", response_model=TrialOut, status_code=status.HTTP_201_CREATED)
    def create_trial(payload: TrialCreate, store: StoreDep) -> dict:
        try:
            return service.create_trial(store, payload.trial_id, payload.max_lag)
        except TrialExists:
            raise HTTPException(
                status_code=409,
                detail=f"trial '{payload.trial_id}' already exists",
            )

    @app.get("/trials/{trial_id}", response_model=TrialOut)
    def get_trial(trial_id: str, store: StoreDep) -> dict:
        try:
            return service.get_trial(store, trial_id)
        except TrialNotFound:
            raise HTTPException(status_code=404, detail=f"trial '{trial_id}' not found")

    @app.put("/trials/{trial_id}/readings", response_model=ReadingsOut)
    def put_readings(
        trial_id: str, payload: ReadingsIn, store: StoreDep
    ) -> dict:
        try:
            return service.apply_readings(
                store,
                trial_id,
                [reading.to_reading() for reading in payload.steam_flow],
                [reading.to_reading() for reading in payload.moisture],
            )
        except TrialNotFound:
            raise HTTPException(status_code=404, detail=f"trial '{trial_id}' not found")

    @app.get("/trials/{trial_id}/analysis", response_model=SummaryOut)
    def analysis(trial_id: str, store: StoreDep) -> dict:
        try:
            return service.analyze(store, trial_id)
        except TrialNotFound:
            raise HTTPException(status_code=404, detail=f"trial '{trial_id}' not found")

    return app


app = create_app()
