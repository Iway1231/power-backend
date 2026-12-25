"""Remember which recent channel posts the last refresh could not read.

The server's monitoring reads this to warn the owner before users notice.
"""

from datetime import datetime, timezone
from typing import Iterable, List, Optional

TEXT = "text"
IMAGE_FAILED = "image_failed"
IMAGE_NO_SCHEDULE = "image_no_schedule"
IMAGE_NO_DATE = "image_no_date"
IMAGE_INCOMPLETE = "image_incomplete"

_latest: dict = {"checked_at": None, "problems": []}


class RecognitionReport:
    """Problems found in one refresh. Nothing is published before the end of it."""

    def __init__(self) -> None:
        self.channel_read = False
        self._problems: List[dict] = []

    def add(
        self,
        post: dict,
        kind: str,
        *,
        text: Optional[str] = None,
        groups: Iterable[str] = (),
    ) -> None:
        post_id = str(post.get("post_id"))
        self._problems.append(
            {
                "post_id": post_id,
                "url": f"https://t.me/{post_id}",
                "published_at": post.get("published_at"),
                "kind": kind,
                "text": text[:200] if text else None,
                "groups": list(groups),
            }
        )

    def publish(self) -> None:
        # Without the posts nothing is known, so the previous report stays.
        if self.channel_read:
            _latest["checked_at"] = datetime.now(timezone.utc).isoformat()
            _latest["problems"] = self._problems


def latest_report() -> dict:
    return {"checked_at": _latest["checked_at"], "problems": list(_latest["problems"])}
