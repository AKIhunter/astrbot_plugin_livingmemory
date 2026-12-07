"""Synthetic A/B replay through the 2.15.2 memory engine; no network providers."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from astrbot_plugin_livingmemory.core.managers.memory_engine import MemoryEngine
from astrbot_plugin_livingmemory.core.recall_audience import Audience
from tests.test_memory_engine import _FakeFaissDB

A = "test:GroupMessage:A"
B = "test:GroupMessage:B"
DM = "test:FriendMessage:U"
SCOPE = "livingmemory:user:test:U"


@pytest.mark.asyncio
@pytest.mark.parametrize("real_host", [False, True], ids=["host-double", "real-faiss"])
async def test_replay(tmp_path, monkeypatch, real_host):
    observed = []

    async def rerank(query, documents):
        observed.extend(documents)
        return [
            SimpleNamespace(index=i, relevance_score=1) for i in range(len(documents))
        ]

    fake = _FakeFaissDB()
    db_path = str(tmp_path / "trial.db")
    store = fake
    if real_host:
        from tests.integration.test_real_db_end_to_end import (
            FaissVecDB,
            _DeterministicEmbeddingProvider,
        )

        if not hasattr(FaissVecDB, "initialize"):
            pytest.skip("requires the real AstrBot and FAISS")
        store = FaissVecDB(
            doc_store_path=db_path,
            index_store_path=str(tmp_path / "trial.index"),
            embedding_provider=_DeterministicEmbeddingProvider(),
        )
        await store.initialize()
    engine = MemoryEngine(
        db_path=db_path,
        faiss_db=store,
        config={
            "atom_enabled": False,
            "graph_memory_enabled": False,
            "search_cache_enabled": True,
            "recent_memory_count": 2,
            "rerank_enabled": True,
        },
        rerank_provider_resolver=lambda: SimpleNamespace(rerank=rerank),
    )
    await engine.initialize()

    async def seed(label, src, level, importance, **kw):
        meta = dict(
            source_session_id=src, privacy_level=level, audience_bot_id="bot", **kw
        )
        did = await engine.add_memory("orchard " + label, SCOPE, "p", importance, meta)
        if real_host:
            return did
        # The lightweight host double stores vectors in RAM. Mirror the host's
        # document table so BM25, recent and policy use real SQLite rows.
        row = fake.docs[did]
        await engine.db_connection.execute(
            "INSERT INTO documents(id,doc_id,text,metadata,created_at,updated_at) "
            "VALUES(?,?,?,?,datetime('now'),datetime('now'))",
            (did, row["doc_id"], row["text"], json.dumps(row["metadata"])),
        )
        await engine.db_connection.commit()
        return did

    async def search(umo, k=8, query="orchard"):
        return await engine.search_memories(
            query, k, SCOPE, "p", audience=Audience(umo, "bot", "U")
        )

    try:
        a = await seed("A", A, "public", 0.55, allowed_audiences=[B])
        b = await seed("B", B, "ordinary", 0.5, allowed_audiences=[A])
        secret = await seed("SECRET", DM, "private", 0.99)
        grant = await seed(
            "FACT", DM, "ordinary", 0.45, shareable_fact=True, allowed_audiences=[B]
        )
        await seed("RAW", DM, "public", 0.95, allowed_audiences=[B])
        await seed("UNKNOWN", B, "unknown", 0.95)
        await seed("LOCAL-SECRET", B, "private", 0.95)
        await seed(
            "ROLE-A", A, "public", 0.95, subject_group_id="A", allowed_audiences=[B]
        )
        before = [r.doc_id for r in await search(B)]
        assert before[0] == secret
        engine.config["audience_trial"] = True
        observed.clear()
        after = [r.doc_id for r in await search(B)]
        assert after == [b, a, grant]
        assert set(observed) == {"orchard A", "orchard B", "orchard FACT"}
        print("same B query, before:", before, "after:", after)
        count = len(observed)
        assert [r.doc_id for r in await search(B)] == after and len(observed) == count
        in_a = [r.doc_id for r in await search(A)]
        assert a in in_a and grant not in in_a and in_a.index(a) < in_a.index(b)
        assert secret in [r.doc_id for r in await search(DM)]
        assert not await engine.search_memories("orchard", session_id=SCOPE)
        # Revoke without restarting the engine or clearing its warm cache.
        await engine.db_connection.execute(
            "UPDATE documents SET metadata=json_set(metadata,'$.allowed_audiences',json('[]')) WHERE id=?",
            (grant,),
        )
        await engine.db_connection.commit()
        assert [r.doc_id for r in await search(B)] == [b, a]
        monkeypatch.setattr(
            engine.hybrid_retriever, "search", AsyncMock(return_value=[])
        )
        filler = await search(B, query="missing")
        assert [r.doc_id for r in filler] == [b, a]
        assert all("recent_memory" in r.score_breakdown for r in filler)
    finally:
        await engine.close()
        if real_host:
            await store.close()


@pytest.mark.parametrize(
    ("target", "bot", "sender", "meta", "expected"),
    [
        (B, "bot", "U", {"source_session_id": B}, 0.06),
        (B, "bot", "U", {"source_session_id": A, "allowed_audiences": [B]}, -0.10),
        (B, "bot", "U", {"source_session_id": A}, None),
        (B, "other", "U", {"source_session_id": B}, None),
        (B, "bot", "U", {"source_session_id": "other:GroupMessage:B"}, None),
        (B, "bot", "U", {"source_session_id": B, "visibility": "private"}, None),
        (DM, "bot", "other", {"source_session_id": DM}, None),
        (
            B,
            "bot",
            "U",
            {"source_session_id": DM, "shareable_fact": True, "allowed_audiences": B},
            None,
        ),
    ],
)
def test_boundaries(target, bot, sender, meta, expected):
    assert (
        Audience(target, bot, sender).adjustment(
            {"privacy_level": "ordinary", "audience_bot_id": "bot", **meta}
        )
        == expected
    )


@pytest.mark.asyncio
async def test_group_prompt_uses_event_audience(tmp_path, monkeypatch):
    from tests.test_plugin_blackbox import CONFIG, _Event, _boot_plugin
    from astrbot_plugin_livingmemory.core.memory_scope import (
        resolve_event_memory_access,
        adapter_access,
    )

    config = {
        **CONFIG,
        "filtering_settings": {"memory_scope_mode": "user"},
        "recall_engine": {**CONFIG["recall_engine"], "audience_trial": True},
    }
    plugin, _ = await _boot_plugin(monkeypatch, tmp_path, config)
    try:
        event = _Event(umo=B, group_id="B")
        access = await resolve_event_memory_access(
            plugin.config_manager, plugin.context, event
        )
        engine = plugin.initializer.memory_engine
        for source, content, level in [
            (B, "jasmine tea GREEN", "ordinary"),
            (DM, "jasmine tea SECRET", "private"),
        ]:
            with adapter_access(plugin.config_manager, event, write=True):
                await engine.add_memory(
                    content,
                    access.scope,
                    access.persona_id,
                    metadata={"source_session_id": source, "privacy_level": level},
                )
        request = SimpleNamespace(prompt="jasmine tea", extra_user_content_parts=[])
        await plugin.handle_memory_recall(event, request)
        text = "".join(p.text for p in request.extra_user_content_parts)
        assert "GREEN" in text and "SECRET" not in text
    finally:
        await plugin.terminate()
