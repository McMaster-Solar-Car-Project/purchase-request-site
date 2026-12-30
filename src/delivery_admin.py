"""Operator-only tools. Run through restricted Compose shell access."""

import argparse
import json
from contextlib import closing
from datetime import UTC, datetime
from uuid import UUID

from src.db.models import DeliveryAudit, DeliveryStep, Reimbursement
from src.db.schema import SessionLocal, check_database
from src.services.delivery import Plan, Remote
from src.services.finance import Finance
from src.services.submission_workflow import clean_orphans


def operate(
    ref: str, action: str, actor: str, reason: str, remote: Remote | None = None
) -> dict:
    """Reconciliation can only adopt an exact match. It never writes to Google."""
    if not actor.strip() or not reason.strip():
        raise ValueError("An operator and case reason are required")
    with SessionLocal.begin() as db:
        job = db.get(Reimbursement, ref, with_for_update=True)
        if not job:
            raise ValueError("Unknown reference")
        plan = Plan.load(db, job)
        audit = DeliveryAudit(
            reference=ref,
            actor=actor,
            action=action,
            recorded_at=datetime.now(UTC),
            detail=reason,
        )
        db.add(audit)
        db.flush()
        audit_id = audit.id
        if action == "inspect":
            return {
                "reference": ref,
                "status": job.status,
                "attempts": job.attempts,
                "available_at": job.available_at.isoformat(),
                "error": job.last_error,
                "progress": plan.progress,
            }
        if job.status != "needs_review":
            audit.detail += " | refused, not awaiting review"
            return {"refused": "not awaiting review"}
        pending = [k for k, v in plan.progress.items() if not v]
        if action == "resume":
            if pending:
                audit.detail += " | refused, unresolved intent"
                return {"refused": "reconcile unresolved intent first"}
            job.status = "received"
            job.available_at = datetime.now(UTC)
            job.lease = None
            job.attempts = 0
            job.last_error = None
            audit.detail += " | queued"
            return {"status": "received"}
        if action != "reconcile" or len(pending) != 1 or remote is None:
            audit.detail += " | refused, expected one unresolved write"
            return {"refused": "expected one unresolved write"}
        name = pending[0]
        target = next(target for step, target in plan.targets() if step == name)
        audit.detail += f" | checking {name}"
        db.flush()
        db.expunge_all()

    error = "no exact match"
    try:
        found = remote.lookup(target)
    except Exception as exc:  # Keep SDK response bodies out of logs and audit data.
        error = type(exc).__name__
        found = None
    with SessionLocal.begin() as db:
        job = db.get(Reimbursement, ref, with_for_update=True)
        audit = db.get_one(DeliveryAudit, audit_id)
        step = db.get_one(DeliveryStep, (ref, name))
        if not job or job.status != "needs_review" or step.external_id:
            error = "state changed"
        elif found:
            step.external_id = found
            audit.detail += f" | verified {found}"
            return {"verified": name, "external_id": found}
        audit.detail += f" | refused, {error}"
        return {"refused": error}


def main(remote: Remote | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("inspect", "reconcile", "resume"):
        sub = commands.add_parser(command)
        sub.add_argument("reference", type=UUID)
        sub.add_argument("--actor", required=True)
        sub.add_argument("--reason", required=True)
    commands.add_parser("orphans").add_argument("--apply", action="store_true")
    args = parser.parse_args()
    check_database()
    if args.command == "orphans":
        print(json.dumps(clean_orphans(apply=args.apply)))
        return
    operation = (str(args.reference), args.command, args.actor, args.reason)
    if args.command == "reconcile" and remote is None:
        with closing(Finance()) as client:
            result = operate(*operation, remote=client)
    else:
        result = operate(*operation, remote=remote)
    print(json.dumps(result))
    if "refused" in result:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
