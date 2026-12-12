import json
from copy import deepcopy
import logManager
import requests
import urllib3
from lights.light_types import lightTypes

logging = logManager.logger.get_logger(__name__)

# A Hue bridge signs its certificate for its bridge id, with Signify's own CA
# or (older firmware) itself, never for the address it is reached at: requests
# cannot verify it, see bridge_request().
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

_scheme = {}  # bridge address -> "https" or "http", whichever answered last


def bridge_request(method, ip, path, **kwargs):
    """Send one request to a Hue bridge, over HTTPS or else plain HTTP.

    Newer bridges (Hue Bridge Pro) answer only HTTPS, old ones and other
    emulators only HTTP. HTTPS is tried first, HTTP when no connection could
    be made, and the scheme that answered is remembered per bridge. The
    certificate is not verified (the bridge is addressed by IP on the local
    network, as it was with plain HTTP).
    """
    kwargs.setdefault("timeout", 3)
    first = _scheme.get(ip, "https")
    for scheme in (first, "http" if first == "https" else "https"):
        try:
            response = getattr(requests, method)(scheme + "://" + str(ip) + path, verify=False, **kwargs)
        except requests.exceptions.ConnectionError as e:  # refused, no TLS, no route
            error = e
            continue
        _scheme[ip] = scheme
        return response
    raise error


def _light_path(light):
    return "/api/" + light.protocol_cfg["hueUser"] + "/lights/" + light.protocol_cfg["id"]


def read_v2(ip, user):
    """What mirroring needs from the CLIP v2 API of a real bridge, or None when it has none.

    Returns {"gradient": {light: points_capable}, "segments": {light: segments},
    "ent2light": {entertainment service id: light}, "areas": [entertainment_configuration]},
    with lights as v1 ids (int).
    """
    def get(resource):
        response = bridge_request("get", ip, "/clip/v2/resource/" + resource, headers={"hue-application-key": user})
        return response.json()["data"]
    try:
        lights, services, areas = get("light"), get("entertainment"), get("entertainment_configuration")
    except Exception as e:
        logging.debug("hue: bridge %s has no usable v2 API: %s", ip, e)
        return None
    dev2light = {}
    v2 = {"gradient": {}, "segments": {}, "ent2light": {}, "areas": areas}
    for light in lights:
        if not light.get("id_v1"):
            continue
        light_id = int(light["id_v1"].split("/")[-1])
        dev2light[light["owner"]["rid"]] = light_id
        if "gradient" in light:
            v2["gradient"][light_id] = int(light["gradient"].get("points_capable") or 5)
    for service in services:
        light_id = dev2light.get(service.get("owner", {}).get("rid"))
        if light_id is not None:
            v2["ent2light"][service["id"]] = light_id
            if service.get("segments", {}).get("segments"):
                v2["segments"][light_id] = {key: service["segments"][key] for key in ("max_segments", "segments") if key in service["segments"]}
    return v2


def area_layout(area, ent2light):
    """Channels of a real entertainment area and where each light sits in them.

    Returns (channels, positions). channels is [(channel_id, position, sources)],
    sources being [(light, n)]: this channel is the n-th channel of that light.
    positions is {light: [position of its n-th channel]}. A light's channels
    are ordered by its lowest segment in them.
    """
    of_light = {}
    for order, channel in enumerate(area.get("channels", [])):
        lowest = {}
        for member in channel.get("members", []):
            light = ent2light.get(member.get("service", {}).get("rid"))
            if light is not None:
                lowest[light] = min(lowest.get(light, member.get("index", 0)), member.get("index", 0))
        for light, segment in lowest.items():
            of_light.setdefault(light, []).append((segment, order))
    channels, positions = [], {}
    for order, channel in enumerate(area.get("channels", [])):
        position = {axis: float(channel.get("position", {}).get(axis, 0)) for axis in "xyz"}
        sources = [(light, sorted(rows).index(row)) for light, rows in of_light.items() for row in rows if row[1] == order]
        channels.append((int(channel["channel_id"]), position, sources))
    for light, rows in of_light.items():
        positions[light] = [channels[order][1] for _segment, order in sorted(rows)]
    return channels, positions


def mirror_model(real_light, light_id, v2=None):
    """Return (modelid, protocol_cfg entries) for the mirror of a real bridge's light.

    A gradient light (the v2 API reports gradient.points_capable) keeps its
    real model when diyHue knows it as a gradient model, else the generic
    gradient strip. Other lights get a model by their type, as before.
    """
    cfg = {"modelid": real_light.get("modelid")}
    light_id = int(light_id)
    if v2 and light_id in v2["gradient"]:
        cfg["points_capable"] = v2["gradient"][light_id]
        if light_id in v2["segments"]:
            cfg["segments"] = v2["segments"][light_id]
        real = real_light.get("modelid")
        return (real if "gradient" in lightTypes.get(real, {}).get("state", {}) else "LCX004"), cfg
    modelid = "LCT015"
    if real_light.get("type") == "Dimmable light":
        modelid = "LWB010"
    elif real_light.get("type") == "Color temperature light":
        modelid = "LTW001"
    elif real_light.get("type") == "On/Off plug-in unit":
        modelid = "LOM001"
    elif real_light.get("type") == "Color light":
        modelid = "LLC010"
    return modelid, cfg


def apply_model(light, modelid, cfg):
    """Update an existing mirrored light from what the real bridge reports. Returns True on a change.

    The gradient points and segments are always taken over. The model is
    changed only to make a gradient light of a mirror that is not one yet:
    a model chosen in the web interface stays.
    """
    changed = False
    for key in ("modelid", "points_capable", "segments"):
        if key in cfg and light.protocol_cfg.get(key) != cfg[key]:
            light.protocol_cfg[key] = cfg[key]
            changed = True
    old = lightTypes.get(light.modelid, {})
    if "points_capable" in cfg and modelid in lightTypes and "gradient" not in old.get("state", {}):
        new = lightTypes[modelid]
        logging.info("hue: %s is a %s on the real bridge, model %s -> %s", light.name, cfg.get("modelid"), light.modelid, modelid)
        if light.config.get("archetype") == old.get("config", {}).get("archetype"):  # keep an icon the user chose
            light.config["archetype"] = new["config"]["archetype"]
        for key, value in new["state"].items():
            light.state.setdefault(key, deepcopy(value))
        light.dynamics = deepcopy(new["dynamics"])
        light.modelid = modelid
        changed = True
    return changed


def refresh_mirrors(lights, ip, user, v2=None):
    """Re-read the real bridge's lights and update their mirrors. Returns True on a change."""
    real = bridge_request("get", ip, "/api/" + user + "/lights").json()
    changed = False
    for light in lights:
        light_id = str(light.protocol_cfg.get("id"))
        if light.protocol == "hue" and isinstance(real.get(light_id), dict):
            changed = apply_model(light, *mirror_model(real[light_id], light_id, v2)) or changed
    return changed


def set_light(light, data):
    ip, path = light.protocol_cfg["ip"], _light_path(light) + "/state"
    payload = {}
    payload.update(data)
    color = {}
    if "xy" in payload:
        color["xy"] = payload["xy"]
        del(payload["xy"])
    elif "ct" in payload:
        color["ct"] = payload["ct"]
        del(payload["ct"])
    elif "hue" in payload:
        color["hue"] = payload["hue"]
        del(payload["hue"])
    elif "sat" in payload:
        color["sat"] = payload["sat"]
        del(payload["sat"])
    if len(payload) != 0:
        bridge_request("put", ip, path, json=payload)
    if len(color) != 0:
        bridge_request("put", ip, path, json=color)

def get_light_state(light):
    state = bridge_request("get", light.protocol_cfg["ip"], _light_path(light))
    return state.json()["state"]

def discover(detectedLights, credentials):
    if "hueUser" in credentials and len(credentials["hueUser"]) > 32:
        logging.debug("hue: <discover> invoked!")
        try:
            response = bridge_request("get", credentials["ip"], "/api/" + credentials["hueUser"] + "/lights")
            if response.status_code == 200:
                logging.debug(response.text)
                lights = json.loads(response.text)
                v2 = read_v2(credentials["ip"], credentials["hueUser"])
                for id, light in lights.items():
                    modelid, cfg = mirror_model(light, id, v2)
                    cfg.update({"ip": credentials["ip"], "hueUser": credentials["hueUser"], "id": id, "uniqueid": light["uniqueid"]})
                    detectedLights.append({"protocol": "hue", "name": light["name"], "modelid": modelid, "protocol_cfg": cfg})
        except Exception as e:
            logging.info("Error connecting to Hue Bridge: %s", e)
