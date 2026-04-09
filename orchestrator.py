"""
orchestrator.py
───────────────
Manages the full lifecycle of a Google Meet bot session:

  1. Start browser with persistent profile.
  2. Log in (or reuse session).
  3. Join the meeting (handling direct/knock/admin-permission flows).
  4. Enable captions.
  5. Start caption scraping and auto-save.
  6. Run two concurrent monitors:
       a. Caption scraper (forwards captions to aggregator).
       b. Auto-quit watcher (leaves when bot is alone for N seconds).
  7. On meeting end (any cause), stop scraper, export transcript, summarize.
  8. Return (transcript_path, json_path, summary_path).

Graceful shutdown
=================
  * SIGINT or SIGTERM triggers a clean shutdown:
    exports whatever was captured, then exits.
  * asyncio.wait_for enforces a hard max-duration ceiling.
"""

import asyncio
import os
import re
import signal
from pathlib import Path
from datetime import datetime
from typing import Optional, List, Dict

import pytz
from browser_automation import BrowserAutomation
from transcription import CaptionScraper, TranscriptAggregator, TranscriptMerger
from audio import AudioRecorder, AudioTranscriber
from summarizer import Summarizer
from main import Config
from main import setup_logger, ensure_dir

logger = setup_logger(__name__)

# Regex to pull the meeting code from a Google Meet URL
_MEET_ID_RE = re.compile(r"meet\.google\.com/([a-z\-]+)")


class MeetingBotOrchestrator:
    def __init__(
        self,
        headless: bool = Config.HEADLESS,
        output_dir: str = Config.EXPORT_DIR,
        max_duration: int = Config.MAX_MEETING_DURATION_SECONDS,
        openai_model: str = Config.OPENAI_MODEL,
        timezone: str = "Asia/Kolkata",
        time_format: str = "%I:%M %p",
    ):
        self.output_dir = str(Path(output_dir).resolve())
        self.max_duration = max_duration
        self._openai_model = openai_model
        self._headless = headless
        self._timezone = timezone
        self._time_format = time_format

        self._browser = BrowserAutomation(headless=headless)
        # Components are initialized in run() after meeting dir is resolved
        self._aggregator: Optional[TranscriptAggregator] = None
        self._summarizer: Optional[Summarizer] = None
        self._audio_recorder: Optional[AudioRecorder] = None
        self._audio_transcriber: Optional[AudioTranscriber] = None
        self._merger: Optional[TranscriptMerger] = None
        self._scraper: Optional[CaptionScraper] = None
        # Shared stop signal: set by auto-quit watcher OR shutdown handler
        self._stop_event: asyncio.Event = asyncio.Event()

    # ── Helpers ─────────────────────────────────────────────────────────────

    @staticmethod
    def _extract_meeting_id(url: str) -> str:
        """Extract the meeting code from a Google Meet URL, e.g. 'abc-defg-hij'."""
        m = _MEET_ID_RE.search(url)
        if m:
            return m.group(1)
        # Fallback: use a timestamp-based folder name
        return f"meeting_{datetime.now().strftime('%Y%m%d_%H%M%S')}"

    # ── Main entry ─────────────────────────────────────────────────────────

    async def run(
        self, meeting_url: str, meeting_password: Optional[str] = None
    ) -> tuple[Optional[Path], Optional[Path], Optional[Path], Optional[Path]]:
        """
        Run the bot for one meeting.

        Returns (transcript_txt_path, summary_path, audio_wav_path, meeting_dir).
        Any element may be None if export failed or summarization was skipped.
        """
        self._register_signal_handlers()

        # ── Create per-meeting export directory ──────────────────────────
        meeting_id = self._extract_meeting_id(meeting_url)
        meeting_dir = str(ensure_dir(Path(self.output_dir) / meeting_id))
        self._meeting_dir = meeting_dir
        logger.info("Meeting exports will be saved to: %s", meeting_dir)

        # ── Initialize components with meeting-specific output dir ───────
        self._aggregator = TranscriptAggregator(output_dir=meeting_dir)
        self._summarizer = Summarizer(
            api_key=Config.OPENAI_API_KEY,
            model=self._openai_model,
            output_dir=meeting_dir,
        )
        self._audio_recorder = AudioRecorder(output_dir=meeting_dir)
        self._audio_transcriber = AudioTranscriber(
            api_key=Config.OPENAI_API_KEY,
            model=Config.WHISPER_MODEL,
            language=Config.WHISPER_LANGUAGE,
            output_dir=meeting_dir,
        )
        self._merger = TranscriptMerger(output_dir=meeting_dir)

        try:
            # ── Browser start ──────────────────────────────────────────
            await self._browser.start()
            logger.info("Joining as Guest.")

            # ── Join meeting ─────────────────────────────────────────────
            await self._browser.join_meeting(meeting_url, meeting_password)
            logger.info("Bot joined meeting: %s", meeting_url)

            # ── Captions on ──────────────────────────────────────────────
            await self._browser.enable_captions()

            # ── Audio Recording ──────────────────────────────────────────
            self._audio_recorder.start()

            # ── Start scraper + auto-save ─────────────────────────────────
            self._scraper = CaptionScraper(self._browser.page, self._aggregator.add_caption)
            await self._scraper.start()
            await self._aggregator.start_auto_save(interval_seconds=60)

            # ── Run until one of: auto-quit / stop_event / max_duration ──
            await self._run_meeting_loop()

        except Exception as e:
            logger.exception("Fatal error during meeting: %s", e)
            # Attempt screenshot for debugging
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            await self._browser.take_screenshot(f"logs/error_{ts}.png")
        finally:
            await self._shutdown()

        # ── Export & Upload ──────────────────────────────────────────────
        results = await self._export_and_summarize(meeting_dir)
        
        # Upload artifacts to webhook if configured (Daytona distributed architecture)
        await self._upload_artifacts(meeting_dir)
        
        return results

    # ── Meeting loop ───────────────────────────────────────────────────────

    async def _run_meeting_loop(self) -> None:
        """
        Run caption scraper and auto-quit monitor concurrently.
        Exits when stop_event is set OR max_duration is reached.
        """
        auto_quit_task = asyncio.create_task(
            self._browser.wait_and_auto_quit(self._stop_event),
            name="auto-quit-watcher",
        )
        # Also watch for URL-based meeting-end (redirected away from meet.google.com)
        url_watch_task = asyncio.create_task(
            self._watch_for_meeting_end(),
            name="url-end-watcher",
        )
        # Monitor participants for dynamic avatar capture
        part_monitor_task = asyncio.create_task(
            self._browser.monitor_participants(str(self._meeting_dir), self._stop_event),
            name="participant-monitor",
        )

        try:
            await asyncio.wait_for(
                self._stop_event.wait(),
                timeout=float(self.max_duration),
            )
            logger.info("Stop event received – ending meeting loop")
        except asyncio.TimeoutError:
            logger.info("Max duration (%ds) reached – ending session", self.max_duration)
        finally:
            self._stop_event.set()
            for task in (auto_quit_task, url_watch_task, part_monitor_task):
                if not task.done():
                    task.cancel()

    async def _watch_for_meeting_end(self) -> None:
        """Poll the page URL; if we navigate away from meet.google.com, stop."""
        page = self._browser.page
        while not self._stop_event.is_set():
            await asyncio.sleep(10)
            try:
                if page.is_closed() or "meet.google.com" not in page.url:
                    logger.info("Page URL changed – meeting appears to have ended: %s", page.url)
                    self._stop_event.set()
                    return
            except Exception:
                self._stop_event.set()
                return

    # ── Export & summarize ─────────────────────────────────────────────────

    async def _export_and_summarize(
        self, meeting_dir: str,
    ) -> tuple[Optional[Path], Optional[Path], Optional[Path], Optional[Path]]:
        transcript = self._aggregator.get_transcript()
        count = self._aggregator.caption_count()
        logger.info("Transcript ready: %d caption(s), %d chars", count, len(transcript))

        transcript_path = summary_path = None
        wav_path = self._audio_recorder.wav_path

        # ── Whisper transcription + merge ─────────────────────────────────
        whisper_segments = None
        if Config.WHISPER_ENABLED and wav_path and Path(wav_path).exists():
            try:
                # Build a prompt hint from captured speaker names
                raw_captions = self._aggregator.get_raw_captions()
                speakers = sorted({c["speaker"] for c in raw_captions if c.get("speaker") and c["speaker"] != "Unknown"})
                prompt_hint = None
                if speakers:
                    prompt_hint = f"The speakers in this meeting are: {', '.join(speakers)}. This is a multi-speaker meeting that may include Hindi and English."
                    logger.info("Whisper prompt hint: %s", prompt_hint)

                whisper_segments = await self._audio_transcriber.transcribe(wav_path, prompt=prompt_hint)
            except Exception as e:
                logger.error("Whisper transcription failed: %s", e)

        # Build final transcript — prefer merged, fall back to caption-only
        final_transcript = transcript  # default
        if whisper_segments:
            try:
                audio_start_ms = (
                    self._audio_recorder.start_dt.timestamp() * 1000
                    if self._audio_recorder.start_dt
                    else 0
                )
                merged = self._merger.merge(
                    captions=self._aggregator.get_raw_captions(),
                    whisper_segments=whisper_segments,
                    audio_start_epoch_ms=audio_start_ms,
                )
                if merged:
                    transcript_path = self._merger.export_txt(merged)
                    self._merger.export_json(merged)
                    final_transcript = "\n".join(
                        f"[{entry['speaker']}]: {entry['text']}" for entry in merged
                    )
            except Exception as e:
                logger.error("Transcript merge failed: %s", e)

        # If no merged transcript, fall back to caption-only export
        if transcript_path is None and count > 0:
            try:
                transcript_path = self._aggregator.export_txt()
                self._aggregator.export_json()
            except Exception as e:
                logger.error("Failed to export caption transcript: %s", e)

        # ── Summarize ─────────────────────────────────────────────────────
        if final_transcript.strip():
            try:
                # Capture start time and duration for the summary header
                start_time_str = "N/A"
                duration_str = "N/A"
                if self._audio_recorder.start_dt:
                    try:
                        tz = pytz.timezone(self._timezone)
                        # Assume start_dt is naive local or UTC; convert to localized string
                        # Since we use datetime.now() in audio.py, it's local to the container (UTC)
                        start_localized = self._audio_recorder.start_dt.astimezone(tz)
                        start_time_str = start_localized.strftime(self._time_format)
                    except Exception as tz_err:
                        logger.warning("Timezone conversion failed: %s", tz_err)
                        start_time_str = self._audio_recorder.start_dt.strftime(self._time_format)

                    if self._audio_recorder.end_dt:
                        diff = self._audio_recorder.end_dt - self._audio_recorder.start_dt
                        minutes = int(diff.total_seconds() // 60)
                        seconds = int(diff.total_seconds() % 60)
                        duration_str = f"{minutes}m {seconds}s"

                summary = await self._summarizer.summarize(
                    final_transcript,
                    start_time=start_time_str,
                    duration=duration_str
                )
                if summary:
                    summary_path = self._summarizer.save_summary(summary)
            except Exception as e:
                logger.error("Summarization failed: %s", e)
        elif count == 0:
            logger.warning("No captions or Whisper segments were captured.")

        return transcript_path, summary_path, wav_path, Path(meeting_dir)

    # ── Artifact Upload ──────────────────────────────────────────────────────
    
    async def _upload_artifacts(self, meeting_dir: str) -> bool:
        """Zip the meeting directory and upload it to the Main Server webhook."""
        webhook_url = os.environ.get("MAIN_SERVER_WEBHOOK_URL")
        # Ensure url does not have trailing slash if empty
        if not webhook_url:
            logger.info("No MAIN_SERVER_WEBHOOK_URL configured. Skipping artifact upload.")
            return False

        meeting_id = os.environ.get("MEETING_ID") or Path(meeting_dir).name
        zip_path = Path(meeting_dir).with_suffix(".zip")
        logger.info("Zipping artifacts from %s to %s", meeting_dir, zip_path)
        try:
            import shutil
            shutil.make_archive(str(zip_path.with_suffix("")), 'zip', meeting_dir)
        except Exception as e:
            logger.error("Failed to zip artifacts: %s", e)
            return False

        logger.info("Uploading %s to webhook: %s", zip_path, webhook_url)
        try:
            import aiohttp
            async with aiohttp.ClientSession() as session:
                with open(zip_path, "rb") as f:
                    data = aiohttp.FormData()
                    data.add_field("file", f, filename=zip_path.name, content_type="application/zip")
                    data.add_field("meeting_id", meeting_id)
                    
                    async with session.post(webhook_url, data=data) as response:
                        if response.status in (200, 201):
                            logger.info("Artifact upload successful.")
                            return True
                        else:
                            text = await response.text()
                            logger.error("Artifact upload failed: %d - %s", response.status, text)
                            return False
        except Exception as e:
            logger.error("Exception during artifact upload: %s", e)
            return False

    # ── Shutdown ───────────────────────────────────────────────────────────

    async def _shutdown(self) -> None:
        """Stop all sub-components cleanly."""
        self._stop_event.set()
        
        # Stop audio recording synchronously
        self._audio_recorder.stop()
        
        if self._aggregator:
            await self._aggregator.stop_auto_save()
        if self._scraper:
            await self._scraper.stop()
        if self._browser:
            # Capture avatars BEFORE leaving — the DOM must still be alive
            try:
                if hasattr(self, "_meeting_dir") and self._meeting_dir:
                    await self._browser.capture_participant_avatars(self._meeting_dir)
            except Exception as e:
                logger.warning("Avatar capture during shutdown failed: %s", e)
            try:
                await self._browser.end_meeting()
            except Exception:
                pass
            await self._browser.stop()

    def _register_signal_handlers(self) -> None:
        """Register SIGINT / SIGTERM to set the stop_event for graceful shutdown."""
        loop = asyncio.get_event_loop()

        def _handle_signal(sig_name: str):
            logger.info("Signal %s received – initiating graceful shutdown …", sig_name)
            self._stop_event.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, lambda s=sig.name: _handle_signal(s))
            except NotImplementedError:
                # Windows does not support add_signal_handler for SIGTERM
                pass