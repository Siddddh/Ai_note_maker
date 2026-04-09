import asyncio
from bypass import BrowserAutomation

async def main():
    bot = BrowserAutomation(headless=False)
    await bot.start()
    
    # Test navigation
    await bot.page.goto("https://meet.google.com/nce-rrhs-rio", wait_until="networkidle")
    await asyncio.sleep(5)  # Check the test results manually
    
    # Test Meet
    await bot.join_meeting("https://meet.google.com/nce-rrhs-rio")
    
    await bot.stop()

if __name__ == "__main__":
    asyncio.run(main())