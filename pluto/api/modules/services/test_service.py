#!/usr/bin/env python3
"""Tests for service.py's modes.

    python3 test_service.py     # plain asserts, no pytest
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import service  # noqa: E402

API = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))


def pi():
    return service.load(API, "pi")


def moded():
    return {"id": "openjvs", "unit": "openjvs.service", "modes": [{"name": "Lightgun", "value": "lightgun"}]}


def test_a_service_without_modes_declares_none():
    assert "modes" not in service.find(pi(), "openjvs")


def test_a_mode_is_written_then_the_unit_restarted():
    jvs = moded()
    for op in ("start", "restart"):
        argv = service.op_argv(jvs, op, "lightgun")
        assert argv[:3] == ["sudo", "sh", "-c"] and "systemctl restart" in argv[3]
        assert argv[5:] == ["lightgun", "/run/cpc-service-openjvs", "openjvs.service"]


def test_without_a_mode_and_stop_are_plain_systemctl():
    jvs = moded()
    assert service.op_argv(jvs, "restart") == ["sudo", "systemctl", "restart", "openjvs.service"]
    assert service.op_argv(jvs, "stop", "lightgun") == ["sudo", "systemctl", "stop", "openjvs.service"]


def test_an_undeclared_mode_is_refused():
    try:
        service.op_argv(moded(), "restart", "no such mode")
    except ValueError:
        return
    raise AssertionError("accepted an undeclared mode")


if __name__ == "__main__":
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
    print("%d tests passed" % n)
