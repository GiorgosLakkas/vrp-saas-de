"""Release archive and exact-commit gate tests; no network or customer data."""
import hashlib
import json
import subprocess
from zipfile import ZipFile

import pytest

from scripts import package_release, release_evidence


def git(root,*args):
    return subprocess.check_output(["git","-C",str(root),*args],text=True).strip()


@pytest.fixture
def repo(tmp_path):
    root=tmp_path/"repo"
    root.mkdir()
    git(root,"init","-q")
    git(root,"config","user.name","Fixture")
    git(root,"config","user.email","fixture@example.test")
    (root/"app").mkdir()
    (root/"app"/"main.py").write_text("print('committed')\n")
    (root/"README.md").write_text("# Fixture\n")
    git(root,"add",".")
    git(root,"commit","-qm","fixture")
    return root


def test_release_archive_committed_only_and_reproducible(repo,tmp_path):
    (repo/"app"/"main.py").write_text("DIRTY SECRET")
    (repo/".env").write_text("SECRET")
    (repo/"data").mkdir()
    (repo/"data"/"customer.db").write_text("PRIVATE")
    (repo/"exports").mkdir()
    (repo/"exports"/"customer.json").write_text("PRIVATE")
    one,two=tmp_path/"one.zip",tmp_path/"two.zip"
    summary=package_release.package(repo,"HEAD",one)
    package_release.package(repo,"HEAD",two)
    assert one.read_bytes()==two.read_bytes()
    assert summary["archive_sha256"]==hashlib.sha256(one.read_bytes()).hexdigest()
    with ZipFile(one) as archive:
        assert set(archive.namelist())=={"README.md","app/main.py","RELEASE_MANIFEST.json"}
        manifest=json.loads(archive.read("RELEASE_MANIFEST.json"))
        assert manifest["commit"]==git(repo,"rev-parse","HEAD")
        assert manifest["kind"]=="source-only"
        for row in manifest["files"]:
            assert hashlib.sha256(archive.read(row["path"])).hexdigest()==row["sha256"]
        assert archive.read("app/main.py")==b"print('committed')\n"
    with pytest.raises(FileExistsError):
        package_release.package(repo,"HEAD",one)


@pytest.mark.parametrize("path",["data/customer.db","app/.env","docs/export.json","app/static/vendor/file.js","tests/integration/.tls-fixture/key.pem"])
def test_unexpected_tracked_files_refuse_packaging(repo,tmp_path,path):
    target=repo/path
    target.parent.mkdir(parents=True,exist_ok=True)
    target.write_text("fixture")
    git(repo,"add",path)
    git(repo,"commit","-qm","unexpected file")
    output=tmp_path/"candidate.zip"
    with pytest.raises(ValueError,match="Unapproved"):
        package_release.package(repo,"HEAD",output)
    assert not output.exists()


def test_symlink_refused(repo,tmp_path):
    (repo/"app"/"link.py").symlink_to("main.py")
    git(repo,"add","app/link.py")
    git(repo,"commit","-qm","symlink")
    with pytest.raises(ValueError,match="Unapproved"):
        package_release.package(repo,"HEAD",tmp_path/"candidate.zip")


SHA="a"*40
REPO="example/routepilot"


def fake_api(problem=None):
    workflows=list(release_evidence.REQUIRED)
    calls=0
    def fetch(path):
        nonlocal calls
        if "/git/ref/" in path:
            calls+=1
            return {"object":{"sha":"b"*40 if problem=="advanced" and calls==2 else SHA}}
        if "/workflows/" in path:
            name=path.split("/workflows/")[1].split("/")[0]
            run_id=workflows.index(name)+1
            row={"id":run_id,"head_sha":SHA,"head_branch":"main","event":"push",
                 "head_repository":{"full_name":REPO},"status":"completed",
                 "conclusion":"success","run_attempt":1}
            if run_id==1:
                if problem=="stale":
                    row["head_sha"]="b"*40
                elif problem=="pr":
                    row["event"]="pull_request"
                elif problem=="latest":
                    return {"workflow_runs":[row,{**row,"id":99,"status":"in_progress","conclusion":None}]}
                elif problem=="failed":
                    row["conclusion"]="failure"
            return {"workflow_runs":[row]}
        run_id=int(path.split("/runs/")[1].split("/")[0])
        jobs=[{"name":name,"status":"completed","conclusion":"success"}
              for name in sorted(release_evidence.REQUIRED[workflows[run_id-1]])]
        if problem=="missing_job" and run_id==1:
            jobs.pop()
        if problem=="job_failed" and run_id==1:
            jobs[0]["conclusion"]="failure"
        return {"total_count":len(jobs),"jobs":jobs}
    return fetch


def test_exact_main_gate():
    report=release_evidence.collect(REPO,SHA,fetch=fake_api())
    assert report["commit"]==SHA and report["automated_gate"]=="passed"
    assert report["launch_approved"] is False
    assert sum(len(w["jobs"]) for w in report["workflows"])==5


@pytest.mark.parametrize("problem",["stale","pr","latest","failed","missing_job","job_failed","advanced"])
def test_gate_fails_closed(problem):
    with pytest.raises(ValueError):
        release_evidence.collect(REPO,SHA,fetch=fake_api(problem))
