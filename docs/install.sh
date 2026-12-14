#!/bin/sh
# AgentBridge installer for Linux and macOS.
#
#   curl -LsSf https://rampellisaieshwar.github.io/agentbridge/install.sh | sh
#
# Installs the agentbridge-tg package with uv (https://docs.astral.sh/uv/). uv brings its own
# Python 3.12, so the system's Python does not matter: it works on older LTS releases
# (Ubuntu 20.04 ships Python 3.8) and keeps working after a distro upgrade replaces Python.
# Nothing here uses sudo. Run it again to upgrade.
#
# Settings (environment variables):
#   AGENTBRIDGE_SPEC     what to install (default: agentbridge-tg, the latest release)
#   AGENTBRIDGE_PYTHON   Python version uv installs and uses (default: 3.12)
set -eu

SPEC="${AGENTBRIDGE_SPEC:-agentbridge-tg}"
PYVER="${AGENTBRIDGE_PYTHON:-3.12}"

say() { printf '%s\n' "$*"; }
fail() { printf 'AgentBridge install: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

case "$(uname -s)" in
  Linux|Darwin) ;;
  *) fail "this installer is for Linux and macOS. On Windows: pipx install agentbridge-tg" ;;
esac

# tmux runs the agent sessions. It needs the system package manager, so we only say how.
if ! have tmux; then
  if [ "$(uname -s)" = Darwin ]; then hint="brew install tmux"
  elif have apt-get; then hint="sudo apt install tmux"
  elif have dnf; then hint="sudo dnf install tmux"
  elif have pacman; then hint="sudo pacman -S tmux"
  elif have zypper; then hint="sudo zypper install tmux"
  elif have apk; then hint="sudo apk add tmux"
  else hint="install it with your package manager"
  fi
  fail "tmux is needed first: $hint
Then run this installer again."
fi

# tmux 3.0 is the oldest tested (Ubuntu 20.04). "tmux 3.0a" / "tmux next-3.5" -> major 3.
TMUX_MAJOR="$(tmux -V 2>/dev/null | sed -n 's/^tmux [^0-9]*\([0-9][0-9]*\)\..*/\1/p')"
if [ -n "$TMUX_MAJOR" ] && [ "$TMUX_MAJOR" -lt 3 ]; then
  fail "AgentBridge needs tmux 3.0 or newer; this system has $(tmux -V). Ubuntu 20.04 or newer has it."
fi

# One install method only: two copies would fight over the hooks and the background service.
if have pipx && pipx list --short 2>/dev/null | grep -q '^agentbridge-tg '; then
  fail "AgentBridge is already installed with pipx. Upgrade it with: pipx upgrade agentbridge-tg
(or remove it first with: pipx uninstall agentbridge-tg, then run this again)."
fi
if have brew && brew list --formula agentbridge >/dev/null 2>&1; then
  fail "AgentBridge is already installed with Homebrew. Upgrade it with: brew upgrade agentbridge"
fi

# uv: use the one on PATH, else the one a previous run installed, else install it (no sudo,
# into ~/.local/bin, shell profiles left alone).
if have uv; then
  UV="$(command -v uv)"
elif [ -x "$HOME/.local/bin/uv" ]; then
  UV="$HOME/.local/bin/uv"
else
  say "Installing uv (the Python package installer from Astral) into ~/.local/bin ..."
  if have curl; then
    curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$HOME/.local/bin" UV_NO_MODIFY_PATH=1 sh
  elif have wget; then
    wget -qO- https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$HOME/.local/bin" UV_NO_MODIFY_PATH=1 sh
  else
    fail "curl or wget is needed to download uv."
  fi
  UV="$HOME/.local/bin/uv"
  [ -x "$UV" ] || fail "uv did not install (see above)."
fi

say "Installing $SPEC with Python $PYVER (uv downloads that Python if needed) ..."
# only-managed: always uv's own Python, never the system one, so an apt upgrade cannot break it.
# --refresh-package: ask PyPI again instead of uv's cached index (up to 10 min old), or a run
# right after a release would install the previous version.
UV_PYTHON_PREFERENCE=only-managed "$UV" tool install --upgrade --refresh-package agentbridge-tg \
  --python "$PYVER" "$SPEC" \
  || fail "installing $SPEC failed (see above). Nothing else was changed; run this again to retry."

BIN="$("$UV" tool dir --bin)"
[ -x "$BIN/agentbridge" ] || fail "agentbridge was not found in $BIN after the install."

say ""
VER="$("$UV" tool list 2>/dev/null | sed -n 's/^agentbridge-tg v//p' | head -n 1)"
say "AgentBridge ${VER:-} is installed: $BIN/agentbridge"
case ":$PATH:" in
  *":$BIN:"*)
    say "Next: agentbridge setup" ;;
  *)
    if "$UV" tool update-shell >/dev/null 2>&1; then
      say "$BIN is not on your PATH yet: it was added to your shell profile."
      say "Open a new terminal (or run: export PATH=\"$BIN:\$PATH\"), then: agentbridge setup"
    else
      say "$BIN is not on your PATH. Add it to your shell profile:"
      say "  export PATH=\"$BIN:\$PATH\""
      say "Then: agentbridge setup"
    fi ;;
esac
