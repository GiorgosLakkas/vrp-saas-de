"""Exercise the actual dashboard pure cost function with Node, without a browser."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_operating_cost_model():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for pure dashboard cost tests")
    html = (Path(__file__).resolve().parents[1] / "app/static/index.html").read_text()
    source = html.split("// BEGIN pure cost model", 1)[1].split("\n", 1)[1].split("// END pure cost model", 1)[0]
    assertions = """
const assert=require('node:assert/strict');
const route={vehicle_id:'A',dispatchable:true,stop_ids:['1','2'],total_load:5,total_distance_km:80,total_duration_seconds:7200};
const result={routes:[route],feasible:true,served_routes_feasible:true,served_orders_count:2,unassigned_orders_count:0,unassigned_orders:[],served_distance_km:80,initial_distance_km:100,matrix_source:'osrm',geometry_source:'osrm',warnings:[]};
const vehicles=[{id:'A',capacity:10},{id:'B',capacity:20}];
const input={rate:.5,repeat:20,fuel:10,fuelPrice:2,labor:25,baselineKm:null,baselineHours:null,confirmed:false};
const m=calculateOperatingCost(result,vehicles,input);
assert.equal(m.hours,2);assert.equal(m.total,106);assert.equal(m.perStop,53);
assert.equal(m.liters,8);assert.equal(m.fuelCost,16);assert.equal(m.laborCost,50);
assert.equal(m.monthly,2120);assert.equal(m.used,1);assert.equal(m.utilization,50);
assert.equal(m.comparison.kind,'heuristic');assert.equal(m.comparison.per,14);
const manual={...input,baselineKm:100,baselineHours:3,confirmed:true};
const c=calculateOperatingCost(result,vehicles,manual).comparison;
assert.equal(c.kind,'manual');assert.equal(c.baselineCost,145);assert.equal(c.per,39);assert.equal(c.month,780);
assert.equal(c.hoursDelta,1);
assert.equal(calculateOperatingCost(result,vehicles,{...manual,confirmed:false}).comparison,null);
assert.equal(calculateOperatingCost({...result,matrix_source:'fallback'},vehicles,manual).comparison,null);
assert.equal(calculateOperatingCost({...result,warnings:['patched']},vehicles,manual).comparison,null);
assert.equal(calculateOperatingCost(result,vehicles,{...input,fuelPrice:null}),null);
assert.equal(calculateOperatingCost(result,vehicles,{...input,repeat:32}),null);
assert.equal(calculateOperatingCost(result,vehicles,{...input,labor:Infinity}),null);
assert.equal(calculateOperatingCost({...result,feasible:false},vehicles,input),null);
assert.equal(calculateOperatingCost({...result,routes:[{...route,stop_ids:['1','1']}]},vehicles,input),null);
const minimal=calculateOperatingCost(result,vehicles,{...input,fuel:null,fuelPrice:null,labor:null});
assert.equal(minimal.total,40);assert.equal(minimal.laborCost,null);assert.equal(minimal.fuelCost,null);
const worse=calculateOperatingCost(result,vehicles,{...manual,baselineKm:50,baselineHours:1}).comparison;
assert.ok(worse.per<0);
"""
    subprocess.run([node, "-e", source + assertions], check=True)
