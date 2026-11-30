"""LiveKit access tokens. The browser/mobile app joins the room with this token; vendor publishes
camera, QC team subscribes. A LiveKit token is an HS256 JWT signed with the API secret."""
import re
import secrets
import time

import jwt

from app.core.config import settings


def livekit_enabled() -> bool:
    return bool(settings.livekit_url and settings.livekit_api_key and settings.livekit_api_secret)


_IDENTITY = re.compile(r"^(vendor|qc|approver|admin)-(\d+)(?:-[0-9a-f]{6})?$")


def device_identity(role: str, user_id: int) -> str:
    """Call identity "<role>-<user id>-<device>". LiveKit allows one participant per identity and silently drops
    the older one, so each device / page load gets its own suffix: the same vendor on phone + laptop, or a QC
    with two tabs, no longer kick each other out."""
    return f"{role}-{user_id}-{secrets.token_hex(3)}"


def parse_identity(identity: str | None) -> tuple[str, int] | None:
    """(role, user id) of a server-issued call identity, with or without the device suffix; None otherwise."""
    m = _IDENTITY.match(identity or "")
    return (m.group(1), int(m.group(2))) if m else None


def room_token(room: str, identity: str, name: str, can_publish: bool, ttl_seconds: int = 4 * 3600,
               hidden: bool = False) -> str:
    now = int(time.time())
    claims = {
        "iss": settings.livekit_api_key,
        "sub": identity,
        "name": name,
        "nbf": now,
        "exp": now + ttl_seconds,
        "video": {
            "room": room,
            "roomJoin": True,
            "canPublish": can_publish,
            "canSubscribe": True,
            "canPublishData": True,
            "hidden": hidden,   # the QC agent does not appear as a participant tile
        },
    }
    if can_publish:  # camera + mic only: no screen share, so nobody can feed recorded images into the call
        claims["video"]["canPublishSources"] = ["camera", "microphone"]
    return jwt.encode(claims, settings.livekit_api_secret, algorithm="HS256")
