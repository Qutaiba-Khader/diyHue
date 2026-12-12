import json
import logManager
import requests
import urllib3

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
                for id, light in lights.items():
                    modelid = "LCT015"
                    if light["type"] == "Dimmable light":
                        modelid = "LWB010"
                    elif light["type"] == "Color temperature light":
                        modelid = "LTW001"
                    elif light["type"] == "On/Off plug-in unit":
                        modelid = "LOM001"
                    elif light["type"] == "Color light":
                        modelid = "LLC010"
                    detectedLights.append({"protocol": "hue", "name": light["name"], "modelid": modelid, "protocol_cfg": {"ip": credentials["ip"], "hueUser": credentials["hueUser"], "modelid": light["modelid"], "id": id, "uniqueid": light["uniqueid"]}})
        except Exception as e:
            logging.info("Error connecting to Hue Bridge: %s", e)
