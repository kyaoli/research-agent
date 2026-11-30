"""Serialize short cross-store mutations across processes sharing the index directory."""

import asyncio
import fcntl


class MutationLock:
    def __init__(self, path):
        self.path = path
        self.local = asyncio.Lock()

    async def __aenter__(self):
        await self.local.acquire()
        try:
            self.file = self.path.open("a")
            while True:
                try:
                    fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return self
                except BlockingIOError:
                    await asyncio.sleep(.02)
        except BaseException:
            if getattr(self, "file", None):
                self.file.close()
            self.local.release()
            raise

    async def __aexit__(self, *exc):
        self.file.close()
        self.local.release()
