<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="frontend/public/brand/trinetra-logo-dark.svg">
    <img src="frontend/public/brand/trinetra-logo-light.svg" alt="TRINETRA" height="96">
  </picture>
</p>

# TRINETRA

**A software-only multi-UAV platform for GPS spoofing detection and adaptive mission reconfiguration.**

> Simulation only: PX4 SITL and Gazebo. No flight hardware, no radio transmission, no control of any real aircraft. Nothing here is real flight evidence.

## Project

| | |
|---|---|
| Institution | B.M.S. College of Engineering, Department of Computer Science and Engineering |
| Type | Mini project |
| Team | Tanmay Atmakur (1WA24CS312), Zaid Kamal (1WA24CS338), Tanish A P (1WA24CS310), Vanashree Nadiger (1WA24CS321) |
| Guide | Dr. Priyanka Chandrashekhar Hiremath, Assistant Professor, Department of CSE, BMSCE |
| Cluster head | Dr. Shubha V Rao, Cluster B |
| Primary SDG | SDG 9: Industry, Innovation and Infrastructure |

## What it does

- **Plan** a mission with primary aircraft, decoys (about 20 m beside their primary) and standby aircraft. Saved plan versions never change, and an Operator can fly only a version a General has approved.
- **Fly** it as a 5 to 6 aircraft PX4 fleet in Gazebo and supervise it on a 3D map.
- **Detect** GPS spoofing with a gradient-boosting model that watches GPS against velocity and IMU data.
- **Grade** each threat: Clear, Watch, Suspected, Confirmed, plus Critical.
- **Alert** with a sound and a flashing warning triangle.
- **Act**, when the operator chooses to: Pause, Resume on track, Return to launch, Land here, Restart at mission start, Reassign (hand over to a standby), Switch primary, or Keep monitoring.

No response command runs automatically. Commands are written to an audit log, and refused threat responses, Resume on track, Reassign, Land here and disarm requests are recorded with the reason.

## Features

- **Eight Jammu and Kashmir missions** (Uri, Poonch ×2, Kupwara, Gurez ×2, Rajouri, Tangdhar), each with 4 attack experiments: 32 in total. The places are real; no military installation is used, and the Gazebo ground is flat.
- **Attack Lab:** pick a mission from a dropdown, press **Implement** to run a simulated attack on it, and **Re-arm** to run it again. The seeded attacks start 42 to 57 s on the aircraft's own clock.
- **Visible attacks:** a hollow red **Reported GPS** marker, joined by a line to the true position, with an "attack in progress" notice.
- **Alert sound** with an on/off switch and a **Test sound** button.
- **Map:** CesiumJS 3D map with a **Follow** control for any aircraft.
- **Two roles:** `GENERAL` (administers accounts and approves plans) and `OPERATOR`.
- **Data tools:** reset with verified backup, and a health check (`trinetra_doctor.py`).

## Architecture

```mermaid
flowchart LR
    B["Browser<br/>React · TypeScript · Vite · CesiumJS"]
    A["FastAPI backend"]
    D[("SQLite<br/>backend/trinetra.db")]
    W["WSL2 Ubuntu<br/>PX4 SITL (one per aircraft)<br/>+ Gazebo X500"]
    B <-- "REST / WebSocket" --> A
    A --- D
    A -- "fixed wsl.exe commands" --> W
    W -- "MAVLink and pose data over UDP" --> A
```

| Backend (`backend/app/`) | What it covers |
|---|---|
| `auth_routes.py`, `security.py`, `authorization.py` | Accounts, sessions, CSRF and role checks |
| `mission_planning/`, `mission_plan_routes.py` | Routes, validation, launch sites, mission catalogue |
| `execution_routes.py`, `mission_execution/`, `restart_routes.py`, `fleet_routes.py` | Running missions and the simulated fleet |
| `telemetry/` | PX4 and Gazebo data, WSL adapters |
| `research/`, `research_routes.py` | Threat model, attack injection, live assessment |
| `attack_lab_routes.py` | Attack experiments |
| `operator_control.py`, `response_routes.py` | Operator commands and threat responses |
| `persistence/database.py` | Tables and queries |

The frontend (`frontend/src/`) has these pages: Overview, Mission Control, Quick Mission, Scenario Lab, Attack Lab, Fleet, Analytics, History and Research. Page code is in `components/`, the API client in `services/api.ts`, and the Overview visuals in `visuals/`.

## Requirements

| Need | Used and tested |
|---|---|
| Windows with WSL2, distribution named `Ubuntu` | Windows 11, Ubuntu 24.04 |
| Python on Windows | 3.9 (3.9.0) |
| Node.js | 24.12.0 (the test runner needs 22.12 or newer) |
| In WSL | PX4 SITL built (commit `14a7aec`), Gazebo Sim 8.15.0, Python 3.12.3 with `pymavlink` 2.4.50 |
| Laptop | 15.4 GB RAM, 4 cores / 8 threads, WSL limited to 4 GB |

**Capacity:** up to 6 aircraft ran reliably on the test laptop. Close other browsers before a 5 or 6 aircraft run.

**Two fixed paths.** To run the simulator as the code stands:

1. Clone the repository to `D:\TRINETRA` (WSL reads it as `/mnt/d/TRINETRA`).
2. The PX4 checkout path is written into the code. Change it to yours in `backend/app/telemetry/fleet_manager.py` (`PX4_ROOT`), `backend/tools/wsl_fleet_manager.py` (`DEFAULT_PX4_ROOT`), `backend/tools/wsl_mission_executor.py` and `backend/tools/trinetra_doctor.py`.

To install PX4 and Gazebo, follow [docs/PX4_SETUP.md](docs/PX4_SETUP.md). The website, planning and tests work without the simulator.

## First run

1. Pull the repository (`git pull`, or clone it).
2. Install the backend and frontend packages: steps 1 and 2 of [Setup](#setup-first-time) below. For attack detection, also train the threat model (step 4 there).
3. Start the backend and the frontend, as under [Run](#run).
4. On the same computer, open http://127.0.0.1:5173 and go to Sign in.
5. On the **First-time setup** panel, choose the password (12 to 128 characters) for **TRINETRA-GENERAL**. The username is fixed. You are signed in, and the sample missions and Attack Lab data in [backend/seed](backend/seed/README.md) are loaded.
6. Other people then register from the sign-in page, and the General approves them.

Setup works **only once**, and **only from the computer that runs the backend**. It does not exist once any account exists.

Each copy of the project keeps its own database. The sample data is a snapshot taken when it was loaded, so changes made on one computer do not appear on another.

If you already have a `backend/trinetra.db` with users in it, the panel is not shown. To start fresh, stop the backend and delete that file once (with `trinetra.db-wal` and `trinetra.db-shm` if present). This erases everything in it, so keep a copy if it matters.

## Setup (first time)

All commands are PowerShell. Run each block **from the folder named above it**.

**1. Python environment and packages**, from `D:\TRINETRA`:

```powershell
py -3.9 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
```

**2. Frontend packages**, from `D:\TRINETRA\frontend`:

```powershell
npm.cmd ci
```

**3. First account:** nothing to run here. The sign-in screen asks for it, see [First run](#first-run). Where that screen is refused (for example the backend runs in Docker), create the account from `D:\TRINETRA\backend` instead. This asks for a password with hidden input and loads no sample data:

```powershell
..\.venv\Scripts\python.exe -m app.provision_general --username trinetra-general --full-name "TRINETRA General"
```

**4. Train the threat model**, from `D:\TRINETRA\backend`. The model file is not stored in Git, so a fresh clone has no detector until you do this. It took about 6 minutes on the test laptop:

```powershell
..\.venv\Scripts\python.exe -m app.research.threat_models
```

A model trained this way uses synthetic data only. It is not identical to the model behind earlier live runs, which also used recorded simulator flights. Training rewrites `research_artifacts/metrics.json` and `model_card.md`, so Git will show them as changed.

**5. Simulator connection** (needed only to fly). Get the two addresses:

```powershell
(Get-NetIPAddress -InterfaceAlias "vEthernet (WSL*)" -AddressFamily IPv4).IPAddress   # Windows side
wsl.exe -d Ubuntu hostname -I                                                          # WSL side
```

Create a file named `.env` in `D:\TRINETRA`, using your two addresses. Both change when WSL restarts.

```ini
TRINETRA_PX4_UDP_ENABLED=true
TRINETRA_PX4_UDP_BIND_HOST=<Windows side address>
TRINETRA_PX4_UDP_ALLOWED_SOURCE_IP=<WSL side address>
TRINETRA_GAZEBO_POSE_UDP_ENABLED=true
TRINETRA_GAZEBO_POSE_UDP_BIND_HOST=<Windows side address>
TRINETRA_GAZEBO_POSE_UDP_ALLOWED_SOURCE_IP=<WSL side address>
```

[.env.example](.env.example) lists the other settings. Do not copy its `TRINETRA_SESSION_COOKIE_SECURE=true` line for local `http` use. Keep `.env` out of Git.

## Run

**Backend**, from `D:\TRINETRA\backend`:

```powershell
..\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

**Frontend**, in a second terminal, from `D:\TRINETRA\frontend`:

```powershell
npm.cmd run dev
```

Open **http://127.0.0.1:5173** and sign in.

**Load the J&K missions** (only if the sample data was not loaded; running it on top duplicates them), in a third terminal from `D:\TRINETRA\backend`, with the backend running. The seed script reads the account from environment variables, so this block asks for the `trinetra-general` password with hidden input and clears it afterwards:

```powershell
$secure = Read-Host "Password for trinetra-general" -AsSecureString
$env:TRINETRA_SEED_USER = "trinetra-general"
$env:TRINETRA_SEED_PASSWORD = [System.Net.NetworkCredential]::new("", $secure).Password
..\.venv\Scripts\python.exe tools\seed_jk_missions.py
Remove-Item Env:TRINETRA_SEED_PASSWORD, Env:TRINETRA_SEED_USER
```

**Check the setup** at any time, from `D:\TRINETRA`:

```powershell
.\.venv\Scripts\python.exe backend\tools\trinetra_doctor.py
```

**Stop:** press `Ctrl+C` in the two terminals. `wsl --shutdown` stops WSL and everything in it, including the simulator.

## Running on a Mac (Apple Silicon)

Everything above is the Windows set-up and is unchanged. On a Mac the website, planning, Attack Lab and tests run natively. The simulator (PX4 SITL + Gazebo Harmonic + X500) runs in an **Ubuntu 24.04 ARM virtual machine reached over SSH**. That is the recommended route, and the Mac default: the TRINETRA simulator tools read Linux `/proc` to find and stop PX4, Gazebo and their bridges, so they run unchanged in a Linux VM but not on macOS itself.

How the backend reaches the simulator is chosen by `TRINETRA_SIM_BACKEND` (see `backend/app/sim_runner.py`):

| Value | Default on | What it runs |
|---|---|---|
| `wsl` | Windows | `wsl.exe --distribution Ubuntu --exec python3 /mnt/d/TRINETRA/backend/tools/<tool> ...` (exactly as before) |
| `ssh` | macOS | `ssh <host> -- '<python> <tools dir>/<tool> ...'` (key-based, never prompts) |
| `local` | Linux | `<python> <tools dir>/<tool> ...` on this machine (on macOS: experimental, see below) |

Other settings, all optional on Windows (the defaults are today's values): `TRINETRA_PX4_ROOT`, `TRINETRA_SIM_TOOLS_DIR`, `TRINETRA_SIM_PYTHON`, `TRINETRA_WSL_DISTRO`, `TRINETRA_SIM_SSH_HOST`, `TRINETRA_SIM_SSH_PORT`, `TRINETRA_SIM_SSH_KEY` (path to a key file, never a password), `TRINETRA_SIM_SSH_CONTROL` (`on` by default: one shared SSH connection, so status polls stay fast), `TRINETRA_GZ_BIN_DIR` (folder holding `gz`, put first on `PATH`).

At start-up the backend prints one line such as `[TRINETRA] Simulator backend: ssh (host trinetra-vm); PX4 found, Gazebo found, tools found, pymavlink found`. The check runs in the background; turn it off with `TRINETRA_SIM_STARTUP_CHECK=off`. With `TRINETRA_SIM_REQUIRED=on` the backend refuses to start, and says why, when PX4, Gazebo, the tools or pymavlink are not found.

### 1. Website and tests (no simulator)

From `~/Trinetra_Mac` (Homebrew Python 3.12 and Node 22.12 or newer):

```zsh
/opt/homebrew/bin/python3.12 -m venv .venv
.venv/bin/python -m pip install -r backend/requirements.txt
(cd frontend && npm ci)
```

First account: nothing to run. Start both parts (below) and use the First-time setup panel, see [First run](#first-run).

Run, each in its own terminal:

```zsh
cd backend && ../.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
cd frontend && npm run dev                                   # then open http://127.0.0.1:5173
```

Only if the sample data was not loaded: load the J&K missions once, from `backend`, with the backend running (the password is read hidden and removed afterwards):

```zsh
export TRINETRA_SEED_USER=trinetra-general
read -rs "TRINETRA_SEED_PASSWORD?Password for trinetra-general: "; echo; export TRINETRA_SEED_PASSWORD
../.venv/bin/python tools/seed_jk_missions.py
unset TRINETRA_SEED_PASSWORD TRINETRA_SEED_USER
```

Tests: `cd backend && ../.venv/bin/python -m pytest -q tests` and `cd frontend && npm test`.

### 2. The simulator VM (Multipass, Ubuntu 24.04 ARM)

These steps install software and need an administrator password; run them yourself. On the Mac:

```zsh
brew install --cask multipass
multipass launch 24.04 --name trinetra --cpus 6 --memory 8G --disk 40G
multipass mount ~/Trinetra_Mac trinetra:/home/ubuntu/Trinetra_Mac          # the VM runs the tools from this folder, like WSL reads /mnt/d
ssh-keygen -t ed25519 -f ~/.ssh/trinetra_vm -N ""                           # a key only for this VM (no passphrase: the backend cannot answer prompts)
multipass exec trinetra -- bash -c 'mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys' < ~/.ssh/trinetra_vm.pub
multipass info trinetra | grep IPv4                                         # the VM address, for example 192.168.64.5
```

Add this to `~/.ssh/config` (use the VM address), then run `ssh trinetra-vm true` once and accept the host key:

```
Host trinetra-vm
    HostName <VM address>
    User ubuntu
    IdentityFile ~/.ssh/trinetra_vm
```

Inside the VM (`multipass shell trinetra`), build PX4 SITL at the commit the project uses, with Gazebo Harmonic, plus pymavlink for the tools:

```bash
git clone --recursive https://github.com/PX4/PX4-Autopilot.git ~/PX4-Autopilot
cd ~/PX4-Autopilot && git checkout 14a7aec && git submodule update --init --recursive
bash ./Tools/setup/ubuntu.sh --no-nuttx                                     # PX4's own installer: toolchain and Gazebo Harmonic (asks for sudo)
make px4_sitl_default
sudo apt-get install -y python3-venv
python3 -m venv ~/trinetra-venv && ~/trinetra-venv/bin/pip install pymavlink==2.4.50
HEADLESS=1 make px4_sitl gz_x500                                            # optional smoke test: PX4 + Gazebo server, no window; Ctrl+C to stop
```

TRINETRA always starts Gazebo as a server only (no window, `TRINETRA_GAZEBO_GUI` off), which is the same as `HEADLESS=1`.

### 3. Connect the backend to the VM

Find the Mac's address on the VM network (`multipass exec trinetra -- ip route | grep default` shows it after `via`, usually `192.168.64.1`). Then create `~/Trinetra_Mac/.env`:

```ini
TRINETRA_SIM_BACKEND=ssh
TRINETRA_SIM_SSH_HOST=trinetra-vm
TRINETRA_PX4_ROOT=/home/ubuntu/PX4-Autopilot
TRINETRA_SIM_TOOLS_DIR=/home/ubuntu/Trinetra_Mac/backend/tools
TRINETRA_SIM_PYTHON=/home/ubuntu/trinetra-venv/bin/python
TRINETRA_PX4_UDP_ENABLED=true
TRINETRA_PX4_UDP_BIND_HOST=<Mac address on the VM network>
TRINETRA_PX4_UDP_ALLOWED_SOURCE_IP=<VM address>
TRINETRA_GAZEBO_POSE_UDP_ENABLED=true
TRINETRA_GAZEBO_POSE_UDP_BIND_HOST=<Mac address on the VM network>
TRINETRA_GAZEBO_POSE_UDP_ALLOWED_SOURCE_IP=<VM address>
```

The VM's bridges send telemetry to their default gateway, which is the Mac. Start the VM before the backend (the Mac address exists only while the VM runs). If macOS asks whether Python may accept incoming connections, allow it. Then check with `.venv/bin/python backend/tools/trinetra_doctor.py`.

### Native macOS (experimental, opt-in)

PX4's current macOS instructions support Apple Silicon and Gazebo Harmonic (`HEADLESS=1 make px4_sitl gz_x500`), so PX4 and Gazebo themselves can run on the Mac. TRINETRA's simulator tools cannot yet: with `TRINETRA_SIM_BACKEND=local` on macOS, activation fails at once with `No such file or directory: '/proc/meminfo'`, because the tools find processes through Linux `/proc`. Making them work natively needs a port of `backend/tools/wsl_fleet_manager.py` and `wsl_mission_executor.py` (not done). The settings for when it is: `TRINETRA_SIM_BACKEND=local`, `TRINETRA_PX4_ROOT=<your PX4 checkout>`, `TRINETRA_GZ_BIN_DIR=<folder holding gz>`.

## Demo walkthrough

1. Sign in as the General.
2. **Scenario Lab:** under **Open saved draft** choose *Kupwara LoC sector perimeter patrol*, then **Deploy to Mission Control**. If the page offers to verify the fleet or to deploy as a plan only, either lets you continue.
3. **Mission Control:** click anywhere on the page, then **Test sound**.
4. Press **Restart at mission start** and confirm. This restarts the simulator at the mission's location.
5. Press **Start in simulation** and confirm.
6. **Attack Lab:** pick the Kupwara mission in the dropdown, find *sudden position jump of px4-2*, and switch **Implement** on. You can also do this before step 5.
7. **Back in Mission Control**, at 47 s on the aircraft's clock (about 52 s after Start), for 25 s:
   - the **Reported GPS** marker appears 150 m from px4-2,
   - the notice names the aircraft, the attack and the time left,
   - the warning triangle flashes, the alert tone plays and the threat level reaches Confirmed.
8. In **Attack Lab**, press **Re-arm** to run it again.
9. Under **Keep control**, press **Reassign…** to hand a route to a ready standby, or **Switch primary…**. If it is not possible, the reason is shown.

Jumps are the quickest attacks to detect. The gradual drift on a decoy is the least reliable: in one run it was noticed only when the attack ended.

## Tests

| What | From | Command | Result on a fresh clone |
|---|---|---|---|
| Backend tests | `backend` | `..\.venv\Scripts\python.exe -m pytest -q tests` | 898 passed, 1 skipped |
| Frontend tests | `frontend` | `npm.cmd test` | 484 passed |
| Type check | `frontend` | `npx.cmd tsc --noEmit -p .` | no errors |
| Production build | `frontend` | `npm.cmd run build` | succeeds (warns about one large chunk) |

The backend suite takes 5 to 9 minutes. Run it in Git Bash if Windows PowerShell cuts off the long output.

## Measured results

Measured on the test laptop, in simulation.

| Measure | Result |
|---|---|
| Cross-track error, clean Kupwara patrol, 4 aircraft at 60 m/s | maximum 3.0 m, mean 0.7 to 1.0 m |
| Start of 5 aircraft (three cold starts) | 37 to 38 s |
| Copying a Gazebo snapshot (5 aircraft, 3000 trail points each) | 240 ms with trails, 0.17 ms after leaving them out |
| Fleet run status through WSL, calls batched | 1422 ms to 63 ms |
| Follow camera, distance of the aircraft from the centre | within 0.4 px |

## Known limitations

- The detector was trained on flights of about 3 to 17 m/s. The demo missions fly at up to 60 m/s, and one clean 5-minute patrol at 60 m/s raised four Watch alerts.
- Drift attacks take much longer to detect than jumps, offsets or signal loss.
- Hand-over, Return to launch, Land here and Restart have not all been verified in live flights.
- Attacks change only the monitor's software copy of the GPS data. PX4 itself is never spoofed.
- Gazebo terrain is flat: the places and altitudes are real, the mountains are not simulated.
- The test laptop is limited to 6 aircraft.
- Take-off to 100 m takes about 40 to 42 s, which is why attacks start at 42 to 57 s.

## Project structure

```text
TRINETRA/
├── backend/     FastAPI app, WSL tools, tests, database migrations, model reports
├── frontend/    React and TypeScript web app, public assets
├── docs/        Setup guides, design notes, run logs, audits
├── brand/       Logo package
├── .env.example Settings template
└── TRINETRA_*.md  Architecture, API, data, test and risk documents
```

## Documentation

| Document | Contents |
|---|---|
| [docs/HOW_TO_START_A_RUN.md](docs/HOW_TO_START_A_RUN.md) | Running a mission, and what to do when something is red |
| [docs/JK_SCENARIOS.md](docs/JK_SCENARIOS.md) | Missions, attacks, timing, reset and seed |
| [docs/THREAT_RESPONSES.md](docs/THREAT_RESPONSES.md) | Operator responses |
| [docs/FLEET_CAPACITY.md](docs/FLEET_CAPACITY.md) | Capacity and performance measurements |
| [docs/PX4_SETUP.md](docs/PX4_SETUP.md) | PX4 and Gazebo installation |
| [docs/DETECTOR_LOOPHOLES.md](docs/DETECTOR_LOOPHOLES.md) | Where the detector falls short |
| [docs/AUTHENTICATION.md](docs/AUTHENTICATION.md) | Accounts and sessions |
| [docs/DATABASE_MIGRATIONS.md](docs/DATABASE_MIGRATIONS.md) | SQLite and optional PostgreSQL |
| [TRINETRA_API_CONTRACT.md](TRINETRA_API_CONTRACT.md) | API routes |
| [TRINETRA_IMPLEMENTATION_PROGRESS.md](TRINETRA_IMPLEMENTATION_PROGRESS.md) | Development history and current state |

## Data safety

`backend/trinetra.db` holds accounts, missions and the audit log. Git ignores it; keep your own backups. `backend/tools/reset_data.py --dry-run` shows what a reset would remove.

## Usage

Academic project for B.M.S. College of Engineering. The repository has no licence file. Third-party asset credits are in [docs/ASSET_CREDITS.md](docs/ASSET_CREDITS.md) and [docs/MEDIA_CREDITS.md](docs/MEDIA_CREDITS.md).
