# Flexible VIP payments

The existing `DATABASE_URL`, PayHero credentials/channel settings, Telegram bot
configuration, and VIP channel configuration are reused for payment checkout.
Reliable scheduled backups additionally require `DB_BACKUP_DIR`; on Render it
must point to an attached persistent disk.

On startup, the bot creates the additive `vip_flexible_payments` and
`vip_passes` tables in the configured PostgreSQL database. Existing tables,
payments, subscriptions, and reaction data are left in place.

Users can choose **Choose Your VIP Amount · M-Pesa** in JOIN VIP, enter a
whole-number KSh amount, and confirm their phone number before the existing
PayHero STK Push is requested. The default minimum is KSh 100 and the default
weekly basis is KSh 2,000 for seven days. The exact duration is calculated in
microseconds and added to the existing VIP expiry when a user already has
active time. Access is activated only after PayHero's transaction-status
endpoint confirms success.

Local KSh purchase screens offer flexible checkout instead of fixed-price
packages. International plan options and admin pricing controls are unchanged.

VIP kickoff alerts are optional and off by default. Users can enable or disable
them from **My Subscription**. Active VIP members who opt in receive a private
message about 30 minutes before a published VIP pick's kickoff. Unmarked kickoff
times are interpreted as Africa/Nairobi time; times ending in `UTC` or `GMT`
are interpreted as UTC. Reminder jobs are stored in PostgreSQL and retried
after transient delivery failures.

Use **Admin → Flexible VIP Payments & Passes** to review payment/pass history,
search by Telegram user ID, enable or disable flexible checkout, change its
minimum or weekly basis, grant/extend access, or revoke access. The pass expiry
worker recovers pending verification, pass delivery, and expiry work from
PostgreSQL after a restart. The existing subscription worker continues to
handle VIP-channel removal and pre-expiry reminders.

Verified provider transaction references are claimed idempotently across the
existing order, wallet, website, and flexible-payment records. A reused
reference is not credited again and raises an administrator review alert.
Referral self-claims, high-volume referral bursts, repeated failed payments,
and unusually frequent manual membership changes are also review-only signals;
they never automatically accuse, block, or permanently ban a member.

Scheduled compressed table snapshots are written to `DB_BACKUP_DIR` every 24
hours and retained for seven days. `README.txt` documents safe restore steps.
