from hashlib import sha256

from .engine import (bounded, continuation_stamp, evaluate, latest_records,
                     manual_snapshot, principal)

__all__ = ["apply", "remember", "withdraw", "manual_snapshot"]


def _turn_id(actor, branch, turn_ref, revision):
    # The identifier is deterministic for one saved answer slot (same operator,
    # branch, question serial and policy generation). Retrying the same save
    # therefore never mints a second continuation identifier.
    material = f"{actor!r}:{branch!r}:{turn_ref!r}:{revision}".encode()
    return "CL-turn-" + sha256(material).hexdigest()[:24]


def remember(payload, records, policy, context):
    turn_ref = bounded(payload.get("turn_ref"), "问题流水号", 100)
    branch = bounded(payload.get("branch"), "直营网点", 50)
    actor = principal(context)
    revision = context.get("revision", 0) if isinstance(context, dict) else 0
    turn_id = _turn_id(actor, branch, turn_ref, revision)

    existing = latest_records(records).get(turn_id)
    if existing is not None and existing.get("kind") == "turn":
        manual_id = existing.get("manual")
        stamp = continuation_stamp(records, policy, context, actor, branch, manual_id)
        stored = existing.get("binding", existing.get("snapshot"))
        # A retry of the same saved answer against the same cited page and
        # access version reads back the original identifier and emits no
        # duplicate continuation record.
        if stamp is not None and stored == stamp:
            return {"response": {"turn_id": turn_id, "manual": manual_id}}

    citations = evaluate(payload, records, policy, context)
    if not citations["items"]:
        raise ValueError("只有当前有依据的回答可以成为会话上下文")
    cited = citations["items"][0]
    manual_id = cited["id"]
    stamp = continuation_stamp(records, policy, context, actor, branch, manual_id)
    if stamp is None:
        raise ValueError("引用页当前不存在或无权查阅，无法保存会话上下文")
    turn = {
        "id": turn_id,
        "kind": "turn",
        "actor": actor,
        "branch": branch,
        # Scoped binding: only the cited printed page and the access
        # qualification are pinned; side pages may change edition freely.
        "binding": stamp,
        "snapshot": stamp,
        "manual": manual_id,
        # Preserve the exact quoted evidence of the saved answer.
        "citation": {field: cited[field] for field in
                     ("id", "title", "section", "page", "edition", "text")},
    }
    return {"changes": [turn], "response": {"turn_id": turn_id, "manual": turn["manual"]}}


def withdraw(payload, records, policy, context):
    if context.get("role") not in {"editor", "publisher"}:
        raise ValueError("撤页需要手册编辑权限")
    manual = bounded(payload.get("manual"), "手册编号", 100)
    row = latest_records(records).get(manual)
    if not row or row.get("kind") != "manual":
        raise ValueError("待撤旧页不存在")
    return {"changes": [{**row, "withdrawn": True}], "response": {"withdrawn": manual}}


def apply(command, payload, records, policy, context):
    if command == "remember_answer":
        return remember(payload, records, policy, context)
    if command == "withdraw_manual":
        return withdraw(payload, records, policy, context)
    raise ValueError("未知手册操作")
