# Daikin Onecta ↔ Domoticz Bridge

A self-contained Python bridge (stdlib only, no dependencies) that mirrors all Daikin units from the **Daikin Onecta cloud** into **Domoticz**: temperature, setpoints, mode, fan, per-unit energy consumption — plus a write route so you can control your air conditioners from Domoticz (UI or dzVents).

Born from practice: one installation with multiple Onecta gateways/units, safely within the **Onecta API limits (200 calls/day, 20 calls/min per gateway)**, with push-on-change writes and automatic token rotation.

> Originated by [@VarletNL](https://github.com/VarletNL) — runs daily in production in a home installation with 6 units.

> **Note for existing users:** device names use English suffixes (`On/Off`, `Fan`, `Temperature`, `Electricity`). If you previously ran an older Dutch-language version of this bridge, rename your existing Domoticz devices (or update `state.json`) so the names match again.

## What does the bridge do?

- **Read (poll):** every `poll_seconds` (default 600 s = 10 min) a single Onecta GET fetches **all units of all gateways at once**. That costs 1 call per cycle → 144 calls/day, well within the 200/day budget.
- **Write (push-on-change):** changes made in Domoticz (via the UI or dzVents) are pushed to Onecta (PATCH) through a pending file. Only real changes, so typically a few to a few dozen calls per day.
- **Rate limiting:** on HTTP 429 the bridge waits politely (Retry-After aware) and then continues normally.

### Devices per unit

| Device | Type | Function |
|---|---|---|
| `Daikin <Room>` | Temp+Hum | current room temperature |
| `Daikin <Room> Setpoint` | Setpoint | target temperature (writable) |
| `Daikin <Room> On/Off` | Switch | on/off (writable) |
| `Daikin <Room> Mode` | Selector | auto/heat/cool/dry/fan (writable) |
| `Daikin <Room> Fan` | Selector | auto + fixed speeds (writable) |
| `Daikin <Room> Electricity` | kWh meter | cumulative consumption per unit (Wh) |

Existing devices are recognized and reused after a restart (linked via `domoticz_hw_idx` and device names).

## Installation (step by step)

### Step 1 — Create an Onecta developer account

1. **Check the prerequisites.** You need a Daikin account with your units paired in the **Onecta app** (phone). The developer portal account must use the **same email address and the same login method** (e.g. the same Google account) as the Onecta app — a mismatch is the #1 cause of "everything works but my devices never show up".
2. **Create the developer account** on the [Daikin Developer portal](https://developer.cloud.daikineurope.com/) ("Sign up"). Verify your e-mail address if the portal asks for it.
3. **Create an application.** Log in, go to the account menu (top right) → **My Apps** → **New app**:
   - **Application name:** any label (e.g. `domoticz-bridge`) — purely for your own overview.
   - **Auth strategy:** only one option exists, **Onecta OIDC** — leave it as is.
   - **Redirect URI:** where the browser lands after you grant permission. The bridge never listens on this URL — it only needs to be a valid, stable web address you can open once. Pick one you control (e.g. the base URL of your Domoticz dashboard, or any page on a domain you own) and enter it **exactly**; the portal validates the scheme/URL format.
4. **Copy the credentials.** After saving, the app page shows a `client_id` and `client_secret`. Copy both — you need them in Step 3 (`config.json`). The secret is shown only once per app; if you lose it you can regenerate it on the app page.
5. **Run the one-time authorization (authorization-code flow).** Build this URL, replacing `<CLIENT_ID>` and `<REDIRECT_URI>` (URL-encoded) with your own values, open it in a browser and log in with your Daikin/Onecta account:

   ```
   https://idp.onecta.daikineurope.com/v1/oidc/authorize?response_type=code&scope=openid%20onecta:basic.integration%20offline_access&client_id=<CLIENT_ID>&redirect_uri=<REDIRECT_URI>
   ```

   - **The `redirect_uri` in this URL must be percent-encoded**, e.g. `https://example.com/` becomes `https%3A%2F%2Fexample.com%2F` (in a shell, `urlencode`/`jq -rn '@uri'` or any online encoder does this). The IdP compares the value **exactly** against the URI registered on the app — scheme, host and trailing slash must all match, and an unencoded URL (`:` and `/` bare) is rejected with `invalid_request: "The redirect URI ... did not match a registered redirect URI"`. Register the URI in the developer portal with the full `https://` scheme for the same reason.

   - On the permission page, **tick the consent checkbox** (you are granting this app access to your devices) and click **I agree**.
   - The browser is redirected to your `redirect_uri` with `?code=st2.s.…` (or `&code=…`) appended to the URL. **Copy the entire `code` value from the address bar** — the page itself may show an error; that does not matter, only the URL counts.
6. **Exchange the code for a refresh token** (one POST, within minutes — the code expires quickly):

   ```bash
   curl -X POST https://idp.onecta.daikineurope.com/v1/oidc/token \
     -H "Content-Type: application/x-www-form-urlencoded" \
     --data-urlencode "grant_type=authorization_code" \
     --data-urlencode "client_id=<CLIENT_ID>" \
     --data-urlencode "client_secret=<CLIENT_SECRET>" \
     --data-urlencode "code=<CODE>" \
     --data-urlencode "redirect_uri=<REDIRECT_URI>"
   ```

   The JSON response contains a `refresh_token` — copy it into `config.json` (Step 3).

   > **Windows note:** the `curl.exe` that ships with Windows understands neither the `-H` header syntax above nor `--data-urlencode`. Install genuine curl (e.g. from curl.se) or run this POST from WSL/Git Bash/Linux instead. If the authorization **code expires before you get to this step** (it is valid for only a few minutes), just re-run step 5 and use the fresh code — the app registration, `client_id` and `client_secret` stay valid, so there is no need to redo the setup from the beginning.

   > **Run the authorization on the bridge host.** The resulting `refresh_token` is meant for the machine that actually runs the bridge — do the one-time authorization and the token exchange there (e.g. on the Pi itself, over SSH), and copy the `refresh_token` straight into that machine's `config.json`. Authorizing on a different machine (e.g. your Windows desktop) and pasting the token over afterwards is the most common cause of a bridge that starts fine but never gets a valid token.

> **Token rotation:** the bridge renews the access token itself using the refresh token. Onecta rotates the refresh token on every refresh — the bridge automatically writes the new token back to `config.json`. Consequences:
> - Only **one** consumer may use these credentials. A second script/app using the same `client_id`/`refresh_token` invalidates the token for the other. (The Onecta phone app is unaffected — it has its own session.)
> - Never keep working copies of `config.json` elsewhere: restoring an old copy after a rotation kills the token and forces a full re-authorization.

> **Troubleshooting this step:** `invalid_grant` on the token exchange → the code was already used, expired, or the `redirect_uri` in the POST differs even slightly from the one registered on the app. Empty device list later → developer-account email/login method differs from the Onecta app (see step 1).

### Step 2 — Put the files on the Pi/host

```bash
# e.g. in your home directory
mkdir ~/daikin-bridge && cd ~/daikin-bridge
# copy into it: daikin_domoticz_bridge.py, daikin-bridge.service,
# config.example.json, domoticz-daikin-setpoint-dzvents.lua
```

### Step 3 — Fill in the config

```bash
cp config.example.json config.json
nano config.json
```

| Field | Meaning |
|---|---|
| `client_id` / `client_secret` | from the Onecta developer portal |
| `refresh_token` | from the one-time OAuth authorization (step 1) |
| `domoticz_url` | e.g. `http://127.0.0.1:8080` |
| `domoticz_user` / `domoticz_pass` | Domoticz credentials |
| `domoticz_hw_idx` | idx of the Daikin "hardware" in Domoticz (see step 4) |
| `poll_seconds` | poll interval; 600 s = 144 GET/day (recommended) |

> **Don't forget `domoticz_hw_idx`:** the bridge creates all devices under this hardware entry itself. First create an empty hardware entry in Domoticz (Setup → Hardware → type "Dummy (Does nothing, use scripts only)") and fill in its idx.

### Step 4 — First start (creating devices)

```bash
python3 daikin_domoticz_bridge.py
```

The bridge logs which devices it creates or recognizes per unit. Once everything is there, Ctrl+C and move on to systemd.

### Step 5 — systemd (user) service

```bash
mkdir -p ~/.config/systemd/user
cp daikin-bridge.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now daikin-bridge
journalctl --user -u daikin-bridge -f   # live log
```

The log also exists as a file: `~/daikin-bridge/bridge.log`.

### Step 6 — Writes from Domoticz (dzVents relay)

The bridge reads changes from a pending file (default `~/temp/daikin-pending.jsonl`, configurable via `pending_file` in `config.json`). Place the included `domoticz-daikin-setpoint-dzvents.lua` as a dzVents event in Domoticz (Setup → More options → Events → Lua → dzVents) and adjust the `DEVICES` list to match your device names. **The `PENDING` path in the dzVents script must be the same file as the bridge's `pending_file`** — use a shared, stable path (e.g. `/home/pi/daikin-bridge/temp/daikin-pending.jsonl`) in both, not `/tmp`.

From then on, the Setpoint/On-Off/Mode/Fan devices work in the Domoticz UI and via dzVents/HTTP-direct, and the bridge pushes the change to Onecta.

## Troubleshooting

| Symptom | Meaning / solution |
|---|---|
| `Token refresh failed (401)` | refresh token expired/revoked → authorize again (step 1) and replace the `refresh_token` |
| `Token refresh failed (4xx)` | check `client_id`/`client_secret` |
| Devices are not created | check `domoticz_hw_idx`, Domoticz credentials, and whether the hardware entry exists |
| Setpoint does "nothing" | the change is not reaching the pending file → dzVents script not active, device names do not match exactly, or the `PENDING` paths in the dzVents script and the bridge's `pending_file` config differ |
| Change pushed but unit doesn't follow | check `bridge.log` — Onecta sometimes accepts writes on a unit that is not in the right mode (e.g. fan fix requires mode set to "fan") |
| 429 in the log | increase the poll interval (e.g. 900 s) or remove a second Onecta consumer |

### Known details/lessons (handled in the code)

- **Fixed-fan write order:** with `fanSpeed/modes/fixed`, first set `currentMode=fixed`, THEN the value — otherwise the write is accepted (204) but ignored by the cloud.
- **dzVents→pending file:** after writing, `chmod 666` on the pending file (Domoticz often runs as root, the bridge as a user — without chmod, entries get lost).
- **Bridge echo loop:** the bridge updates devices via Domoticz's `udevice` route, which does not fire the dzVents script — no loops.

## Rate-limit calculations

- Poll 600 s → `24×60×60/600 = 144` GET/day; 1 GET fetches all gateways/units at once.
- Writes are push-on-change; typically < 20/day.
- Budget of 200/day → **~40+ calls/day of headroom**. Keep in mind other consumers of your Onecta account (the app included).

## License

MIT — see [LICENSE](LICENSE). Use at your own risk; this is not an official Daikin product.
