import re
from datetime import datetime, timedelta, timezone
from typing import Optional


_NAIROBI = timezone(timedelta(hours=3), "Africa/Nairobi")
_UTC_SUFFIX = re.compile(r"\s+(?:UTC|GMT)$", re.IGNORECASE)


def parse_match_kickoff(match_date: str, kickoff_time: str) -> Optional[datetime]:
    """Parse a saved kickoff as UTC; unmarked times are treated as Nairobi time."""
    time_text = str(kickoff_time or "").strip()
    is_utc = bool(_UTC_SUFFIX.search(time_text))
    time_text = _UTC_SUFFIX.sub("", time_text)
    try:
        local_kickoff = datetime.strptime(
            f"{str(match_date or '').strip()} {time_text}", "%Y-%m-%d %H:%M"
        )
    except ValueError:
        return None
    source_timezone = timezone.utc if is_utc else _NAIROBI
    return local_kickoff.replace(tzinfo=source_timezone).astimezone(timezone.utc)
