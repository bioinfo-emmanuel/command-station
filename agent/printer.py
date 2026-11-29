#!/usr/bin/env python3
"""
Command Station printer agent for the Bambu Lab A1 Mini.

Listens to the printer on your home network (LAN mode, MQTT over TLS) and sends a small
status summary to your own Google Apps Script every INTERVAL seconds. It never talks to
Bambu's cloud and it does not control the printer: it only reads status.

Needs: Python 3 and one package: pip install paho-mqtt
Setup: see agent/README.md. The printer's access code lives only in agent/printer.json on this computer.
"""
import json
import ssl
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "config.json"        # shared with camera.py: endpoint + token
PCONFIG = HERE / "printer.json"      # printer ip, serial, access code (private)
STATE = HERE / "printer_state.json"  # finished jobs, so the card can show "last job" and "prints today"
LOG = HERE / "printer.log"
MIN_INTERVAL = 10


def log(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {msg}"
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        if LOG.exists() and LOG.stat().st_size > 200_000:
            LOG.write_text("")
        with LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_config():
    try:
        shared = json.loads(CONFIG.read_text(encoding="utf-8"))
    except FileNotFoundError:
        sys.exit(f"Missing {CONFIG}. Set up the camera agent first (it holds your endpoint and token).")
    try:
        cfg = json.loads(PCONFIG.read_text(encoding="utf-8"))
    except FileNotFoundError:
        sys.exit(f"Missing {PCONFIG}. Copy agent/printer.example.json to agent/printer.json and fill it in.")
    for key in ("ip", "serial", "access_code"):
        if not cfg.get(key) or "PASTE" in str(cfg[key]):
            sys.exit(f"printer.json: please fill in '{key}'.")
    cfg["endpoint"] = shared.get("endpoint", "")
    cfg["token"] = shared.get("token", "")
    if not cfg["endpoint"] or "PASTE" in cfg["endpoint"] or not cfg["token"] or "PASTE" in cfg["token"]:
        sys.exit("config.json: 'endpoint' and 'token' must be filled in.")
    cfg["interval"] = max(MIN_INTERVAL, int(cfg.get("interval", 30)))
    return cfg


# ---------- turning the printer's raw report into the small summary the dashboard shows ----------
def num(v, default=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def job_name(p):
    name = str(p.get("subtask_name") or "").strip()
    if not name:
        name = Path(str(p.get("gcode_file") or "").replace("\\", "/")).name
    for ext in (".gcode.3mf", ".3mf", ".gcode"):
        if name.lower().endswith(ext):
            name = name[: -len(ext)]
    return name[:80]


def summarize(p):
    """p: the merged 'print' object from the printer. Returns the summary dict sent to the dashboard."""
    raw = str(p.get("gcode_state") or "").upper()
    pct = int(num(p.get("mc_percent"), 0))
    layer = int(num(p.get("layer_num"), 0))
    state = {"RUNNING": "printing", "PAUSE": "paused", "FINISH": "finished", "FAILED": "failed", "PREPARE": "preparing", "IDLE": "idle"}.get(raw, "idle")
    if state == "printing" and layer == 0 and pct == 0:
        state = "preparing"
    fan = num(p.get("cooling_fan_speed"))
    return {
        "state": state,
        "file": job_name(p),
        "pct": max(0, min(100, pct)),
        "remainMin": int(num(p.get("mc_remaining_time"), 0)),
        "layer": layer,
        "layers": int(num(p.get("total_layer_num"), 0)),
        "nozzle": round(num(p.get("nozzle_temper"), 0)),
        "nozzleTarget": round(num(p.get("nozzle_target_temper"), 0)),
        "bed": round(num(p.get("bed_temper"), 0)),
        "bedTarget": round(num(p.get("bed_target_temper"), 0)),
        "fan": None if fan is None else round(fan / 15 * 100),  # the printer reports 0 to 15
        "error": int(num(p.get("print_error"), 0)),
    }


class History:
    """Remembers finished jobs across restarts: last job length and prints today."""

    def __init__(self):
        try:
            self.d = json.loads(STATE.read_text(encoding="utf-8"))
        except Exception:
            self.d = {}
        self.d.setdefault("jobs", [])
        self.started = None

    def save(self):
        try:
            STATE.write_text(json.dumps(self.d), encoding="utf-8")
        except Exception:
            pass

    def update(self, prev, cur):
        """Call whenever the state may have changed."""
        now = time.time()
        if cur["state"] in ("printing", "preparing") and self.started is None:
            self.started = now
        if prev in ("printing", "preparing", "paused") and cur["state"] == "finished":
            began = self.started or now
            self.d["jobs"].append({"file": cur["file"], "end": now, "minutes": max(1, round((now - began) / 60))})
            self.d["jobs"] = self.d["jobs"][-50:]
            self.save()
        if cur["state"] in ("finished", "idle", "failed"):
            self.started = None

    def extra(self):
        today = datetime.now().date()
        jobs = self.d["jobs"]
        n_today = sum(1 for j in jobs if datetime.fromtimestamp(j["end"]).date() == today)
        last = jobs[-1] if jobs else None
        return {
            "printsToday": n_today,
            "last": None if not last else {"file": last["file"], "minutes": last["minutes"], "end": datetime.fromtimestamp(last["end"]).astimezone().isoformat(timespec="seconds")},
        }


# ---------- sending ----------
def send(cfg, payload):
    url = cfg["endpoint"] + ("&" if "?" in cfg["endpoint"] else "?") + urllib.parse.urlencode({"action": "printer", "token": cfg["token"]})
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "text/plain;charset=utf-8"}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        out = json.loads(resp.read().decode("utf-8", "replace") or "{}")
    if out.get("error"):
        raise RuntimeError(f"endpoint said: {out['error']}")


# ---------- MQTT ----------
class Printer:
    def __init__(self, cfg):
        import paho.mqtt.client as mqtt
        self.cfg = cfg
        self.print = {}
        self.lock = threading.Lock()
        self.last_msg = 0.0
        self.connected = False
        self.stopping = False
        self.topic_report = f"device/{cfg['serial']}/report"
        self.topic_req = f"device/{cfg['serial']}/request"
        try:
            self.c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"command-station-{int(time.time())}")
        except AttributeError:  # paho 1.x
            self.c = mqtt.Client(client_id=f"command-station-{int(time.time())}")
        self.c.username_pw_set("bblp", cfg["access_code"])
        self.c.tls_set(cert_reqs=ssl.CERT_NONE)  # the printer uses its own certificate
        self.c.tls_insecure_set(True)
        self.c.on_connect = self.on_connect
        self.c.on_disconnect = self.on_disconnect
        self.c.on_message = self.on_message
        self.c.reconnect_delay_set(min_delay=2, max_delay=60)

    def on_connect(self, client, userdata, *args):
        rc = args[1] if len(args) >= 2 and not isinstance(args[1], dict) else (args[0] if args else 0)
        code = getattr(rc, "value", rc)
        if code != 0:
            log(f"printer refused the connection (code {code}); check the access code and that LAN mode is on")
            return
        self.connected = True
        log("connected to the printer")
        client.subscribe(self.topic_report)
        self.ask_full()

    def on_disconnect(self, client, userdata, *args):
        self.connected = False
        if not self.stopping:
            log("lost the connection to the printer, retrying")

    def ask_full(self):
        # incremental reports only carry what changed, so ask for everything now and then
        self.c.publish(self.topic_req, json.dumps({"pushing": {"sequence_id": "0", "command": "pushall"}}))

    def on_message(self, client, userdata, msg):
        try:
            data = json.loads(msg.payload.decode("utf-8", "replace"))
        except ValueError:
            return
        p = data.get("print")
        if isinstance(p, dict):
            with self.lock:
                self.print.update(p)
                self.last_msg = time.time()

    def snapshot(self):
        with self.lock:
            return dict(self.print), self.last_msg

    def start(self):
        self.c.connect_async(self.cfg["ip"], int(self.cfg.get("port", 8883)), keepalive=30)
        self.c.loop_start()

    def stop(self):
        self.stopping = True
        self.c.loop_stop()
        try:
            self.c.disconnect()
        except Exception:
            pass


def build(p, hist):
    s = summarize(p)
    s.update(hist.extra())
    s["sentAt"] = datetime.now().astimezone().isoformat(timespec="seconds")
    return s


def main():
    cfg = load_config()
    show = "--show" in sys.argv
    once = "--once" in sys.argv or show
    try:
        pr = Printer(cfg)
    except ImportError:
        sys.exit("Missing package. Run:  pip install paho-mqtt")
    pr.start()
    hist = History()
    if once:
        for _ in range(40):
            time.sleep(0.5)
            p, t = pr.snapshot()
            if t and p.get("gcode_state"):
                break
        else:
            pr.stop()
            sys.exit("failed: the printer did not answer in 20 seconds. Check the IP address, that LAN mode is on, and the access code.")
        payload = build(p, hist)
        pr.stop()
        if show:
            print(json.dumps(payload, indent=2))
            return
        try:
            send(cfg, payload)
        except Exception as e:
            sys.exit(f"failed: {e}")
        log(f"sent printer status ({payload['state']})")
        return

    log(f"started, every {cfg['interval']} s")
    prev, fails, next_full = "idle", 0, time.time() + 300
    while True:
        time.sleep(cfg["interval"])
        p, t = pr.snapshot()
        if time.time() > next_full and pr.connected:
            pr.ask_full()
            next_full = time.time() + 300
        if not t or time.time() - t > 180:
            log("no data from the printer (is it on?)")
            continue
        payload = build(p, hist)
        hist.update(prev, payload)
        prev = payload["state"]
        payload.update(hist.extra())
        try:
            send(cfg, payload)
            fails = 0
        except Exception as e:
            fails += 1
            log(f"send failed ({fails}): {e}")


if __name__ == "__main__":
    main()
