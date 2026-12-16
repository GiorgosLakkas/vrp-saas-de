"""Sprint 22C: dispatcher reconciles outstanding jobs across tabs and reloads."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

HTML = (Path(__file__).resolve().parents[1] / "app/static/index.html").read_text()


def pure_block():
    return HTML.split("// BEGIN pure job recovery", 1)[1].split("\n", 1)[1].split("// END pure job recovery", 1)[0]


def test_recovery_block_has_no_storage_or_network():
    source = pure_block()
    for forbidden in ("localStorage", "sessionStorage", "indexedDB", "document.cookie", "fetch("):
        assert forbidden not in source


def test_recovery_runtime_stores_nothing_and_broadcasts_ids_only():
    runtime = HTML.split("// END pure job recovery", 1)[1].split("async function confirmAdditionalJob", 1)[0]
    assert "localStorage" not in runtime and "sessionStorage" not in runtime
    # The cross-tab message is exactly {type, id, status}: no plan, key or token.
    assert re.search(r"postMessage\(\{type:'job-status',id,status\}\)", runtime)
    assert "Idempotency-Key" not in runtime


def test_job_recovery_policy():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for browser policy tests")
    subprocess.run([node, "-e", pure_block() + r"""
const assert=require('node:assert/strict');
const job=(id,status)=>({id,status,created_at:'2026-12-16T10:00:00Z'});
// Own jobs are never reported; foreign outstanding jobs are, in all four states.
let s=reconcileJobList([job('own','running'),job('a','queued'),job('b','running'),job('c','cancelling'),job('d','finalizing'),job('old','succeeded')],new Set(['own']),new Map());
assert.deepEqual(s.outstanding.map(j=>j.id),['a','b','c','d']);
assert.deepEqual([...s.watched.keys()],['a','b','c','d']);
// Terminal jobs that were never seen outstanding (history before page load) are not news.
assert.deepEqual(s.finished,[]);
// A watched job that becomes terminal is reported exactly once.
s=reconcileJobList([job('a','succeeded'),job('b','cancelled'),job('c','failed'),job('d','running')],new Set(),s.watched);
assert.deepEqual(s.finished.map(j=>[j.id,j.status]),[['a','succeeded'],['b','cancelled'],['c','failed']]);
assert.deepEqual([...s.watched.keys()],['d']);
s=reconcileJobList([job('a','succeeded'),job('d','running')],new Set(),s.watched);assert.deepEqual(s.finished,[]);
// A watched job that disappears (pruned) is reported as unknown, never guessed.
s=reconcileJobList([],new Set(),s.watched);assert.deepEqual(s.finished,[{id:'d',status:'unknown'}]);
// A job this tab later adopts as its own is not reported as vanished.
s=reconcileJobList([],new Set(['x']),new Map([['x','queued']]));assert.deepEqual(s.finished,[]);
// Malformed list entries and non-array bodies are ignored.
s=reconcileJobList([null,{id:1,status:'queued'},{id:'z'}],new Set(),new Map());assert.deepEqual(s.outstanding,[]);
s=reconcileJobList({detail:'x'},new Set(),new Map());assert.deepEqual(s.outstanding,[]);
// Polling: only a visible tab waiting for a foreign job polls the list.
assert.equal(recoveryPollDelay(0,true),null);
assert.equal(recoveryPollDelay(2,false),null);
assert.equal(recoveryPollDelay(1,true),5000);
"""], check=True)


def test_submit_and_finish_hand_unsettled_jobs_to_recovery():
    # A poll that gives up hands the job to recovery instead of forgetting it.
    body = HTML.split("async function optimizeScenario(input){", 1)[1].split("\n}\n", 1)[0]
    assert "ownJobIds.add(jobId)" in body
    assert "if(!settled){ownJobIds.delete(jobId);scheduleRecovery(0)}" in body
    # A cancelled job reports cancellation, not "dataset loaded".
    assert "if(!data){updateStatus('jobCancelled');return}" in HTML
    # A new click re-checks outstanding jobs and asks before an additional attempt.
    assert "proceed=await confirmAdditionalJob()" in HTML
