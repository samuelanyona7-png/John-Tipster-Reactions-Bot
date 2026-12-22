from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP


SECONDS_PER_WEEK = Decimal(7 * 24 * 60 * 60)
MICROSECONDS_PER_SECOND = Decimal(1_000_000)


def validate_flexible_vip_amount(amount_text, minimum):
    value = str(amount_text).strip()
    if not value.isdigit():
        raise ValueError("Enter a whole-number amount in KSh.")
    amount = int(value)
    if amount < int(minimum):
        raise ValueError(f"The minimum VIP payment is KSh {int(minimum):,}.")
    if amount > 9_223_372_036_854_775_807:
        raise ValueError("That amount exceeds the supported payment range.")
    return amount


def flexible_vip_duration(amount, weekly_price):
    try:
        amount_value = Decimal(int(amount))
        weekly_value = Decimal(int(weekly_price))
    except (InvalidOperation, TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Amount and weekly price must be whole numbers.") from exc
    if amount_value <= 0 or weekly_value <= 0:
        raise ValueError("Amount and weekly price must be positive.")
    microseconds = (
        amount_value * SECONDS_PER_WEEK * MICROSECONDS_PER_SECOND / weekly_value
    ).to_integral_value(rounding=ROUND_HALF_UP)
    try:
        duration = timedelta(microseconds=int(microseconds))
        max_duration = datetime.max.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)
        if duration > max_duration:
            raise OverflowError
    except OverflowError as exc:
        raise ValueError("That amount produces an unsupported expiry timestamp.") from exc
    return duration


def format_vip_duration(duration):
    total_seconds = int(duration.total_seconds())
    days, remainder = divmod(total_seconds, 24 * 60 * 60)
    hours, remainder = divmod(remainder, 60 * 60)
    minutes, seconds = divmod(remainder, 60)
    parts = []
    for value, label in (
        (days, "day"),
        (hours, "hour"),
        (minutes, "minute"),
        (seconds, "second"),
    ):
        if value:
            parts.append(f"{value} {label}{'' if value == 1 else 's'}")
    return " ".join(parts) or "less than a second"
