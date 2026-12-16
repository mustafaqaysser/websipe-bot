# Websipe Bot

24/7 Telegram control bot for the (private) Websipe Autonomous Factory.
This repo is public only so GitHub-hosted runners stay free; it contains
no factory code and no secrets (tokens live in GitHub Secrets).

- `telegram_bot.py` — long-poll serve loop (hourly ~55-min sessions)
- `bot_state.json` — Telegram offset + settings (voice/topic/toggles),
  read by the factory workflow on each run

Main menu: last video, run factory now, status, schedule, ideas,
history, voice switch, next topic, prices, portfolio, IG status,
notification/publish toggles, help.
