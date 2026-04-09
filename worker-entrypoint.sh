#!/bin/bash
set -e

# 1. Start PulseAudio in the background
pulseaudio -D --exit-idle-time=-1 --system=false || true

# 2. Create a virtual audio sink. This acts as a fake speaker exactly for this container.
pactl load-module module-virtual-sink sink_name=BotSpeaker || true
# Set the sink as default so Chrome outputs audio to it
pactl set-default-sink BotSpeaker || true
# Set the sink's MONITOR as the default source so PyAudio records what Chrome outputs!
pactl set-default-source BotSpeaker.monitor || true

# 3. Start a Virtual Framebuffer just in case we need to run Playwright non-headlessly 
# without X11 crashes (can help avoid Bot detection)
Xvfb :99 -screen 0 1280x800x24 &
export DISPLAY=:99

# 4. Decide what to run based on the MODE environment variable
if [ "$MODE" = "worker" ]; then
    echo "Running in Cloud Run Worker Mode for meeting: $MEETING_URL"
    
    # Initialize the base command
    CMD="uv run python main.py --mode worker --meeting-url \"$MEETING_URL\""
    
    # Add password if it's set
    if [ ! -z "$MEETING_PASSWORD" ]; then
        CMD="$CMD --meeting-password \"$MEETING_PASSWORD\""
    fi
    
    # Execute the command
    eval exec $CMD
else
    echo "Starting Celery Worker..."
    exec uv run python -m celery -A server:celery_app worker --loglevel=info --concurrency=1 -O fair --prefetch-multiplier=1
fi
