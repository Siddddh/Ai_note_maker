"""
audio.py
────────
Consolidated module for audio recording and transcription:
  - AudioRecorder:     PyAudio-based WAV recording during the meeting
  - AudioTranscriber:  Post-meeting Whisper transcription via OpenAI API
"""

import asyncio
import json
import math
import wave
import time
import threading
from datetime import datetime
from pathlib import Path

import pyaudio
from openai import AsyncOpenAI, RateLimitError, APIError
from pydub import AudioSegment

from main import Config
from main import setup_logger, ensure_dir

logger = setup_logger(__name__)

# ══════════════════════════════════════════════════════════════════════════════
# Audio Recorder
# ══════════════════════════════════════════════════════════════════════════════

class AudioRecorder:
    def __init__(self, output_dir: Path | str, channels: int = 1, rate: int = 44100):
        self._output_dir = Path(output_dir)
        ensure_dir(self._output_dir)
        self.channels = channels
        self.rate = rate
        
        self.is_recording = False
        self._process = None
        
        self.start_dt = None
        self.end_dt = None
        self.wav_path = None
        self.txt_path = None

    def start(self) -> None:
        logger.info("Starting audio recorder via PulseAudio parec...")
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.wav_path = self._output_dir / f"meeting_audio_{stamp}.wav"
        self.txt_path = self._output_dir / f"meeting_audio_{stamp}.txt"
        
        import subprocess
        try:
            # Tell parec to record directly from BotSpeaker's monitor channel to a WAV file
            cmd = [
                "parec",
                "-d", "BotSpeaker.monitor",
                "--file-format=wav",
                str(self.wav_path)
            ]
            self._process = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE
            )
            self.is_recording = True
            self.start_dt = datetime.now()
            logger.info(f"Audio recording started (parec PID: {self._process.pid}). Saving to {self.wav_path}")
        except Exception as e:
            logger.error(f"Failed to start parec for audio recording: {e}", exc_info=True)

    def stop(self) -> tuple[Path | None, Path | None]:
        if not self.is_recording:
            return None, None
            
        logger.info("Stopping audio recorder...")
        self.is_recording = False
        self.end_dt = datetime.now()
        
        if self._process:
            try:
                self._process.terminate()
                self._process.wait(timeout=5.0)
            except Exception as e:
                logger.error(f"Error terminating parec process: {e}")
                self._process.kill()

        if self.wav_path and self.start_dt and self.end_dt:
            try:
                duration_sec = (self.end_dt - self.start_dt).total_seconds()
                content = (
                    f"Audio Recording Information\n"
                    f"===========================\n"
                    f"Start Time: {self.start_dt.strftime('%Y-%m-%d %H:%M:%S')}\n"
                    f"End Time:   {self.end_dt.strftime('%Y-%m-%d %H:%M:%S')}\n"
                    f"Duration:   {duration_sec:.2f} seconds\n"
                )
                with open(self.txt_path, 'w', encoding='utf-8') as f:
                    f.write(content)
                logger.info(f"Audio timestamps saved: {self.txt_path}")
            except Exception as e:
                logger.error(f"Failed to save timestamps text file: {e}")
                self.txt_path = None
                
        return self.wav_path, self.txt_path


# ══════════════════════════════════════════════════════════════════════════════
# Audio Transcriber (Whisper)
# ══════════════════════════════════════════════════════════════════════════════

_MAX_FILE_SIZE_BYTES = 25 * 1024 * 1024  # 25 MB OpenAI limit
_MAX_RETRIES = 4
_BASE_BACKOFF = 2  # seconds


class AudioTranscriber:
    def __init__(
        self,
        api_key: str = Config.OPENAI_API_KEY,
        model: str = Config.WHISPER_MODEL,
        language: str = Config.WHISPER_LANGUAGE,
        output_dir: str = Config.EXPORT_DIR,
    ):
        self._client = AsyncOpenAI(api_key=api_key) if api_key else None
        self._model = model
        self._language = language
        self._output_dir = Path(output_dir)
        ensure_dir(self._output_dir)

        if not api_key:
            logger.warning("OPENAI_API_KEY not set — Whisper transcription will be skipped.")

    async def transcribe(self, audio_path: Path | str, prompt: str | None = None) -> list[dict] | None:
        if not self._client:
            logger.info("Skipping Whisper transcription (no API key).")
            return None

        audio_path = Path(audio_path)
        if not audio_path.exists():
            logger.error("Audio file not found: %s", audio_path)
            return None

        file_size = audio_path.stat().st_size
        if file_size == 0:
            logger.warning("Audio file is empty: %s", audio_path)
            return None

        logger.info("Starting transcription of %s (%.1f MB, model=%s)", audio_path, file_size / 1024 / 1024, self._model)
        if prompt:
            logger.info("Using prompt hint: %s", prompt[:200])

        if file_size > _MAX_FILE_SIZE_BYTES:
            return await self._transcribe_chunked(audio_path, prompt=prompt)
        else:
            return await self._transcribe_single(audio_path, time_offset=0.0, prompt=prompt)

    def save_segments(self, segments: list[dict], path: Path | str | None = None) -> Path:
        if path is None:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            path = self._output_dir / f"whisper_transcript_{stamp}.json"
        path = Path(path)
        ensure_dir(path.parent)
        path.write_text(json.dumps(segments, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info("Whisper segments saved to %s (%d segments)", path, len(segments))
        return path

    async def _transcribe_single(self, audio_path: Path, time_offset: float = 0.0, prompt: str | None = None) -> list[dict] | None:
        for attempt in range(_MAX_RETRIES):
            try:
                with open(audio_path, "rb") as f:
                    api_kwargs = {
                        "model": self._model,
                        "file": f,
                        "response_format": "verbose_json",
                        "timestamp_granularities": ["segment"],
                    }
                    if self._language and self._language.lower() != "auto":
                        api_kwargs["language"] = self._language
                    if prompt:
                        api_kwargs["prompt"] = prompt
                    response = await self._client.audio.transcriptions.create(**api_kwargs)

                segments = []
                hallucinations = {"you", "you.", "thank you.", "thank you", "subtitles by", "subtitle by"}
                for seg in (response.segments or []):
                    text = seg.text.strip()
                    if text.lower() in hallucinations and (seg.end - seg.start) < 3.0:
                        logger.debug("Filtered Whisper hallucination: '%s' (%.2fs)", text, seg.end - seg.start)
                        continue
                    segments.append({"start": round(seg.start + time_offset, 2), "end": round(seg.end + time_offset, 2), "text": text})

                logger.info("Whisper returned %d segments for %s", len(segments), audio_path.name)
                return segments

            except RateLimitError:
                wait = _BASE_BACKOFF ** (attempt + 1)
                logger.warning("Whisper rate limited — retrying in %ds (attempt %d/%d)", wait, attempt + 1, _MAX_RETRIES)
                await asyncio.sleep(wait)
            except APIError as e:
                wait = _BASE_BACKOFF ** (attempt + 1)
                logger.error("Whisper API error: %s — retrying in %ds", e, wait)
                await asyncio.sleep(wait)
            except Exception as e:
                logger.exception("Unexpected error during Whisper transcription: %s", e)
                return None

        logger.error("All %d Whisper retries exhausted for %s", _MAX_RETRIES, audio_path.name)
        return None

    async def _transcribe_chunked(self, audio_path: Path, prompt: str | None = None) -> list[dict] | None:
        logger.info("Audio file exceeds 25 MB — splitting into chunks …")
        try:
            audio = AudioSegment.from_wav(str(audio_path))
        except Exception as e:
            logger.error("Failed to load audio with pydub: %s", e)
            return None

        file_size = audio_path.stat().st_size
        duration_ms = len(audio)
        if duration_ms == 0:
            return None

        bytes_per_ms = file_size / duration_ms
        chunk_size_mb = Config.WHISPER_CHUNK_SIZE_MB
        chunk_duration_ms = int((chunk_size_mb * 1024 * 1024) / bytes_per_ms)
        num_chunks = math.ceil(duration_ms / chunk_duration_ms)
        logger.info("Splitting into %d chunk(s) of ~%ds each", num_chunks, chunk_duration_ms / 1000)

        all_segments = []
        tmp_dir = self._output_dir / "_whisper_chunks"
        ensure_dir(tmp_dir)

        try:
            for i in range(num_chunks):
                start_ms = i * chunk_duration_ms
                end_ms = min((i + 1) * chunk_duration_ms, duration_ms)
                chunk = audio[start_ms:end_ms]
                chunk_path = tmp_dir / f"chunk_{i:03d}.wav"
                chunk.export(str(chunk_path), format="wav")

                time_offset = start_ms / 1000.0
                segments = await self._transcribe_single(chunk_path, time_offset=time_offset, prompt=prompt)
                if segments:
                    all_segments.extend(segments)
                chunk_path.unlink(missing_ok=True)

            logger.info("Chunked transcription complete: %d total segments", len(all_segments))
        finally:
            try:
                tmp_dir.rmdir()
            except OSError:
                pass

        return all_segments if all_segments else None
