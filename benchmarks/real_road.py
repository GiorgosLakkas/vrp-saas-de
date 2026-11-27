"""Opt-in real-graph matrix coverage report. Never target public routing services."""
import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import random
import time

import numpy as np

from app.services.osrm import fetch_osrm_matrices_ex, fetch_route_geometry_ex


async def check(sizes):
    report=[]
    for n in sizes:
        rng=random.Random(42+n)
        locations=[(11.582,48.135)]+[(round(rng.uniform(11.52,11.64),6),
                                        round(rng.uniform(48.105,48.165),6)) for _ in range(n)]
        started=time.monotonic()
        matrix=await fetch_osrm_matrices_ex(locations,"http://127.0.0.1:5000",
                                           timeout_seconds=30,use_fallback=False)
        matrix_seconds=time.monotonic()-started
        for array in (matrix.distance_matrix,matrix.duration_matrix):
            if array.shape!=(n+1,n+1) or not np.all(np.isfinite(array)) or np.any(array<0) or not np.allclose(np.diag(array),0):
                raise AssertionError("Invalid matrix")
        if matrix.source!="osrm" or matrix.note:
            raise AssertionError("Not an unpatched OSRM matrix")
        geometry_started=time.monotonic()
        geometry,source=await fetch_route_geometry_ex([locations[0],locations[1],locations[2],locations[0]],"http://127.0.0.1:5000")
        if source!="osrm" or len(geometry)<4:
            raise AssertionError("Road geometry unavailable")
        report.append({"orders":n,"matrix_shape":[n+1,n+1],
                       "seconds":time.monotonic()-started,
                       "matrix_seconds":matrix_seconds,
                       "geometry_seconds":time.monotonic()-geometry_started,
                       "asymmetric_distance_pairs":int(np.count_nonzero(np.triu(np.abs(matrix.distance_matrix-matrix.distance_matrix.T)>0.01,1))),
                       "asymmetric_duration_pairs":int(np.count_nonzero(np.triu(np.abs(matrix.duration_matrix-matrix.duration_matrix.T)>0.01,1))),
                       "zero_off_diagonal_distance_pairs":int(np.count_nonzero(np.triu(matrix.distance_matrix==0,1))),
                       "geometry_points":len(geometry),"unpatched_osrm":True})
    return report


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-disposable-local-osrm",action="store_true",required=True)
    parser.add_argument("--pbf",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    args=parser.parse_args()
    digest=hashlib.sha256()
    with args.pbf.open("rb") as stream:
        for block in iter(lambda:stream.read(1024*1024),b""):
            digest.update(block)
    report={"input_pbf_sha256":digest.hexdigest(),"source_label":"operator-provided Upper Bavaria PBF",
            "matrix_checks":asyncio.run(check([25,60,100,250])),
            "limitations":"Synthetic Munich coordinates; no actual address, travel-time accuracy or independent graph authenticity certification."}
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(report,indent=2)+"\n")
    print(json.dumps(report,indent=2))


if __name__=="__main__":
    main()
