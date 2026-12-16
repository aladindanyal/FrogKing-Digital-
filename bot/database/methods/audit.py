import logging

from bot.database.main import Database
from bot.database.models.main import AuditLog
from bot.logger_mesh import audit_logger

_LOG_LEVELS = {
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
}


def _sanitize_log_field(val: str | None) -> str | None:
    """Prevent log injection by neutralizing CR/LF characters in audit strings."""
    if val is None:
        return None
    return str(val).replace("\r", " ").replace("\n", " ")


async def log_audit(
    action: str,
    *,
    level: str = "INFO",
    user_id: int | None = None,
    resource_type: str | None = None,
    resource_id: str | None = None,
    details: str | None = None,
    ip_address: str | None = None,
    session=None,
) -> None:
    """Write audit entry to both the log file and the database."""
    action = _sanitize_log_field(action) or ""
    resource_type = _sanitize_log_field(resource_type)
    resource_id = _sanitize_log_field(str(resource_id)) if resource_id is not None else None
    details = _sanitize_log_field(details)
    ip_address = _sanitize_log_field(ip_address)
    # 1. File log
    log_level = _LOG_LEVELS.get(level, logging.INFO)
    parts = [f"action={action}"]
    if user_id is not None:
        parts.append(f"user={user_id}")
    if resource_type:
        parts.append(f"resource={resource_type}")
    if resource_id:
        parts.append(f"id={resource_id}")
    if details:
        parts.append(details)
    if ip_address:
        parts.append(f"ip={ip_address}")
    audit_logger.log(log_level, " | ".join(parts))

    # 2. Database log
    try:
        entry = AuditLog(
            level=level,
            user_id=user_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            details=details,
            ip_address=ip_address,
        )
        if session is not None:
            session.add(entry)
        else:
            async with Database().session() as s:
                s.add(entry)
    except Exception:
        audit_logger.warning("Failed to write audit entry to DB", exc_info=True)
