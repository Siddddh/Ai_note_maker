import asyncio
from datetime import datetime
import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI, Depends, HTTPException, UploadFile, File, Form, BackgroundTasks
from sqlalchemy.orm import Session
import shutil
import os
from pathlib import Path

from database import engine, Base, get_db
from models.meeting import ScheduledMeeting
from schemas import MeetingCreate, MeetingResponse
from tasks import celery_app, run_meeting_bot

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Create tables
Base.metadata.create_all(bind=engine)

async def poll_meetings():
    """Background task to poll DB for meetings to run."""
    logger.info("Meeting poller started")
    while True:
        try:
            from database import SessionLocal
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
                run_meeting_bot.delay(m.id, m.meeting_url, m.password)
                logger.info(f"Enqueued meeting {m.id} to Celery worker")
                
        except Exception as e:
            logger.error(f"Error in meeting poller: {e}")
        finally:
            if 'db' in locals():
                db.close()
            
        await asyncio.sleep(20) # check every 20 seconds

@asynccontextmanager
async def lifespan(app: FastAPI):
    poller = asyncio.create_task(poll_meetings())
    yield
    poller.cancel()

app = FastAPI(lifespan=lifespan, title="AI Note Maker API")

@app.post("/schedule", response_model=MeetingResponse)
def schedule_meeting(meeting: MeetingCreate, db: Session = Depends(get_db)):
    # scheduled_time is assumed to be local time according to the server matching `now()`
    db_meeting = ScheduledMeeting(
        meeting_url=meeting.meeting_url,
        scheduled_time=meeting.scheduled_time.replace(tzinfo=None), # strip timezone for sqlite
        password=meeting.password,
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
    """
    Receives zipped artifacts from an ephemeral Cloud Run worker after a meeting finishes.
    """
    logger.info(f"Received webhook for meeting_id: {meeting_id}")
    
    # Save the zipped artifacts
    exports_dir = Path("exports")
    exports_dir.mkdir(exist_ok=True)
    
    zip_path = exports_dir / file.filename
    try:
        with open(zip_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
        logger.info(f"Saved artifacts zip to {zip_path}")
        
        # Unzip the contents
        extract_dir = exports_dir / meeting_id
        shutil.unpack_archive(zip_path, extract_dir)
        logger.info(f"Extracted artifacts to {extract_dir}")
        
        # Clean up the zip
        os.remove(zip_path)
    except Exception as e:
        logger.error(f"Failed to process uploaded artifacts: {e}")
        raise HTTPException(status_code=500, detail="Failed to process artifacts")

    # Update Database status
    if meeting_id.isdigit():
        db_meeting = db.query(ScheduledMeeting).filter(ScheduledMeeting.id == int(meeting_id)).first()
        if db_meeting:
            db_meeting.status = "completed"
            db.commit()
            logger.info(f"Marked scheduled meeting {meeting_id} as completed.")

    return {"status": "success", "message": "Artifacts received."}
