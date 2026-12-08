# Results Story Uploader

Owner-only Telegram bot for publishing one static photo with selected music, visible story caption, and a clickable VIP contact link to a chosen channel. No automatic collage. Each story finishes before the next starts.

## Deployment

- Railway: single replica, persistent volume mounted at /data, Dockerfile.
- Set BOT_TOKEN (fresh BotFather token), OWNER_ID (your numeric Telegram user ID), TG_API_ID, TG_API_HASH, TG_SESSION. Optional CONTACT_USERNAME, DATA_DIR=/data, STORY_SECONDS=10.
- Obtain Telegram API credentials at https://my.telegram.org/apps. Run session_setup.py on your computer after installing requirements.txt. Paste the session directly into Railway. Never share tokens or sessions or commit them to GitHub. Revoke any previously exposed token: old Git commits still contain it.
- The authorized Telegram user must have Post Stories permission and the channel must have sufficient boosts and free story slots.
- Start the bot, use /channel to select a destination and /contact @username to set your personal DM link. Verify on a test channel first.
- Send an audio file under 20 MB to save it in the permanent catalog. Send a single photo with a caption, or enter a caption after uploading. Choose the track to publish immediately. Use audio you have permission to publish.
- /music lists tracks; /status shows draft; /cancel cancels; /retry retries an unconfirmed publication only after checking the channel. If a failed draft needs discarding, check the channel and use /cancel confirm.
- Output is a 1080x1920 static-image video with AAC audio, normally 10 seconds, 24-hour active period. The image is proportionally fitted; no cropping or stretching. Telegram may recompress the media. The link is a transparent drawn label plus a real URL media area. Exact appearance and DM access depend on Telegram client and user privacy settings. The caption is a native story caption.
- Local and live tests are required before production use.

Official API: https://core.telegram.org/api/stories
