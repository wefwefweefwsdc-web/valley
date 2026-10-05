# Azizbek SAT USTAMA

A Telegram invite bot for math teachers in Uzbekistan who are working towards the 50%
salary supplement ("ustama") that a Digital SAT Math score of 750+ gives. It is a copy of
the SAT VALLEY referral bot, fully in Uzbek, running on its own database so the live
Valley bot and site are never touched.

## How it works

1. A teacher starts @azizbek_sat_ustama_bot and subscribes to the required channels.
2. The bot gives them a post with a personal invite link to forward to colleagues.
3. A colleague counts as an invite once they start the bot through that link and join
   every channel. Leaving a channel takes the invite away again.
4. At 5 invites (the campaign's `required_invites`) the teacher can join the private
   group; the bot approves the join request automatically.
5. The top inviters win the campaign's prizes. The live ranking is on the website at
   `/reyting` and in the bot under "🏆 Reyting".

The "📘 SAT ustama haqida" button (and `/ustama`) explains the ustama rules to anyone,
before any channel check. The facts and their sources are in
[sat-ustama-research.md](sat-ustama-research.md); the text is `USTAMA_INFO` in
`app/bot/texts.py`. Re-check it whenever the certificate list (Adliya vazirligi, 3515) is
amended.

## Railway (project sat-valley, environment production)

| Service | What | Deploy |
|---|---|---|
| `sat-ustama-app` | Website + API + admin panel (`Dockerfile.prod`, chosen by the `RAILWAY_DOCKERFILE_PATH` variable) | `railway up --service sat-ustama-app` from the repo root |
| `sat-ustama-bot` | The bot, long polling (`deploy/bot/`) | `scripts/deploy_ustama_bot.sh` |
| `Postgres-AWzj` | The USTAMA database (separate from Valley's `Postgres`) | — |
| `Redis` | Shared with Valley, but USTAMA uses database `/1` | — |

The web service runs the migrations on every deploy; the bot waits for them. The bot
service must stay at **one replica**: two pollers on one token fight over updates.

Variables to know:

- `TELEGRAM_BOT_TOKEN` — set it on `sat-ustama-bot` only. `sat-ustama-app` reads it by
  reference (`${{sat-ustama-bot.TELEGRAM_BOT_TOKEN}}`).
- `TELEGRAM_ADMIN_IDS` — references Valley's admin ids; admins get /stats, /recheck and
  the chat-id messages.
- `ADMIN_EMAIL` / `ADMIN_PASSWORD` — the website owner account, created on the first boot
  (`scripts/bootstrap_admin.py`). Change the password in the app afterwards.
- `HOME_REDIRECT=/reyting` — the bare domain opens the leaderboard.
- `FRONTEND_URL` / `CORS_ORIGINS` — the site's public address. Update both if you move
  it to a custom domain (e.g. `ustama.1600.uz`).

## Setting up a campaign

1. Add the bot as an **admin** to every required channel and to the private group (with
   the right to invite users via link). The bot messages the admins each chat's ID.
2. Log in at `<site>/login` with `ADMIN_EMAIL`, open Admin → Marketing → Referrals.
3. Create the campaign: title, 5 required invites, prizes (one per line), dates, the
   private group's chat ID, and the channels. Activate it.

## Photo

The invite post is a photo with a caption when `app/bot/assets/teacher.jpg` exists, and
plain text otherwise. Add Azizbek's photo there and redeploy the bot.
