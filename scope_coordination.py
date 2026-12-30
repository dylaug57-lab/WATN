"""Shared scope coordination state. Access is limited to connected controllers."""
import time
import uuid
import re

owners = {}
handovers = []
messages = []


def coordinate(me, clients, path, method, query, body):
    if me.get("role") != "atc":
        return 403, {"error": "Connect as a controller first."}
    station = me["callsign"]
    body = body if isinstance(body, dict) else {}
    if path == "/api/chat":
        if method == "GET":
            try:
                since = float(query.get("since", 0))
            except (ValueError, TypeError):
                since = 0
            return 200, {"messages": [m for m in messages if m["time"] > since]}
        text = str(body.get("text", "")).strip()[:300]
        if method != "POST" or not text:
            return 400, {"error": "Enter a message."}
        msg = {"id": str(uuid.uuid4()), "station": station, "text": text, "time": int(time.time() * 1000)}
        messages.append(msg)
        del messages[:-100]
        return 200, {"message": msg}
    if path != "/api/handover":
        return 404, {"error": "Unknown endpoint."}
    if method == "GET":
        controllers = sorted(({"station": c["callsign"], "frequency": str(c.get("freq", ""))}
                              for c in clients.values() if c["role"] == "atc"), key=lambda c: c["station"])
        return 200, {"owners": dict(owners), "controllerDetails": controllers,
                     "controllers": [c["station"] for c in controllers if c["station"] != station],
                     "handovers": [dict(h) for h in handovers if station in (h["from"], h["to"])]}
    if method != "POST":
        return 405, {"error": "Method not allowed."}
    action = body.get("action")
    if action in ("presence", "leave"):
        return 200, {"ok": True}
    call = str(body.get("callsign", "")).strip().upper()
    if action in ("assume", "release", "offer") and not re.fullmatch(r"[A-Z0-9]{2,12}", call):
        return 400, {"error": "Invalid callsign."}
    if action == "assume":
        if owners.get(call, station) != station:
            return 409, {"error": "Aircraft is controlled by " + owners[call] + "."}
        owners[call] = station
        return 200, {"owners": dict(owners)}
    if action == "release":
        if owners.get(call) != station:
            return 409, {"error": "You do not control this aircraft."}
        del owners[call]
        for h in handovers:
            if h["callsign"] == call and h["status"] == "pending" and h["from"] == station:
                h["status"] = "cancelled"
        return 200, {"owners": dict(owners)}
    if action == "offer":
        to = str(body.get("to", "")).strip().upper()
        if to == station or not any(c["role"] == "atc" and c["callsign"] == to for c in clients.values()):
            return 400, {"error": "Choose another online controller."}
        if owners.get(call, station) != station or any(h["callsign"] == call and h["status"] == "pending" for h in handovers):
            return 409, {"error": "Aircraft is already controlled or has a pending handover."}
        owners[call] = station
        h = {"id": str(uuid.uuid4()), "callsign": call, "from": station, "to": to,
             "note": str(body.get("note", ""))[:160], "status": "pending", "created": int(time.time() * 1000)}
        handovers.insert(0, h)
        del handovers[500:]
        return 200, {"handover": h}
    h = next((h for h in handovers if h["id"] == body.get("id") and h["status"] == "pending"), None)
    if not h or not ((station == h["to"] and action in ("accept", "decline")) or
                     (station == h["from"] and action == "cancel")):
        return 400, {"error": "This handover is no longer available."}
    if action == "accept":
        if owners.get(h["callsign"]) != h["from"]:
            return 409, {"error": "Aircraft ownership has changed."}
        owners[h["callsign"]] = h["to"]
    h["status"] = {"accept": "accepted", "decline": "declined", "cancel": "cancelled"}[action]
    return 200, {"handover": h}


def remove_station(station):
    for call in [call for call, owner in owners.items() if owner == station]:
        del owners[call]
    for h in handovers:
        if h["status"] == "pending" and station in (h["from"], h["to"]):
            h["status"] = "cancelled"
