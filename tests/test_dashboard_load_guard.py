"""Exercise the latest-load predicate shared by dashboard imports and history."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_load_revision_guard():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for browser policy tests")
    html = (Path(__file__).resolve().parents[1] / "app/static/index.html").read_text()
    source = html.split("// BEGIN pure plan load guard",1)[1].split("\n",1)[1].split("// END pure plan load guard",1)[0]
    subprocess.run([node,"-e",source+"""
const assert=require('node:assert/strict');
assert.equal(isLatestLoad({intent:1,revision:2},1,2),true);
assert.equal(isLatestLoad({intent:1,revision:2},2,2),false);
assert.equal(isLatestLoad({intent:1,revision:2},1,3),false);
assert.equal(isLatestLoad({intent:1,revision:2},3,4),false);
"""],check=True)
