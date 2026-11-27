"""Pure mobile manifest helpers, extracted from the actual browser source."""
from pathlib import Path
import shutil
import subprocess

import pytest


def test_driver_manifest_helpers():
    node=shutil.which("node")
    if node is None:
        pytest.skip("Node is not installed")
    html=(Path(__file__).resolve().parents[1]/"app/static/driver.html").read_text()
    script=html.split("// TIME HELPERS START",1)[1].split("// TIME HELPERS END",1)[0]
    checks=r'''
const assert=require('node:assert/strict');
const text=k=>k;
assert.equal(plannedClock('23:55',600),'00:05 (+1 day)');
assert.equal(plannedClock('06:00',59),'06:00');
assert.equal(plannedClock('06:00',null),'—');
assert.equal(plannedClock('25:00',0),'—');
assert.equal(plannedClock('06:00',-1),'—');
assert.equal(plannedClock('06:00',Infinity),'—');
assert.equal(validPoint(48.1,11.5),true);
assert.equal(validPoint(91,11.5),false);
assert.equal(validPoint(null,11.5),false);
assert.ok(safeLeg('https://www.google.com/maps/dir/?api=1&destination=1,2'));
for(const u of ['javascript:alert(1)','https://www.google.com.evil.test/maps/dir/?api=1','http://www.google.com/maps/dir/?api=1','https://www.google.com/maps/search/?api=1','https://a@www.google.com/maps/dir/?api=1'])assert.equal(safeLeg(u),null);
'''
    subprocess.run([node,"-e",script+checks],check=True)
