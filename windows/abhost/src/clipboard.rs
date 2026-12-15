//! Put text on the system clipboard (Windows). Used for agents that don't select text themselves
//! (codex, agy): abhost has the mouse for the bar, so the terminal can't select for them.

/// Copy `text`; false when the clipboard could not be opened (another program holds it).
#[cfg(windows)]
pub fn copy(text: &str) -> bool {
    use windows_sys::Win32::System::DataExchange::{
        CloseClipboard, EmptyClipboard, OpenClipboard, SetClipboardData,
    };
    use windows_sys::Win32::System::Memory::{
        GlobalAlloc, GlobalLock, GlobalUnlock, GMEM_MOVEABLE,
    };
    const CF_UNICODETEXT: u32 = 13;
    let wide: Vec<u16> = text
        .replace("\r\n", "\n")
        .replace('\n', "\r\n")
        .encode_utf16()
        .chain(Some(0))
        .collect();
    // SAFETY: the standard clipboard sequence; the memory handed to SetClipboardData belongs to
    // the clipboard afterwards, and it is written only while locked.
    unsafe {
        if OpenClipboard(std::ptr::null_mut()) == 0 {
            return false;
        }
        EmptyClipboard();
        let memory = GlobalAlloc(GMEM_MOVEABLE, wide.len() * 2);
        let target = GlobalLock(memory) as *mut u16;
        let ok = !target.is_null() && {
            std::ptr::copy_nonoverlapping(wide.as_ptr(), target, wide.len());
            GlobalUnlock(memory);
            !SetClipboardData(CF_UNICODETEXT, memory).is_null()
        };
        CloseClipboard();
        ok
    }
}

/// Elsewhere abhost only runs in tests: nothing to copy to.
#[cfg(not(windows))]
pub fn copy(_text: &str) -> bool {
    false
}
