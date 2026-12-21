#!/usr/bin/env python3
"""Daikin Onecta <-> Domoticz bridge v4.5 (self-contained, stdlib-only).

v4.5 (16-11-2026):
  - ELECTRICITY: per unit an RFXMeter-counter kWh meter
    'Daikin <Room> Electricity' (Domoticz sensor type 113).
    svalue = CUMULATIVE counter in Wh (the bridge keeps the counter in
    state.json). Source: consumptionData.value.electrical.{heating,cooling}.d
    - the d-array shifts every hour: the newest value minus the previous one
      is the consumption of the last hour, which is added to the cumulative
      counter. Domoticz computes increments + day/week/month history itself.
      Device + push ONLY when the model reports consumption. The FIRST
      version used sensor type 247 = Temp+Baro (wrong, 6 wrong devices
      cleaned up) - lesson: try unpretentious sensor types first
      (probe-energy-one.py).

v4.0 (13-11-2026):
  - FAN: per unit a selector device 'Daikin <Room> Fan'
    (Off hidden | 10=Auto | 20=Quiet | 30..70 = fixed 1..5).
    Pending-kind 'fan' PATCHes fanControl: currentMode (auto/quiet/fixed)
    and for fixed also modes/fixed/value. Per operation-mode: the PATCH goes
    to the ACTIVE mode (fallback heating/cooling/auto).
  - CONSUMPTION: consumptionData from the GET response is also read;
    'python3 daikin_domoticz_bridge.py --dump-consumption' prints the full
    consumption JSON per unit (test whether the model reports consumption).

Runs on the Domoticz Raspberry Pi. Each poll cycle:
  1. Refresh the Onecta access token (refresh token; rotates automatically)
  2. Fetch all gateway devices from the Onecta cloud (1 GET for ALL units)
  3. On first run, create virtual devices in Domoticz (Dummy hardware):
     temperature, setpoint, on/off switch and mode selector per unit
  4. Push room temperature, setpoint, on/off and mode to Domoticz
  5. Process pending entries (setpoint / on-off / mode) written by the
     dzVents script and PATCH them to Onecta
  6. Direct-push: in between (every 10 s) check for new pending entries;
     on an entry, PATCH immediately using the cached unit state (no extra GET,
     see rate limits: 200/day, 20/min - poll 600 s = 144/day)

Rate-limit behaviour:
  - Logs X-RateLimit-Remaining-day/-minute after every GET
  - HTTP 429: Retry-After is logged; pending entries stay in place and are
    retried next cycle (429s themselves also count against the budget)

Config: config.json in the same directory as this script.
"""
import json, os, sys, time, base64, urllib.request, urllib.parse, urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = os.path.join(HERE, "config.json")
STATE = os.path.join(HERE, "state.json")

AUTH_URL = "https://idp.onecta.daikineurope.com/v1/oidc/authorize"
TOKEN_URL = "https://idp.onecta.daikineurope.com/v1/oidc/token"
API = "https://api.onecta.daikineurope.com/v1"

# Selector levels: level 0 = Off (hidden), 10..50 = modes.
LEVEL_NAMES = "Off|Auto|Heat|Cool|Dry|Fan"
LEVEL_NAMES_OPTION = "Off|Auto|Heat|Cool|Dry|Fan"
LEVEL_BY_MODE = {"auto": 10, "heating": 20, "cooling": 30, "dry": 40, "fanOnly": 50}
MODE_BY_LEVEL = {v: k for k, v in LEVEL_BY_MODE.items()}

# Fan selector: level 0 = Off (hidden).
LEVEL_FAN_NAMES = "Off|Auto|Quiet|1|2|3|4|5"


def fan_level_from(current_mode, fixed_value):
    """(currentMode, fixed value) -> selector level; None = unknown."""
    if current_mode == "auto":
        return 10
    if current_mode == "quiet":
        return 20
    if current_mode == "fixed":
        try:
            v = int(fixed_value)
        except (TypeError, ValueError):
            return None
        if 1 <= v <= 5:
            return 20 + v * 10          # 1->30 ... 5->70
    return None


def fan_target_from_level(level):
    """Selector level -> (currentMode, fixed value); None = unknown."""
    if level == 10:
        return "auto", None
    if level == 20:
        return "quiet", None
    if level in (30, 40, 50, 60, 70):
        return "fixed", level // 10 - 2
    return None

SENSORTYPE = {"temp": 80, "setpoint": 8, "switch": 6, "selector": 1002, "fan": 1002, "energy": 113}

# Cache of the last poll cycle for the direct push (no extra GET needed).
CACHE = {"units": None}


def load(p, default):
    try:
        return json.load(open(p))
    except Exception:
        return default


def save(p, obj):
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1)
    os.replace(tmp, p)


cfg = load(CFG, {})
if not cfg.get("client_id"):
    sys.exit("config.json is missing or incomplete")

state = load(STATE, {"devices": {}})   # devices: {gatewayId: {dev_temp, dev_sp, dev_switch, dev_selector, ...}}


def http_json(url, data=None, headers=None, method=None, auth=None, timeout=30):
    h = dict(headers or {})
    if auth:
        h["Authorization"] = "Basic " + base64.b64encode(
            (auth[0] + ":" + auth[1]).encode()).decode()
    if data is not None and not isinstance(data, (bytes, str)):
        data = json.dumps(data).encode()
        h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def token_refresh():
    body = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": cfg["refresh_token"],
        "client_id": cfg["client_id"],
        "client_secret": cfg["client_secret"],
    }).encode()
    req = urllib.request.Request(TOKEN_URL, data=body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.loads(r.read())
    except urllib.error.HTTPError as e:
        # NEVER SystemExit: that kills the main loop. A plain Exception ->
        # the main loop prints the error and retries next cycle.
        raise RuntimeError("Token refresh failed (%s): %s" % (e.code, e.read()[:200]))
    if "access_token" not in d:
        raise RuntimeError("Token refresh failed: %s" % d)
    if d.get("refresh_token"):
        cfg["refresh_token"] = d["refresh_token"]
        save(CFG, cfg)
    return d["access_token"]


def _log_rate(headers):
    """Log the rate-limit budget (200/day, 20/min, sliding window)."""
    try:
        day = headers.get("X-RateLimit-Remaining-day")
        minute = headers.get("X-RateLimit-Remaining-minute")
        if day is not None or minute is not None:
            print("rate-limit: remaining day=%s minute=%s" % (day, minute))
    except Exception:
        pass


def onecta_get(token, path):
    req = urllib.request.Request(API + path,
                                 headers={"Authorization": "Bearer " + token})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            _log_rate(r.headers)
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 429:
            retry = e.headers.get("Retry-After") if e.headers else None
            print("Onecta GET %s: HTTP 429 (rate limit) - Retry-After=%s; "
                  "skipping this cycle" % (path, retry))
        else:
            print("Onecta GET %s failed: %s" % (path, e.code))
        raise


def onecta_patch(token, path, body):
    """PATCH contract per the Onecta docs:
    PATCH /gateway-devices/{id}/management-points/{embeddedId}/characteristics/{name}
    - temperatureControl: body {"path": "/operationModes/<mode>/setpoints/roomTemperature", "value": X}
    - onOffMode:          body {"value": "on"|"off"}
    - operationMode:      body {"value": "cooling"|"heating"|...}
    Response on success: 204. Returns (status, retry_after)."""
    req = urllib.request.Request(API + path, data=json.dumps(body).encode(),
                                 headers={"Authorization": "Bearer " + token,
                                          "Content-Type": "application/json"},
                                 method="PATCH")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            _log_rate(r.headers)
            return r.status, None
    except urllib.error.HTTPError as e:
        retry = e.headers.get("Retry-After") if e.headers else None
        print("Onecta PATCH %s failed: %s %s" % (path, e.code, e.read()[:150]))
        if e.code == 429 and retry:
            print("HTTP 429: Retry-After=%s - attempt skipped, entry stays in place" % retry)
        return e.code, retry


def domo(params):
    url = cfg["domoticz_url"].rstrip("/") + "/json.htm?" + urllib.parse.urlencode(params)
    headers = {}
    if cfg.get("domoticz_user") or cfg.get("domoticz_pass"):
        headers["Authorization"] = "Basic " + base64.b64encode(
            (cfg["domoticz_user"] + ":" + cfg["domoticz_pass"]).encode()).decode()
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        print("Domoticz call failed (%s): %s" % (e.code, params.get("param")))
        return {}


VALID_IDX = None  # idx's that ACTUALLY exist in Domoticz (fetched once at start)
FIRST_CYCLE = True  # v4.5: after every start, push the current counters once


def refresh_valid_idx():
    """Once per start: fetch the real device list so ensure_device can verify
    cached idx's. Without this check the bridge kept pushing to dead idx's
    after a device was deleted (state.json still named the old idx).
    type=command&param=getdevices is the working read route."""
    global VALID_IDX
    try:
        d = domo({"type": "command", "param": "getdevices"})
        VALID_IDX = set(str(x.get("idx")) for x in (d.get("result") or []))
        print("device list read: %d existing idx's (cache check active)" % len(VALID_IDX))
    except Exception as e:
        print("device list not readable (%s) - cache check skipped" % e)
        VALID_IDX = None


def ensure_device(gid, name, kind, label):
    """kind: 'temp' | 'setpoint' | 'switch' | 'selector' | 'fan'.
    Creates a virtual device if needed (and configures the selector)."""
    dev = state["devices"].get(gid, {})
    key = "dev_" + kind
    if dev.get(key):
        # v4.5: the cached idx may be dead (device deleted manually in
        # Domoticz); in that case recreate it instead of writing to a dead
        # idx forever.
        if VALID_IDX is not None and str(dev[key]) not in VALID_IDX:
            print("device idx %s (Daikin %s %s) no longer exists in Domoticz "
                  "- recreating" % (dev[key], name, label))
            dev.pop(key)
        else:
            return dev[key]
    r = domo({"type": "command", "param": "createvirtualsensor",
              "idx": cfg["domoticz_hw_idx"],
              "sensortype": SENSORTYPE[kind],
              "sensorname": "Daikin %s %s" % (name, label)})
    newid = r.get("idx")
    if not newid:
        print("Could not create %s device for %s: %s" % (kind, name, r))
        return None
    domo({"type": "command", "param": "renamedevice", "idx": newid,
          "name": "Daikin %s %s" % (name, label)})
    if kind in ("selector", "fan"):
        # Set the level labels via the frontend syntax (proven to work):
        # param=setused with lowercase 'options', base64-encoded. Format
        # exactly as Domoticz builds it internally (source:
        # www/app/DeviceLightEdit.js). If this fails, the mapping by level
        # number still works.
        names = LEVEL_FAN_NAMES if kind == "fan" else LEVEL_NAMES_OPTION
        try:
            options = ("LevelNames:%s;LevelActions:%s;SelectorStyle:0;LevelOffHidden:true"
                       % (names, "|".join([""] * (names.count("|") + 1))))
            opt_b64 = base64.b64encode(options.encode("utf-8")).decode("ascii")
            r2 = domo({"type": "command", "param": "setused", "idx": newid,
                       "name": "Daikin %s %s" % (name, label), "used": "true",
                       "options": opt_b64})
            if r2.get("status") != "OK":
                print("setused options for %s replied: %s (mapping stays by level number)" % (name, r2))
        except Exception as e:
            print("setused options for %s failed (%s) - mapping stays by level number" % (name, e))
    dev[key] = str(newid)
    state["devices"][gid] = dev
    save(STATE, state)
    print("device created: Daikin %s %s -> idx %s" % (name, label, newid))
    return dev[key]


def effective_sp(ccv, mode):
    """(setpoint, mode_used) for the current mode; falls back to heating/
    cooling/auto/any mode with a roomTemperature setpoint.
    Generic dry fix: in mode dry/fanOnly there is no roomTemperature
    setpoint, but the last known setpoint (from another mode) remains valid
    and visible. The returned mode is the mode the setpoint came from - the
    PATCH must be written to THAT mode (dry does not have the path in the
    cloud)."""
    om = ccv.get("operationModes", {})

    def g(m):
        return om.get(m, {}).get("setpoints", {}).get("roomTemperature", {}).get("value")

    v = g(mode)
    if v is not None:
        return v, mode
    for m in ("heating", "cooling", "auto"):
        v = g(m)
        if v is not None:
            return v, m
    for m in om:
        v = g(m)
        if v is not None:
            return v, m
    return None, mode


def energy_kwh_hour(cons, prev_d):
    """(newest hourly consumption kWh, newest d-array) from consumptionData.
    The d-array shifts every hour: new value at the last position. If prev_d
    is known and one shorter, the difference with the previous version is the
    new hourly value. Otherwise: sum of the array (only on first sight, as an
    initialised counter)."""
    try:
        el = cons["value"]["electrical"]
        tot = 0.0
        for m in ("heating", "cooling"):
            for x in (el.get(m, {}) or {}).get("d", []) or []:
                if x is not None:
                    tot += float(x)
        return tot, el
    except Exception:
        return None, None


def poll_once():
    token = token_refresh()
    devices = onecta_get(token, "/gateway-devices")
    units = []
    for g in devices:
        gid = g["id"]
        cc = next((m for m in g.get("managementPoints", [])
                   if m.get("managementPointType") == "climateControl"), None)
        if not cc:
            continue
        name = cc.get("name", {}).get("value", gid[:8])
        embedded_id = cc.get("embeddedId", "climateControl")
        sensory = cc.get("sensoryData", {}).get("value", {})
        room = sensory.get("roomTemperature", {}).get("value")
        outd = sensory.get("outdoorTemperature", {}).get("value")
        onoff = cc.get("onOffMode", {}).get("value")
        mode = cc.get("operationMode", {}).get("value")
        ccv = cc.get("temperatureControl", {}).get("value", {})
        sp, sp_mode = effective_sp(ccv, mode)
        fcv = cc.get("fanControl", {}).get("value", {})
        fom = fcv.get("operationModes", {})
        f_mode = None
        fcm = ffv = None
        if fom:
            f_mode = mode if mode in fom else next(
                (m for m in ("heating", "cooling", "auto") if m in fom),
                next(iter(fom), None))
            if f_mode:
                fs = fom.get(f_mode, {}).get("fanSpeed", {})
                fcm = fs.get("currentMode", {}).get("value")
                ffv = fs.get("modes", {}).get("fixed", {}).get("value")
        units.append({"gid": gid, "name": name, "embeddedId": embedded_id,
                      "room": room, "outdoor": outd,
                      "on": onoff, "mode": mode, "sp": sp, "sp_mode": sp_mode,
                      "has_fan": bool(fom), "f_mode": f_mode,
                      "fan_mode": fcm, "fan_fixed": ffv,
                      "fan_level": fan_level_from(fcm, ffv),
                      "fan_full": fcv,
                      "kwh": energy_kwh_hour(cc.get("consumptionData"), None)[0],
                      "consumption": cc.get("consumptionData")})
    return token, units


def push_to_domoticz(u, skip=()):
    if u["gid"] in skip:
        return  # just patched it ourselves; the next cycle confirms the value
    dt = ensure_device(u["gid"], u["name"], "temp", "Temperature")
    dsp = ensure_device(u["gid"], u["name"], "setpoint", "Setpoint")
    dsw = ensure_device(u["gid"], u["name"], "switch", "On/Off")
    dsel = ensure_device(u["gid"], u["name"], "selector", "Mode")
    dfan = ensure_device(u["gid"], u["name"], "fan", "Fan") if u.get("has_fan") else None
    # v4.5: filter energy units? cfg.energy_units = list of room names
    # (e.g. ["Huiskamer"]); without the key, EVERY unit with consumption gets
    # a meter.
    _eu = cfg.get("energy_units")
    _wilt_energy = u.get("kwh") is not None and (not _eu or u["name"] in _eu)
    de = (ensure_device(u["gid"], u["name"], "energy", "Electricity")
          if _wilt_energy else None)
    if dt and u["room"] is not None:
        domo({"type": "command", "param": "udevice", "idx": dt,
              "nvalue": 0, "svalue": "%.1f" % float(u["room"])})
    if dsp and u["sp"] is not None:
        domo({"type": "command", "param": "udevice", "idx": dsp,
              "nvalue": 0, "svalue": str(u["sp"])})
    if dsw and u["on"] in ("on", "off"):
        domo({"type": "command", "param": "udevice", "idx": dsw,
              "nvalue": 1 if u["on"] == "on" else 0, "svalue": "0"})
    if dsel and u["mode"] in LEVEL_BY_MODE:
        domo({"type": "command", "param": "udevice", "idx": dsel,
              "nvalue": 0, "svalue": str(LEVEL_BY_MODE[u["mode"]])})
    if dfan and u.get("fan_level"):
        domo({"type": "command", "param": "udevice", "idx": dfan,
              "nvalue": 0, "svalue": str(u["fan_level"])})
    if de and u.get("kwh") is not None:
        # RFXMeter counter (sensor type 113): svalue = CUMULATIVE Wh.
        # Each cycle, compare the d-array sum with the previous one; growth =
        # consumption of the last hours, added to the counter. Push only when
        # the counter grows (never decrease it: the cloud sum can go backwards
        # on a reset; the counter is never lowered in that case).
        som = float(u["kwh"])
        prev_som = state.get("kwh_som", {}).get(u["gid"])
        teller = float(state.get("kwh_teller", {}).get(u["gid"], 0.0))
        if prev_som is None:
            # first time: start the counter at the current sum (= 'from now on')
            teller = som
            delta = 0.0
        elif som > prev_som + 0.0005:
            delta = som - prev_som
            teller += delta
        else:
            delta = 0.0
        state.setdefault("kwh_som", {})[u["gid"]] = som
        state.setdefault("kwh_teller", {})[u["gid"]] = teller
        save(STATE, state)
        if delta > 0.0005 or FIRST_CYCLE:
            # on (re)creation or right after a restart, push the starting
            # value immediately so the device is not empty until the next
            # hourly shift
            domo({"type": "command", "param": "udevice", "idx": de,
                  "nvalue": 0, "svalue": "%.0f" % (teller * 1000.0)})  # Wh


PENDING = cfg.get("pending_file",
                  os.path.join(os.path.expanduser("~"), "temp", "daikin-pending.jsonl"))
# NOTE: the dzVents relay script (domoticz-daikin-setpoint-dzvents.lua) writes
# to its own hardcoded PENDING path — both MUST point to the same file.
# Use a shared stable path (e.g. /home/pi/daikin-bridge/temp/daikin-pending.jsonl)
# set explicitly in config.json (pending_file) AND in the dzVents script;
# avoid /tmp (Domoticz/root vs bridge/user may not share it consistently).


def ensure_pending():
    """Self-healing: the file always exists and is readable by the bridge.
    If Domoticz (as root) recreates the file with tight permissions, the
    bridge replaces it with its own 0666 version."""
    try:
        os.makedirs(os.path.dirname(PENDING), exist_ok=True)
    except Exception:
        pass
    for _ in range(2):
        if not os.path.exists(PENDING):
            try:
                with open(PENDING, "a"):
                    pass
                os.chmod(PENDING, 0o666)
                print("pending file created: %s (0666)" % PENDING)
                return
            except Exception as e:
                print("could not create pending file (%s)" % e)
                return
        if os.access(PENDING, os.R_OK):
            return
        # Do NOT delete an unreadable file: Domoticz (root) sometimes writes
        # entries into it with overly tight permissions (umask 0600).
        # Historically the file was discarded here and entries were silently
        # lost. Now: leave it in place and retry next cycle; the dzVents
        # script chmods the file to 0666 after every write.
        try:
            st = os.stat(PENDING)
            print("pending file unreadable (mode=%o uid=%d) - leaving it for next cycle"
                  % (st.st_mode & 0o777, st.st_uid))
        except Exception:
            print("pending file unreadable - leaving it for next cycle")
        return


def pending_has_content():
    """True if the pending file contains at least one non-empty line."""
    try:
        with open(PENDING) as f:
            return any(line.strip() for line in f)
    except Exception:
        return False


def read_pending_entries():
    """Read entries; unparseable lines are returned as a failed marker so the
    file is not wiped (the entry stays in place)."""
    ensure_pending()
    if not os.path.exists(PENDING):
        return [], False
    entries = []
    failed = False
    try:
        with open(PENDING) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(json.loads(line))
                except Exception:
                    failed = True
                    print("pending line unreadable (kept in place): %r" % line[:120])
    except Exception as e:
        print("pending file not readable (%s) - retry next cycle" % e)
        return [], True
    return entries, failed


def apply_pending(token, units, direct=False):
    """Process pending entries from the dzVents script. Supported kinds:
    - setpoint (default, backwards compatible): {"name": "... Setpoint", "value": 21.5}
    - onoff:  {"name": "... On/Off", "value": "on"|"off"}
    - mode:   {"name": "... Mode", "value": 10..50 (selector level)}
    The cloud value acts as a guard: an entry equal to the cloud value (an
    echo of our own push) is skipped. The file is only wiped when ALL entries
    have been processed; failed entries stay in place.
    direct=True: uses cached unit state (no GET needed in this cycle)."""
    entries, parse_failed = read_pending_entries()
    if not entries and not parse_failed:
        return set()
    updated = set()
    failed = parse_failed
    for e in entries:
        try:
            kind = e.get("kind", "setpoint")
            name = e.get("name", "")
            value = e.get("value")
        except Exception:
            continue
        matched = False
        for u in units:
            gid = u["gid"]
            if kind == "setpoint" and name == "Daikin %s Setpoint" % u["name"]:
                try:
                    target = round(float(value) * 2) / 2.0
                except Exception:
                    matched = True
                    continue
                if u["sp"] is not None and abs(target - float(u["sp"])) < 0.25:
                    matched = True
                    continue  # the cloud already has this value (echo) -> don't send
                # PATCH to the mode in which the setpoint exists: for dry/
                # fanOnly that is the fallback mode (the actual mode's path
                # does not exist).
                mode = u.get("sp_mode") or u["mode"] or "auto"
                body = {"path": "/operationModes/%s/setpoints/roomTemperature" % mode,
                        "value": target}
                print("%s: setpoint -> %.1f sending to Onecta (PATCH)..." % (u["name"], target))
                st, _ = onecta_patch(token,
                                     "/gateway-devices/%s/management-points/%s/characteristics/temperatureControl"
                                     % (gid, u["embeddedId"]), body)
                print("%s: setpoint -> %.1f sent to Onecta (HTTP %s)" % (u["name"], target, st))
                if st == 204:
                    updated.add(gid)
                    u["sp"] = target  # update cache: prevents echo-PATCH
                else:
                    failed = True
                matched = True
            elif kind == "onoff" and name == "Daikin %s On/Off" % u["name"]:
                target = str(value).lower()
                if target not in ("on", "off"):
                    matched = True
                    continue
                if u["on"] == target:
                    matched = True
                    continue  # echo
                print("%s: on/off -> %s sending to Onecta (PATCH)..." % (u["name"], target))
                st, _ = onecta_patch(token,
                                     "/gateway-devices/%s/management-points/%s/characteristics/onOffMode"
                                     % (gid, u["embeddedId"]), {"value": target})
                print("%s: on/off -> %s sent to Onecta (HTTP %s)" % (u["name"], target, st))
                if st == 204:
                    updated.add(gid)
                    u["on"] = target
                else:
                    failed = True
                matched = True
            elif kind == "fan" and name == "Daikin %s Fan" % u["name"]:
                try:
                    level = int(float(value))
                except Exception:
                    matched = True
                    continue
                target_mode_c, fixed_v = fan_target_from_level(level)
                if not target_mode_c:
                    print("%s: fan level %s unknown (skipped)" % (u["name"], level))
                    matched = True
                    continue
                if u.get("fan_level") == level:
                    matched = True
                    continue  # echo
                fmode = u.get("f_mode") or "heating"
                print("%s: fan -> level %s (%s%s) sending to Onecta (PATCH)..."
                      % (u["name"], level, target_mode_c,
                         " %d" % fixed_v if fixed_v else ""))
                # v4.4 ORDER: for fixed, FIRST set
                # currentMode=fixed, THEN the value. A value-first write (v4.3)
                # does return 204 but is IGNORED by the cloud as long as
                # currentMode is not set to fixed (the unit stayed on default
                # speed 5, then hung in the app on the default speed). This is
                # the well-known Homey behaviour: writes to an inactive mode
                # are accepted but not applied. Earlier mode-first
                # seemed to be the bug, but that was only because the value
                # PATCH then used the wrong /value path (HTTP 400) and was
                # therefore never applied. The v4.3 path fix stays:
                # .../fanSpeed/modes/fixed (without /value).
                st = None
                if target_mode_c == "fixed":
                    st, _ = onecta_patch(
                        token,
                        "/gateway-devices/%s/management-points/%s/characteristics/fanControl"
                        % (gid, u["embeddedId"]),
                        {"path": "/operationModes/%s/fanSpeed/currentMode" % fmode,
                         "value": target_mode_c})
                    if st == 204:
                        st, _ = onecta_patch(
                            token,
                            "/gateway-devices/%s/management-points/%s/characteristics/fanControl"
                            % (gid, u["embeddedId"]),
                            {"path": "/operationModes/%s/fanSpeed/modes/fixed" % fmode,
                             "value": fixed_v})
                else:
                    st, _ = onecta_patch(
                        token,
                        "/gateway-devices/%s/management-points/%s/characteristics/fanControl"
                        % (gid, u["embeddedId"]),
                        {"path": "/operationModes/%s/fanSpeed/currentMode" % fmode,
                         "value": target_mode_c})
                print("%s: fan -> level %s sent to Onecta (HTTP %s)"
                      % (u["name"], level, st))
                if st == 204:
                    updated.add(gid)
                    u["fan_level"] = level
                    u["fan_mode"] = target_mode_c
                    u["fan_fixed"] = fixed_v
                elif st == 400:
                    # Onecta structurally rejects the value (the unit may not
                    # support this level, e.g. fixed without a modes schema).
                    # Leaving the entry in place means endless retries +
                    # rate-budget destruction: so give up here for good and
                    # let the entry disappear.
                    print("%s: fan level %s refused by unit (HTTP 400) "
                          "- entry removed, not retried" % (u["name"], level))
                    matched = True
                else:
                    failed = True
                matched = True
            elif kind == "mode" and name == "Daikin %s Mode" % u["name"]:
                try:
                    level = int(float(value))
                except Exception:
                    matched = True
                    continue
                target_mode = MODE_BY_LEVEL.get(level)
                if not target_mode:
                    print("%s: mode level %s unknown (skipped)" % (u["name"], level))
                    matched = True
                    continue
                if u["mode"] == target_mode:
                    matched = True
                    continue  # echo
                print("%s: mode -> %s sending to Onecta (PATCH)..." % (u["name"], target_mode))
                st, _ = onecta_patch(token,
                                     "/gateway-devices/%s/management-points/%s/characteristics/operationMode"
                                     % (gid, u["embeddedId"]), {"value": target_mode})
                print("%s: mode -> %s sent to Onecta (HTTP %s)" % (u["name"], target_mode, st))
                if st == 204:
                    updated.add(gid)
                    u["mode"] = target_mode
                else:
                    failed = True
                matched = True
        if not matched:
            print("pending entry without a match (skipped): %r" % e)
    if not failed and not direct:
        # WIPE the file instead of deleting it: the bridge's version (0666,
        # owned by pi) keeps existing and dzVents (root) simply appends to it.
        # Deleting would force dzVents to recreate it as root with an
        # unreadable umask - exactly how entries were silently lost before.
        try:
            with open(PENDING, "w"):
                pass
        except Exception:
            pass
    elif not failed and direct:
        try:
            with open(PENDING, "w"):
                pass
        except Exception:
            pass
    return updated


def main():
    if "--dump-consumption" in sys.argv:
        # One-off test: print the consumptionData and fanControl nodes per
        # unit so we know what the model reports/accepts.
        token, units = poll_once()
        for u in units:
            print("=== %s ===" % u["name"])
            print("--- consumptionData ---")
            print(json.dumps(u.get("consumption"), indent=1))
            print("--- fanControl ---")
            print(json.dumps(u.get("fan_full"), indent=1))
        return
    once = "--once" in sys.argv
    direct_enabled = not once and cfg.get("direct_push", True)
    print("=== daikin-bridge v4.5 (fan + electricity consumption) start | pending file: %s ===" % PENDING)
    refresh_valid_idx()
    while True:
        try:
            token, units = poll_once()
            CACHE["units"] = units
            updated = apply_pending(token, units)
            for u in units:
                cons = u.get("consumption")
                print("%-20s room %.1fC  setpoint %s  mode %s (%s)  fan=%s  consumption=%s  kwh24h=%s"
                      % (u["name"], u["room"] or -99, u["sp"], u["mode"], u["on"],
                         u.get("fan_level"), "yes" if cons else "no",
                         "%.1f" % u["kwh"] if u.get("kwh") is not None else "-"))
                push_to_domoticz(u, skip=updated)
        except SystemExit:
            raise
        except Exception as e:
            print("Cycle error: %s" % e)
            CACHE["units"] = None  # no direct push on stale/incomplete state
        FIRST_CYCLE = False  # starting counters have now been checked at least once
        if once:
            break
        poll = int(cfg.get("poll_seconds", 600))
        next_t = time.time() + poll
        # Fast wait: check for new pending entries every 10 s; on an entry,
        # PATCH IMMEDIATELY using cached unit state (1 PATCH, 0 GET).
        while time.time() < next_t:
            time.sleep(10)
            if not direct_enabled or not CACHE.get("units"):
                continue
            if not pending_has_content():
                continue
            try:
                t2 = token_refresh()
                apply_pending(t2, CACHE["units"], direct=True)
            except Exception as e:
                print("Direct-push error: %s" % e)


if __name__ == "__main__":
    main()
