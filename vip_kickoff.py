"""Date/time parsing helper for VIP match kickoff reminders."""
from datetime import datetime, timezone


def parse_match_kickoff(match_date, kickoff_time):
    if not match_date or not kickoff_time:
        return None
    date_text = str(match_date).strip()
    time_text = str(kickoff_time).strip()
    candidates = [
        f'{date_text} {time_text}',
        f'{date_text}T{time_text}',
    ]
    formats = [
        '%Y-%m-%d %H:%M', '%Y-%m-%d %H:%M:%S',
        '%d/%m/%Y %H:%M', '%d-%m-%Y %H:%M',
        '%Y-%m-%dT%H:%M', '%Y-%m-%dT%H:%M:%S',
        '%d/%m/%Y %I:%M %p', '%d-%m-%Y %I:%M %p',
    ]
    for candidate in candidates:
        try:
            value = datetime.fromisoformat(candidate.replace('Z', '+00:00'))
            return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
        except ValueError:
            pass
        for fmt in formats:
            try:
                return datetime.strptime(candidate, fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
    return None
