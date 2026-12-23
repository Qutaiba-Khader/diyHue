import urllib3
urllib3.disable_warnings()
from time import sleep
import logManager
import configManager
import requests
import socket, json, uuid, select
import os
import io
import base64
import binascii
import ssl
import urllib.request
from subprocess import Popen, PIPE, run as _run_process
from datetime import datetime, timezone
from functions.colors import convert_rgb_xy, convert_xy
from functions.entertainment import apply_stop_preference, snapshot_lights
from HueObjects import StreamEvent
from lights.protocols import hue as hue_protocol
from services import entertainment_stream
import paho.mqtt.publish as publish
import time
import math
import threading as _threading
logging = logManager.logger.get_logger(__name__)

# macOS ships LibreSSL which lacks PSK support. Use Homebrew's OpenSSL if available.
_OPENSSL_BIN = "openssl"
for _candidate in ["/opt/homebrew/opt/openssl/bin/openssl", "/usr/local/opt/openssl/bin/openssl"]:
    if os.path.isfile(_candidate):
        _OPENSSL_BIN = _candidate
        break
bridgeConfig = configManager.bridgeConfig.yaml_config

# Cipher list for the DTLS entertainment server. The HDMI Sync Box
# negotiates PSK-AES128-CBC-SHA (0x00A8) and never starts the handshake
# without CBC in the list, so it is offered first; the GCM/CCM entries stay
# for clients that prefer them. The list is configurable through
# config.entertainment.ciphers for installations with other clients.
DEFAULT_ENTERTAINMENT_CIPHERS = (
    "PSK-AES128-CBC-SHA:"
    "PSK-AES128-GCM-SHA256:"
    "PSK-AES128-CCM8:"
    "PSK-AES128-CCM:"
    "@SECLEVEL=0"
)


def entertainment_ciphers(config=None):
    """Return the cipher list for the DTLS entertainment server.

    The list comes from config.entertainment.ciphers so it can be adapted
    to the clients in an installation. An installation without that block
    keeps the default list.
    """
    if config is None:
        config = bridgeConfig.get("config") or {}
    block = config.get("entertainment") or {}
    ciphers = block.get("ciphers")
    if isinstance(ciphers, str) and ciphers.strip():
        return ciphers.strip()
    return DEFAULT_ENTERTAINMENT_CIPHERS

cieTolerance = 0.03 # new frames will be ignored if the color  change is smaller than this values
briTolerange = 16 # new frames will be ignored if the brightness change is smaller than this values
mqttMinInterval = 0.125 # default min. seconds between two MQTT commands per light (8/s); override via config.entertainment.mqttMinInterval
lastAppliedFrame = {}
YeelightConnections = {}
NO_DATA_TIMEOUT = 10.0     # s without a frame once streaming started: end the stream (like a real bridge)
HANDSHAKE_TIMEOUT = 20.0   # s without a first frame after the start
_OWN_PROCS = []            # openssl s_server processes started by this bridge (only these are killed)

_NO_CA_ARGS = None


def _no_ca_args():
    """Options that skip loading the system CA store in s_server.

    PSK sessions never verify certificates, but s_server still parses every
    system CA at startup, which takes ~370 ms on a Raspberry Pi 3 and delays
    the first frame of every stream. -no-CAfile/-no-CApath exist since
    OpenSSL 1.1.0, -no-CAstore since 3.0.
    """
    global _NO_CA_ARGS
    if _NO_CA_ARGS is None:
        args = []
        try:
            out = _run_process([_OPENSSL_BIN, "version"], capture_output=True, text=True, timeout=2).stdout
            if not out.startswith("OpenSSL "):   # e.g. LibreSSL has none of these options
                raise ValueError(out)
            major_minor = out.split()[1].split(".")[:2]
            version = tuple(int(x) for x in major_minor)
            if version >= (1, 1):
                args = ["-no-CAfile", "-no-CApath"]
            if version >= (3, 0):
                args.append("-no-CAstore")
        except Exception:
            args = []
        _NO_CA_ARGS = args
    return list(_NO_CA_ARGS)


def _accept_address(port=2100):
    """Return the s_server -accept value, limited to --bind-ip when one is set.

    OpenSSL accepts "host:port" here; a bare port listens on every interface.
    """
    runtime_config = getattr(configManager, "runtimeConfig", None)
    bind_ip = getattr(runtime_config, "arg", {}).get("BIND_IP", "")
    if bind_ip and bind_ip != "0.0.0.0":
        return f"{bind_ip}:{port}"
    return str(port)

def _psk_value(key):
    """Return the PSK in the hex form that OpenSSL expects.

    OpenSSL only accepts a PSK as hex digits. A client key is usually already
    hex, but a key that arrived base64url encoded (the HDMI Sync Box sends
    one) has to be decoded first.
    """
    if not key:
        return ""
    if all(c in "0123456789abcdefABCDEF" for c in key) and len(key) % 2 == 0:
        return key
    try:
        decoded = base64.urlsafe_b64decode(key + "=" * (-len(key) % 4))
        return binascii.hexlify(decoded).decode()
    except Exception:
        return binascii.hexlify(key.encode()).decode()


def _entertainment_credentials(config, user):
    """Return (psk, identity) for the DTLS entertainment server.

    Clients the Hue app pairs directly (the HDMI Sync Box) present the
    entertainment credentials, not the API user. ``config.entertainment``
    supplies them when the block is present; otherwise the API user is used,
    which keeps installations without that block unchanged.
    """
    ent = (config or {}).get("entertainment") or {}
    psk = _psk_value(ent.get("client_key") or user.client_key or user.username)
    identity = ent.get("identity") or user.username
    return psk, identity

_SYNCBOX_CONFIG = "/opt/hue-emulator/config/huesyncbox.json"
_syncbox_background = {"checked": 0.0, "enabled": False}


def syncbox_background_lighting():
    """Whether the Sync Box has background lighting on for the current mode.

    A black frame normally switches the lights off. With background lighting
    enabled the lamps stay on instead. Read from the Sync Box local API and
    cached briefly (the box accepts only a few connections).
    """
    now = time.monotonic()
    if now - _syncbox_background["checked"] < 2:
        return _syncbox_background["enabled"]
    _syncbox_background["checked"] = now
    try:
        with open(_SYNCBOX_CONFIG) as fh:
            box = json.load(fh)
        req = urllib.request.Request(
            "https://%s/api/v1/execution" % box["host"],
            headers={"Authorization": "Bearer " + box["token"]})
        with urllib.request.urlopen(
                req, timeout=2, context=ssl._create_unverified_context()) as resp:
            data = json.loads(resp.read().decode())
        mode = data.get("mode")
        block = data.get(mode) if mode in ("video", "game") else data.get("video")
        _syncbox_background["enabled"] = bool((block or {}).get("backgroundLighting"))
    except Exception:
        _syncbox_background["enabled"] = False
    return _syncbox_background["enabled"]


def skipSimilarFrames(light, color, brightness):
    if light not in lastAppliedFrame: # check if light exist in dictionary
        lastAppliedFrame[light] = {"xy": [0,0], "bri": 0}

    if lastAppliedFrame[light]["xy"][0] + cieTolerance < color[0] or color[0] < lastAppliedFrame[light]["xy"][0] - cieTolerance:
        lastAppliedFrame[light]["xy"] = color
        return 2
    if lastAppliedFrame[light]["xy"][1] + cieTolerance < color[1] or color[1] < lastAppliedFrame[light]["xy"][1] - cieTolerance:
        lastAppliedFrame[light]["xy"] = color
        return 2
    if lastAppliedFrame[light]["bri"] + briTolerange < brightness or brightness < lastAppliedFrame[light]["bri"] - briTolerange:
        lastAppliedFrame[light]["bri"] = brightness
        return 1
    return 0

def updateNonUdpLight(light):
    """Send the latest entertainment frame to a light that has no streaming protocol.

    A black frame only sets light.state["on"] to False and leaves xy/bri as they
    were, so comparing xy/bri alone never sent anything and the light stayed on.
    Track the on state that was last sent as well.
    """
    last = lastAppliedFrame.setdefault(light.id_v1, {"xy": [0, 0], "bri": 0})
    if not light.state["on"]:
        if last.get("on", True):
            light.setV1State({"on": False, "transitiontime": 3})
            last["on"] = False
        return
    if last.get("on") is False:
        light.setV1State({"on": True, "bri": light.state["bri"], "xy": light.state["xy"], "transitiontime": 3})
        last.update({"on": True, "bri": light.state["bri"], "xy": light.state["xy"]})
        return
    operation = skipSimilarFrames(light.id_v1, light.state["xy"], light.state["bri"])
    if operation == 1:
        light.setV1State({"bri": light.state["bri"], "transitiontime": 3})
    elif operation == 2:
        light.setV1State({"xy": light.state["xy"], "transitiontime": 3})

def getObject(v2uuid):
    for key, obj in bridgeConfig["lights"].items():
        if str(uuid.uuid5(uuid.NAMESPACE_URL, obj.id_v2 + 'entertainment')) == v2uuid:
            return obj
    logging.info("element not found!")
    return False

def findGradientStrip(group):
    for light in group.lights:
        if light().modelid in ["LCX001", "LCX002", "LCX003", "915005987201", "LCX004"]:
            return light()
    return "not found"

def get_hue_entertainment_group(light, groupname):
    group = hue_protocol.bridge_request("get", light.protocol_cfg["ip"], "/api/" + light.protocol_cfg["hueUser"] + "/groups/")
    #logging.debug("Returned Groups: " + group.text)
    groups = json.loads(group.text)
    out = -1
    for i, grp in groups.items():
        #logging.debug("Group "  + i + " has Name " + grp["name"] + " and type " + grp["type"])
        if (grp["name"] == groupname) and (grp["type"] == "Entertainment") and (light.protocol_cfg["id"] in grp["lights"]):
            out = i
            logging.debug("Found Corresponding entertainment group with id " + out + " for light " + light.name)
    return int(out)


def _find_v2_area(v2, hue_group, name):
    """The real bridge's v2 entertainment configuration of a v1 group (by id, else by name), or None."""
    areas = (v2 or {}).get("areas", [])
    return (next((a for a in areas if a.get("id_v1") == "/groups/" + str(hue_group)), None)
            or next((a for a in areas if a.get("metadata", {}).get("name") == name), None))


def plan_hue_forward(group, relayout=True, log=None):
    """Re-read the real Hue bridge for a new stream of this area.

    relayout=False (a retry while the stream runs, _LateHueForward): only finds
    the real area; models and channels of the mirrored lights stay as they are,
    because the client already streams to the channels it was given.

    Mirrored lights (protocol hue) get the model the real bridge reports now,
    and a light with several channels in the real area gets the same channels
    here, at the real positions. Returns None when nothing is forwarded, else
    {"ip", "group": real v1 group id, "lights": [real light ids in it], "v2"}.
    """
    mirrors = [ref() for ref in group.lights if ref() is not None and ref().protocol == "hue"]
    bridge = bridgeConfig["config"].get("hue") or {}
    if not mirrors or not bridge.get("ip") or not bridge.get("hueUser"):
        return None
    ip, user = bridge["ip"], bridge["hueUser"]
    log = log or logging.info
    try:
        v2 = hue_protocol.read_v2(ip, user)
        if relayout and hue_protocol.refresh_mirrors(mirrors, ip, user, v2):
            configManager.bridgeConfig.mark_dirty("lights")
            for light in mirrors:
                light.genStreamEvent(light.getV2Api())
        real_groups = hue_protocol.bridge_request("get", ip, "/api/" + user + "/groups").json()
        if not isinstance(real_groups, dict):  # an error list, e.g. unknown user
            raise ValueError(real_groups)
    except Exception as e:
        log("hue forward: off, real bridge %s cannot be read: %s", ip, e)
        return None
    ids = {str(light.protocol_cfg["id"]) for light in mirrors}
    hue_group = next((gid for gid, grp in real_groups.items() if isinstance(grp, dict) and grp.get("name") == group.name
                      and grp.get("type") == "Entertainment" and ids & set(grp.get("lights", []))), None)
    if hue_group is None:
        log("hue forward: off, the real bridge has no entertainment area named %s with these lights", group.name)
        return None
    area = _find_v2_area(v2, hue_group, group.name)
    if area is not None and relayout:
        positions = hue_protocol.area_layout(area, v2["ent2light"])[1]
        changed = False
        for light in mirrors:
            current = group.locations.get(light) or [{"x": 0, "y": 0, "z": 0}]
            real = positions.get(int(light.protocol_cfg["id"]), [])
            wanted = real if len(real) > 1 else current[:1]
            if wanted != current:
                group.locations[light] = [dict(position) for position in wanted]
                changed = True
        if changed:
            configManager.bridgeConfig.mark_dirty("groups")
            group.update_attr({})  # tell the clients about the new channels
    return {"ip": ip, "group": int(hue_group), "v2": v2,
            "lights": [int(i) for i in ids & set(real_groups[hue_group].get("lights", []))]}

YeelightConnections = {}

# local patch 2026-12-12: the latest frame from the client as it arrived (16-bit per colour), twice a second,
# to /run/diyhue-lastframe.json - to see exactly what the Sync Box sends (brightness, colours). Read-only diagnostics.
_raw_last = [0.0]
# local patch 2026-12-19 (the hue-strips page's "Measure the Philips lights"): hue-strips makes this file while the
# switch is on. Looked at five times a second here, never on a frame; the frame path reads only _measure[0].
MEASURE_FLAG = "/run/hue-strips-measure"
_measure = [False]

def _raw_tap(now, colorspace, entries, v2_channels, who=None):
    if now - _raw_last[0] < 0.2:   # 2026-12-13: five a second (was two), hue-strips follows the TV's level from it
        return
    _raw_last[0] = now
    _measure[0] = os.path.exists(MEASURE_FLAG)
    try:
        out = []
        for cid, c1, c2, c3 in entries:
            ref = v2_channels.get(cid)
            name = ref["light"].name if ref else "?"
            out.append({"ch": cid, "light": name, "seg": ref["lightNr"] if ref else None, "raw16": [c1, c2, c3]})
        tmp = "/run/diyhue-lastframe.json.tmp"
        with open(tmp, "w") as f:
            d = {"time": time.strftime("%H:%M:%S"), "colorspace": "rgb" if colorspace == entertainment_stream.COLORSPACE_RGB else "xyb", "channels": out}
            if who:   # 2026-12-19: who streams, into which area, and the frames counted so far (group, user, stats)
                group, user, stats = who
                d.update({"t": time.time(), "area": group.name, "owner": getattr(user, "name", None) or getattr(user, "username", ""),
                          "ip": getattr(group, "_stream_from", None), "frames": stats.frames})
            json.dump(d, f)
        os.replace(tmp, "/run/diyhue-lastframe.json")
    except Exception:
        pass

class _LateHueForward:
    """local patch 2026-12-13: the real bridge could not be read when the stream started (off, rebooting, no
    network), so there is no relay yet. The mirrored lights used to fall to the REST path: blocking requests
    (3 s timeout, https then http) inside the frame loop for the whole stream, so every other light stuttered,
    and nothing ever tried the bridge again. Now the frame loop calls poll() on every frame: it never blocks,
    tries the bridge again in its own thread (every 5 s, every 30 s after a minute) and hands over the relay
    once the bridge's area was found. The relay then keeps itself connected (HueConnection.send)."""
    FAST_S, SLOW_S, FAST_TRIES = 5.0, 30.0, 12

    def __init__(self, group, session, src_pos, chan_pos, chan_colours):
        self._group, self._session = group, session
        self._srcPos, self._chanPos, self._chanColours = src_pos, chan_pos, chan_colours
        self._lock = _threading.Lock()
        self._busy, self._stopped, self._ready = False, False, None
        self._retry_at, self._tries = time.monotonic(), 0

    def poll(self, now=None):
        """-> (relay, real group id, real light ids) once, when the bridge was found; else None. Never blocks."""
        if self._ready is not None:
            ready, self._ready = self._ready, None
            return ready
        now = time.monotonic() if now is None else now
        wait = self.FAST_S if self._tries < self.FAST_TRIES else self.SLOW_S
        if self._busy or self._stopped or now - self._retry_at < wait:
            return None
        self._busy, self._retry_at, self._tries = True, now, self._tries + 1
        try:
            _threading.Thread(target=self._run, daemon=True).start()
        except Exception:
            self._busy = False
        return None

    def stop(self):
        """The stream ended: no new relay after this."""
        with self._lock:
            self._stopped = True

    def _run(self):
        try:
            plan = plan_hue_forward(self._group, relayout=False, log=logging.debug)
            if plan is None:
                return
            lights = {light_id: [] for light_id in plan["lights"]}
            h = HueConnection(plan["ip"])
            h._srcPos, h._v2, h._areaName = self._srcPos, plan["v2"], self._group.name
            h._chanPos, h._chanColours = self._chanPos, self._chanColours
            with self._lock:   # either the stream's end sees this relay (and closes it), or it is never opened
                if self._stopped:
                    return
                self._session["hue"] = h
                self._group.stream["_hue"] = h
            logging.info("hue forward to %s: the bridge answers now, connecting", plan["ip"])
            h.connect(plan["group"], lights)
            if h._stop:   # the stream ended while connecting: leave nothing behind
                h.disconnect()
                h.kill()
                return
            self._ready = (h, plan["group"], lights)
        except Exception as e:
            logging.info("hue forward: retry failed: %s", e)
        finally:
            self._busy = False


class _HueRestWorker:
    """local patch 2026-12-13: a mirrored light that is NOT in the real bridge's entertainment area cannot ride the
    DTLS relay. It used to get blocking REST requests inside the frame loop; dropping them left it dark. Now the
    frame loop only leaves the light's newest state here (put: one pending value per light, the newest wins, never
    waits) and this thread sends it: at most one request per light every MIN_GAP_S, short timeouts, unchanged
    values skipped, and a bridge that does not answer is left alone for BACKOFF_S."""
    MIN_GAP_S, BACKOFF_S, TIMEOUT, TICK_S, JOIN_S = 0.22, 5.0, (0.5, 1.0), 0.02, 2.0

    def __init__(self):
        self._pending, self._sent, self._tried_at, self._down_until = {}, {}, {}, {}
        self._lock = _threading.Lock()
        self._stopped, self._thread = False, None
        self.requests = 0

    def put(self, light):
        """Frame loop: the light's state of this frame. Never waits (the lock is only held for a dict operation)."""
        state = light.state
        value = (light, bool(state.get("on")), state.get("bri"), list(state.get("xy") or []))
        with self._lock:
            if self._stopped:
                return
            self._pending[light.id_v1] = value
            if self._thread is None:
                self._thread = _threading.Thread(target=self._loop, daemon=True)
                self._thread.start()

    def stop(self):
        """The stream ended. Nothing waits any more, and the thread is given JOIN_S to finish a request that is on
        its way: without that, a late answer landed after the after-stream preference ("off") and turned the light
        on again in the stream's colour. Call before the preference is applied."""
        with self._lock:
            self._stopped = True
            self._pending.clear()
            thread = self._thread
        if thread is not None and thread is not _threading.current_thread() and hasattr(thread, "join"):
            thread.join(self.JOIN_S)

    def _loop(self):
        while not self._stopped:
            try:
                self.step(time.monotonic())
            except Exception as e:
                logging.debug("hue rest worker: %s", e)
            time.sleep(self.TICK_S)

    def _take(self, key, now):
        """The light's waiting value when it is due, taken and removed in one step (a newer value written by the
        frame loop meanwhile stays for the next round), else None."""
        with self._lock:
            item = self._pending.get(key)
            if item is None or self._stopped or now - self._tried_at.get(key, -1e9) < self.MIN_GAP_S \
                    or now < self._down_until.get(item[0].protocol_cfg.get("ip"), 0.0):
                return None
            del self._pending[key]
            return item

    def step(self, now):
        """Send what is due. -> the number of requests made."""
        made = 0
        for key in list(self._pending):
            item = self._take(key, now)
            if item is None:
                continue
            light, on, bri, xy = item
            ip = light.protocol_cfg.get("ip")
            body = {"on": False} if not on else {"on": True, "bri": max(1, min(254, int(bri or 1))), "xy": xy}
            if not on or len(xy) != 2:
                body.pop("xy", None)
            if body == self._sent.get(key):
                continue
            self._tried_at[key] = now
            if self._stopped:   # the stream ended since the value was taken: no request after the stop
                break
            try:
                made += 1
                self.requests += 1
                hue_protocol.bridge_request("put", ip, "/api/" + light.protocol_cfg["hueUser"] + "/lights/"
                                            + str(light.protocol_cfg["id"]) + "/state",
                                            json=dict(body, transitiontime=2), timeout=self.TIMEOUT)
                self._sent[key] = body
            except Exception as e:
                self._down_until[ip] = now + self.BACKOFF_S
                logging.debug("hue rest worker: %s does not answer (%s)", ip, e)
        return made


def finish_entertainment(group, proc, hue_connection, snapshots):
    """Release this worker's stream, then apply the area's saved preference."""
    if proc is not None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    if hue_connection is not None:
        hue_connection._stop = True   # local patch 2026-12-12: no reconnect to the real bridge after the stream's end
    # An old worker must not restore over a replacement stream.
    # Snapshots stay in the worker; they are not stored on group.stream.
    if (bridgeConfig["groups"].get(group.id_v1) is not group
            or group.stream.get("_proc") is not proc):
        if hue_connection is not None:
            hue_connection.kill()   # local patch 2026-12-12: only its own s_client (it ignores EOF and stayed for good)
        return
    if hue_connection is not None:
        try:
            hue_connection.disconnect()
        except Exception:
            logging.exception("Could not disconnect the Hue entertainment relay")
    lights = []
    for light_ref in list(group.lights):
        light = light_ref()
        if light is not None:
            lights.append(light)
    # getV2Api assumes that the first light reference is still alive.
    group.lights = [ref for ref in group.lights if ref() is not None]
    for ip in {light.protocol_cfg["ip"] for light in lights
               if light.protocol == "yeelight"}:
        try:
            disableMusic(ip)
        except Exception:
            logging.exception("Could not release Yeelight music mode for %s", ip)
    for light in lights:
        light.state["mode"] = "homeautomation"
        lastAppliedFrame.pop(light.id_v1, None)
    try:
        apply_stop_preference(group, bridgeConfig, snapshots)
    except Exception:
        logging.exception("Could not apply after-streaming preference for %s", group.name)
    finally:
        group.stream.pop("_hue", None)
        group.stream.pop("_proc", None)
        group.state = group.update_state()
        group.action["on"] = group.state["any_on"]
        group.update_attr({"stream": {"active": False, "owner": None}})
        for light in lights:
            try:
                light.genStreamEvent(light.getV2Api())
            except Exception:
                logging.exception("Could not advertise restored light %s", light.id_v1)
        StreamEvent({
            "creationtime": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "data": [group.getV2GroupedLight()],
            "id": str(uuid.uuid4()),
            "type": "update",
        })

def entertainmentService(group, user):
    snapshots = snapshot_lights(group)
    session = {"proc": None, "hue": None}
    try:
        _entertainmentService(group, user, session)
    except Exception as e:
        logging.error("Entertainment Service error, stopping server and clearing state: %s", e, exc_info=True)
    finally:
        _signal_ready(group)
        finish_entertainment(group, session["proc"], session["hue"], snapshots)
    logging.info("Entertainment service stopped")

def _entertainmentService(group, user, session):
    logging.debug("User: " + user.username)
    bridgeConfig["groups"][group.id_v1].stream["owner"] = user.username
    bridgeConfig["groups"][group.id_v1].state = {"all_on": True, "any_on": True}

    # Bind UDP 2100 immediately. The TV sends DTLS ClientHello right after
    # stream active=True; delaying listen drops the handshake.
    # Only servers started by this bridge are stopped: a pattern match on the
    # command line also hit servers of other programs or of a second bridge
    # bound to another --bind-ip. No -naccept: when the client reconnects
    # during the same stream, s_server accepts the new session; a dead stream
    # ends through NO_DATA_TIMEOUT.
    for old in list(_OWN_PROCS):
        if old.poll() is None:
            try:
                old.kill()
                old.wait(timeout=2)
            except Exception:
                pass
        _OWN_PROCS.remove(old)

    # Match 2.0.31 as closely as OpenSSL 3 allows: DTLS 1.2, IPv4, no -quiet
    # so handshake errors reach the log. Broad PSK list — TVs may not offer GCM-only.
    # A user without a client key cannot serve as DTLS identity. Fall back to
    # the username so the entertainment server still starts instead of
    # crashing on a None key.
    psk, psk_identity = _entertainment_credentials(bridgeConfig["config"], user)
    opensslCmd = [
        _OPENSSL_BIN, "s_server",
        "-4", "-dtls1_2", "-listen",
        "-cipher", entertainment_ciphers(bridgeConfig["config"]),
        "-psk", psk, "-psk_identity", psk_identity,
        "-nocert", "-no_ticket", "-accept", _accept_address(),
        *_no_ca_args(),
    ]
    _logged_cmd = []
    _hide = False
    for _a in opensslCmd:
        if _hide:
            _logged_cmd.append("<redacted>")
            _hide = False
            continue
        if _a in ("-psk", "-psk_identity"):  # the identity is the client's API key
            _logged_cmd.append(_a)
            _hide = True
            continue
        _logged_cmd.append(_a)
    logging.info("entertainment: starting %s", " ".join(_logged_cmd))
    p = Popen(opensslCmd, stdin=PIPE, stdout=PIPE, stderr=PIPE)
    _OWN_PROCS.append(p)
    logging.info("entertainment: openssl s_server pid=%s", p.pid)
    bridgeConfig["groups"][group.id_v1].stream["_proc"] = p
    session["proc"] = p
    # Let the API answer the start request as soon as the server listens: the
    # client sends its ClientHello right after that answer.
    _wait_udp_bound(2100, 0.5)
    _signal_ready(group)
    def _log_stderr(proc, name):
        try:
            for line in proc.stderr:
                if not line:
                    continue
                msg = line.decode("utf-8", errors="replace").strip()
                low = msg.lower()
                if any(k in low for k in ("error", "fail", "alert", "no shared", "psk identity")):
                    logging.info("openssl s_server [%s] stderr: %s", name, msg)
                else:
                    logging.debug("openssl s_server [%s] stderr: %s", name, msg)
        except Exception:
            pass
    import threading as _thr
    _thr.Thread(target=_log_stderr, args=[p, group.name], daemon=True).start()

    lights_v2 = []
    lights_v1 = {}
    # Before the channels are mapped: this may change the channels of mirrored lights.
    hue_plan = plan_hue_forward(group)
    hueGroup = hue_plan["group"] if hue_plan else -1
    hueGroupLights = {light_id: [] for light_id in hue_plan["lights"]} if hue_plan else {}
    hueLightPos = {}
    hueMirrors = 0   # lights mirrored from a real bridge in this area
    for light in group.lights:
        lights_v1[int(light().id_v1)] = light()
        if light().protocol == "hue" and light().protocol_cfg.get("id") is not None:
            hueMirrors += 1
            try:  # where the client sampled this light (x = left/right, z = up/down)
                _loc = group.locations[light()][0]
                hueLightPos[int(light().protocol_cfg["id"])] = (float(_loc["x"]), float(_loc["z"]))
            except Exception:
                pass
        bridgeConfig["lights"][light().id_v1].state["mode"] = "streaming"
        bridgeConfig["lights"][light().id_v1].state["on"] = True
        bridgeConfig["lights"][light().id_v1].state["colormode"] = "xy"
    v2LightNr = {}
    hueChanPos = {}
    hueChanColours = {}
    v2_channels = {}  # channel_id of a v2 frame -> light
    for channel in group.getV2Api()["channels"]:
        lightObj =  getObject(channel["members"][0]["service"]["rid"])
        if lightObj.id_v1 not in v2LightNr:
            v2LightNr[lightObj.id_v1] = 0
        else:
            v2LightNr[lightObj.id_v1] += 1
        lights_v2.append({"light": lightObj, "lightNr": v2LightNr[lightObj.id_v1]})
        v2_channels[channel["channel_id"]] = lights_v2[-1]
        # local patch 2026-12-12: a light forwarded to a real bridge may have several channels (gradient strip);
        # remember where the box sampled each one, so each segment on the real bridge gets its own colour
        if lightObj.protocol == "hue" and lightObj.protocol_cfg.get("id") is not None:
            try:
                _p = channel["position"]
                hueChanPos[(int(lightObj.protocol_cfg["id"]), v2LightNr[lightObj.id_v1])] = (float(_p["x"]), float(_p["z"]))
            except Exception:
                pass
    logging.debug(lights_v1)
    logging.debug(lights_v2)
    h = None
    hueLate = None
    hueRest = _HueRestWorker()   # mirrored lights outside the real area: REST from its own thread
    if hueGroup != -1:  # If we have found a hue Brige containing a suitable entertainment group for at least one Lamp, we connect to it
        h = HueConnection(hue_plan["ip"])
        h._srcPos, h._v2, h._areaName = hueLightPos, hue_plan["v2"], group.name
        h._chanPos, h._chanColours = hueChanPos, hueChanColours
        h.connect(hueGroup, hueGroupLights)
        bridgeConfig["groups"][group.id_v1].stream["_hue"] = h  # store for shutdown cleanup
        session["hue"] = h
        # local patch 2026-12-13: a failed connection no longer empties the list. That sent the mirrored lights to
        # the REST path (blocking requests inside the frame loop, every other light stuttered for the whole stream)
        # and nothing connected again. They stay with the relay; send() reconnects in its own thread every 5 s.
        if h._connected == False:
            logging.info("hue forward to %s: not connected at the stream start, trying again every 5 s", hue_plan["ip"])
    elif hueMirrors and (bridgeConfig["config"].get("hue") or {}).get("ip") and (bridgeConfig["config"].get("hue") or {}).get("hueUser"):
        hueLate = _LateHueForward(group, session, hueLightPos, hueChanPos, hueChanColours)
        logging.info("hue forward: the real bridge is not ready, trying again every 5 s; its lights wait")

    # Frame boundaries come from every message itself (HueStream magic and
    # length), not from a channel count fixed at the start: a client that
    # changes its channel count or a truncated frame no longer desynchronises
    # the stream. Each WLED device gets one packet per frame with all its LEDs.
    wled_senders, wled_zones = entertainment_stream.build_wled_layout(lights_v1.values())
    reader = entertainment_stream.FrameReader()
    stats = entertainment_stream.StreamStats(interval=60.0)
    read_chunk = _chunk_reader(p.stdout)
    host_ip = bridgeConfig["config"]["ipaddress"]
    first_frame = False
    last_frame_at = time.monotonic()
    state_updated_at = {}
    mqtt_updated_at = {}
    _ent_cfg = bridgeConfig["config"].get("entertainment") or {}
    mqtt_min_interval = _ent_cfg.get("mqttMinInterval", mqttMinInterval)
    non_UDP_update_counter = 0
    tap_who = (group, user, stats)   # local patch 2026-12-19: for _raw_tap (the sender and the area on the hue-strips page)
    try:
        while bridgeConfig["groups"][group.id_v1].stream["active"]:
            ready, _, _ = select.select([p.stdout], [], [], 1.0)
            now = time.monotonic()
            if not ready:
                if p.poll() is not None:
                    logging.info("entertainment: openssl s_server exited rc=%s", p.returncode)
                    break
                limit = NO_DATA_TIMEOUT if first_frame else HANDSHAKE_TIMEOUT
                if now - last_frame_at > limit:
                    logging.info("entertainment: no frame for %.0f s, ending stream", now - last_frame_at)
                    break
                continue
            data = read_chunk()
            t_read = time.monotonic()
            if not data:
                logging.info("Entertainment DTLS client disconnected (EOF)")
                break
            frames = reader.feed(data)
            for junk in reader.take_junk():
                text = junk.decode("utf-8", errors="replace").strip()
                if text:
                    (logging.info if first_frame else logging.debug)("openssl s_server stdout: %s", text[:200])
            if not frames:
                continue
            last_frame_at = t_read
            for frame in frames:
                api = frame[9]
                if api == 2:
                    colorspace, _seq, _area, entries = entertainment_stream.parse_v2(frame)
                    _raw_tap(t_read, colorspace, entries, v2_channels, tap_who)
                else:
                    colorspace, entries = entertainment_stream.parse_v1(frame)
                if not first_frame:
                    first_frame = True
                    stats.reset(t_read)
                    logging.info("entertainment: first frame api=%d colorspace=%s channels=%d (expected %d)",
                                 api, "rgb" if colorspace == entertainment_stream.COLORSPACE_RGB else "xy",
                                 len(entries), len(lights_v2) if api == 2 else len(lights_v1))
                nativeLights = {}
                nativeEq = {}      # local patch 2026-12-13: hue-strips host -> its light's own brightness in this area
                native16 = set()   # local patch 2026-12-12: hue-strips hosts that get the 16-bit colour
                esphomeLights = {}
                mqttLights = []
                non_UDP_lights = []
                for entry in entries:
                    x = y = None
                    bri = 0
                    if api == 2:
                        cid, c1, c2, c3 = entry
                        ref = v2_channels.get(cid)
                        if ref is None:
                            stats.bad += 1
                            continue
                        light = ref["light"]
                        light_nr = ref["lightNr"]
                        dev_type = 0
                        dev_id = cid
                    else:
                        dev_type, dev_id, c1, c2, c3 = entry
                        light_nr = 0
                        if dev_type == 0:
                            if dev_id == 0:
                                break
                            light = lights_v1.get(dev_id)
                        elif dev_type == 1:
                            light = findGradientStrip(group)
                            if light == "not found":
                                light = None
                        else:
                            light = None
                        if light is None:
                            stats.bad += 1
                            continue
                    if colorspace == entertainment_stream.COLORSPACE_RGB:
                        r, g, b = c1 >> 8, c2 >> 8, c3 >> 8
                    else:
                        x = c1 / 65535
                        y = c2 / 65535
                        bri = c3 >> 8
                        r, g, b = convert_xy(x, y, bri)
                    proto = light.protocol
                    if proto == "wled" and light.id_v1 in wled_zones:
                        sender, start, count = wled_zones[light.id_v1]
                        sender.fill(start, count, (r, g, b))
                        # The light state only serves apps; at most twice a second.
                        if t_read - state_updated_at.get(light.id_v1, 0.0) >= 0.5:
                            state_updated_at[light.id_v1] = t_read
                            _update_light_state(light, r, g, b, bri, x, y)
                        continue
                    _update_light_state(light, r, g, b, bri, x, y)
                    if proto in ["native", "native_multi", "native_single"] and light.protocol_cfg.get("type") == "hue-strips" \
                            and colorspace == entertainment_stream.COLORSPACE_RGB and api != 1:
                        # local patch 2026-12-12: our strip helper takes the colour as the client sent it (16-bit)
                        nativeLights.setdefault(light.protocol_cfg["ip"], {})[light_nr] = [c1, c2, c3]
                        native16.add(light.protocol_cfg["ip"])
                        nativeEq[light.protocol_cfg["ip"]] = group.equalization.get(light.id_v1, 1.0)
                    elif proto in ["native", "native_multi", "native_single"]:
                        if light.protocol_cfg["ip"] not in nativeLights:
                            nativeLights[light.protocol_cfg["ip"]] = {}
                        if light.modelid in ["LCX001", "LCX002", "LCX003", "915005987201", "LCX004"]:
                            if api == 1:
                                if dev_type == 1:  # individual strip address
                                    nativeLights[light.protocol_cfg["ip"]][dev_id] = [r, g, b]
                                else:
                                    for segment in range(7):
                                        nativeLights[light.protocol_cfg["ip"]][segment] = [r, g, b]
                            else:
                                nativeLights[light.protocol_cfg["ip"]][light_nr] = [r, g, b]
                        else:
                            nativeLights[light.protocol_cfg["ip"]][light.protocol_cfg["light_nr"] - 1] = [r, g, b]
                    elif proto == "esphome":
                        if light.protocol_cfg["ip"] not in esphomeLights:
                            esphomeLights[light.protocol_cfg["ip"]] = {}
                        esphomeLights[light.protocol_cfg["ip"]]["color"] = [r, g, b, int(max(r, g, b))]
                    elif proto == "mqtt":
                        now_mqtt = time.monotonic()
                        if now_mqtt - mqtt_updated_at.get(light.id_v1, 0.0) >= mqtt_min_interval:
                            last = lastAppliedFrame.setdefault(light.id_v1, {"xy": [0, 0], "bri": 0})
                            if not light.state["on"]:
                                # A black frame means "off". _update_light_state() only
                                # clears the on state and leaves xy/bri untouched, so
                                # without an explicit off command the lamp would keep
                                # its last colour until the next colour command.
                                # With the Sync Box background lighting enabled, the lamp
                                # keeps its state instead.
                                if last.get("on", True) and not syncbox_background_lighting():
                                    mqtt_updated_at[light.id_v1] = now_mqtt
                                    mqttLights.append({"topic": light.protocol_cfg["command_topic"], "payload": json.dumps({"state": "OFF"})})
                                    last["on"] = False
                            elif last.get("on") is False:
                                # The lamp was switched off by a black frame and is on
                                # again: resend the state, it would stay dark otherwise.
                                mqtt_updated_at[light.id_v1] = now_mqtt
                                mqttLights.append({"topic": light.protocol_cfg["command_topic"], "payload": json.dumps({"state": "ON", "brightness": light.state["bri"], "color": {"x": light.state["xy"][0], "y": light.state["xy"][1]}, "transition": 0.15})})
                                last.update({"on": True, "xy": light.state["xy"], "bri": light.state["bri"]})
                            else:
                                operation = skipSimilarFrames(light.id_v1, light.state["xy"], light.state["bri"])
                                if operation == 1:
                                    mqtt_updated_at[light.id_v1] = now_mqtt
                                    mqttLights.append({"topic": light.protocol_cfg["command_topic"], "payload": json.dumps({"brightness": light.state["bri"], "transition": 0.2})})
                                elif operation == 2:
                                    mqtt_updated_at[light.id_v1] = now_mqtt
                                    mqttLights.append({"topic": light.protocol_cfg["command_topic"], "payload": json.dumps({"color": {"x": light.state["xy"][0], "y": light.state["xy"][1]}, "transition": 0.15})})
                    elif proto == "yeelight":
                        enableMusic(light.protocol_cfg["ip"], host_ip)
                        c = YeelightConnections[light.protocol_cfg["ip"]]
                        operation = skipSimilarFrames(light.id_v1, light.state["xy"], light.state["bri"])
                        if operation == 1:
                            c.command("set_bright", [int(light.state["bri"] / 2.55), "smooth", 200])
                        elif operation == 2:
                            c.command("set_rgb", [(r * 65536) + (g * 256) + b, "smooth", 200])
                    elif proto == "hue" and int(light.protocol_cfg["id"]) in hueGroupLights:
                        # local patch 2026-12-12: the colour as the client sent it (16-bit kept as a fraction), not cut to 8 bits
                        fine = [c1 / 257.0, c2 / 257.0, c3 / 257.0] if colorspace == entertainment_stream.COLORSPACE_RGB else [r, g, b]
                        hueGroupLights[int(light.protocol_cfg["id"])] = fine
                        hueChanColours[(int(light.protocol_cfg["id"]), light_nr)] = fine
                    elif proto == "hue":
                        # local patch 2026-12-13: never a REST request from the frame loop (it blocked every frame).
                        # A mirrored light outside the real area is sent by _HueRestWorker, a few times a second;
                        # while the real bridge is still being looked for (hueLate) its lights wait for the relay.
                        if hueLate is None:
                            hueRest.put(light)
                    elif light not in non_UDP_lights:
                        non_UDP_lights.append(light)

                if nativeLights:
                    for ip in nativeLights.keys():
                        if ip in native16:  # "H17" + the light's brightness (0-10000) + [point, R16, G16, B16 big-endian]...
                            udpmsg = bytearray(b"H17") + int(round(max(0.0, min(1.0, nativeEq.get(ip, 1.0))) * 10000)).to_bytes(2, "big")
                            for light_index, c in nativeLights[ip].items():
                                udpmsg += bytes([light_index]) + b"".join(int(max(0, min(65535, v))).to_bytes(2, "big") for v in c[:3])
                        else:
                            udpmsg = bytearray()
                            for light_index in nativeLights[ip].keys():
                                udpmsg += bytes([light_index]) + bytes(nativeLights[ip][light_index][:3])
                        _udp_socket().sendto(udpmsg, (ip.split(":")[0], int(ip.split(":")[1]) if ":" in ip else 2100))
                if esphomeLights:
                    for ip in esphomeLights.keys():
                        _udp_socket().sendto(bytes([0]) + bytes(esphomeLights[ip]["color"]), (ip.split(":")[0], 2100))
                if mqttLights:
                    auth = None
                    if bridgeConfig["config"]["mqtt"]["mqttUser"] != "" and bridgeConfig["config"]["mqtt"]["mqttPassword"] != "":
                        auth = {'username': bridgeConfig["config"]["mqtt"]["mqttUser"], 'password': bridgeConfig["config"]["mqtt"]["mqttPassword"]}
                    publish.multiple(mqttLights, hostname=bridgeConfig["config"]["mqtt"]["mqttServer"], port=bridgeConfig["config"]["mqtt"]["mqttPort"], auth=auth)
                if h is not None:
                    if hueGroupLights:
                        h.send(hueGroupLights, hueGroup)
                elif hueLate is not None:
                    _late = hueLate.poll(t_read)
                    if _late is not None:   # the real bridge answered: its lights go to the relay from the next frame
                        h, hueGroup, hueGroupLights = _late
                        hueLate = None
                if non_UDP_lights:
                    non_UDP_update_counter %= len(non_UDP_lights)
                    updateNonUdpLight(non_UDP_lights[non_UDP_update_counter])
                    non_UDP_update_counter += 1

            # One packet per WLED device for the newest frame of this read
            # (a backlog of several frames is not replayed).
            for sender in wled_senders.values():
                if sender.send(now=t_read):
                    stats.sent += 1
                else:
                    stats.skipped += 1
            stats.bad += reader.bad_frames
            reader.bad_frames = 0
            stats.frame(t_read, time.monotonic(), len(frames))
            report = stats.maybe_report(t_read)
            if report:
                logging.info("%s, %d send errors in total", report,
                             sum(sender.errors for sender in wled_senders.values()))
    except Exception as e:
        logging.error("Entertainment Service error, stopping server and clearing state: %s", e, exc_info=True)
    finally:
        if hueLate is not None:
            hueLate.stop()
        hueRest.stop()
        for sender in wled_senders.values():
            sender.close()
        final = stats.snapshot()
        if final["frames"]:
            logging.info("entertainment: stream ended, last %ss: %s fps, %s dropped, largest gap %s ms",
                         final["seconds"], final["fps"], final["bad_frames"], final["max_gap_ms"])


def _wait_udp_bound(port, timeout):
    """Wait until a process has bound UDP ``port`` (Linux: /proc/net/udp).

    Returns True once it is bound. Without /proc (macOS) it waits a short,
    fixed time instead.
    """
    suffix = ":%04X" % port
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with open("/proc/net/udp") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) > 1 and parts[1].endswith(suffix):
                        return True
        except OSError:
            time.sleep(0.05)
            return False
        time.sleep(0.01)
    return False


def _signal_ready(group):
    """Release a start request that waits for the DTLS server (see v2restapi)."""
    ready = group.stream.pop("_ready", None)
    if ready is not None:
        ready.set()


def _chunk_reader(stream):
    """Return a function that reads whatever is in the pipe (one os.read), without waiting for a fixed length."""
    try:
        fd = stream.fileno()
        return lambda: os.read(fd, 65536)
    except (AttributeError, OSError, ValueError, io.UnsupportedOperation):
        reader = getattr(stream, "read1", None) or stream.read
        return lambda: reader(65536)


def _update_light_state(light, r, g, b, bri, x, y):
    """Keep the light state for apps up to date (black means off)."""
    if r == 0 and g == 0 and b == 0:
        light.state["on"] = False
    elif x is None:
        light.state.update({"on": True, "bri": int((r + g + b) / 3), "xy": convert_rgb_xy(r, g, b), "colormode": "xy"})
    else:
        light.state.update({"on": True, "bri": bri, "xy": [x, y], "colormode": "xy"})


_UDP_SOCKET = None


def _udp_socket():
    """One shared UDP socket for native and ESPHome lights instead of a new one per packet."""
    global _UDP_SOCKET
    if _UDP_SOCKET is None:
        _UDP_SOCKET = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    return _UDP_SOCKET


def enableMusic(ip, host_ip):
    if ip in YeelightConnections:
        c = YeelightConnections[ip]
        if not c._music:
            c.enableMusic(host_ip)
    else:
        c = YeelightConnection(ip)
        YeelightConnections[ip] = c
        c.enableMusic(host_ip)

def disableMusic(ip):
    if ip in YeelightConnections: # Else? LOL
        YeelightConnections[ip].disableMusic()

class YeelightConnection(object):
    _music = False
    _connected = False
    _socket = None
    _host_ip = ""

    def __init__(self, ip):
        self._ip = ip

    def connect(self, simple = False): #Use simple when you don't need to reconnect music mode
        self.disconnect() #To clean old socket
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.settimeout(5)
        self._socket.connect((self._ip, int(55443)))
        if not simple and self._music:
            self.enableMusic(self._host_ip)
        else:
            self._connected = True

    def disconnect(self):
        self._connected = False
        if self._socket:
            self._socket.close()
        self._socket = None

    def enableMusic(self, host_ip):
        if self._connected and self._music:
            raise AssertionError("Already in music mode!")

        self._host_ip = host_ip

        tempSock = socket.socket(socket.AF_INET, socket.SOCK_STREAM) #Setup listener
        tempSock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        tempSock.settimeout(5)

        tempSock.bind(("", 0))
        port = tempSock.getsockname()[1] #Get listener port

        tempSock.listen(3)

        if not self._connected:
            self.connect(True) #Basic connect for set_music

        self.command("set_music", [1, host_ip, port]) #MAGIC
        self.disconnect() #Disconnect from basic mode

        while 1:
            try:
                conn, addr = tempSock.accept()
                if addr[0] == self._ip: #Ignore wrong connections
                    tempSock.close() #Close listener
                    self._socket = conn #Replace socket with music one
                    self._connected = True
                    self._music = True
                    break
                else:
                    try:
                        logging.info("Rejecting connection to the music mode listener from %s", self._ip)
                        conn.close()
                    except:
                        pass
            except Exception as e:
                tempSock.close()
                raise ConnectionError("Yeelight with IP {} doesn't want to connect in music mode: {}".format(self._ip, e))

        logging.info("Yeelight device with IP %s is now in music mode", self._ip)

    def disableMusic(self):
        if not self._music:
            return

        if self._socket:
            self._socket.close()
            self._socket = None
        self._music = False
        logging.info("Yeelight device with IP %s is no longer using music mode", self._ip)

    def send(self, data: bytes, flags: int = 0):
        try:
            if not self._connected:
                self.connect()
            self._socket.send(data, flags)
        except Exception as e:
            self._connected = False
            raise e

    def recv(self, bufsize: int, flags: int = 0) -> bytes:
        try:
            if not self._connected:
                self.connect()
            return self._socket.recv(bufsize, flags)
        except Exception as e:
            self._connected = False
            raise e

    def command(self, api_method, param):
        try:
            msg = json.dumps({"id": 1, "method": api_method, "params": param}) + "\r\n"
            self.send(msg.encode())
        except Exception as e:
            logging.warning("Yeelight command error: %s", e)


# local patch 2026-12-11: the Philips lights forwarded to the real bridge get the same "Box colours" as our strips,
# from the hue-strips page (http://<pi>:8098, GET /box): gamma -> saturation -> brightness (x live) -> ceiling.
# Off on that page = colours pass as the box sent them.
class _BoxColours:
    SPEC_GRACE_S = 10.0   # the last TV formula is kept while a hue-strips younger than this has nothing from the TV app

    def __init__(self):
        self.on, self._t = False, 0.0
        self.spec, self.bri, self._busy = None, None, False
        self.prep = None   # local patch 2026-12-13: the spec made ready for the frame path (tv_colour.prepare)
        # local patch 2026-12-13: `from hue_strips import adjust_point` removed with apply() (no caller since the
        # TV app's own processing replaced the formula values); importing hue_strips also opened two UDP sockets
        # inside diyHue. Only the folder is needed, for tv_colour (apply_f).
        import sys as _sys
        if "/opt/hue-strips" not in _sys.path:
            _sys.path.append("/opt/hue-strips")
    def refresh(self):
        """local patch 2026-12-12: once a second, in its own thread. It was an HTTP request inside the frame loop
        (12-33 ms every second, up to 1 s with a slow hue-strips); the frame path only reads the last answer."""
        now = time.monotonic()
        if now - self._t < 1.0 or self._busy:
            return
        self._t, self._busy = now, True
        try:
            import threading as _thr
            _thr.Thread(target=self._fetch, args=[now], daemon=True).start()
        except Exception:
            self._busy = False
    def _fetch(self, now):
        try:
            tok = open("/opt/hue-strips/box-token").read().strip()
            d = requests.get("http://127.0.0.1:8098/box", headers={"X-Box-Token": tok}, timeout=0.5).json()
            self.take(d, now)
            self._ok = now
        except Exception:
            if now - getattr(self, "_ok", 0.0) > 5.0:   # one slow answer keeps the last state; hue-strips gone 5 s: off
                self.on, self.spec, self.bri, self.prep = False, None, None, None
        finally:
            self._busy = False
    def take(self, d, now):
        """One GET /box answer. hue-strips sends the spec (the TV app's own colour processing) only while the
        playing type's tile is lit (owner 2026-12-12).
        local patch 2026-12-13: no spec and no type, from a hue-strips that itself started less than SPEC_GRACE_S ago
        ("uptimeS"): it has not heard from the TV app yet, the last spec is kept, so a hue-strips restart during a
        stream no longer flashes the Philips lights to the raw colours for ~3 s. Every other answer without a spec
        (the tile is off, or hue-strips dropped a TV app that stopped answering for 6 s) is off at once."""
        spec = d.get("tvspec")
        up = d.get("uptimeS")
        if spec is not None:
            # local patch 2026-12-13 (colours for each type): the spec carries the playing type's own values
            # ("type"); it is made ready here, once a second in this thread, never on a frame. A spec that cannot
            # be made ready: colours as the box sent them.
            try:
                if self.prep is not None and spec == self.spec:
                    prep = self.prep   # the same spec as a second ago: nothing to make ready again
                else:
                    import tv_colour
                    prep = tv_colour.prepare(spec)
            except Exception:
                prep = None
            if prep is not None:
                self.prep, self.spec, self.on = prep, spec, True
            else:
                self.prep, self.spec, self.on = None, None, False
        elif d.get("tvtype") is None and self.spec is not None and isinstance(up, (int, float)) \
                and not isinstance(up, bool) and 0 <= up < self.SPEC_GRACE_S:
            pass
        else:
            self.prep, self.spec, self.on = None, None, False
        self.bri = d.get("philipsBri")   # 2026-12-12: the boards' brightness factor for the Philips lights, or None

    LIVE_FILE = "/run/hue-strips-live.json"   # hue-strips' goal for the lift (the TV's picture level), five a second
    LIVE_HOLD_S, LIVE_TAU_S = 3.0, 0.65
    def live(self, prep, now=None):
        """local patch 2026-12-13 (owner: the TV's picture level and the white value on the Philips lights too): the
        lift and its gain for this frame, gliding (time constant LIVE_TAU_S) to what hue-strips worked out; nothing
        new from it for LIVE_HOLD_S, or the type does not follow the TV: back to the type's fixed lift, gliding."""
        now = time.monotonic() if now is None else now
        ty = (self.spec or {}).get("type") or {}
        fixed = min(1.0, max(0.25, ty.get("lift", 100) / 100.0))
        st = self.__dict__
        if now - st.get("_lt", -1e9) < 0.004 and "_lift" in st:   # the same frame: every channel the same
            prep.lift, prep.gain = st["_lift"], st["_gain"]
            return
        if now - st.get("_lread", -1e9) >= 0.2:
            self._lread = now
            try:
                with open(self.LIVE_FILE) as f:
                    d = json.load(f)
                t, e, g = float(d["t"]), float(d["lift"]), float(d["gain"])
                if 0.2 <= e <= 1.0 and 0.3 <= g <= 9.0:
                    self._goal = (t, e, g)
            except Exception:
                pass
        t, e, g = st.get("_goal", (-1e9, fixed, 1.0))
        if not ty.get("apl") or not -1.0 < now - t <= self.LIVE_HOLD_S:
            e, g = fixed, 1.0
        dt = now - st.get("_lt", -1e9)
        if "_lift" not in st or dt > 5:
            self._lift, self._gain = fixed, 1.0
        elif dt > 0:
            a = 1.0 - math.exp(-dt / self.LIVE_TAU_S)
            self._lift += (e - self._lift) * a
            self._gain = math.exp(math.log(self._gain) + (math.log(g) - math.log(self._gain)) * a)
            if abs(self._lift - e) < 1e-4:
                self._lift = e
            if abs(self._gain - g) < 1e-4:
                self._gain = g
        self._lt = now
        prep.lift, prep.gain = self._lift, self._gain

    def apply_f(self, r, g, b, light=None):
        """0..255 with fractions in and out: the playing type's colours (tv_colour, the spec made ready in take) when
        its switch is on, with the boards' brightness (box model) when the brightness tile is lit, the type's own
        brightness and this light's (light = the channel in the forward) - all brightness together, a colour past
        full brought down as a whole (hue kept). Else unchanged but for the boards' brightness."""
        k = getattr(self, "bri", None)
        prep = self.prep
        if self.on and prep is not None:
            try:
                import tv_colour
                kk = k if isinstance(k, (int, float)) and not isinstance(k, bool) and 0 < k < 100 else 1.0
                self.live(prep)
                out = tv_colour.run(prep, r, g, b, light, kk)
                if all(0.0 <= v <= 255.0 for v in out):   # NaN / inf: never out (tv_colour.run already refuses it)
                    return out
            except Exception:
                pass
        if isinstance(k, (int, float)) and k > 0 and k != 1.0:
            r, g, b = r * k, g * k, b * k
            m = max(r, g, b)
            if m > 255.0:
                r, g, b = r * 255.0 / m, g * 255.0 / m, b * 255.0 / m
        return r, g, b

_boxColours = _BoxColours()

_fwd_tap_t = 0.0
def _fwd_tap(chans, processed, measure=None):
    """local patch 2026-12-12: what goes to the real bridge (16-bit per channel), twice a second, for checking only.
    2026-12-19: while the hue-strips page measures (`measure` = {"area", "ip", "sent"}), five a second, and each
    channel carries the colour before the TV colour settings too: [cid, r, g, b, r_in, g_in, b_in]."""
    global _fwd_tap_t
    now = time.monotonic()
    if now - _fwd_tap_t < (0.2 if measure else 0.5):
        return
    _fwd_tap_t = now
    try:
        with open("/run/diyhue-lastforward.json.tmp", "w") as f:
            d = {"t": time.time(), "processed": bool(processed), "channels": chans}
            if measure:
                d["measure"] = measure
            json.dump(d, f)
        os.replace("/run/diyhue-lastforward.json.tmp", "/run/diyhue-lastforward.json")
    except Exception:
        pass

class HueConnection(object):
    """Forwards the colours of mirrored lights to the entertainment area of a real Hue bridge.

    The mode is chosen at every (re)connect from what the bridge answers:
    Entertainment API v2 (one colour per channel of the real area) when it has
    a v2 entertainment configuration for the group and hands out an
    application id, else v1 (one colour per light).
    """
    _connected = False
    _ip = ""
    _entGroup = -1
    _connection = ""
    _hueLights = []

    def __init__(self, ip, user=None, key=None):
        self._ip = ip
        self._user = user or bridgeConfig["config"]["hue"]["hueUser"]
        self._key = key or bridgeConfig["config"]["hue"].get("hueKey")

    def connect(self, hueGroup, *lights):
        self._entGroup = hueGroup
        self._hueLights = lights
        self.disconnect()

        try:
            r = hue_protocol.bridge_request("put", self._ip, "/api/" + self._user + "/groups/" + str(self._entGroup), json={"stream":{"active":True}})
            logging.debug("Outgoing connection to hue Bridge returned: " + r.text)
        except Exception as e:   # local patch 2026-12-12: an unreachable bridge raised here and ended the client's stream
            logging.info("hue forward to %s: the bridge does not answer (%s)", self._ip, e)
            self._connected = False
            return
        why = self._setupV2()
        try:
            self._connected = False
            if self._v2area and not self._open(self._pskId):
                why = "the bridge refused the v2 DTLS session"
                self._v2area, self._v2ch = None, []
            if not self._v2area:
                self._connected = self._open(self._user)
            else:
                self._connected = True
            if not self._connected:
                self.disconnect()
                return
            self._logMode("v2, area %s, %d channels" % (self._areaName, len(self._v2ch)) if self._v2area else "v1, one colour per light (%s)" % why)
        except Exception as e:
            logging.info("Error connecting to Hue bridge for entertainment. Is a proper hueKey set? openssl connection returned: %s", e)
            self.disconnect()

    def _open(self, identity):
        """Start the DTLS session; True when it is still up after the handshake time."""
        _opensslCmd = [_OPENSSL_BIN, 's_client', '-quiet', '-cipher', 'PSK-AES128-GCM-SHA256:@SECLEVEL=0', '-dtls1_2', '-psk', self._key, '-psk_identity', identity, '-connect', self._ip + ':2100']
        self._connection = Popen(_opensslCmd, stdin=PIPE, stdout=None, stderr=PIPE)
        # Drain stderr in a daemon thread to prevent pipe buffer from filling
        # and deadlocking the openssl process (stderr pipe is OS-buffered and
        # will block the child if never consumed).
        def _drain_stderr(proc):
            try:
                for _line in proc.stderr:
                    pass
            except Exception:
                pass
        import threading as _thr
        _thr.Thread(target=_drain_stderr, args=[self._connection], daemon=True).start()
        sleep(1) # Wait for DTLS handshake
        return self._connection.poll() is None

    def _logMode(self, mode):
        if mode != self._mode:  # once per stream, again only when a reconnect changes it
            self._mode = mode
            logging.info("hue forward to %s: %s", self._ip, mode)

    # Entertainment API v2 to the real bridge: one colour per channel of its area (gradient strips: one channel
    # per segment group). A channel takes the colour the client sent for the same channel of the mirrored light;
    # without one it gets an inverse-distance blend, by position, of the colours that were sent.
    _v2area = None
    _pskId = None
    _v2ch = []
    _srcPos = {}
    _seq = 0
    _v2 = None        # v2 view read at the stream start; a reconnect reads it again
    _areaName = None
    _mode = None

    def _setupV2(self):
        """Prepare v2 streaming. Returns None when v2 is ready, else why v1 is used."""
        self._v2area, self._v2ch, self._pskId = None, [], None
        try:
            hdr = {"hue-application-key": self._user}
            v2, self._v2 = self._v2 or hue_protocol.read_v2(self._ip, self._user), None
            if v2 is None:
                return "the bridge has no v2 API"
            cfg = _find_v2_area(v2, self._entGroup, self._areaName)
            if not cfg:
                return "no v2 entertainment configuration for group %s" % self._entGroup
            chans = [(cid, (pos["x"], pos["z"]), sources) for cid, pos, sources in hue_protocol.area_layout(cfg, v2["ent2light"])[0]]
            start = hue_protocol.bridge_request("put", self._ip, "/clip/v2/resource/entertainment_configuration/" + cfg["id"], json={"action": "start"}, headers=hdr)
            if start.status_code >= 400:
                return "the bridge refused the v2 start (HTTP %s)" % start.status_code
            # v2 streaming wants the application id as the DTLS PSK identity (the username only works for v1)
            self._pskId = hue_protocol.bridge_request("get", self._ip, "/auth/v1", headers=hdr).headers.get("hue-application-id")
            if not self._pskId:
                return "the bridge gave no hue-application-id"
            self._v2area, self._v2ch = cfg["id"], chans
            self._areaName = cfg.get("metadata", {}).get("name", self._areaName)
            return None
        except Exception as e:
            return "v2 setup failed: %s" % e

    _chanPos = {}
    _chanColours = {}

    def _blend(self, lights, pos):
        if self._chanPos and self._chanColours:
            num, den = [0.0, 0.0, 0.0], 0.0
            for key, rgb in self._chanColours.items():
                if key not in self._chanPos or not rgb:
                    continue
                sx, sz = self._chanPos[key]
                w = 1.0 / ((sx - pos[0]) ** 2 + (sz - pos[1]) ** 2 + 0.0025)
                num = [num[i] + w * rgb[i] for i in range(3)]
                den += w
            if den:
                return [v / den for v in num]
        num, den = [0.0, 0.0, 0.0], 0.0
        for lid, rgb in lights.items():
            if not rgb or len(rgb) < 3 or lid not in self._srcPos:
                continue
            sx, sz = self._srcPos[lid]
            d2 = (sx - pos[0]) ** 2 + (sz - pos[1]) ** 2
            w = 1.0 / (d2 + 0.0025)
            num = [num[i] + w * rgb[i] for i in range(3)]
            den += w
        return [int(round(v / den)) for v in num] if den else None

    _busy = False       # a reconnect is running in its own thread
    _retry_at = 0.0
    _stop = False       # the stream ended (finish_entertainment)

    def kill(self):
        """End only this relay's own s_client; the real bridge is not told anything."""
        try:
            self._connection.kill()
        except Exception:
            pass
        self._connected = False

    def _reconnect(self, hueGroup):
        """local patch 2026-12-12: the session to the real bridge broke. The reconnect (HTTP requests and 1-2 s of
        handshake wait) ran inside the frame loop on every failed frame, and an unreachable bridge raised out of it
        and ended the client's stream. Now: in its own thread, at most every 5 s; frames for the real bridge are
        dropped meanwhile, everything else in the frame goes on."""
        now = time.monotonic()
        if self._busy or self._stop or now - self._retry_at < 5.0:
            return
        self._busy, self._retry_at = True, now
        def _run():
            try:
                logging.info("hue forward to %s: session lost, reconnecting", self._ip)
                self.connect(hueGroup)
            except Exception as e:
                logging.info("hue forward to %s: reconnect failed: %s", self._ip, e)
            finally:
                self._busy = False
                if self._stop:   # the stream ended while this ran: leave nothing behind
                    self.disconnect()
        try:
            import threading as _thr
            _thr.Thread(target=_run, daemon=True).start()
        except Exception:
            self._busy = False

    def disconnect(self):
        try:
            if self._connected:
                self._connection.kill()
            hue_protocol.bridge_request("put", self._ip, "/api/" + self._user + "/groups/" + str(self._entGroup), json={"stream": {"active": False}})
            self._connected = False
        except:
            pass

    def send(self, lights, hueGroup):
        if self._busy:
            return   # reconnecting in its own thread (_reconnect)
        if not self._connected:   # local patch 2026-12-13: also a session that never came up at the stream start
            self._reconnect(hueGroup)
            return
        if self._v2area and self._v2ch:
            _boxColours.refresh()
            self._seq = (self._seq + 1) & 0xFF
            arr = bytearray("HueStream", 'ascii') + bytes([2, 0, self._seq, 0, 0, 0, 0]) + self._v2area.encode('ascii')
            _tap = []
            _m = _measure[0]   # the hue-strips page measures: keep the colour before the settings too, count what goes out
            for cid, pos, sources in self._v2ch:
                own = [self._chanColours[source] for source in sources if self._chanColours.get(source)]
                if own:  # what the client sent for this very channel
                    rgb = [sum(colour[i] for colour in own) / len(own) for i in range(3)]
                else:
                    rgb = self._blend(lights, pos)
                if rgb is None:
                    rgb = next((lights[light] for light, _n in sources if lights.get(light)), [0, 0, 0])
                _in = rgb
                rgb = _boxColours.apply_f(rgb[0], rgb[1], rgb[2], cid)   # the playing type's colours when its switch is on (cid: this light's own brightness)
                r, g, b = (max(0, min(65535, int(round(v * 257)))) for v in rgb[:3])
                arr += bytes([cid, r >> 8, r & 255, g >> 8, g & 255, b >> 8, b & 255])
                _tap.append([cid, r, g, b] + [max(0, min(65535, int(round(v * 257)))) for v in _in[:3]] if _m else [cid, r, g, b])
            if _m:
                self._sent = getattr(self, "_sent", 0) + 1
                _fwd_tap(_tap, _boxColours.on, {"area": getattr(self, "_areaName", ""), "ip": self._ip, "sent": self._sent})
            else:
                _fwd_tap(_tap, _boxColours.on)
            try:
                self._connection.stdin.write(arr)
                self._connection.stdin.flush()
            except Exception:
                logging.debug("Reconnecting to Hue bridge (v2). This is normal.")
                self._reconnect(hueGroup)
            return
        arr = bytearray("HueStream", 'ascii')
        msg = [
                1, 0,     #Api version
                0,        #Sequence number, not needed
                0, 0,     #Zeroes
                0,        #0: RGB Color space, 1: XY Brightness
                0,        #Zero
              ]
        _boxColours.refresh()
        for id in lights:
            if not lights[id] or len(lights[id]) < 3:
                continue    # local patch 2026-12-12: a light with no colour yet must not stop the stream
            r, g, b = (max(0, min(65535, int(round(v * 257)))) for v in _boxColours.apply_f(*lights[id][:3]))
            msg.extend([    0,      #Type: Light
                            0, id,  #Light id (v1-type), 16 Bit
                            r >> 8, r & 255,   #Red (or X) as 16 bit value (local patch 2026-12-12: kept 16-bit)
                            g >> 8, g & 255,   #Green (or Y)
                            b >> 8, b & 255,   #Blue (or Brightness)
                            ])
        arr.extend(msg)
        logging.debug("Outgoing data to other Hue Bridge: " + arr.hex(','))
        try:
            self._connection.stdin.write(arr)
            self._connection.stdin.flush()
        except:
            logging.debug("Reconnecting to Hue bridge to sync. This is normal.") #Reconnect if the connection timed out
            self._reconnect(hueGroup)
