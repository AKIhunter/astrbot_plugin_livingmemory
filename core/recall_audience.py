"""Audience policy for the opt-in 2.15.2 document-recall experiment."""

import hashlib
import json
from contextvars import ContextVar
from dataclasses import dataclass

from .memory_scope import memory_scope_sql


@dataclass(frozen=True)
class Audience:
    umo: str
    bot: str
    sender: str

    @classmethod
    def from_event(cls, event):
        def value(name):
            fn = getattr(event, name, None)
            return str(fn() or "") if callable(fn) else ""

        return cls(
            str(event.unified_msg_origin), value("get_self_id"), value("get_sender_id")
        )

    def adjustment(self, meta):
        scene = self.umo.split(":")
        origin = str(meta.get("source_session_id") or "").split(":")
        if (
            not self.bot
            or not self.sender
            or len(scene) != 3
            or len(origin) != 3
            or not scene[2]
            or not origin[2]
            or origin[0] != scene[0]
            or meta.get("audience_bot_id") != self.bot
        ):
            return None
        if scene[1] not in ("GroupMessage", "FriendMessage") or origin[1] not in (
            "GroupMessage",
            "FriendMessage",
        ):
            return None
        level = meta.get("privacy_level")
        same = self.umo == meta.get("source_session_id")
        if scene[1] == "FriendMessage":
            return 0.06 if same and scene[2] == self.sender else None
        if level not in ("public", "ordinary") or meta.get("visibility") == "private":
            return None
        if meta.get("subject_group_id") not in (None, "", scene[2]):
            return None
        if same:
            return 0.06
        grants = meta.get("allowed_audiences")
        if not isinstance(grants, list) or self.umo not in grants:
            return None
        if origin[1] == "FriendMessage" and not (
            meta.get("shareable_fact") is True and origin[2] == self.sender
        ):
            return None
        return -0.04 if level == "public" else -0.10


@dataclass
class Eligible:
    audience: Audience
    scores: dict
    ids_json: str
    revision: str


eligible = ContextVar("lm_recall_eligible", default=None)


async def load_eligible(db, audience, scopes, persona):
    # Experimental path: consult canonical metadata even on cache hits so a
    # revoked grant cannot survive its TTL. Only metadata, never message text.
    where, params = memory_scope_sql("json_extract(metadata,'$.session_id')", scopes)
    if not where or db is None:
        return Eligible(audience, {}, "[]", "")
    if persona is not None:
        where += " AND json_extract(metadata,'$.persona_id')=?"
        params = [*params, persona]
    scores = {}
    async with db.execute(
        "SELECT id,metadata FROM documents WHERE " + where + " ORDER BY id", params
    ) as cur:
        async for row in cur:
            meta = json.loads(row["metadata"])
            score = audience.adjustment(meta)
            if (
                score is not None
                and not meta.get("atom_types")
                and not meta.get("superseded_by")
                and meta.get("status", "active") == "active"
            ):
                scores[int(row["id"])] = score
    revision = hashlib.sha256(json.dumps(scores).encode()).hexdigest()
    return Eligible(audience, scores, json.dumps(list(scores)), revision)
