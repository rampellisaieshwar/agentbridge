"""Hidden input that still shows progress: one * per character typed (getpass shows nothing,
so people cannot tell whether their PIN is being typed). Backspace works; Ctrl-C cancels.
Falls back to getpass when stdin is not a terminal."""
import os
import sys


def ask(prompt, mask="*"):
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        import getpass
        return getpass.getpass(prompt)
    sys.stdout.write(prompt)
    sys.stdout.flush()
    if sys.platform == "win32":
        return _read_windows(mask)
    return _read_posix(mask)


NEWLINE = "\r\n"  # raw mode: a bare \n moves down without going back to the left edge


def _echo(text):
    sys.stdout.write(text)
    sys.stdout.flush()


def _edit(chars, ch, mask):
    """Apply one typed character. Returns True when the line is finished."""
    if ch in ("\r", "\n"):
        _echo(NEWLINE)
        return True
    if ch == "\x03":  # Ctrl-C
        _echo(NEWLINE)
        raise KeyboardInterrupt
    if ch == "\x04" and not chars:  # Ctrl-D on an empty line
        _echo(NEWLINE)
        raise EOFError
    if ch in ("\x7f", "\b"):
        if chars:
            chars.pop()
            _echo("\b \b")
    elif ch == "\x15":  # Ctrl-U: clear the line
        _echo("\b \b" * len(chars))
        chars.clear()
    elif ch >= " ":
        chars.append(ch)
        _echo(mask)
    return False


def _read_posix(mask):
    import termios
    import tty
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    chars = []
    try:
        tty.setraw(fd)
        while True:
            data = os.read(fd, 32).decode("utf-8", "ignore")
            if not data:
                raise EOFError
            for ch in data:
                if _edit(chars, ch, mask):
                    return "".join(chars)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def _read_windows(mask):
    import msvcrt
    chars = []
    while True:
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):  # arrow and function keys: two codes, ignore both
            msvcrt.getwch()
            continue
        if _edit(chars, ch, mask):
            return "".join(chars)
