"""WATN relay server. Passes messages between pilots and controllers."""
import asyncio, hmac, json, logging, math, os, re, sys, time, urllib.request
from pathlib import Path
from urllib.parse import urlsplit, parse_qs, quote
from websockets.asyncio.server import serve, broadcast
from websockets.exceptions import ConnectionClosed
from scope_coordination import coordinate, remove_station

sys.stdout.reconfigure(line_buffering=True)  # show messages in the host's log at once
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

clients = {}  # websocket -> info

TRACK_POINTS = 4000


def track_distance_nm(a, b):
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 3440.065 * 2 * math.asin(math.sqrt(min(1, max(0, h))))


def record_track(pilot, pos, now=None):
    """Keep sampled flight history in memory for connected pilots."""
    now = time.monotonic() if now is None else now
    try:
        lat, lon = float(pos["lat"]), float(pos["lon"])
        if not (math.isfinite(lat) and math.isfinite(lon) and abs(lat) <= 90 and abs(lon) <= 180):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        pilot["_track_last"] = None
        return
    point = [lat, lon]
    segments = pilot.setdefault("_track", [])
    last = pilot.get("_track_last")
    if last:
        previous, when = last
        elapsed = now - when
        distance = track_distance_nm(previous, point)
        if elapsed <= 60 and distance <= max(20, elapsed * 0.5):
            if distance < 0.3 and (elapsed < 15 or distance < 0.05):
                return
            segments[-1].append(point)
        else:
            segments.append([point])  # Do not draw across a teleport or long outage.
    else:
        segments.append([point])
    pilot["_track_last"] = (point, now)
    while len(segments) > 20:
        segments.pop(0)
    excess = sum(map(len, segments)) - TRACK_POINTS
    while excess > 0 and segments:
        if len(segments[0]) <= excess:
            excess -= len(segments.pop(0))
        else:
            del segments[0][:excess]
            excess = 0

FLIGHTBOARD_TOKEN = os.environ.get("WATN_FLIGHTBOARD_TOKEN", "")
FLIGHTBOARD_FILE = Path(__file__).parent / "flightboard.json"
FLIGHTBOARD_TTL = 24 * 60 * 60
try:
    filed_flights = json.loads(FLIGHTBOARD_FILE.read_text(encoding="utf-8"))
    if not isinstance(filed_flights, dict):
        filed_flights = {}
except (OSError, ValueError):
    filed_flights = {}


def save_flightboard():
    try:
        temp = FLIGHTBOARD_FILE.with_suffix(".tmp")
        temp.write_text(json.dumps(filed_flights), encoding="utf-8")
        temp.replace(FLIGHTBOARD_FILE)
    except OSError as e:
        logging.warning("Could not save flight board: %s", e)


def record_flight(call, plan, aircraft=""):
    """Keep only public flight details for the airport board."""
    if not isinstance(plan, dict):
        return False
    call = str(call).strip().upper()
    dep, arr = (str(plan.get(k) or "").strip().upper() for k in ("departure", "arrival"))
    if not re.fullmatch(r"[A-Z0-9]{2,12}", call) or not all(re.fullmatch(r"[A-Z0-9]{4}", x) for x in (dep, arr)):
        return False
    filed_flights[call] = {"callsign": call, "departure": dep, "arrival": arr,
                           "aircraft": str(aircraft or plan.get("aircraft") or "")[:20].upper(),
                           "updated": time.time()}
    save_flightboard()
    return True


def flight_board():
    now = time.time()
    online = {c["callsign"]: c for c in clients.values() if c["role"] == "pilot"}
    result = []
    for call, flight in filed_flights.items():
        if not isinstance(flight, dict) or (call not in online and now - flight.get("updated", 0) > FLIGHTBOARD_TTL):
            continue
        pilot = online.get(call)
        pos = (pilot.get("pos") or {}) if pilot else {}
        status = "Filed" if not pilot else "Flying" if pos.get("ground") == False else "Connected"
        result.append({k: flight.get(k, "") for k in ("callsign", "departure", "arrival", "aircraft")} | {"status": status})
    return result


async def submit_flightboard(ws, message):
    token = str(message.get("token", ""))
    if not FLIGHTBOARD_TOKEN or not hmac.compare_digest(token.encode(), FLIGHTBOARD_TOKEN.encode()):
        await ws.send(note("Flight board submission denied."))
    elif message.get("action") == "cancel":
        filed_flights.pop(str(message.get("callsign", "")).strip().upper(), None)
        save_flightboard()
        await ws.send(note("Flight cancelled."))
    elif record_flight(message.get("callsign", ""), message.get("plan"), message.get("aircraft", "")):
        await ws.send(note("Flight filed."))
    else:
        await ws.send(note("Invalid callsign or airport codes."))

# Highest online position at each airport supplies its ATIS.
ATIS_PRIORITY = {"DEL": 1, "GND": 2, "TWR": 3, "APP": 4, "DEP": 4,
                 "CTR": 5, "CTL": 5, "FSS": 5}
FACILITY_POSITION = {"Delivery": "DEL", "Ground": "GND", "Tower": "TWR",
                     "Approach/Departure": "APP", "Center": "CTR"}


def atis_stations():
    """Select one online controller per airport, even before its ATIS is ready."""
    best = {}
    for c in clients.values():
        if c["role"] != "atc":
            continue
        parts = c["callsign"].upper().split("_")
        airport = parts[0]
        position = parts[-1] if parts[-1] in ATIS_PRIORITY else FACILITY_POSITION.get(c.get("facility"))
        priority = ATIS_PRIORITY.get(position, 0)
        # Callsign breaks ties consistently between positions of equal priority.
        rank = (-priority, c["callsign"])
        if airport not in best or rank < best[airport][0]:
            best[airport] = (rank, c)
    return {airport: entry[1] for airport, entry in best.items()}


def published_atis():
    """Local positions take priority over a Center's airport broadcasts."""
    local = atis_stations()
    result = {}
    for airport, c in local.items():
        if c.get("atis"):
            result[airport] = {"icao": airport, "text": c["atis"], "by": c["callsign"],
                               "freq": c.get("atis_freq"), "name": c.get("name"), "rating": c.get("rating")}
    centers = sorted((c for c in clients.values() if c.get("role") == "atc" and c.get("facility") == "Center"),
                     key=lambda c: c["callsign"])
    for c in centers:
        for airport, item in c.get("airport_atis", {}).items():
            if airport in local or airport in result:
                continue
            result[airport] = {**item, "icao": airport, "by": c["callsign"],
                               "name": c.get("name"), "rating": c.get("rating")}
    for item in result.values():
        letter = re.search(r"information ([A-Z])", item["text"], re.I)
        item["letter"] = letter[1].upper() if letter else ""
    return list(result.values())


def roster():
    return json.dumps({"type": "controllers", "atis_owners": {
        airport: c["callsign"] for airport, c in atis_stations().items()}, "list": [
        {k: c.get(k) for k in ("callsign", "freq", "facility", "name", "rating", "since", "info")}
        for c in clients.values() if c["role"] == "atc"]})


def note(text):
    return json.dumps({"type": "server", "text": text})


KEY = os.environ.get("WATN_KEY", "")  # password needed to connect
HERE = Path(__file__).parent


def fetch_metar(code):
    req = urllib.request.Request("https://aviationweather.gov/api/data/metar?ids=" + code,
                                 headers={"User-Agent": "WATN"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.read().decode(errors="replace").strip()


def fetch_simbrief(user):
    kind = "userid" if user.isdigit() else "username"
    url = f"https://www.simbrief.com/api/xml.fetcher.php?{kind}={quote(user)}&json=1"
    with urllib.request.urlopen(url, timeout=15) as r:
        return r.read().decode(errors="replace")


async def web(connection, request):
    """Serve the radar and scope pages, and check the password on app connections."""
    url = urlsplit(request.path)
    if request.headers.get("Upgrade", "").lower() == "websocket":
        return None  # the key is checked in handler, so the app can be told why
    name = url.path.strip("/") or "radar.html"
    if name == "health":  # for uptime monitors
        return connection.respond(200, "OK\n")
    if name == "hours":  # public: read by the hub website
        response = connection.respond(200, hours_report(full_wid(parse_qs(url.query).get("wid", [""])[0])))
        response.headers["Access-Control-Allow-Origin"] = "*"
        return response
    if name == "simbrief":
        query = parse_qs(url.query)
        user = query.get("id", [""])[0]
        if (KEY and query.get("key") != [KEY]) or not re.fullmatch(r"[\w.-]{1,30}", user):
            return connection.respond(403, "Not allowed\n")
        try:
            response = connection.respond(200, await asyncio.to_thread(fetch_simbrief, user))
            response.headers["Access-Control-Allow-Origin"] = "*"
            return response
        except Exception:
            return connection.respond(502, "SimBrief unavailable\n")
    if name == "metar":
        query = parse_qs(url.query)
        code = query.get("ids", [""])[0].upper()
        if (KEY and query.get("key") != [KEY]) or not re.fullmatch(r"[A-Z0-9]{4}(?:,[A-Z0-9]{4}){0,49}", code):
            return connection.respond(403, "Not allowed\n")
        try:
            response = connection.respond(200, await asyncio.to_thread(fetch_metar, code))
            response.headers["Access-Control-Allow-Origin"] = "*"
            return response
        except Exception:
            return connection.respond(502, "Weather service unavailable\n")
    if name not in ("radar.html", "scope.html") or not (HERE / name).is_file():
        return connection.respond(404, "Not found\n")
    response = connection.respond(200, (HERE / name).read_text(encoding="utf-8"))
    del response.headers["Content-Type"]
    response.headers["Content-Type"] = "text/html; charset=utf-8"
    return response


ADMIN = os.environ.get("WATN_ADMIN", "")  # password for giving out ratings
HOME = {"EGLC", "EGPH", "EICK", "EGGP"}
# rating: (positions allowed, only at the four home airports?)
RATINGS = {"S1": ({"DEL", "GND"}, True), "S2": ({"DEL", "GND"}, False),
           "S3": ({"DEL", "GND", "TWR"}, True), "C1": ({"DEL", "GND", "TWR", "APP", "DEP", "CTR", "CTL", "FSS"}, False)}
CENTRES = {"LON", "SCO", "SHA", "EGTT", "EGPX", "EISN"}  # UK and Irish area control
C1_AIRPORTS = {"KJFK"}
ROLES_FILE = HERE / "roles.json"
roles = dict(p.strip().split(":", 1) for p in os.environ.get("WATN_ROLES", "").split(",") if ":" in p)
if ROLES_FILE.is_file():
    roles.update(json.loads(ROLES_FILE.read_text()))


# Permanent storage: a secret GitHub Gist holding roles.json
GIST, TOKEN = os.environ.get("WATN_GIST", ""), os.environ.get("WATN_GITHUB_TOKEN", "")


def gist(content=None, name="roles.json"):
    """Read a file from the gist, or write it when content is given."""
    data = None if content is None else json.dumps({"files": {name: {"content": content}}}).encode()
    req = urllib.request.Request("https://api.github.com/gists/" + GIST, data=data,
                                 method="GET" if data is None else "PATCH",
                                 headers={"Authorization": "Bearer " + TOKEN, "User-Agent": "WATN",
                                          "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)["files"].get(name, {}).get("content", "")


gist_ok = False
if GIST and TOKEN:
    try:
        roles.update(json.loads(gist() or "{}"))
        gist_ok = True
        print(f"Loaded {len(roles)} roles from the gist")
    except Exception as e:
        print(f"Could not load roles from the gist: {e}")


# Controlling time: seconds on the scope for each WID
HOURS_FILE = HERE / "hours.json"
hours = json.loads(HOURS_FILE.read_text()) if HOURS_FILE.is_file() else {}
hours_ok = False
if gist_ok:
    try:
        hours.update(json.loads(gist(name="hours.json") or "{}"))
        hours_ok = True
    except Exception as e:
        print(f"Could not load hours from the gist: {e}")


def full_wid(wid):
    """The hub shows WIDs as 7 digits, so 42 and 0000042 are the same person."""
    wid = str(wid).strip()[:20]
    return wid.zfill(7) if wid.isdigit() else wid


roles = {full_wid(k): v.strip().upper() for k, v in roles.items()}


def bank(c):
    """Add a controller's time since it was last counted."""
    if c["role"] == "atc" and c.get("wid"):
        now = time.time()
        hours[c["wid"]] = hours.get(c["wid"], 0) + now - c["counted"]
        c["counted"] = now


async def save_hours():
    text = json.dumps(hours)
    try:
        HOURS_FILE.write_text(text)
        if hours_ok:  # never overwrite the gist if it could not be read
            await asyncio.to_thread(gist, text, "hours.json")
    except Exception as e:
        print(f"Could not save hours: {e}")


async def keep_counting():
    while True:  # save every 5 minutes, so a restart loses very little
        await asyncio.sleep(300)
        if any(c["role"] == "atc" for c in clients.values()):
            for c in clients.values():
                bank(c)
            await save_hours()


def hours_report(wid):
    """Totals for the hub, including time still running."""
    now, totals = time.time(), dict(hours)
    for c in clients.values():
        if c["role"] == "atc" and c.get("wid"):
            totals[c["wid"]] = totals.get(c["wid"], 0) + now - c["counted"]
    return json.dumps({"network": int(sum(totals.values())),
                       "you": int(totals.get(wid, 0)) if wid else None})


def refusal(wid, callsign):
    """Return why this WID may not open this position, or None if it may."""
    rating = roles.get(full_wid(wid), "S1")
    positions, home_only = RATINGS.get(rating, RATINGS["S1"])
    parts = callsign.split("_")
    airport, position = parts[0], parts[-1]
    if airport in C1_AIRPORTS:
        if rating != "C1":
            return "KJFK requires a C1 rating."
        if len(parts) > 1 and position in positions:
            return None
        return f"Your rating is {rating}: you can open {', '.join(sorted(positions))} at KJFK."
    centre = position in ("CTR", "CTL", "FSS") and airport in CENTRES
    at_airport = airport in HOME if home_only else len(airport) == 4 or centre
    if airport[:2] not in ("EG", "EI") and not centre:
        return "You can control UK and Irish airports, or KJFK with a C1 rating."
    if len(parts) > 1 and position in positions and at_airport:
        return None
    where = ", ".join(sorted(HOME)) if home_only else "UK and Irish airports"
    return f"Your rating is {rating}: you can open {', '.join(sorted(positions))} at {where}."


async def assign(ws, request):
    wid, rating = str(request.get("wid", "")).strip(), request.get("role")
    if not ADMIN or not hmac.compare_digest(str(request.get("password", "")).encode(), ADMIN.encode()):
        await asyncio.sleep(2)  # slows down password guessing
        return await ws.send(note("Wrong admin password, or WATN_ADMIN is not set on the server."))
    if not re.fullmatch(r"[\w-]{1,20}", wid) or rating not in RATINGS:
        return await ws.send(note("Check the WID and rating."))
    roles[full_wid(wid)] = rating
    ROLES_FILE.write_text(json.dumps(roles))
    result = "It will be lost on restart: gist saving is not working."
    if gist_ok:  # never overwrite the gist if it could not be read
        try:
            await asyncio.to_thread(gist, json.dumps(roles))
            result = "Saved permanently."
        except Exception as e:
            print(f"Could not save roles: {e}")
    await ws.send(note(f"{wid} is now {rating}. {result}"))


async def handler(ws):
    try:
        print("Connection opened")
        if KEY and parse_qs(urlsplit(ws.request.path).query).get("key") != [KEY]:
            print("Refused: wrong or missing key")
            await ws.send(note("Wrong or missing key. Add ?key=YOURKEY to the address."))
            return await ws.close(4003, "Wrong or missing key")
        hello = json.loads(await ws.recv())
        if hello.get("type") == "file_plan":
            return await submit_flightboard(ws, hello)
        if hello.get("type") == "assign":
            return await assign(ws, hello)
        call = str(hello["callsign"]).upper()[:12]
        session = str(hello.get("session", ""))[:40]
        for old, c in list(clients.items()):
            if session and c["callsign"] == call and c.get("session") == session:
                bank(c)
                clients.pop(old)  # same app coming back after a dropped link
                asyncio.create_task(old.close())
        if not call or any(c["callsign"] == call for c in clients.values()):
            await ws.send(note("That callsign is empty or already in use."))
            return
        me = {"callsign": call, "role": hello.get("role", "pilot"), "freqs": [], "session": session}
        if me["role"] == "atc":
            why = refusal(str(hello.get("wid", "")).strip(), call)
            if why:
                print(f"Refused {call}: {why}")
                await ws.send(note(why))
                return
            me.update(freq=round(float(hello["freq"]), 3), facility=str(hello.get("facility", "Center")))
            me["freqs"] = [me["freq"]]
            words = str(hello.get("name", "")).split()[:3]  # public: first name and initial only
            me.update(name=(words[0][:20] + (" " + words[-1][0] if len(words) > 1 else "")) if words else "",
                      rating=roles.get(full_wid(hello.get("wid", "")), "S1"), since=int(time.time()),
                      wid=full_wid(hello.get("wid", "")), counted=time.time())
        me.update({k: hello.get(k) for k in ("aircraft", "selcal", "plan", "airline")})
        if me["role"] == "pilot":
            record_flight(call, me.get("plan"), me.get("aircraft"))
        clients[ws] = me
        await ws.send(note("Welcome to WATN."))
        broadcast(clients, roster())
        async for raw in ws:
            try:
                if isinstance(raw, bytes):  # voice, sent on COM1 or the controller's frequency
                    if me["role"] != "radar" and me["freqs"] and len(raw) <= 3200:
                        broadcast([w for w, c in clients.items() if w is not ws and (c["role"] == "atc"
                                   if me.get("intercom") else me["freqs"][0] in c["freqs"])],
                                  call.ljust(12).encode("ascii", "replace")[:12] + raw)
                    continue
                m = json.loads(raw)
                if m["type"] == "position":
                    me.update(pos=m.get("pos"), modec=m.get("modec"), ident=m.get("ident"))
                    if me["role"] == "pilot":
                        record_track(me, me.get("pos"))
                    if me["role"] == "pilot" and (me.get("pos") or {}).get("ground") == False:
                        me["has_flown"] = True
                    me["freqs"] = [round(float(f), 3) for f in m["freqs"]]
                elif m["type"] == "track_request" and me["role"] == "radar":
                    target_call = str(m.get("callsign", "")).upper()[:12]
                    target = next((c for c in clients.values()
                                   if c["role"] == "pilot" and c["callsign"] == target_call), None)
                    await ws.send(json.dumps({"type": "track", "callsign": target_call,
                                              "segments": target.get("_track", []) if target else []}))
                elif m["type"] == "coord_request" and me["role"] == "atc":
                    status, data = coordinate(me, clients, m.get("path"), m.get("method"),
                                              m.get("query") or {}, m.get("body"))
                    await ws.send(json.dumps({"type": "coord_response", "id": str(m.get("id", ""))[:100],
                                              "status": status, "data": data}))
                elif m["type"] == "intercom" and me["role"] == "atc":
                    me["intercom"] = bool(m.get("on"))
                elif m["type"] == "controller_info" and me["role"] == "atc":
                    lines = m.get("lines", [])
                    if isinstance(lines, list):
                        info = [str(line).strip()[:160] for line in lines[:3]]
                        if info != me.get("info", []):
                            me["info"] = info
                            broadcast(clients, roster())
                elif m["type"] == "atis" and me["role"] == "atc":
                    me.update(atis=str(m["text"])[:800], atis_freq=round(float(m["freq"]), 3))
                elif m["type"] == "atis_batch" and me["role"] == "atc" and me.get("facility") == "Center":
                    batch = {}
                    for item in m.get("airports", [])[:60]:
                        airport = str(item.get("icao", "")).upper()
                        if not re.fullmatch(r"E[GI][A-Z]{2}", airport) or not item.get("text"):
                            continue
                        freq = round(float(item.get("freq") or 0), 3)
                        lat, lon = float(item["lat"]), float(item["lon"])
                        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                            continue
                        batch[airport] = {"text": str(item["text"])[:800], "freq": freq if 118 <= freq <= 137 else 0,
                                          "lat": lat, "lon": lon, "airport_name": str(item.get("name", airport))[:80]}
                    me["airport_atis"] = batch
                elif m["type"] == "atis_send" and me["role"] == "atc":
                    airport = call.split("_")[0]
                    if atis_stations().get(airport) is not me:
                        await ws.send(note("A higher position is providing ATIS for this airport."))
                    elif not me.get("atis"):
                        await ws.send(note("ATIS is not ready yet."))
                    else:
                        out = json.dumps({"type": "chat", "from": call, "to": None,
                                          "freq": me["freq"], "text": me["atis"]})
                        broadcast([w for w, c in clients.items() if w is not ws and me["freq"] in c["freqs"]], out)
                elif m["type"] == "atc" and me["role"] == "atc":
                    broadcast([w for w, c in clients.items() if w is not ws and c["role"] == "atc"
                               and m.get("to") in (None, c["callsign"])], json.dumps({**m, "from": call}))
                elif m["type"] == "plan":
                    me["plan"] = m["plan"]
                    if me["role"] == "pilot":
                        record_flight(call, me["plan"], me.get("aircraft"))
                elif m["type"] == "chat":
                    to, freq = m.get("to"), round(float(m.get("freq", 0)), 3)
                    target = next((c for c in clients.values() if c["callsign"] == to and c["role"] == "atc"), None)
                    if target and re.search(r"\batis\b", str(m["text"]), re.I):
                        station = atis_stations().get(target["callsign"].split("_")[0])
                        if station and station.get("atis"):
                            await ws.send(json.dumps({"type": "chat", "from": station["callsign"],
                                                      "to": call, "freq": station["freq"], "text": station["atis"]}))
                        else:
                            await ws.send(note("The airport's highest online position has no ATIS ready yet."))
                        continue
                    out = json.dumps({"type": "chat", "from": call, "to": to, "freq": freq,
                                      "text": str(m["text"])[:500]})
                    targets = [w for w, c in clients.items() if w is not ws and
                               (c["callsign"] == to if to else freq in c["freqs"])]
                    broadcast(targets, out)
                    if to and not targets:
                        await ws.send(note(f"{to} is not online."))
            except (ValueError, KeyError, TypeError, AttributeError) as e:
                print(f"Skipped a bad message from {call}: {e!r}")  # stay connected
    except (ValueError, KeyError, TypeError):
        await ws.close(1003, "Bad message")
    except ConnectionClosed:
        pass  # link dropped; the app reconnects by itself
    finally:
        print(f"Closed: code {ws.close_code} {ws.close_reason or ''}")
        gone = clients.pop(ws, None)
        if gone:
            bank(gone)
            if gone["role"] == "pilot" and gone.get("has_flown"):
                filed_flights.pop(gone["callsign"], None)
                save_flightboard()
            broadcast(clients, roster())
            if gone["role"] == "atc":
                remove_station(gone["callsign"])
                await save_hours()


async def keep_traffic_running():
    while True:  # one bad value must not take the whole server down
        try:
            await traffic()
        except Exception as e:
            print(f"Traffic error: {e!r}")
            await asyncio.sleep(1)


async def traffic():
    """Send every pilot's latest data to the radar pages once a second."""
    keys = ("callsign", "aircraft", "selcal", "plan", "freqs", "pos", "modec", "ident", "aircraft", "airline")
    while True:
        atis = published_atis()
        out = json.dumps({"type": "traffic", "atis": atis, "flights": flight_board(), "list": [
            {k: c.get(k) for k in keys} for c in clients.values() if c["role"] == "pilot"]})
        broadcast([w for w, c in clients.items() if c["role"] in ("radar", "atc", "pilot")], out)
        active = [a for a in atis if a.get("freq")]
        active_calls = {a["icao"] for a in active}
        for c in clients.values():
            if c["role"] == "pilot":
                heard = c.setdefault("heard", {})
                for call in list(heard):
                    if call not in active_calls:
                        del heard[call]
        for station in active:
            for w, c in list(clients.items()):
                heard = c.setdefault("heard", {})
                if c["role"] != "pilot":
                    continue
                if station["freq"] not in c["freqs"]:
                    heard.pop(station["icao"], None)  # read again after retuning
                elif heard.get(station["icao"]) != station["text"]:
                    heard[station["icao"]] = station["text"]
                    broadcast([w], json.dumps({"type": "atis", "text": station["text"]}))
        await asyncio.sleep(0.25)


async def main():
    port = int(os.environ.get("PORT", 8765))
    async with serve(handler, "0.0.0.0", port, process_request=web,
                     ping_interval=20, ping_timeout=40):
        print(f"WATN server running on port {port}")
        counter = asyncio.create_task(keep_counting())
        await keep_traffic_running()


if __name__ == "__main__":
    asyncio.run(main())
