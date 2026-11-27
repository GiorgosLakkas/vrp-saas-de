"""Test exact warning classification against the backend advisory constant."""
import shutil
import subprocess
from pathlib import Path
import json

import pytest

from app.api.routes import BREAK_REVIEW_ADVISORY


def test_dashboard_warning_policy():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for dashboard policy tests")
    html = (Path(__file__).resolve().parents[1] / "app/static/index.html").read_text()
    source = html.split("// BEGIN pure dispatch warning policy",1)[1].split("\n",1)[1].split("// END pure dispatch warning policy",1)[0]
    assertions = """
const assert=require('node:assert/strict');
assert.equal(BREAK_REVIEW_ADVISORY, """ + json.dumps(BREAK_REVIEW_ADVISORY) + """);
assert.equal(dispatchWarningPolicy([]),'clear');
assert.equal(dispatchWarningPolicy([BREAK_REVIEW_ADVISORY]),'review');
for(const value of [null,undefined,{},['patched pairs'],[BREAK_REVIEW_ADVISORY,'truncated'],[BREAK_REVIEW_ADVISORY,BREAK_REVIEW_ADVISORY],[BREAK_REVIEW_ADVISORY+' ']]){
 assert.equal(dispatchWarningPolicy(value),'blocked');
}
"""
    subprocess.run([node,"-e",source+assertions],check=True)
