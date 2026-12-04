import json
import sys

import pytest
from benchmarks import hardware_acceptance as hardware
from benchmarks.hardware_acceptance import assess,meminfo,SIZES,validate_resources


def evidence():
    demo={"requests":[{"index":i,"outcome":"valid","fully_feasible":True,"served":60,
                       "road_only":True,"seconds":12,"performance":{},"queue_ms":1} for i in range(3)]}
    load={"summary":[{"orders":n,"concurrency":c,"attempts":4,"valid":4,"fully_feasible":4,
                      "road_only":4,"p95_all_seconds":12} for n in SIZES for c in (1,2)]}
    for report in (demo,load):
        report.update(readiness_after=200,recovery={"outcome":"valid","fully_feasible":True,"road_only":True},
                      resource_samples=[{"services":{k:{"memory_mib":1} for k in ("api","postgres","osrm")}}])
    return demo,load,[{"available_mib":2048,"checkout_free_gib":20}]


def test_gate_accepts_complete_evidence():
    assert assess(*evidence(),requests=4)["passed"]


def test_gate_rejects_missing_failed_slow_or_fallback_evidence():
    demo,load,samples=evidence()
    demo["requests"][1]["road_only"]=False
    load["summary"][0]["valid"]=3
    load["summary"][1]["p95_all_seconds"]=999
    load["summary"].pop()
    load["resource_samples"]=[]
    samples[0]["available_mib"]=512
    result=assess(demo,load,samples,requests=4)
    assert not result["passed"]
    assert set(result["issues"])=={"demo_invalid_or_slow","load_25_1_coverage",
        "load_25_2_latency","load_workload_incomplete","container_metrics_missing","low_sampled_memory_headroom"}


def test_gate_rejects_duplicate_and_missing_host_samples():
    demo,load,_=evidence()
    load["summary"].append(load["summary"][0])
    result=assess(demo,load,[],requests=4)
    assert not result["passed"]
    assert "host_metrics_missing" in result["issues"]
    assert "load_workload_incomplete" in result["issues"]


def test_meminfo_units(tmp_path):
    path=tmp_path/"meminfo"
    path.write_text("MemTotal: 16384000 kB\nMemAvailable: 8192000 kB\nSwapTotal: 1024000 kB\nSwapFree: 512000 kB\n")
    assert meminfo(path)=={"MemTotal":16000,"MemAvailable":8000,"SwapTotal":1000,"SwapFree":500}


@pytest.mark.parametrize(("total","available","docker_mib","disk_gib","message"), [
    (6999,4096,7000,35,"Linux memory"),
    (7000,4095,7000,35,"Linux memory"),
    (7000,4096,6999,35,"Docker"),
    (7000,4096,7000,34,"storage"),
])
def test_preflight_resource_floors(total,available,docker_mib,disk_gib,message):
    with pytest.raises(RuntimeError,match=message):
        validate_resources({"MemTotal":total,"MemAvailable":available},
                           docker_mib*1024**2,disk_gib*1024**3)


def test_preflight_resource_exact_floors():
    validate_resources({"MemTotal":7000,"MemAvailable":4096},7000*1024**2,35*1024**3)


def test_preflight_only_does_not_create_campaign(tmp_path,monkeypatch,capsys):
    monkeypatch.setattr(hardware,"ROOT",tmp_path)
    monkeypatch.delenv("DOCKER_HOST",raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT",raising=False)
    monkeypatch.setattr(sys,"argv",["hardware_acceptance","--confirm-disposable-local-host","--preflight-only"])
    monkeypatch.setattr(hardware,"preflight",lambda root,env: {"revision":"a"*40})
    def forbidden(*args,**kwargs):
        pytest.fail("Preflight must not start a campaign")
    monkeypatch.setattr(hardware,"run_stage",forbidden)
    assert hardware.main()==0
    assert list(tmp_path.iterdir())==[]
    report=json.loads(capsys.readouterr().out)
    assert report["preflight"]=="passed" and report["launch_approved"] is False


def test_preflight_failure_blocks_without_campaign(tmp_path,monkeypatch,capsys):
    monkeypatch.setattr(hardware,"ROOT",tmp_path)
    monkeypatch.delenv("DOCKER_HOST",raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT",raising=False)
    monkeypatch.setattr(sys,"argv",["hardware_acceptance","--confirm-disposable-local-host","--preflight-only"])
    def blocked(*args):
        raise RuntimeError("Insufficient memory")
    monkeypatch.setattr(hardware,"preflight",blocked)
    assert hardware.main()==1
    assert list(tmp_path.iterdir())==[]
    assert json.loads(capsys.readouterr().err)["preflight"]=="failed"


def test_full_campaign_requires_image(monkeypatch):
    monkeypatch.setattr(sys,"argv",["hardware_acceptance","--confirm-disposable-local-host"])
    with pytest.raises(SystemExit) as exc:
        hardware.main()
    assert exc.value.code==2
