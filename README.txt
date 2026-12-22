PRIME TIPS EMPIRE - Main Channel album reactions update

Changes in this version:
- Automatically handles new media posts in the configured Main Channel.
- For a Telegram album, waits briefly in a background task and sends one separate reaction panel below the album.
- Reaction buttons target the first album message for vote storage.
- Keeps the configured reaction emojis and existing single-media reaction keyboard behavior.
- Sticker posts remain excluded.

Deploy this file as the bot's main Python entrypoint (use your project's existing entrypoint filename).
Make sure the bot is an administrator in the Main Channel and that its configured main_channel_id / CHANNEL_ID matches that channel. Restart/redeploy the bot after replacing the source.
