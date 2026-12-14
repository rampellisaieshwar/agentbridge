"use strict";
// npm front door for AgentBridge. The real program is the Python package agentbridge-tg.
// On first run (and after an npm upgrade) it is installed into a private virtual environment
// at a FIXED path, so hooks, shell aliases and the background service, which all point into
// that environment, keep working across npm upgrades. Nothing runs at `npm install` time.
//
// Settings (environment variables):
//   AGENTBRIDGE_PYTHON    Python 3.10+ to build the environment with (default: found on PATH;
//                         none on macOS/Linux -> uv downloads Python 3.12 into <home>/python)
//   AGENTBRIDGE_NPM_HOME  where the environment lives
//   AGENTBRIDGE_PIP_SPEC  what pip installs (default agentbridge-tg==<this npm version>)

const fs = require("fs");
const os = require("os");
const path = require("path");
const { spawnSync } = require("child_process");

const VERSION = require("../package.json").version;
const WIN = process.platform === "win32";

function home() {
  if (process.env.AGENTBRIDGE_NPM_HOME) return process.env.AGENTBRIDGE_NPM_HOME;
  if (WIN) return path.join(process.env.LOCALAPPDATA || path.join(os.homedir(), "AppData", "Local"), "agentbridge-npm");
  const data = process.env.XDG_DATA_HOME || path.join(os.homedir(), ".local", "share");
  return path.join(data, "agentbridge-npm");
}

const HOME = home();
const VENV = path.join(HOME, "venv");
const BIN = path.join(VENV, WIN ? "Scripts" : "bin");
const MARKER = path.join(HOME, "installed.txt");

function say(msg) {
  process.stderr.write(msg + "\n");
}

function okPython(cmd) {
  const r = spawnSync(cmd[0], [...cmd.slice(1), "-c", "import sys, venv; print(sys.version_info >= (3, 10))"],
    { encoding: "utf8", windowsHide: true });
  return !r.error && r.status === 0 && r.stdout.trim() === "True";
}

function findPython() {
  if (process.env.AGENTBRIDGE_PYTHON) return [process.env.AGENTBRIDGE_PYTHON];
  const tries = WIN
    ? [["py", "-3"], ["python"], ["python3"]]
    : ["python3.14", "python3.13", "python3.12", "python3.11", "python3.10", "python3"].map((p) => [p]);
  for (const cmd of tries) if (okPython(cmd)) return cmd;
  return null;
}

function run(cmd, args, env) {
  const r = spawnSync(cmd, args, { stdio: ["ignore", "inherit", "inherit"], windowsHide: true, env: env || process.env });
  return !r.error && r.status === 0;
}

// No Python 3.10+ (e.g. Ubuntu 20.04 ships 3.8): let uv fetch one. uv and its Python live next
// to the environment (fixed paths), so npm upgrades and system Python changes do not touch them.
function uvPython() {
  const uvDir = path.join(HOME, "uv");
  const env = { ...process.env, UV_PYTHON_INSTALL_DIR: path.join(HOME, "python"), UV_PYTHON_PREFERENCE: "only-managed" };
  const which = (cmd) => { const r = spawnSync("sh", ["-c", `command -v ${cmd}`], { encoding: "utf8" }); return r.status === 0 ? r.stdout.trim() : ""; };
  let uv = [path.join(uvDir, "uv"), which("uv"), path.join(os.homedir(), ".local", "bin", "uv")].find((p) => p && fs.existsSync(p));
  if (!uv) {
    const get = which("curl") ? "curl -LsSf" : which("wget") ? "wget -qO-" : "";
    if (!get) return null;
    say(`AgentBridge: no Python 3.10+ found; installing uv into ${uvDir} to fetch one ...`);
    fs.mkdirSync(uvDir, { recursive: true });
    if (!run("sh", ["-c", `${get} https://astral.sh/uv/install.sh | sh`],
      { ...process.env, UV_INSTALL_DIR: uvDir, UV_NO_MODIFY_PATH: "1" })) return null;
    uv = path.join(uvDir, "uv");
    if (!fs.existsSync(uv)) return null;
  }
  say("AgentBridge: downloading Python 3.12 with uv ...");
  if (!run(uv, ["python", "install", "3.12"], env)) return null;
  const r = spawnSync(uv, ["python", "find", "3.12"], { encoding: "utf8", env });
  const py = r.status === 0 ? r.stdout.trim() : "";
  return py && okPython([py]) ? [py] : null;
}

function spec() {
  return process.env.AGENTBRIDGE_PIP_SPEC || `agentbridge-tg==${VERSION}`;
}

function ensureInstalled() {
  let have = "";
  try { have = fs.readFileSync(MARKER, "utf8").trim(); } catch (_) { /* first run */ }
  const exe = path.join(BIN, "agentbridge" + (WIN ? ".exe" : ""));
  if (have === spec() && fs.existsSync(exe)) return;

  const venvPython = path.join(BIN, WIN ? "python.exe" : "python");
  if (!fs.existsSync(venvPython)) {
    const py = findPython() || (WIN ? null : uvPython());
    if (!py) {
      say("AgentBridge needs Python 3.10 or newer, and none was found.\n" +
        (WIN ? "  Install it from https://www.python.org/downloads/ (or: winget install Python.Python.3.12)\n"
          : process.platform === "darwin" ? "  Install it with: brew install python\n"
            : "  Install it with your package manager, e.g. sudo apt install python3 python3-venv\n") +
        "  Or point to one: AGENTBRIDGE_PYTHON=/path/to/python3 agentbridge ...");
      process.exit(1);
    }
    say(`AgentBridge: one-time setup of its Python environment in ${VENV}`);
    fs.mkdirSync(HOME, { recursive: true });
    if (!run(py[0], [...py.slice(1), "-m", "venv", VENV])) {
      say("Could not create the Python environment." +
        (process.platform === "linux" ? " On Debian/Ubuntu: sudo apt install python3-venv" : ""));
      process.exit(1);
    }
  }
  say(`AgentBridge: installing ${spec()} ...`);
  if (!run(venvPython, ["-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--upgrade", spec()])) {
    say(`Installing ${spec()} failed (see above). Nothing else was changed; run the command again to retry.`);
    process.exit(1);
  }
  fs.writeFileSync(MARKER, spec() + "\n");
}

module.exports = function main(name) {
  ensureInstalled();
  const exe = path.join(BIN, name + (WIN ? ".exe" : ""));
  const r = spawnSync(exe, process.argv.slice(2), { stdio: "inherit" });
  if (r.error) {
    say(`Could not start ${exe}: ${r.error.message}`);
    process.exit(1);
  }
  process.exit(r.status === null ? 1 : r.status);
};
