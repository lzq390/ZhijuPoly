"""Share overlapping schema probes on the same service repository and event loop."""
import asyncio

from app.auth.context import database_settings


_pending = {}


async def read_schema_ready(request, repository):
    checker = repository.schema_ready
    if request.method != "GET":
        return bool(await asyncio.to_thread(checker))
    # These two schema probes connect as the service role and only read catalog
    # metadata. Never put owner-specific results or admission decisions here.
    loop = asyncio.get_running_loop()
    key = (loop, id(request.app), id(repository), id(database_settings()))

    async def probe():
        try:
            return bool(await asyncio.to_thread(checker))
        finally:
            _pending.pop(key, None)

    task = _pending.get(key)
    if task is None:
        # No await between lookup and insertion; this key belongs to this loop.
        task = loop.create_task(probe())
        _pending[key] = task
        # A probe can fail after its last HTTP waiter disconnected.
        task.add_done_callback(lambda finished: None if finished.cancelled() else finished.exception())
    return await asyncio.shield(task)
