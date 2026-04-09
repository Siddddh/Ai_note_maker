"""
main.py
───────
Entry point for the Google Meet Transcription Bot and shared config/utils.
"""

import os
import sys
import json
import logging
import asyncio
import argparse
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

# ══════════════════════════════════════════════════════════════════════════════
# Config
# ══════════════════════════════════════════════════════════════════════════════

class Config:
    OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "")
    OPENAI_MODEL: str = os.getenv("OPENAI_MODEL", "gpt-4o")
    OPENAI_MAX_TOKENS: int = int(os.getenv("OPENAI_MAX_TOKENS", "2000"))
    WHISPER_MODEL: str = os.getenv("WHISPER_MODEL", "gpt-4o-transcribe")
    WHISPER_ENABLED: bool = os.getenv("WHISPER_ENABLED", "true").lower() == "true"
    WHISPER_CHUNK_SIZE_MB: int = int(os.getenv("WHISPER_CHUNK_SIZE_MB", "24"))
    WHISPER_LANGUAGE: str = os.getenv("WHISPER_LANGUAGE", "auto")
    HEADLESS: bool = os.getenv("HEADLESS", "true").lower() == "true"
    BROWSER_PROFILE_DIR: str = os.getenv("BROWSER_PROFILE_DIR", "./browser_profile")
    EXPORT_DIR: str = os.getenv("EXPORT_DIR", "./exports")
    MAX_MEETING_DURATION_SECONDS: int = int(os.getenv("MAX_MEETING_DURATION_SECONDS", "7200"))
    ALONE_QUIT_THRESHOLD_SECONDS: int = int(os.getenv("ALONE_QUIT_THRESHOLD_SECONDS", "30"))
    PARTICIPANT_POLL_INTERVAL: int = 10
    ADMIT_WAIT_ATTEMPTS: int = 60
    ADMIT_POLL_INTERVAL: int = 20

# ══════════════════════════════════════════════════════════════════════════════
# Utils
# ══════════════════════════════════════════════════════════════════════════════

def ensure_dir(path: str | Path) -> Path:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p

def setup_logger(name: str, log_dir: str = "logs") -> logging.Logger:
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.DEBUG)
    fmt = logging.Formatter("%(asctime)s | %(levelname)-8s | %(name)s | %(message)s")
    
    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.INFO)
    console.setFormatter(fmt)
    logger.addHandler(console)
    
    ensure_dir(log_dir)
    file_h = logging.FileHandler(Path(log_dir) / "bot.log", encoding="utf-8")
    file_h.setLevel(logging.DEBUG)
    file_h.setFormatter(fmt)
    logger.addHandler(file_h)
    return logger

def save_text(path: str | Path, content: str) -> None:
    p = Path(path)
    ensure_dir(p.parent)
    p.write_text(content, encoding="utf-8")

def save_json(path: str | Path, data: object) -> None:
    p = Path(path)
    ensure_dir(p.parent)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

# ══════════════════════════════════════════════════════════════════════════════
# CLI Entrypoint
# ══════════════════════════════════════════════════════════════════════════════

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="meet-bot",
        description="Google Meet Transcription Bot with AI Summarization",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--meeting-url", required=True, metavar="URL", help="Full Google Meet link")
    p.add_argument("--mode", choices=["local", "worker"], default="local")
    p.add_argument("--meeting-password", metavar="PWD", help="Meeting password, if required")
    p.add_argument("--headless", action=argparse.BooleanOptionalAction, default=Config.HEADLESS)
    p.add_argument("--output-dir", default=Config.EXPORT_DIR, metavar="DIR")
    p.add_argument("--max-duration", type=int, default=Config.MAX_MEETING_DURATION_SECONDS)
    p.add_argument("--model", default=Config.OPENAI_MODEL, help="OpenAI model for summarization")
    return p

async def async_main() -> int:
    args = build_parser().parse_args()
    
    from orchestrator import MeetingBotOrchestrator
    
    bot = MeetingBotOrchestrator(
        headless=args.headless,
        output_dir=args.output_dir,
        max_duration=args.max_duration,
        openai_model=args.model,
    )

    txt_path, json_path, summary_path, wav_path, audio_txt_path = await bot.run(args.meeting_url, args.meeting_password)

    print("\n" + "=" * 60)
    print("  SESSION COMPLETE")
    print("=" * 60)

    if txt_path and Path(txt_path).exists():
        print(f"\nTranscript (text) : {txt_path}\n{'-'*60}\n{Path(txt_path).read_text(encoding='utf-8')}")
    else:
        print("\nNo transcript captured.")

    if json_path:
        print(f"\nTranscript (JSON) : {json_path}")

    if summary_path and Path(summary_path).exists():
        print(f"\nSummary           : {summary_path}\n{'-'*60}\n{Path(summary_path).read_text(encoding='utf-8')}")
    elif not Config.OPENAI_API_KEY:
        print("\nSummary           : skipped (OPENAI_API_KEY not set)")
    else:
        print("\nSummary           : failed (see logs/bot.log for details)")
        
    if wav_path:
        print(f"\nAudio File        : {wav_path}")
    if audio_txt_path:
        print(f"Audio Timestamps  : {audio_txt_path}")

    print("=" * 60)
    return 0

if __name__ == "__main__":
    sys.exit(asyncio.run(async_main()))