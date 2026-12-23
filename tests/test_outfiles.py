#!/usr/bin/env python3
"""Which of an agent's files go to the phone (agentbridge/outfiles.py). No bridge, no network,
no tmux: runs the same on macOS, Linux and Windows.
Run: .venv/bin/python tests/test_outfiles.py"""
import os, sys, tempfile, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = tempfile.mkdtemp(prefix="ab-home-")  # never the real ~/.agentbridge
os.environ.update(AGENTBRIDGE_HOME=HOME)
for name in ("AB_RUN_DIR", "AB_DB"):
    os.environ.pop(name, None)
sys.path.insert(0, ROOT)
from agentbridge import outfiles
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {str(detail)[:400]}"), flush=True)


def make(path, data=b"data", age=0):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    if age:
        os.utime(path, (time.time() - age, time.time() - age))
    return os.path.realpath(path)


def names(files):
    return sorted(f["name"] for f in files)


P = os.path.realpath(tempfile.mkdtemp(prefix="ab-proj-"))  # a project, outside the repo
NOW = time.time()
SINCE = NOW - 30

print("--- what a tool call wrote")
check("Write names its file", outfiles.paths_in_tool("Write", {"file_path": "/p/a.py", "content": "x"}) == ["/p/a.py"])
check("NotebookEdit names its notebook", outfiles.paths_in_tool("NotebookEdit", {"notebook_path": "n.ipynb"}) == ["n.ipynb"])
check("Read names nothing", outfiles.paths_in_tool("Read", {"file_path": "/p/a.py"}) == [])
patch = "*** Begin Patch\n*** Add File: out/new.md\n+hi\n*** Update File: src/app.py\n@@\n*** Delete File: old.txt\n*** End Patch"
got = outfiles.paths_in_tool("apply_patch", {"input": patch})
check("a Codex patch: added and updated files, not deleted ones", got == ["out/new.md", "src/app.py"], got)
got = outfiles.paths_in_tool("Bash", {"command": ["bash", "-lc", "python plot.py --out 'my charts/sales q1.png' && ls"]})
check("a command: the quoted path with spaces is found", "my charts/sales q1.png" in got and "plot.py" in got, got)
check("a tool input that is not an object is ignored", outfiles.paths_in_tool("Bash", "ls") == [])

print("--- file names in a reply")
reply = ("Saved the chart to `out/chart.png` and the report to /tmp/x/report.pdf. Also see "
         "[the sheet](data/final.xlsx), \"notes final.docx\", C:\\Users\\me\\out.zip and "
         "https://example.com/a.png (see version 2.0). file:///tmp/x/pic.jpg")
got = outfiles.paths_in_text(reply)
for want in ("out/chart.png", "/tmp/x/report.pdf", "data/final.xlsx", "notes final.docx", "C:\\Users\\me\\out.zip",
             "/tmp/x/pic.jpg"):
    check(f"found {want}", want in got, got)
check("a web address is not a file", not any("example.com" in g for g in got), got)
check("empty and missing text give nothing", outfiles.paths_in_text("") == [] and outfiles.paths_in_text(None) == [])

print("--- what is never sent")
ok = make(P + "/out/chart.png")
check("an ordinary picture may go", outfiles.refused(ok) is None, outfiles.refused(ok))
for rel, why in ((".env", "hidden file"), ("conf/.secret.png", "hidden file"), ("keys/server.pem", "credential file"),
                 ("id_rsa", "credential file"), ("aws/credentials.json", "credential file"),
                 ("deploy.key", "credential file"), (".ssh/known.png", "credential file"),
                 (".claude/settings.json", "settings file")):
    check(f"{rel}: {why}", outfiles.refused(make(P + "/" + rel)) == why, outfiles.refused(P + "/" + rel))
check("a folder is not a file", outfiles.refused(P + "/out") == "not a file")
check("a missing file is gone", outfiles.refused(P + "/nope.png") == "it is gone")
own = make(HOME + "/run/inbox/s/photo.jpg")
check("AgentBridge's own data folder is off limits", outfiles.refused(own) == "AgentBridge's own file", outfiles.refused(own))
if hasattr(os, "symlink") and sys.platform != "win32":
    os.symlink(P + "/id_rsa", P + "/out/innocent.png")
    check("a link to a secret is judged as the secret", outfiles.refused(P + "/out/innocent.png") == "credential file")
    os.remove(P + "/out/innocent.png")

print("--- one turn's files")
make(P + "/old.png", age=600)                 # there before the turn
make(P + "/src/app.py")                       # edited with a tool
make(P + "/README.md", age=600)               # named, but not touched in this turn
make(P + "/report.pdf")                       # made by a command, named in the reply
make(P + "/plots/a.png"); make(P + "/plots/b.jpg")   # made by a script, named nowhere
make(P + "/node_modules/pkg/logo.png")        # a dependency's file
make(P + "/.cache/thumb.png")                 # in a hidden folder
make(P + "/empty.pdf", b"")
OUTSIDE = os.path.realpath(tempfile.mkdtemp(prefix="ab-tmp-"))
make(OUTSIDE + "/temp-image.webp")            # a temporary file outside the project, named in the reply
named = [P + "/src/app.py", "README.md", "report.pdf", OUTSIDE + "/temp-image.webp", "keys/server.pem", "missing.png"]
send, offer, big, left = outfiles.collect(named, [P], P, SINCE)
check("sent: this turn's output files, named or not, in or outside the project",
      names(send) == ["a.png", "b.jpg", "chart.png", "report.pdf", "temp-image.webp"], names(send))
check("offered: the code file a tool wrote", names(offer) == ["app.py"], names(offer))
check("not sent: older files, dependencies, hidden folders, empty files, credentials",
      not {"old.png", "README.md", "logo.png", "thumb.png", "empty.pdf", "server.pem"} & set(names(send + offer)))
check("nothing too big, nothing left out", big == [] and left == 0, (big, left))
check("a file is listed once however it was named",
      names(outfiles.collect([P + "/report.pdf", "report.pdf", "./report.pdf"], [P], P, SINCE)[0]).count("report.pdf") == 1)
send2, offer2, _, _ = outfiles.collect([], [P], P, time.time() + 60)
check("a turn that made nothing sends nothing", send2 == [] and offer2 == [], (send2, offer2))
send3, _, _, _ = outfiles.collect(["report.pdf"], [None, ""], P, SINCE)
check("no folder to search: named files still go", names(send3) == ["report.pdf"], names(send3))

print("--- the same file in two places")
C = os.path.realpath(tempfile.mkdtemp(prefix="ab-copy-"))
make(C + "/scratch/bar_chart.png", b"PNG-SAME"); make(C + "/bar_chart.png", b"PNG-SAME")   # made, then copied
make(C + "/other/bar_chart.png", b"PNG-DIFF")                                               # same name and size, other content
make(C + "/scratch/a.py", b"x = 1\n"); make(C + "/a.py", b"x = 1\n")
send, offer, big, left = outfiles.collect([C + "/scratch/bar_chart.png", "bar_chart.png", "scratch/a.py", "a.py"], [C], C, SINCE)
check("a file and its copy are sent once; a different file with the same name still goes",
      sorted(f["path"] for f in send) == sorted(map(os.path.normpath, [C + "/scratch/bar_chart.png", C + "/other/bar_chart.png"])), send)
check("... the same for offered files", [f["path"] for f in offer] == [os.path.normpath(C + "/scratch/a.py")], offer)

print("--- a preview made outside the project")
O = os.path.realpath(tempfile.mkdtemp(prefix="ab-out-")); W = os.path.realpath(tempfile.mkdtemp(prefix="ab-proj-"))
make(O + "/check.png", b"PNG-CHECK"); make(O + "/asked.pdf", b"%PDF-ASKED"); make(W + "/chart.png", b"PNG-CHART")
make(O + "/chart.png", b"PNG-CHART")                                                        # the scratch copy of chart.png
named = [O + "/check.png", O + "/asked.pdf", O + "/chart.png", "chart.png"]
send, offer, big, left = outfiles.collect(named, [W], W, SINCE, "Saved chart.png here and the report at " + O + "/asked.pdf")
check("outside the project, only what the reply names goes by itself",
      sorted(f["path"] for f in send) == sorted(map(os.path.normpath, [O + "/asked.pdf", W + "/chart.png"])), send)
check("... a preview nobody mentioned waits behind the button, a copy of a sent file does not",
      [f["path"] for f in offer] == [os.path.normpath(O + "/check.png")], offer)
check("with no reply given, every named output file goes as before",
      len(outfiles.collect([O + "/check.png"], [W], W, SINCE)[0]) == 2)

print("--- many files at once")
B = os.path.realpath(tempfile.mkdtemp(prefix="ab-bulk-"))
for i in range(outfiles.BULK + 5):
    make(B + f"/build/img{i:02d}.png")
make(B + "/wanted.pdf")
send, offer, big, left = outfiles.collect(["wanted.pdf"], [B], B, SINCE)
check("a flood of un-named files is offered, not sent; the named one is sent",
      names(send) == ["wanted.pdf"] and len(offer) == outfiles.BULK + 5, (names(send), len(offer)))
many = [make(B + f"/named/n{i:02d}.png") for i in range(outfiles.MAX_SEND + outfiles.MAX_OFFER + 4)]
send, offer, big, left = outfiles.collect(many, [], B, SINCE)
check("at most MAX_SEND sent, MAX_OFFER offered, the rest counted",
      len(send) == outfiles.MAX_SEND and len(offer) == outfiles.MAX_OFFER and left == 4, (len(send), len(offer), left))
old_max = outfiles.MAX_BYTES
outfiles.MAX_BYTES = 10
make(B + "/huge.zip", b"x" * 11); make(B + "/small.zip", b"x" * 9)
send, offer, big, left = outfiles.collect(["huge.zip", "small.zip"], [], B, SINCE)
check("over the limit: listed as too big, not sent", names(big) == ["huge.zip"] and names(send) == ["small.zip"], (big, send))
check("... and refused again when it is read", outfiles.read_for_phone(B + "/huge.zip", str)[0] is None)
outfiles.MAX_BYTES = old_max

print("--- the search has limits")
home = os.path.realpath(os.path.expanduser("~"))
check("the home folder itself is never searched", outfiles.scan(home, 0) == [])
check("a drive / the root is never searched", outfiles.scan(os.path.abspath(os.sep), 0) == [])
check("a missing folder gives nothing", outfiles.scan(P + "/no-such-folder", 0) == [])
late = outfiles.scan(B, 0, deadline=1)
check("out of time: the search stops after the folder it is in", late and all(os.path.dirname(f) == B for f in late), late)

print("--- what is read")
redact = lambda text: text.replace("hunter2", "[redacted]")
data, hidden, why = outfiles.read_for_phone(make(P + "/conf.txt", b"password is hunter2\n"), redact)
check("a text file is redacted like a message", data == b"password is [redacted]\n" and hidden and why is None, (data, hidden, why))
data, hidden, why = outfiles.read_for_phone(make(P + "/plain.txt", b"nothing secret\n"), redact)
check("a text file with no secret goes unchanged", data == b"nothing secret\n" and not hidden)
data, hidden, why = outfiles.read_for_phone(make(P + "/pic.png", b"\x89PNG hunter2 \x00\xff"), redact)
check("a picture goes exactly as it is", data == b"\x89PNG hunter2 \x00\xff" and not hidden)
data, hidden, why = outfiles.read_for_phone(make(P + "/blob.bin", b"\xff\xfe\x00hunter2"), redact)
check("other binary files go as they are", data == b"\xff\xfe\x00hunter2" and not hidden)
check("a credential file is refused when read too", outfiles.read_for_phone(P + "/keys/server.pem", redact) == (None, False, "credential file"))
check("a file that is gone says so", outfiles.read_for_phone(P + "/gone.png", redact)[0] is None)
check("photos: png under 10 MB yes, gif and big ones no",
      outfiles.is_photo("a.PNG", 1000) and not outfiles.is_photo("a.gif", 1000) and not outfiles.is_photo("a.png", 11 * 1024 * 1024))
check("sizes read well", (outfiles.size_text(512), outfiles.size_text(2048), outfiles.size_text(3 * 1024 * 1024)) == ("512 B", "2 KB", "3.0 MB"))

bad = [n for n, ok in RESULTS if not ok]
print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed"); print("failed:", bad)
sys.exit(1 if bad else 0)
