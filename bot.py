# bot.py
import asyncio
import logging
import yaml
import time
from datetime import datetime, timezone
import requests
from betfairlightweight import APIClient
from betfairlightweight.filters import market_filter
from dateutil import parser

# ------------ logging ------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler("over15_bot.log"), logging.StreamHandler()]
)
log = logging.getLogger("over15bot")

# ------------ load config ------------
with open("config.yml", "r") as f:
    cfg = yaml.safe_load(f)

AF_KEY = cfg["api_football"]["api_key"]
BF_USER = cfg["betfair"]["username"]
BF_PASS = cfg["betfair"]["password"]
BF_APP_KEY = cfg["betfair"]["app_key"]
EMAIL_CFG = cfg["email"]
SET = cfg["settings"]

# ------------ notifier ------------
import smtplib
from email.mime.text import MIMEText

def send_email(subject, body):
    try:
        msg = MIMEText(body)
        msg["Subject"] = subject
        msg["From"] = EMAIL_CFG["from_addr"]
        msg["To"] = ", ".join(EMAIL_CFG["to_addrs"])
        s = smtplib.SMTP(EMAIL_CFG["smtp_host"], EMAIL_CFG["smtp_port"])
        s.starttls()
        s.login(EMAIL_CFG["username"], EMAIL_CFG["password"])
        s.sendmail(EMAIL_CFG["from_addr"], EMAIL_CFG["to_addrs"], msg.as_string())
        s.quit()
        log.info("Email sent: %s", subject)
    except Exception as e:
        log.exception("Failed to send email: %s", e)

# ------------ API-Football client (simple) ------------
AF_HEADERS = {"x-apisports-key": AF_KEY}

def get_live_fixtures():
    """
    Query API-Football /fixtures?live=all and filter by country.
    Note: API-Football may return league country under 'country' or via 'league' object.
    """
    url = "https://v3.football.api-sports.io/fixtures?live=all"
    r = requests.get(url, headers=AF_HEADERS, timeout=10)
    r.raise_for_status()
    data = r.json()
    fixtures = []
    for item in data.get("response", []):
        # get country/league name heuristically
        country = item.get("league", {}).get("country")
        if country and country in SET["countries"]:
            fixtures.append(item)
    return fixtures

# ------------ Betfair client wrapper ------------
bf_client = None

def bf_login():
    global bf_client
    log.info("Logging into Betfair")
    # If using interactive cert login, set certs path in config; here we attempt username+password auth with app key
    bf_client = APIClient(username=BF_USER, password=BF_PASS, app_key=BF_APP_KEY, certs=None)
    bf_client.login()
    log.info("Betfair login OK")

def find_over15_market(market_catalogue_client, event):
    """
    Search Betfair markets for Over 1.5 Goals on event name or event id.
    Use list_market_catalogue to find available markets.
    """
    name = event.get("fixture", {}).get("id")  # API-Football fixture id (not Betfair)
    event_name = event.get("fixture", {}).get("status")  # fallback
    # Simpler: search by text query = home v away
    home = event["teams"]["home"]["name"]
    away = event["teams"]["away"]["name"]
    tq = f"{home} v {away}"
    filt = market_filter(text_query=tq, event_type_ids=["1"])
    markets = bf_client.betting.list_market_catalogue(filter=filt, max_results=20, market_projection=["MARKET_START_TIME","RUNNER_DESCRIPTION"])
    for m in markets:
        if "Over/Under 1.5" in (m.market_name or "") or "Over/Under" in (m.market_name or "") and "1.5" in (m.market_name or ""):
            return m
        # also allow fuzzy match
        # (production: improve matching using event start time + competition)
    return None

def get_market_book(market_id):
    mb = bf_client.betting.list_market_book(market_ids=[market_id])
    return mb[0] if mb else None

def place_back_order(market_id, selection_id, size, price):
    """
    Place a simple LIMIT order (back).
    """
    instruction = {
        "orderType": "LIMIT",
        "selectionId": selection_id,
        "side": "BACK",
        "limitOrder": {"size": float(size), "price": float(price), "persistenceType": "LAPSE"}
    }
    resp = bf_client.betting.place_orders(market_id=market_id, instructions=[instruction])
    return resp

def place_lay_order(market_id, selection_id, size, price):
    instruction = {
        "orderType": "LIMIT",
        "selectionId": selection_id,
        "side": "LAY",
        "limitOrder": {"size": float(size), "price": float(price), "persistenceType": "LAPSE"}
    }
    resp = bf_client.betting.place_orders(market_id=market_id, instructions=[instruction])
    return resp

# ------------ Core logic ------------
async def handle_match(event):
    """
    For each live fixture from API-Football:
    - check 0-0 and elapsed minute
    - find over 1.5 market
    - place back bet and monitor for goal/time cutoff
    """
    fixture_id = event["fixture"]["id"]
    home = event["teams"]["home"]["name"]
    away = event["teams"]["away"]["name"]
    minute = event.get("fixture", {}).get("status", {}).get("elapsed")
    if minute is None:
        return

    score = event["goals"]  # dict with 'home' 'away'
    home_goals = score.get("home", 0) or 0
    away_goals = score.get("away", 0) or 0

    if home_goals != 0 or away_goals != 0:
        return

    if not (SET["min_minute"] <= minute <= SET["max_minute"]):
        return

    # found candidate
    log.info("Candidate match %s vs %s at %s' (0-0). Searching Betfair market...", home, away, minute)
    send_email("Market found", f"{home} v {away} at {minute}' is 0-0 and in target time window.")

    # find market (attempt few retries)
    bf_market = None
    for attempt in range(SET["market_check_retry"]):
        try:
            bf_market = find_over15_market(bf_client, event)
            if bf_market:
                break
        except Exception as e:
            log.exception("Error finding market (attempt %s): %s", attempt+1, e)
            await asyncio.sleep(SET["market_check_delay"])
    if not bf_market:
        log.warning("No market found on Betfair for %s v %s", home, away)
        return

    market_id = bf_market.market_id
    log.info("Found market %s (%s)", bf_market.market_name, market_id)

    # get market book to find selection id and best prices
    book = get_market_book(market_id)
    if not book:
        log.warning("No market book returned for %s", market_id)
        return

    # find the OVER 1.5 runner (this depends on market structure)
    runner = None
    for r in book.runners:
        # Best guess: runner name might include "Over 1.5"
        info = next((rc for rc in bf_market.runners if rc.selection_id == r.selection_id), None)
        if info and info.runner_name and "Over" in getattr(info, "runner_name", "") and "1.5" in getattr(info, "runner_name", ""):
            runner = r
            sel_id = r.selection_id
            break
    if runner is None:
        # fallback: choose first runner with available back price
        for r in book.runners:
            if r.ex.available_to_back:
                runner = r
                sel_id = r.selection_id
                break
    if not runner:
        log.warning("No suitable runner found for market %s", market_id)
        return

    best_back = runner.ex.available_to_back[0].price if runner.ex.available_to_back else None
    if best_back is None:
        log.warning("No back price available for selection %s", sel_id)
        return
    if best_back > SET["max_price"]:
        log.info("Best back price %s > max_price %s — skipping", best_back, SET["max_price"])
        return

    # notify before placing bet
    send_email("Placing Over 1.5 BACK", f"Placing BACK on {home} v {away} - market {market_id} - price {best_back}")

    # place bet
    logging.info("Placing BACK size=%s at price=%s", SET["stake"], best_back)
    place_resp = place_back_order(market_id, sel_id, SET["stake"], best_back)
    log.info("Place response: %s", place_resp)

    # check match / cash out loop
    matched = False
    matched_size = 0.0
    bet_id = None
    # parse place_resp for bet details
    try:
        if place_resp.status == "SUCCESS":
            # find matched bet
            for instruction_report in place_resp.instruction_reports:
                cr = instruction_report
                if cr.status == "SUCCESS" and hasattr(cr, "bet_id"):
                    bet_id = getattr(cr, "bet_id", None)
                    matched = True
                    # for simplicity assume full match
                    matched_size = SET["stake"]
    except Exception:
        log.exception("Failed to parse place response")

    if not matched:
        log.info("Order not matched immediately; we will monitor the market for match or cancel later.")
    # monitor until goal/time stop
    async def wait_and_cashout():
        nonlocal matched, matched_size, bet_id
        while True:
            try:
                # requery API-Football for fixture state
                r = requests.get(f"https://v3.football.api-sports.io/fixtures?id={fixture_id}", headers=AF_HEADERS, timeout=10)
                r.raise_for_status()
                resp = r.json()
                if not resp.get("response"):
                    await asyncio.sleep(SET["poll_seconds"])
                    continue
                ev = resp["response"][0]
                minute = ev["fixture"]["status"]["elapsed"] or 0
                goals = ev["goals"]
                home_g = goals.get("home",0) or 0
                away_g = goals.get("away",0) or 0

                if home_g != 0 or away_g != 0:
                    log.info("Goal detected (%s-%s). Initiating cash-out...", home_g, away_g)
                    send_email("Cash out triggered — goal", f"{home} v {away} now {home_g}-{away_g} at {minute}' — cashing out.")
                    # place LAY to offset
                    market_book = get_market_book(market_id)
                    # choose best available lay price
                    # find runner book by selection id
                    runner_book = next((r for r in market_book.runners if r.selection_id == sel_id), None)
                    if runner_book and runner_book.ex.available_to_lay:
                        lay_price = runner_book.ex.available_to_lay[0].price
                        # place lay for matched_size
                        resp_lay = place_lay_order(market_id, sel_id, matched_size, lay_price)
                        log.info("Placed lay to cashout: %s", resp_lay)
                    else:
                        log.warning("No lay price available. Skipping lay attempt.")
                    break

                if minute >= 71:
                    log.info("Time exceeded threshold (%s'). Initiating cash-out...", minute)
                    send_email("Cash out triggered — time", f"{home} v {away} reached {minute}' — cashing out.")
                    market_book = get_market_book(market_id)
                    runner_book = next((r for r in market_book.runners if r.selection_id == sel_id), None)
                    if runner_book and runner_book.ex.available_to_lay:
                        lay_price = runner_book.ex.available_to_lay[0].price
                        resp_lay = place_lay_order(market_id, sel_id, matched_size, lay_price)
                        log.info("Placed lay to cashout: %s", resp_lay)
                    else:
                        log.warning("No lay price available at time cashout.")
                    break

                # otherwise wait a bit and recheck
                await asyncio.sleep(SET["poll_seconds"])
            except Exception as e:
                log.exception("Error while monitoring match: %s", e)
                await asyncio.sleep(SET["poll_seconds"])
        # end loop

    await wait_and_cashout()
    log.info("Finished handling %s v %s", home, away)

# ------------ main loop ------------
async def main_loop():
    bf_login()
    while True:
        try:
            fixtures = get_live_fixtures()
            if not fixtures:
                await asyncio.sleep(SET["poll_seconds"])
                continue
            tasks = []
            for f in fixtures:
                # run concurrent handlers but limit concurrency (simple approach)
                tasks.append(handle_match(f))
            if tasks:
                await asyncio.gather(*tasks)
            await asyncio.sleep(SET["poll_seconds"])
        except Exception as e:
            log.exception("Main loop error: %s", e)
            await asyncio.sleep(5)

if __name__ == "__main__":
    asyncio.run(main_loop())
