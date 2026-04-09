"""
browser_automation.py
─────────────────────
Playwright-based browser controller for Google Meet.

Key features
============
* Persistent Chromium profile  →  login cookies survive across runs.
* login_with_profile()         →  skips full login if session cookie valid.
* join_meeting()               →  handles three lobby flows:
    1. Direct join ("Join now" button)
    2. Knock / "Ask to join" (host must admit)
    3. Admin-permission-locked meeting (bot waits to be let in)
* enable_captions()            →  robust aria-label search + verification.
* get_participant_count()      →  reads participant badge from Meet UI.
* wait_and_auto_quit()         →  fires end_meeting() when bot is alone.
* end_meeting()                →  cleanly clicks "Leave call".
* take_screenshot()            →  debug helper.
"""

import asyncio
import random
import time
from datetime import datetime
from pathlib import Path
from playwright_stealth import Stealth
from playwright.async_api import async_playwright, Browser, BrowserContext, Page, Playwright

from main import Config
from main import setup_logger, ensure_dir

logger = setup_logger(__name__)


# ── Human-like behavior helpers ──────────────────────────────────────────
async def human_delay(min_s: float = 1.2, max_s: float = 3.5) -> None:
    """Async random delay to mimic human thinking time"""
    await asyncio.sleep(random.uniform(min_s, max_s))

async def simulate_human_mouse(page: Page) -> None:
    """Add subtle, human-like mouse movements"""
    for _ in range(random.randint(1, 3)):
        await page.mouse.move(
            random.randint(200, 1100),
            random.randint(150, 650),
            steps=random.randint(15, 35)  # Smooth curve, not linear
        )
        await asyncio.sleep(random.uniform(0.2, 0.8))

# ── Selector constants ──────────────────────────────────────────────────────
# These may need periodic updates if Google redesigns Meet.
_JOIN_NOW_LABELS = ["Join now", "Join", "Start meeting", "Check your audio and video"]
_ASK_TO_JOIN_LABELS = ["Ask to join", "Request to join", "Ask to join the meeting"]
_LEAVE_LABELS = ["Leave call", "Leave", "Return to home screen"]
_CAPTION_LABELS = [
    "Turn on captions",
    "Turn on closed captions",
    "Captions",
    "CC",
    "closed captions",
]
_PARTICIPANT_BADGE_SELECTORS = [
    # The participant count badge visible in the Meet toolbar
    "span[jsname='MkOaXc']",
    "div[jsname='A7Fm2b'] span",
    "div[data-tooltip*='participant'] span",
    "div[aria-label*='participant'] span",
    "button[aria-label*='participant'] span",
    "span:has-text('participants')",
]

_ALONE_UI_SELECTORS = [
    "div:has-text('You’re the only one here')",
    "div:has-text('Are you still there?')",
    "div:has-text('You are alone')",
]

TIMEZONES = ["America/New_York", "America/Chicago", "America/Los_Angeles", "Europe/London"]
LOCATIONS = [
    {"latitude": 40.7128, "longitude": -74.0060},  # NYC
    {"latitude": 41.8781, "longitude": -87.6298},  # Chicago
    {"latitude": 34.0522, "longitude": -118.2437}, # LA
]


class BrowserAutomation:
    def __init__(
        self,
        headless: bool = False,
        profile_dir: str = Config.BROWSER_PROFILE_DIR,
    ):
        self.headless = headless
        self.profile_dir = str(Path(profile_dir).resolve())
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self.page: Page | None = None
        self._stop_event: asyncio.Event = asyncio.Event()
        self._captured_avatars: dict[str, str] = {}
        self._last_participant_count = 0
        # Stealth configuration
        self.stealth_config = {
            "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            "viewport": {"width": random.choice([1280, 1366, 1440, 1536]), "height": random.choice([720, 768, 800, 900])},
            "locale": "en-US",
            "permissions": ["geolocation"],
            "timezone_id": random.choice(TIMEZONES),
            "geolocation": random.choice(LOCATIONS),
        }

    # ── Lifecycle ──────────────────────────────────────────────────────────

    async def start(self) -> None:
        """Launch Chromium with maximum stealth + incognito context"""
        self._playwright = await async_playwright().start()

        # ← ENHANCED: Anti-detection Chrome arguments
        chrome_args = [
            "--disable-blink-features=AutomationControlled",
            "--disable-features=IsolateOrigins,site-per-process,MediaRouter",
            "--disable-site-isolation-trials",
            "--no-sandbox",
            "--disable-infobars",
            "--disable-blink-features=AutomationControlled",
            "--disable-extensions",
            "--disable-dev-shm-usage",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-sync",
            "--metrics-recording-only",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-ipc-flooding-protection",
            "--disable-hang-monitor",
            "--disable-prompt-on-repost",
            "--disable-client-side-phishing-detection",
            "--disable-default-apps",
            "--ash-no-nudges",
            "--deny-permission-prompts",
            f"--window-size={self.stealth_config['viewport']['width']},{self.stealth_config['viewport']['height']}",
            "--autoplay-policy=no-user-gesture-required",
            "--use-fake-ui-for-media-stream",
            "--use-fake-device-for-media-stream",
        ]

        # Add virtual webcam if avatar exists
        avatar_stream = "/app/assets/bot_avatar.mjpeg"
        if Path(avatar_stream).exists():
            chrome_args.append(f"--use-file-for-fake-video-capture={avatar_stream}")

        # Launch browser
        self._browser = await self._playwright.chromium.launch(
            headless=self.headless,
            ignore_default_args=["--enable-automation", "--mute-audio"],
            args=chrome_args,
        )

        # ← ENHANCED: Context with fingerprint spoofing
        self._context = await self._browser.new_context(
            user_agent=self.stealth_config["user_agent"],
            viewport=self.stealth_config["viewport"],
            locale=self.stealth_config["locale"],  # ← Locale set HERE
            timezone_id=self.stealth_config["timezone_id"],  # ← Timezone set HERE
            geolocation=self.stealth_config["geolocation"],
            permissions=self.stealth_config["permissions"],
            ignore_https_errors=True,
            extra_http_headers={
                "Accept-Language": "en-US,en;q=0.9",
                "Sec-CH-UA": '"Chromium";v="122", "Not(A:Brand";v="24", "Google Chrome";v="122"',
                "Sec-CH-UA-Mobile": "?0",
                "Sec-CH-UA-Platform": '"Windows"',
            },
        )

        self.page = await self._context.new_page()

        # ← Apply playwright-stealth v2 (enhanced)
        stealth = Stealth()
        await stealth.apply_stealth_async(self.page)
        
        # ← CDP-level overrides for extra stealth
        cdp = await self.page.context.new_cdp_session(self.page)
        await cdp.send("Network.setUserAgentOverride", {
            "userAgent": self.stealth_config["user_agent"],
            "platform": "Windows",
            "acceptLanguage": "en-US,en",
        })

        
        # Override navigator properties
        await self.page.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3] });
            Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
            window.chrome = { runtime: {} };
        """)

        # Human-like initial behavior
        await simulate_human_mouse(self.page)
        await human_delay(2, 4)
        
        logger.info("Browser started (headless=%s, stealth mode active)", self.headless)

    async def _human_click(self, selector: str, timeout: int = 5000) -> bool:
        """Click with human-like delay + mouse movement"""
        try:
            btn = await self.page.wait_for_selector(selector, timeout=timeout, state="visible")
            if not btn:
                return False
            
            # Move mouse near button first (human pattern)
            box = await btn.bounding_box()
            if box:
                await self.page.mouse.move(
                    box["x"] + random.randint(-20, 20),
                    box["y"] + random.randint(-20, 20),
                    steps=random.randint(10, 25)
                )
                await human_delay(0.3, 0.9)
            
            if box:
                await btn.click(position={
                    "x": random.randint(5, int(box["width"]) - 5),
                    "y": random.randint(5, int(box["height"]) - 5)
                })
            else:
                await btn.click()  # Fallback to default click
            
            await human_delay(0.5, 1.5)  # Post-click pause
            return True
        except Exception as e:
            logger.debug("Human click failed for %s: %s", selector, e)
            return False
        

    async def stop(self) -> None:
        """Close context, browser, and stop Playwright gracefully"""
        try:
            if self.page:
                await self.page.mouse.move(10, 10, steps=20)
                await asyncio.sleep(0.3)
        except:
            pass
            
        # Close in reverse order of creation
        for obj_name, obj in [("_context", self._context), ("_browser", self._browser), ("_playwright", self._playwright)]:
            try:
                if obj:
                    if hasattr(obj, "close") and asyncio.iscoroutinefunction(obj.close):
                        await obj.close()
                    elif hasattr(obj, "stop") and asyncio.iscoroutinefunction(obj.stop):
                        await obj.stop()
                    elif hasattr(obj, "close"):
                        obj.close()
                    elif hasattr(obj, "stop"):
                        obj.stop()
            except Exception as e:
                logger.debug("Ignored error closing %s: %s", obj_name, e)
            finally:
                # Ensure reference is cleared to help GC
                if obj_name == "_context":
                    self._context = None
                elif obj_name == "_browser":
                    self._browser = None
                elif obj_name == "_playwright":
                    self._playwright = None
                    
        logger.info("Browser stopped cleanly")

    # ── Authentication ─────────────────────────────────────────────────────

    # (Google Login logic removed: Bot now exclusively uses Guest Join)

    # ── Meeting Join ───────────────────────────────────────────────────────

    async def join_meeting(self, meeting_url: str, password: str | None = None) -> None:
        """
        Navigate to *meeting_url* and join, handling three lobby scenarios:

        1. **Direct join** – "Join now" / "Join" button is immediately present.
        2. **Ask to join / knock** – Host must admit the bot; we click
           "Ask to join" and poll until inside.
        3. **Admin-permission gate** – Host has locked the meeting; bot waits
           in the lobby for the organiser to let it in.

        Mic and camera are muted before joining to avoid disruption.
        """
        page = self.page
        logger.info("Navigating to meeting: %s", meeting_url)
        await page.goto(meeting_url, wait_until="domcontentloaded")

        # After page.goto()
        await human_delay(3, 7)  # Human "loading" time

        # ─ Check for "You can't join" error screen ──────────────────────────
        # Google shows this transiently when:
        #   a) The host hasn't joined yet and guest access requires host presence
        #   b) Stale navigation or IP-based throttling
        # We retry up to 5 times with 10s waits to give the host time to arrive.
        await asyncio.sleep(3)
        max_cant_join_retries = 5
        for attempt in range(max_cant_join_retries):
            try:
                body_text = await page.text_content("body") or ""
                if "You can't join this video call" in body_text:
                    if attempt < max_cant_join_retries - 1:
                        logger.warning(
                            "'You can't join' detected (attempt %d/%d) — reloading in 10s ...",
                            attempt + 1, max_cant_join_retries
                        )
                        try:
                            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                            await page.screenshot(path=f"logs/cant_join_{ts}.png")
                        except Exception:
                            pass
                        await asyncio.sleep(10)
                        await page.goto(meeting_url, wait_until="domcontentloaded")
                        await asyncio.sleep(5)
                        continue
                    else:
                        logger.error(
                            "Google Meet still showing 'You can't join' after %d retries.",
                            max_cant_join_retries
                        )
                        raise RuntimeError(
                            "Access Denied: Could not join meeting after multiple retries. "
                            "The host may need to enable guest access or join first."
                        )
                else:
                    break  # No error — proceed normally
            except RuntimeError:
                raise
            except Exception:
                break

        # ─ Dump page state for debugging ─────────────────────────────────────
        await self._dump_page_state("after-navigation")

        # ─ Dismiss ALL pre-join modals and tooltips (loop to handle any order) ─
        logger.info("Checking for blocking modals or tooltips...")
        
        # Cloud Run CPUs are slow; wait up to 20s for the React UI to finish "Getting ready..."
        logger.info("Waiting for the meeting UI to finish rendering...")
        try:
            await page.wait_for_selector(
                "button:has-text('Continue without microphone and camera'), button:has-text('Got it'), input[aria-label='Your name'], button:has-text('Ask to join')",
                timeout=20000,
                state="attached"
            )
            logger.info("Meeting UI is now attached to the DOM.")
        except Exception:
            logger.warning("UI initialization wait timed out, continuing anyway...")

        _MODAL_BUTTONS = [
            "Continue without microphone and camera",
            "Got it",
            "Dismiss",
        ]
        for dismiss_round in range(3):
            dismissed_any = False
            for label in _MODAL_BUTTONS:
                try:
                    btn = await page.wait_for_selector(
                        f"button:has-text('{label}')",
                        timeout=2000,
                        state="visible",
                    )
                    if btn:
                        logger.info("Dismissing modal/tooltip: '%s' (round %d)", label, dismiss_round + 1)
                        # Before clicking join buttons
                        await simulate_human_mouse(self.page)##
                        await human_delay(1.5, 3.0)##
                        await btn.click()
                        await asyncio.sleep(1)
                        dismissed_any = True
                except Exception:
                    continue
            if not dismissed_any:
                logger.info("No more modals/tooltips found after %d round(s).", dismiss_round + 1)
                break

        # Mute mic + camera (may already be off from 'Continue without mic/cam')
        await asyncio.gather(
            self._mute_device("microphone"),
            self._mute_device("camera"),
        )

        # ─ Dump page state after modals are dismissed ────────────────────────
        await self._dump_page_state("after-modals")

        # ─ Handle optional meeting password ───────────────────────────────
        if password:
            try:
                pwd_input = await page.wait_for_selector("input[type='password']", timeout=5_000)
                if pwd_input:
                    await pwd_input.fill(password)
                    await page.click("button:has-text('Join')")
                    await asyncio.sleep(2)
            except Exception:
                logger.debug("No password prompt found")

        # ─ Handle Guest Name input ──────────────────────────────────────────
        try:
            # If logged out, Google will ask for the guest's name before joining.
            # Common selectors: placeholder, aria-label, or the jsname Google often uses.
            logger.info("Checking for Guest name input field...")
            name_input_selectors = [
                "input[aria-label='Your name']",
                "input[placeholder*='name']",
                "input[aria-label*='name']",
                "input[jsname='YPqjbe']",
                "input[type='text']"
            ]
            
            name_input = None
            for selector in name_input_selectors:
                try:
                    name_input = await page.wait_for_selector(selector, timeout=2000)
                    if name_input:
                        logger.info(f"Guest name input found via selector: {selector}")
                        break
                except Exception:
                    continue

            if name_input:
                # Use .click() and .type() to ensure React onChange handlers fire properly
                await name_input.click()
                await asyncio.sleep(0.5)
                await name_input.type("VibeAgent Bot", delay=100)
                logger.info("Typed bot name into guest input.")
                # Wait for the join buttons to activate after name entry
                await asyncio.sleep(2)
            else:
                logger.info("No guest name input field found (might already be logged in).")
        except Exception as e:
            # Capture a screenshot so we know what the UI looks like at this stage
            from datetime import datetime as dt
            ts = dt.now().strftime("%Y%m%d_%H%M%S")
            debug_path = f"logs/debug_lobby_{ts}.png"
            await page.screenshot(path=debug_path)
            logger.debug(f"Guest name input step error: {e}. Captured screenshot to {debug_path}")

        # ─ Dump page state right before clicking join ────────────────────────
        await self._dump_page_state("before-join-click")

        # ─ Scenario 1: Direct join (open meeting — "Join now") ──────────────
        # Your meeting shows "This call is open to anyone" with a "Join now" button.
        logger.info("Trying 'Join now' buttons...")
        joined = await self._try_click_any_button(_JOIN_NOW_LABELS, timeout=8000)
        if joined:
            logger.info("Clicked a direct join button.")
            await self._wait_until_inside_meeting()
            return

        # ─ Scenario 2: Guest mode — "Ask to join" ──────────────────────────
        logger.info("No 'Join now' found. Trying 'Ask to join' buttons...")
        asked = await self._try_click_any_button(_ASK_TO_JOIN_LABELS, timeout=5000)
        if asked:
            logger.info("Clicked 'Ask to join'. Waiting for host to admit...")
        else:
            # Neither button found — capture debug info
            logger.warning("Neither 'Join now' nor 'Ask to join' found. Capturing debug screenshot.")
            try:
                from datetime import datetime as dt
                ts = dt.now().strftime("%Y%m%d_%H%M%S")
                await page.screenshot(path=f"logs/debug_no_join_btn_{ts}.png")
                html = await page.content()
                with open(f"logs/debug_no_join_btn_{ts}.html", "w", encoding="utf-8") as f:
                    f.write(html)
            except Exception:
                pass

        # For open meetings, admission is instant. Check quickly first.
        await asyncio.sleep(2)
        leave_btn = await page.query_selector("button[aria-label*='Leave']")
        if leave_btn:
            logger.info("Bot was admitted immediately (open meeting).")
            return

        # Poll until the host admits the bot (check every 3s for responsiveness)
        poll_interval = 3
        max_wait = Config.ADMIT_WAIT_ATTEMPTS * Config.ADMIT_POLL_INTERVAL
        max_polls = max_wait // poll_interval
        logger.info(
            "Waiting for host to admit (max %ds, poll every %ds) …",
            max_wait, poll_interval,
        )
        for attempt in range(max_polls):
            await asyncio.sleep(poll_interval)
            # Check if we're now inside the meeting (leave button visible = inside)
            leave_btn = await page.query_selector("button[aria-label*='Leave']")
            if leave_btn:
                logger.info("Bot was admitted after ~%ds", (attempt + 1) * poll_interval)
                return
            # Check for an outright denial / "This call is full" etc.
            denied = await page.query_selector("div:has-text('denied')")
            if denied:
                raise RuntimeError("Join request was denied by the host.")
            if attempt % 10 == 0:
                logger.debug("Still waiting to be admitted … (%ds elapsed)", (attempt + 1) * poll_interval)

        raise RuntimeError("Timed out waiting to be admitted to the meeting.")

    async def _mute_device(self, device_name: str) -> None:
        """Finds and clicks the 'Turn off <device>' button if it exists."""
        page = self.page
        try:
            # Match any element (button or div) that has "Turn off <device>" in aria-label
            # e.g., aria-label="Turn off microphone (ctrl + d)"
            sel = f"[aria-label*='Turn off {device_name}']"
            # Wait briefly for the buttons to appear in the DOM
            btn = await page.wait_for_selector(sel, state="visible", timeout=3_000)
            if btn:
                await btn.click()
                logger.debug("Muted %s", device_name)
        except Exception:
            logger.debug("%s already muted or button not found", device_name)

    async def _dump_page_state(self, tag: str) -> None:
        """Log page URL, title, visible text snippet, and all button labels for debugging."""
        try:
            page = self.page
            url = page.url
            title = await page.title()
            body_text = (await page.text_content("body") or "")[:500].replace("\n", " ").strip()
            # Collect all visible button texts
            buttons = await page.evaluate("""
            () => {
                return Array.from(document.querySelectorAll('button'))
                    .filter(b => b.offsetWidth > 0 && b.offsetHeight > 0)
                    .map(b => (b.innerText || b.getAttribute('aria-label') || '').trim())
                    .filter(t => t.length > 0 && t.length < 80);
            }
            """)
            # Collect all visible input fields
            inputs = await page.evaluate("""
            () => {
                return Array.from(document.querySelectorAll('input'))
                    .filter(i => i.offsetWidth > 0 && i.offsetHeight > 0)
                    .map(i => `type=${i.type} aria-label="${i.getAttribute('aria-label') || ''}" placeholder="${i.placeholder || ''}"`)
            }
            """)
            logger.info("[PAGE-STATE:%s] URL=%s | Title=%s", tag, url, title)
            logger.info("[PAGE-STATE:%s] Body(500): %s", tag, body_text)
            logger.info("[PAGE-STATE:%s] Buttons: %s", tag, buttons)
            logger.info("[PAGE-STATE:%s] Inputs: %s", tag, inputs)
        except Exception as e:
            logger.warning("[PAGE-STATE:%s] Failed to dump: %s", tag, e)

    async def _try_click_any_button(self, labels: list[str], timeout: int = 3000) -> bool:
        """
        Probe all *labels* concurrently and click the first one found.
        Returns True if a button was clicked, False otherwise.
        """
        page = self.page

        async def _try_label(label: str):
            btn = await page.wait_for_selector(
                f"button:has-text('{label}')", timeout=timeout
            )
            if btn and await btn.is_visible():
                return label, btn
            return None, None

        tasks = [asyncio.create_task(_try_label(label)) for label in labels]
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            # Cancel remaining probes
            for t in pending:
                t.cancel()
            for t in done:
                label, btn = t.result()
                if btn:
                    logger.info("Clicking button: '%s'", label)
                    if await self._human_click(f"button:has-text('{label}')"):
                        return True
        except Exception:
            pass
        # Cancel any lingering tasks
        for t in tasks:
            if not t.done():
                t.cancel()
        return False

    async def _wait_until_inside_meeting(self, timeout_s: int = 30) -> None:
        """Block until the Leave-call button is visible (= inside meeting)."""
        deadline = asyncio.get_event_loop().time() + timeout_s
        while asyncio.get_event_loop().time() < deadline:
            for label in _LEAVE_LABELS:
                btn = await self.page.query_selector(f"button[aria-label*='{label}']")
                if btn:
                    logger.info("Confirmed: bot is inside the meeting")
                    return
            await asyncio.sleep(1)
        raise RuntimeError("Could not confirm join within timeout.")

    # ── Captions ───────────────────────────────────────────────────────────

    async def enable_captions(self) -> None:
        """
        Find and activate the CC / captions button.
        Tries multiple aria-label fragments up to 5 times.
        """
        page = self.page
        for attempt in range(5):
            for label in _CAPTION_LABELS:
                try:
                    # Use a more lenient CSS selector (contains text or aria-label)
                    sel = f"button[aria-label*='{label}' i], div[aria-label*='{label}' i][role='button']"
                    btn = await page.wait_for_selector(sel, timeout=3_000, state="visible")
                    if btn:
                        pressed = await btn.get_attribute("aria-pressed")
                        if pressed != "true":
                            if not await self._human_click(sel):  # Reuse your human-click logic
                                await btn.click()  # Fallback
                            return
                            logger.info("Captions enabled via label '%s'", label)
                        else:
                            logger.info("Captions already on")
                        await asyncio.sleep(2)
                        return
                except Exception:
                    continue
            
            logger.debug(f"Captions button not found on attempt {attempt + 1}/5, retrying in 1s...")
            await asyncio.sleep(1)

        try:
            logger.warning("Could not find captions button after 5 attempts — dumping DOM for analysis.")
            html = await page.content()
            with open("debug_meet_dom.html", "w", encoding="utf-8") as f:
                f.write(html)
        except Exception:
            pass

    # ── Participant Count ──────────────────────────────────────────────────

    async def get_participant_count(self) -> int:
        """
        Return the number of participants visible in the Meet UI.
        Falls back to -1 if the badge cannot be parsed.
        """
        page = self.page
        for sel in _PARTICIPANT_BADGE_SELECTORS:
            try:
                el = await page.query_selector(sel)
                if el:
                    text = (await el.inner_text()).strip()
                    # text might be "4" or "4 participants"
                    count = int("".join(filter(str.isdigit, text)))
                    return count
            except Exception:
                continue
        # Fallback: count participant tiles (each participant has a video tile)
        tiles = await page.query_selector_all("div[data-participant-id]")
        if tiles:
            return len(tiles)
        return -1  # unknown

    # ── Auto-quit ─────────────────────────────────────────────────────────

    async def wait_and_auto_quit(
        self,
        stop_event: asyncio.Event,
        threshold_seconds: int = Config.ALONE_QUIT_THRESHOLD_SECONDS,
        poll_interval: int = Config.PARTICIPANT_POLL_INTERVAL,
    ) -> None:
        """
        Concurrent task: polls participant count every *poll_interval* seconds.
        If the bot is the only participant for *threshold_seconds* consecutive
        seconds, calls end_meeting() and sets *stop_event* to signal the
        caption scraper and orchestrator to shut down.
        """
        alone_since: float | None = None
        logger.info("Auto-quit monitor started (threshold=%ds)", threshold_seconds)

        while not stop_event.is_set():
            await asyncio.sleep(poll_interval)
            if stop_event.is_set():
                break

            count = await self.get_participant_count()
            
            # ─ Check for "You're alone" overlay ───────────────────────────
            is_alone_ui = False
            for sel in _ALONE_UI_SELECTORS:
                if await self.page.query_selector(sel):
                    logger.info("Detected 'Alone' UI overlay ('%s')", sel)
                    is_alone_ui = True
                    break

            is_alone = (count == 1) or is_alone_ui
            
            logger.debug("Participant count: %s | Alone UI: %s", 
                        count if count >= 0 else "unknown", is_alone_ui)

            if is_alone:
                if alone_since is None:
                    alone_since = asyncio.get_event_loop().time()
                    logger.info("Bot appears to be alone — starting alone-timer …")
                elapsed = asyncio.get_event_loop().time() - alone_since
                logger.debug("Alone for %.0fs / %ds", elapsed, threshold_seconds)
                if elapsed >= threshold_seconds:
                    logger.info(
                        "Bot alone for ≥%ds — ending meeting and shutting down.", threshold_seconds
                    )
                    await self.end_meeting()
                    stop_event.set()
                    return
            elif count > 1:
                # ONLY reset if we are CERTAIN there are others. 
                # If count is -1 (unknown), we keep the timer running if it already started.
                if alone_since is not None:
                    logger.info("Confirmed participant rejoined (count=%d) — resetting alone-timer", count)
                    alone_since = None
            else:
                # count is -1 (unknown) and no Alone UI detected
                # Just wait and poll again without resetting the timer
                pass

    async def monitor_participants(self, output_dir: str, stop_event: asyncio.Event) -> None:
        """
        Background task: monitors participant count and triggers avatar capture
        whenever the count changes.
        """
        logger.info("Participant monitor started")
        while not stop_event.is_set():
            try:
                count = await self.get_participant_count()
                if count > 0 and count != self._last_participant_count:
                    logger.info("Participant count changed (%d -> %d). Triggering avatar capture...", 
                                self._last_participant_count, count)
                    # Trigger capture
                    captured = await self.capture_participant_avatars(output_dir)
                    # Update internal store
                    self._captured_avatars.update(captured)
                    self._last_participant_count = count
            except Exception as e:
                logger.warning("Error in participant monitor: %s", e)
            
            await asyncio.sleep(10) # Poll every 10 seconds

    # ── End Meeting ───────────────────────────────────────────────────────


    async def end_meeting(self) -> None:
        """Click the Leave-call button and wait for navigation away from Meet."""
        page = self.page
        logger.info("Leaving meeting …")
        for label in _LEAVE_LABELS:
            try:
                btn = await page.query_selector(f"button[aria-label*='{label}']")
                if btn and await btn.is_visible():
                    await self._human_click(f"button[aria-label*='{label}']")
                    await asyncio.sleep(2)
                    logger.info("Left meeting successfully")
                    return
            except Exception:
                continue
        logger.warning("Leave button not found — navigating away directly")
        await page.goto("https://meet.google.com/", wait_until="domcontentloaded")

    # ── Participant Avatars ─────────────────────────────────────────────────

    async def capture_participant_avatars(self, output_dir: str) -> dict[str, str]:
        """
        Open the participant panel, extract avatar image URLs and names,
        download each avatar, and return a dict of {speaker_name: avatar_file_path}.
        """
        page = self.page
        avatars: dict[str, str] = {}
        avatar_dir = Path(output_dir) / "avatars"
        ensure_dir(avatar_dir)

        try:
            # Open participant panel by clicking the People button
            people_btn = None
            for label in ["Show everyone", "People", "participant"]:
                try:
                    btn = await page.wait_for_selector(
                        f"button[aria-label*='{label}' i]", timeout=3000
                    )
                    if btn and await btn.is_visible():
                        people_btn = btn
                        break
                except Exception:
                    continue

            if people_btn:
                await people_btn.click()
                await asyncio.sleep(2)  # Wait for panel to open
                logger.info("Participant panel opened for avatar capture")

            avatar_data = await page.evaluate("""
            () => {
                const results = [];
                const seen = new Set();
                const blacklist = [
                    'Returning to home screen',
                    "You're the only one here",
                    'Are you still there?',
                    'You are alone',
                    'participants',
                    'participant',
                    'Mute',
                    'Pin',
                    'Remove',
                    'Ask to join',
                    'Request to join',
                    'Admit',
                    'Join now',
                    'Join',
                    'Start meeting',
                    'Check your audio and video',
                    'Got it'
                ].map(s => s.toLowerCase());

                function isBlacklisted(name) {
                    if (!name || name.length <= 1 || name.length > 60) return true;
                    if (name.toLowerCase() === 'you') return true;
                    const low = name.toLowerCase();
                    return blacklist.some(b => low.includes(b));
                }
                
                // Method 1: Participant list panel images (Google Accounts)
                const imgs = document.querySelectorAll('img');
                for (const img of imgs) {
                    const src = img.src || '';
                    if (!src.includes('googleusercontent.com')) continue;
                    if (seen.has(src)) continue;
                    seen.add(src);

                    let name = 'Unknown';
                    let el = img.parentElement;
                    let depth = 0;
                    while (el && depth < 5) {
                        const spans = el.querySelectorAll('span, div');
                        for (const s of spans) {
                            const t = (s.innerText || '').trim();
                            if (!isBlacklisted(t) && !src.includes(t)) {
                                name = t;
                                break;
                            }
                        }
                        if (name !== 'Unknown') break;
                        el = el.parentElement;
                        depth++;
                    }

                    if (name !== 'Unknown') {
                        let hiRes = src.replace(/=s\\d+/, '=s256').replace(/\\/s\\d+\\//, '/s256/');
                        results.push({ name, url: hiRes, type: 'image' });
                    }
                }

                // Method 2: Capture guest icons (initial circles)
                const divs = document.querySelectorAll('div');
                for (const div of divs) {
                    if (div.innerText && div.innerText.length >= 1 && div.innerText.length <= 2 &&
                        div.offsetWidth > 0 && div.offsetWidth === div.offsetHeight) {
                        
                        let name = 'Unknown';
                        let el = div.parentElement;
                        let depth = 0;
                        while (el && depth < 5) {
                            const spans = el.querySelectorAll('span, div');
                            for (const s of spans) {
                                const t = (s.innerText || '').trim();
                                if (!isBlacklisted(t) && t !== div.innerText) {
                                    name = t;
                                    break;
                                }
                            }
                            if (name !== 'Unknown') break;
                            el = el.parentElement;
                            depth++;
                        }
                        
                        if (name !== 'Unknown' && !seen.has(name)) {
                            seen.add(name);
                            results.push({ name, initials: div.innerText, color: div.style.backgroundColor, type: 'guest' });
                        }
                    }
                }
                return results;
            }
            """)

            if not avatar_data:
                logger.info("No avatars found in participant panel")
                return avatars

            logger.info("Found %d participant avatar(s)", len(avatar_data))

            # Download each avatar
            for entry in avatar_data:
                name = entry.get("name", "Unknown")
                if name == "Unknown":
                    continue

                safe_name = "".join(c if c.isalnum() or c in " _-" else "_" for c in name).strip()
                safe_name = safe_name.replace(" ", "_")
                file_path = avatar_dir / f"{safe_name}.png"

                if entry.get("type") == "image":
                    url = entry.get("url", "")
                    try:
                        response = await page.request.get(url)
                        if response.ok:
                            body = await response.body()
                            file_path.write_bytes(body)
                            avatars[name] = str(file_path)
                            logger.info("Saved avatar for '%s' → %s", name, file_path)
                    except Exception as e:
                        logger.warning("Error downloading avatar for '%s': %s", name, e)
                elif entry.get("type") == "guest":
                    # For guests, we'll just record the fact they had an initial icon
                    # We could generate a placeholder image here if needed
                    logger.info("Guest participant detected: '%s' (initials: %s)", name, entry.get("initials"))
                    avatars[name] = "guest_placeholder"

            # Close the participant panel
            if people_btn:
                try:
                    await people_btn.click()
                except Exception:
                    pass

        except Exception as e:
            logger.warning("Avatar capture failed: %s", e)

        # Save the mapping as JSON
        if avatars:
            import json
            mapping_path = Path(output_dir) / "participants.json"
            mapping_path.write_text(
                json.dumps(
                    [{"name": name, "avatar": path} for name, path in avatars.items()],
                    ensure_ascii=False, indent=2
                ),
                encoding="utf-8",
            )
            logger.info("Participant mapping saved to %s", mapping_path)

        return avatars

    # ── Caption Container Discovery ────────────────────────────────────────

    async def find_captions_container_selector(self) -> str | None:
        """
        Return the first CSS selector that matches the live-caption container,
        or None if none is found.
        """
        selectors = [
            "div[jsname='tgaKEf']",
            "div[jsname='l5F0q']",
            "div[jsname='YSxPC']",
            "div.aSsSbb",
            "div.iJmAhd",
            # data-use-tooltip attribute sometimes marks the caption area
            "div[data-use-tooltip='true'][class*='caption']",
        ]
        for sel in selectors:
            if await self.page.query_selector(sel):
                return sel
        return None

    # ── Debug ──────────────────────────────────────────────────────────────

    async def take_screenshot(self, path: str) -> None:
        """Save a screenshot of the current page for debugging."""
        try:
            ensure_dir(Path(path).parent)
            await self.page.screenshot(path=path, full_page=False)
            logger.info("Screenshot saved: %s", path)
        except Exception as e:
            logger.warning("Screenshot failed: %s", e)