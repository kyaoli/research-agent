"""Redis carries wakeups only. PostgreSQL owns every event and sequence number."""

import asyncio
import time
from collections import defaultdict
from contextlib import contextmanager

from redis import asyncio as aioredis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from research_core.shared_cache import redis_client

from apps.observability import SSE_CONNECTIONS


class EventNotifications:
    def __init__(self, url: str | None, namespace: str):
        self.channel = f"ra:v2:events:{namespace}"
        self.url = url
        self.publisher = redis_client(url) if url else None
        self.retry_at = 0.0
        self.subscribed = False
        self.waiters = defaultdict(set)

    def publish(self, task_id: str) -> None:
        if self.publisher is None or time.monotonic() < self.retry_at:
            return
        try:
            self.publisher.publish(self.channel, task_id)
        except (RedisError, OSError):
            self.retry_at = time.monotonic() + 0.5

    @contextmanager
    def watch(self, task_id: str):
        event = asyncio.Event()
        listeners = self.waiters[task_id]
        listeners.add(event)
        SSE_CONNECTIONS.inc()
        try:
            yield event
        finally:
            SSE_CONNECTIONS.dec()
            listeners.remove(event)
            if not listeners:
                del self.waiters[task_id]

    def _wake_all(self):
        for listeners in self.waiters.values():
            for event in listeners:
                event.reason = "reconnect"
                event.set()

    async def listen(self):
        # One Redis subscription per API process, shared by all its SSE clients.
        async with aioredis.Redis.from_url(
            self.url, socket_connect_timeout=.2, socket_timeout=2,
            retry=Retry(NoBackoff(), 0), decode_responses=True,
        ) as client:
            while True:
                try:
                    async with client.pubsub() as subscription:
                        await subscription.subscribe(self.channel)
                        while True:
                            message = await subscription.get_message(timeout=5)
                            if message is None:
                                await subscription.ping()
                                message = await subscription.get_message(timeout=.3)
                                if message is None:
                                    raise RedisError("No subscription heartbeat")

                            if message["type"] == "subscribe":
                                self.subscribed = True
                                self._wake_all()
                            elif message["type"] == "message":
                                for event in self.waiters.get(message["data"], ()):
                                    event.reason = "notification"
                                    event.set()
                except (RedisError, OSError):
                    pass
                finally:
                    self.subscribed = False
                    self._wake_all()
                await asyncio.sleep(.5)

    async def wait(self, event, heartbeat_in):
        # A publisher can die between COMMIT and PUBLISH even with Redis up.
        delay = 5 if self.subscribed else .25
        try:
            await asyncio.wait_for(event.wait(), min(delay, max(0, heartbeat_in)))
        except TimeoutError:
            return "poll"
        return event.reason

    def close(self):
        if self.publisher is not None:
            self.publisher.close()
