"""WATN Pilot Client for Microsoft Flight Simulator (Windows)."""
import json, os, re, queue, subprocess, sys, threading, time, uuid, webbrowser, datetime
import array, io, wave, math, ctypes
import urllib.error, urllib.parse, urllib.request
import tkinter as tk
from ctypes.wintypes import DWORD
from tkinter import ttk, messagebox
from websockets.sync.client import connect

try:
    from SimConnect import SimConnect, AircraftRequests
except ImportError:
    SimConnect = None

CFG = os.path.join(os.path.expanduser("~"), ".watn_pilot.json")
BG, PANEL, FG, CYAN, YELLOW, TEAL = "#0f1720", "#18232f", "#e8eef4", "#4fd1c5", "#f6c453", "#0f766e"
MUTED, GREEN, RED, BTN = "#8ba0b4", "#4ade80", "#dc2626", "#243445"
UI, MONO = ("Segoe UI", 10), ("Consolas", 10)
SERVER_URL = "wss://watn.onrender.com/?key=WATNRADAR1"
WEBSITE_URL = "https://watnatc.netlify.app"

def valid_position(data):
    try:
        lat, lon = float(data["lat"]), float(data["lon"])
        return math.isfinite(lat) and math.isfinite(lon) and abs(lat) <= 90 and abs(lon) <= 180
    except (KeyError, TypeError, ValueError):
        return False

def close_simconnect(sm):
    """Stop dispatch and release the connection before trying again."""
    if sm is None:
        return
    sm.quit = 1
    worker = getattr(sm, "timerThread", None)
    if worker:
        worker.join(timeout=2)
    try:
        sm.dll.Close(sm.hSimConnect)
    except OSError:
        pass

def open_simconnect(stop, timeout=8):
    """Open with a bounded wait, including when MSFS is still starting."""
    sm = SimConnect(auto_connect=False)
    opened = False
    try:
        result = sm.dll.Open(ctypes.byref(sm.hSimConnect), b"WATN Pilot", None, 0, None, 0)
        if not sm.IsHR(result, 0):
            raise ConnectionError("Flight Simulator is not available yet")
        opened = True
        sm.timerThread = threading.Thread(target=sm._run, daemon=True)
        sm.timerThread.start()
        deadline = time.monotonic() + timeout
        while not sm.ok and not sm.quit and not stop.is_set() and time.monotonic() < deadline:
            stop.wait(0.05)
        if not sm.ok or sm.quit or stop.is_set():
            raise ConnectionError("Flight Simulator did not finish opening")
        return sm
    except Exception:
        if opened:
            close_simconnect(sm)
        raise


class VolumeKnob(tk.Canvas):
    """Receive volume control. Drag up/down, scroll, or use arrow keys."""
    def __init__(self, parent, value, on_change):
        super().__init__(parent, width=66, height=61, bg=PANEL, highlightthickness=0,
                         takefocus=True, cursor="hand2")
        self.value, self.on_change, self.start_y = value, on_change, 0
        self.bind("<Button-1>", self.press)
        self.bind("<B1-Motion>", self.drag)
        self.bind("<MouseWheel>", lambda e: self.set_value(self.value + (5 if e.delta > 0 else -5)))
        self.bind("<Up>", lambda e: self.set_value(self.value + 5))
        self.bind("<Right>", lambda e: self.set_value(self.value + 5))
        self.bind("<Down>", lambda e: self.set_value(self.value - 5))
        self.bind("<Left>", lambda e: self.set_value(self.value - 5))
        self.bind("<FocusIn>", lambda e: self.draw())
        self.bind("<FocusOut>", lambda e: self.draw())
        self.draw()

    def press(self, event):
        self.focus_set()
        self.start_y, self.start_value = event.y, self.value

    def drag(self, event):
        self.set_value(self.start_value + (self.start_y - event.y) * 1.5)

    def set_value(self, value):
        self.value = max(0, min(100, round(value)))
        self.draw()
        self.on_change(self.value)

    def draw(self):
        import math
        self.delete("all")
        self.create_oval(12, 2, 54, 44, outline=CYAN if self.focus_get() == self else MUTED, width=1)
        self.create_oval(16, 6, 50, 40, fill=BTN, outline=BG, width=2)
        angle = math.radians(135 + 270 * self.value / 100)
        self.create_line(33 + 7 * math.cos(angle), 23 + 7 * math.sin(angle),
                         33 + 14 * math.cos(angle), 23 + 14 * math.sin(angle), fill=CYAN, width=3)
        self.create_text(33, 53, text=f"VOL {self.value}%", fill=FG, font=("Segoe UI", 8))


class App:
    def __init__(self, root):
        self.root, self.q, self.ws = root, queue.Queue(), None
        self.cfg = {"server": SERVER_URL, "website": WEBSITE_URL, "volume": 100, "callsign": "N925RC",
                    "name": "", "plan": {},
                    "wid": "", "aircraft": "", "selcal": ""}
        try:
            with open(CFG) as f:
                self.cfg.update(json.load(f))
        except (OSError, ValueError):
            pass
        # Endpoints are controlled by the application even with an older settings file.
        self.cfg.update(server=SERVER_URL, website=WEBSITE_URL)
        try:
            self.cfg["volume"] = max(0, min(100, int(self.cfg["volume"])))
        except (TypeError, ValueError):
            self.cfg["volume"] = 100
        self.volume_save = None
        self.sim = {"com1": 122.800, "com2": 121.500}
        self.sim_ok = self.reconnect = False
        self.wanted = self.joined = False  # stay connected until Disconnect is pressed
        self.retry, self.delay, self.session = None, 2, uuid.uuid4().hex
        self.tunes = queue.Queue()
        self.sim_stop = threading.Event()
        self.mode_c = False
        self.ident_until = 0
        self.traffic = self.voice = None
        self.atis_items, self.atis_tree_key = {}, None
        self.atis_key, self.atis_stop = None, threading.Event()
        self.capturing = False
        self.build()
        threading.Thread(target=self.sim_loop, daemon=True).start()
        self.start_traffic()
        self.start_voice()
        self.tick()
        self.log("Complete your pilot details in Settings, then press Connect.")

    def button(self, parent, text, cmd, bg=BTN, side="left"):
        b = tk.Button(parent, text=text, command=cmd, bg=bg, fg=FG, font=UI, relief="flat", bd=0,
                      padx=14, pady=6, cursor="hand2", activebackground=TEAL, activeforeground="white")
        b.pack(side=side, padx=(0, 8))
        return b

    def label(self, parent, text="", fg=FG, size=10, bold=False, **pack):
        widget = tk.Label(parent, text=text, bg=parent["bg"], fg=fg,
                          font=("Segoe UI", size, "bold" if bold else "normal"))
        widget.pack(**pack)
        return widget

    def build(self):
        r = self.root
        r.title("WATN Pilot Client")
        here = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
        try:
            r.iconbitmap(default=os.path.join(here, "logo_ico.ico"))
        except tk.TclError:
            pass
        r.geometry("820x500")
        r.minsize(760, 420)
        r.configure(bg=BG)
        r.protocol("WM_DELETE_WINDOW", self.close)

        head = tk.Frame(r, bg=BG)
        head.pack(fill="x", padx=14, pady=(12, 6))
        self.l_call = self.label(head, self.cfg["callsign"], size=20, bold=True, side="left")
        self.l_net = self.label(head, side="right", padx=(14, 0))
        self.l_sim = self.label(head, side="right")

        bar = tk.Frame(r, bg=BG)
        bar.pack(fill="x", padx=14)
        self.b_conn = self.button(bar, "Connect", self.toggle_connect, bg=TEAL)
        self.b_modec = self.button(bar, "Transponder: Standby", self.toggle_modec)
        self.button(bar, "Ident", self.ident)
        self.button(bar, "Flight plan", self.flight_plan)
        self.button(bar, "Settings", self.settings, side="right")

        radios = tk.Frame(r, bg=BG)
        radios.pack(fill="x", padx=14, pady=10)
        self.l_com = []
        for index, title in enumerate(("COM1  (you talk here)", "COM2  (listen only)")):
            box = tk.Frame(radios, bg=PANEL, padx=14, pady=6)
            box.pack(side="left", fill="x", expand=True, padx=(0, 8))
            if index == 0:
                self.volume_knob = VolumeKnob(box, self.cfg["volume"], self.set_volume)
                self.volume_knob.pack(side="right", padx=(6, 0))
            self.label(box, title, fg=MUTED, size=9, anchor="w")
            self.l_com.append(self.label(box, fg=CYAN, size=18, bold=True, anchor="w"))

        body = tk.Frame(r, bg=BG)
        body.pack(fill="both", expand=True, padx=14, pady=(0, 12))
        left = tk.Frame(body, bg=PANEL, width=250, padx=8, pady=6)
        left.pack(side="left", fill="y")
        left.pack_propagate(False)
        self.label(left, "ATC online", size=11, bold=True, anchor="w")
        self.label(left, "Right-click a controller to tune", fg=MUTED, size=9, anchor="w")
        st = ttk.Style()
        st.theme_use("clam")
        st.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=FG,
                     rowheight=24, borderwidth=0, font=UI)
        st.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        self.tree = ttk.Treeview(left, show="tree", height=5)
        self.tree.tag_configure("group", foreground=CYAN)
        self.tree.pack(fill="both", expand=True, pady=(4, 0))
        self.tree.bind("<Double-1>", self.pick_controller)
        self.tree.bind("<Button-3>", self.controller_menu)
        self.label(left, "ATIS online", size=11, bold=True, anchor="w", pady=(10, 0))
        self.label(left, "Double-click to tune COM1", fg=MUTED, size=9, anchor="w")
        self.atis_tree = ttk.Treeview(left, show="tree", height=4)
        self.atis_tree.pack(fill="both", expand=True, pady=(4, 0))
        self.atis_tree.bind("<Double-1>", self.pick_atis)
        self.atis_tree.bind("<Button-3>", self.atis_menu)

        right = tk.Frame(body, bg=BG)
        right.pack(side="left", fill="both", expand=True, padx=(10, 0))
        row = tk.Frame(right, bg=BG)
        row.pack(side="bottom", fill="x", pady=(6, 0))
        self.button(row, "Send", self.send_chat, bg=TEAL, side="right").pack(padx=(8, 0))
        self.entry = tk.Entry(row, bg=PANEL, fg=FG, insertbackground=FG, font=UI, relief="flat")
        self.entry.pack(side="left", fill="x", expand=True, ipady=7)
        self.entry.bind("<Return>", self.send_chat)
        self.l_hint = self.label(right, fg=MUTED, size=9, side="bottom", anchor="w")
        self.text = tk.Text(right, bg=PANEL, fg=FG, font=MONO, wrap="word", state="disabled",
                            relief="flat", padx=10, pady=8, height=8)
        self.text.pack(fill="both", expand=True)
        for tag, color in (("server", YELLOW), ("private", "#f0abfc"), ("problem", "#f87171"), ("info", MUTED)):
            self.text.tag_configure(tag, foreground=color)

    def set_atis_list(self, stations):
        items = {}
        for station in stations:
            if not isinstance(station, dict):
                continue
            code = str(station.get("icao", "")).upper()
            if not code or not station.get("text"):
                continue
            try:
                freq = round(float(station.get("freq") or 0), 3)
            except (TypeError, ValueError):
                freq = 0
            if not 118 <= freq < 137:
                freq = 0
            items[code] = dict(station, freq=freq)
        self.atis_items = items
        rows = tuple((code, items[code]["freq"], str(items[code].get("letter", "")))
                     for code in sorted(items))
        if rows == self.atis_tree_key:
            return
        selected = self.atis_tree.selection()
        selected_code = self.atis_tree.item(selected[0], "values")[0] if selected else None
        self.atis_tree.delete(*self.atis_tree.get_children())
        for code, freq, letter in rows:
            label = f"{code}  {freq:.3f}" if freq else f"{code}  No frequency"
            if letter:
                label += f"  {letter}"
            item = self.atis_tree.insert("", "end", text=label, values=(code,))
            if code == selected_code:
                self.atis_tree.selection_set(item)
        self.atis_tree_key = rows

    def pick_atis(self, event):
        item = self.atis_tree.identify_row(event.y)
        values = self.atis_tree.item(item, "values") if item else ()
        if values:
            freq = self.atis_items.get(values[0], {}).get("freq", 0)
            if freq:
                self.tune(1, freq)

    def atis_menu(self, event):
        item = self.atis_tree.identify_row(event.y)
        values = self.atis_tree.item(item, "values") if item else ()
        if not values:
            return
        self.atis_tree.selection_set(item)
        freq = self.atis_items.get(values[0], {}).get("freq", 0)
        if not freq:
            return
        menu = tk.Menu(self.root, tearoff=0, bg=PANEL, fg=FG, activebackground=TEAL, font=UI)
        for radio in (1, 2):
            menu.add_command(label=f"Tune COM{radio} to {freq:.3f}",
                             command=lambda r=radio: self.tune(r, freq))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def stop_atis_audio(self):
        self.atis_stop.set()
        self.atis_key = None

    def update_atis_audio(self, com1, com2):
        match = None
        if self.ws:
            for freq in (com1, com2):
                for code, station in sorted(self.atis_items.items()):
                    if station["freq"] and abs(station["freq"] - freq) < 0.0005:
                        match = (code, station["freq"], str(station["text"]))
                        break
                if match:
                    break
        if match == self.atis_key:
            return
        self.stop_atis_audio()
        if match:
            self.atis_key = match
            self.atis_stop = threading.Event()
            threading.Thread(target=self.play_atis, args=(match[2], self.atis_stop), daemon=True).start()

    def play_atis(self, text, stop):
        """Render with Windows speech and play through the selected output device."""
        script = (
            "$ErrorActionPreference = 'Stop'; Add-Type -AssemblyName System.Speech; "
            "[Console]::InputEncoding = New-Object System.Text.UTF8Encoding($false); "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; $s.Rate = -1; "
            "$m = New-Object System.IO.MemoryStream; $s.SetOutputToWaveStream($m); "
            "$s.Speak([Console]::In.ReadToEnd()); $s.SetOutputToNull(); $s.Dispose(); "
            "$b = $m.ToArray(); $o = [Console]::OpenStandardOutput(); "
            "$o.Write($b, 0, $b.Length); $o.Flush()"
        )
        try:
            with subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  creationflags=0x08000000) as process:
                data = text.encode("utf-8")
                while True:
                    try:
                        raw, error = process.communicate(input=data, timeout=0.2)
                        break
                    except subprocess.TimeoutExpired:
                        data = None
                        if stop.is_set():
                            process.kill()
                            process.communicate()
                            return
                if process.returncode:
                    raise RuntimeError(error.decode("utf-8", "replace").strip() or "Speech synthesis failed")
            if stop.is_set():
                return
            if not raw:
                raise RuntimeError("Windows speech produced no audio. Check that a desktop speech voice is installed.")
            import sounddevice as sd
            device = None
            if self.voice:
                try:
                    device = self.vm.devices("output").get(self.cfg.get("speaker", ""))
                except Exception:
                    pass
            with wave.open(io.BytesIO(raw), "rb") as audio:
                if audio.getsampwidth() != 2:
                    raise RuntimeError("Unsupported speech audio format")
                with sd.RawOutputStream(samplerate=audio.getframerate(), channels=audio.getnchannels(),
                                        dtype="int16", device=device) as stream:
                    while not stop.is_set():
                        audio.rewind()
                        while not stop.is_set():
                            chunk = audio.readframes(1024)
                            if not chunk:
                                break
                            samples = array.array("h", chunk)
                            volume = self.cfg["volume"] / 100
                            if volume != 1:
                                for i in range(len(samples)):
                                    samples[i] = int(samples[i] * volume)
                            stream.write(samples.tobytes())
                        stop.wait(3)
        except Exception as exc:
            if not stop.is_set():
                self.q.put(("log", f"Could not play ATIS: {exc!r}"))

    def controller_menu(self, event):
        item = self.tree.identify_row(event.y)
        values = self.tree.item(item, "values") if item else ""
        if not values:
            return
        self.tree.selection_set(item)
        self.tree.focus(item)
        call, freq = values[0], float(values[1])
        menu = tk.Menu(self.root, tearoff=0, bg=PANEL, fg=FG, activebackground=TEAL, font=UI)
        menu.add_command(label=f"Tune COM1 to {freq:.3f}", command=lambda: self.tune(1, freq))
        menu.add_command(label=f"Tune COM2 to {freq:.3f}", command=lambda: self.tune(2, freq))
        menu.add_separator()
        menu.add_command(label=f"Private message {call}", command=lambda: self.pick_controller(None))
        menu.tk_popup(event.x_root, event.y_root)

    def tune(self, radio, freq):
        if self.sim_ok:
            self.tunes.put((radio, freq))
        else:
            self.sim[f"com{radio}"] = freq
        self.log(f"Tuning COM{radio} to {freq:.3f}")

    def log(self, msg):
        tag = ("problem" if "PROBLEM" in msg or "error" in msg.lower() or "failed" in msg
               else "private" if "(PRIVATE)" in msg else "server" if msg.startswith("SERVER") else "")
        self.text.config(state="normal")
        self.text.insert("end", f"{datetime.datetime.utcnow():%H:%M}z  ", "info")
        self.text.insert("end", msg + "\n", tag)
        self.text.config(state="disabled")
        self.text.see("end")

    def start_voice(self):
        if self.voice:
            self.voice.close()
            self.voice = None
        try:
            import voice
            self.vm = voice
            self.voice = voice.Voice(self.send_audio, self.cfg.get("mic", ""), self.cfg.get("speaker", ""),
                                     volume=self.cfg["volume"] / 100)
        except Exception as e:
            self.log(f"Voice is off: {e}")

    def set_volume(self, value):
        self.cfg["volume"] = value
        if self.voice:
            self.voice.volume = value / 100
        if self.volume_save is not None:
            self.root.after_cancel(self.volume_save)
        self.volume_save = self.root.after(400, self.save_volume)

    def save_volume(self):
        self.volume_save = None
        self.save()

    def send_audio(self, data):
        try:
            if self.ws:
                self.ws.send(data)
        except Exception:
            pass

    def ptt(self):
        return self.cfg.get("ptt") or ["key", 0xA3]

    def start_traffic(self):
        if SimConnect and self.cfg.get("fsltl") and not self.traffic:
            from traffic import Traffic
            self.traffic = Traffic(self.cfg["fsltl"], lambda m: self.q.put(("log", m)))
            self.traffic.start()

    def sim_loop(self):
        """Reconnect automatically when MSFS starts, stops or loads a flight."""
        if not SimConnect:
            self.q.put(("log", "SIM PROBLEM: the SimConnect add-on is not installed for this Python."))
            return
        shown = None
        names = {"alt": "PLANE_ALTITUDE", "gs": "GROUND_VELOCITY",
                 "hdg": "PLANE_HEADING_DEGREES_TRUE", "pitch": "PLANE_PITCH_DEGREES",
                 "bank": "PLANE_BANK_DEGREES", "ground": "SIM_ON_GROUND",
                 "com1": "COM_ACTIVE_FREQUENCY:1", "sqk": "TRANSPONDER_CODE:1",
                 "com2": "COM_ACTIVE_FREQUENCY:2"}
        while not self.sim_stop.is_set():
            sm = None
            try:
                sm = open_simconnect(self.sim_stop)
                aq = AircraftRequests(sm, _time=100)
                events = {}
                last_position = time.monotonic()
                while not self.sim_stop.is_set() and not sm.quit:
                    position = {"lat": aq.get("PLANE_LATITUDE"), "lon": aq.get("PLANE_LONGITUDE")}
                    if valid_position(position):
                        last_position = time.monotonic()
                        shown = None
                        while not self.tunes.empty():
                            radio, freq = self.tunes.get()
                            if radio not in events:
                                events[radio] = sm.map_to_sim_event(
                                    f"COM{'' if radio == 1 else radio}_RADIO_SET_HZ".encode())
                            if events[radio] is not None:
                                sm.send_event(events[radio], DWORD(round(freq * 1_000_000)))
                        data = {k: aq.get(v) for k, v in names.items()}
                        found = {k: v for k, v in data.items()
                                 if v is not None and (not isinstance(v, (int, float)) or math.isfinite(v))}
                        self.q.put(("sim", dict(found, **position)))
                    else:
                        self.q.put(("nosim", None))
                        if shown != "waiting":
                            shown = "waiting"
                            self.q.put(("log", "Waiting for a flight. SimConnect will retry automatically."))
                        if time.monotonic() - last_position > 15:
                            break  # Reopen if the sim started in menus and never supplied a position.
                    self.sim_stop.wait(0.2)
            except Exception as e:
                reason = "Waiting for Flight Simulator. Automatic connection retries are active."
                if not isinstance(e, (ConnectionError, OSError)):
                    reason = f"SimConnect retrying: {type(e).__name__}: {e}"
                if reason != shown and not self.sim_stop.is_set():
                    shown = reason
                    self.q.put(("log", reason))
            finally:
                close_simconnect(sm)
                self.q.put(("nosim", None))
            self.sim_stop.wait(3)

    def net_loop(self):
        try:
            with connect(self.cfg["server"], open_timeout=8) as ws:
                ws.send(json.dumps({"type": "hello", "role": "pilot", "session": self.session,
                                    "callsign": self.cfg["callsign"], "name": self.cfg["name"],
                                    "plan": self.cfg["plan"],
                                    "aircraft": self.cfg["aircraft"], "selcal": self.cfg["selcal"], "airline": self.cfg.get("airline", "")}))
                self.q.put(("open", ws))
                for raw in ws:
                    if isinstance(raw, bytes):
                        who = self.voice.receive(raw) if self.voice else None
                        if who:
                            self.q.put(("log", f"Receiving {who}"))
                    else:
                        self.q.put(("net", json.loads(raw)))
        except Exception:
            self.q.put(("log", "Connection failed. Check your internet connection and try again."))
        self.q.put(("closed", None))

    def send(self, data):
        if self.ws:
            try:
                self.ws.send(json.dumps(data))
                return True
            except Exception:
                pass
        return False

    def tick(self):
        self.root.after(50, self.tick)  # first, so one error can't freeze the app
        while not self.q.empty():
            kind, data = self.q.get()
            if kind == "sim":
                if not self.sim_ok:
                    self.log("Connected to Microsoft Flight Simulator.")
                self.sim_ok = True
                self.sim.update(data)
            elif kind == "nosim":
                self.sim_ok = False
            elif kind == "open":
                self.ws = data
                self.b_conn.config(text="Disconnect", state="normal")
                self.log("Connected to WATN.")
            elif kind == "closed":
                self.ws = None
                self.stop_atis_audio()
                self.set_atis_list([])
                if self.traffic:
                    self.traffic.latest = []
                self.b_conn.config(text="Connect", state="normal")
                self.tree.delete(*self.tree.get_children())
                self.log("Disconnected.")
                if self.reconnect:
                    self.reconnect = False
                    self.toggle_connect()
                elif self.wanted and self.joined:
                    self.log(f"Reconnecting in {self.delay} seconds...")
                    self.b_conn.config(text="Disconnect")
                    self.retry = self.root.after(self.delay * 1000, self.reopen)
                    self.delay = min(self.delay * 2, 30)
            elif kind == "log":
                self.log(data)
            elif kind == "plan":
                if data[0] == self.plan_source():
                    if data[1].get("aircraft"):
                        self.cfg["aircraft"] = data[1]["aircraft"]
                    if data[2] and not self.ws:
                        self.cfg["callsign"] = data[2].upper()
                        self.l_call.config(text=self.cfg["callsign"])
                    self.cfg["plan"] = data[1]
                    self.save()
                    self.log("Flight plan loaded:")
                    self.show_plan()
                    self.send({"type": "plan", "plan": data[1]})
            elif kind == "net":
                self.on_net(data)
        if self.voice:
            on = bool(self.ws) and not self.capturing and self.vm.is_down(self.ptt())
            if on != self.voice.talking:
                self.voice.talk(on)
                self.l_call.config(fg="#ff4040" if on else FG,
                                   text=self.cfg["callsign"] + (" TX" if on else ""))
        com1, com2 = round(self.sim["com1"], 3), round(self.sim["com2"], 3)
        self.update_atis_audio(com1, com2)
        for widget, freq in zip(self.l_com, (com1, com2)):
            widget.config(text=f"{freq:.3f}")
        self.l_net.config(text="\u25cf Server connected" if self.ws else "\u25cf Server offline",
                          fg=GREEN if self.ws else MUTED)
        self.l_sim.config(text="\u25cf Simulator position live" if self.sim_ok else "\u25cf Waiting for simulator position",
                          fg=GREEN if self.sim_ok else YELLOW)
        key = self.vm.describe(self.ptt()) if self.voice else None
        self.l_hint.config(text=(f"Hold {key} to talk. " if key else "Voice is off. ") +
                                "Type below and press Enter to text.")
        if time.time() - getattr(self, "last_pos", 0) >= 0.25:
            self.last_pos = time.time()
            pos = ({k: self.sim[k] for k in ("lat", "lon", "alt", "gs", "hdg", "pitch", "bank", "ground", "sqk") if k in self.sim}
                   if self.sim_ok and valid_position(self.sim) else {})
            self.send({"type": "position", "freqs": [com1, com2], "pos": pos,
                       "modec": self.mode_c, "ident": time.time() < self.ident_until})

    def on_net(self, m):
        if m["type"] == "traffic":
            if self.traffic:
                self.traffic.latest = [a for a in m["list"] if a["callsign"] != self.cfg["callsign"]]
            self.set_atis_list(m.get("atis", []))
        elif m["type"] == "controllers":
            self.tree.delete(*self.tree.get_children())
            groups = {}
            for c in m["list"]:
                g = c.get("facility", "Center")
                if g not in groups:
                    groups[g] = self.tree.insert("", "end", text=g, open=True, tags="group")
                self.tree.insert(groups[g], "end", text=f"{c['callsign']} - {c['freq']:.3f}",
                                 values=(c["callsign"], c["freq"]))
        elif m["type"] == "atis":
            self.log(f"SERVER: ATIS: {m['text']}")
        elif m["type"] == "chat":
            where = "PRIVATE" if m.get("to") else f"{m['freq']:.3f}"
            self.log(f"{m['from']} ({where}): {m['text']}")
            self.root.bell()
        elif m["type"] == "server":
            self.log(f"SERVER: {m['text']}")
            if m["text"].startswith("Welcome"):
                self.joined, self.delay = True, 2

    def send_chat(self, _=None):
        s = self.entry.get().strip()
        if not s:
            return
        p = s.split(maxsplit=2)
        if p[0] in (".com1", ".com2") and len(p) == 2 and not self.sim_ok:
            try:
                self.sim[p[0][1:]] = float(p[1])
            except ValueError:
                self.log("Use a number, for example .com1 128.300")
        elif p[0] == ".web" and self.cfg["website"].startswith("http"):
            webbrowser.open(self.cfg["website"])
        else:
            msg = {"type": "chat", "text": s, "freq": round(self.sim["com1"], 3)}
            if p[0] == ".msg" and len(p) == 3:
                msg.update(to=p[1].upper(), text=p[2])
            if not self.send(msg):
                self.log("Not sent. Press Connect first.")
                return
            self.log(f"{self.cfg['callsign']}: {s}")
        self.entry.delete(0, "end")

    def pick_controller(self, _):
        values = self.tree.item(self.tree.focus(), "values")
        if values:
            self.entry.delete(0, "end")
            self.entry.insert(0, f".msg {values[0]} ")
            self.entry.focus()

    def reopen(self):
        self.retry = None
        self.b_conn.config(state="disabled")
        threading.Thread(target=self.net_loop, daemon=True).start()

    def toggle_connect(self):
        if self.retry:  # cancel a pending reconnect
            self.root.after_cancel(self.retry)
            self.retry, self.wanted = None, False
            self.b_conn.config(text="Connect")
        elif self.ws:
            self.wanted = False
            self.ws.close()
        elif self.missing():
            self.settings()
        else:
            self.wanted, self.joined, self.delay = True, False, 2
            self.reopen()

    def toggle_modec(self):
        self.mode_c = not self.mode_c
        self.b_modec.config(text="Transponder: Mode C" if self.mode_c else "Transponder: Standby",
                            bg=TEAL if self.mode_c else BTN)

    def ident(self):
        self.ident_until = time.time() + 10
        self.log("Ident sent." if self.ws else "Not connected.")

    def save(self):
        with open(CFG, "w") as f:
            json.dump(self.cfg, f)

    def plan_source(self):
        return (self.cfg.get("simbrief", ""), self.cfg.get("wid", ""))

    def fetch_simbrief(self):
        """Get the latest flight plan generated on SimBrief."""
        source, sid = self.plan_source(), self.cfg["simbrief"]
        self.log("Importing from SimBrief...")

        def work():
            try:
                key = "userid" if sid.isdigit() else "username"
                url = f"https://www.simbrief.com/api/xml.fetcher.php?{key}={urllib.parse.quote(sid)}&json=1"
                with urllib.request.urlopen(url, timeout=15) as r:
                    ofp = json.load(r)

                def get(group, name):
                    value = (ofp.get(group) or {}).get(name)
                    return value if isinstance(value, str) else ""

                plan = {"departure": get("origin", "icao_code"), "arrival": get("destination", "icao_code"),
                        "altitude": get("general", "initial_altitude"), "route": get("general", "route"),
                        "aircraft": get("aircraft", "icaocode")}
                self.q.put(("plan", (source, plan, get("atc", "callsign"))))
            except urllib.error.HTTPError as e:
                hint = "Check your SimBrief ID and that you have generated a flight." if e.code == 400 else e
                self.q.put(("log", f"SimBrief import failed. {hint}"))
            except Exception as e:
                self.q.put(("log", f"SimBrief import failed: {e}"))

        threading.Thread(target=work, daemon=True).start()

    def fetch_plan(self):
        """Ask the WATN website for the flight plan filed under this WID."""
        if self.cfg.get("simbrief"):
            return self.fetch_simbrief()
        source = self.plan_source()
        url = self.cfg["website"].rstrip("/")
        wid = self.cfg.get("wid", "")
        if not url or not wid:
            self.log("Enter your WID in Settings.")
            return
        self.log("Getting your flight plan...")

        def work():
            try:
                full = f"{url}/api/flightplan?wid={urllib.parse.quote(wid)}"
                req = urllib.request.Request(full, headers={"User-Agent": "WATNPilot"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    plan = json.load(r)
                if not isinstance(plan, dict):
                    raise ValueError("unexpected reply")
                self.q.put(("plan", (source, plan, "")))
            except Exception as e:
                self.q.put(("log", f"Could not get your flight plan: {e}"))

        threading.Thread(target=work, daemon=True).start()

    def show_plan(self):
        p = self.cfg["plan"]
        if not p:
            self.log("No flight plan loaded. File one on the website first.")
        for k, v in p.items():
            self.log(f"  {k.title()}: {v}")

    def flight_plan(self):
        self.show_plan()
        self.fetch_plan()

    def missing(self):
        return not all(self.cfg.get(k) for k in ("callsign", "aircraft", "selcal"))

    def settings(self):
        win = tk.Toplevel(self.root, bg=BG)
        win.title("Settings")
        win.grab_set()
        fields = (("simbrief", "SimBrief Pilot ID"), ("wid", "WATN ID (WID)"), ("callsign", "Callsign *"), ("aircraft", "Aircraft type *"),
                  ("selcal", "SELCAL * (AB-CD)"), ("name", "Your name"),
                  ("airline", "Airline code, e.g. EZY"), ("fsltl", "FSLTL folder"))
        boxes = {}
        for i, (key, label) in enumerate(fields):
            tk.Label(win, text=label, bg=BG, fg=FG).grid(row=i, column=0, sticky="w", padx=8, pady=3)
            boxes[key] = tk.Entry(win, width=36)
            boxes[key].insert(0, self.cfg.get(key, ""))
            boxes[key].grid(row=i, column=1, padx=8)

        row = len(fields)
        combos, chosen = {}, [self.ptt()]
        if self.voice:
            for key, label, kind in (("mic", "Microphone", "input"), ("speaker", "Speaker", "output")):
                tk.Label(win, text=label, bg=BG, fg=FG).grid(row=row, column=0, sticky="w", padx=8, pady=3)
                combos[key] = ttk.Combobox(win, width=33, state="readonly", values=list(self.vm.devices(kind)))
                combos[key].set(self.cfg.get(key, ""))
                combos[key].grid(row=row, column=1, padx=8)
                row += 1

            def capture(left=100):
                if not win.winfo_exists():
                    self.capturing = False
                    return
                found = self.vm.pressed()
                new = [p for p in found if p not in held]
                if new or left == 0:
                    chosen[0] = new[0] if new else chosen[0]
                    self.capturing = False
                    b_ptt.config(text=self.vm.describe(chosen[0]))
                else:
                    win.after(50, capture, left - 1)

            held = []

            def start_capture():
                if self.capturing:
                    return
                self.capturing = True
                b_ptt.config(text="Press a key or button...")

                def begin():
                    held[:] = self.vm.pressed()  # ignore switches that are already on
                    capture()

                win.after(300, begin)

            tk.Label(win, text="Push to talk", bg=BG, fg=FG).grid(row=row, column=0, sticky="w", padx=8)
            b_ptt = tk.Button(win, text=self.vm.describe(chosen[0]), width=30, command=start_capture)
            b_ptt.grid(row=row, column=1, padx=8, pady=3)
            row += 1

        def ok():
            v = {k: e.get().strip() for k, e in boxes.items()}
            v["callsign"] = v["callsign"].upper()
            v["aircraft"] = v["aircraft"].upper()
            code = v["selcal"].upper().replace("-", "")
            if not v["callsign"] or not v["aircraft"]:
                messagebox.showerror("Settings", "Enter a callsign and aircraft type.", parent=win)
                return
            if not (re.fullmatch("[A-HJ-MP-Z1-9]{4}", code) and len(set(code)) == 4):
                messagebox.showerror("Settings", "SELCAL needs 4 different characters, like AB-CD. "
                                     "I, N, O and 0 are not used.", parent=win)
                return
            v["selcal"] = f"{code[:2]}-{code[2:]}"
            if (v["simbrief"], v["wid"]) != self.plan_source():
                self.cfg["plan"] = {}
            self.capturing = False
            v.update({k: c.get() for k, c in combos.items()}, ptt=chosen[0])
            sent = ("callsign", "aircraft", "selcal", "name", "airline")  # sent on connect
            changed = any(v[k] != self.cfg.get(k, "") for k in sent)
            self.cfg.update(v)
            self.l_call.config(text=v["callsign"])
            self.save()
            win.destroy()
            self.start_traffic()
            self.start_voice()
            self.fetch_plan()
            if self.ws and changed:
                self.log("Reconnecting with your new settings...")
                self.reconnect = True
                self.ws.close()

        tk.Button(win, text="Save", command=ok).grid(row=row, column=1, sticky="e", padx=8, pady=8)

    def close(self):
        self.sim_stop.set()
        self.stop_atis_audio()
        if self.volume_save is not None:
            self.root.after_cancel(self.volume_save)
            self.save_volume()
        if self.ws:
            self.ws.close()
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    App(root)
    root.mainloop()
