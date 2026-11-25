"""Verify backend isolation from structured Compose and Docker Engine data."""
import json
import subprocess

BACKENDS = ("api", "osrm", "postgres")
PROXY_PORT = {"HostIp": "127.0.0.1", "HostPort": "8443"}


def verify_config(config):
    services = config["services"]
    for name in BACKENDS:
        service = services[name]
        if service.get("ports") or service.get("network_mode") == "host":
            raise AssertionError(f"{name}: Compose config publishes backend ports or uses host networking")
    ports = services["proxy"].get("ports") or []
    if (len(ports) != 1 or ports[0].get("host_ip") != "127.0.0.1"
            or str(ports[0].get("published")) != "8443"
            or str(ports[0].get("target")) != "8443"
            or ports[0].get("protocol", "tcp") != "tcp"):
        raise AssertionError("proxy: expected one loopback HTTPS port in Compose config")


def verify_container(name, info):
    host = info["HostConfig"]
    actual = info["NetworkSettings"]["Ports"] or {}
    configured = host["PortBindings"] or {}
    if host["NetworkMode"] == "host" or host["PublishAllPorts"]:
        raise AssertionError(f"{name}: unexpected host networking or automatic port publication")
    if name in BACKENDS:
        # Docker represents an EXPOSE instruction without publishing as
        # e.g. {"8000/tcp": null}. Only a nonempty binding is a host mapping.
        if configured or any(actual.values()):
            raise AssertionError(f"{name}: backend port is actually published")
    elif name == "proxy":
        expected = {"8443/tcp": [PROXY_PORT]}
        if configured != expected or {key: value for key, value in actual.items() if value} != expected:
            raise AssertionError("proxy: unexpected actual host port binding")
    else:
        raise AssertionError("Unknown acceptance service")


def inspect_stack(compose, *, config_only=False):
    def checked(*args):
        return subprocess.run(args, check=True, capture_output=True,
                              text=True, timeout=30).stdout

    verify_config(json.loads(checked(*compose, "config", "--format", "json")))
    if config_only:
        return
    for name in (*BACKENDS, "proxy"):
        ids = checked(*compose, "ps", "-q", name).splitlines()
        if len(ids) != 1:
            raise AssertionError(f"{name}: expected exactly one running container")
        info = json.loads(checked("docker", "inspect", "--type", "container", ids[0]))
        if len(info) != 1 or not info[0]["State"]["Running"]:
            raise AssertionError(f"{name}: expected a running container")
        verify_container(name, info[0])
    print("Verified private backend ports and loopback-only proxy via Docker Engine.")
