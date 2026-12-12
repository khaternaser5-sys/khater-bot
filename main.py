"""khater bot - a Telegram download bot.

Send it a public video link (YouTube, Facebook, TikTok, Instagram, X ...) and it
sends the video file back. Webhook mode, so it survives free hosts that sleep.
"""
import asyncio
import hashlib
import logging
import os
import time
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import FSInputFile, Message
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

from downloader import DownloadError, cleanup, fetch_media, sanitize_filename

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("khater-bot")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
RAW_SECRET = os.environ.get("WEBHOOK_SECRET", "khater-bot-secret").strip()
# Telegram only accepts A-Z a-z 0-9 _ - . in a webhook secret token, and hosts
# generate values with other characters, so the webhook secret is a hash of the
# env var: same input, same path, always a legal token.
WEBHOOK_SECRET = hashlib.sha256(RAW_SECRET.encode()).hexdigest()[:48]
PUBLIC_URL = (os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
PORT = int(os.environ.get("PORT", "8080"))
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "49"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
COOLDOWN_SECONDS = int(os.environ.get("COOLDOWN_SECONDS", "30"))
PER_HOUR = int(os.environ.get("PER_HOUR", "20"))
MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT", "2"))

if not BOT_TOKEN:
    raise SystemExit("BOT_TOKEN is missing - set it in the host's environment variables")

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
slots = asyncio.Semaphore(MAX_CONCURRENT)

_last_use: dict[int, float] = {}
_usage: dict[int, list[float]] = {}

WELCOME = (
    "أهلاً 👋\n"
    "ابعتلي لينك فيديو من يوتيوب أو فيسبوك أو تيك توك أو انستجرام وهجيبلك الملف نفسه.\n\n"
    "ملاحظات سريعة:\n"
    "• أقصى حجم للملف ٥٠ ميجا (حد تليجرام للبوتات).\n"
    "• الفيديوهات الخاصة أو اللي محتاجة تسجيل دخول مش هتشتغل.\n"
    f"• {PER_HOUR} فيديو في الساعة كحد أقصى."
)

NOT_A_LINK = "ابعتلي لينك فيديو بس، مثال:\nhttps://www.youtube.com/watch?v=..."


def _rate_limited(user_id: int) -> str | None:
    now = time.time()
    last = _last_use.get(user_id, 0.0)
    if now - last < COOLDOWN_SECONDS:
        wait = int(COOLDOWN_SECONDS - (now - last)) + 1
        return f"استنى {wait} ثانية بين كل فيديو والتاني."
    hits = [t for t in _usage.get(user_id, []) if now - t < 3600]
    if len(hits) >= PER_HOUR:
        return f"وصلت للحد الأقصى ({PER_HOUR} فيديو في الساعة). جرب بعد شوية."
    _usage[user_id] = hits
    return None


def _remember(user_id: int) -> None:
    now = time.time()
    _last_use[user_id] = now
    _usage.setdefault(user_id, []).append(now)


@dp.message(CommandStart())
async def on_start(message: Message) -> None:
    await message.answer(WELCOME)


@dp.message(Command("help"))
async def on_help(message: Message) -> None:
    await message.answer(WELCOME)


@dp.message(Command("id"))
async def on_id(message: Message) -> None:
    await message.answer(f"chat id: <code>{message.chat.id}</code>")


@dp.message(F.text)
async def on_text(message: Message) -> None:
    text = (message.text or "").strip()
    if not text.lower().startswith(("http://", "https://")):
        await message.answer(NOT_A_LINK)
        return

    user_id = message.from_user.id if message.from_user else message.chat.id
    limited = _rate_limited(user_id)
    if limited:
        await message.answer(limited)
        return

    _remember(user_id)
    status = await message.answer("بجيب الفيديو... ⏳")

    result = None
    async with slots:
        try:
            result = await asyncio.to_thread(fetch_media, text, MAX_UPLOAD_BYTES)
        except DownloadError as exc:
            await status.edit_text(f"⚠️ {exc}")
            return
        except Exception as exc:  # noqa: BLE001
            log.exception("download failed")
            await status.edit_text("⚠️ حصلت مشكلة وأنا بنزّل الفيديو. جرب تاني.")
            return

        path = Path(result["path"])
        size_mb = result["size"] / (1024 * 1024)
        caption = f"<b>{result['title'][:180]}</b>\n{size_mb:.1f} MB"
        if result.get("duration"):
            caption += f" • {result['duration'] // 60}:{result['duration'] % 60:02d}"

        try:
            await message.answer_video(
                FSInputFile(path, filename=f"{sanitize_filename(result['title'])}.mp4"),
                caption=caption,
                supports_streaming=True,
                duration=result.get("duration") or None,
                width=result.get("width") or None,
                height=result.get("height") or None,
            )
            await status.delete()
        except Exception:  # noqa: BLE001
            log.exception("video send failed, trying as document")
            try:
                await message.answer_document(
                    FSInputFile(path, filename=f"{sanitize_filename(result['title'])}.mp4"),
                    caption=caption,
                )
                await status.delete()
            except Exception as exc:  # noqa: BLE001
                log.exception("document send failed")
                await status.edit_text("⚠️ نزّلت الفيديو بس مش عارف أبعته. جرّب تاني.")
                raise exc
        finally:
            if result:
                cleanup(result["path"])


async def selftest(request: web.Request) -> web.Response:
    """Guarded probe: fetch a link from the server itself and report what happened.

    GET /selftest?secret=WEBHOOK_SECRET&url=...
    Returns metadata only, never the file. Used to check which platforms a
    datacenter IP can actually reach.
    """
    if request.query.get("secret") not in (RAW_SECRET, WEBHOOK_SECRET):
        return web.Response(status=403, text="forbidden")
    url = request.query.get("url", "")
    if not url.startswith("http"):
        return web.json_response({"error": "bad url"}, status=400)
    started = time.time()
    try:
        result = await asyncio.to_thread(fetch_media, url, MAX_UPLOAD_BYTES)
    except DownloadError as exc:
        return web.json_response(
            {"ok": False, "error": str(exc), "detail": getattr(exc, "detail", "")}, status=502
        )
    except Exception as exc:  # noqa: BLE001
        return web.json_response({"ok": False, "error": type(exc).__name__}, status=500)
    payload = {
        "ok": True,
        "title": result["title"],
        "duration": result["duration"],
        "width": result["width"],
        "height": result["height"],
        "bytes": result["size"],
        "seconds": round(time.time() - started, 1),
    }
    cleanup(result["path"])
    return web.json_response(payload)


async def health(_: web.Request) -> web.Response:
    return web.Response(text="ok")


async def index(_: web.Request) -> web.Response:
    return web.Response(text="khater bot is running")


async def on_startup(app: web.Application) -> None:
    if not PUBLIC_URL:
        log.warning("PUBLIC_URL/RENDER_EXTERNAL_URL is empty - webhook not set")
        return
    url = f"{PUBLIC_URL}/webhook/{WEBHOOK_SECRET}"
    await bot.set_webhook(
        url=url,
        secret_token=WEBHOOK_SECRET,
        allowed_updates=dp.resolve_used_update_types(),
        drop_pending_updates=True,
    )
    log.info("webhook set to %s", url)


async def on_shutdown(app: web.Application) -> None:
    await bot.session.close()


def main() -> None:
    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/health", health)
    app.router.add_get("/selftest", selftest)
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)

    SimpleRequestHandler(
        dispatcher=dp, bot=bot, secret_token=WEBHOOK_SECRET
    ).register(app, path=f"/webhook/{WEBHOOK_SECRET}")
    setup_application(app, dp, bot=bot)

    log.info("starting on port %s", PORT)
    web.run_app(app, host="0.0.0.0", port=PORT, print=None)


if __name__ == "__main__":
    main()
