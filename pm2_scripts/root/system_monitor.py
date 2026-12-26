from __future__ import annotations

import asyncio
import contextlib
import datetime
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

import httpx
import psutil
from dotenv import find_dotenv, load_dotenv

if __name__ == "__main__":
    from __base__ import *

from lib.errors import PluginError
from lib.plugin import IntervalPlugin
from lib.plugin.interval import IntervalConfigLoader, IntervalConfigT
from lib.utils import log_function_call

if TYPE_CHECKING:
    from typing import TextIO, TypedDict

    from lib.types import WebhookPayload

    _ReadT = TypeVar("_ReadT", bound=str | int | float)

    class _ProcessT(TypedDict):
        pid: int
        name: str
        cpu_percent: float | None


def sizeof_fmt(num: float, suffix: str = "B"):
    for unit in ("", "Ki", "Mi", "Gi", "Ti", "Pi", "Ei", "Zi"):
        if abs(num) < 1024.0:
            return f"{num:3.1f}{unit}{suffix}"
        num /= 1024.0
    return f"{num:.1f}Yi{suffix}"


class SystemMonitorPlugin(IntervalPlugin):
    BATT_PATH = "/sys/class/power_supply/battery"
    STATE_FILE = Path(__file__).resolve().parent / ".system_monitor_message_id"
    interval = 10

    if TYPE_CHECKING:
        _first_run: bool
        _file_cache: dict[str, TextIO]
        _state_file: Path

    def __init__(self, config: IntervalConfigLoader[IntervalConfigT], state_file: Path | None = None) -> None:
        try:
            os.lstat("/proc/stat")
        except PermissionError:
            raise PluginError("Permission denied to access /proc/stat. Please run as root.") from None

        super().__init__(config)

        self._file_cache = {}
        self._state_file = state_file if state_file is not None else self.STATE_FILE
        saved_message_id = self._load_message_id()
        if self.notifier is not None and saved_message_id:
            self.notifier.message_id = saved_message_id
            self._first_run = False
        else:
            self._first_run = True

    def _load_message_id(self) -> str | None:
        try:
            if not self._state_file.exists():
                return None
            value = self._state_file.read_text(encoding="utf-8").strip()
            return value or None
        except OSError as exc:
            self.logger.warning("failed to read state file %s: %s", self._state_file, exc)
            return None

    def _save_message_id(self, message_id: str | None) -> None:
        try:
            if message_id:
                self._state_file.write_text(message_id, encoding="utf-8")
            elif self._state_file.exists():
                self._state_file.unlink()
        except OSError as exc:
            self.logger.warning("failed to update state file %s: %s", self._state_file, exc)

    async def _publish_payload(self, payload: WebhookPayload) -> None:
        if self.notifier is None:
            return

        if self._first_run or not self.notifier.message_id:
            try:
                await self.notifier.send_webhook(payload=payload, wait=True)
            except (httpx.HTTPError, TimeoutError) as exc:
                self.logger.warning("failed to send system monitor message: %s", str(exc) or type(exc).__name__)
                return

            if self.notifier.message_id:
                self._save_message_id(self.notifier.message_id)
                self._first_run = False
            return

        try:
            await self.notifier.edit_webhook(payload=payload)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                self.logger.warning("tracked discord message %s missing, resetting state", self.notifier.message_id)
                self.notifier.message_id = None
                self._save_message_id(None)
                self._first_run = True
                return
            self.logger.warning(
                "failed to edit system monitor message (status %s): %s",
                exc.response.status_code,
                str(exc) or type(exc).__name__,
            )
        except (httpx.RequestError, TimeoutError) as exc:
            self.logger.warning("failed to edit system monitor message: %s", str(exc) or type(exc).__name__)

    def get_uptime(self) -> str:
        return str(
            datetime.timedelta(
                seconds=(datetime.datetime.now() - datetime.datetime.fromtimestamp(psutil.boot_time())).seconds
            )
        )

    def get_top_processes(self) -> list[_ProcessT]:
        processes: list[_ProcessT] = []
        for p in psutil.process_iter(["pid", "name", "cpu_percent"]):
            with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                processes.append(p.info)  # type: ignore
        processes.sort(key=lambda x: x.get("cpu_percent") or 0.0, reverse=True)
        return processes[:5]

    def __read_file(self, file_name: str, _type: type[_ReadT] = str) -> _ReadT | None:
        try:
            if file_name not in self._file_cache:
                self._file_cache[file_name] = (Path(self.BATT_PATH) / file_name).open()
            file = self._file_cache[file_name]
            file.seek(0)
            value = file.read().strip()
            if not value:
                return None
            return _type(value)

        except FileNotFoundError:
            pass
        except PermissionError:
            self.logger.warning(f"Permission denied to read {file_name} in {self.BATT_PATH}")
        except Exception as e:
            self.logger.error(f"Error reading {file_name} in {self.BATT_PATH}: {e}")

        return None

    def __to_unit(
        self,
        c: int,
        file_name: str,
        _type: type[_ReadT] = str,
        *,
        decimal: int = 1,
    ) -> str:
        r = self.__read_file(file_name, _type)
        if r is None:
            return "Unknown"
        return f"{float(r) / c:.{decimal}f}"

    def get_battery_info(self) -> dict[str, Any]:
        if not Path(self.BATT_PATH).exists():
            return {}

        return {
            "Capacity": self.__read_file("capacity", float),
            "Health": self.__read_file("health"),
            "Current": self.__to_unit(1000, "current_now", int),
            "Status": self.__read_file("status"),
            "Temperature": self.__to_unit(10, "temp", int),
            "Voltage": self.__to_unit(1000000, "voltage_now", int, decimal=2),
        }

    def _collect_stats(self) -> dict[str, Any]:
        return {
            "cpu_percent": psutil.cpu_percent(),
            "memory": psutil.virtual_memory(),
            "swap": psutil.swap_memory(),
            "disk": psutil.disk_usage("/mnt/installer/0/emulated"),
            "top_processes": self.get_top_processes(),
            "battery_info": self.get_battery_info(),
            "uptime": self.get_uptime(),
        }

    @log_function_call
    async def start(self) -> None:
        stats = await asyncio.to_thread(self._collect_stats)

        memory = stats["memory"]
        swap = stats["swap"]
        disk = stats["disk"]

        payload: WebhookPayload = {
            "embeds": [
                {
                    "title": f"Last update: <t:{int(datetime.datetime.now(datetime.UTC).timestamp())}:R>",
                    "fields": [
                        {
                            "name": "CPU Usage",
                            "value": f"{stats['cpu_percent']}%",
                            "inline": True,
                        },
                        {
                            "name": "Memory Usage",
                            "value": f"{memory.percent}%\n{sizeof_fmt(memory.used)} / {sizeof_fmt(memory.total)}",
                            "inline": True,
                        },
                        {
                            "name": "Swap Usage",
                            "value": f"{swap.percent}%\n{sizeof_fmt(swap.used)} / {sizeof_fmt(swap.total)}",
                            "inline": True,
                        },
                        {
                            "name": "Disk Usage",
                            "value": f"{disk.percent}%\n{sizeof_fmt(disk.used)} / {sizeof_fmt(disk.total)}",
                            "inline": False,
                        },
                        {
                            "name": "Top Processes",
                            "value": "\n".join(
                                f"{p['name']} ({p['pid']}): {p['cpu_percent'] or 0.0}%" for p in stats["top_processes"]
                            ),
                            "inline": False,
                        },
                    ],
                    "footer": {
                        "text": f"Uptime: {stats['uptime']}",
                    },
                },
                {
                    "title": "Battery Info",
                    "fields": [
                        {
                            "name": k,
                            "value": str(v),
                            "inline": True,
                        }
                        for k, v in stats["battery_info"].items()
                    ],
                },
            ],
        }

        await self._publish_payload(payload)

    @log_function_call
    def on_stop(self) -> None:
        for file in self._file_cache.values():
            try:
                file.close()
            except Exception as e:
                self.logger.error("error closing file: %s", e)
        self._file_cache.clear()
        return super().on_stop()


class SystemMonitorConfig(IntervalConfigLoader[IntervalConfigT]):
    def __init__(self) -> None:
        load_dotenv(find_dotenv(".env.system_monitor", usecwd=True))
        super().__init__()

    def get_defaults(self) -> IntervalConfigT:
        defaults = super().get_defaults()
        defaults.update(
            {
                "NAME": "SystemMonitor",
            }
        )
        return defaults


if __name__ == "__main__":
    from lib._runner import main

    config = SystemMonitorConfig()
    plugin = SystemMonitorPlugin(config)
    asyncio.run(main(plugin))
