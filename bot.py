"""
Discord bot: screenshot an iframe/page URL periodically and edit a single embed message.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from importlib import metadata as importlib_metadata
from pathlib import Path
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
from playwright.async_api import Browser, Page, Playwright, async_playwright

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)

SETTINGS_PATH = Path(__file__).with_name("guild_settings.json")

MIN_REFRESH_SECONDS = 10.0
MAX_REFRESH_SECONDS = 60.0
DEFAULT_REFRESH_SECONDS = 60.0

IFRAME_SRC_RE = re.compile(r"src\s*=\s*[\"']([^\"']+)[\"']", re.I)


def parse_embed_url(raw: str) -> str:
    """Accept a bare URL or full <iframe ...> HTML; return the URL to screenshot."""
    text = raw.strip()
    if not text:
        raise ValueError("URL is empty.")
    m = IFRAME_SRC_RE.search(text)
    if m:
        return m.group(1).strip()
    if text.lower().startswith("http://") or text.lower().startswith("https://"):
        return text
    raise ValueError(
        "Could not find a URL. Paste either a full `https://...` link or the iframe HTML."
    )


def _clamp_refresh_seconds(seconds: float) -> float:
    return min(MAX_REFRESH_SECONDS, max(MIN_REFRESH_SECONDS, float(seconds)))


def _format_refresh_caption(seconds: float) -> str:
    sec = int(round(_clamp_refresh_seconds(seconds)))
    if sec == 60:
        return "every **1 minute**"
    if sec % 60 == 0 and sec > 0:
        n = sec // 60
        return f"every **{n} minutes**"
    return f"every **{sec}s**"


@dataclass
class GuildConfig:
    target_url: Optional[str] = None
    channel_id: Optional[int] = None
    refresh_seconds: float = DEFAULT_REFRESH_SECONDS
    live_message: Optional[discord.Message] = None
    refresh_task: Optional[asyncio.Task] = None
    browser: Optional[Browser] = None
    page: Optional[Page] = None
    playwright: Optional[Playwright] = None


def _load_all_guild_settings() -> dict[int, dict[str, Any]]:
    if not SETTINGS_PATH.is_file():
        return {}
    try:
        raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Could not load %s: %s", SETTINGS_PATH, exc)
        return {}
    out: dict[int, dict[str, Any]] = {}
    for key, blob in raw.items():
        try:
            gid = int(key)
        except (TypeError, ValueError):
            continue
        if isinstance(blob, dict):
            out[gid] = blob
    return out


def _apply_blob_to_cfg(cfg: GuildConfig, blob: dict[str, Any]) -> None:
    ch = blob.get("channel_id")
    if ch is not None:
        try:
            cfg.channel_id = int(ch)
        except (TypeError, ValueError):
            pass
    url = blob.get("target_url")
    if isinstance(url, str) and url.strip():
        cfg.target_url = url.strip()
    rs = blob.get("refresh_seconds")
    if rs is not None:
        try:
            cfg.refresh_seconds = _clamp_refresh_seconds(float(rs))
        except (TypeError, ValueError):
            pass


class BracketBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        super().__init__(command_prefix=commands.when_mentioned, intents=intents)
        self.guild_configs: dict[int, GuildConfig] = {}
        self._synced_command_guilds: set[int] = set()
        self._settings_from_disk: dict[int, dict[str, Any]] = _load_all_guild_settings()

    def cfg(self, guild_id: int) -> GuildConfig:
        if guild_id not in self.guild_configs:
            c = GuildConfig()
            blob = self._settings_from_disk.get(guild_id)
            if blob:
                _apply_blob_to_cfg(c, blob)
            self.guild_configs[guild_id] = c
        return self.guild_configs[guild_id]

    def persist_settings(self) -> None:
        merged = _load_all_guild_settings()
        for gid, c in self.guild_configs.items():
            merged[gid] = {
                "channel_id": c.channel_id,
                "target_url": c.target_url,
                "refresh_seconds": c.refresh_seconds,
            }
        try:
            SETTINGS_PATH.write_text(
                json.dumps({str(k): v for k, v in sorted(merged.items())}, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            log.warning("Could not save %s: %s", SETTINGS_PATH, exc)

    async def sync_slash_commands(self, guild: discord.Guild) -> None:
        if guild.id in self._synced_command_guilds:
            return
        try:
            # Global @bot.tree.command entries live on the global tree only.
            # Guild sync uploads _guild_commands[guild.id]; without this copy they would stay empty.
            self.tree.copy_global_to(guild=guild)
            registered = await self.tree.sync(guild=guild)
            self._synced_command_guilds.add(guild.id)
            log.info(
                "Slash commands synced for guild %s (%s): %s command(s)",
                getattr(guild, "name", "?"),
                guild.id,
                len(registered),
            )
        except discord.Forbidden:
            log.warning(
                "Slash command sync forbidden for guild %s. "
                "Re-invite the bot with the applications.commands scope.",
                guild.id,
            )
        except discord.HTTPException as exc:
            log.warning("Slash command sync failed for guild %s: %s", guild.id, exc)


bot = BracketBot()

_CONSENT_CLICK_ORDER_EXACT = (
    "Accept all",
    "Accept All",
    "Allow all",
    "ALLOW ALL",
    "I agree",
    "Agree & continue",
    "Agree and continue",
    "Agree",
    "Consent",
    "Accept",
)


async def _try_dismiss_consent_in_frame(frame) -> bool:
    """Try one obvious CMP / consent button inside a frame. Returns True if a click succeeded."""
    for nm in _CONSENT_CLICK_ORDER_EXACT:
        try:
            loc = frame.get_by_role("button", name=nm, exact=True)
            cnt = await loc.count()
            for i in range(min(cnt, 8)):
                btn = loc.nth(i)
                try:
                    if await btn.is_visible(timeout=220):
                        await btn.click(timeout=5_000)
                        return True
                except Exception:
                    continue
        except Exception:
            continue
    try:
        loc = frame.get_by_role("button", name=re.compile(r"\baccept(\s+all)?\b", re.I))
        cnt = await loc.count()
        for i in range(min(cnt, 5)):
            btn = loc.nth(i)
            try:
                if await btn.is_visible(timeout=220):
                    await btn.click(timeout=5_000)
                    return True
            except Exception:
                continue
    except Exception:
        pass
    return False


async def dismiss_privacy_overlays(page: Page) -> None:
    """Try to dismiss cookie / privacy modals across all frames."""
    await asyncio.sleep(0.35)
    for _ in range(3):
        clicked = False
        for frame in list(page.frames):
            try:
                if await _try_dismiss_consent_in_frame(frame):
                    clicked = True
                    await asyncio.sleep(0.55)
                    break
            except Exception:
                continue
        if not clicked:
            break


async def _close_secondary_tabs(browser: Browser, keep: Page) -> None:
    """Pop-up ads or trackers may open extra tabs; Browser has contexts, pages live on each context."""
    for ctx in browser.contexts:
        for pg in list(ctx.pages):
            if pg is not keep:
                try:
                    if not pg.is_closed():
                        await pg.close()
                except Exception:
                    pass


async def _launch_chromium(playwright_inst: Playwright) -> Browser:
    """Prefer headless shell; fall back to full Chromium if the shell binary is absent."""
    try:
        return await playwright_inst.chromium.launch(headless=True)
    except Exception as exc:
        err = str(exc).lower()
        missing_bin = "doesn't exist" in err or "does not exist" in err
        if not missing_bin or ("executable" not in err and "browser" not in err):
            raise
        log.warning(
            "Headless Chromium executable missing (%s). Retrying with full Chromium "
            '(install fix: "%s" -m playwright install chromium --force)',
            exc,
            sys.executable,
        )
        return await playwright_inst.chromium.launch(headless=False)


async def ensure_browser(cfg: GuildConfig) -> tuple[Browser, Page]:
    if cfg.playwright is None:
        cfg.playwright = await async_playwright().start()
    if cfg.browser is None:
        cfg.browser = await _launch_chromium(cfg.playwright)
    if cfg.page is None or cfg.page.is_closed():
        log.info(
            "Playwright: opened one browser tab for this session; refreshes reuse this tab "
            "(same window, navigation only)."
        )
        cfg.page = await cfg.browser.new_page(
            viewport={"width": 1400, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
            ),
        )
    return cfg.browser, cfg.page


async def capture_screenshot(cfg: GuildConfig, url: str) -> bytes:
    await ensure_browser(cfg)
    page = cfg.page
    assert page is not None and cfg.browser is not None
    await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
    await asyncio.sleep(1)
    await _close_secondary_tabs(cfg.browser, page)
    await dismiss_privacy_overlays(page)
    await asyncio.sleep(1.25)
    png = await page.screenshot(type="png", full_page=False)
    return png


async def close_session_browser(cfg: GuildConfig) -> None:
    if cfg.page and not cfg.page.is_closed():
        await cfg.page.close()
    cfg.page = None
    if cfg.browser:
        await cfg.browser.close()
    cfg.browser = None
    if cfg.playwright:
        await cfg.playwright.stop()
    cfg.playwright = None


def _cancel_refresh(cfg: GuildConfig) -> None:
    if cfg.refresh_task and not cfg.refresh_task.done():
        cfg.refresh_task.cancel()
    cfg.refresh_task = None


async def refresh_loop(guild_id: int) -> None:
    cfg = bot.cfg(guild_id)
    try:
        while True:
            await asyncio.sleep(_clamp_refresh_seconds(cfg.refresh_seconds))
            if not cfg.target_url or not cfg.live_message:
                break
            try:
                png = await capture_screenshot(cfg, cfg.target_url)
                ts = int(time.time())
                fname = f"bracket_{ts}.png"
                f = discord.File(io.BytesIO(png), filename=fname)
                embed = discord.Embed(
                    title="Live view",
                    description=(
                        f"This post will refresh every {_format_refresh_caption(cfg.refresh_seconds)}.\n"
                        "Use `/end_game` to stop."
                    ),
                )
                embed.set_image(url=f"attachment://{fname}")
                await cfg.live_message.edit(embed=embed, attachments=[f])
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.exception("Refresh failed: %s", e)
    except asyncio.CancelledError:
        log.info("Refresh loop cancelled for guild %s", guild_id)
    finally:
        await close_session_browser(cfg)


@bot.event
async def on_ready() -> None:
    for guild in bot.guilds:
        await bot.sync_slash_commands(guild)
    log.info("Logged in as %s (%s)", bot.user, bot.user.id if bot.user else "?")


@bot.event
async def on_guild_join(guild: discord.Guild) -> None:
    await bot.sync_slash_commands(guild)


@bot.event
async def on_guild_remove(guild: discord.Guild) -> None:
    bot._synced_command_guilds.discard(guild.id)


@bot.tree.command(name="set_url", description="Set the page or iframe URL to screenshot")
@app_commands.guild_only()
@app_commands.describe(url_or_iframe="Full https URL or paste the entire <iframe ...> tag")
@app_commands.checks.has_permissions(manage_guild=True)
async def set_url(interaction: discord.Interaction, url_or_iframe: str) -> None:
    assert interaction.guild is not None
    try:
        url = parse_embed_url(url_or_iframe)
    except ValueError as e:
        await interaction.response.send_message(str(e), ephemeral=True)
        return
    cfg = bot.cfg(interaction.guild.id)
    cfg.target_url = url
    bot.persist_settings()
    await interaction.response.send_message(f"URL saved: {url}", ephemeral=True)


@bot.tree.command(name="set_channel", description="Channel where the live embed is posted")
@app_commands.guild_only()
@app_commands.describe(channel="Text channel for live updates")
@app_commands.checks.has_permissions(manage_guild=True)
async def set_channel(interaction: discord.Interaction, channel: discord.TextChannel) -> None:
    assert interaction.guild is not None
    cfg = bot.cfg(interaction.guild.id)
    cfg.channel_id = channel.id
    bot.persist_settings()
    await interaction.response.send_message(
        f"Live posts will go to {channel.mention}.", ephemeral=True
    )


@bot.tree.command(
    name="set_refresh",
    description="Seconds between screenshot refreshes for the live post (10 to 60)",
)
@app_commands.guild_only()
@app_commands.describe(seconds="Interval in seconds (10 to 60; default is 60 if never set)")
@app_commands.checks.has_permissions(manage_guild=True)
async def set_refresh(interaction: discord.Interaction, seconds: app_commands.Range[float, 10, 60]) -> None:
    assert interaction.guild is not None
    cfg = bot.cfg(interaction.guild.id)
    cfg.refresh_seconds = _clamp_refresh_seconds(float(seconds))
    bot.persist_settings()
    await interaction.response.send_message(
        f"The live post will refresh once every **{int(round(cfg.refresh_seconds))}** seconds.", ephemeral=True
    )


@bot.tree.command(
    name="start_game",
    description="Send the live post (one message) and refresh its screenshot on the timer until /end_game",
)
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def start_game(interaction: discord.Interaction) -> None:
    assert interaction.guild is not None
    cfg = bot.cfg(interaction.guild.id)
    if not cfg.target_url:
        await interaction.response.send_message(
            "Set a URL first with `/set_url`.", ephemeral=True
        )
        return
    if not cfg.channel_id:
        await interaction.response.send_message(
            "Set a channel with `/set_channel`.", ephemeral=True
        )
        return
    channel = bot.get_channel(cfg.channel_id)
    if not isinstance(channel, discord.TextChannel):
        await interaction.response.send_message(
            "Configured channel not found or not a text channel. Run `/set_channel` again.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)

    _cancel_refresh(cfg)
    await close_session_browser(cfg)

    try:
        png = await capture_screenshot(cfg, cfg.target_url)
    except Exception as e:
        await interaction.followup.send(f"Screenshot failed: `{e}`", ephemeral=True)
        await close_session_browser(cfg)
        return

    ts = int(time.time())
    fname = f"bracket_{ts}.png"
    f = discord.File(io.BytesIO(png), filename=fname)
    embed = discord.Embed(
        title="Live view",
        description=(
            f"This post will refresh every {_format_refresh_caption(cfg.refresh_seconds)}.\n"
            "Use `/end_game` to stop."
        ),
    )
    embed.set_image(url=f"attachment://{fname}")

    try:
        msg = await channel.send(embed=embed, file=f)
    except discord.Forbidden:
        await interaction.followup.send(
            "Missing permission to send files/embeds in that channel.", ephemeral=True
        )
        await close_session_browser(cfg)
        return

    cfg.live_message = msg
    cfg.refresh_task = asyncio.create_task(refresh_loop(interaction.guild.id))
    await interaction.followup.send(
        "Live post published. That same message will be updated with new screenshots until `/end_game`.",
        ephemeral=True,
    )


@bot.tree.command(name="end_game", description="Stop refreshing and close the browser session")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def end_game(interaction: discord.Interaction) -> None:
    assert interaction.guild is not None
    cfg = bot.cfg(interaction.guild.id)
    _cancel_refresh(cfg)
    cfg.live_message = None
    await close_session_browser(cfg)
    await interaction.response.send_message("Stopped live refresh.", ephemeral=True)


def main() -> None:
    token = os.getenv("DISCORD_BOT_TOKEN")
    if not token:
        raise SystemExit("Set DISCORD_BOT_TOKEN in .env or environment.")
    log.info("Python interpreter: %s", sys.executable)
    try:
        log.info("playwright pip version: %s", importlib_metadata.version("playwright"))
    except Exception:
        pass
    bot.run(token)


if __name__ == "__main__":
    main()
