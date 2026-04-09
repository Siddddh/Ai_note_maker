#!/usr/bin/env python3
"""
Python approximation of the Rust 'not_a_robot' Chrome AI example.
⚠️ Requires: Chrome Canary + flags enabled + Playwright

Prerequisites:
1. Install Chrome Canary: https://www.google.com/chrome/canary/
2. Enable flags:
   - chrome://flags/#optimization-guide-on-device-model → Enabled
   - chrome://flags/#prompt-api-for-gemini-nano → Enabled
3. Install: pip install playwright
4. Install browsers: playwright install chromium
"""

import asyncio
import json
import os
from pathlib import Path
from playwright.async_api import async_playwright, Page, Browser

# Configuration
URL = "https://meet.google.com/ffx-znwn-ydw"
OUTPUT_DIR = Path("not_a_robot_chrome_ai_results")
CHROME_PATH = "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary"  # macOS example

async def setup_chrome_ai_session(page: Page):
    """
    Inject JavaScript to access Chrome's built-in LanguageModel API.
    This mirrors the Rust code's use_chrome_ai = true behavior.
    """
    # Check if LanguageModel API is available
    availability = await page.evaluate("""
        async () => {
            if (typeof LanguageModel === 'undefined') return 'unavailable';
            return await LanguageModel.availability();
        }
    """)
    
    if availability != 'available':
        print(f"⚠️ LanguageModel API status: {availability}")
        print("💡 Ensure Chrome Canary flags are enabled and model is downloaded")
        return None
    
    # Create AI session with context constraints (mirrors Rust config)
    session_created = await page.evaluate("""
        async () => {
            try {
                const session = await LanguageModel.create({
                    // Gemini Nano has limited context - keep prompts concise
                    // expectedInputs/Outputs can specify languages/modalities
                });
                return { success: true };
            } catch (e) {
                return { success: false, error: e.message };
            }
        }
    """)
    
    return session_created

async def prompt_chrome_ai(page: Page, instruction: str, context: dict) -> dict:
    """
    Send a prompt to Chrome's Gemini Nano and get structured JSON response.
    Mirrors Rust's RemoteMultimodalConfigs behavior.
    """
    # Prepare context: HTML snippet + screenshot description + URL
    prompt_data = {
        "instruction": instruction,
        "url": context.get("url"),
        "title": context.get("title"),
        "html_snippet": context.get("html", "")[:4000],  # Limit context like Rust code
        "task_hint": "Complete ALL levels. Track progress. Report current_level and level_name in extracted JSON."
    }
    
    # Execute prompt via JavaScript in browser context
    result = await page.evaluate("""
        async (data) => {
            const session = window.__aiSession;
            if (!session) throw new Error('AI session not initialized');
            
            const prompt = `
                ${data.instruction}
                
                Page: ${data.url}
                Title: ${data.title}
                
                HTML Context:
                ${data.html_snippet}
                
                ${data.task_hint}
                
                Respond with valid JSON containing:
                {
                  "extracted": {
                    "current_level": number,
                    "level_name": string,
                    "action": "click" | "type" | "wait" | "none",
                    "selector": string | null,
                    "value": string | null
                  },
                  "memory_ops": [],
                  "confidence": number
                }
            `;
            
            // Use prompt() for short responses or promptStreaming() for long ones
            const response = await session.prompt(prompt, {
                responseConstraint: {
                    type: "object",
                    properties: {
                        extracted: { type: "object" }
                    },
                    required: ["extracted"]
                }
            });
            
            return JSON.parse(response);
        }
    """, prompt_data)
    
    return result

async def track_progress(page: Page, levels_completed: list) -> dict:
    """Extract current level info from page, similar to Rust's page.extra_remote_multimodal_data"""
    level_info = await page.evaluate("""
        () => {
            // These selectors are specific to neal.fun/not-a-robot/
            const levelEl = document.querySelector('[data-level]') || 
                           document.querySelector('.level-indicator');
            const levelNameEl = document.querySelector('.level-name');
            
            return {
                current_level: levelEl ? parseInt(levelEl.dataset.level || levelEl.textContent) : 0,
                level_name: levelNameEl ? levelNameEl.textContent.trim() : 'Unknown',
                page_state: document.body.innerHTML.substring(0, 2000)
            };
        }
    """)
    return level_info

async def main():
    # Setup
    OUTPUT_DIR.mkdir(exist_ok=True)
    print(f"🎯 'Not A Robot' Challenge (Chrome AI via Python)")
    print(f"📁 Output: {OUTPUT_DIR}")
    
    async with async_playwright() as p:
        # Launch Chrome Canary with AI flags (critical!)
        launch_args = [
            '--enable-features=OptimizationGuideOnDeviceModel:BypassPerfRequirement/true,PromptAPIForGeminiNano',
            '--no-first-run',
            f'--user-data-dir={Path.home() / ".chrome-ai-profile"}',
        ]
        
        # Use existing Chrome via CDP or launch new instance
        chrome_url = os.getenv("CHROME_URL")
        if chrome_url:
            print(f"🔗 Connecting to Chrome: {chrome_url}")
            browser = await p.chromium.connect_over_cdp(chrome_url)
        else:
            print(f"🚀 Launching Chrome Canary: {CHROME_PATH}")
            browser = await p.chromium.launch(
                executable_path=CHROME_PATH,
                args=launch_args,
                headless=False  # AI features may require visible browser
            )
        
        context = await browser.new_context(
            viewport={"width": 1440, "height": 1080},
            device_scale_factor=2.0
        )
        page = await context.new_page()
        
        # Initialize Chrome AI session
        print("🤖 Initializing Chrome AI session...")
        ai_ready = await setup_chrome_ai_session(page)
        if not ai_ready:
            print("❌ Failed to initialize AI. Check Chrome flags and model download.")
            await browser.close()
            return
        
        # Store session in page for reuse
        await page.evaluate("() => { window.__aiSession = window.__aiSession || null; }")
        
        # Navigate to challenge
        print(f"🌐 Navigating to {URL}")
        await page.goto(URL, wait_until="networkidle")
        
        # Main automation loop (simplified version of Rust's subscription pattern)
        levels_completed = []
        highest_level = 0
        max_rounds = 200
        
        for round_num in range(max_rounds):
            print(f"\n🔄 Round {round_num + 1}/{max_rounds}")
            
            # Get page context
            page_context = {
                "url": page.url,
                "title": await page.title(),
                "html": await page.content()
            }
            
            # Track level progress
            level_info = await track_progress(page, levels_completed)
            print(f"📊 Level: {level_info['current_level']} - {level_info['level_name']}")
            
            if level_info['current_level'] > highest_level:
                if highest_level > 0:
                    print(f"✅ Level {highest_level} COMPLETED!")
                    levels_completed.append(highest_level)
                highest_level = level_info['current_level']
            
            # Check if challenge is complete
            if "completed" in level_info['level_name'].lower() or level_info['current_level'] > 50:
                print("🎉 Challenge completed!")
                break
            
            # Prompt Chrome AI for next action
            instruction = "Analyze the page and determine the next action to progress in the Not A Robot challenge."
            
            try:
                ai_response = await prompt_chrome_ai(page, instruction, page_context)
                extracted = ai_response.get("extracted", {})
                
                print(f"🤖 AI Action: {extracted.get('action')} on '{extracted.get('selector')}'")
                
                # Execute AI-suggested action (simplified)
                if extracted.get("action") == "click" and extracted.get("selector"):
                    await page.click(extracted["selector"], timeout=5000)
                elif extracted.get("action") == "type" and extracted.get("value"):
                    await page.fill(extracted["selector"], extracted["value"])
                
                # Wait for page to stabilize
                await page.wait_for_load_state("networkidle", timeout=10000)
                
            except Exception as e:
                print(f"⚠️ AI prompt error: {e}")
                await page.wait_for_timeout(2000)  # Fallback wait
            
            # Save periodic screenshot
            if round_num % 10 == 0:
                screenshot_path = OUTPUT_DIR / f"round_{round_num}.png"
                await page.screenshot(path=screenshot_path)
                print(f"📸 Saved: {screenshot_path}")
        
        # Final screenshot
        final_path = OUTPUT_DIR / "final_screenshot.png"
        await page.screenshot(path=final_path)
        print(f"✅ Final screenshot: {final_path}")
        
        # Summary
        print(f"\n📈 Results:")
        print(f"   Highest level: {highest_level}")
        print(f"   Levels completed: {len(levels_completed)}")
        print(f"   Completed: {levels_completed}")
        
        await browser.close()

if __name__ == "__main__":
    asyncio.run(main())