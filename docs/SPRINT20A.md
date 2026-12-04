# Sprint 20A — MateBook preparation and preflight

This is an operator-assisted hardware setup, not another application feature.
Keep Windows and use a supported, updated WSL2 Ubuntu environment initially.
Do not reset or wipe the laptop. Back up files first. Inspect battery for
damage, check cooling and connect power. Use synthetic data only.

## 1. Inventory on Windows

Open PowerShell (no administrator rights needed for this inventory):

    Get-CimInstance Win32_Processor | Select-Object Name,NumberOfCores,NumberOfLogicalProcessors
    Get-CimInstance Win32_ComputerSystem | Select-Object @{N='RAM_GiB';E={[math]::Round($_.TotalPhysicalMemory/1GB,1)}}
    Get-PSDrive C | Select-Object Name,@{N='Free_GiB';E={[math]::Round($_.Free/1GB,1)}}
    Get-CimInstance Win32_OperatingSystem | Select-Object Caption,Version,BuildNumber
    wsl --status
    wsl --list --verbose

Check Task Manager > Performance > CPU for virtualization support and
whether it is enabled. Record actual available storage on the Windows
volume holding WSL/Docker data, not just Linux virtual filesystem capacity.
Share only these non-secret inventory values, not serial numbers, account
names or raw system logs. Do not start the full campaign on an unsupported
or unpatched host, a damaged battery, or an unreliable cooling system.

## 2. Prepare Linux environment

If needed, install WSL2 and Ubuntu using Microsoft's official instructions
and restart Windows when prompted. Select a supported Ubuntu release with
Python 3.11+ (24.04 is one option). Use exactly one supported Docker setup
in WSL (Docker Engine in the distribution or Docker Desktop WSL integration,
subject to the applicable license). Verify it targets a disposable local
Linux daemon. Follow official installation instructions rather than
blindly running a remote script; do not enable public Docker TCP access.
Windows/WSL setup may require administrator approval.

- https://learn.microsoft.com/en-us/windows/wsl/install
- https://docs.docker.com/engine/install/ubuntu/
- https://docs.docker.com/desktop/features/wsl/

In the Ubuntu shell, install Git, curl, Python and venv if missing:

    sudo apt update
    sudo apt install git curl python3 python3-venv

Clone into the Linux home directory, not /mnt/c. For a private repository,
authenticate through an approved GitHub credential mechanism; never put
a token in a clone URL or shell history.

    cd ~
    git clone https://github.com/GiorgosLakkas/vrp-saas-de.git routepilot-hardware-test
    cd routepilot-hardware-test
    python3 -m venv .venv
    source .venv/bin/activate
    python -m pip install 'httpx>=0.27,<1' 'numpy>=1.26'
    docker compose version
    free -h
    df -h .

Ensure Docker works as your user with a local Unix socket. Docker daemon
access is highly privileged; do not add untrusted users or expose the
socket. Do not run these commands against a customer Docker daemon.

## 3. Run only the preflight first

    python -m benchmarks.hardware_acceptance --confirm-disposable-local-host --preflight-only

No OSRM image or graph is downloaded, no containers or volumes created,
no campaign directory written. The same prerequisite function is used for
the full campaign. It checks Linux/Python, required commands and modules,
clean checkout without .env or graph, local Docker endpoint, Linux container
mode, available loopback ports, and provisional resource floors:

- 7,000 MiB total Linux memory; 4,096 MiB initially available.
- 7,000 MiB Docker-reported memory.
- 35 GiB free checkout filesystem storage.

These are screening floors inherited from 19C (Docker memory now explicitly
checked), not OSRM sizing estimates. WSL dynamic virtual disks can show
more free space than the underlying Windows volume. Check physical Windows
free space and Docker storage independently; leave at least the same
35 GiB free on each underlying storage location, preferably more, and stop
if space becomes low. Adjust WSL resource settings only after checking
the physical RAM, swap and Windows headroom; do not assume 16 GiB installed.

A passed preflight means prerequisites were observed, not that the
hardware can preprocess or serve Upper Bavaria. Record the private JSON
and share relevant numbers if troubleshooting. A failure is a reason to
fix the identified prerequisite, not bypass it. The next step is the
existing disposable real-road campaign in SPRINT19C, followed by regional
snap tests in SPRINT19D. Do not expose ports or ingest customer records.

No paid services, OS changes, actual host measurements or benchmark runs
are performed by the repository change. CI tests resource floors and
preflight-only control flow with synthetic inputs.
