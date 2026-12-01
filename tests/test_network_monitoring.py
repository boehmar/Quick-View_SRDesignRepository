"""Tests for network_monitoring.py decision logic, retries, and error classification."""
import socket
import sys
import time
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import network_monitoring as nm  # noqa: E402

nm.RETRY_DELAY = 0


def ok(**kw):
    return {"ok": True, "ms": 10, **kw}


def bad(kind="timeout"):
    return {"ok": False, "kind": kind, "error": "x"}


def run(ip, dns, http):
    with patch.object(nm, "test_tcp", return_value=ip), \
         patch.object(nm, "test_dns", return_value=dns), \
         patch.object(nm, "test_http", return_value=http):
        return nm.check_network()["state"]


def test_all_good():
    assert run(ok(), ok(), ok(expected_content=True)) == "ok"


def test_dns_only_failure():
    assert run(ok(), bad("dns"), ok(expected_content=False)) == "degraded"


def test_total_outage():
    assert run(bad(), bad(), bad()) == "down"


def test_captive_portal():
    assert run(ok(), ok(), ok(expected_content=False)) == "degraded"


def test_proxy_case_is_ok():
    assert run(bad(), bad("dns"), ok(expected_content=True)) == "ok"


def test_dns_ok_but_no_internet():
    assert run(bad(), ok(), bad()) == "degraded"


def test_retry_recovers():
    calls = iter([bad(), ok()])
    r = nm._with_retry(lambda: next(calls))
    assert r["ok"] and r["attempts"] == 2


def test_classify():
    assert nm._classify(socket.gaierror(11001, "x")) == "dns"
    assert nm._classify(TimeoutError()) == "timeout"
    assert nm._classify(OSError(10060, "x")) == "timeout"
    assert nm._classify(ConnectionRefusedError()) == "refused"
    assert nm._classify(OSError(10051, "x")) == "unreachable"


def test_friendly_error_uses_kind_not_text():
    assert nm.friendly_error("dns") == "could not find this website name"
    assert nm.friendly_error(None) == "failed"


def test_http_error_counts_as_reached():
    err = urllib.error.HTTPError("u", 403, "Forbidden", {}, None)
    with patch("urllib.request.urlopen", side_effect=err):
        r = nm.test_http()
    assert r["ok"] and r["status"] == 403 and not r["expected_content"]


def test_runs_in_parallel():
    def slow(*a):
        time.sleep(0.5)
        return ok()
    with patch.object(nm, "test_tcp", slow), patch.object(nm, "test_dns", slow), \
         patch.object(nm, "test_http", lambda: {**slow(), "expected_content": True}):
        t = time.perf_counter()
        nm.check_network()
    assert time.perf_counter() - t < 1.5


def test_device_info_is_off_by_default():
    with patch.object(nm, "test_tcp", return_value=ok()), patch.object(nm, "test_dns", return_value=ok()), \
         patch.object(nm, "test_http", return_value=ok(expected_content=True)):
        assert "device" not in nm.check_network()["details"]
