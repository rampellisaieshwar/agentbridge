use crate::bar::{self, Bar, Status};
use crate::registry;
use anyhow::{bail, Context, Result};
use serde_json::Value;
use std::io::{BufRead, BufReader, Write};

pub fn request(name: &str, request: Value) -> Result<Value> {
    let mut stream = BufReader::new(registry::connect(name)?);
    writeln!(stream.get_mut(), "{request}")?;
    let mut line = String::new();
    stream.read_line(&mut line)?;
    let response: Value = serde_json::from_str(&line).context("invalid response from host")?;
    if let Some(error) = response.get("error").and_then(Value::as_str) {
        bail!("{error}");
    }
    Ok(response)
}

pub fn attach(name: &str) -> Result<()> {
    use crossterm::{
        event::{
            self, DisableMouseCapture, EnableMouseCapture, Event, KeyCode, KeyEventKind,
            KeyModifiers, MouseButton, MouseEventKind,
        },
        execute, terminal,
    };
    use interprocess::TryClone;
    use std::sync::{
        atomic::{AtomicBool, AtomicU8, Ordering},
        Arc, Mutex,
    };
    use std::{
        io::{self, Read},
        thread,
        time::{Duration, Instant},
    };
    // AGENTBRIDGE_BAR=0: no bottom bar, the session's output goes to the terminal as it is.
    let bar = match terminal::size() {
        Ok((cols, rows)) if !off("AGENTBRIDGE_BAR") => {
            let mut bar = Bar::new(name, cols, rows);
            bar.status = status(name).unwrap_or_default();
            Some(Arc::new(Mutex::new(bar)))
        }
        _ => None,
    };
    // before attaching, so the first picture already has the right size
    if let Ok((cols, rows)) = terminal::size() {
        resize(name, cols, rows, bar.is_some())?;
    }
    let mut stream = registry::connect(name)?;
    writeln!(stream, "{}", serde_json::json!({"cmd":"attach"}))?;
    let mut input = stream.try_clone()?;
    let connected = Arc::new(AtomicBool::new(true));
    let reader_connected = connected.clone();
    terminal::enable_raw_mode()?;
    // Draw the session on the alternate screen, so detaching brings back the shell exactly as it was.
    let _ = io::stdout().write_all(b"\x1b[?1049h\x1b[H\x1b[2J");
    let _ = io::stdout().flush();
    struct Raw;
    impl Drop for Raw {
        fn drop(&mut self) {
            let mut out = io::stdout();
            // before leaving raw mode: on Windows this puts back the raw-mode console flags
            if MOUSE_CAPTURED.swap(false, Ordering::SeqCst) {
                let _ = execute!(out, DisableMouseCapture);
            }
            let _ = out.write_all(RESTORE);
            let _ = out.flush();
            let _ = terminal::disable_raw_mode();
        }
    }
    static MOUSE_CAPTURED: AtomicBool = AtomicBool::new(false);
    let _raw = Raw;
    let started = Instant::now();
    let paste_mode = Arc::new(AtomicBool::new(false));
    let reader_paste = paste_mode.clone();
    // Which mouse reports the agent asked for (MouseWanted bits); 0 = none.
    let mouse_mode = Arc::new(AtomicU8::new(0));
    let reader_mouse = mouse_mode.clone();
    // AGENTBRIDGE_MOUSE=0: never take the mouse (the wheel then acts as Up/Down in the agent).
    let mouse_allowed = !off("AGENTBRIDGE_MOUSE");
    let reader_bar = bar.clone();
    thread::spawn(move || {
        let mut out = io::stdout();
        let mut buf = [0; 8192];
        let mut filter = OutputFilter::default();
        while let Ok(n) = stream.read(&mut buf) {
            if n == 0 {
                break;
            }
            let data = filter.feed(&buf[..n]);
            reader_paste.store(filter.bracketed_paste, Ordering::SeqCst);
            reader_mouse.store(filter.mouse.0, Ordering::SeqCst);
            let written = match &reader_bar {
                Some(bar) => {
                    let mut bar = bar.lock().unwrap();
                    bar.process(&data);
                    bar.draw(&mut out)
                }
                None => out.write_all(&data).and_then(|()| out.flush()),
            };
            if written.is_err() {
                break;
            }
        }
        reader_connected.store(false, Ordering::SeqCst);
    });
    let mut checked = Instant::now();
    // After a click the bar shows the new state at once; `agentbridge click` can take seconds
    // on a busy PC. Until the real state matches (or 15 s pass), polls don't undo it.
    let mut clicked: Option<Instant> = None;
    let mut expected: Option<Status> = None;
    let mut detached = false;
    let mut buttons = Buttons::default();
    let mut last_mouse: Option<crossterm::event::MouseEvent> = None;
    loop {
        if !connected.load(Ordering::SeqCst) {
            break;
        }
        // Take the mouse only while the agent wants it (Claude Code scrolls its own view with
        // the wheel). Without this the terminal turns the wheel into Up/Down arrow keys.
        let mouse = MouseWanted(mouse_mode.load(Ordering::SeqCst));
        // With the bar the mouse stays ours, so that its switches can be clicked.
        let want_capture = mouse_allowed && (mouse.any() || bar.is_some());
        if want_capture != MOUSE_CAPTURED.load(Ordering::SeqCst) {
            if want_capture {
                execute!(io::stdout(), EnableMouseCapture)?;
            } else {
                execute!(io::stdout(), DisableMouseCapture)?;
            }
            MOUSE_CAPTURED.store(want_capture, Ordering::SeqCst);
        }
        if let Some(bar) = &bar {
            // ON / OFF / private can change from the phone or another window
            let fresh = clicked.is_some_and(|at| at.elapsed() < Duration::from_secs(5));
            if checked.elapsed() >= Duration::from_millis(if fresh { 100 } else { 700 }) {
                checked = Instant::now();
                if let Ok(now) = status(name) {
                    let mut bar = bar.lock().unwrap();
                    let waiting = expected.as_ref().is_some_and(|want| *want != now)
                        && clicked.is_some_and(|at| at.elapsed() < Duration::from_secs(15));
                    if !waiting {
                        expected = None;
                    }
                    if !waiting && bar.status != now {
                        bar.status = now;
                        bar.draw(&mut io::stdout())?;
                    }
                }
            }
        }
        // A button let go outside the window never reaches the console: it keeps saying "held"
        // and the selection follows the mouse until the next click. Ask Windows itself.
        let selecting = buttons.held == Some(MouseButton::Left)
            || bar
                .as_ref()
                .is_some_and(|bar| bar.lock().unwrap().selecting());
        let mut events = vec![];
        if selecting && left_button_down() == Some(false) {
            if let Some(last) = last_mouse {
                events.push(Event::Mouse(crossterm::event::MouseEvent {
                    kind: MouseEventKind::Up(MouseButton::Left),
                    ..last
                }));
            }
        }
        if events.is_empty() {
            if !event::poll(Duration::from_millis(100))? {
                continue;
            }
            events.push(event::read()?);
        }
        // Read everything already waiting: a paste arrives as a burst of key events, sometimes
        // in pieces a few ms apart, so after a key wait a little for the rest (else a piece
        // ending in Enter would submit on its own).
        loop {
            let after_key = matches!(events.last(), Some(Event::Key(_)));
            let wait = Duration::from_millis(if after_key { 25 } else { 0 });
            if events.len() >= 100_000 || !event::poll(wait)? {
                break;
            }
            events.push(event::read()?);
        }
        let mut bytes = String::new();
        let mut keys = 0;
        let mut detach = false;
        for ev in events {
            let ev = match ev {
                Event::Mouse(mut m) => {
                    // the console still says "dragging" after a release it never reported
                    if m.kind == MouseEventKind::Drag(MouseButton::Left)
                        && left_button_down() == Some(false)
                    {
                        m.kind = MouseEventKind::Up(MouseButton::Left);
                    }
                    last_mouse = Some(m);
                    Event::Mouse(m)
                }
                other => other,
            };
            match ev {
                Event::Resize(cols, rows) => {
                    if let Some(bar) = &bar {
                        let mut bar = bar.lock().unwrap();
                        bar.resize(cols, rows);
                        bar.draw(&mut io::stdout())?;
                    }
                    resize(name, cols, rows, bar.is_some())?;
                }
                Event::Paste(text) => {
                    bytes.push_str(&wrap_paste(&text, paste_mode.load(Ordering::SeqCst)));
                }
                Event::Mouse(m) if want_capture => {
                    let bar_row = bar.as_ref().and_then(|bar| bar.lock().unwrap().row());
                    let on_bar = bar.as_ref().and_then(|bar| {
                        let bar = bar.lock().unwrap();
                        (bar.row() == Some(m.row)).then(|| bar.hit(m.column))
                    });
                    // codex and agy don't select text themselves: abhost does, as a terminal would
                    if !mouse.any() {
                        if let Some(bar) = &bar {
                            if select(&mut bar.lock().unwrap(), m, on_bar.is_some())? {
                                continue;
                            }
                        }
                    }
                    if mouse.any() {
                        let last_row = bar_row.map(|row| row.saturating_sub(1));
                        for e in buttons.route(m, on_bar.is_some(), last_row) {
                            bytes.push_str(&encode_mouse(e, mouse));
                        }
                    }
                    match on_bar {
                        Some(action) => {
                            if let (Some(action), MouseEventKind::Down(MouseButton::Left)) =
                                (action, m.kind)
                            {
                                if action == "limit" {
                                    if let Some(bar) = &bar {
                                        let mut bar = bar.lock().unwrap();
                                        bar.toggle_limit();
                                        bar.draw(&mut io::stdout())?;
                                    }
                                    continue;
                                }
                                click(action, name);
                                clicked = Some(Instant::now());
                                if let Some(bar) = &bar {
                                    let mut bar = bar.lock().unwrap();
                                    if let Some(next) = bar::after_click(&bar.status, action) {
                                        bar.status = next.clone();
                                        expected = Some(next);
                                        bar.draw(&mut io::stdout())?;
                                    }
                                }
                            }
                        }
                        None if mouse.any() => {} // sent above
                        // the agent did not ask for the mouse: the wheel stays Up/Down
                        None => match m.kind {
                            MouseEventKind::ScrollUp => bytes.push_str(&"\x1b[A".repeat(3)),
                            MouseEventKind::ScrollDown => bytes.push_str(&"\x1b[B".repeat(3)),
                            _ => {}
                        },
                    }
                }
                Event::Key(key) if key.kind != KeyEventKind::Release => {
                    if key.modifiers.contains(KeyModifiers::CONTROL)
                        && key.code == KeyCode::Char(']')
                    {
                        detach = true;
                        break;
                    }
                    let encoded = encode_key(key.code, key.modifiers);
                    if !encoded.is_empty() {
                        keys += 1;
                        bytes.push_str(&encoded);
                    }
                }
                _ => {}
            }
        }
        if keys > 1 && bytes.contains('\r') && !bytes.contains("\x1b[200~") {
            // a pasted block: without the paste markers each newline would submit the prompt
            bytes = wrap_paste(
                &bytes.replace("\r", "\n"),
                paste_mode.load(Ordering::SeqCst),
            );
        }
        if !bytes.is_empty() {
            request(name, serde_json::json!({"cmd":"send_keys","keys":bytes}))?;
        }
        if detach {
            detached = true;
            writeln!(input, "{}", serde_json::json!({"cmd":"detach"}))?;
            break;
        }
    }
    // An agent that fails to start would take its error message with it: show it.
    drop(_raw);
    if let Some(bar) = &bar {
        if !detached && started.elapsed() < Duration::from_secs(10) {
            let text = bar.lock().unwrap().text();
            if !text.is_empty() {
                println!("The session ended right after starting. Its last screen:\n{text}");
            }
        }
    }
    Ok(())
}

fn off(variable: &str) -> bool {
    matches!(
        std::env::var(variable).as_deref(),
        Ok("0" | "off" | "no" | "false")
    )
}

fn resize(name: &str, cols: u16, rows: u16, with_bar: bool) -> Result<()> {
    let rows = if with_bar {
        bar::session_rows(rows)
    } else {
        rows
    };
    request(
        name,
        serde_json::json!({"cmd":"resize","cols":cols,"rows":rows}),
    )?;
    Ok(())
}

fn status(name: &str) -> Result<Status> {
    let value = request(name, serde_json::json!({"cmd":"status"}))?;
    Ok(Status {
        agent: value["agent"].as_str().unwrap_or("claude").to_owned(),
        folder: value["folder"].as_str().unwrap_or("").to_owned(),
        title: value["title"].as_str().unwrap_or("").to_owned(),
        limit: value["limit"].as_str().unwrap_or("").to_owned(),
        limit_level: value["limit_level"].as_str().unwrap_or("").to_owned(),
        update: value["update"].as_str().unwrap_or("").to_owned(),
        on: value["on"] == "1",
        private: value["private"] == "1",
    })
}

/// A click on a switch runs `agentbridge click`, as tmux does on the Mac. The Python to run
/// comes from whoever started this attach, never from the session.
fn click(action: &str, name: &str) {
    use std::process::{Command, Stdio};
    let Some(python) = std::env::var_os("AGENTBRIDGE_PYTHON") else {
        return;
    };
    let mut command = Command::new(&python);
    command
        .args(["-m", "agentbridge", "click", action, name])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    // not the project folder: `-m` would import a folder named agentbridge from there
    if let Some(folder) = std::path::Path::new(&python).parent() {
        if !folder.as_os_str().is_empty() {
            command.current_dir(folder);
        }
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    if let Ok(mut child) = command.spawn() {
        std::thread::spawn(move || child.wait());
    }
}

/// Written on detach: undo every mode the agent may have switched on in this terminal
/// (mouse tracking, bracketed paste, focus events, hidden cursor, colors), then leave the
/// alternate screen so the shell comes back as it was.
const RESTORE: &[u8] = b"\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1005l\x1b[?1006l\x1b[?1015l\x1b[?2004l\x1b[?1004l\x1b[?1l\x1b[0m\x1b[r\x1b[?25h\x1b[?1049l";

fn wrap_paste(text: &str, bracketed: bool) -> String {
    let text = text.replace("\r\n", "\n");
    if bracketed {
        format!("\x1b[200~{text}\x1b[201~")
    } else {
        text.replace('\n', "\r")
    }
}

fn encode_key(
    code: crossterm::event::KeyCode,
    modifiers: crossterm::event::KeyModifiers,
) -> String {
    use crossterm::event::{KeyCode, KeyModifiers};
    let mut bytes = String::new();
    if modifiers.contains(KeyModifiers::ALT) {
        bytes.push('\u{1b}');
    }
    match code {
        KeyCode::Char(c) if modifiers.contains(KeyModifiers::CONTROL) && c.is_ascii() => {
            let c = c.to_ascii_uppercase() as u8;
            if (b'@'..=b'_').contains(&c) {
                bytes.push((c & 0x1f) as char);
            }
        }
        KeyCode::Char(c) => bytes.push(c),
        KeyCode::Enter => bytes.push('\r'),
        KeyCode::BackTab => bytes.push_str("\x1b[Z"),
        KeyCode::Tab if modifiers.contains(KeyModifiers::SHIFT) => bytes.push_str("\x1b[Z"),
        KeyCode::Tab => bytes.push('\t'),
        KeyCode::Backspace => bytes.push('\u{7f}'),
        KeyCode::Esc => bytes.push('\u{1b}'),
        KeyCode::Up => bytes.push_str("\x1b[A"),
        KeyCode::Down => bytes.push_str("\x1b[B"),
        KeyCode::Right => bytes.push_str("\x1b[C"),
        KeyCode::Left => bytes.push_str("\x1b[D"),
        KeyCode::Home => bytes.push_str("\x1b[H"),
        KeyCode::End => bytes.push_str("\x1b[F"),
        KeyCode::Insert => bytes.push_str("\x1b[2~"),
        KeyCode::Delete => bytes.push_str("\x1b[3~"),
        KeyCode::PageUp => bytes.push_str("\x1b[5~"),
        KeyCode::PageDown => bytes.push_str("\x1b[6~"),
        KeyCode::F(n @ 1..=4) => bytes.push_str(&format!("\x1bO{}", (b'P' + n - 1) as char)),
        KeyCode::F(n @ 5..=12) => {
            let num = [15, 17, 18, 19, 20, 21, 23, 24][(n - 5) as usize];
            bytes.push_str(&format!("\x1b[{num}~"));
        }
        _ => {}
    }
    if bytes == "\u{1b}" && modifiers.contains(KeyModifiers::ALT) && code != KeyCode::Esc {
        bytes.clear();
    }
    bytes
}

/// The mouse reports the agent switched on, as bits: 1000 press/release, 1002 + drag,
/// 1003 + every move; 1005 / 1006 / 1015 choose how a report is written.
#[derive(Default, Clone, Copy, PartialEq, Debug)]
struct MouseWanted(u8);

impl MouseWanted {
    const PRESS: u8 = 1;
    const DRAG: u8 = 2;
    const MOVE: u8 = 4;
    const UTF8: u8 = 8;
    const SGR: u8 = 16;
    const URXVT: u8 = 32;

    fn bit(mode: &str) -> u8 {
        match mode {
            "1000" => Self::PRESS,
            "1002" => Self::DRAG,
            "1003" => Self::MOVE,
            "1005" => Self::UTF8,
            "1006" => Self::SGR,
            "1015" => Self::URXVT,
            _ => 0,
        }
    }
    fn has(self, bit: u8) -> bool {
        self.0 & bit != 0
    }
    fn any(self) -> bool {
        self.0 & (Self::PRESS | Self::DRAG | Self::MOVE) != 0
    }
}

/// A drag over the session, for agents that don't take the mouse (codex, agy): abhost has the mouse
/// for the bar, so the terminal can't select. Shown reversed while dragging; letting go copies it
/// to the clipboard and clears it, as tmux does on the Mac. True when the event was used for that.
fn select(bar: &mut Bar, m: crossterm::event::MouseEvent, on_bar: bool) -> Result<bool> {
    use crossterm::event::{MouseButton::Left, MouseEventKind::*};
    match m.kind {
        Down(Left) if !on_bar => bar.select_start(m.row, m.column),
        Drag(Left) if bar.selecting() => {
            bar.select_to(m.row, m.column);
            bar.draw(&mut std::io::stdout())?;
        }
        Up(Left) if bar.selecting() => {
            if let Some(text) = bar.select_end().filter(|text| !text.trim().is_empty()) {
                crate::clipboard::copy(&text);
            }
            bar.draw(&mut std::io::stdout())?;
        }
        _ => return Ok(false),
    }
    Ok(true)
}

/// Whether the left mouse button is physically down now, asked of Windows itself (the console
/// misses a release made outside the window). None: can't tell (not Windows).
#[cfg(windows)]
fn left_button_down() -> Option<bool> {
    use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
        GetAsyncKeyState, VK_LBUTTON, VK_RBUTTON,
    };
    use windows_sys::Win32::UI::WindowsAndMessaging::{GetSystemMetrics, SM_SWAPBUTTON};
    // SAFETY: plain queries without pointers. With swapped buttons (left-handed mouse) the
    // primary button is the physical right one.
    let primary = if unsafe { GetSystemMetrics(SM_SWAPBUTTON) } != 0 {
        VK_RBUTTON
    } else {
        VK_LBUTTON
    };
    Some(unsafe { GetAsyncKeyState(i32::from(primary)) } as u16 & 0x8000 != 0)
}

#[cfg(not(windows))]
fn left_button_down() -> Option<bool> {
    None
}

/// What the agent has been told about the mouse buttons. A release the agent never gets leaves
/// it thinking the button is still down, and Claude Code then grows its selection on every move
/// until the next click. That happened when a drag ended on the bar row (whose events the bar
/// keeps), and can happen when the Windows console reports a release late or not at all.
#[derive(Default)]
struct Buttons {
    held: Option<crossterm::event::MouseButton>,
}

impl Buttons {
    /// The events to send the agent for one event from the terminal. `last_row`: the session's
    /// bottom row (the bar is under it), where a drag or release over the bar is moved to.
    fn route(
        &mut self,
        mut m: crossterm::event::MouseEvent,
        on_bar: bool,
        last_row: Option<u16>,
    ) -> Vec<crossterm::event::MouseEvent> {
        use crossterm::event::MouseEventKind::{Down, Drag, Moved, Up};
        if on_bar {
            // The bar keeps its own clicks; a drag or release that ends over it still belongs
            // to the agent, which is selecting.
            match (m.kind, self.held) {
                (Up(_) | Drag(_), Some(_)) => {
                    if let Some(row) = last_row {
                        m.row = row;
                    }
                }
                _ => return vec![],
            }
        }
        let release = |b| crossterm::event::MouseEvent { kind: Up(b), ..m };
        let mut out = vec![];
        match m.kind {
            Down(b) => {
                // a new press while the agent thinks one is still down: finish that one first
                if let Some(old) = self.held.replace(b) {
                    out.push(release(old));
                }
            }
            Up(_) => {
                if self.held.take().is_none() {
                    return out; // nothing the agent knows of is down
                }
            }
            // The console still says "button down" after the release was sent: just a move.
            Drag(_) if self.held.is_none() => {
                m.kind = Moved;
            }
            // A move with no button down, but no release was seen: send the release first.
            Moved => {
                if let Some(old) = self.held.take() {
                    out.push(release(old));
                }
            }
            _ => {}
        }
        out.push(m);
        out
    }
}

/// One mouse event as the bytes a terminal would send the agent, or "" when the agent
/// didn't ask for that kind of event (or it cannot be written in the requested form).
fn encode_mouse(event: crossterm::event::MouseEvent, wanted: MouseWanted) -> String {
    use crossterm::event::{KeyModifiers, MouseButton, MouseEventKind};
    let button = |b| match b {
        MouseButton::Left => 0u32,
        MouseButton::Middle => 1,
        MouseButton::Right => 2,
    };
    let (mut code, release) = match event.kind {
        MouseEventKind::Down(b) => (button(b), false),
        MouseEventKind::Up(b) => (button(b), true),
        MouseEventKind::Drag(b) => {
            if !wanted.has(MouseWanted::DRAG | MouseWanted::MOVE) {
                return String::new();
            }
            (button(b) + 32, false)
        }
        MouseEventKind::Moved => {
            if !wanted.has(MouseWanted::MOVE) {
                return String::new();
            }
            (3 + 32, false)
        }
        MouseEventKind::ScrollUp => (64, false),
        MouseEventKind::ScrollDown => (65, false),
        MouseEventKind::ScrollLeft => (66, false),
        MouseEventKind::ScrollRight => (67, false),
    };
    if !wanted.any() {
        return String::new();
    }
    if event.modifiers.contains(KeyModifiers::SHIFT) {
        code += 4;
    }
    if event.modifiers.contains(KeyModifiers::ALT) {
        code += 8;
    }
    if event.modifiers.contains(KeyModifiers::CONTROL) {
        code += 16;
    }
    let (x, y) = (u32::from(event.column) + 1, u32::from(event.row) + 1);
    if wanted.has(MouseWanted::SGR) {
        return format!("\x1b[<{code};{x};{y}{}", if release { 'm' } else { 'M' });
    }
    // The older forms have no "which button was released": a release is button 3.
    if release {
        code = (code & !3) | 3;
    }
    if wanted.has(MouseWanted::URXVT) {
        return format!("\x1b[{};{x};{y}M", code + 32);
    }
    // X10 form: one byte per value (one UTF-8 character with 1005). Keys travel as text, so
    // without 1005 only values below 128 can be sent.
    let limit = if wanted.has(MouseWanted::UTF8) {
        0x7ff
    } else {
        0x7f
    };
    let values = [code + 32, x + 32, y + 32];
    if values.iter().any(|v| *v > limit) {
        return String::new();
    }
    let mut out = String::from("\x1b[M");
    out.extend(values.iter().filter_map(|v| char::from_u32(*v)));
    out
}

/// Passes the session's output to the real terminal, minus mouse-tracking switches, and
/// notes which mouse reports and whether bracketed paste the agent asked for. The attach
/// loop turns the mouse on in the real terminal itself (on Windows that is a console
/// setting, not an escape sequence) and forwards the events.
#[derive(Default)]
struct OutputFilter {
    held: Vec<u8>,
    pub bracketed_paste: bool,
    pub mouse: MouseWanted,
}

const MOUSE_MODES: [&str; 6] = ["1000", "1002", "1003", "1005", "1006", "1015"];

impl OutputFilter {
    fn feed(&mut self, chunk: &[u8]) -> Vec<u8> {
        let mut data = std::mem::take(&mut self.held);
        data.extend_from_slice(chunk);
        let mut out = Vec::with_capacity(data.len());
        let mut i = 0;
        while i < data.len() {
            if data[i] == 0x1b && data.get(i + 1) == Some(&b'[') && data.get(i + 2) == Some(&b'?') {
                // private mode set/reset: ESC [ ? params (h|l)
                let mut j = i + 3;
                while j < data.len() && (data[j].is_ascii_digit() || data[j] == b';') {
                    j += 1;
                }
                if j == data.len() {
                    if j - i < 64 {
                        self.held = data[i..].to_vec(); // finish it with the next chunk
                        return out;
                    }
                } else if data[j] == b'h' || data[j] == b'l' {
                    let params = std::str::from_utf8(&data[i + 3..j]).unwrap_or("");
                    let kept: Vec<&str> = params
                        .split(';')
                        .filter(|p| {
                            if *p == "2004" {
                                self.bracketed_paste = data[j] == b'h';
                            }
                            if data[j] == b'h' {
                                self.mouse.0 |= MouseWanted::bit(p);
                            } else {
                                self.mouse.0 &= !MouseWanted::bit(p);
                            }
                            !MOUSE_MODES.contains(p)
                        })
                        .collect();
                    if !kept.is_empty() && !(kept.len() == 1 && kept[0].is_empty()) {
                        out.extend_from_slice(b"\x1b[?");
                        out.extend_from_slice(kept.join(";").as_bytes());
                        out.push(data[j]);
                    }
                    i = j + 1;
                    continue;
                }
            } else if data[i] == 0x1b && i + 2 >= data.len() && data.len() - i < 3 {
                self.held = data[i..].to_vec(); // ESC or ESC [ at the end of the chunk
                return out;
            }
            out.push(data[i]);
            i += 1;
        }
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crossterm::event::{KeyCode, KeyModifiers};

    #[test]
    fn shift_tab_and_function_keys() {
        assert_eq!(encode_key(KeyCode::BackTab, KeyModifiers::SHIFT), "\x1b[Z");
        assert_eq!(encode_key(KeyCode::Tab, KeyModifiers::SHIFT), "\x1b[Z");
        assert_eq!(
            encode_key(KeyCode::Char('c'), KeyModifiers::CONTROL),
            "\x03"
        );
        assert_eq!(encode_key(KeyCode::F(1), KeyModifiers::NONE), "\x1bOP");
        assert_eq!(encode_key(KeyCode::F(5), KeyModifiers::NONE), "\x1b[15~");
        assert_eq!(encode_key(KeyCode::Char('é'), KeyModifiers::NONE), "é");
    }

    fn mev(kind: crossterm::event::MouseEventKind, row: u16) -> crossterm::event::MouseEvent {
        crossterm::event::MouseEvent {
            kind,
            column: 5,
            row,
            modifiers: KeyModifiers::NONE,
        }
    }

    #[test]
    fn a_selection_always_ends_when_the_button_is_let_go() {
        use crossterm::event::MouseButton::Left;
        use crossterm::event::MouseEventKind::{Down, Drag, Moved, Up};
        let kinds = |v: Vec<crossterm::event::MouseEvent>| -> Vec<_> {
            v.iter().map(|e| (e.kind, e.row)).collect()
        };
        // a normal select: press, drag, let go, move -> the move is only a move
        let mut b = Buttons::default();
        assert_eq!(
            kinds(b.route(mev(Down(Left), 3), false, Some(8))),
            [(Down(Left), 3)]
        );
        assert_eq!(
            kinds(b.route(mev(Drag(Left), 4), false, Some(8))),
            [(Drag(Left), 4)]
        );
        assert_eq!(
            kinds(b.route(mev(Up(Left), 4), false, Some(8))),
            [(Up(Left), 4)]
        );
        assert_eq!(kinds(b.route(mev(Moved, 2), false, Some(8))), [(Moved, 2)]);
        // the drag ends over the bar: the release reaches the agent, on the last session row
        let mut b = Buttons::default();
        b.route(mev(Down(Left), 3), false, Some(8));
        assert_eq!(
            kinds(b.route(mev(Drag(Left), 9), true, Some(8))),
            [(Drag(Left), 8)]
        );
        assert_eq!(
            kinds(b.route(mev(Up(Left), 9), true, Some(8))),
            [(Up(Left), 8)]
        );
        assert_eq!(kinds(b.route(mev(Moved, 2), false, Some(8))), [(Moved, 2)]);
        // clicks on the bar with nothing held stay the bar's
        let mut b = Buttons::default();
        assert!(b.route(mev(Down(Left), 9), true, Some(8)).is_empty());
        assert!(b.route(mev(Up(Left), 9), true, Some(8)).is_empty());
        // the release never came: the first plain move releases first
        let mut b = Buttons::default();
        b.route(mev(Down(Left), 3), false, Some(8));
        assert_eq!(
            kinds(b.route(mev(Moved, 1), false, Some(8))),
            [(Up(Left), 1), (Moved, 1)]
        );
        // the console keeps saying "held" after the release: moves, not drags
        assert_eq!(
            kinds(b.route(mev(Drag(Left), 0), false, Some(8))),
            [(Moved, 0)]
        );
        // a new press while one is still down: the old one is released first
        let mut b = Buttons::default();
        b.route(mev(Down(Left), 3), false, Some(8));
        assert_eq!(
            kinds(b.route(mev(Down(Left), 6), false, Some(8))),
            [(Up(Left), 6), (Down(Left), 6)]
        );
        // a stray release the agent never saw a press for is dropped
        let mut b = Buttons::default();
        assert!(b.route(mev(Up(Left), 3), false, Some(8)).is_empty());
    }

    #[test]
    fn paste_is_wrapped_only_when_the_agent_asked() {
        assert_eq!(wrap_paste("a\r\nb", true), "\x1b[200~a\nb\x1b[201~");
        assert_eq!(wrap_paste("a\nb", false), "a\rb");
    }

    #[test]
    fn mouse_tracking_is_dropped_and_paste_mode_tracked() {
        let mut f = OutputFilter::default();
        assert_eq!(f.feed(b"hi\x1b[?1000;1006h\x1b[?2004h!"), b"hi\x1b[?2004h!");
        assert!(f.bracketed_paste);
        assert_eq!(f.feed(b"\x1b[?25l\x1b[?1003h"), b"\x1b[?25l");
        // a sequence split across two reads
        assert_eq!(f.feed(b"x\x1b[?20"), b"x");
        assert_eq!(f.feed(b"04l y"), b"\x1b[?2004l y");
        assert!(!f.bracketed_paste);
        assert_eq!(f.feed(b"z\x1b"), b"z");
        assert_eq!(f.feed(b"[31mred"), b"\x1b[31mred");
        assert_eq!("°C CO₂".as_bytes(), f.feed("°C CO₂".as_bytes()).as_slice());
    }

    #[test]
    fn mouse_requests_are_remembered() {
        let mut f = OutputFilter::default();
        assert!(!f.mouse.any());
        f.feed(b"\x1b[?1000h\x1b[?1002h\x1b[?1006h");
        assert!(f.mouse.any() && f.mouse.has(MouseWanted::SGR) && f.mouse.has(MouseWanted::DRAG));
        assert!(!f.mouse.has(MouseWanted::MOVE));
        f.feed(b"\x1b[?1000;1002l");
        assert!(!f.mouse.any()); // the encoding alone asks for nothing
        f.feed(b"\x1b[?1003h\x1b[?1006l");
        assert_eq!(f.mouse, MouseWanted(MouseWanted::MOVE));
    }

    #[test]
    fn mouse_events_are_written_the_way_the_agent_asked() {
        use crossterm::event::{MouseButton, MouseEvent, MouseEventKind};
        let ev = |kind, column, row, modifiers| MouseEvent {
            kind,
            column,
            row,
            modifiers,
        };
        let none = KeyModifiers::NONE;
        let sgr = MouseWanted(MouseWanted::PRESS | MouseWanted::SGR);
        // the wheel: what Claude Code scrolls its conversation with
        assert_eq!(
            encode_mouse(ev(MouseEventKind::ScrollUp, 9, 4, none), sgr),
            "\x1b[<64;10;5M"
        );
        assert_eq!(
            encode_mouse(
                ev(MouseEventKind::ScrollDown, 0, 0, KeyModifiers::CONTROL),
                sgr
            ),
            "\x1b[<81;1;1M"
        );
        let left = MouseButton::Left;
        assert_eq!(
            encode_mouse(ev(MouseEventKind::Down(left), 2, 3, none), sgr),
            "\x1b[<0;3;4M"
        );
        assert_eq!(
            encode_mouse(ev(MouseEventKind::Up(left), 2, 3, none), sgr),
            "\x1b[<0;3;4m"
        );
        // drags and plain moves only when asked for
        assert_eq!(
            encode_mouse(ev(MouseEventKind::Drag(left), 2, 3, none), sgr),
            ""
        );
        assert_eq!(encode_mouse(ev(MouseEventKind::Moved, 2, 3, none), sgr), "");
        let drag = MouseWanted(MouseWanted::DRAG | MouseWanted::SGR);
        assert_eq!(
            encode_mouse(ev(MouseEventKind::Drag(left), 2, 3, none), drag),
            "\x1b[<32;3;4M"
        );
        assert_eq!(
            encode_mouse(ev(MouseEventKind::Moved, 2, 3, none), drag),
            ""
        );
        let all = MouseWanted(MouseWanted::MOVE | MouseWanted::SGR);
        assert_eq!(
            encode_mouse(ev(MouseEventKind::Moved, 2, 3, none), all),
            "\x1b[<35;3;4M"
        );
        // nothing asked for: nothing sent
        assert_eq!(
            encode_mouse(
                ev(MouseEventKind::ScrollUp, 1, 1, none),
                MouseWanted(MouseWanted::SGR)
            ),
            ""
        );
        // older forms
        let x10 = MouseWanted(MouseWanted::PRESS);
        assert_eq!(
            encode_mouse(ev(MouseEventKind::ScrollUp, 0, 0, none), x10),
            "\x1b[M`!!"
        );
        assert_eq!(
            encode_mouse(ev(MouseEventKind::Up(left), 0, 0, none), x10),
            "\x1b[M#!!"
        );
        assert_eq!(
            encode_mouse(ev(MouseEventKind::Down(left), 200, 0, none), x10),
            ""
        );
        let urxvt = MouseWanted(MouseWanted::PRESS | MouseWanted::URXVT);
        assert_eq!(
            encode_mouse(ev(MouseEventKind::Down(left), 200, 0, none), urxvt),
            "\x1b[32;201;1M"
        );
    }
}
