use crate::registry::{self, Entry};
use anyhow::{Context, Result};
use interprocess::local_socket::{prelude::*, ListenerNonblockingMode, ListenerOptions, Stream};
use portable_pty::{native_pty_system, CommandBuilder, MasterPty, PtySize};
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    fs::{self, OpenOptions},
    io::{BufRead, BufReader, Read, Write},
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc, Arc, Mutex,
    },
    thread,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

pub fn debug(message: &str) {
    if let Some(path) = std::env::var_os("ABHOST_DEBUG") {
        if let Ok(mut file) = OpenOptions::new().create(true).append(true).open(path) {
            let timestamp = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap_or_default();
            let _ = writeln!(
                file,
                "{}.{:03} pid={} {}",
                timestamp.as_secs(),
                timestamp.subsec_millis(),
                std::process::id(),
                message
            );
        }
    }
}

fn escaped(bytes: &[u8]) -> String {
    bytes
        .iter()
        .flat_map(|b| std::ascii::escape_default(*b))
        .map(char::from)
        .collect()
}

struct State {
    parser: vt100::Parser,
    writer: mpsc::Sender<Vec<u8>>,
    master: Box<dyn MasterPty + Send>,
    options: HashMap<String, String>,
    name: String,
    pid: u32,
    cols: u16,
    rows: u16,
    subscribers: Vec<(u64, mpsc::Sender<Vec<u8>>)>,
    next_subscriber: u64,
}
fn reply(state: &mut State, req: Value, alive: &AtomicBool) -> Result<Value> {
    let string = |key| {
        req.get(key)
            .and_then(Value::as_str)
            .with_context(|| format!("missing or invalid {key}"))
    };
    Ok(match string("cmd")? {
        "send_keys" => {
            state.writer.send(string("keys")?.as_bytes().to_vec())?;
            json!({"ok":true})
        }
        // contents() joins soft-wrapped rows, including a full-width border
        // and the prompt beneath it. Screen consumers need physical rows.
        "capture" => json!({"lines":state.parser.screen().rows(0, state.cols).collect::<Vec<_>>()}),
        "info" => {
            json!({"name":state.name,"pid":state.pid,"cols":state.cols,"rows":state.rows,"alive":alive.load(Ordering::SeqCst),"terminals":state.subscribers.len()})
        }
        "set_option" => {
            state
                .options
                .insert(string("key")?.to_owned(), string("value")?.to_owned());
            json!({"ok":true})
        }
        "set_title" => {
            let title = string("title")?.replace(['\x1b', '\x07'], "");
            let data = format!("\x1b]0;{title}\x07").into_bytes();
            state
                .subscribers
                .retain(|(_, tx)| tx.send(data.clone()).is_ok());
            state.options.insert("@ab_title".into(), title);
            json!({"ok":true})
        }
        // what the bottom bar of `attach` shows
        "status" => {
            json!({"agent":state.options.get("@ab_agent"),"folder":state.options.get("@ab_folder"),"title":state.options.get("@ab_conv"),"limit":state.options.get("@ab_limit"),"limit_level":state.options.get("@ab_limit_level"),"update":state.options.get("@ab_update"),"on":state.options.get("@ab_on"),"private":state.options.get("@ab_private")})
        }
        "get_option" => json!({"value":state.options.get(string("key")?)}),
        "resize" => {
            let cols = req
                .get("cols")
                .and_then(Value::as_u64)
                .and_then(|x| u16::try_from(x).ok())
                .filter(|x| *x > 0)
                .context("invalid cols")?;
            let rows = req
                .get("rows")
                .and_then(Value::as_u64)
                .and_then(|x| u16::try_from(x).ok())
                .filter(|x| *x > 0)
                .context("invalid rows")?;
            state.master.resize(PtySize {
                cols,
                rows,
                pixel_width: 0,
                pixel_height: 0,
            })?;
            state.parser.screen_mut().set_size(rows, cols);
            state.cols = cols;
            state.rows = rows;
            json!({"ok":true})
        }
        "kill" => {
            alive.store(false, Ordering::SeqCst);
            json!({"ok":true})
        }
        _ => json!({"error":"unknown command"}),
    })
}
/// Does a terminal leaving end the session? Only when it closed (no detach) and was the last one.
fn ends_session(detached: bool, terminals_left: usize) -> bool {
    !detached && terminals_left == 0
}

fn serve(stream: Stream, state: Arc<Mutex<State>>, alive: Arc<AtomicBool>) {
    if stream.set_nonblocking(false).is_err() {
        return;
    }
    let mut stream = BufReader::new(stream);
    let mut line = String::new();
    loop {
        line.clear();
        if !matches!(stream.read_line(&mut line), Ok(n) if n > 0) {
            break;
        }
        if serde_json::from_str::<Value>(&line)
            .ok()
            .and_then(|v| v.get("cmd").and_then(Value::as_str).map(str::to_owned))
            .as_deref()
            == Some("attach")
        {
            use interprocess::TryClone;
            let Ok(mut output) = stream.get_ref().try_clone() else {
                break;
            };
            let (tx, rx) = mpsc::channel();
            let id = {
                let mut state = state.lock().unwrap();
                let _ = tx.send(state.parser.screen().contents_formatted());
                // modes the agent turned on (bracketed paste etc.), so the client knows them
                let _ = tx.send(state.parser.screen().input_mode_formatted());
                if let Some(title) = state.options.get("@ab_title") {
                    let _ = tx.send(format!("\x1b]0;{title}\x07").into_bytes());
                }
                let id = state.next_subscriber;
                state.next_subscriber += 1;
                state.subscribers.push((id, tx));
                id
            };
            thread::spawn(move || {
                for data in rx {
                    if output.write_all(&data).is_err() {
                        break;
                    }
                }
            });
            let mut detached = false;
            loop {
                line.clear();
                if !matches!(stream.read_line(&mut line), Ok(n) if n > 0) {
                    break;
                }
                if let Ok(req) = serde_json::from_str::<Value>(&line) {
                    if req.get("cmd").and_then(Value::as_str) == Some("detach") {
                        detached = true;
                        break;
                    }
                    let _ = reply(&mut state.lock().unwrap(), req, &alive);
                }
            }
            let mut state = state.lock().unwrap();
            state.subscribers.retain(|(other, _)| *other != id);
            // Ctrl+] detaches on purpose: the session keeps running for the phone. A terminal
            // that just went away (window closed, VS Code quit) ends the session with it, as it
            // would end a plain agent, unless another terminal still shows it.
            if ends_session(detached, state.subscribers.len()) {
                debug("the terminal showing the session closed: ending it");
                alive.store(false, Ordering::SeqCst);
            }
            break;
        }
        let result = serde_json::from_str(&line)
            .map_err(anyhow::Error::from)
            .and_then(|req| reply(&mut state.lock().unwrap(), req, &alive));
        let response = result.unwrap_or_else(|e| {
            debug(&format!("request error: {e:#}"));
            json!({"error":format!("{e:#}")})
        });
        if writeln!(stream.get_mut(), "{response}").is_err() {
            break;
        }
        if !alive.load(Ordering::SeqCst) {
            break;
        }
    }
}
pub fn run(name: String, size: PtySize, command: CommandBuilder) -> Result<()> {
    registry::validate(&name)?;
    fs::create_dir_all(registry::dir()?)?;
    let socket = registry::socket(&name)?;
    #[cfg(unix)]
    if std::path::Path::new(&socket).exists() {
        if Stream::connect(registry::local_name(&socket)?).is_ok() {
            anyhow::bail!("session '{name}' is already running");
        }
        fs::remove_file(&socket)?;
    }
    let listener = ListenerOptions::new()
        .name(registry::local_name(&socket)?)
        .create_sync()
        .context("session is already running or socket is unavailable")?;
    listener.set_nonblocking(ListenerNonblockingMode::Accept)?;
    let pair = native_pty_system().openpty(size)?;
    let mut reader = pair.master.try_clone_reader()?;
    let mut writer = pair.master.take_writer()?;
    let (write_tx, write_rx) = mpsc::channel::<Vec<u8>>();
    thread::spawn(move || {
        for data in write_rx {
            debug(&format!(
                "pty write {} bytes: {}",
                data.len(),
                escaped(&data)
            ));
            if let Err(e) = writer.write_all(&data).and_then(|()| writer.flush()) {
                debug(&format!("pty write error: {e}"));
                break;
            }
        }
    });
    let pid = std::process::id();
    let state = Arc::new(Mutex::new(State {
        parser: vt100::Parser::new(size.rows, size.cols, 0),
        writer: write_tx,
        master: pair.master,
        options: HashMap::new(),
        name: name.clone(),
        pid,
        cols: size.cols,
        rows: size.rows,
        subscribers: Vec::new(),
        next_subscriber: 0,
    }));
    let alive = Arc::new(AtomicBool::new(true));
    let reader_state = state.clone();
    thread::spawn(move || {
        let mut buf = [0; 8192];
        #[cfg(windows)]
        let mut cursor_query = 0;
        loop {
            let n = match reader.read(&mut buf) {
                Ok(0) => {
                    debug("pty read EOF");
                    break;
                }
                Ok(n) => n,
                Err(e) => {
                    debug(&format!("pty read error: {e}"));
                    break;
                }
            };
            debug(&format!("pty read {n} bytes: {}", escaped(&buf[..n])));
            let mut state = reader_state.lock().unwrap();
            state.parser.process(&buf[..n]);
            // portable-pty creates ConPTY with cursor inheritance enabled.
            // ConPTY can wait for a DSR response before producing output.
            #[cfg(windows)]
            for &byte in &buf[..n] {
                const QUERY: &[u8] = b"\x1b[6n";
                if byte == QUERY[cursor_query] {
                    cursor_query += 1;
                    if cursor_query == QUERY.len() {
                        let (row, col) = state.parser.screen().cursor_position();
                        if let Err(e) = state
                            .writer
                            .send(format!("\x1b[{};{}R", row + 1, col + 1).into_bytes())
                        {
                            debug(&format!("cursor reply error: {e}"));
                        }
                        cursor_query = 0;
                    }
                } else {
                    cursor_query = usize::from(byte == QUERY[0]);
                }
            }
            state
                .subscribers
                .retain(|(_, tx)| tx.send(buf[..n].to_vec()).is_ok());
        }
    });
    // Drain ConPTY output while the child starts: its synchronous output pipe
    // can fill even before spawn_command returns.
    debug(&format!("spawning child: {command:?}"));
    let (mut child, tree) = match crate::process_tree::spawn(&*pair.slave, command) {
        Ok(child) => child,
        Err(e) => {
            debug(&format!("spawn error: {e:#}"));
            return Err(e);
        }
    };
    debug(&format!(
        "spawn succeeded: child pid={:?}",
        child.process_id()
    ));
    drop(pair.slave);
    let path = registry::path(&name)?;
    fs::write(&path, serde_json::to_vec(&Entry { name, pid, socket })?)?;
    while alive.load(Ordering::SeqCst) {
        if let Some(status) = child.try_wait()? {
            debug(&format!("child exited: {status:?}"));
            break;
        }
        match listener.accept() {
            Ok(stream) => {
                let state = state.clone();
                let alive = alive.clone();
                thread::spawn(move || serve(stream, state, alive));
            }
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                thread::sleep(Duration::from_millis(20))
            }
            Err(e) => {
                debug(&format!("accept error: {e}"));
                eprintln!("accept: {e}");
                break;
            }
        }
    }
    alive.store(false, Ordering::SeqCst);
    // let the last output (an error message, say) reach whoever is attached
    thread::sleep(Duration::from_millis(200));
    drop(tree);
    match child.wait() {
        Ok(status) => debug(&format!("child wait status: {status:?}")),
        Err(e) => debug(&format!("child wait error: {e}")),
    }
    let _ = fs::remove_file(path);
    Ok(())
}
