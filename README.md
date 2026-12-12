# ORBITSTACK Telegram Support Bot

Python Telegram bot for `https://tools.orbitstack.in` with six user-facing options, SQLite ticket storage, Telegram admin alerts, email alerts, and admin ticket commands.

## Included features

1. 🧑‍💻 **Customer Support** — collect name, email (optional/skip), and question.
2. 🐞 **Report a Bug** — collect name, email (optional/skip), affected tool/page, what happened, expected vs. actual behavior, and optional screenshot (forwarded to Telegram admins).
3. 💡 **Suggest a New Tool** — collect name, email (optional/skip), proposed tool name, and what the tool should do.
4. 🛠 **Technical Assistance** — collect name, email (optional/skip), affected tool, and technical issue details.
5. ✉️ **Contact Support** — collect name, email (optional/skip), and message.
6. 🌐 **Open ORBITSTACK Tools** — opens `https://tools.orbitstack.in/` using a Telegram inline URL button without starting a conversation.

Navigation & user commands:
- `/start` — restart bot, clear active draft, and show welcome message
- `/menu` — clear active draft and return to the main menu
- `/cancel` — cancel the current support request
- `/help` — explain available options and commands
- Inline **Back**, **Skip** (on optional steps), and **Cancel** buttons during active conversations

Admin functions:
- `/admin` — command help
- `/stats` — total/open/closed counts
- `/requests` — latest 10 tickets
- `/ticket ID` — ticket details (and attached screenshot if any)
- `/reply ID message` — send a reply to the user in Telegram
- `/close ID` and `/reopen ID` — update ticket status

New tickets are stored in SQLite (`support.db` locally or `/var/data/support.db` on Render) with duplicate-submission protection and sent to configured Telegram admin IDs and the configured Zoho SMTP admin email address.

## 1. Create the Telegram bot

1. Open Telegram and chat with [@BotFather](https://t.me/BotFather).
2. Send `/newbot`, set display name to `Orbitstack Support`.
3. Choose an available username ending in `bot`, for example `OrbitstackSupportBot`.
4. Copy the token. Keep it private; never publish it or commit it to Git.
5. In BotFather, use `/setdescription`, `/setabouttext`, and `/setcommands` if desired. The bot also sets its command menu at startup.

## 2. Find your Telegram numeric user ID

Start a trusted Telegram ID helper bot such as `@userinfobot`, or use a small temporary `getUpdates` script with your own bot. Put your numeric Telegram user ID in `ADMIN_IDS`. Multiple admins can be comma-separated, e.g. `11111111,22222222`.

Important: each admin must open your bot and press Start once before the bot can send them notifications.

## 3. Configure email notifications

Use SMTP credentials from your email provider. For a Google Workspace/Gmail mailbox, use an app password if the account has 2-Step Verification and app passwords are permitted. Do not use your normal account password. For a domain mailbox, use the SMTP host, port, username, and password supplied by the email host.

The bot sends email to `ADMIN_EMAIL`. Telegram notifications are sent to every ID in `ADMIN_IDS`. If SMTP settings are incomplete, Telegram notifications and ticket storage still work; email alerts are skipped and a log entry is written.

## 4. Run locally on Windows

Open PowerShell in this folder:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
notepad .env
python bot.py
```

Fill in `BOT_TOKEN`, `ADMIN_IDS`, and Zoho SMTP settings (`SMTP_HOST=smtppro.zoho.com`, `SMTP_PORT=587`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, `ADMIN_EMAIL`) in `.env`. Keep the terminal running while testing.

Run the automated test suite:

```powershell
python -m unittest discover -s tests -v
```

Test manually from Telegram:
- Open your bot and press `/start`.
- Try all six menu buttons, Back/Skip/Cancel buttons, and `/menu` / `/cancel`.
- Send a bug report and attach a screenshot; verify the admin receives both the ticket alert and forwarded image.
- As an admin, run `/stats`, `/requests`, `/ticket 1`, and `/reply 1 Thanks, we are looking into this.`

## 5. Deploy to Render

This bot uses long polling, so deploy it as a background worker (not a web service).

1. Push this project folder to a private GitHub repository.
2. In Render, create a new **Blueprint** and connect the repository. Render reads `render.yaml`.
3. Set all environment variables in the Render service:
   - `BOT_TOKEN`
   - `ADMIN_IDS`
   - `ADMIN_EMAIL`
   - `SMTP_HOST`
   - `SMTP_PORT`
   - `SMTP_USER`
   - `SMTP_PASSWORD`
   - `SMTP_FROM`
4. Deploy. Check logs for `ORBITSTACK Support bot is starting...`.
5. The Render persistent disk is mounted at `/var/data`; SQLite database is saved at `/var/data/support.db`.

The included Render configuration uses a paid `starter` worker and a persistent disk. Confirm current Render pricing and persistent-disk requirements before deployment; free instances may sleep or have ephemeral storage and are not suitable for reliable always-on bot operation.

Alternative: run the Dockerfile on an always-on VPS. Mount a persistent volume and set the same environment variables.

## 6. Security and operations

- Never share your bot token, SMTP password, or `.env` file.
- Restrict `ADMIN_IDS` to trusted numeric Telegram user IDs.
- Back up `support.db` regularly.
- This starter stores Telegram IDs, names, optional emails, issue descriptions, and screenshot Telegram file IDs. Add a privacy notice and retention policy before public launch.
- The screenshot Telegram `file_id` is saved in SQLite and forwarded to configured Telegram admins alongside the ticket ID.
- Use HTTPS links only for public website links.
- Test email delivery and admin notifications before sharing the bot publicly.

## Notes

This is a deployable starter project, not a hosted deployment. You must supply your own BotFather token, admin Telegram ID, SMTP credentials, and hosting account. No credentials are embedded in this project.
