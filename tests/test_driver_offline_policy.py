"""Offline queue guards are deterministic and independent of browser storage."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_offline_queue_policy():
    node=shutil.which("node")
    if not node:
        pytest.skip("Node is required for driver policy tests")
    html=(Path(__file__).resolve().parents[1]/"app/static/driver.html").read_text()
    source=html.split("// BEGIN offline queue policy",1)[1].split("// END offline queue policy",1)[0]
    assertions="""
const assert=require('node:assert/strict');
const scope={driverId:'D',assignmentId:'A',dispatchId:'R',vehicleId:'V'};
const snapshot={...scope,expiresAt:100,stops:[
 {sequence:1,orderId:'X',status:'arrived',version:1},
 {sequence:2,orderId:'Y',status:'pending',version:0},
 {sequence:3,orderId:'Z',status:'delivered',version:1}]};
const entry={...scope,orderId:'X',body:{stop_sequence:1,expected_version:1,status:'delivered',reason:null,handoff_method:'recipient_handoff',request_key:'unchanged-request-key'}};
assert.equal(eligibleOfflineStop(snapshot,[],1,99),true);
assert.equal(eligibleOfflineStop(snapshot,[],1,100),false);
assert.equal(eligibleOfflineStop(snapshot,[],3,0),false);
assert.equal(eligibleOfflineStop(snapshot,[entry],1,0),false);
assert.equal(eligibleOfflineStop(snapshot,[entry],2,0),true);
for(const key of Object.keys(scope)){
 assert.equal(eligibleOfflineStop(snapshot,[{...entry,[key]:'other'}],2,0),false);
}
const event={assignment_id:'A',dispatch_id:'R',vehicle_id:'V',order_id:'X',stop_sequence:1,version:2,status:'delivered',reason:null,handoff_method:'recipient_handoff'};
assert.equal(offlineAckMatches(entry,event),true);
for(const key of Object.keys(event)){
 assert.equal(offlineAckMatches(entry,{...event,[key]:'different'}),false,key);
}
assert.equal(offlineAckMatches(entry,null),false);
"""
    subprocess.run([node,"-e",source+assertions],check=True)
