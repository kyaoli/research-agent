"""Run legacy offline behavior checks with a private account and an explicit local store."""
import httpx

from apps.api.stage1 import create_stage1_app
from apps.api.task_store import TaskStore


def fixture_owner(store):
    with store.connection() as db:
        row = db.execute("SELECT id FROM users WHERE username=?", ("offline-reader",)).fetchone()
    if row:
        return row["id"]
    return store.register_user("offline-reader", "offline-fixture-password")["id"]


def private_base(library, name):
    owner_id = fixture_owner(TaskStore(library.data_dir))
    return library.create_knowledge_base(name, owner_id=owner_id)


def offline_app(library, **kwargs):
    store = TaskStore(library.data_dir)
    app = create_stage1_app(library, store=store, **kwargs)
    app.state.fixture_session = store.issue_session(fixture_owner(store))
    return app


def connect(app, base_url="http://testserver"):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=base_url,
        headers={"Authorization": f"Bearer {app.state.fixture_session}"},
    )
