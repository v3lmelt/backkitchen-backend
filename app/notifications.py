import json
import logging

from fastapi import BackgroundTasks
from sqlalchemy import select
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

from app.realtime import broadcast_notifications_updated
from app.models.album import Album
from app.models.notification import Notification
from app.services.email import send_composer_notification_email
from app.services.track_queries import track_composer_ordered_ids
from app.services.webhook import NotificationContext, build_webhook_payload, post_webhook

COMPOSER_EMAIL_EVENTS = {"new_issue", "new_comment", "revision_requested"}


async def _deliver_webhook_background(
    url: str,
    payload: dict,
    album_id: int,
    event_type: str,
    webhook_type: str = "generic",
    webhook_secret: str = "",
    feishu_app_id: str = "",
    feishu_app_secret: str = "",
    mention_users: list[dict] | None = None,
) -> None:
    """Background-task wrapper that opens its own DB session for logging."""
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        await post_webhook(
            url, payload, db=db, album_id=album_id, event_type=event_type,
            webhook_type=webhook_type, webhook_secret=webhook_secret,
            feishu_app_id=feishu_app_id, feishu_app_secret=feishu_app_secret,
            mention_users=mention_users,
        )
    finally:
        db.close()


def _deliver_composer_email_background(
    email: str,
    *,
    subject: str,
    title: str,
    body: str,
    action_url: str,
    event_type: str,
) -> None:
    try:
        send_composer_notification_email(
            email,
            subject=subject,
            title=title,
            body=body,
            action_url=action_url,
        )
    except Exception as exc:
        logger.warning(
            "Composer email delivery failed event_type=%s email=%s: %s",
            event_type,
            email,
            exc,
        )


def notify(
    db: Session,
    user_ids: list[int | None],
    type: str,
    title: str,
    body: str,
    related_track_id: int | None = None,
    related_issue_id: int | None = None,
    *,
    background_tasks: BackgroundTasks | None = None,
    album_id: int | None = None,
    webhook_context: NotificationContext | None = None,
) -> None:
    """Create in-app notifications and optionally dispatch webhook."""
    seen: set[int] = set()
    for uid in user_ids:
        if uid is None or uid in seen:
            continue
        seen.add(uid)
        db.add(Notification(
            user_id=uid,
            type=type,
            title=title,
            body=body,
            related_track_id=related_track_id,
            related_issue_id=related_issue_id,
            related_album_id=album_id,
        ))

    if background_tasks and seen:
        broadcast_notifications_updated(background_tasks, list(seen))

    # Dispatch webhook if configured for this album
    if background_tasks and album_id:
        _try_dispatch_webhook(
            db, background_tasks, album_id, type, title, body,
            related_track_id, related_issue_id, list(seen),
            webhook_context=webhook_context,
        )
        _try_dispatch_composer_email(
            db, background_tasks, album_id, type, title, body,
            related_track_id, related_issue_id,
            webhook_context=webhook_context,
        )


def _composer_email_event_type(event_type: str, webhook_context: NotificationContext | None = None) -> str | None:
    context_event = (webhook_context or {}).get("composer_email_event")
    if context_event in COMPOSER_EMAIL_EVENTS:
        return context_event
    if event_type in {"new_issue", "new_comment"}:
        return event_type
    return None


def _composer_email_action_url(event_type: str, track_id: int, issue_id: int | None) -> str:
    from app.config import settings

    base = settings.FRONTEND_URL.rstrip("/")
    if event_type in {"new_issue", "new_comment"} and issue_id is not None:
        return f"{base}/issues/{issue_id}"
    return f"{base}/tracks/{track_id}"


def _try_dispatch_composer_email(
    db: Session,
    background_tasks: BackgroundTasks,
    album_id: int,
    event_type: str,
    title: str,
    body: str,
    track_id: int | None,
    issue_id: int | None,
    webhook_context: NotificationContext | None = None,
) -> None:
    album = db.get(Album, album_id)
    if not album or not album.webhook_config:
        return
    try:
        config = json.loads(album.webhook_config)
    except (json.JSONDecodeError, TypeError):
        logger.error("Malformed webhook_config for album %s, skipping composer email", album_id)
        return

    composer_event = _composer_email_event_type(event_type, webhook_context)
    if not composer_event:
        return
    if not config.get("email_enabled"):
        return
    allowed_events = config.get("email_events") or []
    if composer_event not in allowed_events:
        return

    resolved_track_id = track_id
    if issue_id is not None:
        from app.models.issue import Issue, IssueStatus

        issue = db.get(Issue, issue_id)
        if issue is None:
            return
        if issue.status in {IssueStatus.PENDING_DISCUSSION, IssueStatus.INTERNAL_RESOLVED}:
            return
        resolved_track_id = issue.track_id
    if resolved_track_id is None:
        return

    from app.models.track import Track
    from app.models.user import User

    track = db.get(Track, resolved_track_id)
    if track is None or track.album_id != album_id:
        return

    actor_id = (webhook_context or {}).get("actor_id")
    composer_ids = track_composer_ordered_ids(track, db)
    if not composer_ids:
        return
    composers_by_id = {
        user.id: user
        for user in db.scalars(select(User).where(User.id.in_(composer_ids))).all()
    }

    action_url = _composer_email_action_url(composer_event, track.id, issue_id)
    subject = f"[BackKitchen] {title}"
    scheduled_emails = getattr(background_tasks, "_scheduled_composer_email_keys", None)
    if scheduled_emails is None:
        scheduled_emails = set()
        setattr(background_tasks, "_scheduled_composer_email_keys", scheduled_emails)

    for composer_id in composer_ids:
        composer = composers_by_id.get(composer_id)
        if (
            composer is None
            or actor_id == composer.id
            or not composer.email
            or not composer.email_verified
            or composer.deleted_at is not None
            or composer.suspended_at is not None
        ):
            continue
        dedupe_key = json.dumps(
            {
                "event_type": composer_event,
                "email": composer.email,
                "track_id": track.id,
                "issue_id": issue_id,
                "title": title,
                "body": body,
                "action_url": action_url,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        if dedupe_key in scheduled_emails:
            continue
        scheduled_emails.add(dedupe_key)

        background_tasks.add_task(
            _deliver_composer_email_background,
            composer.email,
            subject=subject,
            title=title,
            body=body,
            action_url=action_url,
            event_type=composer_event,
        )


def _try_dispatch_webhook(
    db: Session,
    background_tasks: BackgroundTasks,
    album_id: int,
    event_type: str,
    title: str,
    body: str,
    track_id: int | None,
    issue_id: int | None,
    notified_user_ids: list[int] | None = None,
    webhook_context: NotificationContext | None = None,
) -> None:
    album = db.get(Album, album_id)
    if not album or not album.webhook_config:
        return
    try:
        config = json.loads(album.webhook_config)
    except (json.JSONDecodeError, TypeError):
        logger.error("Malformed webhook_config for album %s, skipping dispatch", album_id)
        return
    if not config.get("enabled") or not config.get("url"):
        return
    allowed_events = config.get("events")
    if allowed_events and event_type not in allowed_events:
        return

    # Build the set of *involved* users (notified + actor) for filter checks
    ctx: NotificationContext = dict(webhook_context) if webhook_context else {}
    involved_ids: set[int] = set(notified_user_ids or [])
    actor_id = ctx.get("actor_id")
    if actor_id:
        involved_ids.add(actor_id)

    # User filter: only dispatch if event involves at least one watched user
    filter_uids = config.get("filter_user_ids")
    if filter_uids:
        if not involved_ids or not (involved_ids & set(filter_uids)):
            return

    # Enrich context with data we can look up here
    ctx.setdefault("album_title", album.title)
    resolved_track_id = track_id
    if issue_id:
        from app.models.issue import Issue, issue_summary

        issue = db.get(Issue, issue_id)
        if issue:
            if resolved_track_id is None:
                resolved_track_id = issue.track_id
            ctx.setdefault("issue_title", issue_summary(issue))

    if resolved_track_id:
        from app.models.track import Track

        track = db.get(Track, resolved_track_id)
        if track:
            ctx.setdefault("track_title", track.title)
            from app.config import settings
            ctx.setdefault("track_url", f"{settings.FRONTEND_URL}/tracks/{resolved_track_id}")

    # Look up notified user display names for action_required_by
    if notified_user_ids and "action_required_by" not in ctx:
        from app.models.user import User
        users = db.query(User.display_name).filter(User.id.in_(notified_user_ids)).all()
        if users:
            ctx["action_required_by"] = "、".join(u.display_name for u in users)

    payload = build_webhook_payload(
        event_type, title, body,
        track_id=resolved_track_id, album_id=album_id, issue_id=issue_id,
        context=ctx,
    )
    url = config["url"]
    wh_type = config.get("type", "generic")
    wh_secret = config.get("secret", "")

    # Collect Feishu contact info for @mentions
    mention_users: list[dict] = []
    if wh_type == "feishu" and notified_user_ids:
        from app.models.user import User
        feishu_users = db.query(User).filter(
            User.id.in_(notified_user_ids),
            User.feishu_contact.isnot(None),
        ).all()
        mention_users = [
            {"name": u.display_name, "feishu_contact": u.feishu_contact}
            for u in feishu_users
        ]

    payload_for_dedupe = dict(payload)
    payload_for_dedupe.pop("timestamp", None)

    dedupe_key = json.dumps(
        {
            "url": url,
            "webhook_type": wh_type,
            "payload": payload_for_dedupe,
            "mention_users": mention_users,
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    scheduled_webhooks = getattr(background_tasks, "_scheduled_webhook_keys", None)
    if scheduled_webhooks is None:
        scheduled_webhooks = set()
        setattr(background_tasks, "_scheduled_webhook_keys", scheduled_webhooks)
    if dedupe_key in scheduled_webhooks:
        return
    scheduled_webhooks.add(dedupe_key)

    background_tasks.add_task(
        _deliver_webhook_background, url, payload, album_id, event_type,
        webhook_type=wh_type, webhook_secret=wh_secret,
        feishu_app_id=config.get("app_id", ""),
        feishu_app_secret=config.get("app_secret", ""),
        mention_users=mention_users,
    )
