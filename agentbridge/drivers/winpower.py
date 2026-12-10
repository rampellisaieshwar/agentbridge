"""Keep the Windows system awake on the thread owning the power request."""
import ctypes
import threading

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


class SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                ("BatteryLifeTime", ctypes.c_uint32), ("BatteryFullLifeTime", ctypes.c_uint32)]


def _update(kernel, mode):
    status = SYSTEM_POWER_STATUS()
    on_ac = bool(kernel.GetSystemPowerStatus(ctypes.byref(status))) and status.ACLineStatus == 1
    kernel.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if mode == "always" or on_ac else 0))


def _worker(mode):
    kernel = ctypes.windll.kernel32
    while True:
        _update(kernel, mode)
        threading.Event().wait(60)


def keep_awake(mode):
    if mode in ("always", "charger"):
        threading.Thread(target=_worker, args=(mode,), daemon=True).start()
