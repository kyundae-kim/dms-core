from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable


async def complete_on_cancel[T](
    operation: Awaitable[T],
    *,
    discard: Callable[[T], Awaitable[None]] | None = None,
) -> T:
    """Finish in-flight work and release any unreturned resource on cancellation."""
    task = asyncio.ensure_future(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError as cancellation:

        async def finish() -> None:
            result = await task
            if discard is not None:
                await discard(result)

        completion = asyncio.create_task(finish())
        while True:
            try:
                await asyncio.shield(completion)
            except asyncio.CancelledError:
                if not completion.cancelled():
                    continue
            except Exception as exc:  # noqa: BLE001 - preserve caller cancellation
                cancellation.add_note(f"Work pending on cancellation failed: {exc!r}")
            break
        raise
