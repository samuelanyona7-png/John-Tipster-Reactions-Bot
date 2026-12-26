PRIME TIPS EMPIRE
=================

This deployment preserves the existing Telegram reaction, payment, membership,
prediction, web portal, and admin features. The app is a FastAPI service with
PostgreSQL persistence and Telegram webhook updates.

Render deployment
-----------------

1. Deploy this repository as a Python web service.
2. Build command: pip install -r requirements.txt
3. Start command: uvicorn main:app --host 0.0.0.0 --port $PORT
4. Configure the required environment variables below.
5. Attach a persistent Render disk to the web service:
   - Mount path: /var/data/prime-tips-backups
   - Size: choose a size that accommodates seven compressed database snapshots.
6. Set DB_BACKUP_DIR=/var/data/prime-tips-backups.
7. Set the Render health-check path to /health.
8. Ensure the Telegram bot is an administrator in both configured channels and
   has permission to create invite links and remove expired VIP members.

The persistent disk is used only for application-created backup archives.
Render PostgreSQL provider backups are still recommended as an independent,
off-service recovery option. A disk attached to one Render service is not an
off-site backup and does not protect against deleting that disk or service.

Environment variables
---------------------

Required:

- TELEGRAM_BOT_TOKEN: Telegram bot token.
- ADMIN_USER_ID: Numeric Telegram owner/admin ID.
- CHANNEL_ID: Main Telegram channel ID (numeric ID or @username).
- VIP_CHANNEL_ID: VIP Telegram channel ID.
- WEBHOOK_SECRET: Secret token used to authenticate Telegram webhook requests;
  use a random, high-entropy value.
- DATABASE_URL: Persistent PostgreSQL connection URL. Keep the existing
  production database URL when upgrading; local SQLite is not supported for
  Render because its filesystem is ephemeral.
- PAYHERO_CHANNEL_ID: Numeric PayHero channel ID.
- PAYHERO_AUTH_TOKEN, or both PAYHERO_API_USERNAME and
  PAYHERO_API_PASSWORD: PayHero credentials.
- RENDER_EXTERNAL_URL: Render service URL (preferred), or PUBLIC_URL: public
  HTTPS service URL used for callbacks and Telegram webhooks.

Recommended:

- DB_BACKUP_DIR: Durable backup directory. On Render, set it to the persistent
  disk mount path above. Defaults to ./backups for local development.
- ADMIN_DASHBOARD_PASSWORD: Enables the browser-based admin dashboard.
- WEB_SESSION_SECRET: Separate random secret for website login cookies. If
  omitted, WEBHOOK_SECRET is used.
- VIP_CHANNEL_ID and CHANNEL_ID must stay set to the existing channel IDs.
- WEBSITE_URL: Public customer website URL.
- MAIN_CHANNEL_URL: Main channel invitation/public URL.
- CORS_ORIGINS: Comma-separated allowed website origins.

Optional integrations/settings:

- PAYHERO_CREDENTIAL_ID, PAYHERO_CALLBACK_URL
- CRYPTAPI_CALLBACK_BASE_URL, CRYPTAPI_CONFIRMATIONS, CRYPTAPI_WALLETS_JSON
- CRYPTAPI_VERIFY_FILE_NAME, CRYPTAPI_VERIFY_FILE_CONTENT
- EXCHANGE_RATE_API_KEY
- OPENAI_API_KEY, AI_MODEL, AI_DAILY_LIMIT
- TELEGRAM_UPDATE_MAX_ATTEMPTS (default 10)

Never commit environment files, payment credentials, database URLs, webhook
secrets, or backup archives to GitHub. Set secrets in Render's environment
settings.

Database migrations and safe upgrade
------------------------------------

The app runs additive, idempotent migrations in init_db() at startup. Existing
tables and rows are retained; new tables, indexes, and missing columns are
created without dropping production data. The flexible VIP payment/pass,
kickoff reminder, fraud-alert, payment-reference, and worker-related tables
are additive. Keep the current DATABASE_URL so the app upgrades the existing
PostgreSQL database rather than creating a new empty database.

Before deploying:

1. Take a PostgreSQL provider snapshot or logical export.
2. Confirm the current DATABASE_URL and channel/payment environment settings.
3. Deploy the application. Check /health and the Admin > System Health section.
4. Review the initial automatic backup and verify it exists on the persistent
   disk. Backups are created at most once per 24 hours, retained for seven days,
   and written as compressed CSV table snapshots with a manifest. They contain
   member, payment, and account data; restrict disk and dashboard access.
5. Keep an independent provider backup before any schema or account recovery.

Application migrations do not erase or rewrite existing member or payment
history. Do not manually drop tables or columns as part of this upgrade.
Automatic startup migrations require a working PostgreSQL connection and the
existing schema's normal public search path.

Backup recovery
---------------

The archive contains CSV snapshots for every public database table plus a
manifest. For recovery, create a fresh PostgreSQL database, set DATABASE_URL
to that database and install the project requirements. Then run:

    python restore_backup.py path\to\pte-db-backup-YYYYMMDDTHHMMSSZ.zip

The script runs the additive application migrations and inserts only rows
whose primary/unique keys are not already present; it never truncates tables
or overwrites existing records. It also advances PostgreSQL serial sequences
after restoring data. Test the restored database before changing the live
service's DATABASE_URL. Keep a separate provider snapshot for full disaster
recovery and schema-level recovery.

Testing
-------

Run the local unit tests with:

    python -m unittest discover -v

These tests cover flexible VIP amount/duration calculations, kickoff timezone
parsing, and additive database-backup creation/restore behavior. Payment
provider callbacks, Telegram channel actions, production database migrations,
and Render restarts require deployment credentials/services and must be
verified in a staging environment before claiming they work end to end.

Operational notes
-----------------

- /health checks PostgreSQL, background workers, and backup-worker status.
- Background tasks re-scan persisted state after restarts; expiry and reminder
  jobs are not dependent on process memory.
- Fraud alerts are review signals only. Duplicate payment references are not
  credited twice; suspected referral/payment activity is sent to the admin.
  No member is automatically accused, blocked, or permanently banned based on
  an alert.
- Render captures application logs from standard output. Critical backup or
  worker failures are logged and sent to the configured admin where possible.
- PayHero and Telegram reachability are not probed continuously. Use the
  existing admin diagnostics and perform a low-value staging test instead.
- A persistent disk backup is not a substitute for off-site PostgreSQL
  backups; it is a convenient recovery copy attached to the service.

Main-channel media reaction behavior
------------------------------------

New media posts in the configured Main Channel receive reaction buttons. For a
Telegram album, the bot waits briefly in a background task and sends one
separate reaction panel below the album. Buttons store votes against the first
album message. Single-media reaction behavior is retained; sticker posts are
excluded. The bot must be an administrator in the Main Channel, and CHANNEL_ID
must match the channel.
