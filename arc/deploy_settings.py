"""
arc.deploy_settings
-------------------
The settings that say how this project is run (restarted, which job queues get a worker, what nginx is told).
`arc restart`, `arc build`, `arc run` and `arc deploy` read them, but until now nothing declared them: they were
invisible on the admin Settings page until someone had set one, and had no description. Declared once, at boot, so
they show up there with a description wherever they are read. The worker counts, the queues and the nginx settings
are labelled `deploy` (arc.settings APPLIES): nothing running reads them, so a change is used when `arc deploy`
(or `arc run`) runs again.
"""

from __future__ import annotations

from typing import Any

RESTART_COMMAND_KEY = "restart_command"
LINEUP_QUEUES_KEY = "lineup_queues"
GATEWAY_WORKERS_KEY = "gateway_workers"
LINEUP_WORKERS_KEY = "lineup_workers"
#: What `arc deploy prod` writes into the nginx site (arc.deploy): who may read /metrics besides this machine, the
#: per-address limit on /login, and how long nginx waits for the app.
DEPLOY_METRICS_ALLOW_KEY = "deploy_metrics_allow"
NGINX_LOGIN_RATE_KEY = "nginx_login_rate"
NGINX_LOGIN_BURST_KEY = "nginx_login_burst"
NGINX_LOGIN_ALLOW_KEY = "nginx_login_allow"
NGINX_READ_TIMEOUT_KEY = "nginx_read_timeout"
NGINX_UPLOAD_TIMEOUT_KEY = "nginx_upload_timeout"


# All four are "operator only" (arc.settings.OperatorOnlyError): they decide what `arc restart` runs and
# which processes `arc deploy` writes into systemd units, so they are changed on the server with
# `arc settings set`, never from the admin console - a web login, even a Superuser's, is not shell access.

def declare(kernel: Any) -> None:
    kernel.settings.declare(
        RESTART_COMMAND_KEY,
        type=str,
        doc="The command that restarts ARC. `arc restart` (and `arc build`) run it as written, for example "
        "`systemctl --user restart arc-desk.target`. It is run directly, not through a shell: no `&&`, pipes or "
        "`$VARIABLES` (point it at a script for those). `arc deploy` sets it for you. If empty, `arc restart` says "
        "there is nothing to run. Changed on the server only (`arc settings set`), never from the admin console.",
        operator_only=True,
    )
    kernel.settings.declare(
        LINEUP_QUEUES_KEY,
        type=str,
        doc="Which job queues the worker processes handle, as a comma-separated list such as `default,mail`. If "
        "empty, ARC uses every queue its installed plugins declare. `arc deploy` reads it to make one worker unit "
        "per queue.",
        operator_only=True,
        applies="deploy",
    )
    kernel.settings.declare(
        GATEWAY_WORKERS_KEY,
        type=int,
        doc="How many web workers (server processes that answer requests) ARC starts. If empty, ARC chooses: 2 for a "
        "development setup, or a number worked out from this machine's CPU and memory (at most 8 on its own) for "
        "production. A number you set is used as given, at least 1. Every worker keeps its own database "
        "connections, so more workers need a bigger database connection limit. Apply a change with `arc deploy`.",
        operator_only=True,
        applies="deploy",
    )
    kernel.settings.declare(
        LINEUP_WORKERS_KEY,
        type=int,
        doc="How many background-job workers ARC starts for each job queue (with `arc run` it is the total). If "
        "empty, ARC chooses: 1 for each queue in a development setup, or a number worked out from this machine for "
        "production, shared over the queues. A number you set is used as given, at least 1. Apply a change with "
        "`arc deploy`.",
        operator_only=True,
        applies="deploy",
    )

    # Read only by `arc deploy prod`, which writes them into the nginx site: a change is used when it runs again.
    # Not operator-only: each is parsed as an address, a rate or a number, never copied into nginx as text.
    kernel.settings.declare(
        DEPLOY_METRICS_ALLOW_KEY,
        type=str,
        doc="Who may read /metrics through nginx besides this machine (for example the Prometheus server), as a "
        "comma-separated list of addresses or ranges such as `203.0.113.7,10.0.0.0/24`. Empty: only this machine. "
        "Used when `arc deploy prod` runs again.",
        applies="deploy",
    )
    kernel.settings.declare(
        NGINX_LOGIN_RATE_KEY,
        type=str,
        doc="How many logins one address may make through nginx: `10` or `10r/s` per second, or `300r/m` per "
        "minute. Beyond it, and its burst, nginx answers 429 without asking ARC. Empty: 10 a second. Used when "
        "`arc deploy prod` runs again.",
        applies="deploy",
    )
    kernel.settings.declare(
        NGINX_LOGIN_BURST_KEY,
        type=int,
        doc="How many logins beyond `nginx_login_rate` one address may make at once, 0 to 1000. Empty: 50. Used "
        "when `arc deploy prod` runs again.",
        applies="deploy",
    )
    kernel.settings.declare(
        NGINX_LOGIN_ALLOW_KEY,
        type=str,
        doc="Addresses or ranges exempt from the nginx login limit, such as an office network: a comma-separated "
        "list like `203.0.113.0/24`. Used when `arc deploy prod` runs again.",
        applies="deploy",
    )
    kernel.settings.declare(
        NGINX_READ_TIMEOUT_KEY,
        type=int,
        doc="Seconds nginx waits for ARC on an ordinary request, 1 to 3600. Empty: 60. Used when `arc deploy prod` "
        "runs again.",
        applies="deploy",
    )
    kernel.settings.declare(
        NGINX_UPLOAD_TIMEOUT_KEY,
        type=int,
        doc="Seconds nginx waits for ARC on a streaming upload, 1 to 3600: ARC answers only once the file is "
        "stored, which for a large file can take minutes. Empty: 900. Used when `arc deploy prod` runs again.",
        applies="deploy",
    )
