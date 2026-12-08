"""Run locally. Never commit or share the generated session."""
from getpass import getpass
from telethon.sync import TelegramClient
from telethon.sessions import StringSession
with TelegramClient(StringSession(), int(input('API ID: ')), getpass('API hash: ')) as client:
    print('Save this session directly in Railway TG_SESSION (secret):')
    print(client.session.save())
