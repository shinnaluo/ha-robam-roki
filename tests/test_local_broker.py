"""Local-broker option tests.

The MQTT data plane normally goes to the vendor broker.  A hood that has been
pointed at a broker on the LAN still works with no option at all -- both sides
just resolve the vendor name elsewhere -- so the option exists for the cases
where the LAN broker cannot take the name over: another machine, or a port
other than 1883.  What is tested here is the resolution rule, because a wrong
answer sends the integration somewhere unintended.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

COMPONENT = (
    Path(__file__).resolve().parents[1] / "custom_components" / "robam_roki"
)


def _load(name: str):
    spec = importlib.util.spec_from_file_location(
        f"roki_{name}_local_test", COMPONENT / f"{name}.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


const = _load("const")
mqtt = _load("mqtt")


def test_the_client_and_the_options_agree_on_the_default_broker():
    """mqtt.py is loaded standalone by tools/roki_cli.py and cannot import
    config, so it keeps its own copy.  This is the guard against drift."""
    assert (mqtt.MQTT_HOST, mqtt.MQTT_PORT) == (
        const.DEFAULT_MQTT_HOST,
        const.DEFAULT_MQTT_PORT,
    )


def test_no_options_means_the_vendor_broker():
    assert const.mqtt_endpoint({}) == (
        const.DEFAULT_MQTT_HOST,
        const.DEFAULT_MQTT_PORT,
    )
    assert const.mqtt_endpoint(None) == (
        const.DEFAULT_MQTT_HOST,
        const.DEFAULT_MQTT_PORT,
    )
    assert const.mqtt_is_local({}) is False


def test_an_empty_host_falls_back_to_the_vendor_broker():
    for blank in ("", "   ", None):
        assert const.mqtt_endpoint({const.CONF_MQTT_HOST: blank})[0] == (
            const.DEFAULT_MQTT_HOST
        )


def test_a_host_alone_keeps_the_default_port():
    assert const.mqtt_endpoint({const.CONF_MQTT_HOST: "192.168.1.10"}) == (
        "192.168.1.10",
        1883,
    )
    assert const.mqtt_is_local({const.CONF_MQTT_HOST: "127.0.0.1"}) is True


def test_host_and_port_are_both_honoured():
    endpoint = const.mqtt_endpoint(
        {const.CONF_MQTT_HOST: " broker.lan ", const.CONF_MQTT_PORT: "1884"}
    )
    assert endpoint == ("broker.lan", 1884)


def test_an_unusable_host_is_ignored_rather_than_stripped():
    """A pasted URL or ``host:port`` must not become a different host silently."""
    for bad in (
        "http://192.168.1.10",
        "192.168.1.10:1883",
        "user@192.168.1.10",
        "192.168.1.10 /",
    ):
        assert const.normalize_mqtt_host(bad) == ""
        assert const.mqtt_endpoint({const.CONF_MQTT_HOST: bad})[0] == (
            const.DEFAULT_MQTT_HOST
        )


def test_an_out_of_range_port_falls_back_to_1883():
    for bad in (0, -1, 70000, "http", None):
        assert const.mqtt_endpoint(
            {const.CONF_MQTT_HOST: "broker.lan", const.CONF_MQTT_PORT: bad}
        ) == ("broker.lan", 1883)
