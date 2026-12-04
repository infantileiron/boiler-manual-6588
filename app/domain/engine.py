import re
from hashlib import sha256
import json
import unicodedata


PHRASES = {"集毛盒": "绒屑盒", "洗衣液": "洗涤剂", "滤网": "过滤网"}
FOLLOWUPS = ("该页", "这一步", "上面", "那里", "该处", "这一项")
ASCII = re.compile(r"[a-z0-9]{2,}")
CJK = re.compile(r"[\u3400-\u9fff]+")


def bounded(value, label, maximum):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"{label}长度须为 1–{maximum} 字")
    return value.strip()


def principal(context):
    return bounded(context.get("actor", "demo-viewer"), "操作人", 100)


def normalize(text):
    output = unicodedata.normalize("NFKC", text).casefold()
    for raw, normalized in PHRASES.items():
        output = output.replace(raw, normalized)
    return output


def terms(text):
    text = normalize(text)
    tokens = set(ASCII.findall(text))
    for segment in CJK.findall(text):
        tokens.update(segment[index:index + 2] for index in range(len(segment) - 1))
    return tokens


def _authorized(manual, actor, branch):
    return manual.get("kind") == "manual" and not manual.get("withdrawn") and (
        manual["branch"] == branch and actor in manual["operators"]
    )


def latest_records(records):
    """Last-write-wins index of record lists that append change rows.

    The catalog ingests changes with upsert semantics (a new row with the same
    id supersedes the previous one); domain scenarios compose
    ``RECORDS + changes`` lists in the same order, so later rows win.
    """
    latest = {}
    for row in records or ():
        if isinstance(row, dict) and isinstance(row.get("id"), str):
            latest[row["id"]] = row
    return latest


def visible_manuals(records, actor, branch):
    return {row["id"]: row for row in latest_records(records).values()
            if _authorized(row, actor, branch)}


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value):
    return sha256(_canonical(value).encode("utf-8")).hexdigest()


def access_fingerprint(policy, actor, branch):
    """Version coordinate of the actor's access qualification.

    Only the access-relevant projection is fingerprinted (policy switch and
    the exact branch grants for this actor), so unrelated policy fields and
    other actors' grants do not move the binding.
    """
    policy = policy if isinstance(policy, dict) else {}
    principals = policy.get("principals", {})
    granted = principals.get(actor, ()) if isinstance(principals, dict) else ()
    if isinstance(granted, str):
        granted = [granted]
    try:
        granted = sorted(granted)
    except TypeError:
        granted = list(granted)
    return _digest({"enabled": policy.get("enabled"), "actor": actor,
                    "branch": branch, "branches": granted})


def page_version(manual, context):
    """Monotonic version coordinate of one printed page.

    The serving layer passes the storage sequence of the snapshot through
    ``context['page_versions']``; direct domain callers may carry an explicit
    integer ``sequence``/``version``/``revision`` field on the record.
    Returns ``None`` when only the content digest can serve as the coordinate.
    """
    versions = context.get("page_versions") if isinstance(context, dict) else None
    if isinstance(versions, dict):
        value = versions.get(manual.get("id"))
        if type(value) is int and not isinstance(value, bool):
            return value
    for key in ("sequence", "version", "revision"):
        value = manual.get(key)
        if type(value) is int and not isinstance(value, bool):
            return value
    return None


def continuation_stamp(records, policy, context, actor, branch, manual_id):
    """Scoped version stamp for one continuation binding.

    A follow-up is bound only to (1) the policy/access generation coordinate
    and the exact access projection for this actor+branch and (2) the cited
    printed page's identity, monotonic version and full content. Other
    ("side") pages are deliberately excluded: re-editing them must not break
    an existing thread. Returns ``None`` when the cited page no longer exists.
    """
    manual = latest_records(records).get(manual_id)
    if not isinstance(manual, dict) or manual.get("kind") != "manual":
        return None
    revision = context.get("revision", 0) if isinstance(context, dict) else 0
    return [revision,
            access_fingerprint(policy, actor, branch),
            manual_id,
            page_version(manual, context),
            _digest(manual)]


def manual_snapshot(visible, context):
    """Coarse whole-visible-set stamp kept for legacy turn records."""
    documents = [visible[key] for key in sorted(visible)]
    material = json.dumps(documents, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return [context.get("revision", 0), sha256(material.encode()).hexdigest()]


def _citation(manual, score, matched):
    return {
        "id": manual["id"], "title": manual["title"], "section": manual["section"],
        "page": manual["page"], "edition": manual["edition"],
        "text": manual["text"], "score": score, "matched_terms": sorted(matched),
    }


def _reply(reason, items=None):
    return {"items": items or [], "abstention": reason}


def _followup(query, records, policy, branch, actor, context):
    cursor = query.get("previous_turn")
    if cursor is None:
        return None, None
    cursor = bounded(cursor, "对话承接标识", 100)
    reference = latest_records(records).get(cursor)
    if not reference or reference.get("kind") != "turn":
        return None, "unavailable_previous_turn"
    if reference.get("actor") != actor or reference.get("branch") != branch:
        return None, "unavailable_previous_turn"

    burned = context.get("burned_turns") if isinstance(context, dict) else None
    if burned and cursor in burned:
        # The token was already invalidated once; rollback or restored access
        # must not revive the old answer. The caller has to ask again.
        return None, "stale_previous_turn"

    manual_id = reference.get("manual")
    visible = visible_manuals(records, actor, branch)
    if not isinstance(manual_id, str) or manual_id not in visible:
        # The cited page was withdrawn, removed or is no longer accessible.
        return None, "stale_previous_turn"

    if reference.get("binding") is not None:
        stored = reference.get("binding")
        current = continuation_stamp(records, policy, context, actor, branch, manual_id)
        if current is None or stored != current:
            return None, "stale_previous_turn"
    else:
        # Turn records written by earlier builds carry the coarse snapshot.
        if reference.get("snapshot") != manual_snapshot(visible, context):
            return None, "stale_previous_turn"
    return reference, None


def evaluate(query, records, policy, context):
    branch = bounded(query.get("branch"), "直营网点", 50)
    text = normalize(bounded(query.get("text"), "问题", 300))
    actor = principal(context)
    cutoff = policy.get("cutoff")
    if type(cutoff) is not int or not 1 <= cutoff <= 20 or type(policy.get("enabled")) is not bool:
        raise ValueError("手册检索策略配置无效")
    if not policy["enabled"]:
        return _reply("retrieval_disabled")

    has_previous = query.get("previous_turn") is not None
    previous = None
    if has_previous:
        # Validate the continuation token against the same records/policy/
        # context version used for ranking, so the quoted text and the access
        # qualification are never read from different editions.
        previous, invalid = _followup(query, records, policy, branch, actor, context)
        if invalid:
            return _reply(invalid)
        if branch not in policy["principals"].get(actor, ()):
            # Access was revoked at the branch level after the answer was saved;
            # the old token cannot be continued and the caller must re-ask.
            return _reply("stale_previous_turn")
    elif branch not in policy["principals"].get(actor, ()):
        return _reply("access_or_evidence_unavailable")

    visible = visible_manuals(records, actor, branch)
    opening = has_previous and any(marker in text for marker in FOLLOWUPS)
    query_terms = terms(text)
    ranked = []
    for row in visible.values():
        tag_matches = {tag for tag in row["tags"] if normalize(tag) in text}
        evidence = query_terms.intersection(terms(row["section"] + " " + row["text"]))
        score = 3 * len(tag_matches) + min(len(evidence), 6)
        if opening and previous and previous["manual"] == row["id"]:
            score += max(cutoff, 4)
        if score >= cutoff:
            ranked.append((-score, row["id"], _citation(row, score, tag_matches)))
    if not ranked:
        return _reply("access_or_evidence_unavailable")
    ordered = [item for _, _, item in sorted(ranked)[:3]]
    return _reply(None, ordered)
