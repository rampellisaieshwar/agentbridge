use serde_json::{json, Value};
use std::{
    fs,
    process::{Child, Command, Stdio},
    thread,
    time::{Duration, Instant},
};

struct HostGuard(Child, std::path::PathBuf);
impl Drop for HostGuard {
    fn drop(&mut self) {
        let _ = Command::new(env!("CARGO_BIN_EXE_abhost"))
            .env("ABHOST_DIR", &self.1)
            .args(["kill", "--name", "test"])
            .output();
        let deadline = Instant::now() + Duration::from_secs(5);
        while matches!(self.0.try_wait(), Ok(None)) && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(20));
        }
        let _ = self.0.kill();
        let _ = self.0.wait();
        if std::thread::panicking() {
            eprintln!(
                "ABHOST_DEBUG:\n{}",
                fs::read_to_string(self.1.join("debug.log"))
                    .unwrap_or_else(|e| format!("unable to read debug log: {e}"))
            );
        }
    }
}

#[test]
fn control_session() {
    let dir = std::env::temp_dir().join(format!("abhost-test-{}", std::process::id()));
    let _ = fs::remove_dir_all(&dir);
    fs::create_dir_all(&dir).unwrap();
    let exe = env!("CARGO_BIN_EXE_abhost");
    let mut start = Command::new(exe);
    start.env("ABHOST_DEBUG", dir.join("debug.log"));
    start.env("ABHOST_DIR", &dir).args([
        "start", "--name", "test", "--cols", "80", "--rows", "24", "--",
    ]);
    #[cfg(not(windows))]
    start.args(["sh", "-c", "echo ready; read x; echo got:$x; sleep 60"]);
    #[cfg(windows)]
    start.args([
        "powershell",
        "-NoProfile",
        "-Command",
        "Write-Output ready; $x = Read-Host; Write-Output \"got:$x\"; Start-Sleep 60",
    ]);
    let mut child = HostGuard(start.stdout(Stdio::null()).spawn().unwrap(), dir.clone());
    let run = |args: &[&str]| {
        Command::new(exe)
            .env("ABHOST_DIR", &dir)
            .args(args)
            .output()
            .unwrap()
    };
    let deadline = Instant::now() + Duration::from_secs(30);
    while !dir.join("test.json").exists() {
        assert!(Instant::now() < deadline);
        thread::sleep(Duration::from_millis(25));
    }
    let duplicate = run(&[
        "start",
        "--name",
        "test",
        "--cols",
        "80",
        "--rows",
        "24",
        "--",
        "missing-command",
    ]);
    assert!(!duplicate.status.success());
    use interprocess::local_socket::{prelude::*, Stream};
    use interprocess::TryClone;
    use std::io::{Read, Write};
    let entry: Value = serde_json::from_slice(&fs::read(dir.join("test.json")).unwrap()).unwrap();
    let socket = entry["socket"].as_str().unwrap();
    #[cfg(unix)]
    let local = socket
        .to_fs_name::<interprocess::local_socket::GenericFilePath>()
        .unwrap();
    #[cfg(windows)]
    let local = socket
        .strip_prefix(r"\\.\pipe\")
        .unwrap_or(socket)
        .to_ns_name::<interprocess::local_socket::GenericNamespaced>()
        .unwrap();
    let mut attached = Stream::connect(local.borrow()).unwrap();
    writeln!(attached, "{}", json!({"cmd":"attach"})).unwrap();
    let mut input = attached.try_clone().unwrap();
    let (tx, rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let mut buf = [0; 8192];
        while let Ok(n) = attached.read(&mut buf) {
            if n == 0 || tx.send(buf[..n].to_vec()).is_err() {
                break;
            }
        }
    });
    let mut screen = vt100::Parser::new(24, 80, 0);
    let deadline = Instant::now() + Duration::from_secs(30);
    while !screen.screen().contents().contains("ready") {
        screen.process(
            &rx.recv_timeout(deadline.saturating_duration_since(Instant::now()))
                .expect("timed out waiting for ready"),
        );
    }
    writeln!(input, "{}", json!({"cmd":"send_keys","keys":"hi\r"})).unwrap();
    let deadline = Instant::now() + Duration::from_secs(30);
    while !screen.screen().contents().contains("got:hi") {
        screen.process(
            &rx.recv_timeout(deadline.saturating_duration_since(Instant::now()))
                .expect("timed out waiting for response"),
        );
    }
    writeln!(input, "{}", json!({"cmd":"detach"})).unwrap();
    drop(input);
    drop(rx);
    assert!(run(&["info", "--name", "test"]).status.success());
    let deadline = Instant::now() + Duration::from_secs(30);
    loop {
        let out = run(&["capture", "--name", "test"]);
        if String::from_utf8_lossy(&out.stdout).contains("got:hi") {
            break;
        }
        assert!(Instant::now() < deadline, "capture timed out");
        thread::sleep(Duration::from_millis(50));
    }
    assert!(run(&["set-option", "--name", "test", "key", "value"])
        .status
        .success());
    let out = run(&["get-option", "--name", "test", "key"]);
    assert_eq!(
        serde_json::from_slice::<Value>(&out.stdout).unwrap(),
        json!({"value":"value"})
    );
    // Two terminals show the session; one window closes (connection gone, no detach): the
    // other still shows it, so the session keeps running.
    // (No reader thread: it would hold a second handle and keep the connection open. The
    // screen the host sends on attach fits in the socket buffer.)
    let attach = || {
        let mut stream = Stream::connect(local.borrow()).unwrap();
        writeln!(stream, "{}", json!({"cmd":"attach"})).unwrap();
        stream
    };
    let terminals = || {
        let out = run(&["info", "--name", "test"]);
        serde_json::from_slice::<Value>(&out.stdout).unwrap()["terminals"].clone()
    };
    assert_eq!(terminals(), json!(0), "after a detach no terminal shows it");
    let first = attach();
    let second = attach();
    thread::sleep(Duration::from_millis(300));
    assert_eq!(
        terminals(),
        json!(2),
        "the host counts the terminals showing it"
    );
    drop(first);
    thread::sleep(Duration::from_millis(500));
    assert!(
        matches!(child.0.try_wait(), Ok(None)),
        "closing one of two terminals ended the session"
    );
    // The last terminal closes: the session keeps running, and can be shown again.
    drop(second);
    thread::sleep(Duration::from_millis(500));
    assert!(
        matches!(child.0.try_wait(), Ok(None)),
        "closing the last terminal ended the session"
    );
    assert_eq!(terminals(), json!(0), "the closed terminal is gone");
    let again = attach();
    thread::sleep(Duration::from_millis(300));
    assert_eq!(terminals(), json!(1), "it can be shown again");
    drop(again);
    assert!(run(&["kill", "--name", "test"]).status.success());
    let deadline = Instant::now() + Duration::from_secs(15);
    while matches!(child.0.try_wait(), Ok(None)) {
        assert!(Instant::now() < deadline, "kill left the session running");
        thread::sleep(Duration::from_millis(50));
    }
    let deadline = Instant::now() + Duration::from_secs(5);
    while dir.join("test.json").exists() && Instant::now() < deadline {
        thread::sleep(Duration::from_millis(25));
    }
    assert!(!dir.join("test.json").exists());
    assert!(!run(&["info", "--name", "test"]).status.success());
    fs::remove_dir_all(dir).unwrap();
}
