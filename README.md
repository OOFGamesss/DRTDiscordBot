# DRT Discord bracket screenshot bot

This bot screenshots a web page (such as a Challonge widget URL) and posts the image in Discord. Discord cannot show inline iframes, so the picture counts as your live bracket view. Whilst a round is active, the bot edits the **same message** repeatedly with a fresher screenshot on a timer.

## What you need

- Python **3.10** or newer  
- A Discord application and bot token  

## Quick setup

### 1. Discord (about five minutes)

1. Sign in at the [Discord Developer Portal](https://discord.com/developers/applications). Create an application if you need one.
2. Open **Bot**, copy **Token**, switch off **Public Bot** if you like, and note the scopes you tick when you invite the bot.
3. Open **OAuth2** then **URL Generator**. Tick **bot** and **applications.commands**.
4. Under bot permissions tick at least **Send Messages**, **Attach Files**, **Embed Links**, and **Read Messages / View Channels** for the channels you plan to use.
5. Paste the invite link in your browser and add the bot to your server.

Slash commands attach to **each server** shortly after the bot joins. Invite links ought to include **applications.commands**. If slash commands stay missing on one server only, invite the bot again with a freshly generated URL that still has **applications.commands** checked.

### 2. Computer (project folder open in a terminal)

**Windows**

```text
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
python -m playwright install chromium
```

**macOS or Linux**

```text
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium
```

The second line activates the virtual environment (`venv`). Whilst it is active, plain `python` and `pip` point at `.venv`.

**requirements.txt** locks dependency versions so a clean install installs the versions this project expects.

After installing dependencies, **`python -m playwright install chromium`** downloads Chromium once. Do it again if you ever upgrade or downgrade the `playwright` package; add **`--force`** if Playwright mentions a missing browser file.

Prefer not to activate? Use the interpreter inside `.venv` for every step, for example `.\.venv\Scripts\python.exe` instead of `python` on Windows. **Run `bot.py` with that same interpreter** so Playwright and your code stay matched.

Copy **`.env.example`** to **`.env`**, paste your **`DISCORD_BOT_TOKEN`** and save.

**Start the bot** (venv active or explicit path):

```text
python bot.py
```

or without activating on Windows:

```text
.\.venv\Scripts\python.exe bot.py
```

Leave the window open whilst the bot is meant to stay online.

The first logs should include **`Python interpreter:`**. If it points somewhere outside your project `.venv`, you are not running the bundled environment; swap to `.venv`'s Python and run **`python -m playwright install chromium`** once more if needed.

## Slash commands

You need **Manage Server** permission. Settings you save (**URL**, **channel**, **refresh interval**) are stored in **`guild_settings.json`** next to `bot.py` and reload when the bot restarts.

| Command | Purpose |
|---------|---------|
| `/set_url` | Page to capture. Paste a **https:** URL or a full `<iframe ...>` tag; **`src`** is read when present. |
| `/set_channel` | Which text channel receives the live post. |
| `/set_refresh` | Seconds between screenshots during a round. Allowed **10** to **60**; default **60**. |
| `/start_game` | Posts one embed message then keeps refreshing its image until **`/end_game`**. |
| `/end_game` | Stops the refresh loop for that server. The old message remains; it stops updating. |

Configure **`/set_url`** and **`/set_channel`** before **`/start_game`**.

## If something goes wrong

- **Slash commands missing:** Check the startup log counted your commands after the server sync (often around five lines). Invite with **applications.commands** again if needed.
- Type **`/`** in a **channel in the guild**, not in a DM.

## Behaviour notes

- Some sites dislike automated browsers or look different from Chrome on your desk.
- The screenshot uses one fixed viewport; it does not crop an iframe on another site's layout.
- Edits pick up shortly after **restart** once slash commands refresh on Discord's side.

Do not publish **`.env`**. **`guild_settings.json`** can hold URLs you care about; it is ignored by git in this project.
