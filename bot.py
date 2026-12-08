import asyncio, logging, os, re, secrets, sqlite3, tempfile
from pathlib import Path
import aiohttp
from PIL import Image, ImageDraw, ImageFont, ImageOps
from telethon import TelegramClient, functions, types, utils
from telethon.sessions import StringSession

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log=logging.getLogger('story')
ROOT=Path(os.getenv('DATA_DIR','/data'))
DURATION=int(os.getenv('STORY_SECONDS','10'))
MAX_DOWNLOAD=20*1024*1024
PAGE=8
CONTACT_RE=re.compile(r'^[A-Za-z][A-Za-z0-9_]{3,31}$')

def render_frame(photo, output):
    with Image.open(photo) as original:
        src=ImageOps.exif_transpose(original).convert('RGB')
        scale=min(1080/src.width,1920/src.height)
        src=src.resize((round(src.width*scale),round(src.height*scale)),Image.Resampling.LANCZOS)
        canvas=Image.new('RGB',(1080,1920),(7,13,29))
        canvas.paste(src,((1080-src.width)//2,(1920-src.height)//2))
    layer=Image.new('RGBA',canvas.size,(0,0,0,0))
    d=ImageDraw.Draw(layer)
    font=ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',30)
    d.text((540,round(1920*.83)), 'VIP access ↗', font=font, anchor='mm', fill=(255,255,255,235), stroke_width=1,stroke_fill=(0,0,0,180))
    Image.alpha_composite(canvas.convert('RGBA'),layer).convert('RGB').save(output,quality=96,subsampling=0)

async def run_process(*args, timeout=150):
    p=await asyncio.create_subprocess_exec(*map(str,args),stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
    try: out,err=await asyncio.wait_for(p.communicate(),timeout)
    except asyncio.TimeoutError:
        p.kill(); await p.communicate(); raise RuntimeError('Media processing timed out')
    if p.returncode: raise RuntimeError('Invalid or unsupported media: '+err.decode(errors='replace')[-350:])
    return out

async def render_video(photo,audio,output):
    frame=Path(output).with_suffix('.jpg')
    await asyncio.to_thread(render_frame,photo,frame)
    try:
        await run_process('ffmpeg','-hide_banner','-loglevel','error','-y','-loop','1','-framerate','30','-i',frame,'-stream_loop','-1','-i',audio,'-map','0:v:0','-map','1:a:0','-t',str(DURATION),'-c:v','libx264','-preset','fast','-crf','20','-pix_fmt','yuv420p','-threads','2','-c:a','aac','-b:a','160k','-af','afade=t=out:st='+str(max(0,DURATION-.35))+':d=0.35','-movflags','+faststart',output)
        if Path(output).stat().st_size>30_000_000: raise RuntimeError('Story exceeds Telegram 30 MB limit')
    finally: frame.unlink(missing_ok=True)

class DB:
    def __init__(self,path):
        self.c=sqlite3.connect(path); self.c.row_factory=sqlite3.Row
        self.c.executescript('''PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS music (id INTEGER PRIMARY KEY, unique_id TEXT UNIQUE, name TEXT, path TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY, message_id INTEGER UNIQUE, photo TEXT, caption TEXT, state TEXT, channel INTEGER, contact TEXT, music_id INTEGER, random_id INTEGER, story_id INTEGER, error TEXT);
        ''')
        self.c.commit()
    def get(self,k,default=None):
        r=self.c.execute('SELECT value FROM settings WHERE key=?',(k,)).fetchone(); return r[0] if r else default
    def set(self,k,v):
        self.c.execute('INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(k,str(v))); self.c.commit()
    def exec(self,q,args=()):
        r=self.c.execute(q,args); self.c.commit(); return r
    def one(self,q,args=()): return self.c.execute(q,args).fetchone()
    def all(self,q,args=()): return self.c.execute(q,args).fetchall()
    def active(self): return self.one("SELECT * FROM jobs WHERE state IN ('caption','music','publishing','failed') ORDER BY id LIMIT 1")

class Bot:
    def __init__(self,http,tg,db,token,owner):
        self.http=http; self.tg=tg; self.db=db; self.owner=owner
        self.base='https://api.telegram.org/bot'+token+'/'; self.filebase='https://api.telegram.org/file/bot'+token+'/'
    async def api(self,method,**data):
        async with self.http.post(self.base+method,json=data,timeout=aiohttp.ClientTimeout(total=75)) as response:
            body=await response.json()
            if not body.get('ok'): raise RuntimeError('Bot API '+method+': '+str(body.get('description','unknown error')))
            return body['result']
    async def say(self,text,rows=None):
        args={'chat_id':self.owner,'text':text}
        if rows: args['reply_markup']={'inline_keyboard':[[{'text':t,'callback_data':c} for t,c in row] for row in rows]}
        return await self.api('sendMessage',**args)
    async def download(self,file,dest):
        if file.get('file_size',0)>MAX_DOWNLOAD: raise ValueError('Please send a file smaller than 20 MB.')
        info=await self.api('getFile',file_id=file['file_id'])
        if not info.get('file_path'): raise RuntimeError('Telegram did not return a download path')
        tmp=dest.with_suffix('.part')
        try:
            async with self.http.get(self.filebase+info['file_path'],timeout=aiohttp.ClientTimeout(total=120)) as resp:
                resp.raise_for_status(); size=0
                with tmp.open('wb') as f:
                    async for chunk in resp.content.iter_chunked(65536):
                        size+=len(chunk)
                        if size>MAX_DOWNLOAD: raise ValueError('File exceeds 20 MB.')
                        f.write(chunk)
            tmp.replace(dest)
        finally: tmp.unlink(missing_ok=True)
    async def channels(self):
        result=[]
        async for d in self.tg.iter_dialogs():
            e=d.entity
            if isinstance(e,types.Channel) and e.broadcast and (e.creator or (e.admin_rights and e.admin_rights.post_stories)):
                result.append((utils.get_peer_id(e),d.name))
        return result
    async def choose_channel(self):
        if self.tg is None: return await self.say('Publishing account not connected yet. Use /channel @channel_username or /channel -100... to save your destination. The bot must be a member to verify it.')
        if self.db.active(): return await self.say('Finish or cancel the current story before changing channels.')
        channels=await self.channels()
        if not channels: return await self.say('No eligible channels. Make the connected Telegram account an admin with Post Stories permission.')
        for i in range(0,len(channels),20):
            await self.say('Choose the destination channel:', [[(name[:60],f'ch:{cid}')] for cid,name in channels[i:i+20]])
    async def save_music(self,file):
        uid=file['file_unique_id']; existing=self.db.one('SELECT * FROM music WHERE unique_id=?',(uid,))
        if existing: return await self.say('Already in your music catalog: '+existing['name'])
        name=' — '.join(x for x in (file.get('performer'),file.get('title')) if x) or file.get('file_name') or 'Audio '+uid[-8:]
        dest=ROOT/'music'/f'{secrets.token_hex(12)}.audio'
        try:
            await self.download(file,dest)
            stream=await run_process('ffprobe','-v','error','-select_streams','a:0','-show_entries','stream=codec_type','-of','csv=p=0',dest,timeout=30)
            if b'audio' not in stream: raise ValueError('No audio track found.')
            self.db.exec('INSERT INTO music(unique_id,name,path) VALUES (?,?,?)',(uid,name,str(dest)))
        except Exception:
            dest.unlink(missing_ok=True); raise
        await self.say('Music saved permanently: '+name)
        job=self.db.active()
        if job and job['state']=='music': await self.music_menu(job['id'])
    async def music_menu(self,jid=None,page=0):
        tracks=self.db.all('SELECT id,name FROM music ORDER BY id DESC LIMIT ? OFFSET ?',(PAGE+1,page*PAGE))
        if not tracks: return await self.say('No music here yet. Send an MP3, M4A, WAV or other audio file; it will appear here.')
        rows=[[(r['name'][:60],f'm:{jid}:{r["id"]}' if jid else f'info:{r["id"]}')] for r in tracks[:PAGE]]
        nav=[]
        if page: nav.append(('‹ Previous',f'pg:{jid or 0}:{page-1}'))
        if len(tracks)>PAGE: nav.append(('Next ›',f'pg:{jid or 0}:{page+1}'))
        if nav: rows.append(nav)
        await self.say('Choose background music (newest first):' if jid else 'Saved music catalog:',rows)
    async def photo(self,m,file):
        if self.db.one('SELECT id FROM jobs WHERE message_id=?',(m['message_id'],)): return
        if self.db.active(): return await self.say('A story is still in progress. Finish it or /cancel before sending another photo.')
        channel=self.db.get('channel'); contact=self.db.get('contact')
        if not channel or not contact: return await self.say('First use /channel and /contact @your_username to configure the destination and VIP link. Then resend the photo.')
        dest=ROOT/'photos'/f'{secrets.token_hex(12)}.image'; await self.download(file,dest)
        try:
            with Image.open(dest) as im: im.verify()
        except Exception:
            dest.unlink(missing_ok=True); raise ValueError('Invalid photo.')
        caption=(m.get('caption') or '').strip()
        if len(caption)>200: dest.unlink(missing_ok=True); return await self.say('Please resend the photo with a caption of at most 200 characters.')
        jid=self.db.exec('INSERT INTO jobs(message_id,photo,caption,state,channel,contact,random_id) VALUES(?,?,?,?,?,?,?)',(m['message_id'],str(dest),caption,'music' if caption else 'caption',int(channel),contact,secrets.randbits(63))).lastrowid
        if caption: return await self.music_menu(jid)
        await self.say('Photo received. Write the caption, or choose a template and enter the date.',[[('Results from…',f'cap:{jid}:results'),('Signals from…',f'cap:{jid}:signals')],[('Custom caption',f'cap:{jid}:custom')]])
    async def publish(self,jid,mid):
        job=self.db.active()
        if not job or job['id']!=jid or job['state'] not in ('music','failed'): return await self.say('This story selection is no longer active.')
        if job['state']=='failed' and job['music_id']!=mid: return await self.say('Retry uses the original selected music. Use /cancel after verifying the channel.')
        track=self.db.one('SELECT * FROM music WHERE id=?',(mid,))
        if not track: return await self.say('Track no longer exists.')
        self.db.exec("UPDATE jobs SET state='publishing',music_id=?,error=NULL WHERE id=?",(mid,jid))
        try:
            if self.tg is None:
                self.db.exec("UPDATE jobs SET state='failed',error='Publishing account not connected' WHERE id=?",(jid,))
                return await self.say('Photo, caption and music saved. Channel publishing is not authorized yet. After the Telegram publishing account is connected, use /retry.')
            await self.say('Publishing this story with: '+track['name'])
            # Refresh dialogs after restart so channel access hashes are cached.
            await self.channels()
            peer=await self.tg.get_input_entity(job['channel'])
            await self.tg(functions.stories.CanSendStoryRequest(peer=peer))
            with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
                video=Path(tmp)/'story.mp4'; await render_video(job['photo'],track['path'],video)
                handle=await self.tg.upload_file(str(video))
                media=types.InputMediaUploadedDocument(file=handle,mime_type='video/mp4',attributes=[types.DocumentAttributeVideo(duration=float(DURATION),w=1080,h=1920,supports_streaming=True)],force_file=False)
                area=types.MediaAreaUrl(coordinates=types.MediaAreaCoordinates(x=50.,y=83.,w=34.,h=5.,rotation=0.,radius=0.),url='https://t.me/'+job['contact'])
                result=await self.tg(functions.stories.SendStoryRequest(peer=peer,media=media,privacy_rules=[types.InputPrivacyValueAllowAll()],random_id=job['random_id'],period=86400,caption=job['caption'],media_areas=[area],pinned=False))
                sid=next((u.id for u in getattr(result,'updates',[]) if isinstance(u,types.UpdateStoryID) and u.random_id==job['random_id']),None)
                if sid is None: raise RuntimeError('Telegram returned no confirmed story ID. Check your channel before retrying.')
                self.db.exec("UPDATE jobs SET state='done',story_id=? WHERE id=?",(sid,jid))
            Path(job['photo']).unlink(missing_ok=True)
        except Exception as e:
            self.db.exec("UPDATE jobs SET state='failed',error=? WHERE id=? AND state='publishing'",(type(e).__name__,jid))
            log.warning('Job %s failed: %s',jid,type(e).__name__)
            return await self.say('Story not confirmed. Check the channel before /retry. Error: '+type(e).__name__)
        await self.say(f'Story published successfully (ID {sid}). Send your next photo.')
    async def callback(self,c):
        if c['from']['id']!=self.owner: return
        await self.api('answerCallbackQuery',callback_query_id=c['id'])
        data=c.get('data','').split(':'); kind=data[0]; job=self.db.active()
        if kind=='ch':
            if self.tg is None: return await self.say('Publishing account not connected.')
            if job: return await self.say('Finish current story first.')
            cid=int(data[1]); allowed=dict(await self.channels())
            if cid not in allowed: return await self.say('Channel not eligible.')
            try: await self.tg(functions.stories.CanSendStoryRequest(peer=await self.tg.get_input_entity(cid)))
            except Exception as e: return await self.say('Channel cannot publish stories: '+type(e).__name__)
            self.db.set('channel',cid); await self.say('Destination saved: '+allowed[cid]); return
        if kind=='pg':
            jid=int(data[1]); page=int(data[2])
            if page<0 or (jid and (not job or job['id']!=jid or job['state']!='music')): return
            return await self.music_menu(jid or None,page)
        if kind=='info':
            t=self.db.one('SELECT name FROM music WHERE id=?',(int(data[1]),))
            return await self.say(t['name'] if t else 'Track unavailable')
        if kind=='cap' and job and job['id']==int(data[1]) and job['state']=='caption':
            self.db.set('caption_mode',data[2]); return await self.say('Enter your full custom caption.' if data[2]=='custom' else 'Enter the date, e.g. December 5.')
        if kind=='m':
            if not job or job['state']!='music': return await self.say('Selection expired. Use /retry only after checking the channel.')
            return await self.publish(int(data[1]),int(data[2]))
    async def message(self,m):
        if m.get('from',{}).get('id')!=self.owner or m['chat']['type']!='private': return
        text=(m.get('text') or '').strip(); job=self.db.active()
        if not self.db.get('contact') and m.get('from',{}).get('username'): self.db.set('contact',m['from']['username'])
        if text.startswith('/'):
            cmd,_,arg=text.partition(' '); cmd=cmd.split('@')[0].lower(); arg=arg.strip()
            if cmd in ('/start','/help'):
                return await self.say('Results Story Uploader\nSend one photo, caption and choose a track. Send audio anytime to add music.\n/channel — choose channel\n/contact @username — VIP contact\n/music — catalog\n/status — current story\n/cancel — cancel draft\n/retry — retry unconfirmed publication')
            if cmd=='/channel':
                if self.tg is not None or not arg: return await self.choose_channel()
                if job: return await self.say('Finish current story first.')
                if not (arg.startswith('@') or re.fullmatch(r'-100\d+',arg)): return await self.say('Use /channel @channel_username or /channel -100...')
                chat=await self.api('getChat',chat_id=int(arg) if arg.startswith('-100') else arg)
                if chat.get('type')!='channel': return await self.say('Destination must be a channel.')
                self.db.set('channel',chat['id']); return await self.say('Destination saved: '+chat.get('title',str(chat['id']))+' (publishing authorization pending).')
            if cmd=='/contact':
                if job: return await self.say('Finish current story before changing contact.')
                name=arg.removeprefix('@')
                if not CONTACT_RE.fullmatch(name): return await self.say('Use /contact @your_personal_username')
                if self.tg is None:
                    if name.lower()!=m.get('from',{}).get('username','').lower(): return await self.say('While setup is pending, use your own Telegram username.')
                else:
                    entity=await self.tg.get_entity(name)
                    if not isinstance(entity,types.User) or entity.bot: return await self.say('That username must belong to a personal Telegram account.')
                self.db.set('contact',name); return await self.say('VIP contact saved: https://t.me/'+name)
            if cmd=='/music': return await self.music_menu(job['id'] if job and job['state']=='music' else None)
            if cmd=='/status': return await self.say('Current story: '+(job['state'] if job else 'none')+'\nChannel: '+str(self.db.get('channel','not selected'))+'\nContact: '+str(self.db.get('contact','not set')))
            if cmd=='/cancel':
                if not job: return await self.say('No active story.')
                if job['state']=='failed' and arg!='confirm': return await self.say('Check whether the story already appeared in the channel, then use /cancel confirm.')
                self.db.exec("UPDATE jobs SET state='cancelled' WHERE id=?",(job['id'],)); Path(job['photo']).unlink(missing_ok=True); self.db.set('caption_mode','custom'); return await self.say('Draft cancelled. Send the next photo.')
            if cmd=='/retry':
                if job and job['state']=='failed': return await self.publish(job['id'],job['music_id'])
                return await self.say('No failed story to retry.')
            return await self.say('Unknown command. /help')
        doc=m.get('document',{}); mime=doc.get('mime_type','')
        ext=Path(doc.get('file_name','')).suffix.lower()
        audio=m.get('audio') or m.get('voice') or (doc if mime.startswith('audio/') or ext in ('.mp3','.m4a','.wav','.aac','.ogg','.flac','.opus') else None)
        if audio: return await self.save_music(audio)
        if m.get('photo'):
            if not job: self.db.set('caption_mode','custom')
            return await self.photo(m,m['photo'][-1])
        if mime.startswith('image/') or ext in ('.png','.jpg','.jpeg','.webp'):
            if not job: self.db.set('caption_mode','custom')
            return await self.photo(m,doc)
        if text and job and job['state']=='caption':
            mode=self.db.get('caption_mode','custom'); caption={'results':'Results from ','signals':'Signals from '}.get(mode,'')+text
            if len(caption)>200: return await self.say('Caption must be at most 200 characters.')
            self.db.exec("UPDATE jobs SET caption=?,state='music' WHERE id=?",(caption,job['id'])); self.db.set('caption_mode','custom'); return await self.music_menu(job['id'])
        await self.say('Send one photo or an audio file. /help')
    async def loop(self):
        self.db.exec("UPDATE jobs SET state='failed',error='Interrupted during publishing; verify channel before retry.' WHERE state='publishing'")
        await self.api('deleteWebhook',drop_pending_updates=False)
        me=await self.api('getMe')
        log.info('Telegram bot polling active: @%s; channel publishing: %s',me.get('username'), 'connected' if self.tg else 'authorization pending')
        offset=int(self.db.get('offset','0'))
        while True:
            try:
                updates=await self.api('getUpdates',offset=offset,timeout=45,allowed_updates=['message','callback_query'])
                for u in updates:
                    try:
                        if 'message' in u: await self.message(u['message'])
                        elif 'callback_query' in u: await self.callback(u['callback_query'])
                    except Exception as e:
                        log.warning('Update error: %s',type(e).__name__)
                        try: await self.say('Could not complete action: '+type(e).__name__)
                        except Exception: pass
                    offset=u['update_id']+1; self.db.set('offset',offset)
            except Exception as e:
                log.warning('Polling issue: %s',type(e).__name__); await asyncio.sleep(5)

async def main():
    if not 5<=DURATION<=30: raise SystemExit('STORY_SECONDS must be 5–30')
    for folder in ('music','photos'): (ROOT/folder).mkdir(parents=True,exist_ok=True)
    db=DB(ROOT/'catalog.sqlite3')
    channel=os.getenv('DEFAULT_CHANNEL_ID','').strip()
    if channel and not db.get('channel'):
        if not re.fullmatch(r'-100\d+',channel): raise SystemExit('Invalid DEFAULT_CHANNEL_ID')
        db.set('channel',channel)
    missing=[key for key in ('BOT_TOKEN','OWNER_ID') if not os.getenv(key)]
    if missing:
        log.warning('Setup mode: missing required variables: %s', ', '.join(missing))
        while True: await asyncio.sleep(3600)
    name=os.getenv('CONTACT_USERNAME','').removeprefix('@')
    if name and not CONTACT_RE.fullmatch(name): raise SystemExit('Invalid CONTACT_USERNAME')
    tg=None
    if all(os.getenv(key) for key in ('TG_API_ID','TG_API_HASH','TG_SESSION')):
        try:
            tg=TelegramClient(StringSession(os.environ['TG_SESSION']),int(os.environ['TG_API_ID']),os.environ['TG_API_HASH'])
            await tg.connect()
            if not await tg.is_user_authorized() or (await tg.get_me()).bot: raise RuntimeError('Invalid personal user session')
            if name and not db.get('contact'):
                target=await tg.get_entity(name)
                if not isinstance(target,types.User) or target.bot: raise RuntimeError('Invalid contact username')
                db.set('contact',name)
        except Exception as e:
            log.warning('Publishing account unavailable: %s',type(e).__name__)
            if tg: await tg.disconnect()
            tg=None
    else:
        log.warning('Channel publishing authorization pending. Chat and music catalog are available.')
    try:
        async with aiohttp.ClientSession() as http:
            bot=Bot(http,tg,db,os.environ['BOT_TOKEN'],int(os.environ['OWNER_ID']))
            await bot.loop()
    finally:
        if tg: await tg.disconnect()

if __name__=='__main__': asyncio.run(main())
