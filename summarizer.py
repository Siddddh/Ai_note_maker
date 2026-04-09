"""
summarizer.py
─────────────
Calls the OpenAI Chat Completions API to summarise a meeting transcript.

Improvements over skeleton
==========================
* Uses the modern openai>=1.0 AsyncOpenAI client (not the deprecated module-
  level API).
* Long transcripts are split into chunks and summarised individually, then
  merged via a second "roll-up" call.
* Exponential-backoff retry on rate-limit / API errors.
* Summary is saved to the exports directory automatically.
* Generates a structured markdown summary with PDF export.
"""

import asyncio
from datetime import datetime
from pathlib import Path

from openai import AsyncOpenAI, RateLimitError, APIError

from main import Config, setup_logger, save_text, ensure_dir

logger = setup_logger(__name__)

# Conservative character limit per chunk (≈ 6 000 tokens × ~4 chars/token)
_CHUNK_CHARS = 24_000
_MAX_RETRIES = 5
_BASE_BACKOFF = 2  # seconds

_SUMMARY_SYSTEM_PROMPT = """\
You are an expert meeting assistant. Generate a comprehensive, well-structured meeting summary in **Markdown** format.

Follow this EXACT structure:

# AI Meeting Summary - {date}

### Meeting Details
- **Date:** {date}
- **Start Time:** {start_time}
- **Total Duration:** {duration}

## Key Discussion Points

For each major topic discussed, create a section:

### [Topic Title]
- **Summary:** Brief description of the topic.
- **Key Details:**
  - Sub-points where relevant.
- **Decisions Made:**
  - List concrete decisions.
- **Next Steps:**
  - Actionable follow-ups for this topic.

(Repeat for each topic)

## Action Items

| Task | Owner | Deadline |
|------|-------|----------|
| [specific task] | [person name] | [date if mentioned] |

## Strategic Takeaways
- Summarize the overall strategic direction or high-level takeaways.

---

**IMPORTANT RULES:**
- DO NOT use placeholders like "None discussed". If a section (like Decisions or Next Steps) has no content for a topic, simply omit that subsection entirely.
- If there are NO Action Items at all, omit the entire "Action Items" section.
- Use **bold** for emphasis on important terms and names.
- Keep each point professional and concise.
- Use the provided meeting metadata (Date: {date}, Start: {start_time}, Duration: {duration}) in the header.
"""

_ROLLUP_PROMPT = """\
The following are summaries of sequential chunks of a meeting transcript.
Please merge them into ONE unified meeting summary following the standard structure:

# AI Meeting Summary - {date}
### Meeting Details
- **Date:** {date}
- **Start Time:** {start_time}
- **Total Duration:** {duration}

## Key Discussion Points
(Group together by topic, remove duplicates, ensure continuity)

## Action Items
(Single unified table)

## Strategic Takeaways

Combine all topics and ensure a professional flow. DO NOT include "None discussed" or empty sections.
"""


class Summarizer:
    def __init__(
        self,
        api_key: str = Config.OPENAI_API_KEY,
        model: str = Config.OPENAI_MODEL,
        max_tokens: int = Config.OPENAI_MAX_TOKENS,
        output_dir: str = Config.EXPORT_DIR,
    ):
        self._client = AsyncOpenAI(api_key=api_key) if api_key else None
        self._model = model
        self._max_tokens = max_tokens
        self._output_dir = Path(output_dir)
        ensure_dir(self._output_dir)

    # ── Public API ─────────────────────────────────────────────────────────

    async def summarize(self, transcript: str, start_time: str = "N/A", duration: str = "N/A") -> str | None:
        if not self._client:
            return None
        if not transcript.strip():
            return None

        today = datetime.now().strftime("%B %d, %Y")
        
        # Split long transcripts into chunks
        chunks = self._chunk_transcript(transcript)
        logger.info("Summarizing transcript in %d chunk(s) …", len(chunks))

        if len(chunks) == 1:
            return await self._summarize_single(chunks[0], today, start_time, duration)

        partial_summaries = []
        for i, chunk in enumerate(chunks, 1):
            partial = await self._summarize_single(chunk, today, start_time, duration)
            if partial:
                partial_summaries.append(partial)

        if not partial_summaries:
            return None

        return await self._summarize_rollup(partial_summaries, today, start_time, duration)

    def save_summary(self, summary: str, path: str | Path | None = None) -> Path:
        if path is None:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            path = self._output_dir / f"summary_{stamp}.md"
        path = Path(path)
        save_text(path, summary)

        pdf_path = path.with_suffix(".pdf")
        try:
            self._generate_pdf_fpdf2(summary, pdf_path)
            logger.info("PDF summary saved to %s", pdf_path)
        except Exception as e:
            logger.error("PDF generation failed: %s", e, exc_info=True)

        return path

    # ── PDF Generation ─────────────────────────────────────────────────────

    @staticmethod
    def _sanitize_text(text: str) -> str:
        """Replace non-latin-1 characters to prevent fpdf2 crashes."""
        # Replace common problematic unicode characters
        replacements = {
            "\u2014": "-",  # em dash
            "\u2013": "-",  # en dash
            "\u2018": "'",  # left single quote
            "\u2019": "'",  # right single quote
            "\u201C": '"',  # left double quote
            "\u201D": '"',  # right double quote
            "\u2022": "*",  # bullet
        }
        for search, replace in replacements.items():
            text = text.replace(search, replace)
        
        # Fallback: encode/decode as latin-1, ignoring errors, then back to utf-8 strings
        return text.encode("latin-1", "replace").decode("latin-1")

    @staticmethod
    def _generate_pdf_fpdf2(markdown_text: str, output_path: Path) -> None:
        """Robust PDF generation with table support using fpdf2."""
        from fpdf import FPDF
        
        # Sanitize entire text before processing
        markdown_text = Summarizer._sanitize_text(markdown_text)
        
        class PDF(FPDF):
            def header(self):
                if self.page_no() == 1:
                    self.set_font("Helvetica", "B", 15)
                    self.set_text_color(44, 62, 80)
                    # self.cell(0, 10, "Meeting Summary Report", 0, 1, "C")
                    # self.ln(5)

            def footer(self):
                self.set_y(-15)
                self.set_font("Helvetica", "I", 8)
                self.set_text_color(128)
                self.cell(0, 10, f"Page {self.page_no()}", 0, 0, "C")

        pdf = PDF()
        pdf.set_auto_page_break(auto=True, margin=15)
        pdf.add_page()
        
        lines = markdown_text.split("\n")
        in_table = False
        table_data = []

        for line in lines:
            stripped = line.strip()
            
            # Table handling
            if stripped.startswith("|"):
                if "---" in stripped: continue # Skip separator
                row = [cell.strip() for cell in stripped.split("|") if cell.strip()]
                if row:
                    table_data.append(row)
                in_table = True
                continue
            elif in_table:
                # Render table when we leave it or file ends
                if table_data:
                    pdf.set_font("Helvetica", "B", 10)
                    pdf.set_fill_color(240, 240, 240)
                    col_widths = [pdf.epw * 0.5, pdf.epw * 0.25, pdf.epw * 0.25]
                    
                    # Header
                    for i, cell in enumerate(table_data[0]):
                        pdf.cell(col_widths[i], 8, cell, border=1, fill=True)
                    pdf.ln()
                    
                    # Data
                    pdf.set_font("Helvetica", "", 9)
                    for row in table_data[1:]:
                        max_h = 6
                        for i, cell in enumerate(row):
                            pdf.multi_cell(col_widths[i], 6, cell, border=1, new_x="RIGHT", new_y="TOP", max_line_height=pdf.font_size)
                        pdf.ln(max_h)
                    pdf.ln(5)
                table_data = []
                in_table = False

            if not stripped:
                pdf.ln(2)
                continue

            if stripped.startswith("# "):
                pdf.set_font("Helvetica", "B", 20)
                pdf.set_text_color(31, 78, 121)
                pdf.cell(0, 15, stripped[2:], ln=True)
                pdf.set_draw_color(31, 78, 121)
                pdf.line(pdf.get_x(), pdf.get_y(), pdf.get_x() + pdf.epw, pdf.get_y())
                pdf.ln(5)
            elif stripped.startswith("## "):
                pdf.set_font("Helvetica", "B", 16)
                pdf.set_text_color(46, 116, 181)
                pdf.ln(5)
                pdf.cell(0, 12, stripped[3:], ln=True)
                pdf.ln(2)
            elif stripped.startswith("### "):
                pdf.set_font("Helvetica", "B", 13)
                pdf.set_text_color(0, 0, 0)
                pdf.ln(3)
                pdf.cell(0, 10, stripped[4:], ln=True)
            elif stripped.startswith("- "):
                pdf.set_font("Helvetica", "", 11)
                pdf.set_text_color(0, 0, 0)
                clean = stripped.replace("**", "")
                pdf.multi_cell(0, 7, f"  • {clean[2:]}")
            else:
                pdf.set_font("Helvetica", "", 11)
                pdf.set_text_color(0, 0, 0)
                clean = stripped.replace("**", "")
                pdf.multi_cell(0, 7, clean)

        pdf.output(str(output_path))

    # ── Internal ───────────────────────────────────────────────────────────

    async def _summarize_single(self, text: str, date: str, start_time: str, duration: str) -> str | None:
        prompt = _SUMMARY_SYSTEM_PROMPT.format(date=date, start_time=start_time, duration=duration)
        return await self._call_api(prompt, text)

    async def _summarize_rollup(self, summaries: list[str], date: str, start_time: str, duration: str) -> str | None:
        merged_input = "\n\n".join(f"[Chunk {i+1} summary]\n{s}" for i, s in enumerate(summaries))
        prompt = _ROLLUP_PROMPT.format(date=date, start_time=start_time, duration=duration)
        return await self._call_api(prompt, merged_input)

    async def _call_api(self, system_prompt: str, user_content: str) -> str | None:
        for attempt in range(_MAX_RETRIES):
            try:
                response = await self._client.chat.completions.create(
                    model=self._model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {
                            "role": "user",
                            "content": f"Meeting transcript:\n\n{user_content}\n\nSummary:",
                        },
                    ],
                    max_tokens=self._max_tokens,
                    temperature=0.3,
                )
                return response.choices[0].message.content.strip()

            except RateLimitError:
                wait = _BASE_BACKOFF ** (attempt + 1)
                logger.warning("Rate limited – retrying in %ds (attempt %d/%d)", wait, attempt + 1, _MAX_RETRIES)
                await asyncio.sleep(wait)

            except APIError as e:
                wait = _BASE_BACKOFF ** (attempt + 1)
                logger.error("OpenAI API error: %s – retrying in %ds", e, wait)
                await asyncio.sleep(wait)

            except Exception as e:
                logger.exception("Unexpected error calling OpenAI: %s", e)
                return None

        logger.error("All %d retries exhausted — summarization failed.", _MAX_RETRIES)
        return None

    @staticmethod
    def _chunk_transcript(transcript: str, max_chars: int = _CHUNK_CHARS) -> list[str]:
        """Split transcript into chunks of at most *max_chars* characters, breaking on newlines."""
        if len(transcript) <= max_chars:
            return [transcript]
        lines = transcript.split("\n")
        chunks, current = [], []
        current_len = 0
        for line in lines:
            if current_len + len(line) + 1 > max_chars and current:
                chunks.append("\n".join(current))
                current, current_len = [], 0
            current.append(line)
            current_len += len(line) + 1
        if current:
            chunks.append("\n".join(current))
        return chunks