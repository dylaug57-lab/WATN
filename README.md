[README.md](https://github.com/user-attachments/files/36895791/README.md)
# WATN Pilot Client

## Test it on your PC (Windows)
1. Install Python 3 from python.org (tick "Add to PATH").
2. In the folder with these files, run: `pip install SimConnect "websockets>=13"`
3. Run `python watn_server.py` and leave it open.
4. Start Microsoft Flight Simulator and load a flight.
5. Run `python watn_pilot.py` and press **Connect**.
6. Open `atc.html` in a browser, choose a callsign and frequency, and connect. Tune COM1 to that frequency to talk.

Without the sim running, type `.com1 124.300` to tune manually.

## Commands
- Plain text: sends on COM1
- `.msg CALLSIGN text`: private message (or double-click a controller)
- `.web`: opens your website (set its URL in Settings)

## Put it on your website
- Upload `atc.html` as a page on WATN.
- Run `watn_server.py` on a host that can run Python all the time. Basic web hosting often can't.
- An https website needs a `wss://` server address, so put the server behind HTTPS (your host or a reverse proxy).
- Enter that address in the client's Settings and in `atc.html`.

## Make an .exe to share
`pip install pyinstaller`, then
`pyinstaller --onefile --windowed --collect-all SimConnect watn_pilot.py`
