mod bar;
mod client;
mod clipboard;
mod host;
mod process_tree;
mod registry;
use anyhow::{bail, Context, Result};
use portable_pty::{CommandBuilder, PtySize};
use serde_json::json;

fn main() -> Result<()> {
    let result = run();
    if let Err(e) = &result {
        host::debug(&format!("error: {e:#}"));
    }
    result
}

fn run() -> Result<()> {
    let mut args = std::env::args().skip(1);
    let cmd = args.next().context("expected a subcommand")?;
    if cmd == "list" {
        for e in registry::list()? {
            println!("{}", serde_json::to_string(&e)?);
        }
        return Ok(());
    }
    let mut name = None;
    let mut cols = None;
    let mut rows = None;
    let mut rest = Vec::new();
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--name" => name = Some(args.next().context("missing name")?),
            "--cols" => cols = Some(args.next().context("missing cols")?.parse()?),
            "--rows" => rows = Some(args.next().context("missing rows")?.parse()?),
            "--" => {
                rest.extend(args);
                break;
            }
            _ => rest.push(arg),
        }
    }
    let name = name.context("missing --name")?;
    if cmd == "start" {
        let size = PtySize {
            cols: cols.context("missing --cols")?,
            rows: rows.context("missing --rows")?,
            pixel_width: 0,
            pixel_height: 0,
        };
        if size.cols == 0 || size.rows == 0 {
            bail!("dimensions must be positive");
        }
        let mut it = rest.into_iter();
        let mut command = CommandBuilder::new(it.next().context("missing command")?);
        command.args(it);
        // winhost starts us in the project directory; ConPTY otherwise defaults to USERPROFILE.
        #[cfg(windows)]
        command.cwd(std::env::current_dir()?);
        return host::run(name, size, command);
    }
    if cmd == "attach" {
        return client::attach(&name);
    }
    let req = match cmd.as_str() {
        "send-keys" => json!({"cmd":"send_keys","keys":rest.first().context("missing text")?}),
        "capture" => json!({"cmd":"capture"}),
        "info" => json!({"cmd":"info"}),
        "kill" => json!({"cmd":"kill"}),
        "set-option" => {
            json!({"cmd":"set_option","key":rest.first().context("missing key")?,"value":rest.get(1).context("missing value")?})
        }
        "set-title" => json!({"cmd":"set_title","title":rest.first().context("missing title")?}),
        "get-option" => json!({"cmd":"get_option","key":rest.first().context("missing key")?}),
        _ => bail!("unknown subcommand: {cmd}"),
    };
    println!("{}", client::request(&name, req)?);
    Ok(())
}
