"""/mac: work for Vanilla, the assistant app that sees and uses this Mac's screen (macOS only, beta).
https://github.com/rampellisaieshwar/vanilla

Only a message that starts with /mac, or a reply to one of its [mac] messages, ever goes there;
everything else goes to the sessions in the terminal, as before. It needs the PIN, for 15 minutes
at a time, kept in memory only. The app opens no port: it asks here for work (/mac/next, on the
hook port, with the hook token) while its own switch is on, and brings the answer (/mac/done).
One task at a time. The app asks before anything that matters, as an approval on the phone."""
import asyncio, base64, os, secrets, sys, time

NAME = "mac"
TOOL = "MacApp"
UNLOCK = 15 * 60
POLL = 20           # seconds one question for work stays open
SILENT = 45         # no question for this long: the app is gone
LONGEST = 20 * 60
SHOT_BYTES = 8 * 1024 * 1024
TEXT_MAX = 2000
OFF = ("Vanilla isn't connected. Open it on the Mac and turn on “Take work from my phone (/mac)” in its menu.\n"
       "Don't have it? https://rampellisaieshwar.github.io/vanilla/")
HELP = ("/mac <what to do>  works on the Mac's screen, e.g. /mac open Brave and check my Telegram\n"
        "/mac stop  stop it now\n/mac lock  ask for the PIN again next time\n"
        "Replying to a [mac] message works too. Everything else you type goes to your terminal session.")
STOP = [[{"text": "⏹ Stop", "callback_data": "mac:stop"}]]


def here():
    return sys.platform == "darwin"


class MacApp:
    def __init__(self, say, note, photo, folder):
        self.say, self.note, self.photo, self.folder = say, note, photo, folder
        self.seen = self.until = 0.0
        self.job = None     # {"id", "text", "t", "given", "stop"}
        self.wake = asyncio.Event()

    def connected(self):
        return time.time() - self.seen < SILENT

    def unlocked(self):
        return time.time() < self.until

    def lock(self):
        was, self.until = self.unlocked(), 0.0
        return was

    def command(self, rest, pin_blocked):
        """Returns the task when it has to wait for the PIN, else None."""
        word = rest.lower()
        if not here():
            self.say("/mac works on a Mac only.")
        elif word in ("", "help"):
            state = "connected" if self.connected() else "not connected"
            self.say(f"[{NAME}] Vanilla is {state}.\n{HELP}")
        elif word == "stop":
            self.say(f"[{NAME}] {self.stop()}")
        elif word == "lock":
            self.say(f"[{NAME}] " + ("🔒 Locked." if self.lock() else "It was locked already."))
        elif len(rest) > TEXT_MAX:
            self.say(f"[{NAME}] That is too long (over {TEXT_MAX} characters). Nothing was done.")
        elif not self.connected():
            self.say(f"[{NAME}] {OFF}")
        elif self.job:
            self.say(f"[{NAME}] Still busy with: {self.job['text'][:120]}\nNothing new was started.", buttons=STOP)
        elif self.unlocked():
            self.start(rest)
        elif (blocked := pin_blocked()):
            self.say(f"[{NAME}] {blocked}")
        else:
            self.say(f"[{NAME}] 🔑 Send your PIN to use the Mac from here for {UNLOCK // 60} min. "
                     "The message is deleted right away. (Waiting 2 min.)")
            return rest
        return None

    def unlock(self, text):
        self.until = time.time() + UNLOCK
        self.start(text)

    def start(self, text):
        if self.job:
            return self.say(f"[{NAME}] Still busy. Nothing new was started.", buttons=STOP)
        if not self.connected():
            return self.say(f"[{NAME}] {OFF}")
        self.job = {"id": secrets.token_hex(8), "text": text, "t": time.time(), "given": 0.0, "stop": False}
        self.say(f"[{NAME}] 🖥 On it: {text[:200]}", buttons=STOP)
        self.wake.set()
        asyncio.create_task(self.watch(self.job))

    def stop(self):
        if not self.job:
            return "It isn't doing anything."
        if not self.job["given"]:
            self.job = None
            return "Stopped before it began."
        self.job["stop"] = True
        self.wake.set()
        return "Stopping…"

    async def watch(self, job):
        """A task never hangs without a word."""
        while self.job is job:
            await asyncio.sleep(1)
            if self.job is not job:
                return
            why = None
            if not job["given"] and time.time() - job["t"] > 15:
                why = "The assistant did not take it. Nothing was done."
            elif not self.connected():
                why = "I lost the assistant on the Mac. It may have done part of it; look before you ask again."
            elif time.time() - job["t"] > LONGEST:
                why = "That took too long. It may have done part of it."
                job["stop"] = True
            if why:
                self.job = None
                self.say(f"[{NAME}] ⚠️ {why}")

    async def next(self, request, running):
        """The app's question for work. running: the id of the task it is on."""
        self.seen = time.time()
        job = self.job
        if job and job["given"] and running != job["id"] and time.time() - job["given"] > 10:
            self.job = None  # it was started again and knows nothing of it
            self.say(f"[{NAME}] ⚠️ The assistant was restarted in the middle. It may have done part of it.")
        end = time.time() + POLL
        while time.time() < end:
            self.seen = time.time()
            self.wake.clear()
            job = self.job
            if running and (not job or job["id"] != running or job["stop"]):
                return {"stop": running}
            if job and not job["given"] and not running:
                job["given"] = time.time()
                return {"job": {"id": job["id"], "text": job["text"]}}
            try:
                await asyncio.wait_for(self.wake.wait(), 0.5)
            except asyncio.TimeoutError:
                pass
            if await request.is_disconnected():
                self.seen = 0.0
                return {}
        return {}

    def done(self, data):
        job = self.job
        if not job or data.get("id") != job["id"] or not job["given"]:
            return {"ok": False}
        self.job = None
        self.say(f"[{NAME}] {str(data.get('text') or 'Done, but it gave no answer.')[:3000]}")
        try:
            shot = base64.b64decode(data.get("picture") or "", validate=True)
        except ValueError:
            shot = b""
        if shot.startswith(b"\xff\xd8\xff") and len(shot) <= SHOT_BYTES:
            os.makedirs(self.folder, mode=0o700, exist_ok=True)
            path = os.path.join(self.folder, job["id"] + ".jpg")
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
                f.write(shot)
            self.photo(path, f"[{NAME}] The screen when it finished")
        return {"ok": True}

    def tidy(self):
        """Pictures that were never sent."""
        try:
            for name in os.listdir(self.folder):
                path = os.path.join(self.folder, name)
                if os.path.getmtime(path) < time.time() - 86400:
                    os.remove(path)
        except OSError:
            pass
