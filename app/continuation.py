"""Persistent lifecycle markers for conversation continuation tokens.

A continuation identifier is bound to one cited page and one access version
(see ``app.domain.engine.continuation_stamp``). Once the binding has gone
stale — the cited page was revised/withdrawn or the access qualification was
revoked — the token is burned so that later rollback or permission restore
can never reconnect the old answer. Recovery always starts a fresh question
and therefore mints a fresh identifier.
"""


def burn(db, turn_id):
    if not isinstance(turn_id, str) or not 1 <= len(turn_id) <= 100:
        return
    db.execute("INSERT OR IGNORE INTO continuation_burns(turn_id) VALUES (?)",
               (turn_id,))


def burned_ids(db):
    return {row[0] for row in db.execute("SELECT turn_id FROM continuation_burns")}
