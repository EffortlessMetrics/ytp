# Working on YTP

YTP is a Python 3.15 CLI that manages yt-dlp through subprocesses. Read README.md
and the relevant docs before changing behavior. Use uv, Ruff, ty, and pytest.

Preserve archive identity, existing user files, retryability, and explicit engine
policy. A ledger entry or metadata sidecar is not proof of acquired media.
Presence, size, hash, and probe evidence have distinct meanings. Do not move or
delete media implicitly. Engine generations are immutable after readiness;
background activation cannot change an active run's command or override later
pin/manual actions. Managed arguments own paths and completion events; raw
upstream behavior belongs behind `ytp run`.

Run affected tests and the checks in CONTRIBUTING.md. Use generated localhost
media and synthetic fixtures. Live source qualification needs explicit scope;
do not use personal credentials without authorization. Public files must contain
no private operational examples, account details, raw logs, or secrets.

Keep the requested scope. Do not publish packages, create releases, change
repository settings, or add deployment workflows merely because an implementation
task is authorized.
