//! The bottom bar of `attach`, the same as the tmux status bar on the Mac:
//! `[folder] agent .... ▸ name .... [ON][OFF][public|private]`: the folder the session runs in on the
//! left (sessions in one folder show the same), the name the phone uses in the middle.
//! The last switch says "public" (green) while the phone can see the session and "private"
//! (red) once it is hidden. The middle shows the name as the phone shows it.
//!
//! The session's output is drawn through a local screen one row shorter than the terminal,
//! so nothing the agent does (clear screen, scroll) can reach the bar.

use std::io::Write;
use unicode_width::{UnicodeWidthChar, UnicodeWidthStr};
use vt100::{Callbacks, Parser, Screen};

#[derive(Default, Clone, PartialEq, Debug)]
pub struct Status {
    pub agent: String,
    /// the folder the session runs in (empty: not known, the session name is shown)
    pub folder: String,
    /// the conversation's name (Claude's session name); empty until it has one
    pub title: String,
    /// the agent's weekly limit ("week 96% · resets Wed 16 Dec 20:30") and ok / warn / high
    pub limit: String,
    pub limit_level: String,
    /// a newer AgentBridge version ("0.4.11"); empty when this one is the latest
    pub update: String,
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
    show_limit: bool,
    cols: u16,
    rows: u16,
    /// A selection being dragged (agents that don't select text themselves): anchor, then point.
    selection: Option<((u16, u16), (u16, u16))>,
}

const BAR: &str = "48;2;27;37;48;38;2;135;150;165";
const NAME: &str = "48;2;43;57;71;38;2;231;237;243";
const GREEN: &str = "48;2;108;191;132;38;2;11;26;16;1";
const RED: &str = "48;2;217;83;79;38;2;255;255;255;1";
// the weekly limit beside the agent: grey, amber from 75% used, red from 90%
const UPDATE: &str = "48;2;240;180;41;38;2;27;19;0;1";
const LIMIT_OK: &str = "48;2;27;37;48;38;2;135;150;165";
const LIMIT_WARN: &str = "48;2;27;37;48;38;2;240;180;41";
const LIMIT_HIGH: &str = "48;2;27;37;48;38;2;255;107;107;1";

impl Bar {
    /// `cols` x `rows` is the whole terminal; the session gets `session_rows()` of it.
    pub fn new(name: &str, cols: u16, rows: u16) -> Self {
        Bar {
            name: name.to_owned(),
            status: Status::default(),
            parser: Parser::new_with_callbacks(session_rows(rows), cols, 0, Forward::default()),
            shown: None,
            show_limit: false,
            cols,
            rows,
            selection: None,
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
        let highlight = self.highlight();
        let marked = !highlight.is_empty();
        frame.extend(highlight);
        if let Some(row) = self.row() {
            frame.extend(self.line(row));
        }
        if marked || self.row().is_some() {
            // back to where the session left the cursor and colours: the next diff counts on it
            frame.extend(self.parser.screen().cursor_state_formatted());
            frame.extend(self.parser.screen().attributes_formatted());
        }
        frame.extend(std::mem::take(&mut self.parser.callbacks_mut().0));
        frame.extend_from_slice(b"\x1b[?2026l");
        out.write_all(&frame)?;
        out.flush()
    }

    /// Start a selection at a cell of the session (a left press).
    pub fn select_start(&mut self, row: u16, col: u16) {
        self.selection = Some(((row, col), (row, col)));
    }

    /// Move the selection's end (a drag); over the bar it stays on the session's last row.
    pub fn select_to(&mut self, row: u16, col: u16) -> bool {
        let last = session_rows(self.rows).saturating_sub(1);
        match &mut self.selection {
            Some((_, point)) => {
                *point = (row.min(last), col.min(self.cols.saturating_sub(1)));
                self.shown = None; // repaint, so the old highlight goes
                true
            }
            None => false,
        }
    }

    pub fn selecting(&self) -> bool {
        self.selection.is_some()
    }

    /// End the selection (the button was let go): its text, unless it was just a click.
    pub fn select_end(&mut self) -> Option<String> {
        let text = self.selected_text();
        self.selection = None;
        self.shown = None;
        text
    }

    /// Selection as (first cell, last cell), in reading order; None for a plain click.
    fn selected(&self) -> Option<((u16, u16), (u16, u16))> {
        let (a, b) = self.selection?;
        (a != b).then(|| if a <= b { (a, b) } else { (b, a) })
    }

    fn selected_text(&self) -> Option<String> {
        let ((r0, c0), (r1, c1)) = self.selected()?;
        let text = self.parser.screen().contents_between(r0, c0, r1, c1 + 1);
        let lines: Vec<&str> = text.lines().map(str::trim_end).collect();
        Some(lines.join("\n").trim_end_matches('\n').to_owned())
    }

    /// The selection drawn over the screen, in reverse video, like a terminal's own.
    fn highlight(&self) -> Vec<u8> {
        let Some(((r0, c0), (r1, c1))) = self.selected() else {
            return Vec::new();
        };
        let screen = self.parser.screen();
        let mut out = Vec::new();
        for row in r0..=r1 {
            let from = if row == r0 { c0 } else { 0 };
            let to = if row == r1 { c1 + 1 } else { self.cols };
            let text = screen.contents_between(row, from, row, to);
            let pad = usize::from(
                to.saturating_sub(from)
                    .saturating_sub(u16::try_from(text.chars().count()).unwrap_or(u16::MAX)),
            );
            out.extend(
                format!(
                    "\x1b[{};{}H\x1b[0;7m{text}{}",
                    row + 1,
                    from + 1,
                    " ".repeat(pad)
                )
                .bytes(),
            );
        }
        out
    }

    /// The session's screen as plain text, without the empty lines around it.
    pub fn text(&self) -> String {
        self.parser.screen().contents().trim().to_owned()
    }

    pub fn toggle_limit(&mut self) {
        self.show_limit = !self.show_limit;
    }

    /// The parts of the bar: (first column, text, style, what a click on it does).
    fn parts(&self) -> Vec<(u16, String, &'static str, Option<&'static str>)> {
        let s = &self.status;
        let width = |text: &str| u16::try_from(text.width()).unwrap_or(u16::MAX);
        let switches = [
            ("on", " ON ", if s.on { GREEN } else { BAR }),
            ("off", " OFF ", if s.on { BAR } else { RED }),
            // the same width either way, so the switch does not move when clicked
            (
                "private",
                if s.private { " private " } else { "  public " },
                if s.private { RED } else { GREEN },
            ),
        ];
        let switches_width: u16 = switches.iter().map(|(_, label, _)| width(label) + 1).sum();
        // a newer version, left of the switches; a narrow window keeps its room for the name
        let update = if s.update.is_empty() {
            String::new()
        } else {
            format!(" ↑ update {} ", s.update)
        };
        let update = if usize::from(self.cols) >= usize::from(switches_width) + update.width() + 31
        {
            update
        } else {
            String::new()
        };
        let update_width = if update.is_empty() {
            0
        } else {
            width(&update) + 1
        };
        let right = switches_width + update_width;
        let mut parts = Vec::new();
        let short = self.name.strip_prefix("ab-").unwrap_or(&self.name);
        let folder = folder_name(&s.folder).unwrap_or(short);
        let room = usize::from(self.cols.saturating_sub(right));
        // the folder, then the agent (claude, codex, agy) beside it
        let mut x = 0;
        let mut room = room;
        let limit_style = match s.limit_level.as_str() {
            "high" => LIMIT_HIGH,
            "warn" => LIMIT_WARN,
            _ => LIMIT_OK,
        };
        let limit = if !self.show_limit {
            String::new()
        } else if s.limit.is_empty() {
            "Weekly usage unavailable ".into()
        } else {
            format!("{} ", s.limit)
        };
        let agent = format!(" {} ", s.agent);
        let folder_room = room.saturating_sub(usize::from(width(&agent)) + limit.width());
        for (text, style, space, action) in [
            (format!(" {folder} "), NAME, folder_room, None),
            (agent, BAR, room, Some("limit")),
            (limit, limit_style, room, None),
        ] {
            let text = fit(&text, space.min(room));
            if text.is_empty() {
                continue;
            }
            let size = width(&text);
            room -= usize::from(size);
            parts.push((x, text, style, action));
            x += size;
        }
        let middle = format!(" ▸ {} ", if s.title.is_empty() { short } else { &s.title });
        let middle = fit(&middle, room);
        if !middle.trim().is_empty() {
            let start =
                ((self.cols - width(&middle)) / 2).clamp(x, x + room as u16 - width(&middle));
            parts.push((start, middle, NAME, None));
        }
        let mut x = self.cols.saturating_sub(right);
        if !update.is_empty() {
            parts.push((x, update, UPDATE, None));
            x += update_width;
        }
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
            let end = x + text.width() as u16;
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

fn fit(text: &str, mut cells: usize) -> String {
    text.chars()
        .take_while(|c| {
            if let Some(left) = cells.checked_sub(c.width().unwrap_or(0)) {
                cells = left;
                true
            } else {
                false
            }
        })
        .collect()
}

pub fn session_rows(rows: u16) -> u16 {
    if rows >= 4 {
        rows - 1
    } else {
        rows
    }
}

/// The last part of a folder path, Windows or not (`C:\\work\\WINIT\\` -> `WINIT`).
fn folder_name(path: &str) -> Option<&str> {
    path.trim_end_matches(['\\', '/'])
        .rsplit(['\\', '/'])
        .next()
        .filter(|name| !name.is_empty())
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
            folder: r"C:\Users\me\Work\WINIT\".into(),
            title: String::new(),
            limit: String::new(),
            limit_level: String::new(),
            update: String::new(),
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
            assert!(
                row(&terminal, 5).starts_with(" WINIT  claude "),
                "{}",
                row(&terminal, 5)
            );
            assert!(!row(&terminal, 5).contains("ab-demo"));
            assert!(row(&terminal, 5).ends_with(" ON   OFF    public "));
            assert!(row(&terminal, 5).contains(" ▸ demo "));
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
    fn the_left_shows_the_folder_as_it_is_on_disk() {
        assert_eq!(folder_name(r"C:\Users\me\WINIT"), Some("WINIT"));
        assert_eq!(folder_name(r"C:\Users\me\WINIT\"), Some("WINIT"));
        assert_eq!(folder_name("/home/me/My Project/"), Some("My Project"));
        assert_eq!(folder_name(""), None);
        // two sessions in one folder: the same on the left, told apart in the middle
        let mut a = Bar::new("ab-winit", 60, 6);
        let mut b = Bar::new("ab-winit-2", 60, 6);
        for bar in [&mut a, &mut b] {
            bar.status.folder = r"D:\WINIT".into();
        }
        let left = |bar: &Bar| bar.parts()[0].1.clone();
        assert_eq!(left(&a), " WINIT ");
        assert_eq!(left(&a), left(&b));
        assert!(b.parts().iter().any(|part| part.1 == " ▸ winit-2 "));
        // the conversation's name, once it has one, replaces the session's in the middle
        // the weekly limit sits right after the agent, coloured by how much is used
        b.status.limit = "week 96% · resets Wed 16 Dec 20:30".into();
        // too narrow for all of it: none of it (never a cut-off time)
        assert!(!b.parts().iter().any(|part| part.1.contains("week")));
        b.cols = 80;
        b.status.agent = "claude".into();
        b.toggle_limit();
        b.status.limit_level = "high".into();
        let parts = b.parts();
        let agent_at = parts
            .iter()
            .position(|part| part.1.trim() == b.status.agent)
            .unwrap();
        let limit = &parts[agent_at + 1];
        assert_eq!(limit.1, "week 96% · resets Wed 16 Dec 20:30 ");
        assert_eq!(limit.2, LIMIT_HIGH);
        b.status.limit_level = "ok".into();
        assert_eq!(b.parts()[agent_at + 1].2, LIMIT_OK);
        b.toggle_limit();
        b.status.limit.clear();
        assert!(!b.parts().iter().any(|part| part.1.contains("week")));
        b.status.title = "Read the work".into();
        assert!(b.parts().iter().any(|part| part.1 == " ▸ Read the work "));
        assert!(!b.parts().iter().any(|part| part.1 == " ▸ winit-2 "));
        // folder not known (older session): its name, without ab-
        assert_eq!(left(&Bar::new("ab-old", 60, 6)), " old ");
    }

    #[test]
    fn agent_click_reveals_usage_and_moves_the_title() {
        for agent in ["claude", "codex", "agy"] {
            let mut bar = Bar::new("ab-cap", 80, 23);
            bar.status.folder = "/work/Cap".into();
            bar.status.agent = agent.into();
            bar.status.title = "hi".into();
            bar.status.limit = "week 96% · resets Wed 16 Dec 20:30".into();
            let agent_col = bar.parts().iter().find(|p| p.1.trim() == agent).unwrap().0;
            assert_eq!(bar.hit(agent_col + 1), Some("limit"));
            assert!(!bar.parts().iter().any(|p| p.1.contains("week")));
            bar.toggle_limit();
            let parts = bar.parts();
            let limit = parts.iter().find(|p| p.1.contains("20:30")).unwrap();
            let title = parts.iter().find(|p| p.1.contains("▸ hi")).unwrap();
            assert!(title.0 >= limit.0 + limit.1.width() as u16);
            bar.status.limit.clear();
            assert!(bar
                .parts()
                .iter()
                .any(|p| p.1.contains("usage unavailable")));
            bar.toggle_limit();
            assert!(!bar.parts().iter().any(|p| p.1.contains("unavailable")));
        }
    }

    #[test]
    fn dragging_selects_and_letting_go_gives_the_text() {
        let mut bar = Bar::new("ab-demo", 40, 6); // the session has rows 0-4, the bar is row 5
        bar.process(b"first line here\r\nsecond line\r\nthird");
        // a click is not a selection
        bar.select_start(0, 2);
        assert_eq!(bar.select_end(), None);
        // across lines, in reading order whichever way it was dragged; trailing blanks dropped
        bar.select_start(1, 4);
        bar.select_to(0, 6);
        let mut terminal = Parser::new(6, 40, 0);
        drawn(&mut bar, &mut terminal);
        let cell = terminal.screen().cell(0, 6).unwrap();
        assert!(cell.inverse(), "the selection is shown reversed");
        assert!(!terminal.screen().cell(0, 5).unwrap().inverse());
        assert_eq!(bar.select_end().as_deref(), Some("line here\nsecon"));
        drawn(&mut bar, &mut terminal);
        assert!(
            !terminal.screen().cell(0, 6).unwrap().inverse(),
            "letting go clears it"
        );
        // dragged over the bar: it stops at the session's last row
        bar.select_start(2, 0);
        bar.select_to(5, 3);
        assert_eq!(bar.selection, Some(((2, 0), (4, 3))));
        assert!(bar.selecting());
        assert_eq!(bar.select_end().as_deref(), Some("third"));
    }

    #[test]
    fn a_click_shows_its_result_at_once() {
        let s = Status {
            agent: "codex".into(),
            folder: "/w/demo".into(),
            title: String::new(),
            limit: String::new(),
            limit_level: String::new(),
            update: String::new(),
            on: true,
            private: false,
        };
        assert_eq!(after_click(&s, "on"), None); // already on
        assert!(!after_click(&s, "off").unwrap().on);
        assert!(after_click(&s, "private").unwrap().private);
        assert_eq!(after_click(&s, "x"), None);
    }

    #[test]
    fn a_newer_version_is_shown_left_of_the_switches() {
        let mut bar = Bar::new("ab-demo", 80, 20);
        let before = bar.parts();
        bar.status.update = "0.4.11".into();
        let parts = bar.parts();
        let update = parts.iter().find(|part| part.1.contains("update")).unwrap();
        assert_eq!(
            (update.1.as_str(), update.2, update.3),
            (" ↑ update 0.4.11 ", UPDATE, None)
        );
        let on = parts.iter().find(|part| part.3 == Some("on")).unwrap();
        assert_eq!(update.0 + update.1.width() as u16 + 1, on.0);
        // the switches stay where they were
        let place = |parts: &[(u16, String, &str, Option<&str>)], action| {
            parts
                .iter()
                .find(|part| part.3 == Some(action))
                .map(|part| part.0)
        };
        for action in ["on", "off", "private"] {
            assert_eq!(place(&before, action), place(&parts, action));
        }
        // too narrow: the name keeps its room, the update is left out
        let mut narrow = Bar::new("ab-demo", 50, 20);
        narrow.status.update = "0.4.11".into();
        assert!(!narrow.parts().iter().any(|part| part.1.contains("update")));
        assert!(narrow.parts().iter().any(|part| part.3 == Some("private")));
    }

    #[test]
    fn clicks_find_the_switches() {
        let bar = Bar::new("ab-demo", 60, 20);
        assert_eq!(bar.row(), Some(19));
        let line: Vec<_> = (0..60).filter_map(|x| bar.hit(x).map(|a| (x, a))).collect();
        assert!(line.contains(&(39, "on")));
        assert_eq!(bar.hit(44), Some("off"));
        assert_eq!(bar.hit(59), None);
        assert_eq!(bar.hit(50), Some("private"));
        assert_eq!(bar.hit(0), None);
        assert_eq!(Bar::new("ab-demo", 60, 3).row(), None);
    }

    #[test]
    fn public_is_green_private_is_red_and_the_switch_stays_put() {
        let mut bar = Bar::new("ab-demo", 60, 6);
        let switch = |bar: &Bar| {
            bar.parts()
                .into_iter()
                .find(|part| part.3 == Some("private"))
                .unwrap()
        };
        let public = switch(&bar);
        assert_eq!((public.1.trim(), public.2), ("public", GREEN));
        bar.status.private = true;
        let private = switch(&bar);
        assert_eq!((private.1.trim(), private.2), ("private", RED));
        assert_eq!(public.0, private.0);
        assert_eq!(public.1.chars().count(), private.1.chars().count());
    }

    #[test]
    fn the_name_sits_in_the_middle_only_when_it_fits() {
        let middle = |bar: &Bar| {
            bar.parts()
                .into_iter()
                .find(|part| part.1.contains('▸'))
                .map(|part| (part.0, part.1))
        };
        assert_eq!(
            middle(&Bar::new("ab-demo", 60, 6)),
            Some((26, " ▸ demo ".into()))
        );
        assert_eq!(middle(&Bar::new("ab-demo", 30, 6)), None); // no room: left out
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
