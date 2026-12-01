"""Tests for backend.py. No real network needed: every monitor is mocked.
Run from the repo root:  pytest tests/
"""
import json
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import backend as b  # noqa: E402
from service_result import ServiceResult  # noqa: E402  (found via backend's path setup)
from service_profile import ServiceProfile  # noqa: E402
from internal_service_result import InternalServiceResult  # noqa: E402

FIELDS = {"service_name", "status", "description", "affected", "latency", "online"}


def sr(status="Operational", ok=True, inc=False, title=None, comps=(), maint=False):
    return ServiceResult("X", status, inc, title, list(comps), maint, ok, "now", None if ok else "boom")


def net(state):
    return {"state": state, "details": {
        "summary": "s", "os": "Linux",
        "internet_by_ip": [{"target": "1.1.1.1:443", "ok": state != "down", "ms": 12, "kind": "timeout"}],
        "dns": [{"name": "github.com", "ok": state == "ok", "ms": 9, "kind": "dns"}],
        "http": {"ok": state != "down", "ms": 20, "expected_content": state == "ok", "kind": "timeout"}}}


def internal_raw(available=True, dns=True, http=True, code=200):
    return InternalServiceResult("Portal", "h", "u", dns, http, code if http else None,
                                 40.0 if http else None, available, "now", None).to_dict()


PROFILE = ServiceProfile("Portal", "portal.example.edu", "https://portal.example.edu", 5)


def get(netstate="ok", ext=None, vpn=(), profiles=(), internal=None):
    b._cache.clear()
    ext = ext or sr()
    fns = {n: (lambda e=ext: e) for n in b.EXTERNAL}
    with patch.object(b.network_monitoring, "check_network", return_value=net(netstate)), \
         patch.dict(b.EXTERNAL, fns), \
         patch.object(b, "detect_vpn_adapters", return_value=list(vpn)), \
         patch.object(b, "load_internal_profiles", return_value=list(profiles)), \
         patch.object(b, "_run_internal", return_value=internal or internal_raw()):
        return b.app.test_client().get("/api/status").get_json()


def by(data, name):
    return next(s for s in data["services"] if s["service_name"] == name)


# ---- GUI contract (what index.html needs) ---------------------------------

def test_gui_contract_for_every_card():
    for d in (get(), get("down", ext=sr(ok=False)), get("degraded", vpn=[("NordLynx", True)],
              profiles=[PROFILE], internal=internal_raw(False, True, False))):
        assert isinstance(d["last_checked"], str) and isinstance(d["services"], list)
        for s in d["services"]:
            assert set(s) == FIELDS
            assert isinstance(s["status"], str)                      # index.html calls .toLowerCase()
            assert isinstance(s["affected"], list) and all(isinstance(a, str) for a in s["affected"])
            assert s["latency"] is None or isinstance(s["latency"], int)  # never missing
            assert isinstance(s["online"], bool)


def test_card_order_and_names():
    d = get(profiles=[PROFILE])
    assert [s["service_name"] for s in d["services"]] == ["Network", "VPN", "Portal", "GitHub", "Slack", "Dropbox"]


# ---- network / VPN -----------------------------------------------------------

def test_healthy_no_vpn_is_not_an_outage():
    d = get()
    assert by(d, "VPN")["status"] == "Operational" and by(d, "Network")["status"] == "Operational"


def test_vpn_connected_and_healthy():
    assert by(get(vpn=[("NordLynx", True)]), "VPN")["status"] == "Operational"


def test_vpn_up_network_failing_is_degraded():
    assert by(get("degraded", vpn=[("NordLynx", True)]), "VPN")["status"] == "Degraded"


def test_vpn_installed_not_connected():
    assert "not connected" in by(get(vpn=[("OpenVPN TAP", False)]), "VPN")["description"]


def test_network_failures_use_friendly_text():
    assert any("could not find this website name" in a for a in by(get("degraded"), "Network")["affected"])


def test_tap_pattern_is_bounded():
    pat = b.VPN_PATTERNS[-1]
    assert pat.search("TAP-Windows Adapter") and not pat.search("Laptop Ethernet")


# ---- external ----------------------------------------------------------------

def test_offline_explains_unknown_externals():
    d = get("down", ext=sr(ok=False))
    assert by(d, "Network")["status"] == "Major Outage"
    assert "no internet connection" in by(d, "Slack")["description"]


def test_status_api_failure_is_unknown_not_outage():
    s = by(get("ok", ext=sr(ok=False)), "Slack")
    assert s["status"] == "Unknown" and s["online"] is False


def test_open_incident_downgrades_green():
    assert by(get(ext=sr(inc=True, title="Delays")), "GitHub")["status"] == "Degraded"


def test_real_outage_passes_through_red():
    s = by(get(ext=sr("Major Outage", inc=True, title="Down", comps=["API"])), "GitHub")
    assert s["status"] == "Major Outage" and s["affected"] == ["API"]


def test_one_crash_does_not_break_dashboard():
    b._cache.clear()

    def boom():
        raise RuntimeError("x")
    with patch.object(b.network_monitoring, "check_network", return_value=net("ok")), \
         patch.dict(b.EXTERNAL, {"GitHub": boom}), patch.object(b, "detect_vpn_adapters", return_value=[]), \
         patch.object(b, "load_internal_profiles", return_value=[]):
        d = b.app.test_client().get("/api/status").get_json()
    assert by(d, "GitHub")["status"] == "Unknown" and by(d, "Network")["status"] == "Operational"


def test_cache_avoids_second_api_call():
    b._cache.clear()
    calls = []

    def f():
        calls.append(1)
        return sr()
    b.check_external_card("GitHub", f)
    b.check_external_card("GitHub", f)
    assert len(calls) == 1


# ---- internal ---------------------------------------------------------------

def test_internal_available():
    s = by(get(profiles=[PROFILE]), "Portal")
    assert s["status"] == "Operational" and s["latency"] == 40


def test_internal_unreachable_without_vpn_hints_vpn():
    s = by(get(profiles=[PROFILE], internal=internal_raw(False, True, False)), "Portal")
    assert s["status"] == "Major Outage" and "VPN" in s["description"]


def test_internal_http_error_is_degraded():
    s = by(get(profiles=[PROFILE], internal=internal_raw(False, True, True, 500)), "Portal")
    assert s["status"] == "Degraded" and "HTTP status 500" in s["affected"]


def test_internal_not_blamed_when_our_network_is_failing():
    s = by(get("degraded", profiles=[PROFILE], internal=internal_raw(False, False, False)), "Portal")
    assert s["status"] == "Unknown"


def test_vpn_connected_but_internal_unreachable_flags_vpn():
    d = get(vpn=[("NordLynx", True)], profiles=[PROFILE], internal=internal_raw(False, True, False))
    assert by(d, "VPN")["status"] == "Degraded" and "Unreachable: Portal" in by(d, "VPN")["affected"]


def test_load_profiles_skips_bad_entries(tmp_path):
    cfg = tmp_path / "internal_services.json"
    cfg.write_text(json.dumps([
        {"service_name": "Good", "hostname": "h", "url": "https://h", "timeout": 3},
        {"service_name": "Missing fields"},
    ]))
    with patch.object(b, "INTERNAL_CONFIG", str(cfg)):
        profiles = b.load_internal_profiles()
    assert [p.service_name for p in profiles] == ["Good"]


def test_load_profiles_missing_or_corrupt_file(tmp_path):
    with patch.object(b, "INTERNAL_CONFIG", str(tmp_path / "nope.json")):
        assert b.load_internal_profiles() == []
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    with patch.object(b, "INTERNAL_CONFIG", str(bad)):
        assert b.load_internal_profiles() == []
