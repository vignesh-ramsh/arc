#!/usr/bin/env bash
#
# arc-server-setup.sh
# ---------------------------------------------------------------------------
# Provisions a machine with:
#   1. Python 3.12 (uses the system one if already present, else uv-managed)
#   2. uv
#   3. The `arc` CLI, built from the kernel repo
#
# LINUX and macOS, for yourself: run as YOUR USER, without sudo. Everything
# goes under your home folder (~/.local/share/arc, symlinks in ~/.local/bin,
# ARC_KERNEL_REPO and PATH in your shell profile). Needs git, which only an
# administrator can install (macOS: `xcode-select --install`).
#
#   ARC_KERNEL_REPO=git@github.com:you/kernel.git ./setup.sh
#
# LINUX, for every user of a server: run as root. Everything is installed
# system-wide (/opt/arc, symlinks in /usr/local/bin, ARC_KERNEL_REPO in
# /etc/profile.d), so ANY user who logs into the server can run
# `arc init myproject` immediately. This also installs git and cron if missing.
#
#   sudo ARC_KERNEL_REPO=git@github.com:you/kernel.git ./setup.sh
#   sudo ARC_KERNEL_REPO=/some/local/path ./setup.sh
#
# Safe to re-run on both: pulls latest instead of re-cloning, re-installs
# editable in place, overwrites symlinks idempotently, never duplicates the
# shell-profile block.
# ---------------------------------------------------------------------------

set -euo pipefail

OS="$(uname -s)"
case "$OS" in
  Linux|Darwin) ;;
  *) echo "[arc-setup] ERROR: unsupported OS '$OS' (Linux and macOS only; on Windows use WSL2)." >&2; exit 1 ;;
esac

ARC_KERNEL_REPO="${ARC_KERNEL_REPO:-}"
ARC_KERNEL_BRANCH="${ARC_KERNEL_BRANCH:-main}"
# Whom to install for: yourself (no root), or on Linux as root everybody.
if [ "$OS" = Linux ] && [ "$(id -u)" -eq 0 ]; then EVERYBODY=yes; else EVERYBODY=no; fi
if [ "$EVERYBODY" = no ]; then
  # per-user: nothing here needs root, and /opt is not writable without it
  ARC_INSTALL_DIR="${ARC_INSTALL_DIR:-$HOME/.local/share/arc}"
  LINK_DIR="${ARC_LINK_DIR:-$HOME/.local/bin}"
else
  ARC_INSTALL_DIR="${ARC_INSTALL_DIR:-/opt/arc}"
  LINK_DIR="${ARC_LINK_DIR:-/usr/local/bin}"
fi
PYTHON_VERSION="3.12"

# If uv ends up downloading a managed Python (see below), force it to land
# inside $ARC_INSTALL_DIR — which gets chmod'd world-readable later in this
# script — rather than uv's default of $HOME/.local/share/uv/python. Under
# `sudo`, $HOME is /root, which is 700 by default: any venv built against a
# Python installed there is permission-denied for every other user, no
# matter what gets chmod'd afterward. This must be set before any `uv
# python` command runs.
export UV_PYTHON_INSTALL_DIR="$ARC_INSTALL_DIR/python"

if [ -t 1 ]; then
  C_GREEN='\033[0;32m'; C_YELLOW='\033[0;33m'; C_RED='\033[0;31m'; C_RESET='\033[0m'
else
  C_GREEN=''; C_YELLOW=''; C_RED=''; C_RESET=''
fi
log()  { echo -e "${C_GREEN}[arc-setup]${C_RESET} $1"; }
warn() { echo -e "${C_YELLOW}[arc-setup]${C_RESET} $1"; }
die()  { echo -e "${C_RED}[arc-setup] ERROR:${C_RESET} $1" >&2; exit 1; }

# ln -sf fails with "are the same file" if the target already resolves to the
# exact same path as the source (e.g. a prior run already symlinked it, or it
# was pre-installed there some other way). That failure is otherwise fatal
# under `set -e`, so every symlink in this script goes through this guard.
# `readlink -f` exists on Linux and on macOS 12.3+; older macOS falls back to python.
real_path() {
  readlink -f "$1" 2>/dev/null || python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$1"
}
safe_symlink() {
  local src="$1" dst="$2"
  if [ -e "$dst" ] && [ "$(real_path "$src")" = "$(real_path "$dst")" ]; then
    return 0
  fi
  ln -sf "$src" "$dst"
}

# ---------------------------------------------------------------------------
# Pre-flight
# ---------------------------------------------------------------------------
if [ "$OS" = "Darwin" ] && [ "$(id -u)" -eq 0 ]; then
  die "Run this as your normal user, not root: on macOS it installs under your home folder (a root install would leave root-owned files in it).\n  Usage: ARC_KERNEL_REPO=<git-url-or-path> $0"
fi
if [ -z "$ARC_KERNEL_REPO" ]; then
  die "ARC_KERNEL_REPO is not set.\n  Usage: ARC_KERNEL_REPO=<git-url-or-path> $0\n  (Linux, for every user of the server: sudo ARC_KERNEL_REPO=<git-url-or-path> $0)"
fi

log "Target: $ARC_KERNEL_REPO (branch: $ARC_KERNEL_BRANCH)"
log "Install directory: $ARC_INSTALL_DIR"

# ---------------------------------------------------------------------------
# noexec check — this is what actually caused the last round's failure that
# survived a correct permission fix: some corporate/hardened images mount
# /opt (or another parent of it) with noexec. Standard chmod/chown CANNOT
# fix this — it's enforced at the mount level, above the filesystem's own
# permission bits, and blocks execution even for root. Better to fail loudly
# here, before doing any work, than to silently produce a broken install.
# ---------------------------------------------------------------------------
mkdir -p "$ARC_INSTALL_DIR" "$LINK_DIR"
if [ "$OS" = "Linux" ] && command -v findmnt >/dev/null 2>&1; then
  MOUNT_OPTS="$(findmnt -no OPTIONS --target "$ARC_INSTALL_DIR" 2>/dev/null || true)"
  if echo "$MOUNT_OPTS" | grep -qw noexec; then
    MOUNT_TARGET="$(findmnt -no TARGET --target "$ARC_INSTALL_DIR" 2>/dev/null)"
    die "The filesystem mounted at '$MOUNT_TARGET' has the 'noexec' option set \
(options: $MOUNT_OPTS). Nothing under $ARC_INSTALL_DIR could ever be executed, \
by any user, including root — this is enforced at the mount level and no \
chmod/chown can work around it. Re-run with a different install directory on \
a filesystem without noexec, e.g.: \
sudo ARC_KERNEL_REPO=... ARC_INSTALL_DIR=/usr/local/arc $0"
  fi
fi

# ---------------------------------------------------------------------------
# git (install via apt if missing and apt is available; macOS: it comes with
# the Xcode command line tools, which only the user can approve)
# ---------------------------------------------------------------------------
if ! command -v git >/dev/null 2>&1; then
  if [ "$OS" = "Darwin" ]; then
    die "git not found. Install the Xcode command line tools (run: xcode-select --install) or 'brew install git', then re-run."
  elif [ "$EVERYBODY" = no ]; then
    die "git not found. Ask an administrator to install it (Ubuntu and Debian: sudo apt-get install git), then re-run."
  elif command -v apt-get >/dev/null 2>&1; then
    log "Installing git via apt..."
    apt-get update -qq && apt-get install -y -qq git
  else
    die "git not found and apt-get isn't available. Install git manually first."
  fi
fi

# cron runs the nightly backup that `arc init` sets up; a small server image may come without it. Everything else works
# without cron, so its absence is a warning and not a stop.
if [ "$OS" = Linux ] && ! command -v crontab >/dev/null 2>&1; then
  if [ "$EVERYBODY" = yes ] && command -v apt-get >/dev/null 2>&1; then
    log "Installing cron via apt (for the nightly backup)..."
    { apt-get update -qq && apt-get install -y -qq cron; } || warn "Could not install cron: 'arc init' cannot set up the nightly backup."
  else
    warn "cron not found. Without it 'arc init' cannot set up the nightly backup. An administrator can install it (Ubuntu and Debian: sudo apt-get install cron)."
  fi
fi
log "git: $(git --version)"

# ---------------------------------------------------------------------------
# uv — installed once, then symlinked into $LINK_DIR (for everybody:
# /usr/local/bin; for yourself: ~/.local/bin, uv's own home).
# ---------------------------------------------------------------------------
if ! command -v uv >/dev/null 2>&1; then
  log "Installing uv..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  # The installer puts it under $HOME/.local/bin — pick that up for this
  # script's own PATH before continuing.
  export PATH="$HOME/.local/bin:$PATH"
fi
command -v uv >/dev/null 2>&1 || die "uv installed but not found on PATH — check the installer output above."

safe_symlink "$(command -v uv)" "$LINK_DIR/uv"
if ! "$LINK_DIR/uv" --version >/dev/null 2>&1; then
  die "uv was symlinked to $LINK_DIR/uv but failed to execute from there \
— on Linux check for noexec: findmnt -T $LINK_DIR"
fi
log "uv: $(uv --version), symlinked to $LINK_DIR/uv"

# ---------------------------------------------------------------------------
# Python 3.12 — prefer whatever's already on the system; only fall back to
# uv's own managed download if nothing suitable is found. This matters on
# locked-down corporate networks where GitHub release-asset downloads may
# be blocked but apt/system Python is already present (e.g. Ubuntu 24.04+
# ships 3.12 out of the box).
# ---------------------------------------------------------------------------
if command -v python3.12 >/dev/null 2>&1; then
  log "Found system python3.12: $(python3.12 --version)"
elif uv python find "$PYTHON_VERSION" >/dev/null 2>&1; then
  log "uv already has a managed python $PYTHON_VERSION"
else
  log "No python3.12 found — asking uv to install one..."
  if ! uv python install "$PYTHON_VERSION"; then
    die "Could not install python $PYTHON_VERSION via uv (likely a network/firewall issue). \
On Ubuntu, try: apt-get install -y python${PYTHON_VERSION} (add the deadsnakes PPA on older releases); on macOS, try: brew install python@${PYTHON_VERSION}. Then re-run this script."
  fi
fi

# ---------------------------------------------------------------------------
# Kernel source — clone once, pull on re-run
# ---------------------------------------------------------------------------
mkdir -p "$ARC_INSTALL_DIR"
KERNEL_DIR="$ARC_INSTALL_DIR/kernel"

if [ -d "$KERNEL_DIR/.git" ]; then
  log "Kernel already cloned at $KERNEL_DIR — pulling latest on $ARC_KERNEL_BRANCH..."
  git -C "$KERNEL_DIR" fetch origin "$ARC_KERNEL_BRANCH"
  git -C "$KERNEL_DIR" checkout "$ARC_KERNEL_BRANCH"
  git -C "$KERNEL_DIR" pull origin "$ARC_KERNEL_BRANCH"
else
  log "Cloning kernel into $KERNEL_DIR..."
  git clone --branch "$ARC_KERNEL_BRANCH" "$ARC_KERNEL_REPO" "$KERNEL_DIR"
fi

# ---------------------------------------------------------------------------
# arc CLI — one shared venv at a fixed path, editable install, symlinked
# into $LINK_DIR so it's reachable exactly like any other system tool.
# ---------------------------------------------------------------------------
VENV_DIR="$ARC_INSTALL_DIR/venv"
if [ ! -d "$VENV_DIR" ]; then
  log "Creating venv at $VENV_DIR..."
  uv venv "$VENV_DIR" --python "$PYTHON_VERSION"
fi

log "Installing arc (editable) into the shared venv..."
uv pip install --python "$VENV_DIR/bin/python" --editable "$KERNEL_DIR"

safe_symlink "$VENV_DIR/bin/arc" "$LINK_DIR/arc"

# For everybody: every user needs read+execute on this tree to actually run the
# venv's python and load the editable-installed source files. (For yourself: it
# is your own home folder; nothing to open up.)
if [ "$EVERYBODY" = yes ]; then
  chmod -R a+rX "$ARC_INSTALL_DIR"
fi

# ---------------------------------------------------------------------------
# Real self-test — not a cosmetic check. A previous version of this script
# logged "arc: OK" even when arc genuinely couldn't execute, because the
# failure was swallowed inside a command substitution instead of actually
# being checked. This is what should have caught the noexec/permission
# problem the FIRST time instead of falsely reporting success.
# ---------------------------------------------------------------------------
if ! "$LINK_DIR/arc" --help >/dev/null 2>&1; then
  echo >&2
  echo "--- diagnostics ---" >&2
  command -v namei >/dev/null 2>&1 && namei -l "$VENV_DIR/bin/python" >&2
  command -v findmnt >/dev/null 2>&1 && findmnt -T "$ARC_INSTALL_DIR" >&2
  command -v aa-status >/dev/null 2>&1 && { echo "AppArmor status:" >&2; aa-status >&2 2>&1; }
  echo "-------------------" >&2
  die "arc was installed but failed to execute — this is NOT a \
plain ownership/chmod issue (those were already applied above). Most likely \
causes: (1) noexec on the filesystem hosting $ARC_INSTALL_DIR — check the \
findmnt output above for 'noexec' and re-run with a different \
ARC_INSTALL_DIR if present, or (2) an AppArmor/SELinux policy blocking \
execution from this path — check the AppArmor output above, or run \
'sudo dmesg | grep -i apparmor' after attempting to run arc manually."
fi
log "arc verified working (executed successfully), symlinked to $LINK_DIR/arc"

# ---------------------------------------------------------------------------
# ARC_KERNEL_REPO and PATH — so nobody ever needs --kernel-repo by hand
# ---------------------------------------------------------------------------
if [ "$EVERYBODY" = no ]; then
  # A clearly-marked block in the user's own shell profile, once. bash reads another file for a new
  # terminal on a Mac (a login shell) than on Linux.
  if [ "$OS" = Darwin ]; then DEFAULT_SHELL=/bin/zsh BASH_PROFILE="$HOME/.bash_profile"
  else DEFAULT_SHELL=/bin/bash BASH_PROFILE="$HOME/.bashrc"; fi
  case "$(basename "${SHELL:-$DEFAULT_SHELL}")" in
    zsh) PROFILE="$HOME/.zshrc" ;;
    *)   PROFILE="$BASH_PROFILE" ;;
  esac
  BEGIN="# >>> arc setup >>>"; END="# <<< arc setup <<<"
  touch "$PROFILE"
  if grep -qF "$BEGIN" "$PROFILE"; then
    # drop our own previous block, leave everything else in the file alone
    "$VENV_DIR/bin/python" - "$PROFILE" "$BEGIN" "$END" <<'PYBLOCK'
import pathlib
import sys

path, begin, end = sys.argv[1:4]
text = pathlib.Path(path).read_text()
head, _, rest = text.partition(begin)
_, _, tail = rest.partition(end)
pathlib.Path(path).write_text(head + tail.lstrip("\n"))
PYBLOCK
  fi
  {
    echo "$BEGIN"
    echo "export ARC_KERNEL_REPO=\"$ARC_KERNEL_REPO\""
    echo "case \":\$PATH:\" in *\":$LINK_DIR:\"*) ;; *) export PATH=\"$LINK_DIR:\$PATH\" ;; esac"
    echo "$END"
  } >> "$PROFILE"
  ENV_WHERE="$PROFILE"
else
  cat > /etc/profile.d/arc.sh << EOF
export ARC_KERNEL_REPO="$ARC_KERNEL_REPO"
EOF
  chmod 644 /etc/profile.d/arc.sh
  ENV_WHERE="/etc/profile.d/arc.sh"
fi

# ---------------------------------------------------------------------------
# Done
# ---------------------------------------------------------------------------
echo
log "Setup complete."
echo
echo "  Kernel source : $KERNEL_DIR"
echo "  Shared venv   : $VENV_DIR"
echo "  arc binary    : $LINK_DIR/arc -> $VENV_DIR/bin/arc"
echo "  uv binary     : $LINK_DIR/uv"
if [ -d "$UV_PYTHON_INSTALL_DIR" ] && [ -n "$(ls -A "$UV_PYTHON_INSTALL_DIR" 2>/dev/null)" ]; then
  if [ "$EVERYBODY" = yes ]; then
    echo "  Managed Python: $UV_PYTHON_INSTALL_DIR (world-readable, not under /root)"
  else
    echo "  Managed Python: $UV_PYTHON_INSTALL_DIR"
  fi
fi
if [ "$EVERYBODY" = no ]; then
  echo "  ARC_KERNEL_REPO and PATH set for your user in $ENV_WHERE"
  echo
  warn "Open a NEW terminal (or 'source $ENV_WHERE') for ARC_KERNEL_REPO and PATH to take effect."
else
  echo "  ARC_KERNEL_REPO set system-wide via $ENV_WHERE"
  echo
  warn "Open a NEW shell (or 'source $ENV_WHERE') for ARC_KERNEL_REPO to take effect."
  warn "Run 'arc init' as your NORMAL user — do not use sudo. sudo resets the environment by"
  warn "default, so ARC_KERNEL_REPO won't carry through anyway, and root-owned project files"
  warn "will just cause permission headaches for your own later work."
fi
echo
echo "Then, from any directory, as a normal user, run:"
echo "  arc init myproject"
