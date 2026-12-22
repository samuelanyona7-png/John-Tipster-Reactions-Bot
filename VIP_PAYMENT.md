# Flexible VIP payments

The existing `DATABASE_URL`, PayHero credentials/channel settings, Telegram bot
configuration, and VIP channel configuration are reused. No new package or
environment variable is required.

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

Use **Admin → Flexible VIP Payments & Passes** to review payment/pass history,
search by Telegram user ID, enable or disable flexible checkout, change its
minimum or weekly basis, grant/extend access, or revoke access. The pass expiry
worker recovers pending verification, pass delivery, and expiry work from
PostgreSQL after a restart. The existing subscription worker continues to
handle VIP-channel removal and pre-expiry reminders.
