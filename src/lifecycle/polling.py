"""Bounded polling."""
import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar

T = TypeVar("T")


async def poll(
    read: Callable[[], Awaitable[T]], done: Callable[[T], bool], *, timeout: float, interval: float
) -> T:
    """Call `read` until `done` accepts the value. Raises TimeoutError after `timeout` seconds."""
    deadline = time.monotonic() + timeout
    while True:
        value = await read()
        if done(value):
            return value
        if time.monotonic() + interval > deadline:
            raise TimeoutError(f"Condition not met within {timeout:.0f}s")
        await asyncio.sleep(interval)
