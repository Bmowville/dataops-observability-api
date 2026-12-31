"""Accept one fixed set of weather checks from the scheduled GitHub job."""

from datetime import UTC, datetime
from typing import Annotated, Literal

import jwt
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.session import get_db
from app.models.pipeline import PipelineDefinition, PipelineRun, QualityCheck
from app.services.webhook_alerts import queue_pipeline_run_alert

router = APIRouter(tags=["weather"])
ISSUER = "https://token.actions.githubusercontent.com"
AUDIENCE = "https://dataops-observability-api.vercel.app/api/v1/weather-runs"
REPO = "Bmowville/data-engineering-lab"
JOB = f"{REPO}/.github/workflows/weather.yml@refs/heads/main"
NAME = "Four-city weather"
keys = jwt.PyJWKClient(f"{ISSUER}/.well-known/jwks", timeout=5)


class WeatherResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    outcome: Literal["passed", "download", "cities", "measurements", "storage"]


def weather_identity(
    auth: Annotated[HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))],
) -> str:
    if not auth:
        raise HTTPException(401, "Weather job identity required")
    try:
        key = keys.get_signing_key_from_jwt(auth.credentials)
        claims = jwt.decode(
            auth.credentials,
            key.key,
            algorithms=["RS256"],
            audience=AUDIENCE,
            issuer=ISSUER,
            options={"require": ["exp", "iat", "nbf", "sub"]},
        )
    except jwt.PyJWTError as exc:
        raise HTTPException(401, "Weather job identity could not be verified") from exc
    run = str(claims.get("run_id", ""))
    attempt = str(claims.get("run_attempt", ""))
    if not (
        claims.get("repository") == REPO
        and str(claims.get("repository_id")) == "1126352293"
        and str(claims.get("repository_owner_id")) == "177347643"
        and claims.get("ref") == "refs/heads/main"
        and claims.get("workflow_ref") == JOB
        and claims.get("event_name") in ("schedule", "workflow_dispatch")
        and run.isdecimal()
        and attempt.isdecimal()
    ):
        raise HTTPException(403, "Only the main weather workflow can report here")
    return f"Open-Meteo / {run}.{attempt}"


@router.post("/weather-runs")
def record_weather(
    payload: WeatherResult,
    background_tasks: BackgroundTasks,
    source: Annotated[str, Depends(weather_identity)],
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, int]:
    # Serialize retries in production. A workflow attempt may report only once.
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(1126352293)"))
    existing = db.scalar(
        select(PipelineRun).where(PipelineRun.name == NAME, PipelineRun.source_system == source)
    )
    if existing:
        return {"id": existing.id}
    if not db.scalar(select(PipelineDefinition).where(PipelineDefinition.name == NAME)):
        db.add(
            PipelineDefinition(
                name=NAME,
                owner="Data Engineering Lab",
                source_system="Open-Meteo",
                expected_cadence_minutes=360,
                stale_after_minutes=60,
                runbook_url=f"https://github.com/{REPO}/actions/workflows/weather.yml",
            )
        )
    steps = {
        "download": "Weather data received",
        "cities": "All four cities present",
        "measurements": "Measurements complete and valid",
        "storage": "SQLite and CSV saved",
    }
    ok = payload.outcome == "passed"
    run = PipelineRun(
        name=NAME,
        source_system=source,
        records_processed=4 if ok else 0,
        status="succeeded" if ok else "failed",
        finished_at=datetime.now(UTC),
        error_message=None if ok else f"Check failed - {steps[payload.outcome]}",
    )
    for stage, description in steps.items():
        failed = payload.outcome == stage
        run.quality_checks.append(
            QualityCheck(
                check_name=description,
                status="failed" if failed else "passed",
                severity="high",
            )
        )
        if failed:
            break
    db.add(run)
    db.commit()
    db.refresh(run)
    queue_pipeline_run_alert(background_tasks, settings, run)
    return {"id": run.id}
