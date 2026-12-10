use anyhow::{Context, Result};
use portable_pty::{Child, CommandBuilder, SlavePty};

type PtyChild = Box<dyn Child + Send + Sync>;

#[cfg(unix)]
pub struct ProcessGroup(libc::pid_t);

#[cfg(unix)]
impl Drop for ProcessGroup {
    fn drop(&mut self) {
        if unsafe { libc::kill(-self.0, libc::SIGKILL) } == -1 {
            let err = std::io::Error::last_os_error();
            if err.raw_os_error() != Some(libc::ESRCH) {
                crate::host::debug(&format!("kill process group {}: {err}", self.0));
            }
        }
    }
}

#[cfg(unix)]
pub fn spawn(slave: &dyn SlavePty, command: CommandBuilder) -> Result<(PtyChild, ProcessGroup)> {
    // portable-pty calls setsid before exec, so the child PID is also its PGID.
    let child = slave.spawn_command(command)?;
    let pid = child.process_id().context("PTY child has no PID")?;
    Ok((child, ProcessGroup(pid.try_into()?)))
}

#[cfg(windows)]
pub fn spawn(
    slave: &dyn SlavePty,
    command: CommandBuilder,
) -> Result<(PtyChild, std::os::windows::io::OwnedHandle)> {
    use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
    use windows_sys::Win32::System::JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
        SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    };

    // An unnamed, non-inheritable job: abhost owns the only handle.
    let handle = unsafe { CreateJobObjectW(std::ptr::null(), std::ptr::null()) };
    if handle.is_null() {
        return Err(std::io::Error::last_os_error()).context("create session job");
    }
    let job = unsafe { OwnedHandle::from_raw_handle(handle) };
    let mut limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
    limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
    if unsafe {
        SetInformationJobObject(
            job.as_raw_handle(),
            JobObjectExtendedLimitInformation,
            (&limits as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
            std::mem::size_of_val(&limits) as u32,
        )
    } == 0
    {
        return Err(std::io::Error::last_os_error()).context("configure session job");
    }

    let mut child = slave.spawn_command(command)?;
    let assigned = child
        .as_raw_handle()
        .context("PTY child has no process handle")
        .and_then(|process| {
            if unsafe { AssignProcessToJobObject(job.as_raw_handle(), process) } == 0 {
                return Err(std::io::Error::last_os_error())
                    .context("assign PTY child to session job");
            }
            Ok(())
        });
    if let Err(err) = assigned {
        child.kill().context("kill unassigned PTY child")?;
        child.wait()?;
        return Err(err);
    }
    Ok((child, job))
}
