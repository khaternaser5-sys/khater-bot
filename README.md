# khater bot

Telegram bot that takes a public video link (YouTube, Facebook, TikTok, Instagram, X, ...) and
sends the video file back. Runs in webhook mode, so it survives a free host that sleeps.

## How it works

1. You send the bot a link.
2. `yt-dlp` fetches the best MP4 up to 720p; if the file is over the size cap it retries at a
   lower quality and finally re-encodes with `ffmpeg` to fit.
3. The bot uploads the file with `sendVideo`, falling back to `sendDocument` if Telegram refuses
   the codec.

No database. Temp files are deleted right after each send.

## Deploy on Render (free, no card)

1. Create the repo on GitHub and push this folder.
2. On Render: **New > Blueprint**, pick the repo (it reads `render.yaml`), or **New > Web Service**
   with runtime **Docker**.
3. Set the environment variables:

| Variable | Required | Meaning |
| --- | --- | --- |
| `BOT_TOKEN` | yes | Token from @BotFather |
| `WEBHOOK_SECRET` | yes | Random string; also part of the webhook path |
| `WEBHOOK_URL` | no | Public URL of the service. Leave empty on Render, it uses `RENDER_EXTERNAL_URL` |
| `MAX_UPLOAD_MB` | no | Hard cap per file, default `49` (Telegram bots can upload 50 MB) |
| `COOLDOWN_SECONDS` | no | Per-user gap between requests, default `30` |
| `PER_HOUR` | no | Per-user requests per hour, default `20` |
| `COOKIES_B64` | no | base64 of a Netscape `cookies.txt`, for sites that demand a login |

4. The service sleeps after 15 minutes of no traffic on the free plan. The first message after
   that wakes it, so the reply can take up to a minute once. Everything after that is fast.
5. Health check: `GET /health`.

## The one thing only you can do

Open [@BotFather](https://t.me/BotFather) in Telegram, send `/newbot`, choose a name and a
username ending in `bot`, and keep the token it returns. Put it in `BOT_TOKEN`. Never commit it.

## Limits worth knowing

- **50 MB per upload.** That is a Telegram Bot API limit, not a hosting one. Bigger files need a
  self-hosted Bot API server.
- **Private / login-walled videos** usually fail. Adding `COOKIES_B64` helps for sites where you
  are signed in, but it is fragile and can get an account flagged.
- **yt-dlp breaks** whenever a platform changes its player. Rebuild the image (or bump `yt-dlp`)
  when a site stops working.
- **Datacenter IPs** get challenged: YouTube may ask to confirm you are not a bot, and Facebook
  and Instagram rate-limit hard.
- Free hosts sleep, have small disks and little RAM, so do not expect 4K downloads.

## Run locally

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export BOT_TOKEN=... WEBHOOK_URL=https://your-public-url WEBHOOK_SECRET=dev
python main.py
```

For local testing without a public URL, run with polling instead (or use a tunnel such as
`cloudflared tunnel --url http://localhost:8080`).

## License

Private project for khaternaser5-sys.
