"""Steam store module – claims free-to-keep games from the Steam Store."""

from __future__ import annotations

import html as html_lib
import json
import logging
import re
from urllib.parse import quote_plus

from tenacity import retry, stop_after_attempt, wait_exponential

from src.core.claimer import BaseClaimer, account_key, filenamify, track_missing_base
from src.core.config import cfg
from src.core.database import async_session, get_or_create
from src.core.run_state import needs_you
from src.core.url_security import url_has_allowed_host

logger = logging.getLogger("fgc.steam")

# Steam's own search for items that cost money and are free right now, read after GamerPower (SteamDB asked bots to stay away, #84).
STORE_FREE_SEARCH = "https://store.steampowered.com/search/?maxprice=free&specials=1&ignore_preferences=1"
# Steam's "Games" filter, so DLC and soundtracks stay out with STEAM_CLAIM_DLC=false.
GAMES_ONLY = "&category1=998"
# A store page as (kind, number): app 10 and package 10 are different things, the age gate is the same page.
STEAM_ITEM = re.compile(r"https://store\.steampowered\.com/(?:agecheck/)?(app|sub|bundle)/(\d+)")
# The search page's rows and how many it rendered; signed in, Steam shows no "N results" line to read.
SEARCH_PAGE_JS = """JSON.stringify({
    rows: document.querySelector('#search_resultsRows')?.innerHTML || '',
    shown: document.querySelectorAll('#search_resultsRows .search_result_row').length,
})"""
# The page renders this many rows before it waits for a scroll.
SEARCH_PAGE_SIZE = 50

# Steam Store URLs used for login and navigation
URL_STORE = "https://store.steampowered.com/?l=english"
URL_LOGIN = "https://store.steampowered.com/login/"

# A game's demo has its own purchase block and is always free, so it must never pass as the giveaway (#62).
DEMO_JS = r"""
    const isDemoBlock = el => !!el && (el.matches('.demo_above_purchase') || !!el.querySelector('.demo_above_purchase, #demoGameBtn'));
    const isDemoBtn = el => !!el && (!!el.closest('.demo_above_purchase, #demoGameBtn') || /\bdemo\b|playtest/i.test(el.textContent || ''));
"""


def free_search_games(page_html: str) -> list[dict]:
    """The search rows the store itself marks as 100% off at a price of zero: paid items free for now, never free-to-play."""
    games = []
    for chunk in str(page_html or "").split('<a href="')[1:]:
        chunk = chunk.split("</a>", 1)[0]
        if "search_result_row" not in chunk:
            continue
        url = html_lib.unescape(chunk.split('"', 1)[0])
        found = STEAM_ITEM.match(url)
        # The filter in the address is not trusted on its own: a dropped "specials" would list every free game.
        if not found or 'data-discount="100"' not in chunk or 'data-price-final="0"' not in chunk:
            continue
        title = re.search(r'<span class="title">(.*?)</span>', chunk, re.S)
        games.append({
            "title": html_lib.unescape(title.group(1)).strip() if title else f"Steam {found.group(1)} {found.group(2)}",
            "url": url,
            "app_id": found.group(2),
            "source": "steam",
        })
    return games


def claim_order(gamerpower: list[dict], store: list[dict]) -> list[dict]:
    """GamerPower's Steam finds first, then what Steam's own search adds, each store page once."""
    todo = [{**g, "url": g["final_url"], "source": "gamerpower"} for g in gamerpower]
    seen = {found.groups() for found in (STEAM_ITEM.match(g["url"] or "") for g in todo) if found}
    return todo + [g for g in store if STEAM_ITEM.match(g["url"]).groups() not in seen]


def base_game_button_js(dry: bool) -> str:
    """Find the free base game's add button and click it, or only report it in a dry run."""
    return r"""
JSON.stringify(((dry) => {""" + DEMO_JS + r"""
    const take = (btn, method) => { if (!dry) btn.click(); return { success: true, method }; };
    const allBtns = [...document.querySelectorAll('.btn_medium')].filter(b => !isDemoBtn(b));
    const addLibBtn = allBtns.find(b => b.textContent.includes('Add to Library') || b.textContent.includes('Dodaj do biblioteki'));
    if (addLibBtn) return take(addLibBtn, 'add_to_library');
    const addBtn = document.querySelector('[data-action="add_to_account"]');
    if (addBtn && !isDemoBtn(addBtn)) return take(addBtn, 'add_to_account');
    const greenBtns = [...document.querySelectorAll('.btn_green_steamui.btn_medium')].filter(b => !isDemoBtn(b));
    const playBtn = greenBtns.find(b => b.textContent.includes('Play Game') || b.textContent.includes('Zagraj'));
    if (playBtn) return take(playBtn, 'play_game');
    return { success: false };
})(""" + ("true" if dry else "false") + "))"

# "Remember me" is a div with role="checkbox", ticked by default, so it is clicked only when off (#65).
REMEMBER_ME_JS = r"""
(() => {
    const form = document.querySelector('div[data-featuretarget="login"]') || document;
    const box = form.querySelector('[role="checkbox"]');
    if (!box) return "not_found";
    if (box.getAttribute('aria-checked') === 'true') return "already";
    box.click();
    return "clicked";
})()
"""
# React applies the click a moment later, so the state is read again afterwards.
REMEMBER_ME_STATE_JS = (
    "(document.querySelector('div[data-featuretarget=\"login\"] [role=\"checkbox\"]')"
    "?.getAttribute('aria-checked')) || 'missing'"
)

URL_REGISTER_KEY = "https://store.steampowered.com/account/registerkey?l=english"

# Steam's answers on its key page; "not valid" was read live on 4.10, the rest is Steam's standard wording.
ACTIVATION_RESULTS = (
    ("too many recent activation attempts", "rate-limited"),
    ("already owns", "owned"),
    ("already been activated", "used"),
    ("not valid", "invalid"),
    ("requires ownership of another product", "needs-base"),
    ("region", "region"),
)

# Each outcome as (database status, summary status); a key Steam did not take stays in the giver's library.
KEY_OUTCOMES = {
    "activated": ("claimed and activated", "activated on Steam ✅"),
    "owned": ("existed", "existed"),
    "used": ("failed:key-invalid", "failed:key-invalid"),
    "invalid": ("failed:key-invalid", "failed:key-invalid"),
    "needs-base": ("failed:missing_base", "failed:missing_base"),
    "region": ("failed:key-region", "failed:key-region"),
}

# The store a waiting key came from, as the summary and the log name it.
# The queue works keys handed out by every store, so the name is the
# row's own store, never a guess. Fanatical stands here like any other:
# it was the queue's first source, which is how its name once ended up
# printed on every key the queue activated, Humble's included.
KEY_SOURCE_NAMES = {
    "humble": "Humble",
    "gog": "GOG",
    "prime": "Prime Gaming",
    "epic": "Epic",
    "microsoft": "Microsoft",
    "ubisoft": "Ubisoft",
    "fanatical": "Fanatical",
    "itchio": "Itch.io",
    "indiegala": "IndieGala",
    "alienware": "Alienware",
    "legacygames": "Legacy Games",
}


def key_source_name(store: str | None) -> str:
    """The display name of the store a waiting Steam key came from."""
    if store in KEY_SOURCE_NAMES:
        return KEY_SOURCE_NAMES[store]
    return (store or "unknown").replace("_", " ").title()

ACTIVATION_STATE_JS = """JSON.stringify((() => {
    const receipt = document.querySelector('#receipt_form');
    return {
        error: (document.querySelector('#error_display')?.innerText || '').trim(),
        receipt: !!receipt && getComputedStyle(receipt).display !== 'none' && (receipt.innerText || '').trim().length > 0,
    };
})())"""


def activation_outcome(error_text: str, receipt_shown: bool) -> str:
    """What Steam did with a key: activated, owned, used, invalid, needs-base, region, rate-limited or unknown."""
    if receipt_shown:
        return "activated"
    text = (error_text or "").lower()
    return next((outcome for marker, outcome in ACTIVATION_RESULTS if marker in text), "unknown")


def is_waiting_steam_key(status: str | None, code: str | None, extra: str | None) -> bool:
    """A key another store left for Steam: still "claimed", with a code, tagged for Steam."""
    if status != "claimed" or not code:
        return False
    try:
        return json.loads(extra or "{}").get("external_store") == "steam"
    except (json.JSONDecodeError, AttributeError):
        return False


def row_app_id(extra: str | None) -> int:
    """The Steam app id a waiting key's row remembers, when its source named one.

    Humble's lineup names each game's app outright; a row saved from it
    carries the id, and the library check then decides by the id instead
    of searching by title. 0 when the row names none.
    """
    try:
        return int(json.loads(extra or "{}").get("steam_app_id") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0


# The standings that end a key's story: it was activated on the account,
# or it was posted to the duplicates channel as a spare.
TERMINAL_KEY_STATUSES = ("claimed and activated", "notified")


def same_key_already_settled(row_id: int, code: str | None, rows) -> bool:
    """Whether another row already settled this very key.

    rows is every row's (id, title, status, code). A key is its string,
    not its title: a game can stand in the database under more than one
    row - a source whose game ids changed (Humble's, with the rebuilt
    site) leaves the old row beside the new one - and the identical
    string standing in another row that ended claimed and activated or
    notified is the same key, already activated or already posted as a
    duplicate. Working it again would post that key a second time. A
    different string, even under the same title, is a different key: it
    is worked like any other, and if its game is owned it is posted as
    a duplicate in its own right.
    """
    if not code:
        return False
    return any(other_id != row_id and other_code == code
               and other_status in TERMINAL_KEY_STATUSES
               for other_id, _other_title, other_status, other_code in rows)


# ---------------------------------------------------------------------------
# Your Steam library, read by the key queue: a waiting key for a game you
# already own is a spare, not an activation.
# ---------------------------------------------------------------------------

# Steam's own record of your account: the app ids you own, asked from inside
# the signed-in store page, the way the store's own scripts ask for it.
URL_USERDATA = "https://store.steampowered.com/dynamicstore/userdata/"
# Steam's search suggestions for one title: the candidate apps, with their ids.
URL_SUGGEST = "https://store.steampowered.com/search/suggest?term={term}&f=games&cc=US&l=en"

FETCH_TEXT_JS = """
    (async () => {
        try {
            const r = await fetch(%s, {credentials: 'include', headers: {'Accept': '*/*'}});
            return JSON.stringify({status: r.status, body: await r.text()});
        } catch (e) {
            return JSON.stringify({status: 0, body: '', error: String(e).slice(0, 120)});
        }
    })()
"""

SUGGEST_ROW = re.compile(r'data-ds-appid="(\d+)".*?class="match_name">([^<]*)<', re.S)

# Edition words a title can carry on one store and not the other, for the same game.
EDITION_SUFFIXES = (
    "complete edition", "definitive edition", "ultimate edition", "deluxe edition",
    "premium edition", "collector's edition", "special edition", "anniversary edition",
    "gold edition", "standard edition", "game of the year edition", "goty edition",
    "director's cut", "remastered",
)


def owned_app_ids(payload) -> set[int] | None:
    """The app ids your Steam library holds, from the userdata answer; None when unreadable."""
    if not isinstance(payload, dict):
        return None
    apps = payload.get("rgOwnedApps")
    if not isinstance(apps, list):
        return None
    found = set()
    for app in apps:
        try:
            found.add(int(app))
        except (TypeError, ValueError):
            continue
    return found


def suggest_candidates(page_html: str) -> list[tuple[int, str]]:
    """Steam's search suggestions, as (app id, name) pairs."""
    found = []
    for app_id, name in SUGGEST_ROW.findall(str(page_html or "")):
        clean = html_lib.unescape(re.sub(r"<[^>]+>", "", name)).strip()
        if clean:
            found.append((int(app_id), clean))
    return found


def _title_forms(title: str) -> set[str]:
    """A title's matching forms: itself, and itself with edition words stripped off the end."""
    spaced = re.sub(r"[^a-z0-9]+", " ", str(title or "").lower()).strip()
    forms = {BaseClaimer._normalize_title(spaced)}
    base = spaced
    changed = True
    while changed and base:
        changed = False
        for suffix in EDITION_SUFFIXES:
            if base.endswith(" " + suffix):
                base = base[: len(base) - len(suffix)].rstrip()
                changed = True
    forms.add(BaseClaimer._normalize_title(base))
    forms.discard("")
    return forms


def title_is_owned(title: str, candidates: list, owned_ids: set) -> bool:
    """True when a Steam candidate for this title is an app in your library.

    The candidate's name must be the title itself, edition words aside: a
    near miss must never leave a key unrevealed for a game you do not own,
    while a miss only means the key is revealed exactly as before.
    """
    forms = _title_forms(title)
    if not forms:
        return False
    return any(app_id in (owned_ids or set()) and _title_forms(name) & forms
               for app_id, name in candidates or [])


def owned_verdicts(titles: list, candidates_by_title: dict, owned_ids: set,
                   app_ids: dict | None = None) -> dict | None:
    """Per-title owned verdicts, or None when the check can speak for no title.

    A title with a known Steam app id (Humble's own data names it for the
    month's games) is decided by that id alone: the suggestions exist to
    find the app a title means, and an answer in hand beats the search.
    A title the suggestions say nothing about counts as not owned, with
    one exception: when NO title could be spoken for at all (no app ids,
    and silence from every search), the reading itself is broken (its
    page changed shape, most likely), and None sends the caller to its
    fail-closed path rather than let it hand out verdicts it cannot
    support.
    """
    verdicts = {}
    spoken = 0
    for title in titles or []:
        app_id = (app_ids or {}).get(title)
        if app_id:
            spoken += 1
            verdicts[title] = int(app_id) in (owned_ids or set())
            continue
        candidates = (candidates_by_title or {}).get(title) or []
        if not candidates:
            verdicts[title] = False
            continue
        spoken += 1
        verdicts[title] = title_is_owned(title, candidates, owned_ids)
    if titles and not spoken:
        return None
    return verdicts


class SteamClaimer(BaseClaimer):
    store_name = "steam"

    # Set when a sign-in nobody finished stops the run.
    _signed_out: bool = False

    async def run(self, extra_games: list | None = None) -> None:
        """Main entry point: find free Steam games and claim them.
        
        Flow:
        1. Start browser
        2. Read Steam's own search for paid games that are free right now (STEAM_SEARCH)
        3. Claim GamerPower's Steam games first, then what the search adds
        """
        logger.debug("Starting Steam claiming flow")
        if not cfg.steam_search and not extra_games:
            logger.info("Nothing from GamerPower for Steam, and Steam's own search is off (STEAM_SEARCH=false).")
            return

        try:
            # Step 1: Open a browser with GPU acceleration enabled.
            await self.start_browser(
                force_headful=True,
                extra_args=[
                    "--ignore-gpu-blocklist",
                    "--enable-unsafe-webgpu",
                ],
            )

            # Step 2: Steam's own search for paid games that are free right now
            store_games = await self._fetch_free_from_store() if cfg.steam_search else []
            if store_games:
                links = [f"  • [bold cyan]{g['title']}[/bold cyan] 🔗 {g.get('url', '')}" for g in store_games]
                logger.info("🎮 [bold magenta]Steam store: %d free game(s):[/bold magenta]\n%s",
                            len(store_games), "\n".join(links))
            elif cfg.steam_search:
                logger.info("No free games found in the Steam store.")

            # Step 3: GamerPower's Steam games first, the search adds what GamerPower missed.
            todo = claim_order(extra_games or [], store_games)
            logger.debug("Steam: %d from GamerPower, %d more from the store search", len(extra_games or []),
                         len(todo) - len(extra_games or []))
            for index, game in enumerate(todo):
                if game.get("source") == "gamerpower":
                    logger.info("🎮 [GamerPower] '%s' → Steam", game.get("title", "Unknown"))
                await self._claim_game(game)
                # A sign-in nobody finished ends the run instead of failing every game after it (TODO 2).
                if self._signed_out:
                    left = len(todo) - index
                    logger.error("Aborting Steam flow due to login failure, %d game(s) left for the next run.", left)
                    needs_you(self.store_name, left, "game")
                    if cfg.notify_errors:
                        await self.notify("steam: could not sign in, the rest is left for the next run.")
                    break

        except Exception as exc:
            logger.exception("Fatal error")
            if cfg.notify_errors:
                await self.notify(f"steam failed: {exc}")
        finally:
            # Notifications are sent from main.py.
            await self.close_browser()

    # ------------------------------------------------------------------
    # Keys other stores handed out (Fanatical, Humble, ...)
    # ------------------------------------------------------------------

    async def redeem_pending_keys(self) -> None:
        """Activate the Steam keys another store left in the database."""
        from sqlalchemy import select

        from src.core.database import ClaimedGame

        async with async_session() as session:
            rows = (await session.execute(
                select(ClaimedGame).where(ClaimedGame.status == "claimed", ClaimedGame.code.isnot(None))
            )).scalars().all()
            standings = (await session.execute(
                select(ClaimedGame.id, ClaimedGame.title, ClaimedGame.status, ClaimedGame.code)
            )).all()
        waiting = [(r.id, r.title, r.code, r.extra, r.store) for r in rows
                   if is_waiting_steam_key(r.status, r.code, r.extra)]
        # A key is its string. A waiting key whose identical string
        # another row already settled - activated, or posted as a
        # duplicate, under a different game id - is the same key again,
        # not a new one: it leaves the queue as existed, unactivated and
        # unposted, however it got saved again. The same goes for an
        # identical twin waiting ahead of it in this very queue: the
        # string is worked once, never posted twice. A different string
        # is a different key and flows on normally, even for a title a
        # sibling row already settled.
        already_handled, still_waiting, seen_codes = [], [], set()
        for w in waiting:
            if w[2] in seen_codes or same_key_already_settled(w[0], w[2], standings):
                already_handled.append(w)
            else:
                seen_codes.add(w[2])
                still_waiting.append(w)
        waiting = still_waiting
        for row_id, title, _key, _extra, _store in already_handled:
            await self._settle_already_handled(row_id, title)
        if not waiting:
            logger.debug("No Steam keys waiting to be activated.")
            return

        logger.info("Found %d Steam key(s) waiting to be activated. Starting browser...", len(waiting))
        try:
            await self.start_browser(force_headful=True, extra_args=["--ignore-gpu-blocklist", "--enable-unsafe-webgpu"])
            await self.page.get(URL_STORE)
            await self.sleep(3)
            if not await self._ensure_logged_in(URL_STORE):
                logger.error("Not signed in to Steam, the %d key(s) stay queued for the next run.", len(waiting))
                needs_you(self.store_name, len(waiting), "key")
                return
            # One library check for the whole queue, whichever store handed
            # the keys out: a key for a game already in your library is a
            # duplicate, and duplicates are never activated. With a
            # duplicates channel configured the key is posted there as a
            # spare; without one it is simply marked as already owned, the
            # end state Steam's own answer would have produced, without
            # spending an activation attempt on it. When the library
            # cannot be read, the keys activate as usual and Steam's
            # "already owned" answer sorts a duplicate out at the
            # activation page (see _activate_key).
            from src.core.notifier import duplicates_enabled

            verdicts = None
            if not cfg.dryrun:
                app_ids = {}
                for _row_id, title, _key, extra, _store in waiting:
                    app_id = row_app_id(extra)
                    if app_id:
                        app_ids[title] = app_id
                verdicts = await self._library_verdicts([t for _, t, _, _, _ in waiting], app_ids)
                if verdicts is None:
                    logger.warning("Your Steam library could not be checked, so the waiting "
                                   "key(s) are activated as usual.")
            for row_id, title, key, _extra, store in waiting:
                if verdicts and verdicts.get(title):
                    if duplicates_enabled():
                        await self._divert_extra_key(row_id, title, key)
                    else:
                        await self._mark_duplicate(row_id, title)
                    continue
                if not await self._activate_key(row_id, title, key, store):
                    break
        except Exception:
            logger.exception("Fatal error during Steam key activation")
        finally:
            await self.close_browser()

    async def _divert_extra_key(self, row_id: int, title: str, key: str) -> None:
        """Post one spare Steam key to the duplicates channel instead of activating it.

        The key's game is already in your library, whichever store handed
        the key out. The row is marked notified, so the queue never picks
        it up again.
        """
        from src.core.database import ClaimedGame
        from src.core.notifier import markdown_safe, notify_duplicates

        logger.info("'%s' is already in your Steam library; its key goes to the extra keys channel.",
                    title)
        async with async_session() as session:
            row = await session.get(ClaimedGame, row_id)
            if row:
                row.status = "notified"
                await session.commit()
        await notify_duplicates(
            f"🎁 **{markdown_safe(title)}** - spare Steam key (already in your library)\n`{key}`")
        self.notify_games.append({"title": title, "url": URL_REGISTER_KEY, "status": "notified"})

    async def _mark_duplicate(self, row_id: int, title: str) -> None:
        """Set one duplicate key aside without activating it: its game is already owned.

        The end state Steam's own already-owned answer produces, reached
        without spending an activation attempt. The key itself stays
        valid in whichever library handed it out.
        """
        from src.core.database import ClaimedGame

        logger.info("'%s' is already in your Steam library; its key is left unactivated.", title)
        async with async_session() as session:
            row = await session.get(ClaimedGame, row_id)
            if row:
                row.status = "existed"
                await session.commit()
        self.notify_games.append({"title": title, "url": URL_REGISTER_KEY, "status": "existed"})

    async def _settle_already_handled(self, row_id: int, title: str) -> None:
        """Set one waiting key aside because the same key was already settled.

        The identical key string already stands settled in another row -
        under a different game id, from before the source's ids changed,
        it was activated or posted as a duplicate - or an identical twin
        waits ahead of it in this same queue. The row leaves the queue
        as existed: never activated, and the same key is never posted
        to the duplicates channel a second time.
        """
        from src.core.database import ClaimedGame

        logger.info("'%s' carries a key that was already settled, so it is set aside "
                    "and will not be posted as a duplicate.", title)
        async with async_session() as session:
            row = await session.get(ClaimedGame, row_id)
            if row:
                row.status = "existed"
                await session.commit()
        self.notify_games.append({"title": title, "url": URL_REGISTER_KEY, "status": "existed"})

    async def _activate_key(self, row_id: int, title: str, key: str, store: str | None = None) -> bool:
        """Enter one key on Steam's activation page. False when the rest should wait for the next run."""
        from src.core.database import ClaimedGame

        source = key_source_name(store)
        label = f"{title} ({source} key)"
        if cfg.dryrun:
            logger.info("DRYRUN – would activate the Steam key for '%s'.", title)
            self.notify_games.append({"title": label, "url": URL_REGISTER_KEY, "status": "available (dry run)"})
            return True

        await self.page.get(URL_REGISTER_KEY)
        await self.sleep(4)
        field = await self.page.select("#product_key", timeout=10)
        if not field:
            logger.warning("Steam's key page showed no key field, '%s' stays queued for the next run.", title)
            return False
        await field.click()
        await self.sleep(0.4)
        await field.send_keys(key)
        await self.sleep(0.5)
        await self.page.evaluate("(() => { const b = document.querySelector('#accept_ssa'); if (b && !b.checked) b.click(); })()")
        await self.sleep(0.5)
        button = await self.page.select("#register_btn", timeout=5)
        if not button:
            logger.warning("Steam's key page showed no Continue button, '%s' stays queued.", title)
            return False
        await button.click()
        await self.sleep(6)

        try:
            state = json.loads(await self.page.evaluate(ACTIVATION_STATE_JS))
        except (json.JSONDecodeError, TypeError):
            state = {}
        outcome = activation_outcome(state.get("error", ""), bool(state.get("receipt")))
        logger.debug("Steam key %s… for '%s': %s (%s)", key[:5], title, outcome, str(state.get("error", ""))[:120])

        if outcome == "rate-limited":
            logger.warning("Steam asks to wait before more key activations, '%s' stays queued for the next run.", title)
            return False
        if outcome == "unknown":
            logger.warning("Could not read Steam's answer for '%s', the key stays queued for the next run.", title)
            await self.take_screenshot(f"steam_key_{filenamify(title)}")
            return False

        db_status, shown = KEY_OUTCOMES[outcome]
        post_spare = False
        if outcome == "activated":
            logger.info("✓ Activated the Steam key for '%s'.", title)
        elif outcome == "owned":
            # Steam's own answer is the backstop for the queue's library
            # check: the game is owned, the key was not consumed, and with
            # a duplicates channel configured it is a spare like any other.
            from src.core.notifier import duplicates_enabled

            if duplicates_enabled():
                logger.info("'%s' is already on your Steam account; its key goes to the "
                            "extra keys channel.", title)
                db_status, shown = "notified", "notified"
                post_spare = True
            else:
                logger.info("'%s' is already on your Steam account, the key stays unused in your %s library.", title, source)
        else:
            logger.warning("Steam did not take the key for '%s' (%s), it stays in your %s library.", title, outcome, source)
        async with async_session() as session:
            row = await session.get(ClaimedGame, row_id)
            if row:
                row.status = db_status
                await session.commit()
        if post_spare:
            from src.core.notifier import markdown_safe, notify_duplicates

            await notify_duplicates(
                f"🎁 **{markdown_safe(title)}** - spare Steam key (already in your library)\n`{key}`")
        self.notify_games.append({"title": label, "url": URL_REGISTER_KEY, "status": shown})
        return True

    async def _library_verdicts(self, titles: list, app_ids: dict | None = None) -> dict | None:
        """Which of these titles are already in your Steam library; None when it cannot be read.

        Asked on this claimer's own signed-in session. Steam's own userdata
        names the apps you own; a title with a known app id is decided by
        it, and its search suggestions name the app for the titles without
        one. A title no suggestion names and no app id covers counts as
        not owned, with a warning: the activation page itself is the
        backstop for that one (see _activate_key).
        """
        wanted = [t for t in dict.fromkeys(titles or []) if str(t).strip()]
        if not wanted:
            return {}

        async def _fetch_text(url: str) -> tuple[int, str]:
            try:
                raw = await self.page.evaluate(FETCH_TEXT_JS % json.dumps(url), await_promise=True)
                answer = json.loads(raw) if isinstance(raw, str) else {}
            except Exception as e:
                logger.debug("Steam library request failed: %s", e)
                return 0, ""
            return int(answer.get("status") or 0), str(answer.get("body") or "")

        try:
            status, body = await _fetch_text(URL_USERDATA)
            try:
                payload = json.loads(body or "")
            except (TypeError, ValueError):
                payload = None
            owned = owned_app_ids(payload)
            if owned is None:
                logger.warning("Steam's library data answered %s and could not be read.", status)
                return None

            candidates_by_title = {}
            for title in wanted:
                if (app_ids or {}).get(title):
                    continue  # The app id decides this one; no search needed.
                _, suggest_html = await _fetch_text(URL_SUGGEST.format(term=quote_plus(str(title))))
                candidates_by_title[title] = suggest_candidates(suggest_html)
            verdicts = owned_verdicts(wanted, candidates_by_title, owned, app_ids)
            if verdicts is None:
                logger.warning("Steam's suggestions named no app for any title, so your "
                               "library cannot be checked this run.")
                return None
            for title in wanted:
                if not (app_ids or {}).get(title) and not candidates_by_title.get(title):
                    logger.warning("Steam's suggestions named no app for '%s' and no app id is "
                                   "known for it, so it is treated as not in your library.", title)
            logger.debug("Steam library check: %d of %d title(s) already owned.",
                         sum(1 for v in verdicts.values() if v), len(verdicts))
            return verdicts
        except Exception:
            logger.exception("Steam library check failed")
            return None

    # ------------------------------------------------------------------
    # Finding free games
    # ------------------------------------------------------------------

    async def _fetch_free_from_store(self) -> list[dict]:
        """Read Steam's search for paid items that are free right now, the way a person browses the store."""
        try:
            await self.page.get(STORE_FREE_SEARCH + ("" if cfg.steam_claim_dlc else GAMES_ONLY))
            await self.sleep(3)
            page = json.loads(await self.page.evaluate(SEARCH_PAGE_JS))
        except Exception as exc:
            logger.warning("Could not read Steam's store search: %s", exc)
            return []
        games = free_search_games(page.get("rows", ""))
        shown = page.get("shown", 0)
        logger.debug("Steam search: %d row(s) shown, %d free to keep", shown, len(games))
        # shortcut: only the first page is read, scroll for the rest if Steam ever gives that many away at once.
        if shown >= SEARCH_PAGE_SIZE:
            logger.warning("Steam's search shows %d free items or more, only the first %d were read this run.", shown, shown)
        if shown and not games:
            logger.warning("Steam's search shows %d item(s) but none read as 100%% off, the page may have changed.", shown)
        return games

    # ------------------------------------------------------------------
    # Cookie banner
    # ------------------------------------------------------------------

    async def _dismiss_cookie_banner(self) -> None:
        """Dismiss Steam's cookie consent popup if present by clicking 'Reject All'.
        
        The banner loads lazily (typically 1-3s after page load), so we poll
        for up to 5 seconds before giving up.
        NOTE: Steam uses <div> elements for cookie buttons, NOT <button> tags!
        """
        for _ in range(10):  # 10 × 0.5s = 5s max wait
            try:
                dismissed = await self.page.evaluate('''
                    (() => {
                        const allEls = [...document.querySelectorAll('div, button, span')];
                        const reject = allEls.find(el => {
                            const t = (el.textContent || '').trim();
                            return t === 'Reject All' || t === 'Odrzuć wszystkie';
                        });
                        if (reject) { reject.click(); return true; }
                        return false;
                    })()
                ''')
                if dismissed:
                    logger.debug("Rejected Steam cookie consent (privacy)")
                    await self.sleep(1)
                    return
            except Exception:
                pass
            await self.sleep(0.5)

    # ------------------------------------------------------------------
    # Login
    # ------------------------------------------------------------------

    async def _ensure_logged_in(self, return_url: str) -> bool:
        """Check login status on current page, log in if needed, return to game url; False only when nobody finished it."""
        async def _is_logged_in() -> bool:
            result = await self.page.evaluate(
                """
                JSON.stringify((() => {
                    const el = document.querySelector('#account_pulldown');
                    if (el) {
                        const text = (el.textContent || '').trim();
                        if (text.length > 0) return { loggedIn: true, user: text };
                    }
                    const links = document.querySelectorAll('a.global_action_link');
                    for (const a of links) {
                        if (a.getAttribute('href')?.includes('/login/')) return { loggedIn: false, user: '' };
                    }
                    return { loggedIn: true, user: '' };
                })())
                """
            )
            try:
                data = json.loads(result) if isinstance(result, str) else {}
            except (json.JSONDecodeError, TypeError):
                data = {}
            if data.get("loggedIn"):
                self.user = data.get("user", "") or cfg.steam_username or "unknown"
                return True
            return False

        if await _is_logged_in():
            if not self.user or self.user == "unknown":
                self.log_signed_in()
            return True

        # Not logged in → navigate directly to login page
        logger.warning("Not signed in – redirecting to login page…")
        await self.page.get(URL_LOGIN)
        await self.sleep(2)
        await self._dismiss_cookie_banner()

        username, password = cfg.steam_username, cfg.steam_password
        if username and password:
            await self._do_login()
            
            # Verify auto-login worked
            await self.page.get(return_url)
            await self.sleep(3)
            if await _is_logged_in():
                self.log_signed_in()
                return True

            # Auto-login failed (CAPTCHA, wrong creds, etc.) → fall back to VNC
            logger.warning("Auto-login failed. Falling back to VNC manual login…")
            await self.page.get(URL_LOGIN)
            await self.sleep(2)
        else:
            logger.warning("STEAM_USERNAME / STEAM_PASSWORD not set.")

        # VNC fallback: let user log in manually
        logged_in = await self._wait_for_vnc_login(_is_logged_in)
        if not logged_in:
            logger.warning("VNC login timed out – skipping.")
            return False

        # Verify login and get username
        await self.page.get(return_url)
        await self.sleep(3)
        if await _is_logged_in():
            self.log_signed_in()
        else:
            # The VNC check saw you signed in, so an unclear page here is not a failed sign-in.
            self.user = cfg.steam_username or "unknown"
            logger.warning("Could not verify login, continuing as %s", self.user)
        return True

    async def _do_login(self) -> None:
        """Perform Steam login with stored credentials.

        Assumes browser is already on the /login/ page.
        """
        username = cfg.steam_username
        password = cfg.steam_password

        logger.debug("Using stored credentials")

        # --- Username ---
        user_input = await self.page.find('div[data-featuretarget="login"] input[type="text"]', timeout=10)
        if user_input:
            await user_input.click()
            await self.sleep(0.5)
            await user_input.clear_input()
            await self.sleep(0.3)
            await user_input.send_keys(username)
            await self.sleep(0.5)
        else:
            logger.warning("Could not find username input")
            return

        # --- Password ---
        pw_input = await self.page.find('input[type="password"]', timeout=5)
        if pw_input:
            await pw_input.click()
            await self.sleep(0.5)
            await pw_input.clear_input()
            await self.sleep(0.3)
            await pw_input.send_keys(password)
            await self.sleep(0.5)
        else:
            logger.warning("Could not find password input")
            return

        # --- Remember Me (keep session alive across restarts) ---
        try:
            remember = await self.page.evaluate(REMEMBER_ME_JS)
            await self.sleep(0.5)
            logger.debug("Remember me: %s, ticked now: %s", remember, await self.page.evaluate(REMEMBER_ME_STATE_JS))
        except Exception as e:
            logger.debug("Remember me could not be read: %s", e)

        # --- Submit ---
        submit = await self.page.find('div[data-featuretarget="login"] button[type="submit"]', timeout=5)
        if submit:
            await submit.click()
            logger.debug("Clicked Sign In, waiting for response...")
            await self.sleep(3)

        # --- Steam Guard / 2FA ---
        await self._handle_steam_guard()

    async def _handle_steam_guard(self) -> None:
        """Wait for Steam Guard code entry if required.
        
        Steam Guard shows a code input after successful credential submission.
        We notify via Discord and wait for the user to enter the code via VNC.
        """
        for attempt in range(60):  # Wait up to 60 seconds
            current_url = await self.page.evaluate("window.location.href")
            
            # Login is complete when we reach the store domain
            # (checking "/login" not in url was fragile, CAPTCHA/challenge redirects broke the loop)
            if url_has_allowed_host(current_url, "store.steampowered.com") and "/login" not in current_url:
                logger.debug("Login redirect detected, Steam Guard not needed or already passed")
                return
            
            # Check for Steam Guard code input
            has_guard = await self.page.evaluate('''
                (() => {
                    const inputs = document.querySelectorAll('input[type="text"]');
                    for (const inp of inputs) {
                        if (inp.maxLength <= 6 || inp.closest('[class*="guard"], [class*="twofactor"], [class*="auth"]')) {
                            return true;
                        }
                    }
                    // Also check for any "Enter the code" type text
                    const body = document.body?.innerText || '';
                    if (body.includes('Steam Guard') || body.includes('access code') || body.includes('two-factor')) {
                        return true;
                    }
                    return false;
                })()
            ''')
            
            if has_guard:
                logger.warning("⚠ Steam Guard detected, waiting for you to finish it.")

                async def _guard_done() -> bool:
                    url = await self.page.evaluate("window.location.href")
                    return (isinstance(url, str)
                            and url_has_allowed_host(url, "store.steampowered.com")
                            and "/login" not in url)

                # The shared wait sends the notification and honours VNC_LOGIN_TIMEOUT.
                if await self._wait_for_vnc_login(_guard_done, custom_msg=self._vnc_notice(
                        "Steam: Steam Guard code needed",
                        "Enter the Steam Guard code in the browser, or approve the login on your Steam mobile app.")):
                    logger.info("Steam Guard passed successfully!")
                else:
                    logger.warning("Steam Guard wait timed out")
                return
            
            await self.sleep(1)

    # ------------------------------------------------------------------
    # Claim a game
    # ------------------------------------------------------------------

    @retry(stop=stop_after_attempt(2), wait=wait_exponential(min=3, max=15), reraise=True)
    async def _claim_game(self, game: dict) -> None:
        """Claim a single free game on Steam."""
        url = game.get("url", "")
        title = game.get("title", "Unknown")
        app_id = game.get("app_id", "")
        source = game.get("source", "unknown")

        try:
            await self.page.get(url)
            await self.sleep(4)
            await self._dismiss_cookie_banner()
        except Exception as exc:
            logger.warning("Failed to navigate to %s: %s", url, exc)
            return

        current_url = await self.page.evaluate("window.location.href")

        # Where the link really landed decides the id, a package (/sub/) included.
        landed = STEAM_ITEM.match(current_url)
        if landed:
            app_id = landed.group(2)
        elif source == "gamerpower":
            logger.info("⏭️ GamerPower redirect didn't land on Steam store: %s, skipping", current_url)
            async with async_session() as session:
                await get_or_create(
                    session, store="steam", user=account_key(cfg.steam_username, self.user),
                    game_id=game.get("giveaway_url", url), title=title,
                    url=current_url, status="not_steam",
                )
                await session.commit()
            return

        # Check login status ON the game page
        if not await self._ensure_logged_in(current_url):
            self._signed_out = True
            return
        current_url = await self.page.evaluate("window.location.href")

        # Handle age gate
        if "agecheck/app" in current_url:
            await self._handle_age_gate()

        # Get actual game title from page
        page_title_raw = await self.page.evaluate(
            """JSON.stringify({ title: document.querySelector('#appHubAppName')?.textContent?.trim() || '' })"""
        )
        try:
            pt = json.loads(page_title_raw) if isinstance(page_title_raw, str) else {}
        except (json.JSONDecodeError, TypeError):
            pt = {}
        page_title = pt.get("title", "") or title

        logger.debug("Game: %s (app_id: %s)", page_title, app_id)

        notify_game = {"title": page_title, "url": current_url, "status": "failed"}
        self.notify_games.append(notify_game)

        # Owned first: the base-game check leaves this page and could misread a DLC you have (#78).
        owned_raw = await self.page.evaluate(
            """JSON.stringify({ owned: document.querySelector('.game_area_already_owned') !== null })"""
        )
        try:
            owned = json.loads(owned_raw) if isinstance(owned_raw, str) else {}
        except (json.JSONDecodeError, TypeError):
            owned = {}

        if owned.get("owned"):
            logger.info("'%s' already in library.", page_title)
            async with async_session() as session:
                obj, _ = await get_or_create(
                    session, store="steam", user=account_key(cfg.steam_username, self.user),
                    game_id=app_id, title=page_title, url=current_url, status="existed",
                )
                obj.status = "existed"
                await session.commit()
            notify_game["status"] = "existed"
            return

        # GamerPower sometimes files a DLC as a game, so the page has the last word.
        if not cfg.steam_claim_dlc and await self.page.evaluate("!!document.querySelector('.game_area_dlc_bubble')") is True:
            logger.info("Skipping DLC '%s' (STEAM_CLAIM_DLC=false).", page_title)
            notify_game["status"] = "skipped:dlc"
            return

        # Check if this is a pure Free-to-Play game with nothing to claim.
        # IMPORTANT: DLC for F2P games (e.g. World of Warships DLC) can be
        # temporarily free to keep, those WILL have an "Add to Account" button.
        # Only skip if there's NO claim button at all.
        is_unclaimed_f2p = await self.page.evaluate('''
            (() => {''' + DEMO_JS + '''
                // If there's any claim button or form, this IS claimable, don't skip
                const freeBtn = document.querySelector('#freeGameBtn');
                if (freeBtn && !isDemoBtn(freeBtn)) return false;
                const addBtn = document.querySelector('[data-action="add_to_account"]');
                if (addBtn && !isDemoBtn(addBtn)) return false;
                // Check for DLC/sublicense forms (language-agnostic)
                const forms = document.querySelectorAll('.game_area_purchase_game form');
                for (const form of forms) {
                    if (isDemoBlock(form.closest('.game_area_purchase_game'))) continue;
                    if (form.querySelector('input[name="subid"]')) return false;
                }
                // Check for ANY green purchase button
                const greenBtn = [...document.querySelectorAll('.game_area_purchase_game .btn_green_steamui')]
                    .find(b => !isDemoBtn(b));
                if (greenBtn) return false;
                // Check for any button with "Free" text that looks claimable
                const allBtns = document.querySelectorAll('.game_area_purchase_game .btn_medium, .game_area_purchase_game a.btn_green_steamui');
                for (const btn of allBtns) {
                    if (isDemoBtn(btn)) continue;
                    const t = (btn.textContent || '').toLowerCase();
                    if (t.includes('free') || t.includes('install') || t.includes('add')) return false;
                }

                // No claim button found, check if it's just a F2P title
                const purchaseArea = [...document.querySelectorAll('.game_area_purchase_game')]
                    .find(b => !isDemoBlock(b));
                if (purchaseArea) {
                    const text = purchaseArea.textContent || '';
                    if (text.includes('Play Game')) return true;
                    if (text.includes('Free To Play') || text.includes('Free to Play')) return true;
                }
                return false;
            })()
        ''')
        if is_unclaimed_f2p:
            logger.info("'%s' is Free-to-Play with no claim button. Skipping.", page_title)
            async with async_session() as session:
                obj, _ = await get_or_create(
                    session, store="steam", user=account_key(cfg.steam_username, self.user),
                    game_id=app_id, title=page_title, url=current_url, status="free_to_play",
                )
                obj.status = "free_to_play"
                await session.commit()
            notify_game["status"] = "skipped:f2p"
            return

        # ── SAFETY: Verify the item is genuinely FREE before attempting to claim ──
        # Some games have multiple purchase blocks (e.g. DLC with paid + free editions).
        # We MUST verify that the specific item we're about to claim costs 0.
        price_check_raw = await self.page.evaluate(r'''
            JSON.stringify((() => {''' + DEMO_JS + r'''
                // Check for any price indicator on the page
                const purchaseBlocks = document.querySelectorAll('.game_area_purchase_game_wrapper, .game_area_purchase_game');
                let hasFreeBlock = false;
                let hasPaidBlock = false;
                let paidPrice = '';

                for (const block of purchaseBlocks) {
                    if (isDemoBlock(block)) continue;
                    const text = block.textContent || '';
                    // Check if this block is free (-100%, 0.00, 0,00, Free, Complimentary)
                    const isFree = text.includes('-100%') || 
                                   /\b0[.,]00\b/.test(text) ||
                                   text.includes('Free to Keep') ||
                                   text.includes('Free To Play') ||
                                   text.includes('Play for free') ||
                                   text.includes('Complimentary') ||
                                   (text.includes('Free') && !text.includes('Free Weekend'));
                    
                    // Check if an "Add to Account" or form exists in this block
                    const hasClaimBtn = block.querySelector('[data-action="add_to_account"]') ||
                                       block.querySelector('form input[name="subid"]') ||
                                       block.querySelector('#freeGameBtn');
                    
                    if (isFree && hasClaimBtn) hasFreeBlock = true;
                    // Even without a claim button, a "Free" DLC purchase block counts
                    if (isFree && !hasClaimBtn) {
                        const greenBtn = block.querySelector('.btn_green_steamui, .btn_medium');
                        if (greenBtn) hasFreeBlock = true;
                    }
                    
                    // Check for paid blocks (discount but not -100%)
                    const discountEl = block.querySelector('.discount_pct, .discount_prices');
                    const priceEl = block.querySelector('.discount_final_price, .game_purchase_price');
                    if (priceEl && !isFree) {
                        hasPaidBlock = true;
                        paidPrice = priceEl.textContent.trim();
                    }
                }
                
                // Also check the global add_to_account button (outside purchase blocks)
                const globalAdd = document.querySelector('[data-action="add_to_account"]');
                if (globalAdd && !hasFreeBlock && !isDemoBtn(globalAdd)) {
                    // Standalone add_to_account button = free item (DLC page pattern)
                    hasFreeBlock = true;
                }
                
                // A giveaway is a 100% discount; a block that only says "Free" is free for good.
                const giveaway = [...purchaseBlocks].some(b => !isDemoBlock(b) && (b.textContent || '').includes('-100%'));
                return { hasFreeBlock, hasPaidBlock, paidPrice, giveaway };
            })())
        ''')
        try:
            price_info = json.loads(price_check_raw) if isinstance(price_check_raw, str) else {}
        except (json.JSONDecodeError, TypeError):
            price_info = {}

        if not price_info.get("hasFreeBlock") and price_info.get("hasPaidBlock"):
            paid_price = price_info.get("paidPrice", "unknown")
            logger.warning("⚠️ SKIPPING '%s': item is NOT free (price: %s). "
                           "Will not purchase paid content.", page_title, paid_price)
            notify_game["status"] = "skipped:paid"
            await self.take_screenshot(f"steam_paid_skip_{filenamify(page_title)}", failed=False)
            return

        if price_info and not price_info.get("giveaway"):
            logger.info("Skipping '%s': its page shows no 100%% discount, so it is not a giveaway.", page_title)
            notify_game["status"] = "skipped:not-a-giveaway"
            return

        # After the price checks, so a DLC that is free for good never pulls its base game into your library.
        has_base_game = await self._ensure_base_game(current_url)
        if not has_base_game:
            # Kept in the database so the summary tells you once, not every run (#78).
            async with async_session() as session:
                obj, _ = await get_or_create(
                    session, store="steam", user=account_key(cfg.steam_username, self.user),
                    game_id=app_id, title=page_title, url=current_url, status="failed:missing_base",
                )
                notify_game["status"] = track_missing_base(obj, remember=not cfg.dryrun)
                await session.commit()
            if notify_game["status"] == "failed:missing_base":
                logger.warning("Skipping DLC '%s' because required base game is missing.", page_title)
            else:
                logger.info("Skipping DLC '%s', its base game is still missing (already reported).", page_title)
            return

        # Re-check age gate after returning from base game page
        current_url = await self.page.evaluate("window.location.href")
        if "agecheck/app" in current_url:
            await self._handle_age_gate()
            await self.sleep(2)

        if cfg.dryrun:
            logger.info("DRYRUN – skipped '%s'.", page_title)
            notify_game["status"] = "available (dry run)"
            return

        # Try to claim – look for various claim buttons (language-agnostic)
        # IMPORTANT: When a game has BOTH a "Play Game" (temporary F2P) section
        # AND a "Get Game" (free-to-keep, -100%) section, #freeGameBtn is often
        # the "Play Game" button which does NOT claim the game.
        # We MUST check add_to_account and form-based claims BEFORE freeGameBtn.
        # SAFETY: Only claim from blocks verified to be free (-100% or 0.00 price).
        claimed_raw = await self.page.evaluate(
            r"""
            JSON.stringify((() => {""" + DEMO_JS + r"""
                // Helper: check if a purchase block is genuinely free
                function isFreeBlock(block) {
                    if (!block || isDemoBlock(block)) return false;
                    const text = block.textContent || '';
                    return text.includes('-100%') || 
                           /\b0[.,]00\b/.test(text) ||
                           text.includes('Free to Keep') ||
                           text.includes('Complimentary') ||
                           (text.includes('Free') && !text.includes('Free Weekend'));
                }

                // 1. Try data-action="add_to_account", but only in a free context
                const addBtn = document.querySelector('[data-action="add_to_account"]');
                if (addBtn && !isDemoBtn(addBtn)) {
                    // Walk up to find the purchase block and verify it's free
                    let parent = addBtn.closest('.game_area_purchase_game_wrapper') ||
                                 addBtn.closest('.game_area_purchase_game');
                    if (parent && isFreeBlock(parent)) {
                        addBtn.click();
                        return { method: 'add_to_account' };
                    }
                    // Standalone add_to_account (common on free DLC pages), safe to click
                    if (!parent) {
                        addBtn.click();
                        return { method: 'add_to_account_standalone' };
                    }
                }

                // 2. Try submitting the free-to-keep form specifically
                const purchaseBlocks = document.querySelectorAll('.game_area_purchase_game_wrapper, .game_area_purchase_game');
                for (const block of purchaseBlocks) {
                    if (!isFreeBlock(block)) continue;
                    
                    const form = block.querySelector('form');
                    if (form) {
                        const subInput = form.querySelector('input[name="subid"]');
                        if (subInput) {
                            form.submit();
                            return { method: 'form_submit', subid: subInput.value };
                        }
                    }
                }

                // 3. Try #freeGameBtn ONLY if it's in a free context
                const freeBtn = document.querySelector('#freeGameBtn');
                if (freeBtn && !isDemoBtn(freeBtn)) {
                    let parent = freeBtn.closest('.game_area_purchase_game_wrapper') ||
                                 freeBtn.closest('.game_area_purchase_game');
                    if (!parent || isFreeBlock(parent)) {
                        freeBtn.click();
                        return { method: 'freeGameBtn' };
                    }
                }

                return { method: null };

            })())
            """
        )
        try:
            claimed = json.loads(claimed_raw) if isinstance(claimed_raw, str) else {}
        except (json.JSONDecodeError, TypeError):
            claimed = {}

        method = claimed.get("method")
        if not method:
            logger.warning("No claim button found for '%s'.", page_title)
            notify_game["status"] = "failed"
            return

        logger.debug("Clicked claim button (%s) for '%s', verifying...", method, page_title)
        await self.sleep(5)

        # Check if Steam shows an error after the claim attempt
        claim_error = await self.page.evaluate('''
            (() => {
                const body = document.body?.innerText || '';
                if (body.includes('problem adding this product') ||
                    body.includes('Oops, sorry') ||
                    body.includes('error was encountered')) {
                    return true;
                }
                return false;
            })()
        ''')
        if claim_error:
            logger.warning("Claim failed for '%s': Steam returned an error page.", page_title)
            notify_game["status"] = "failed"
            await self.take_screenshot(f"steam_fail_{filenamify(page_title)}")
            return

        if not await self._in_library(current_url):
            logger.warning("'%s' is not in your library after the claim (%s).", page_title, method)
            notify_game["status"] = "failed:unconfirmed"
            await self.take_screenshot(f"steam_fail_{filenamify(page_title)}")
            return

        logger.info("✓ Claimed '%s'!", page_title)

        async with async_session() as session:
            obj, _ = await get_or_create(
                session, store="steam", user=account_key(cfg.steam_username, self.user),
                game_id=app_id, title=page_title, url=current_url, status="claimed",
            )
            obj.status = "claimed"
            await session.commit()
            
        notify_game["status"] = "claimed"
        await self.take_screenshot(f"steam_{filenamify(page_title)}", failed=False)

    # ------------------------------------------------------------------
    # Base game check (DLC)
    # ------------------------------------------------------------------

    async def _ensure_base_game(self, dlc_url: str) -> bool:
        """Check if DLC requires a base game, and try to add it if it's free.
        
        Returns:
            True if no base game required OR base game is now owned/added.
            False if base game is paid and not owned.
        """
        # Look for the .game_area_dlc_bubble which contains the base game requirement link
        base_cmd_raw = await self.page.evaluate('''
            JSON.stringify((() => {
                const bubble = document.querySelector('.game_area_dlc_bubble');
                if (!bubble) return { required: false };
                
                const link = bubble.querySelector('a');
                if (!link) return { required: true, url: null }; // Required but cant find link
                
                return { required: true, url: link.href };
            })())
        ''')
        try:
            base_info = json.loads(base_cmd_raw) if isinstance(base_cmd_raw, str) else {}
        except (json.JSONDecodeError, TypeError):
            base_info = {"required": False}
            
        if not base_info.get("required"):
            return True  # Not a DLC or no requirement banner
            
        base_url = base_info.get("url")
        if not base_url:
            logger.warning("DLC requires a base game, but couldn't find the store link.")
            return False
            
        logger.debug("DLC requires a base game. Checking base game: %s", base_url)
        
        # Navigate to base game
        await self.page.get(base_url)
        await self.sleep(4)
        
        # Check if already owned
        owned_raw = await self.page.evaluate(
            "JSON.stringify({ owned: document.querySelector('.game_area_already_owned') !== null })"
        )
        try:
            owned = json.loads(owned_raw) if isinstance(owned_raw, str) else {}
            if owned.get("owned"):
                logger.debug("Base game is already in library.")
                await self.page.get(dlc_url)  # Return to DLC
                await self.sleep(3)
                return True
        except (json.JSONDecodeError, TypeError):
            pass
            
        bg_title = await self.page.evaluate(
            "document.querySelector('#appHubAppName')?.textContent?.trim() || 'Required Base Game'"
        )
        add_raw = await self.page.evaluate(base_game_button_js(cfg.dryrun))
        try:
            add_res = json.loads(add_raw) if isinstance(add_raw, str) else {}
        except (json.JSONDecodeError, TypeError):
            add_res = {"success": False}

        if add_res.get("success") and cfg.dryrun:
            logger.info("DRYRUN – would add the free base game '%s' first.", bg_title)
            self.notify_games.append({"title": bg_title, "url": base_url, "status": "available (dry run)"})
            await self.page.get(dlc_url)
            await self.sleep(4)
            return True

        if add_res.get("success"):
            await self.sleep(5)
            if not await self._in_library(base_url):
                logger.warning("The free base game '%s' did not reach your library (%s).", bg_title, add_res.get("method"))
                self.notify_games.append({"title": bg_title, "url": base_url, "status": "failed:unconfirmed"})
                await self.take_screenshot(f"steam_fail_{filenamify(bg_title)}")
                return False

            logger.info("✓ Added the free base game '%s' to your library.", bg_title)
            self.notify_games.append({"title": bg_title, "url": base_url, "status": "claimed"})
            logger.debug("Returning to DLC page...")
            await self.page.get(dlc_url)
            await self.sleep(4)
            return True

        logger.debug("Base game is not free or could not be added.")
        return False

    async def _in_library(self, url: str, tries: int = 3) -> bool:
        """Reload the store page until Steam marks it as in your library, the only proof a claim went through."""
        for attempt in range(1, tries + 1):
            await self.page.get(url)
            await self.sleep(4)
            here = await self.page.evaluate("window.location.href")
            if isinstance(here, str) and "agecheck/app" in here:
                await self._handle_age_gate()
                await self.sleep(2)
            if await self.page.evaluate("document.querySelector('.game_area_already_owned') !== null") is True:
                return True
            logger.debug("Not in the library yet (read %d of %d) on %s", attempt, tries, await self._page_brief())
        return False

    async def _handle_age_gate(self) -> None:
        """Handle Steam's age verification gate."""
        await self.sleep(1)
        await self.page.evaluate(
            """
            (() => {
                const day = document.querySelector('#ageDay');
                if (day) day.value = '21';
                const month = document.querySelector('#ageMonth');
                if (month) month.value = 'January';
                const year = document.querySelector('#ageYear');
                if (year) year.value = '1990';
                const btn = document.querySelector('#view_product_page_btn');
                if (btn) btn.click();
            })()
            """
        )
        await self.sleep(3)


async def steam_owned_verdicts(titles: list[str],
                               app_ids: dict | None = None) -> dict[str, bool] | None:
    """Which of these titles are already in your Steam library; None when it cannot be read.

    One Steam session on Steam's own browser profile (STEAM_USERNAME /
    STEAM_PASSWORD, or the sign-in already saved there), opened and closed
    for the check alone, so a caller outside the Steam store can ask. The
    key queue asks the same question on its own session instead - see
    SteamClaimer._library_verdicts.
    """
    wanted = [t for t in dict.fromkeys(titles or []) if str(t).strip()]
    if not wanted:
        return {}
    claimer = SteamClaimer()
    try:
        await claimer.start_browser(
            force_headful=True,
            extra_args=["--ignore-gpu-blocklist", "--enable-unsafe-webgpu"],
        )
        await claimer.page.get(URL_STORE)
        await claimer.sleep(3)
        if not await claimer._ensure_logged_in(URL_STORE):
            logger.warning("Steam sign-in did not finish, so your library cannot be checked.")
            return None
        return await claimer._library_verdicts(wanted, app_ids)
    except Exception:
        logger.exception("Steam library check failed")
        return None
    finally:
        await claimer.close_browser()



async def claim_steam(extra_games: list | None = None) -> dict:
    """Convenience entry point."""
    claimer = SteamClaimer()
    await claimer.run(extra_games)
    return {"store": "Steam", "user": claimer.user, "games": claimer.notify_games}
