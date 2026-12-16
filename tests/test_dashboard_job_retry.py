"""Sprint 22A: dispatcher job submission retries reuse one Idempotency-Key."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_job_submission_retry_policy():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for browser policy tests")
    html = (Path(__file__).resolve().parents[1] / "app/static/index.html").read_text()
    source = html.split("// BEGIN pure job submission retry", 1)[1].split("\n", 1)[1].split("// END pure job submission retry", 1)[0]
    assert "localStorage" not in source and "sessionStorage" not in source
    subprocess.run([node, "-e", source + r"""
const assert=require('node:assert/strict');
(async()=>{
 const sleeps=[];const sleep=async ms=>{sleeps.push(ms)};
 function fake(script){const calls=[];const fn=async(url,options)=>{calls.push({url,options});const next=script.shift();if(next instanceof Error)throw next;return {status:next}};return {fn,calls}}
 const input={orders:[{id:'A'}]};
 // Lost response, gateway timeout, then success: same key and body each time.
 let f=fake([new TypeError('Failed to fetch'),504,202]);
 let r=await submitJobOnce(f.fn,'/jobs',input,'k'.repeat(32),sleep);
 assert.equal(r.status,202);assert.equal(f.calls.length,3);
 assert.equal(new Set(f.calls.map(c=>c.options.headers['Idempotency-Key'])).size,1);
 assert.equal(f.calls[0].options.headers['Idempotency-Key'],'k'.repeat(32));
 assert.equal(new Set(f.calls.map(c=>c.options.body)).size,1);
 assert.deepEqual(sleeps,[1000,2000]);
 // Definite answers are returned once and never resubmitted.
 for(const status of [202,409,410,422,429,503]){f=fake([status]);r=await submitJobOnce(f.fn,'/jobs',input,'k'.repeat(32),sleep);assert.equal(r.status,status);assert.equal(f.calls.length,1)}
 // Bounded retries, then the network error surfaces to the user.
 f=fake([new TypeError('x'),new TypeError('x'),new TypeError('x'),new TypeError('x'),202]);
 await assert.rejects(submitJobOnce(f.fn,'/jobs',input,'k'.repeat(32),sleep),TypeError);assert.equal(f.calls.length,4);
 // Non-network programming errors are not retried.
 f=fake([new Error('bug')]);await assert.rejects(submitJobOnce(f.fn,'/jobs',input,'k'.repeat(32),sleep));assert.equal(f.calls.length,1);
 // A slow response is awaited: one request, no client-side timeout resubmission.
 let calls=0;const slow=async()=>{calls++;await new Promise(res=>setTimeout(res,50));return {status:202}};
 r=await submitJobOnce(slow,'/jobs',input,'k'.repeat(32),sleep);assert.equal(calls,1);
 // Every new intent gets a distinct server-valid key.
 const a=newRequestKey(),b=newRequestKey();
 assert.notEqual(a,b);assert.match(a,/^[A-Za-z0-9_-]{16,128}$/);
})().catch(e=>{console.error(e);process.exit(1)});
"""], check=True)
