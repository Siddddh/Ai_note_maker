"""
server.py
─────────
Consolidated module for the API server, database, schemas, Celery tasks,
and Google Cloud Run job management.

Run with: uvicorn server:app --host 0.0.0.0 --port 8000
"""

import os
import asyncio
import shutil
import logging
from typing import Optional
from datetime import datetime
from pathlib import Path
from contextlib import asynccontextmanager

from fastapi import FastAPI, Depends, HTTPException, UploadFile, File, Form, BackgroundTasks
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, Column, Integer, String, DateTime
from sqlalchemy.orm import declarative_base, sessionmaker, Session
from celery import Celery
from google.cloud import run_v2

from main import Config

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ══════════════════════════════════════════════════════════════════════════════
# Database
# ══════════════════════════════════════════════════════════════════════════════

os.makedirs("/app/data", exist_ok=True)
SQLALCHEMY_DATABASE_URL = "sqlite:////app/data/scheduler.db"
engine = create_engine(SQLALCHEMY_DATABASE_URL, connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ── DB Model ──────────────────────────────────────────────────────────────────

class ScheduledMeeting(Base):
    __tablename__ = "scheduled_meetings"
    id = Column(Integer, primary_key=True, index=True)
    meeting_url = Column(String, index=True, nullable=False)
    scheduled_time = Column(DateTime, index=True, nullable=False)
    password = Column(String, nullable=True)
    status = Column(String, default="pending")
    timezone = Column(String, default="Asia/Kolkata")
    time_format = Column(String, default="%I:%M %p")
    created_at = Column(DateTime, default=datetime.utcnow)


# ── Pydantic Schemas ──────────────────────────────────────────────────────────

class MeetingCreate(BaseModel):
    password: Optional[str] = Field(None, description="Optional meeting password")
    timezone: str = Field("Asia/Kolkata", description="Timezone (e.g. Asia/Kolkata)")
    time_format: str = Field("%I:%M %p", description="Python strftime format for summary")


class MeetingResponse(BaseModel):
    id: int
    meeting_url: str
    scheduled_time: datetime
    password: Optional[str]
    status: str
    timezone: str
    time_format: str
    created_at: datetime

    class Config:
        from_attributes = True


# ══════════════════════════════════════════════════════════════════════════════
# Cloud Run Manager
# ══════════════════════════════════════════════════════════════════════════════

class CloudRunManager:
    def __init__(self):
        self.project_id = os.environ.get("GCP_PROJECT_ID")
        self.region = os.environ.get("GCP_REGION", "us-central1")
        self.job_name = os.environ.get("GCP_CLOUD_RUN_JOB_NAME", "ai-note-maker-worker")

    def _is_configured(self) -> bool:
        if not self.project_id:
            return False
        return True

    async def trigger_job_for_meeting(self, meeting_url: str, meeting_id: str, password: Optional[str] = None) -> Optional[str]:
        if not self._is_configured():
            return None

        logger.info(f"Triggering Cloud Run Job '{self.job_name}' for meeting: {meeting_id}")
        try:
            client = run_v2.JobsAsyncClient()
            job_path = client.job_path(self.project_id, self.region, self.job_name)

            env_overrides = [
                run_v2.EnvVar(name="MEETING_URL", value=meeting_url),
                run_v2.EnvVar(name="MEETING_ID", value=meeting_id),
                run_v2.EnvVar(name="MODE", value="worker"),
            ]
            if password:
                env_overrides.append(run_v2.EnvVar(name="MEETING_PASSWORD", value=password))
            webhook_url = os.environ.get("MAIN_SERVER_WEBHOOK_URL")
            if webhook_url:
                env_overrides.append(run_v2.EnvVar(name="MAIN_SERVER_WEBHOOK_URL", value=webhook_url))

            overrides = run_v2.RunJobRequest.Overrides(
                container_overrides=[run_v2.RunJobRequest.Overrides.ContainerOverride(env=env_overrides)]
            )
            request = run_v2.RunJobRequest(name=job_path, overrides=overrides)
            operation = await client.run_job(request=request)

            execution_id = operation.operation.name
            logger.info(f"Cloud Run Job triggered successfully! Execution ID: {execution_id}")
            return execution_id
        except Exception as e:
            logger.error(f"Exception while triggering Cloud Run Job: {e}")
            return None


cloud_run_manager = CloudRunManager()

# ══════════════════════════════════════════════════════════════════════════════
# Celery Tasks
# ══════════════════════════════════════════════════════════════════════════════

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
celery_app = Celery("meet_tasks", broker=REDIS_URL, backend=REDIS_URL)


@celery_app.task(name="tasks.run_meeting_bot")
def run_meeting_bot(meeting_id: int, meeting_url: str, password: str = None, timezone: str = "Asia/Kolkata", time_format: str = "%I:%M %p"):
    logger.info(f"Worker picked up meeting {meeting_id} at {meeting_url}")

    async def _execute():
        # Cloud Run disabled — running bot locally for reliable residential IP access.
        # To re-enable Cloud Run in the future, uncomment the block below.
        # if cloud_run_manager._is_configured():
        #     logger.info("Cloud Run is configured. Triggering Cloud Run Job for meeting.")
        #     execution_id = await cloud_run_manager.trigger_job_for_meeting(
        #         meeting_url=meeting_url, meeting_id=str(meeting_id), password=password
        #     )
        #     if execution_id:
        #         logger.info(f"Successfully handed off meeting {meeting_id} to Cloud Run. Execution: {execution_id}")
        #         return {"status": "provisioned", "execution_id": execution_id, "mode": "distributed"}
        #     else:
        #         logger.error("Failed to trigger Cloud Run job. Falling back to local execution.")

        # Local fallback
        from orchestrator import MeetingBotOrchestrator
        logger.info("Running meeting bot locally...")
        bot = MeetingBotOrchestrator(
            headless=Config.HEADLESS,
            output_dir=Config.EXPORT_DIR,
            max_duration=Config.MAX_MEETING_DURATION_SECONDS,
            openai_model=Config.OPENAI_MODEL,
            timezone=timezone,
            time_format=time_format,
        )
        try:
            results = await bot.run(meeting_url, password)
            transcript_path = results[0]
            meeting_dir = results[3]
            logger.info(f"Bot finished for {meeting_url}: {meeting_dir}")
            return {"status": "success", "transcript": str(transcript_path), "mode": "local"}
        except Exception as e:
            logger.error(f"Bot failed for {meeting_url}: {e}", exc_info=True)
            return {"status": "failed", "error": str(e), "mode": "local"}

    return asyncio.run(_execute())


# ══════════════════════════════════════════════════════════════════════════════
# FastAPI Application
# ══════════════════════════════════════════════════════════════════════════════

Base.metadata.create_all(bind=engine)


async def poll_meetings():
    logger.info("Meeting poller started")
    while True:
        try:
            db = SessionLocal()
            now = datetime.now()
            meetings = db.query(ScheduledMeeting).filter(
                ScheduledMeeting.status == "pending",
                ScheduledMeeting.scheduled_time <= now
            ).all()

            if meetings:
                logger.info(f"Poller found {len(meetings)} pending meetings to start")
            for m in meetings:
                m.status = "running"
                db.commit()
                run_meeting_bot.delay(m.id, m.meeting_url, m.password, m.timezone, m.time_format)
                logger.info(f"Enqueued meeting {m.id} to Celery worker")
        except Exception as e:
            logger.error(f"Error in meeting poller: {e}")
        finally:
            if 'db' in locals():
                db.close()
        await asyncio.sleep(20)


@asynccontextmanager
async def lifespan(app: FastAPI):
    poller = asyncio.create_task(poll_meetings())
    yield
    poller.cancel()


app = FastAPI(lifespan=lifespan, title="AI Note Maker API")


@app.post("/schedule", response_model=MeetingResponse)
def schedule_meeting(meeting: MeetingCreate, db: Session = Depends(get_db)):
    db_meeting = ScheduledMeeting(
        meeting_url=meeting.meeting_url,
        scheduled_time=meeting.scheduled_time.replace(tzinfo=None),
        password=meeting.password,
        timezone=meeting.timezone,
        time_format=meeting.time_format,
        status="pending"
    )
    db.add(db_meeting)
    db.commit()
    db.refresh(db_meeting)
    return db_meeting


@app.get("/meetings", response_model=list[MeetingResponse])
def list_meetings(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    return db.query(ScheduledMeeting).offset(skip).limit(limit).all()


@app.delete("/meetings/{meeting_id}")
def delete_meeting(meeting_id: int, db: Session = Depends(get_db)):
    meeting = db.query(ScheduledMeeting).filter(ScheduledMeeting.id == meeting_id).first()
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")
    db.delete(meeting)
    db.commit()
    return {"message": "Meeting deleted"}


# ── Cloud Run Webhook Receiver ────────────────────────────────────────────────

@app.post("/webhook/meeting-completed")
async def meeting_completed_webhook(
    background_tasks: BackgroundTasks,
    meeting_id: str = Form(...),
    file: UploadFile = File(...),
    db: Session = Depends(get_db)
):
    logger.info(f"Received webhook for meeting_id: {meeting_id}")

    exports_dir = Path("exports")
    exports_dir.mkdir(exist_ok=True)

    zip_path = exports_dir / file.filename
    try:
        with open(zip_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
        logger.info(f"Saved artifacts zip to {zip_path}")
        extract_dir = exports_dir / meeting_id
        shutil.unpack_archive(zip_path, extract_dir)
        logger.info(f"Extracted artifacts to {extract_dir}")
        os.remove(zip_path)
    except Exception as e:
        logger.error(f"Failed to process uploaded artifacts: {e}")
        raise HTTPException(status_code=500, detail="Failed to process artifacts")

    if meeting_id.isdigit():
        db_meeting = db.query(ScheduledMeeting).filter(ScheduledMeeting.id == int(meeting_id)).first()
        if db_meeting:
            db_meeting.status = "completed"
            db.commit()
            logger.info(f"Marked scheduled meeting {meeting_id} as completed.")

    return {"status": "success", "message": "Artifacts received."}
