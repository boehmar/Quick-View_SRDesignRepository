"""
Quick-View backend (Flask). Serves /api/status for the GUI in index.html.

This file does no checking of its own. It calls the team's scripts:
  - network_monitoring.check_network()        -> "Network" card
  - external_monitoring/*_status.py           -> GitHub, Slack, Dropbox cards
  - internal_monitoring/internal_service_monitor.py
                                              -> one card per entry in internal_services.json
  - check_vpn() (below)                       -> "VPN" card

JSON shape is unchanged, so index.html works as-is:
  {"services": [{service_name, status, description, affected, latency, online}, ...],
   "last_checked": "..."}
index.html colors the badge from the status text:
  contains "operational" = green, "degraded"/"maintenance" = yellow, "outage" = red, else gray.
"""

import json
import logging
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import psutil
from flask import Flask, jsonify
from flask_cors import CORS

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# The team's monitor scripts import each other by bare name, so their folders go on the path.
for _folder in ("external_monitoring", "internal_monitoring"):
    sys.path.insert(0, os.path.join(BASE_DIR, _folder))

import network_monitoring  # noqa: E402
from dropbox_status import get_dropbox_status  # noqa: E402
from github_status import get_github_status  # noqa: E402
from internal_service_monitor import check_internal_service  # noqa: E402
from service_profile import ServiceProfile  # noqa: E402
from slack_status import get_slack_status  # noqa: E402

app = Flask(__name__)
CORS(app)
log = logging.getLogger("quickview")

# To support another public app, write its monitor in external_monitoring/ and add it here.
EXTERNAL = {
    "GitHub": get_github_status,
    "Slack": get_slack_status,
    "Dropbox": get_dropbox_status,
}

# internal_services.json lives next to the .exe when packaged (the exe's own bundle is a
# temporary folder that is wiped on every launch), or next to this file when run from source.
APP_DIR = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else BASE_DIR
INTERNAL_CONFIG = os.path.join(APP_DIR, "internal_services.json")

EXTERNAL_TTL = 60  # seconds: don't hammer status APIs when the user mashes Refresh
_cache: dict = {}  # service name -> (timestamp, card)

STATE_TO_STATUS = {"ok": "Operational", "degraded": "Degraded", "down": "Major Outage"}


def _card(name, status, description, affected=None, latency=None, online=True) -> dict:
    return {
        "service_name": name,
        "status": status,
        "description": description,
        "affected": affected or [],
        "latency": latency,   # must be None (JSON null), never missing: index.html tests !== null
        "online": online,
    }


def _unknown_card(name: str) -> dict:
    return _card(name, "Unknown", "This check hit an unexpected problem.", online=False)


def _safe(name: str, fn, *args) -> dict:
    """A crash in one check must not take down the whole dashboard."""
    try:
        return fn(*args)
    except Exception:  # noqa: BLE001
        log.exception("check failed: %s", name)
        return _unknown_card(name)


# --------------------------------------------------------------------------
# Network (network_monitoring.py)
# --------------------------------------------------------------------------

def check_network_card() -> dict:
    result = network_monitoring.check_network()
    d = result["details"]
    friendly = network_monitoring.friendly_error

    flagged = []
    for r in d["internet_by_ip"] + d["dns"]:
        if not r["ok"]:
            flagged.append(f"{r.get('target') or r.get('name')}: {friendly(r.get('kind'))}")
    h = d["http"]
    if not h["ok"]:
        flagged.append(f"Test web page: {friendly(h.get('kind'))}")
    elif not h.get("expected_content"):
        flagged.append("Test web page: sign-in or proxy page returned")

    times = [r["ms"] for r in d["internet_by_ip"] if r["ok"]]
    if not times and h["ok"]:
        times = [h["ms"]]

    return _card(
        "Network",
        STATE_TO_STATUS.get(result["state"], "Unknown"),
        d["summary"],
        affected=flagged,
        latency=min(times) if times else None,
        online=result["state"] != "down",
    )


# --------------------------------------------------------------------------
# VPN
# --------------------------------------------------------------------------

# Matched against adapter names. "tap" is bounded so it doesn't match e.g. "Laptop".
VPN_PATTERNS = [re.compile(p, re.I) for p in (
    r"nord", r"wireguard", r"openvpn", r"warp", r"tailscale", r"wintun", r"vpn",
    r"anyconnect", r"globalprotect", r"pangp", r"forti", r"zscaler", r"proton",
    r"mullvad", r"(^|[^a-z])tap([^a-z]|$)",
)]


def detect_vpn_adapters() -> list:
    """Return [(adapter_name, is_up)] for adapters that look like VPN adapters."""
    return [(name, stats.isup)
            for name, stats in psutil.net_if_stats().items()
            if any(p.search(name) for p in VPN_PATTERNS)]


def check_vpn(network_status: str, adapters=None) -> dict:
    """
    Having a VPN is normal, not an outage. It is only flagged when a VPN is connected
    AND the network checks are failing, and even then the wording says "may".
    """
    adapters = detect_vpn_adapters() if adapters is None else adapters
    active = [name for name, up in adapters if up]

    if not adapters:
        return _card("VPN", "Operational", "No VPN detected. If you expect to be on a VPN, connect it first.")
    if not active:
        return _card("VPN", "Operational", "VPN software is installed but not connected.")
    if network_status == "Operational":
        return _card("VPN", "Operational", "VPN is connected and network checks are passing.", affected=active)
    return _card(
        "VPN", "Degraded",
        "A VPN is connected but network checks are failing. If this started after connecting, "
        "try disconnecting and reconnecting the VPN.",
        affected=active,
    )


# --------------------------------------------------------------------------
# External services (external_monitoring/)
# --------------------------------------------------------------------------

def check_external_card(name: str, func) -> dict:
    cached = _cache.get(name)
    if cached and time.time() - cached[0] < EXTERNAL_TTL:
        return cached[1]

    start = time.perf_counter()
    data = func().to_dict()  # ServiceResult -> dict
    latency = int((time.perf_counter() - start) * 1000)

    if data.get("api_success") is False:
        # We couldn't reach the status page, so we know nothing about the service.
        log.warning("%s status API error: %s", name, data.get("error"))
        return _card(name, "Unknown",
                     f"Couldn't check {name}'s status page, so its outage status is unknown.",
                     online=False)  # not cached: the next refresh retries

    status = data.get("status") or "Unknown"
    components = data.get("affected_components") or []
    if status == "Operational" and (data.get("active_incident") or components):
        status = "Degraded"  # headline is green but something is open

    if data.get("incident_title"):
        desc = data["incident_title"]
    elif data.get("maintenance"):
        desc = f"{name} has maintenance in progress."
    elif status == "Operational":
        desc = f"{name} reports all systems operational."
    else:
        desc = f"{name} is reporting a problem."

    card = _card(name, status, desc, affected=components, latency=latency, online=True)
    _cache[name] = (time.time(), card)
    return card


# --------------------------------------------------------------------------
# Internal services (internal_monitoring/, configured in internal_services.json)
# --------------------------------------------------------------------------

def load_internal_profiles() -> list:
    """Read internal_services.json each request so edits apply without a restart."""
    if not os.path.exists(INTERNAL_CONFIG):
        return []
    try:
        with open(INTERNAL_CONFIG, encoding="utf-8") as fh:
            entries = json.load(fh)
    except (OSError, ValueError):
        log.exception("could not read %s", INTERNAL_CONFIG)
        return []

    profiles = []
    for e in entries if isinstance(entries, list) else []:
        try:
            profiles.append(ServiceProfile(
                service_name=e["service_name"], hostname=e["hostname"],
                url=e["url"], timeout=int(e.get("timeout", 10))))
        except (KeyError, TypeError, ValueError):
            log.warning("skipping bad internal service entry: %r", e)
    return profiles


def _run_internal(profile) -> dict:
    return check_internal_service(profile).to_dict()  # InternalServiceResult -> dict


def internal_card(profile, r: dict, network_status: str, vpn_active: bool) -> dict:
    name = profile.service_name
    latency = round(r["response_time_ms"]) if r.get("response_time_ms") is not None else None

    if r["available"]:
        return _card(name, "Operational", f"{name} is reachable.", latency=latency)

    if not r["dns_success"]:
        flagged = ["Name lookup failed"]
    elif not r["http_success"]:
        flagged = ["No response from the service"]
    else:
        flagged = [f"HTTP status {r['status_code']}"]

    # If our own network checks are failing we can't blame the service.
    if network_status != "Operational":
        return _card(name, "Unknown",
                     f"Can't tell whether {name} is down, because this device's network checks are failing.",
                     affected=flagged, online=False)

    hint = "" if vpn_active else " It may require a VPN connection."
    if r["http_success"]:  # a server answered, but with an error
        return _card(name, "Degraded", f"{name} responded with an error.{hint}",
                     affected=flagged, latency=latency)
    return _card(name, "Major Outage", f"{name} can't be reached from this device.{hint}",
                 affected=flagged, online=False)


# --------------------------------------------------------------------------
# Route
# --------------------------------------------------------------------------

@app.route("/api/status")
def get_all_status():
    profiles = load_internal_profiles()

    # Run everything at once so the dashboard waits for the slowest check, not the sum.
    with ThreadPoolExecutor(max_workers=1 + len(EXTERNAL) + max(len(profiles), 1)) as pool:
        net_future = pool.submit(_safe, "Network", check_network_card)
        ext_futures = [pool.submit(_safe, n, check_external_card, n, f) for n, f in EXTERNAL.items()]
        int_futures = [(p, pool.submit(_run_internal, p)) for p in profiles]

        network = net_future.result()
        external = [f.result() for f in ext_futures]
        int_results = []
        for p, fut in int_futures:
            try:
                int_results.append((p, fut.result()))
            except Exception:  # noqa: BLE001
                log.exception("internal check failed: %s", p.service_name)
                int_results.append((p, None))

    adapters = detect_vpn_adapters()
    vpn_active = any(up for _, up in adapters)

    internal = [internal_card(p, r, network["status"], vpn_active) if r else _unknown_card(p.service_name)
                for p, r in int_results]

    vpn = _safe("VPN", check_vpn, network["status"], adapters)
    # VPN says connected, network is fine, yet an internal service is unreachable:
    # the VPN may not be passing traffic.
    if vpn["status"] == "Operational" and vpn_active:
        down = [c["service_name"] for c in internal if c["status"] == "Major Outage"]
        if down:
            vpn["status"] = "Degraded"
            vpn["description"] = ("A VPN is connected, but internal services can't be reached through it. "
                                  "Try disconnecting and reconnecting the VPN.")
            vpn["affected"] = vpn["affected"] + [f"Unreachable: {n}" for n in down]

    # If this device is offline, "couldn't check Slack" is expected, so say so instead of
    # letting it look like a Slack problem.
    if network["status"] == "Major Outage":
        for card in external:
            if card["status"] == "Unknown":
                card["description"] = "Can't check right now because this device has no internet connection."

    return jsonify({
        "services": [network, vpn] + internal + external,  # likely root causes first
        "last_checked": datetime.now().strftime("%I:%M:%S %p"),
    })


if __name__ == "__main__":
    app.run(port=5000, debug=True)
