"""Port isolation distinguishes exposed container ports from host publication."""
import importlib
from pathlib import Path

import pytest


@pytest.fixture
def network(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parent / "integration"))
    return importlib.import_module("production_network")


def container(configured=None, actual=None, *, mode="bridge", publish_all=False):
    return {"HostConfig":{"PortBindings":configured,"NetworkMode":mode,"PublishAllPorts":publish_all},
            "NetworkSettings":{"Ports":actual}}


def test_exposed_but_unpublished_ports_are_private(network):
    network.verify_container("api", container({}, {"8000/tcp":None}))
    network.verify_container("postgres", container(None, {"5432/tcp":None}))
    network.verify_container("osrm", container(None, None))


@pytest.mark.parametrize("info",[
    container({"8000/tcp":[{"HostIp":"127.0.0.1","HostPort":"8000"}]}, None),
    container({}, {"8000/tcp":[{"HostIp":"0.0.0.0","HostPort":"32768"}]}),
    container(mode="host"),
    container(publish_all=True),
])
def test_backend_host_publication_is_rejected(network,info):
    with pytest.raises(AssertionError):
        network.verify_container("api",info)


def test_proxy_must_only_publish_expected_loopback_port(network):
    expected={"8443/tcp":[{"HostIp":"127.0.0.1","HostPort":"8443"}]}
    network.verify_container("proxy",container(expected,{**expected,"80/tcp":None}))
    for actual in ({"8443/tcp":[{"HostIp":"0.0.0.0","HostPort":"8443"}]},
                   {**expected,"80/tcp":[{"HostIp":"127.0.0.1","HostPort":"80"}]}, {}):
        with pytest.raises(AssertionError):
            network.verify_container("proxy",container(expected,actual))


def test_effective_compose_config_is_checked_before_start(network):
    config={"services":{"api":{},"osrm":{},"postgres":{},
                        "proxy":{"ports":[{"host_ip":"127.0.0.1","target":8443,
                                           "published":"8443","protocol":"tcp"}]}}}
    network.verify_config(config)
    config["services"]["api"]["ports"]=[{"target":8000,"published":"8000","host_ip":"127.0.0.1"}]
    with pytest.raises(AssertionError,match="api"):
        network.verify_config(config)
