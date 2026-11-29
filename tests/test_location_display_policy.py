"""Pure browser retention policy, run with Node when available."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_location_display_retention():
    node=shutil.which("node")
    if not node:
        pytest.skip("Node is required for dashboard policy tests")
    html=(Path(__file__).resolve().parents[1]/"app/static/index.html").read_text()
    source=html.split("// BEGIN location display retention policy",1)[1].split(
        "// END location display retention policy",1)[0]
    assertions="""
const assert=require('node:assert/strict');
const points=[{expires_in_seconds:10},{expires_in_seconds:20},{expires_in_seconds:NaN}];
assert.deepEqual(retainedLocationCheckins(points,10,true),[points[1]]);
assert.deepEqual(retainedLocationCheckins(points,20,true),[]);
assert.deepEqual(retainedLocationCheckins(points,0,false),[]);
assert.deepEqual(retainedLocationCheckins(undefined,0,true),[]);
assert.equal(points.length,3);
"""
    subprocess.run([node,"-e",source+assertions],check=True)
