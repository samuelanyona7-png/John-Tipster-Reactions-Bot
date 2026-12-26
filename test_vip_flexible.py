"""Flexible VIP amount and duration helpers."""
from datetime import timedelta


def flexible_vip_duration(amount_kes, weekly_price_kes):
    amount = int(amount_kes)
    weekly = int(weekly_price_kes)
    if amount <= 0 or weekly <= 0:
        raise ValueError('Amount and weekly VIP price must be greater than zero.')
    seconds = int((amount / weekly) * 7 * 24 * 60 * 60)
    if seconds < 1:
        raise ValueError('Amount is too small to provide VIP access.')
    return timedelta(seconds=seconds)


def format_vip_duration(duration):
    seconds = max(0, int(duration.total_seconds()))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts = []
    if days:
        parts.append(f'{days} day' + ('s' if days != 1 else ''))
    if hours:
        parts.append(f'{hours} hour' + ('s' if hours != 1 else ''))
    if minutes and not days:
        parts.append(f'{minutes} minute' + ('s' if minutes != 1 else ''))
    return ', '.join(parts) if parts else 'Less than a minute'


def validate_flexible_vip_amount(value, minimum):
    try:
        amount = int(str(value).strip().replace(',', '').replace('KSh', '').strip())
    except (TypeError, ValueError):
        raise ValueError('Enter a valid whole-number amount in KSh.')
    if amount < int(minimum):
        raise ValueError(f'Minimum payment is KSh {int(minimum):,}.')
    if amount > 10_000_000:
        raise ValueError('Amount is above the allowed limit.')
    return amount
