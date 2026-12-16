"""Build a private, source-only release archive from an exact Git commit.

Never reads working-tree data, ignored files, generated assets or credentials.
Path allowlist is defense in depth, not a source-content secret scanner.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

ROOT_FILES={".dockerignore",".gitignore","CLAUDE.md","HANDOFF.md","README.md",
            "Dockerfile","docker-compose.yml","conftest.py","requirements.txt",
            "requirements.in","requirements-bootstrap.in","requirements-bootstrap.txt",
            "requirements-benchmark-optional.txt"}
DIRECTORIES={"app":{".py",".html",".css",".js"},
             "frontend":{".json"},
             "benchmarks":{".py",".md"},
             "docs":{".md"},
             "scripts":{".py",".sh"},
             "tests":{".py",".sh",".yml",".conf"},
             ".github/workflows":{".yml"}}
FORBIDDEN={"data","backups","exports","reports","osrm-data","vendor",
           "__pycache__",".tls-fixture","node_modules",".venv","dist"}


def _git(root,*args):
    return subprocess.check_output(["git","-C",str(root),*args])


def allowed(path):
    parts=PurePosixPath(path).parts
    if path in ROOT_FILES:
        return True
    if (not parts or any(part in FORBIDDEN or part in (".","..")
                        or not re.fullmatch(r"[A-Za-z0-9_.-]+",part)
                        or (part.startswith(".") and part!=".github")
                        for part in parts)):
        return False
    return any(path.startswith(prefix+"/") and PurePosixPath(path).suffix in suffixes
               for prefix,suffixes in DIRECTORIES.items())


def entries(root,commit):
    sha=_git(root,"rev-parse","--verify",commit+"^{commit}").decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40}",sha):
        raise ValueError("Expected a full Git SHA-1 commit")
    rows=[]
    for record in _git(root,"ls-tree","-r","-z","--full-tree",sha).split(b"\0"):
        if not record:
            continue
        metadata,name=record.split(b"\t",1)
        mode,kind,oid=metadata.decode("ascii").split()
        path=name.decode("utf-8")
        # Unexpected tracked files must be reviewed, not silently packaged.
        if kind!="blob" or mode not in ("100644","100755") or not allowed(path):
            raise ValueError("Unapproved tracked release path or file type: "+path)
        rows.append((path,mode,oid))
    return sha,sorted(rows)


def _write(archive,path,content,mode="100644"):
    info=ZipInfo(path,date_time=(1980,1,1,0,0,0))
    info.create_system=3
    info.external_attr=int(mode,8)<<16
    info.compress_type=ZIP_DEFLATED
    archive.writestr(info,content,compress_type=ZIP_DEFLATED,compresslevel=9)


def package(root,commit,destination):
    destination=Path(destination).absolute()
    sha,rows=entries(root,commit)
    if not rows:
        raise ValueError("Empty source tree")
    destination.parent.mkdir(parents=True,exist_ok=True)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Release destination already exists")
    fd,temp=tempfile.mkstemp(prefix=".routepilot-source-",dir=destination.parent)
    os.close(fd)
    try:
        manifest={"format_version":1,"commit":sha,"kind":"source-only",
                  "files":[]}
        with ZipFile(temp,"w") as archive:
            for path,mode,oid in rows:
                data=_git(root,"cat-file","blob",oid)
                _write(archive,path,data,mode)
                manifest["files"].append({"path":path,"size":len(data),
                                          "sha256":hashlib.sha256(data).hexdigest(),"mode":mode})
            _write(archive,"RELEASE_MANIFEST.json",
                   (json.dumps(manifest,sort_keys=True,indent=2)+"\n").encode())
        with open(temp,"rb") as stream:
            os.fsync(stream.fileno())
        os.link(temp,destination)
    finally:
        Path(temp).unlink(missing_ok=True)
    return {"commit":sha,"files":len(rows),
            "archive_sha256":hashlib.sha256(destination.read_bytes()).hexdigest()}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit",default="HEAD")
    parser.add_argument("--output",type=Path,required=True)
    args=parser.parse_args()
    try:
        print(json.dumps(package(Path(__file__).resolve().parents[1],args.commit,args.output),indent=2))
    except (ValueError,OSError,subprocess.CalledProcessError) as exc:
        parser.exit(1,"Source packaging failed: "+str(exc)+"\n")


if __name__=="__main__":
    main()
