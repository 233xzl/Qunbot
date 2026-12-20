"""Optional HTML to PNG renderer. No Playwright import on the bot's event loop."""

import asyncio
import io
import sys

from PIL import Image

from .models import AutomationConfigError, DeliveryContent

MAX_BYTES = 4 * 1024 * 1024


def validate_png(data):
    if not isinstance(data, bytes) or len(data) > MAX_BYTES:
        raise AutomationConfigError("invalid image size")
    try:
        with Image.open(io.BytesIO(data), formats=["PNG"]) as im:
            if im.width > 2048 or im.height > 4096 or getattr(im, "is_animated", False):
                raise ValueError
            im.verify()
        with Image.open(io.BytesIO(data), formats=["PNG"]) as im:
            im.load()
    except Exception:
        raise AutomationConfigError("invalid PNG") from None


class Renderer:
    def __init__(self):
        self.limit = asyncio.Semaphore(1)

    async def card(self, html: str, text: str) -> DeliveryContent:
        fallback = DeliveryContent("text", text)
        data = html.encode("utf8")
        if len(data) > 128 * 1024:
            raise AutomationConfigError("oversized card")
        async with self.limit:
            try:
                async with asyncio.timeout(12):
                    proc = await asyncio.create_subprocess_exec(
                        sys.executable,
                        "-m",
                        "group_agent.automation.render_worker",
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    try:
                        png, _ = await proc.communicate(data)
                    finally:
                        if proc.returncode is None:
                            proc.kill()
                            await proc.wait()
                    if not proc.returncode:
                        return DeliveryContent("image", text, png)
            except (OSError, TimeoutError, NotImplementedError, AutomationConfigError):
                pass
        return fallback
