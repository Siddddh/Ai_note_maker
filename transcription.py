"""
transcription.py
────────────────
Consolidated module for all transcript-related functionality:
  - CaptionScraper:        JS MutationObserver injection for live Google Meet captions
  - TranscriptAggregator:  Thread-safe caption accumulator with dedup + auto-save
  - TranscriptMerger:      Merges captions (speaker IDs) with Whisper (accurate text)
"""

import asyncio
import json
from datetime import datetime
from pathlib import Path

from main import setup_logger, ensure_dir, save_text, save_json

logger = setup_logger(__name__)

# ══════════════════════════════════════════════════════════════════════════════
# Caption Scraper
# ══════════════════════════════════════════════════════════════════════════════

_CAPTION_CONTAINER_SELECTORS = [
    "div[jsname='tgaKEf']",
    "div[jsname='l5F0q']",
    "div[jsname='YSxPC']",
    "div.aSsSbb",
    "div.iJmAhd",
    "div[role='region'][aria-label*='aption']",
]

_OBSERVER_JS = """
() => {
  const SELECTORS = [
    "div[jsname='tgaKEf']",
    "div[jsname='l5F0q']",
    "div[jsname='YSxPC']",
    "div.aSsSbb",
    "div.iJmAhd",
    "div[role='region'][aria-label*='aption']",
  ];

  function findContainer() {
    for (const sel of SELECTORS) {
      const el = document.querySelector(sel);
      if (el) return el;
    }
    return null;
  }

  const container = findContainer();
  if (!container) {
    console.warn('[CaptionScraper] Caption container not found – will retry later');
    return false;
  }

  const DEBOUNCE_MS = 800;
  const pendingCaptions = new Map();
  const emittedTexts = [];
  const MAX_EMITTED = 20;

  function extractSpeaker(el) {
    let speaker = 'Unknown';
    let depth = 0;
    while (el && depth < 5) {
      const img = el.querySelector('img');
      if (img && img.nextElementSibling) {
        const possibleName = img.nextElementSibling.innerText || img.nextElementSibling.textContent;
        if (possibleName && possibleName.trim().length > 0 && possibleName.trim().length < 50) {
          return possibleName.trim();
        }
      }
      if (el.children && el.children.length >= 2) {
        const firstChildText = (el.children[0].innerText || el.children[0].textContent || '').trim();
        if (firstChildText && firstChildText.length > 0 && firstChildText.length < 50) {
          return firstChildText;
        }
      }
      el = el.parentElement;
      depth++;
    }
    return speaker;
  }

  function findRowKey(node) {
    let el = node.nodeType === Node.TEXT_NODE ? node.parentElement : node;
    let depth = 0;
    while (el && depth < 6) {
      if (el.querySelector('img') || (el.children && el.children.length >= 2)) {
        return el;
      }
      el = el.parentElement;
      depth++;
    }
    return node.parentElement || node;
  }

  function emitCaption(speaker, message) {
    const text = message.trim();
    if (!text) return;
    for (const prev of emittedTexts) {
      if (prev === text) return;
      if (prev.includes(text) || text.includes(prev)) {
        if (text.length <= prev.length) return;
      }
    }
    emittedTexts.push(text);
    if (emittedTexts.length > MAX_EMITTED) emittedTexts.shift();
    window.onNewCaption({ speaker, message: text, timestamp: Date.now() });
  }

  function handleMutation(node) {
    const text = (node.innerText || node.textContent || '').trim();
    if (!text) return;
    const rowEl = findRowKey(node);
    const speaker = extractSpeaker(rowEl);
    const key = rowEl;
    const existing = pendingCaptions.get(key);
    if (existing) { clearTimeout(existing.timer); }
    const timer = setTimeout(() => {
      pendingCaptions.delete(key);
      emitCaption(speaker, text);
    }, DEBOUNCE_MS);
    pendingCaptions.set(key, { timer, speaker, text, timestamp: Date.now() });
  }

  const observer = new MutationObserver((mutations) => {
    for (const mutation of mutations) {
      for (const node of mutation.addedNodes) {
        if (node.nodeType === Node.ELEMENT_NODE || node.nodeType === Node.TEXT_NODE) {
          handleMutation(node);
        }
      }
      if (mutation.type === 'characterData') {
        handleMutation(mutation.target);
      }
    }
  });

  observer.observe(container, { childList: true, subtree: true, characterData: true });
  window.__captionObserver = observer;
  console.log('[CaptionScraper] Debounced observer attached to', container);
  return true;
}
"""

_STOP_JS = """
() => {
  if (window.__captionObserver) {
    window.__captionObserver.disconnect();
    window.__captionObserver = null;
    console.log('[CaptionScraper] Observer disconnected');
  }
}
"""


class CaptionScraper:
    def __init__(self, page, callback):
        self.page = page
        self.callback = callback
        self._running = False
        self._caption_count = 0

    async def start(self) -> None:
        self._running = True
        await self.page.expose_function("onNewCaption", self._on_new_caption)
        for attempt in range(10):
            success = await self.page.evaluate(_OBSERVER_JS)
            if success:
                logger.info("Caption observer injected successfully (attempt %d)", attempt + 1)
                return
            logger.debug("Caption container not found yet – retrying in 3 s … (%d/10)", attempt + 1)
            await asyncio.sleep(3)
        logger.warning("Caption container never found – captions may not be captured.")

    async def stop(self) -> None:
        if self._running:
            try:
                await self.page.evaluate(_STOP_JS)
            except Exception as e:
                logger.debug("Observer disconnect error (page may already be closed): %s", e)
            self._running = False
            logger.info("Caption scraper stopped (total captions captured: %d)", self._caption_count)

    @property
    def caption_count(self) -> int:
        return self._caption_count

    async def _on_new_caption(self, caption: dict) -> None:
        if not self._running:
            return
        self._caption_count += 1
        logger.debug("[%d] %s: %s", self._caption_count, caption.get("speaker"), caption.get("message"))
        await self.callback(caption)


# ══════════════════════════════════════════════════════════════════════════════
# Transcript Aggregator
# ══════════════════════════════════════════════════════════════════════════════

class TranscriptAggregator:
    def __init__(self, output_dir: str = "./exports"):
        self._captions: list[dict] = []
        self._lock = asyncio.Lock()
        self._output_dir = Path(output_dir)
        ensure_dir(self._output_dir)
        self._auto_save_task: asyncio.Task | None = None

    async def add_caption(self, caption: dict) -> None:
        async with self._lock:
            speaker = caption.get("speaker", "Unknown")
            message = caption.get("message", "").strip()
            timestamp = caption["timestamp"]

            if not message:
                return

            lookback = min(len(self._captions), 10)
            for idx in range(len(self._captions) - 1, len(self._captions) - 1 - lookback, -1):
                prev = self._captions[idx]
                time_gap = timestamp - prev["timestamp"]

                if prev["speaker"] != speaker or time_gap >= 60000:
                    continue

                prev_msg = prev["message"]

                if prev_msg == message:
                    return
                if message.startswith(prev_msg) or prev_msg.startswith(message):
                    if len(message) > len(prev_msg):
                        self._captions[idx]["message"] = message
                    self._captions[idx]["last_update"] = timestamp
                    return
                if self._is_near_duplicate(prev_msg, message, threshold=0.60):
                    if len(message) > len(prev_msg):
                        self._captions[idx]["message"] = message
                    self._captions[idx]["last_update"] = timestamp
                    return
                if time_gap < 15000:
                    merged = self._try_word_merge(prev_msg, message)
                    if merged is not None:
                        self._captions[idx]["message"] = merged
                        self._captions[idx]["last_update"] = timestamp
                        return
                    if time_gap < 5000:
                        self._captions[idx]["message"] = message if len(message) > len(prev_msg) else prev_msg
                        self._captions[idx]["last_update"] = timestamp
                        return

            self._captions.append({"timestamp": timestamp, "last_update": timestamp, "speaker": speaker, "message": message})
            logger.debug("Caption #%d  %s: %s", len(self._captions), speaker, message)

    @staticmethod
    def _is_near_duplicate(a: str, b: str, threshold: float = 0.70) -> bool:
        words_a = set(a.lower().split())
        words_b = set(b.lower().split())
        if not words_a or not words_b:
            return False
        overlap = len(words_a & words_b)
        min_len = min(len(words_a), len(words_b))
        return (overlap / min_len) >= threshold

    @staticmethod
    def _try_word_merge(old_msg: str, new_msg: str) -> str | None:
        parts_new = new_msg.split()
        parts_old = old_msg.split()
        if len(parts_old) < 2 or len(parts_new) < 2:
            return None
        if parts_new[:2] == parts_old[:2]:
            return new_msg if len(new_msg) > len(old_msg) else old_msg
        for i in range(min(5, len(parts_old)), 1, -1):
            suffix = parts_old[-i:]
            for j in range(len(parts_new) - len(suffix) + 1):
                if parts_new[j:j+i] == suffix:
                    new_suffix = " ".join(parts_new[j+i:])
                    if new_suffix:
                        return old_msg + " " + new_suffix
                    return None
        return None

    def get_transcript(self) -> str:
        sorted_caps = sorted(self._captions, key=lambda c: c["timestamp"])
        lines = []
        for c in sorted_caps:
            ts = datetime.fromtimestamp(c["timestamp"] / 1000).strftime("%H:%M:%S")
            lines.append(f"[{ts}] {c['speaker']}: {c['message']}")
        return "\n".join(lines)

    def get_raw_captions(self) -> list[dict]:
        return list(self._captions)

    def caption_count(self) -> int:
        return len(self._captions)

    def clear(self) -> None:
        self._captions.clear()

    def export_txt(self, path: str | Path | None = None, filename: str | None = None) -> Path:
        if path is None:
            if filename is None:
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                path = self._output_dir / f"transcript_{stamp}.txt"
            else:
                path = self._output_dir / filename
        path = Path(path)
        content = self.get_transcript()
        save_text(path, content)
        logger.info("Transcript saved to %s (%d lines)", path, path.read_text(encoding="utf-8").count("\n") + 1)
        return path

    def export_json(self, path: str | Path | None = None, filename: str | None = None) -> Path:
        if path is None:
            if filename is None:
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                path = self._output_dir / f"transcript_{stamp}.json"
            else:
                path = self._output_dir / filename
        path = Path(path)
        save_json(path, self.get_raw_captions())
        logger.info("JSON transcript saved to %s (%d entries)", path, len(self._captions))
        return path

    async def start_auto_save(self, interval_seconds: int = 60) -> None:
        self._auto_save_task = asyncio.create_task(self._auto_save_loop(interval_seconds), name="transcript-auto-save")
        logger.info("Auto-save started (every %ds)", interval_seconds)

    async def stop_auto_save(self) -> None:
        if self._auto_save_task and not self._auto_save_task.done():
            self._auto_save_task.cancel()
            try:
                await self._auto_save_task
            except asyncio.CancelledError:
                pass
        logger.info("Auto-save stopped")

    async def _auto_save_loop(self, interval: int) -> None:
        while True:
            await asyncio.sleep(interval)
            if self._captions:
                try:
                    self.export_txt(filename="transcript_live.txt")
                    self.export_json(filename="transcript_live.json")
                    logger.debug("Auto-saved live transcript (%d captions)", len(self._captions))
                except Exception as e:
                    logger.warning("Auto-save failed: %s", e)


# ══════════════════════════════════════════════════════════════════════════════
# Transcript Merger
# ══════════════════════════════════════════════════════════════════════════════

_DEFAULT_TOLERANCE_S = 30.0


class TranscriptMerger:
    def __init__(self, output_dir: str = "./exports", tolerance_s: float = _DEFAULT_TOLERANCE_S):
        self._output_dir = Path(output_dir)
        ensure_dir(self._output_dir)
        self._tolerance = tolerance_s

    def merge(self, captions: list[dict], whisper_segments: list[dict], audio_start_epoch_ms: float) -> list[dict]:
        if not whisper_segments:
            logger.warning("No Whisper segments to merge — returning caption-only data.")
            return self._captions_as_merged(captions)
        if not captions:
            logger.warning("No captions to merge — Whisper text will have 'Unknown' speakers.")
            return self._whisper_only(whisper_segments, audio_start_epoch_ms)

        sorted_captions = sorted(captions, key=lambda c: c["timestamp"])
        caption_timeline = [(c["timestamp"], c["speaker"]) for c in sorted_captions]

        merged = []
        last_known_speaker = sorted_captions[0]["speaker"] if sorted_captions else "Unknown"

        for seg in whisper_segments:
            seg_epoch_ms = audio_start_epoch_ms + (seg["start"] * 1000)
            speaker, matched = self._find_speaker(seg_epoch_ms, caption_timeline)
            if matched:
                last_known_speaker = speaker
            else:
                speaker = last_known_speaker
            merged.append({
                "timestamp_ms": int(seg_epoch_ms),
                "start_s": seg["start"],
                "end_s": seg["end"],
                "speaker": speaker,
                "text": seg["text"],
            })

        logger.info("Merged %d Whisper segments with %d captions → %d entries", len(whisper_segments), len(captions), len(merged))
        return merged

    def _find_speaker(self, target_ms: float, caption_timeline: list[tuple]) -> tuple[str, bool]:
        best_speaker = "Unknown"
        best_distance = float("inf")
        tolerance_ms = self._tolerance * 1000
        for ts, speaker in caption_timeline:
            distance = abs(ts - target_ms)
            if distance < best_distance:
                best_distance = distance
                best_speaker = speaker
        if best_distance <= tolerance_ms:
            return best_speaker, True
        return "Unknown", False

    def _captions_as_merged(self, captions: list[dict]) -> list[dict]:
        return [
            {"timestamp_ms": c["timestamp"], "start_s": 0, "end_s": 0, "speaker": c.get("speaker", "Unknown"), "text": c.get("message", "")}
            for c in sorted(captions, key=lambda c: c["timestamp"])
        ]

    def _whisper_only(self, segments: list[dict], audio_start_epoch_ms: float) -> list[dict]:
        return [
            {"timestamp_ms": int(audio_start_epoch_ms + (s["start"] * 1000)), "start_s": s["start"], "end_s": s["end"], "speaker": "Unknown", "text": s["text"]}
            for s in segments
        ]

    def export_txt(self, merged: list[dict], path: Path | str | None = None) -> Path:
        if path is None:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            path = self._output_dir / f"merged_transcript_{stamp}.txt"
        path = Path(path)
        lines = []
        for entry in merged:
            ts = datetime.fromtimestamp(entry["timestamp_ms"] / 1000).strftime("%H:%M:%S")
            lines.append(f"[{ts}] {entry['speaker']}: {entry['text']}")
        save_text(path, "\n".join(lines))
        logger.info("Merged transcript saved to %s (%d lines)", path, len(lines))
        return path

    def export_json(self, merged: list[dict], path: Path | str | None = None) -> Path:
        if path is None:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            path = self._output_dir / f"merged_transcript_{stamp}.json"
        path = Path(path)
        save_json(path, merged)
        logger.info("Merged transcript JSON saved to %s (%d entries)", path, len(merged))
        return path
