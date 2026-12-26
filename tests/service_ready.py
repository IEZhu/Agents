"""Wait for the daemon of a test to load its runtime."""
from __future__ import annotations

import asyncio
import time

#: Loading the stand-in runtime takes milliseconds, and over two seconds on a Windows runner that runs
#: four test processes. The wait ends with the start, so a long limit costs only a start that hangs.
READY_WITHIN = 60.0


async def service_ready(service) -> None:
    """Returns once ``service`` has left ``starting``, or after ``READY_WITHIN`` seconds, and the caller
    then finds the state it is in."""
    deadline = time.monotonic() + READY_WITHIN
    while service.state == "starting" and time.monotonic() < deadline:
        await asyncio.sleep(.01)
