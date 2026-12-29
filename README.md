# ClaudeRunner

[![tests](https://github.com/d-Trading165/claude-runner/actions/workflows/tests.yml/badge.svg)](https://github.com/d-Trading165/claude-runner/actions/workflows/tests.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

ClaudeRunner watches several folders at once, each called a **channel**. When a job file lands in a channel's `input/` folder, it runs the job in PowerShell and writes the results to that channel's `output/` folder. The Tkinter dashboard shows and controls every channel. Only the Python standard library is needed.

## Requirements
- Python 3.9+ from python.org. The standard installer includes Tkinter. Tick **"Add python.exe to PATH"** during install.
- Windows PowerShell (already on Windows). Git Bash and pwsh can be switched on later in `config.json`.

## Start
```
start_dashboard.bat          # dashboard (no console window)
python dashboard.py          # dashboard with console
python runner.py [ch1 ch2]   # headless, same config
```
The first run creates `config.json` and `channels/ch1..ch3/`.

**Start with Windows:** put a shortcut to `start_dashboard.bat` in the Startup folder (open it with `Win+R` → `shell:startup`). To turn this off, delete the shortcut or disable it in Task Manager → Startup apps. If you want watchers to start on their own at login, tick *"Start this watcher when the dashboard opens"* on each channel's General tab.

## Submitting jobs
Job files must be named `<project>__<job>.<ext>`, for example `website__build.ps1`.

```
python submit.py status
python submit.py submit ch1 website examples\hello.ps1
python submit.py submit auto website deploy.ps1      # the project's own channel, or the first free one
python submit.py claim ch2 website
python submit.py release ch2 website
```

| Type | Runs with |
|---|---|
| `.ps1` | `powershell.exe -File` |
| `.json` | `{"shell": "powershell", "command": "...or [lines]", "timeout": 60, "env": {}, "cwd": "..."}` |
| `.sh` / `.py` | Git Bash / Python, once enabled under `"shells"` in config.json |

Each job gets its own folder, `output/<time>__<project>__<job>/`, containing the job file, `stdout.log`, `stderr.log` and `result.json`. The job runs inside that folder. It can also find the folder through `$env:CLAUDERUNNER_OUTPUT`.

## Channel locking (one project per channel)
- The first job or claim on a free channel locks it to that project (`channels/<ch>/channel.lock`).
- While it is locked, `submit.py` refuses jobs from other projects (exit code 2, "BLOCKED"). Files dropped in by hand from another project, or without a project tag, are moved to `rejected/` with a `.reason.txt` and are never run.
- The lock stays until the channel is **cleared**: use the dashboard's **Clear channel** button or `submit.py release`. You can also turn on auto-release (General tab: after N idle minutes, or when the watcher stops).

## Permissions (per channel)
Each channel has a **User** profile and an **Admin** profile. The **Admin mode** toggle picks which one is used.
- User (default): normal PowerShell, `RemoteSigned`, `.ps1` only, 5-minute limit, no inline commands, minimal environment.
- Admin: elevated PowerShell (a UAC prompt for each job unless the dashboard is elevated), `Bypass`, all shells, inline commands, custom working directory, 1-hour limit.

Every field in both profiles can be edited on the Permissions tab.

Notes:
- If the dashboard itself runs elevated (the **Restart as admin** button), every job runs elevated, including user-mode jobs. To keep user mode non-elevated, run the dashboard normally.
- These permissions are guard rails, not a sandbox. Jobs still run as your Windows user.

## Auto-disconnect (per channel)
You can stop a channel's watcher automatically after N idle minutes, after N minutes of session time, after N jobs, at a set time (HH:MM), when the queue empties, or after a failed job. Each rule is checked between jobs, so a running job is never cut off.

## Adding channels / shells
- **Channels:** use **+ Add channel** on the dashboard, or add `"ch4": {}` under `"channels"` in `config.json`.
- **Git Bash:** install Git for Windows, set `shells.gitbash.enabled` to `true`, and add `gitbash` to a profile's *Allowed shells*.

## Tests
```
python -m pip install pytest
python -m pytest -q
```
Each test gets its own config and `channels/` folder under a temporary directory, so a real install is never touched. The suite covers:

- job-file naming and the project lock, including eight projects racing for one channel and a corrupt lock file (which blocks rather than being taken over);
- `config.json` defaults, merging and validation;
- the submission API and `submit.py` exit codes (0 ok, 1 error, 2 blocked);
- real PowerShell jobs end to end: output files, exit codes, the time limit, the minimal environment, and rejection of untagged or other-project files;
- every permission denial (inline commands, custom working directory, disabled or disallowed shells, malformed JSON jobs);
- the watcher: each auto-disconnect rule, lock release, kill, and clear;
- a smoke test that the dashboard builds.

Not covered by automated tests: admin mode end to end, because it needs a UAC prompt (the tests check only how the admin profile builds a command, and a fixture fails any test that tries to elevate), and the dashboard's buttons.

## License
MIT. See [LICENSE](LICENSE).
