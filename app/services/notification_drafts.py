"""Manually approved customer message drafts; no transport or recipient lookup."""
from fastapi import HTTPException

from app.services import dispatch, drivers, lifecycle, storage

VERSION = 1
TEMPLATES = {
    "en": {
        "delivered": "Hello, our driver has reported your delivery as completed. If you have any questions about this delivery, please contact our team.",
        "failed": "Hello, our driver has reported that your delivery could not be completed. Please contact our team to clarify the next steps.",
        "skipped": "Hello, our driver has reported that your delivery stop was skipped. Please contact our team to clarify the next steps.",
    },
    "de": {
        "delivered": "Guten Tag, unser Fahrer hat Ihre Lieferung als zugestellt gemeldet. Bei Fragen zu dieser Lieferung wenden Sie sich bitte an unser Team.",
        "failed": "Guten Tag, unser Fahrer hat gemeldet, dass Ihre Lieferung nicht abgeschlossen werden konnte. Bitte wenden Sie sich zur Klärung der nächsten Schritte an unser Team.",
        "skipped": "Guten Tag, unser Fahrer hat gemeldet, dass Ihr Lieferstopp übersprungen wurde. Bitte wenden Sie sich zur Klärung der nächsten Schritte an unser Team.",
    },
}
COLUMNS = ("event_id","actor_id","language","template_version","message","approved_at")


def _public(row):
    return {key:row[key] for key in COLUMNS}


def _existing(db,owner,event_id):
    return db.execute("SELECT * FROM delivery_notification_drafts WHERE organization_id=? AND event_id=?",
                      (owner,event_id)).fetchone()


def _context(db,owner,dispatch_id,event_id,language):
    release=dispatch._find(db,owner,dispatch_id)
    if release["status"]!="released":
        raise HTTPException(409,"Dispatch is not released")
    event=db.execute("""SELECT id,status,order_id FROM delivery_events
                        WHERE organization_id=? AND dispatch_id=? AND id=?""",
                     (owner,dispatch_id,event_id)).fetchone()
    if event is None:
        raise HTTPException(404,"Delivery event not found")
    if language not in TEMPLATES:
        raise HTTPException(422,"Unsupported notification language")
    if event["status"] not in TEMPLATES[language]:
        raise HTTPException(409,"A terminal delivery report is required")
    return event


def preview(actor,dispatch_id,event_id,language):
    owner=dispatch._tenant(actor)
    with storage.connect() as db:
        drivers._read_transaction(db)
        lifecycle.organization(db,owner,require_active=True)
        account=db.execute("SELECT active,role FROM accounts WHERE organization_id=? AND id=?",
                           (owner,actor.account_id)).fetchone()
        if account is None or not account["active"] or account["role"] not in ("admin","dispatcher"):
            raise HTTPException(403,"Dispatcher access required")
        event=_context(db,owner,dispatch_id,event_id,language)
        if _existing(db,owner,event_id) is not None:
            raise HTTPException(409,"A draft is already approved; refresh progress")
        return {"event_id":event_id,"order_id":event["order_id"],"language":language,
                "template_version":VERSION,"message":TEMPLATES[language][event["status"]]}


def approve(actor,dispatch_id,event_id,body):
    with storage.connect() as db:
        lifecycle.begin_write(db)
        owner=dispatch._writer(db,actor)
        event=_context(db,owner,dispatch_id,event_id,body.language)
        existing=_existing(db,owner,event_id)
        if existing is not None:
            if (existing["language"]!=body.language or
                    existing["template_version"]!=body.template_version or existing["message"]!=body.message):
                raise HTTPException(409,"A different draft is already approved")
            return _public(existing)
        message=TEMPLATES[body.language][event["status"]]
        if body.template_version!=VERSION or body.message!=message:
            raise HTTPException(409,"Template changed or was modified; preview again")
        db.execute("""INSERT INTO delivery_notification_drafts
                      (event_id,organization_id,actor_id,language,template_version,message,approved_at)
                      VALUES (?,?,?,?,?,?,?)""",
                   (event_id,owner,actor.account_id,body.language,VERSION,message,dispatch._now()))
        return _public(_existing(db,owner,event_id))


def list_drafts(db,owner,dispatch_id):
    rows=db.execute("""SELECT n.* FROM delivery_notification_drafts n
                       JOIN delivery_events e ON n.organization_id=e.organization_id AND n.event_id=e.id
                       WHERE n.organization_id=? AND e.dispatch_id=?
                       ORDER BY e.vehicle_id,e.stop_sequence,e.version""",
                    (owner,dispatch_id)).fetchall()
    return [_public(row) for row in rows]
