//! The bottom bar of `attach`, the same as the tmux status bar on the Mac:
//! `[ab-name] agent ........ [ON][OFF][private]`.
//!
//! The session's output is drawn through a local screen one row shorter than the terminal,
//! so nothing the agent does (clear screen, scroll) can reach the bar.

use std::io::Write;
use vt100::{Callbacks, Parser, Screen};

#[derive(Default, Clone, PartialEq, Debug)]
pub struct Status {
    pub agent: String,
    pub on: bool,
    pub private: bool,
}

/// Sequences that are not part of the picture and must still reach the real terminal.
#[derive(Default)]
struct Forward(Vec<u8>);

impl Forward {
    fn osc(&mut self, parts: &[&[u8]]) {
        self.0.extend_from_slice(b"\x1b]");
        self.0.extend_from_slice(&parts.join(&b';'));
        self.0.push(0x07);
    }
}

impl Callbacks for Forward {
    fn audible_bell(&mut self, _: &mut Screen) {
        self.0.push(0x07);
    }
    fn set_window_title(&mut self, _: &mut Screen, title: &[u8]) {
        self.osc(&[b"2", title]);
    }
    // Claude Code copies a selection to the clipboard this way
    fn copy_to_clipboard(&mut self, _: &mut Screen, ty: &[u8], data: &[u8]) {
        self.osc(&[b"52", ty, data]);
    }
    fn unhandled_osc(&mut self, _: &mut Screen, params: &[&[u8]]) {
        self.osc(params);
    }
}

pub struct Bar {
    name: String,
    pub status: Status,
    parser: Parser<Forward>,
    shown: Option<Screen>,
    cols: u16,
    rows: u16,
}

const BAR: &str = "48;2;27;37;48;38;2;135;150;165";
const NAME: &str = "48;2;43;57;71;38;2;231;237;243";
const GREEN: &str = "48;2;108;191;132;38;2;11;26;16;1";
const RED: &str = "48;2;217;83;79;38;2;255;255;255;1";
const PRIVATE: &str = "48;2;63;122;85;38;2;255;255;255";

impl Bar {
    /// `cols` x `rows` is the whole terminal; the session gets `session_rows()` of it.
    pub fn new(name: &str, cols: u16, rows: u16) -> Self {
        Bar {
            name: name.to_owned(),
            status: Status::default(),
            parser: Parser::new_with_callbacks(session_rows(rows), cols, 0, Forward::default()),
            shown: None,
            cols,
            rows,
        }
    }

    pub fn resize(&mut self, cols: u16, rows: u16) {
        self.cols = cols;
        self.rows = rows;
        self.parser.screen_mut().set_size(session_rows(rows), cols);
        self.shown = None; // draw everything again
    }

    /// The row (counted from 0) the bar is on, if the terminal is tall enough for one.
    pub fn row(&self) -> Option<u16> {
        (session_rows(self.rows) < self.rows).then(|| self.rows - 1)
    }

    pub fn process(&mut self, data: &[u8]) {
        self.parser.process(data);
    }

    /// Write what changed since the last frame, then the bar.
    pub fn draw(&mut self, out: &mut impl Write) -> std::io::Result<()> {
        let screen = self.parser.screen();
        let mut frame = b"\x1b[?2026h".to_vec(); // show the frame at once (no flicker)
        match &self.shown {
            Some(previous) => frame.extend(screen.contents_diff(previous)),
            None => frame.extend(screen.contents_formatted()),
        }
        self.shown = Some(screen.clone());
        if let Some(row) = self.row() {
            frame.extend(self.line(row));
            // back to where the session left the cursor and colours: the next diff counts on it
            frame.extend(self.parser.screen().cursor_state_formatted());
            frame.extend(self.parser.screen().attributes_formatted());
        }
        frame.extend(std::mem::take(&mut self.parser.callbacks_mut().0));
        frame.extend_from_slice(b"\x1b[?2026l");
        out.write_all(&frame)?;
        out.flush()
    }

    /// The session's screen as plain text, without the empty lines around it.
    pub fn text(&self) -> String {
        self.parser.screen().contents().trim().to_owned()
    }

    /// The parts of the bar: (first column, text, style, what a click on it does).
    fn parts(&self) -> Vec<(u16, String, &'static str, Option<&'static str>)> {
        let s = &self.status;
        let width = |text: &str| u16::try_from(text.chars().count()).unwrap_or(u16::MAX);
        let switches = [
            ("on", " ON ", if s.on { GREEN } else { BAR }),
            ("off", " OFF ", if s.on { BAR } else { RED }),
            (
                "private",
                " private ",
                if s.private { PRIVATE } else { RED },
            ),
        ];
        let right: u16 = switches.iter().map(|(_, label, _)| width(label) + 1).sum();
        let mut parts = Vec::new();
        let mut room = self.cols.saturating_sub(right);
        let mut x = 0;
        for (text, style) in [
            (format!(" {} ", self.name), NAME),
            (format!(" {} ", s.agent), BAR),
        ] {
            let text: String = text.chars().take(usize::from(room)).collect();
            room -= width(&text);
            let next = x + width(&text);
            parts.push((x, text, style, None));
            x = next;
        }
        let mut x = self.cols.saturating_sub(right);
        for (action, label, style) in switches {
            if x + width(label) <= self.cols {
                parts.push((x, label.to_owned(), style, Some(action)));
            }
            x += width(label) + 1;
        }
        parts
    }

    fn line(&self, row: u16) -> Vec<u8> {
        let y = row + 1;
        // clear the row in the bar's colour, then place each part on it
        let mut out = format!("\x1b[{y};1H\x1b[0;{BAR}m\x1b[2K");
        for (x, text, style, _) in self.parts() {
            out.push_str(&format!("\x1b[{y};{}H\x1b[0;{style}m{text}", x + 1));
        }
        out.push_str("\x1b[0m");
        out.into_bytes()
    }

    /// What a click at this column of the bar's row does: "on", "off" or "private".
    pub fn hit(&self, column: u16) -> Option<&'static str> {
        self.parts().into_iter().find_map(|(x, text, _, action)| {
            let end = x + text.chars().count() as u16;
            action.filter(|_| (x..end).contains(&column))
        })
    }
}

/// What the bar should show right after a click on a switch (None: the click changes nothing).
pub fn after_click(status: &Status, action: &str) -> Option<Status> {
    let mut next = status.clone();
    match action {
        "private" => next.private = !next.private,
        "on" => next.on = true,
        "off" => next.on = false,
        _ => return None,
    }
    (next != *status).then_some(next)
}

pub fn session_rows(rows: u16) -> u16 {
    if rows >= 4 {
        rows - 1
    } else {
        rows
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn drawn(bar: &mut Bar, terminal: &mut Parser) {
        let mut out = Vec::new();
        bar.draw(&mut out).unwrap();
        terminal.process(&out);
    }

    fn row(terminal: &Parser, y: u16) -> String {
        terminal.screen().rows(0, 60).nth(usize::from(y)).unwrap()
    }

    #[test]
    fn the_bar_survives_whatever_the_session_does() {
        let mut bar = Bar::new("ab-demo", 60, 6);
        bar.status = Status {
            agent: "claude".into(),
            on: true,
            private: false,
        };
        let mut terminal = Parser::new(6, 60, 0);
        for chunk in [
            &b"hello"[..],
            b"\x1b[2J\x1b[Hcleared",
            b"\r\n1\r\n2\r\n3\r\n4\r\n5\r\n6\r\n7", // scrolls
            b"\x1b[r\x1b[99;1Hbottom\x1b[J",
            b"\x1b[3", // a sequence split across two reads
            b"1mred",
        ] {
            bar.process(chunk);
            drawn(&mut bar, &mut terminal);
            assert!(row(&terminal, 5).contains("ab-demo  claude"));
            assert!(row(&terminal, 5).ends_with(" ON   OFF   private "));
        }
        // above the bar the terminal shows exactly the session's screen
        for y in 0..5 {
            assert_eq!(row(&terminal, y), row(&bar.parser_view(), y));
        }
        assert_eq!(
            terminal.screen().cursor_position(),
            bar.parser.screen().cursor_position()
        );
    }

    impl Bar {
        fn parser_view(&self) -> Parser {
            let mut view = Parser::new(session_rows(self.rows), self.cols, 0);
            view.process(&self.parser.screen().contents_formatted());
            view
        }
    }

    #[test]
    fn a_click_shows_its_result_at_once() {
        let s = Status {
            agent: "codex".into(),
            on: true,
            private: false,
        };
        assert_eq!(after_click(&s, "on"), None); // already on
        assert!(!after_click(&s, "off").unwrap().on);
        assert!(after_click(&s, "private").unwrap().private);
        assert_eq!(after_click(&s, "x"), None);
    }

    #[test]
    fn clicks_find_the_switches() {
        let bar = Bar::new("ab-demo", 60, 20);
        assert_eq!(bar.row(), Some(19));
        let line: Vec<_> = (0..60).filter_map(|x| bar.hit(x).map(|a| (x, a))).collect();
        assert_eq!(line.first(), Some(&(39, "on")));
        assert_eq!(bar.hit(44), Some("off"));
        assert_eq!(bar.hit(59), None);
        assert_eq!(bar.hit(50), Some("private"));
        assert_eq!(bar.hit(0), None);
        assert_eq!(Bar::new("ab-demo", 60, 3).row(), None);
    }

    #[test]
    fn clipboard_and_title_still_reach_the_terminal() {
        let mut bar = Bar::new("ab-demo", 40, 10);
        bar.process(b"\x1b]52;c;aGk=\x07\x1b]0;title\x07");
        let mut out = Vec::new();
        bar.draw(&mut out).unwrap();
        let out = String::from_utf8_lossy(&out);
        assert!(out.contains("\x1b]52;c;aGk=\x07"));
        assert!(out.contains("\x1b]2;title\x07"));
    }
}
