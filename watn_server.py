"""WATN relay server. Passes messages between pilots and controllers."""
import asyncio, json
from websockets.asyncio.server import serve, broadcast

clients = {}  # websocket -> info


def roster():
    return json.dumps({"type": "controllers", "list": [
        {k: c[k] for k in ("callsign", "freq", "facility")}
        for c in clients.values() if c["role"] == "atc"]})


def note(text):
    return json.dumps({"type": "server", "text": text})


async def handler(ws):
    try:
        hello = json.loads(await ws.recv())
        call = str(hello["callsign"]).upper()[:12]
        if not call or any(c["callsign"] == call for c in clients.values()):
            await ws.send(note("That callsign is empty or already in use."))
            return
        me = {"callsign": call, "role": hello.get("role", "pilot"), "freqs": []}
        if me["role"] == "atc":
            me.update(freq=round(float(hello["freq"]), 3), facility=str(hello.get("facility", "Center")))
            me["freqs"] = [me["freq"]]
        me.update({k: hello.get(k) for k in ("aircraft", "selcal", "plan", "airline")})
        clients[ws] = me
        await ws.send(note("Welcome to WATN."))
        broadcast(clients, roster())
        async for raw in ws:
            m = json.loads(raw)
            if m["type"] == "position":
                me.update(pos=m.get("pos"), modec=m.get("modec"), ident=m.get("ident"),
                          squawk=str(m.get("squawk") or "")[:4])
                me["freqs"] = [round(float(f), 3) for f in m["freqs"]]
            elif m["type"] == "plan":
                me["plan"] = m["plan"]
            elif m["type"] == "chat":
                to, freq = m.get("to"), round(float(m.get("freq", 0)), 3)
                out = json.dumps({"type": "chat", "from": call, "to": to, "freq": freq,
                                  "text": str(m["text"])[:500]})
                targets = [w for w, c in clients.items() if w is not ws and
                           (c["callsign"] == to if to else freq in c["freqs"])]
                broadcast(targets, out)
                if to and not targets:
                    await ws.send(note(f"{to} is not online."))
    except (ValueError, KeyError, TypeError):
        await ws.close(1003, "Bad message")
    finally:
        if clients.pop(ws, None):
            broadcast(clients, roster())


async def traffic():
    """Send every pilot's latest data to the radar pages once a second."""
    keys = ("callsign", "aircraft", "selcal", "plan", "freqs", "pos", "modec", "ident", "aircraft", "airline", "squawk")
    while True:
        out = json.dumps({"type": "traffic", "list": [
            {k: c.get(k) for k in keys} for c in clients.values() if c["role"] == "pilot"]})
        broadcast([w for w, c in clients.items() if c["role"] in ("radar", "atc", "pilot")], out)
        await asyncio.sleep(0.25)


async def main():
    async with serve(handler, "0.0.0.0", 8765):
        print("WATN server running on port 8765")
        await traffic()


asyncio.run(main())
