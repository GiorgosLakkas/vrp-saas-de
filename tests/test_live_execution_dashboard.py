"""Exercise the dispatcher live-read policy and exception projection in Node."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_live_execution_policy():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for dashboard policy tests")
    html = (Path(__file__).resolve().parents[1] / "app/static/index.html").read_text()
    source = html.split("// BEGIN live execution policy", 1)[1].split(
        "// END live execution policy", 1
    )[0]
    assertions = """
const assert=require('node:assert/strict');
const eligible={enabled:true,open:true,visible:true,authenticated:true,released:true,
                current:true,busy:false,polling:false,error:false};
assert.equal(shouldPollExecution(eligible),true);
for(const key of ['enabled','open','visible','authenticated','released','current','busy','polling','error']){
 assert.equal(shouldPollExecution({...eligible,[key]:!eligible[key]}),false,key);
}
const stops=['pending','arrived','delivered','failed','skipped'].map((status,i)=>({
 sequence:i+1,order_id:'O'+i,status,reason:i>2?'other':null
}));
const data={routes:[{vehicle_id:'V1',stops},{vehicle_id:'V2',stops:[]}]};
const before=JSON.stringify(data);
assert.deepEqual(executionExceptions(data),[
 {...stops[3],vehicle_id:'V1'},{...stops[4],vehicle_id:'V1'}
]);
assert.equal(JSON.stringify(data),before);
assert.deepEqual(executionExceptions({routes:[]}),[]);
"""
    subprocess.run([node, "-e", source + assertions], check=True)


def test_live_refresh_opt_in_markup():
    html = (Path(__file__).resolve().parents[1] / "app/static/index.html").read_text()
    assert 'type="checkbox" id="liveExecution"' in html
    assert 'id="executionExceptions" hidden' in html
