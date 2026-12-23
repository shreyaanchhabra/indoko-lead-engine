"""`find-emails`: choose one usable, verified address per person, within a dollar budget."""
from __future__ import annotations

import logging

from .. import db, http, suppression
from . import finders, policy
from . import verify as verify_mod

log = logging.getLogger("lead_engine.find")


def candidates_for(con, segment: str, limit: int):
    return con.execute(
        "SELECT p.* FROM persons p LEFT JOIN scores s ON s.person_id=p.person_id "
        "WHERE p.segment=? AND p.us_located=1 AND p.email IS NULL AND COALESCE(p.email_status,'')<>'none' "
        "GROUP BY p.person_id ORDER BY MAX(COALESCE(s.percentile,0)) DESC LIMIT ?", (segment, limit)).fetchall()


def _verify(con, verifier, email: str, person_id: str, run) -> str:
    rh = db.verify_hash(email)
    seen = db.ledger_seen(con, verifier.name, rh)
    if seen:
        return (seen["result"] or {}).get("status", "unknown")
    status = verifier.verify(email)
    db.ledger_add(con, person_id, verifier.name, rh, verifier.cost_usd, "hit", {"status": status})
    run.cost_usd += verifier.cost_usd
    return status


def _lookup(ctx, person, run, name: str, finder) -> list[dict]:
    """Candidates from one provider. A lookup is paid for once; later runs reuse the stored result."""
    con = ctx.con
    rh = finders.request_hash(name, person["person_id"])
    seen = db.ledger_seen(con, name, rh)
    if seen:
        return (seen["result"] or {}).get("candidates", [])
    before = run.cost_usd
    try:
        cands = finder.find(ctx, person, run)
    except http.HTTPError as exc:
        db.ledger_add(con, person["person_id"], name, rh, finder.cost_usd, "error", {"status": exc.status})
        run.note(f"{name} lookup failed (HTTP {exc.status})")
        return []
    cost = finder.cost_usd + (run.cost_usd - before)
    run.cost_usd = before + cost
    db.ledger_add(con, person["person_id"], name, rh, cost, "hit" if cands else "miss",
                  {"count": len(cands), "candidates": cands})
    return cands


def _own_sites(con, person_id: str) -> set[str]:
    return {r["value"] for r in con.execute(
        "SELECT value FROM signals WHERE person_id=? AND signal_type='personal_site'", (person_id,))}


def _prefilter(con, person, c) -> str | None:
    """Rules that apply before verification. Returns the normalized email, or None to drop it."""
    email = suppression.normalize_email(c.get("email"))
    if not email or suppression.is_suppressed(con, email):
        return None
    company_dom = person["employer_domain"] if person["segment"] == "founder" else None
    if c.get("source") == "published_page" and c.get("url") not in _own_sites(con, person["person_id"]) \
            and not finders.name_matches(email, person["display_name"]) \
            and not finders.first_name_at(email, person["display_name"], company_dom):
        return None  # on shared pages (staff lists) only an address carrying their name counts
    if policy.violates_engineer_rule(person, email) or suppression.is_role_address(email) \
            or policy.foreign_domain(email):
        return None
    ok, _ = policy.acceptable(person, email, c["source"], "deliverable")   # source rules only
    return email if ok else None


def find_for_person(ctx, person, run, verifier, avail: dict, budget_left) -> str | list | None:
    """With a verifier: the chosen verified email, or None.
    Without one (discover-only): the list of unverified candidates; nobody is marked ready to email."""
    con = ctx.con
    order = [p for p in finders.GROUP_ORDER.get(person["segment"], []) if p in avail]
    discovered: list[dict] = []
    for name in order:
        if budget_left() <= 0:
            break
        for c in _lookup(ctx, person, run, name, avail[name]):
            email = _prefilter(con, person, c)
            if not email:
                continue
            if verifier is None:
                if email not in {d["email"] for d in discovered}:
                    discovered.append({"email": email, "source": c["source"], "url": c.get("url")})
                continue
            status = _verify(con, verifier, email, person["person_id"], run)
            ok, why = policy.acceptable(person, email, c["source"], status)
            if not ok:
                log.info("rejected candidate for %s: %s", person["person_id"], why)
                if c["source"] == "pattern_guess" and status == "catch_all":
                    break  # the server accepts every address: no other guess on this domain can be confirmed
                continue
            if db.add_identifier(con, person["person_id"], "email", email, "found") == "conflict":
                continue  # this address belongs to someone else on file
            db.touch_person(con, person["person_id"], email=email, email_source=c["source"],
                            email_status="verified" if status == "deliverable" else "catch_all_published",
                            email_checked_at=db.email_checked_at(con, verifier.name, email))
            con.commit()
            return email
    return discovered if verifier is None else None


class _NeedCheck(Exception):
    """Raised instead of calling the verifier, so that checks can be batched and run in parallel."""

    def __init__(self, email: str, person_id: str):
        super().__init__(email)
        self.email, self.person_id = email, person_id


class _CachedOnly:
    """Stands in for the verifier during a pass: answers only from the ledger (via _verify), and
    reports any address that still needs a real check."""

    def __init__(self, real):
        self.real, self.name, self.cost_usd = real, real.name, real.cost_usd
        self.person_id = None

    def verify(self, email):
        raise _NeedCheck(email, self.person_id)


def _settle(ctx, run, segment, person, result, avail, counts, discovered, discover_only) -> None:
    if discover_only:
        if result:
            discovered[person["display_name"]] = result
            counts["found"] += 1
        else:
            counts["missed"] += 1
        return
    if result:
        counts["found"] += 1
        run.ok += 1
        return
    counts["missed"] += 1
    run.skipped += 1
    tried = [p for p in finders.GROUP_ORDER.get(segment, []) if p in avail]
    if all(db.ledger_seen(ctx.con, p, finders.request_hash(p, person["person_id"])) for p in tried):
        db.touch_person(ctx.con, person["person_id"], email_status="none")


def find_emails(ctx, run, segment: str, limit: int, budget_usd: float, discover_only: bool = False) -> dict:
    verifier = verify_mod.build(ctx)
    if verifier is None and not discover_only:
        raise RuntimeError("no email verifier configured (emails.verifier + VERIFIER_API_KEY); "
                           "unverified addresses are never used. Use --discover-only to just collect candidates")
    if discover_only:
        verifier = None
    avail = finders.available(ctx)
    start_cost = run.cost_usd
    counts = {"found": 0, "missed": 0}
    discovered: dict[str, list] = {}
    budget_left = lambda: budget_usd - (run.cost_usd - start_cost)  # noqa: E731
    workers = int(ctx.settings.get("emails.verify_workers", 8))
    pending = list(candidates_for(ctx.con, segment, limit))
    # Passes: each person is walked through exactly the sequential rules, but any address that has
    # not been checked yet is collected instead; those are checked in parallel, stored in the
    # ledger, and the next pass continues from there. Same decisions as one-at-a-time, much faster.
    stand_in = _CachedOnly(verifier) if verifier is not None and workers > 1 else verifier
    while pending:
        needs: dict[str, str] = {}
        waiting = []
        for person in pending:
            if budget_left() <= 0:
                run.note(f"budget cap ${budget_usd:.2f} reached")
                pending = []
                break
            if isinstance(stand_in, _CachedOnly):
                stand_in.person_id = person["person_id"]
            try:
                result = find_for_person(ctx, person, run, stand_in, avail, budget_left)
            except _NeedCheck as need:
                needs[need.email] = need.person_id
                waiting.append(person)
                continue
            _settle(ctx, run, segment, person, result, avail, counts, discovered, discover_only)
            ctx.con.commit()
        if not needs:
            break
        emails = list(needs)
        statuses = http.pmap(verifier.verify, emails, workers)
        for email, status in zip(emails, statuses):
            if isinstance(status, Exception):
                ctx.con.commit()
                raise status   # e.g. out of verifier credits: stop, keeping everything settled so far
            db.ledger_add(ctx.con, needs[email], verifier.name, db.verify_hash(email),
                          verifier.cost_usd, "hit", {"status": status})
            run.cost_usd += verifier.cost_usd
        ctx.con.commit()
        pending = waiting
    ctx.con.commit()
    out = {"found": counts["found"], "missed": counts["missed"], "cost_usd": round(run.cost_usd - start_cost, 4)}
    if discover_only:
        out["unverified_candidates"] = discovered
    return out
