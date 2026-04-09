# AI Note Maker - Google Meet Transcription Bot

A Docker-based bot that automatically joins Google Meet sessions, captures live captions with speaker attribution, records audio, and generates AI-powered summaries.

## Quick Start

### 1. Prerequisites
- Docker & Docker Compose
- A dedicated Google account for the bot
- OpenAI API key (optional, for AI summaries)

### 2. Clone & Setup
```bash
cd ai-note-maker
cp .env.example .env
```

### 3. Configure Environment
Edit `.env` with your settings:
```env
# Required: Google account for the bot
GOOGLE_EMAIL=your-bot@gmail.com
GOOGLE_PASSWORD=your-bot-password

# Optional: OpenAI for AI summaries (leave blank to skip)
OPENAI_API_KEY=sk-your-openai-key

# Bot settings
HEADLESS=true
EXPORT_DIR=./exports
MAX_MEETING_DURATION_SECONDS=7200
ALONE_QUIT_THRESHOLD_SECONDS=30
```

### 4. Build & Run
```bash
docker-compose up --build
```

That's it! The system will start:
- **Redis** (queue): port 6380
- **API Server** (FastAPI): port 8000
- **Worker Bots** (2 containers): process meetings

## Usage

### Schedule a Meeting
```bash
curl -X POST "http://localhost:8000/meetings/" \
  -H "Content-Type: application/json" \
  -d '{
    "meeting_url": "https://meet.google.com/abc-defg-hij",
    "scheduled_time": "2024-01-01T10:00:00Z",
    "password": "meeting-password"
  }'
```

### List Meetings
```bash
curl "http://localhost:8000/meetings/"
```

### Upload Files for Processing
```bash
curl -X POST "http://localhost:8000/upload/" \
  -F "file=@document.pdf"
```

## How It Works

1. **API Server** receives meeting requests and stores them in SQLite
2. **Background Poller** checks for scheduled meetings every few seconds
3. **Worker Containers** run isolated bot instances using Playwright
4. **Bot Lifecycle**:
   - Joins Google Meet (handles direct/knock/admin-locked meetings)
   - Captures live captions with speaker attribution
   - Records audio with timestamps
   - Auto-leaves when alone for 30+ seconds
   - Generates AI summary (if OpenAI key provided)
   - Saves all outputs to `./exports/`

## Output Files

After each meeting, files are saved to `./exports/`:
- `transcript_YYYYMMDD_HHMMSS.txt` - Formatted transcript
- `transcript_YYYYMMDD_HHMMSS.json` - Raw caption data
- `summary_YYYYMMDD_HHMMSS.txt` - AI-generated summary (if OpenAI key set)
- `meeting_audio_YYYYMMDD_HHMMSS.wav` - Audio recording
- `meeting_audio_YYYYMMDD_HHMMSS.txt` - Audio timestamps

## Configuration

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `GOOGLE_EMAIL` | - | Bot's Google account email |
| `GOOGLE_PASSWORD` | - | Bot's Google account password |
| `OPENAI_API_KEY` | - | OpenAI API key for summaries |
| `HEADLESS` | true | Run browser headlessly |
| `EXPORT_DIR` | ./exports | Output directory |
| `MAX_MEETING_DURATION_SECONDS` | 7200 | Max meeting length (2 hours) |
| `ALONE_QUIT_THRESHOLD_SECONDS` | 30 | Auto-quit when alone |

### Scaling Workers

To run more concurrent bots:
```bash
docker-compose up --scale worker=5  # Run 5 worker containers
```

## Troubleshooting

### Bot Can't Join Meeting
- Verify Google credentials in `.env`
- Check if meeting requires password
- Ensure Google account has Meet access

### No Captions Captured
- Google Meet must have captions enabled
- Check meeting language settings
- Verify bot has permission to view captions

### OpenAI Errors
- Check API key is valid and has credits
- Bot will still save transcripts without summaries

### Audio Recording Issues
- Ensure "Stereo Mix" is enabled in Windows Sound settings
- Check Docker has audio permissions

### View Logs
```bash
# API server logs
docker-compose logs api

# Worker logs
docker-compose logs worker

# All logs
docker-compose logs
```

## Development

### Local Development
```bash
# Install uv package manager
pip install uv

# Sync dependencies
uv sync

# Run API server locally
uv run uvicorn server:app --reload

# Run worker locally
uv run celery -A tasks worker --loglevel=info
```

### Rebuild After Changes
```bash
docker-compose down
docker-compose up --build
```

## Architecture

- **uv**: Fast Python package manager
- **FastAPI**: REST API server
- **Celery**: Distributed task queue
- **Redis**: Message broker
- **Playwright**: Browser automation
- **SQLite**: Meeting storage
- **PyAudio**: Audio recording

## Security Notes

- Use a dedicated Google account for the bot
- Store credentials securely (never commit `.env`)
- Bot requires persistent browser session for Google login
- Audio recording may have privacy implications
