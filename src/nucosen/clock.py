"""
Copyright 2022 NUCOSen運営会議

This file is part of NUCOSen Broadcast.

NUCOSen Broadcast is free software: you can redistribute it and/or modify
it under the terms of the GNU Affero General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

NUCOSen Broadcast is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU Affero General Public License for more details.

You should have received a copy of the GNU Affero General Public License
along with NUCOSen Broadcast.  If not, see <https://www.gnu.org/licenses/>.
"""

import threading
from datetime import datetime, timezone

_shutdown_event = threading.Event()


def request_shutdown() -> None:
    _shutdown_event.set()


def is_shutdown_requested() -> bool:
    return _shutdown_event.is_set()


def reset_shutdown() -> None:
    _shutdown_event.clear()


def waitUntil(limit: datetime):
    if _shutdown_event.is_set():
        raise SystemExit(0)
    timeDelta = limit - datetime.now(timezone.utc)
    deltaSeconds = timeDelta.total_seconds()
    if deltaSeconds > 0:
        if _shutdown_event.wait(timeout=deltaSeconds):
            raise SystemExit(0)
    elif _shutdown_event.is_set():
        raise SystemExit(0)
