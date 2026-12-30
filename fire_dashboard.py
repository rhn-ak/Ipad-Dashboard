#!/usr/bin/env python3
"""Local Fire tablet dashboard v16.2. Run with python fire_dashboard.py.
The standalone server uses port 8080. Fire Panel manages its private copy on port 8787.
Weather from Open-Meteo (https://open-meteo.com/, CC BY 4.0), with local
unit conversions, city selection, rounded values and rain + showers totals.
Weather fields interpolated from model samples. Map outlines from Natural Earth, simplified in a Muscat-centred projection.
"""
import ast
import csv
import io
import stat
import calendar as pycal
import datetime as dt
import getpass
import hashlib
import hmac
import json
import math
import os
import re
import sys
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError

PANEL_HOST_PROTOCOL = 1
IN_PANEL = bool(os.environ.get('FIRE_PANEL_HOME'))
PORT = 8787 if IN_PANEL else 8080
ORIGIN = 'http://127.0.0.1:'+str(PORT)
host_stop = threading.Event()
ROOT = Path.home() / '.fire_dashboard'
ROOT.mkdir(mode=0o700, exist_ok=True)
CONFIG = ROOT / 'config.json'
CACHE = ROOT / 'cache.json'
HABITS = ROOT / 'habits.json'
MONTH_CACHE = ROOT / 'calendar_months.json'

# Local, opt-in update protocol. Keep these two constants in future releases.
DASHBOARD_VERSION = '16.2'
DASHBOARD_UPDATE_PROTOCOL = 1
DOWNLOADS = ROOT/'downloads' if IN_PANEL else Path('/sdcard/Download')
if IN_PANEL:DOWNLOADS.mkdir(exist_ok=True)
ACTIVE_SCRIPT = Path.home() / 'fire_dashboard.py'
UPDATE_PENDING = ROOT / 'update_pending.py'
UPDATE_BACKUP = ROOT / 'update_previous.py'
UPDATE_STATUS = ROOT / 'update_status.json'
UPDATE_LIMIT = 4 * 1024 * 1024
# Keep major releases as integers. Quote fixes, e.g. DASHBOARD_VERSION = '14.10'.
# Order each part numerically so that 14.10 comes after 14.9.
VERSION_FORMAT = r'[1-9][0-9]{0,5}(?:\.[1-9][0-9]{0,5})?'
UPDATE_NAME = re.compile(r'fire_dashboard_v('+VERSION_FORMAT+r')(?:\s*\([0-9]+\))?\.py')


def version_key(v):
    if type(v) not in (str,int) or not re.fullmatch(VERSION_FORMAT,str(v)):
        raise ValueError('Invalid dashboard version.')
    return tuple(map(int,str(v).split('.')))


def version_label(parts):
    return parts[0] if len(parts)==1 else '.'.join(map(str,parts))

update_guard = threading.Lock()
update_started = False


def update_candidate():
    """Return the highest version above this release, never an arbitrary path."""
    try:
        candidates = []
        for path in DOWNLOADS.iterdir():
            match = UPDATE_NAME.fullmatch(path.name)
            if not match or version_key(match[1]) <= version_key(DASHBOARD_VERSION):
                continue
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= UPDATE_LIMIT:
                    continue
                candidates.append((version_key(match[1]), info.st_mtime_ns, path.name, info.st_size))
            except OSError:
                continue
        if not candidates:
            return None, True
        version, modified, name, size = max(candidates)
        return {'version': version_label(version), 'name': name, 'size': size,
                'id': hashlib.sha256(f'{name}:{modified}:{size}'.encode()).hexdigest()}, True
    except OSError:
        return None, False


def update_status():
    candidate, readable = update_candidate()
    status = read_json(UPDATE_STATUS)
    if status.get('state') == 'installing' and time.time() - status.get('at', 0) > 90:
        status = {'state': 'interrupted', 'message': 'The previous update did not report completion. Check the running version before retrying.'}
    return {'version': DASHBOARD_VERSION, 'candidate': candidate, 'downloads_access': readable,
            'stable_install': Path(__file__).resolve() == ACTIVE_SCRIPT.resolve(),
            'result': status, 'build':GH_HASH, 'remote':bool(gh.get('pending')),
            'panel_build':(gh.get('panel') or {}).get('build',0)}


def _write_private(path, content):
    tmp = path.with_suffix('.writing')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'wb') as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# The worker is launched as a separate Python process and survives the old HTTP server.
# It only starts the validated local release; on a failed health check it restores
# the private copy of the previous release.
UPDATE_WORKER = r"""
import http.client, json, os, shutil, socket, subprocess, sys, time
from pathlib import Path
active, staged, backup, status, log = map(Path, sys.argv[1:6])
old, target = (int(v) if v.isdigit() else v for v in sys.argv[6:8])

def record(state, message):
    tmp = status.with_suffix('.worker-tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump({'state': state, 'message': message, 'at': time.time(), 'target': target}, f)
    os.replace(tmp, status)

def health():
    c = http.client.HTTPConnection('127.0.0.1', 8080, timeout=1)
    try:
        c.request('GET', '/api/update/health')
        r = c.getresponse()
        return json.loads(r.read()).get('version') if r.status == 200 else None
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        c.close()

def port_open():
    try:
        with socket.create_connection(('127.0.0.1',8080),timeout=.5):
            return True
    except OSError:
        return False

def launch():
    with log.open('ab') as out:
        return subprocess.Popen([sys.executable, str(active)], stdin=subprocess.DEVNULL,
                                stdout=out, stderr=out, start_new_session=True)

def healthy(proc, version):
    end = time.monotonic() + 18
    while time.monotonic() < end:
        if proc.poll() is not None:
            return False
        if health() == version:
            time.sleep(.4)
            return proc.poll() is None and health() == version
        time.sleep(.4)
    return False

def stop(proc):
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=4)

def restore():
    # Keep the backup for manual recovery as well.
    tmp = active.with_suffix('.restoring')
    shutil.copyfile(backup, tmp)
    os.chmod(tmp, 0o600)
    os.replace(tmp, active)

proc = None
replaced = False
try:
    end = time.monotonic() + 12
    while port_open() and time.monotonic() < end:
        time.sleep(.2)
    if port_open():
        record('failed', 'The previous server did not stop; no files were replaced.')
        sys.exit(1)
    os.replace(staged, active)
    replaced = True
    proc = launch()
    if not healthy(proc, target):
        raise RuntimeError('New release did not pass health check')
    record('installed', f'Version {target} installed successfully.')
except Exception:
    try:
        stop(proc)
        if replaced:
            restore()
        proc = launch()
        if healthy(proc, old):
            record('rolled_back', f'Update failed. Version {old} was restored.')
        else:
            stop(proc)
            record('failed', 'Could not restart the previous version. Open Termux and check dashboard.log.')
    except Exception:
        record('failed', 'Recovery failed. Open Termux and check dashboard.log.')
finally:
    try:
        staged.unlink(missing_ok=True)
    except OSError:
        pass
"""


def begin_dashboard_update(candidate_id):
    """Only invoked after same-origin and PIN session checks."""
    global update_started
    with update_guard:
        if update_started:
            raise ValueError('An update is already running.')
        if Path(__file__).resolve() != ACTIVE_SCRIPT.resolve():
            raise ValueError('Start fire_dashboard.py using the one-time updater first.')
        candidate, readable = update_candidate()
        if not readable or not candidate or candidate_id != candidate['id']:
            raise ValueError('The update file changed or is missing. Check for updates again.')
        path = DOWNLOADS / candidate['name']
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, 'rb') as f:
            before = os.fstat(f.fileno())
            if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= UPDATE_LIMIT:
                raise ValueError('Invalid update file.')
            fingerprint = hashlib.sha256(f'{path.name}:{before.st_mtime_ns}:{before.st_size}'.encode()).hexdigest()
            if fingerprint != candidate_id:
                raise ValueError('The file changed. Check for updates again.')
            release = f.read(UPDATE_LIMIT + 1)
            after = os.fstat(f.fileno())
        if len(release) != before.st_size or before.st_mtime_ns != after.st_mtime_ns or before.st_size != after.st_size:
            raise ValueError('The download is incomplete or changed. Try again.')
        if validate_release(release,path.name)!=candidate['version']:
            raise ValueError('The file and version do not match.')
        return stage_release(release,candidate)


def validate_release(release,name):
    try:
        tree = ast.parse(release, filename=name)
        compile(tree, name, 'exec')
    except (SyntaxError, ValueError, UnicodeError):
        raise ValueError('The new file is not valid Python. No changes made.')
    markers = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and type(node.value.value) in (int,str):
            for item in node.targets:
                if isinstance(item, ast.Name) and item.id in ('DASHBOARD_VERSION', 'DASHBOARD_UPDATE_PROTOCOL'):
                    markers[item.id] = node.value.value
    version=markers.get('DASHBOARD_VERSION',0)
    if markers.get('DASHBOARD_UPDATE_PROTOCOL')!=DASHBOARD_UPDATE_PROTOCOL:
        raise ValueError('This file is not a compatible dashboard release.')
    return version_label(version_key(version))


def stage_release(release,candidate):
        global update_started
        if IN_PANEL and b'PANEL_HOST_PROTOCOL = 1' not in release:
            raise ValueError('This dashboard update requires external hosting.')
        remember_update('dashboard',candidate['version'],hashlib.sha256(release).hexdigest())
        _write_private(UPDATE_BACKUP, ACTIVE_SCRIPT.read_bytes())
        _write_private(UPDATE_PENDING, release)
        save_json(UPDATE_STATUS, {'state': 'installing', 'target': candidate['version'],
                                  'at': time.time(), 'message': 'Installing and checking the new version…'})
        if IN_PANEL:
            update_started=True
            return {'ok':True,'target':candidate['version']}
        try:
            with (Path.home() / 'dashboard.log').open('ab') as out:
                subprocess.Popen([sys.executable, '-c', UPDATE_WORKER, str(ACTIVE_SCRIPT),
                                  str(UPDATE_PENDING), str(UPDATE_BACKUP), str(UPDATE_STATUS),
                                  str(Path.home() / 'dashboard.log'), str(DASHBOARD_VERSION),
                                  str(candidate['version'])], stdin=subprocess.DEVNULL,
                                 stdout=out, stderr=out, start_new_session=True)
        except OSError:
            save_json(UPDATE_STATUS, {'state': 'failed', 'message': 'Could not start the updater. No changes made.'})
            UPDATE_PENDING.unlink(missing_ok=True)
            raise
        update_started = True
        return {'ok': True, 'target': candidate['version']}





# The Android and standalone hosts share this document interface.
# The raw Android encryption key never leaves Android Keystore.
import base64
import secrets

class LocalVault:
    def __init__(self):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        self.path=ROOT/'FireUser.vault'
        keyfile=ROOT.parent/'.fire-dashboard.key'
        if not keyfile.exists():
            if self.path.exists():raise RuntimeError('The vault key is missing. Restore your existing key before opening this profile.')
            with os.fdopen(os.open(keyfile,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as f:
                f.write(AESGCM.generate_key(bit_length=256));f.flush();os.fsync(f.fileno())
        if keyfile.is_symlink() or keyfile.stat().st_mode & 0o077:raise PermissionError('Check vault key permissions.')
        self.cipher=AESGCM(keyfile.read_bytes())
        self.values=self.load() if self.path.is_file() else {}
        self.guard=threading.RLock()
    def load(self):
        data=self.path.read_bytes()
        if data[:4]!=b'FPV1':raise RuntimeError('Unknown vault format')
        return json.loads(self.cipher.decrypt(data[4:16],data[16:],b'FireUser.v1'))
    def read(self,name):
        with self.guard:return self.values.get(name)
    def write(self,name,value):
        self._commit({name:value})
    def _commit(self,updates):
        with self.guard:
            new=self.values.copy()
            for name,value in updates.items():
                if value is None:new.pop(name,None)
                else:new[name]=value
            nonce=secrets.token_bytes(12)
            record=self.cipher.encrypt(nonce,json.dumps(new,ensure_ascii=False).encode(),b'FireUser.v1')
            _write_private(self.path,b'FPV1'+nonce+record)
            if self.load()!=new:raise IOError('Could not verify the new vault')
            self.values=new
    def batch(self,raw):
        self._commit(json.loads(raw))
    def remove(self,name):self.write(name,None)

def open_store():
    if IN_PANEL:
        try:
            from java import jclass
        except ImportError:
            if sys.platform=='android' or hasattr(sys,'getandroidapilevel') or 'ANDROID_ROOT' in os.environ:raise
        else:
            return jclass('local.fire.panel.UserVault')
    return LocalVault()
vault=open_store()
# Installer state, public software release metadata and verification receipts contain no account details.
PLAIN={UPDATE_STATUS.name,'verified_updates.json','fire_releases.json'}
PRIVATE={'config.json','habits.json','before_csv.json','todo_account.json','google_tasks.json','fire_device.json','github.json',
         'calendar_months.json','cache.json','faith_cache.json','weather_regions.json','view.json'}
VIEW_FILE=ROOT/'view.json'
VIEW_KEYS={'fire_theme','fire_display_v7','fire_prayers_v1','fire_done_v1','fire_notice_v1','fire_cities_v1'}
VIEW_NONCE=secrets.token_hex(24)
view_lock=threading.Lock()
def migrate_private():
    for path in ROOT.glob('*.json'):
        if path.name not in PRIVATE and not path.name.startswith('hebcal-'):continue
        if path.is_symlink() or not path.is_file():raise IOError('Untrusted settings file')
        raw=path.read_text('utf-8')
        json.loads(raw)
        previous=vault.read(path.name)
        if previous is None:vault.write(path.name,raw)
        if str(vault.read(path.name))!=raw:
            raise RuntimeError('Existing data differs from its encrypted copy. No file was overwritten.')
        path.unlink()
migrate_private()

def read_json(path):
    if path.name not in PLAIN:
        value=vault.read(path.name)
        return {} if value is None else json.loads(str(value))
    try:return json.loads(path.read_text())
    except (OSError,ValueError):return {}

def save_json(path,data):
    raw=json.dumps(data,ensure_ascii=False,separators=(',',':'))
    if path.name in PLAIN:_write_private(path,raw.encode())
    else:vault.write(path.name,raw)

def save_view(payload):
    values=payload.get('values')
    if payload.get('nonce')!=VIEW_NONCE or not isinstance(values,dict) or not set(values)<=VIEW_KEYS:return False
    with view_lock:
        previous=read_json(VIEW_FILE)
        for key,value in values.items():
            if not isinstance(value,str) or len(value)>1024*1024:return False
            if key!='fire_theme':json.loads(value)
            if not payload.get('migration') or key not in previous:previous[key]=value
        save_json(VIEW_FILE,previous)
    return True


def pin_configured(cfg):
    return bool(cfg.get('pin_hash') and cfg.get('pin_salt'))


def set_pin(cfg, pin):
    salt = os.urandom(16).hex()
    h = hashlib.pbkdf2_hmac('sha256', pin.encode(), bytes.fromhex(salt), 200000).hex()
    cfg['pin_salt'] = salt
    cfg['pin_hash'] = h
    cfg['pin_length']=len(pin)


def verify_pin(cfg, pin):
    salt = cfg.get('pin_salt', '')
    expected = cfg.get('pin_hash', '')
    if not salt or not expected or not re.fullmatch(r'[0-9]{6,12}',pin):
        return False
    return hmac.compare_digest(hashlib.pbkdf2_hmac('sha256', pin.encode(), bytes.fromhex(salt), 200000).hex(), expected)


if not IN_PANEL and '--configure' in sys.argv:
    config = read_json(CONFIG)
    print('Press Enter to keep each existing value. Enter - to clear a value.')
    for key, label, secret in [
        ('calendar', 'Google private iCal URL', True),
        ('trello_key', 'Trello API key', True),
        ('trello_token', 'Trello READ-only token', True),
        ('trello_board', 'Trello board ID or short link', False),
    ]:
        value = (getpass.getpass if secret else input)(label + ': ').strip()
        if value == '-':
            config.pop(key, None)
        elif value:
            config[key] = value
    if not pin_configured(config):
        pin = getpass.getpass('Optional settings PIN (leave blank to skip): ').strip()
        if pin and re.fullmatch(r'[0-9]{6,12}', pin):
            set_pin(config, pin)
    save_json(CONFIG, config)
    print('Saved locally. Restart the dashboard server.')
    sys.exit(0)

config = read_json(CONFIG)
if 'pc' in config:
    config.pop('pc', None)
    save_json(CONFIG, config)
cache = read_json(CACHE)
if not cache.get('weather',{}).get('hours'):
    cache.pop('weather',None)  # A v6 cache has no forecast times.
lock = threading.Lock()
feed_lock = threading.Lock()

month_cache = read_json(MONTH_CACHE)
habits = read_json(HABITS)
if not habits.get('start'):
    habits = {'start': dt.date.today().replace(day=1).isoformat(), 'marks': {}, 'hijri': False}
    save_json(HABITS, habits)

from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs
import secrets

feed_store = {}
feed_mutexes = {}
def get_calendar_feed(url):
    key=hashlib.sha256(url.encode()).hexdigest()
    with feed_lock:
        mutex=feed_mutexes.setdefault(key,threading.Lock())
    with mutex:
        with feed_lock:
            old=feed_store.get(key)
        if old and time.monotonic()-old[0]<300:return old[1]
        raw=fetch(url)
        with feed_lock:
            feed_store[key]=(time.monotonic(),raw)
            while len(feed_store)>10:feed_store.pop(next(iter(feed_store)))
        return raw


def calendars():
    out=list(config.get('other_calendars',[]))
    if config.get('calendar'):
        out.insert(0,dict(id='main',name=config.get('calendar_name','My calendar'),url=config['calendar']))
    return out


def calendar_control(p):
    rows=calendars()
    action=p.get('action')
    if action!='list':
        if action=='add':
            address=str(p.get('address','')).strip()
            u=urlsplit(address)
            if u.scheme!='https' or u.netloc!='calendar.google.com' or not u.path.endswith('.ics') or len(address)>3000:
                raise ValueError('Enter a Google Calendar iCal address ending in .ics.')
            if any(x['url']==address for x in rows):raise ValueError('That calendar is already connected.')
            if len(rows)>=10:raise ValueError('You can connect up to ten calendars.')
            name=str(p.get('name','')).strip()[:40] or 'Calendar '+str(len(rows)+1)
            if '://' in name:raise ValueError('Use a short name for this calendar.')
            rows.append(dict(name=name,url=address,id=secrets.token_hex(8)))
        elif action=='remove':
            rows=[x for x in rows if x['id']!=p.get('id')]
        else:raise ValueError('Unknown action.')
        new=dict(config,calendar=rows[0]['url'] if rows else '',calendar_name=rows[0]['name'] if rows else '',
                 other_calendars=rows[1:])
        save_json(CONFIG,new)
        config.update(new)
        month_cache.clear()
        cache.pop('calendar',None)
        results.pop('calendar',None)
        save_json(MONTH_CACHE,month_cache)
        save_json(CACHE,cache)
        last['calendar']=-1e12
        with feed_lock:
            feed_store.clear()
            feed_mutexes.clear()
    return dict(ok=True,calendars=[dict(id=x['id'],name=x['name']) for x in calendars()])


def calendar_data(month=None, rows=None):
    rows=calendars() if rows is None else rows
    if not rows:return dict(state='unconfigured')
    def single(row):
        try:return read_calendar(month,row['url'])
        except Exception:return dict(state='error')
    with ThreadPoolExecutor(max_workers=min(4,len(rows))) as pool:
        feeds=list(pool.map(single,rows))
    merged={};partial=[];result=None
    for row,feed in zip(rows,feeds):
        if feed['state']=='dependency':return feed
        if feed['state']!='ok':
            partial.append(row['name'])
            continue
        if result is None:result=feed
        for event in feed['agenda']:
            event['source']=row['name']
            merged.setdefault((event['id'],event['start']),event)
    if result is None:raise OSError('Calendars unavailable')
    result['agenda']=sorted(merged.values(),key=lambda e:e['sort'])
    result['partial']=partial
    for cell in result['month']['cells']:
        if cell.get('iso'):
            events=[e['name'] for e in result['agenda'] if e['day']==cell['iso']]
            cell.update(has_events=bool(events),events=events[:3])
    return result


# Tracker data remains local. Preview is read-only and bound to both the file
# contents and existing marks, so a later import cannot silently change scope.
CSV_LIMIT = 256 * 1024
CSV_NAME = re.compile(r'tracker(?:[ _-][a-z0-9_-]+)?(?:\s*\(\d+\))?\.csv',re.I)
CSV_BACKUP = ROOT / 'before_csv.json'


def habit_change(payload):
    raw = payload.get('date')
    if not isinstance(raw,str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',raw):
        raise ValueError('Invalid date')
    day = dt.date.fromisoformat(raw)
    color = payload.get('color')
    if day.year < 1900 or day > dt.date.today() or color not in ('red','blue','clear'):
        raise ValueError('Select today or an earlier day.')
    marks = dict(habits.get('marks', {}))
    if color == 'clear':
        marks.pop(raw, None)
    else:
        marks[raw] = color
    return store_marks(marks)


def store_marks(marks):
    new = dict(habits, marks=marks)
    save_json(HABITS,new)
    habits.update(new)
    return {'ok':True,'habits':new}


def latest_csv():
    candidates = []
    try:
        for path in DOWNLOADS.iterdir():
            if not CSV_NAME.fullmatch(path.name):
                continue
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                candidates.append((info.st_mtime_ns,path))
    except OSError:
        return None
    return max(candidates)[1] if candidates else None


def parse_csv(content):
    if len(content) > CSV_LIMIT:
        raise ValueError('Choose a file under 256 KB.')
    text = content.decode('utf-8-sig')
    reader = csv.reader(io.StringIO(text),delimiter=';' if ';' in text.partition('\n')[0] else ',',strict=True)
    header = [s.strip().lower() for s in next(reader,[])]
    if header not in (['date','status'],['date','color'],['date','colour']):
        raise ValueError('The first row must be date,status.')
    rows = {}
    today = dt.date.today()
    for row in reader:
        n = reader.line_num
        if not any(s.strip() for s in row):
            continue
        if len(row)!=2:
            raise ValueError(f'Row {n} needs a date and a status.')
        key, color = (s.strip().lower() for s in row)
        try:
            if not re.fullmatch(r'\d{4}-\d\d-\d\d',key):
                raise ValueError()
            day = dt.date.fromisoformat(key)
        except ValueError:
            raise ValueError(f'Row {n} needs a valid YYYY-MM-DD date.')
        if day.year < 1900 or day > today:
            raise ValueError(f'Row {n} is outside the tracking period. Use dates through today.')
        if color not in ('red','blue'):
            raise ValueError(f'Row {n} must say blue or red.')
        if key in rows:
            raise ValueError(f'Duplicate date at row {n} ({key}).')
        rows[key] = color
    if not rows:
        raise ValueError('Add at least one dated row.')
    return rows


def fingerprint(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True).encode()).hexdigest()


def csv_action(payload):
    action = payload.get('action')
    marks = habits.get('marks',{})
    if action == 'status':
        path = latest_csv()
        backup = read_json(CSV_BACKUP)
        return {'ok':True,'name':path.name if path else '',
                'undo':bool(backup and backup.get('after')==fingerprint(marks))}
    if action == 'undo':
        backup = read_json(CSV_BACKUP)
        if not backup or backup.get('after')!=fingerprint(marks):
            raise ValueError('Marks have changed since import. Undo is unavailable.')
        return store_marks(backup['marks'])
    if action not in ('preview','apply'):
        raise ValueError('Unknown tracker action.')
    if isinstance(payload.get('text'),str):
        content = payload['text'].encode('utf-8')
        name = 'Selected CSV'
    else:
        path = latest_csv()
        if path is None:
            raise ValueError('No tracker.csv found. Choose a file instead.')
        name = path.name
        with os.fdopen(os.open(path,os.O_RDONLY | getattr(os,'O_NOFOLLOW',0) | os.O_NONBLOCK),'rb') as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise ValueError('Choose a regular CSV file.')
            content = f.read(CSV_LIMIT+1)
    rows = parse_csv(content)
    stamp = fingerprint([marks,rows,name])
    conflicts = sorted(k for k in rows if k in marks and marks[k]!=rows[k])
    fresh = sum(k not in marks for k in rows)
    if action=='preview':
        return {'ok':True,'stamp':stamp,'name':name,'new':fresh,'conflicts':len(conflicts),
                'examples':conflicts[:4],'first':min(rows),'last':max(rows),
                'blue':list(rows.values()).count('blue'),'red':list(rows.values()).count('red')}
    if payload.get('stamp')!=stamp:
        raise ValueError('The file or your history changed. Preview it again.')
    merged = dict(marks)
    for k,v in rows.items():
        if k not in marks or payload.get('replace') is True:
            merged[k] = v
    if merged!=marks:
        save_json(CSV_BACKUP,{'marks':marks,'after':fingerprint(merged)})
        return store_marks(merged)
    return {'ok':True,'habits':habits}


def fetch(url):
    if sleeping.is_set():
        raise OSError('Bedtime mode')
    with urlopen(Request(url, headers={'User-Agent': 'FireDashboard/16.2'}), timeout=8) as r:
        b = r.read(12_000_001)
        if len(b) > 12_000_000:
            raise ValueError('Response too large')
        return b


def next_month_start(d):
    return (d.replace(day=28) + dt.timedelta(days=4)).replace(day=1)


def normalize_date(value, tzinfo):
    if isinstance(value, dt.datetime):
        if value.tzinfo:
            value = value.astimezone(tzinfo)
        return value.date()
    return value


def read_calendar(month=None, url=None):
    url = config.get('calendar', '') if url is None else url
    if not url:
        return {'state': 'unconfigured'}
    p = urlsplit(url)
    if p.scheme != 'https' or p.hostname != 'calendar.google.com' or not p.path.endswith('.ics'):
        raise ValueError('Invalid Google Calendar feed')
    try:
        import icalendar
        import recurring_ical_events
    except ImportError:
        return {'state': 'dependency'}

    cal = icalendar.Calendar.from_ical(get_calendar_feed(url))
    now = dt.datetime.now().astimezone()
    today = now.date()

    month_start = month or today.replace(day=1)
    month_end = next_month_start(month_start)
    range_start = month_start if month else today
    range_end = month_end if month else today + dt.timedelta(days=21)
    agenda_events = recurring_ical_events.of(cal).between(range_start, range_end)
    agenda = []
    for e in agenda_events:
        if str(e.get('STATUS','')).upper()=='CANCELLED':continue
        start = e.decoded('DTSTART')
        if isinstance(start, dt.datetime):
            if start.tzinfo:
                start = start.astimezone(now.tzinfo)
            label = start.strftime('%a %d %b · %H:%M')
            key = start.isoformat()
            day_value = start.date().isoformat()
        else:
            label = start.strftime('%a %d %b') + ' · All day'
            key = start.isoformat()
            day_value = start.isoformat()
        end = e.decoded('DTEND') if e.get('DTEND') else None
        if end is None and e.get('DURATION'):
            end = start + e.decoded('DURATION')
        if isinstance(end, dt.datetime) and end.tzinfo:
            end = end.astimezone(now.tzinfo)
        if isinstance(start, dt.datetime) and start.tzinfo is None:
            start = start.replace(tzinfo=now.tzinfo)
        if isinstance(end, dt.datetime) and end.tzinfo is None:
            end = end.replace(tzinfo=now.tzinfo)
        agenda.append({
            'id': hashlib.sha256(str(e.get('UID') or e.get('SUMMARY','')).encode()).hexdigest()[:24],
            'name': str(e.get('SUMMARY', 'Untitled event')),
            'when': label,
            'sort': key,
            'day': day_value,
            'start': start.isoformat(),
            'end': end.isoformat() if end else None,
            'all_day': not isinstance(start, dt.datetime),
            'color': str(e.get('COLOR', '')),
        })
    agenda = sorted(agenda, key=lambda x: x['sort'])[:1500 if month else 150]

    month_events = recurring_ical_events.of(cal).between(month_start, month_end)
    event_map = {}
    for e in month_events:
        start = normalize_date(e.decoded('DTSTART'), now.tzinfo)
        event_map.setdefault(start.isoformat(), []).append(str(e.get('SUMMARY', 'Untitled event')))

    year = month_start.year
    month_num = month_start.month
    first_weekday, num_days = pycal.monthrange(year, month_num)
    # convert Monday-first to Sunday-first offset
    offset = (first_weekday + 1) % 7
    cells = []
    for _ in range(offset):
        cells.append({'blank': True})
    for d in range(1, num_days + 1):
        current = dt.date(year, month_num, d)
        iso = current.isoformat()
        cells.append({
            'blank': False,
            'day': d,
            'iso': iso,
            'is_today': current == today,
            'is_past': current < today,
            'has_events': iso in event_map,
            'events': event_map.get(iso, [])[:3],
        })
    while len(cells) % 7:
        cells.append({'blank': True})

    return {
        'state': 'ok',
        'agenda': agenda,
        'month': {
            'label': month_start.strftime('%B %Y'),
            'cells': cells,
        },
    }


def trello_data():
    key, token, board = (config.get(k, '') for k in ('trello_key', 'trello_token', 'trello_board'))
    if not all((key, token, board)):
        return {'state': 'unconfigured'}
    if not re.fullmatch(r'[A-Za-z0-9]+', board):
        raise ValueError('Use board ID or short link')
    base = 'https://api.trello.com/1/boards/' + quote(board, safe='')
    auth = {'key': key, 'token': token}
    lists = json.loads(fetch(base + '/lists?' + urlencode(dict(auth, filter='open', fields='name,pos'))))
    cards = json.loads(fetch(base + '/cards/open?' + urlencode(dict(auth, fields='name,idList,due,dueComplete,pos'))))
    return {
        'state': 'ok',
        'lists': [
            {
                'name': l['name'],
                'cards': [
                    {'name': c['name'], 'id':c.get('id',''), 'due': c.get('due'), 'done': c.get('dueComplete', False)}
                    for c in sorted(cards, key=lambda c: c.get('pos', 0)) if c['idList'] == l['id']
                ]
            }
            for l in sorted(lists, key=lambda l: l.get('pos', 0))
        ]
    }


# Locations are city centres. The two map layers use the same Muscat-centred
# azimuthal equidistant projection as the embedded Natural Earth basemaps.
MUSCAT = ('Muscat', 23.59, 58.41)
REGIONS = {
    500: [('Sohar',24.35,56.73), ('Nizwa',22.93,57.53), ('Sur',22.57,59.53),
          ('Duqm',19.67,57.70), ('Masirah',20.66,58.89), ('Ibri',23.23,56.52),
          ('Dubai',25.20,55.27), ('Abu Dhabi',24.45,54.38), ('Khasab',26.18,56.25),
          ('Jask',25.64,57.77), ('Chabahar',25.29,60.64), ('Gwadar',25.13,62.32),
          ('Fahud',22.35,56.48), ('Haima',19.96,56.28)],
    5000: [('Salalah',17.02,54.09), ('Riyadh',24.71,46.68), ('Karachi',24.86,67.01),
           ('Mumbai',19.08,72.88), ('Delhi',28.61,77.21), ('Dhaka',23.81,90.41),
           ('Colombo',6.93,79.86), ('Malé',4.18,73.51), ('Tehran',35.69,51.39),
           ('Tashkent',41.30,69.24), ('Istanbul',41.01,28.98), ('Cairo',30.04,31.24),
           ('Addis Ababa',9.03,38.74), ('Nairobi',-1.29,36.82), ('Mogadishu',2.05,45.32),
           ('Moscow',55.76,37.62), ('Almaty',43.24,76.89), ('Sana’a',15.37,44.19)]
}
OMAN = dt.timezone(dt.timedelta(hours=4))
MAP_CACHE = ROOT / 'weather_regions.json'
regional_cache = read_json(MAP_CACHE)
regional_locks = {r: threading.Lock() for r in REGIONS}
regional_save = threading.Lock()
regional_attempts = {}


def map_position(lat, lon):
    a, b, delta = map(math.radians, (MUSCAT[1], lat, lon - MUSCAT[2]))
    x = math.cos(b) * math.sin(delta)
    y = math.cos(a) * math.sin(b) - math.sin(a) * math.cos(b) * math.cos(delta)
    z = math.sin(a) * math.sin(b) + math.cos(a) * math.cos(b) * math.cos(delta)
    norm = math.hypot(x, y)
    distance = 6371.0088 * math.atan2(norm, z)
    scale = distance / norm if norm else 0
    return round(scale*x, 2), round(-scale*y, 2), round(distance)


WEATHER_KEYS = {'temp':'temperature_2m','code':'weather_code','day':'is_day',
                'wind':'wind_speed_10m','direction':'wind_direction_10m',
                'gust':'wind_gusts_10m','rain':'rain','showers':'showers',
                'humidity':'relative_humidity_2m','chance':'precipitation_probability'}


# Faith data is requested only from the open tab. Check-ins never leave the browser.
FAITH_CACHE = ROOT / 'faith_cache.json'
faith_cache = read_json(FAITH_CACHE)
faith_lock = threading.Lock()
faith_flights = {}
GST = dt.timezone(dt.timedelta(hours=4))
FAITH_CITIES = {p[0]:p[1:] for p in [MUSCAT]+REGIONS[500]+REGIONS[5000]
                if p[0] in ('Muscat','Nizwa','Sohar','Salalah','Sur')}
READINGS = {
    'old':['Psalm 23:1','Proverbs 3:5-6','Isaiah 40:31','Psalm 46:1','Micah 6:8','Psalm 119:105',
           'Joshua 1:9','Psalm 27:1','Proverbs 16:3','Isaiah 41:10','Psalm 34:8','Psalm 121:1-2',
           'Proverbs 15:1','Psalm 37:5','Numbers 6:24-26','Psalm 19:14','Psalm 56:3','Psalm 100:5',
           'Psalm 90:12','Ecclesiastes 3:1','Psalm 133:1','Isaiah 26:3','Psalm 118:24','Psalm 51:10',
           'Proverbs 17:17','Psalm 139:14','Isaiah 43:2','Psalm 62:1','Proverbs 4:23','Psalm 145:9','Psalm 16:8'],
    'new':['Matthew 5:9','John 14:27','Romans 12:12','Philippians 4:13','John 15:12','Matthew 6:34',
           'Romans 15:13','1 Corinthians 13:4','Galatians 5:22-23','Hebrews 11:1','Matthew 11:28',
           '1 Peter 5:7','James 1:19','Romans 12:21','Luke 6:31','Matthew 5:16','Colossians 3:14',
           'John 8:12','Ephesians 4:32','Philippians 4:6-7','Romans 8:28','John 3:16','Matthew 7:12',
           '2 Timothy 1:7','1 John 4:19','James 1:5','Romans 12:2','John 13:35','Hebrews 13:16',
           'Matthew 22:39','1 Thessalonians 5:16-18']
}


def search_places(p):
    text=p.get('query')
    if not isinstance(text,str) or not 2<=len(text.strip())<=80:raise ValueError()
    url='https://geocoding-api.open-meteo.com/v1/search?'+urlencode(dict(name=text.strip(),count=8,language='en',format='json'))
    places=[]
    for x in json.loads(fetch(url)).get('results',[]):
        if not x.get('timezone'):continue
        name=x['name']
        area=', '.join(dict.fromkeys(v for v in (x.get('admin1'),x.get('country')) if v and v!=name))
        places.append(dict(name=name,area=area,lat=round(x['latitude'],4),lon=round(x['longitude'],4),zone=x['timezone']))
    return dict(ok=True,places=places)


def location_key(p):
    loc=p.get('place')
    if not loc:
        lat,lon=FAITH_CITIES[p['city']]
        return lat,lon,'Asia/Muscat'
    if not isinstance(loc,dict):raise ValueError()
    lat,lon,zone=loc.get('lat'),loc.get('lon'),loc.get('zone')
    if not isinstance(zone,str) or not re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_+/\-]{0,69}',zone):raise ValueError()
    if type(lat) not in (float,int) or type(lon) not in (float,int) or not (-90<=lat<=90 and -180<=lon<=180):raise ValueError()
    return round(lat,4),round(lon,4),zone


def jewish_year(p):
    year=p.get('year')
    if type(year)!=int or not 1900<=year<=2100:raise ValueError()
    israel='on' if p.get('israel') is True else 'off'
    path=ROOT/f'hebcal-{year}-{israel}.json'
    old=read_json(path)
    if old and time.time()-old.get('at',0)<2592000:return old
    try:
        url='https://www.hebcal.com/hebcal?'+urlencode(dict(v=1,cfg='json',maj='on',min='on',mf='on',year=year,month='x',i=israel))
        events={}
        for item in json.loads(fetch(url))['items']:
            if item.get('category')=='holiday':
                events.setdefault(item['date'][:10],[]).append(item['title'][:90])
        data=dict(ok=True,events=events,at=time.time())
        with faith_lock:save_json(path,data)
        return data
    except Exception:
        return old or dict(ok=False)


def faith_clock(value):
    if 'T' in value:
        t=dt.datetime.fromisoformat(value)
        return t.hour*60+t.minute
    t=dt.datetime.strptime(value.split()[0],'%H:%M')
    return t.hour*60+t.minute


def faith_fetch(kind, day, place, variant, method):
    iso=day.isoformat()
    lat,lon,zone=place
    if kind=='islam':
        stamp=day.strftime('%d-%m-%Y')
        url='https://api.aladhan.com/v1/timings/'+stamp+'?'+urlencode(
            dict(latitude=lat,longitude=lon,method=method,school=int(variant=='hanafi'),timezonestring=zone))
        response=json.loads(fetch(url))['data']
        if response['date']['gregorian']['date']!=stamp:
            raise ValueError()
        timings=response['timings']
        h=response['date']['hijri']
        return dict(times=[faith_clock(timings[k]) for k in ('Fajr','Dhuhr','Asr','Maghrib','Isha')],
                    rise=faith_clock(timings['Sunrise']),sunset=faith_clock(timings['Sunset']),
                    hijri=f"{int(h['month']['number'])}-{int(h['day'])}",calendar=f"{int(h['day'])} {h['month']['en']} {int(h['year'])} AH",
                    event=' · '.join(h.get('holidays',[])[:2])[:90])
    if kind=='judaism':
        base='https://www.hebcal.com/'
        z=json.loads(fetch(base+'zmanim?'+urlencode(dict(cfg='json',latitude=lat,longitude=lon,tzid=zone,date=iso))))
        if z['date']!=iso:raise ValueError()
        h=json.loads(fetch(base+'converter?cfg=json&date='+iso+'&g2h=1'))
        t=z['times']
        return dict(times=[faith_clock(t[k]) for k in ('sunrise','minchaGedola',method)],
                    sunset=faith_clock(t['sunset']),shema=faith_clock(t['sofZmanShma'+variant]),
                    calendar=f"{int(h['hd'])} {h['hm']} {int(h['hy'])}",
                    event=' · '.join(h.get('events',[])[:2])[:90])
    n=day.toordinal()
    if variant=='both':variant=('old','new')[n%2];n//=2
    ref=READINGS[variant][n%len(READINGS[variant])]
    result=json.loads(fetch('https://bible-api.com/'+quote(ref.replace(' ','+'),safe='+:')+'?translation='+method))
    text=' '.join(result['text'].split())
    if not text or result.get('translation_id',method)!=method:raise ValueError()
    return dict(reference=result.get('reference') or ref,verse=text[:900],testament=variant)


def faith_data(p):
    kind=p.get('kind');city=p.get('city');variant=p.get('variant');method=p.get('method')
    allowed={'islam':(('standard','hanafi','shafii','maliki','hanbali'),('3','4','1','8')),
             'judaism':(('', 'MGA'),('tzeit85deg','tzeit42min','tzeit72min')),
             'christianity':(('old','new','both'),('web','kjv'))}
    if not all(isinstance(x,str) for x in [kind,city,variant,method,p.get('date')]):raise ValueError()
    day=dt.date.fromisoformat(p['date'])
    if (kind not in allowed or (not p.get('place') and city not in FAITH_CITIES) or variant not in allowed[kind][0]
            or method not in allowed[kind][1] or not -8<=(day-dt.datetime.now(dt.timezone.utc).date()).days<=8):
        raise ValueError()
    place=location_key(p)
    key='|'.join((kind,day.isoformat(),str(place) if kind!='christianity' else '',variant,method))
    with faith_lock:
        old=faith_cache.get(key)
        age=time.time()-old['at'] if old else float('inf')
        if old and (0<=age<60 or (0<=age<86400 and p.get('refresh') is not True)):
            return dict(ok=True,cached=True,**old)
        pending=faith_flights.get(key)
        if not pending:faith_flights[key]=threading.Event()
    if pending:
        pending.wait(18)
        with faith_lock:
            if key in faith_cache:return dict(ok=True,cached=True,**faith_cache[key])
        return dict(ok=False)
    try:
        data=faith_fetch(kind,day,place,variant,method)
        if sleeping.is_set():return dict(ok=False)
        fresh=dict(at=time.time(),data=data)
        with faith_lock:
            faith_cache[key]=fresh
            for k in sorted(faith_cache,key=lambda x:faith_cache[x]['at'])[:-80]:faith_cache.pop(k)
            try:save_json(FAITH_CACHE,faith_cache)
            except OSError:pass
        return dict(ok=True,**fresh)
    except Exception:
        return dict(ok=True,cached=True,stale=True,**old) if old else dict(ok=False)
    finally:
        with faith_lock:faith_flights.pop(key).set()


def weather_point(place, forecast):
    def record(section, i=None):
        def get(key):
            val = section.get(key)
            if i is None:
                return val
            return val[i] if isinstance(val, list) and i < len(val) else None
        values = {k:get(v) for k,v in WEATHER_KEYS.items()}
        rain, showers = values['rain'], values.pop('showers')
        values['rain'] = None if rain is None or showers is None else round(rain+showers, 2)
        values['time'] = get('time')
        return values
    current = forecast['current']
    row = record(current)
    hourly = forecast['hourly']
    row['hours'] = [record(hourly, i) for i, hour in enumerate(hourly['time'])
                    if hour > row['time']][:12]
    if row['temp'] is None or len(row['hours']) < 12:
        raise ValueError('Incomplete forecast')
    row['name'] = place[0]
    row['x'],row['y'],row['km'] = map_position(*place[1:])
    row['interval'] = current.get('interval',900)//60
    if 'daily' in forecast:
        row['high'] = forecast['daily']['temperature_2m_max'][0]
        row['low'] = forecast['daily']['temperature_2m_min'][0]
    return row


def forecasts(places, home=False):
    q = {'latitude':','.join(str(p[1]) for p in places),
         'longitude':','.join(str(p[2]) for p in places),
         'timezone':'Asia/Muscat', 'forecast_days':2,
         'current':','.join(v for k,v in WEATHER_KEYS.items() if k!='chance'),
         'hourly':','.join(WEATHER_KEYS.values())}
    if home:
        q['daily']='temperature_2m_max,temperature_2m_min'
    raw = json.loads(fetch('https://api.open-meteo.com/v1/forecast?' + urlencode(q)))
    rows = raw if isinstance(raw,list) else [raw]
    if len(rows)!=len(places):
        raise ValueError('Missing locations')
    return [weather_point(place, item) for place,item in zip(places,rows)]


def weather_data():
    return dict(forecasts([MUSCAT],True)[0], state='ok')


def map_samples(radius):
    # Inverse of map_position. Staggered rings fill gaps outside city clusters.
    origin, lon = math.radians(MUSCAT[1]), math.radians(MUSCAT[2])
    samples = []
    for fraction,count in ((0.40,8),(0.86,16)):
        arc = radius * fraction / 6371.0088
        for i in range(count):
            angle = 2*math.pi*(i+0.5)/count
            lat = math.asin(math.sin(origin)*math.cos(arc)+math.cos(origin)*math.sin(arc)*math.cos(angle))
            delta = math.atan2(math.sin(angle)*math.sin(arc)*math.cos(origin),
                               math.cos(arc)-math.sin(origin)*math.sin(lat))
            samples.append(('',round(math.degrees(lat),4),round(math.degrees(lon+delta),4)))
    return samples


def region_data(radius, refresh):
    # Never block Home or other connections while fetching a map. Collapse
    # concurrent requests and keep the last successful batch across restarts.
    key = str(radius)
    with regional_locks[radius]:
        old = regional_cache.get(key)
        age = time.time() - old['fetched'] if old else None
        if old and 0 <= age < (300 if refresh else 1800) and key not in regional_attempts:
            return old
        if time.monotonic()-regional_attempts.get(key,-1e9) >= 45:
            regional_attempts[key] = time.monotonic()
            try:
                places = [MUSCAT] + REGIONS[radius]
                try:
                    rows = forecasts(places + map_samples(radius))
                except (OSError,ValueError,TypeError,KeyError,IndexError):
                    rows = forecasts(places)
                new = {'state':'ok', 'points':rows[:len(places)], 'samples':rows[len(places):], 'fetched':time.time(),
                       'updated':dt.datetime.now(OMAN).strftime('%d %b %H:%M')}
                with regional_save:
                    regional_cache[key] = new
                    try:
                        save_json(MAP_CACHE,regional_cache)
                    except OSError:
                        pass
                regional_attempts.pop(key,None)
                return new
            except (OSError, ValueError, TypeError, KeyError, IndexError):
                pass
        return dict(old,state='stale') if old else {'state':'error'}


sources = {'calendar': (calendar_data, 300), 'trello': (trello_data, 180), 'weather': (weather_data, 900)}
results = {}
last = {}
busy = set()
sessions = {}
failed_attempts = []

def new_session():
    token = os.urandom(24).hex()
    sessions[token] = time.monotonic() + 300
    return token

def valid_session(token):
    return sessions.get(token, 0) > time.monotonic()


# Microsoft To Do uses delegated public-client device authorization. No secret or
# password is required. Refresh tokens are only stored in the private Termux home.
MS_FILE = ROOT / 'todo_account.json'
MS_SCOPE = 'offline_access https://graph.microsoft.com/Tasks.ReadWrite'
MS_GRAPH = 'https://graph.microsoft.com/v1.0/me/todo/lists'
ms_lock = threading.Lock()
ms_account = read_json(MS_FILE)
ms_flow = {}
ms_choices = []
ms_bearer = {}
ms_view = {'state':'loading' if ms_account.get('refresh') else 'unconfigured'}
ms_last = -1e9


class TodoError(Exception):
    pass


class MSNoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None


def ms_http(url, fields=None, bearer=None, body=None, method=None):
    headers = {'Accept':'application/json','User-Agent':'FireDashboard/10'}
    data = None
    if fields is not None:
        data = urlencode(fields).encode()
    if bearer:
        headers['Authorization'] = 'Bearer '+bearer
    if body is not None:
        headers['Content-Type'] = 'application/json'
        data = json.dumps(body).encode()
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with build_opener(MSNoRedirect()).open(req,timeout=10) as res:
            return json.loads(res.read(4_000_000))
    except HTTPError as exc:
        if fields is not None:
            try:
                err = json.loads(exc.read(32768))
                return {'error':err.get('error','unknown')}
            except (ValueError,AttributeError):
                pass
        if exc.code==401:
            ms_bearer.clear()
            raise TodoError('Microsoft session expired. Refresh or reconnect in Settings.')
        if exc.code==403:
            raise TodoError('Microsoft denied access. Check delegated Tasks.ReadWrite permission.')
        if exc.code==404:
            raise TodoError('List unavailable. Pick a list in Connections.')
        if exc.code==429:
            raise TodoError('Microsoft is busy. Try again in a few minutes.')
        raise TodoError('Microsoft rejected the request. Check your list and permissions.')


def ms_identity(tenant, endpoint, fields):
    if tenant not in ('common','consumers','organizations') and not ms_guid(tenant):
        raise TodoError('Use a directory ID or leave it blank.')
    return ms_http('https://login.microsoftonline.com/'+tenant+'/oauth2/v2.0/'+endpoint,fields=fields)


def ms_guid(text):
    return isinstance(text,str) and re.fullmatch(r'[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}',text)


def ms_commit(record):
    save_json(MS_FILE,record)
    ms_account.clear()
    ms_account.update(record)


def ms_token(auth, data):
    if not data.get('access_token'):
        if data.get('error') in ('invalid_grant','interaction_required'):
            raise TodoError('Sign in again through Settings → Connections.')
        raise TodoError('Sign-in failed. Check public client flows, account type and app permissions.')
    fresh = dict(auth,refresh=data.get('refresh_token') or auth.get('refresh'))
    if not fresh['refresh']:
        raise TodoError('Microsoft did not grant offline access. Reconnect and approve access.')
    ms_commit(fresh)
    ms_bearer.update(value=data['access_token'],until=time.monotonic()+int(data.get('expires_in',3600))-90)


def ms_access():
    if not ms_account.get('refresh'):
        raise TodoError('Connect Microsoft To Do in Settings first.')
    if time.monotonic()>=ms_bearer.get('until',0):
        ms_token(ms_account,ms_identity(ms_account['tenant'],'token',{
            'client_id':ms_account['client'],'scope':MS_SCOPE,'grant_type':'refresh_token',
            'refresh_token':ms_account['refresh']}))
    return ms_bearer['value']


def ms_pages(url):
    for _ in range(60):
        if not url:
            return
        # Only follow Graph pagination, never send a token to another host.
        if not isinstance(url,str) or not url.startswith('https://graph.microsoft.com/'):
            raise TodoError('Unexpected Microsoft page address.')
        page = ms_http(url,bearer=ms_access())
        yield from page['value']
        url = page.get('@odata.nextLink')
    if url:
        raise TodoError('Choose a smaller list for this dashboard.')


def ms_lists():
    options = [{'id':row['id'],'name':row.get('displayName','Tasks'),
                'default':row.get('wellknownListName')=='defaultList'}
               for row in ms_pages(MS_GRAPH) if row.get('id')]
    if not options:
        raise TodoError('No lists found. Open Microsoft To Do and create a list.')
    ms_choices[:] = options
    if not ms_account.get('list'):
        ms_select(next((v for v in options if v['default']),options[0]))


def ms_select(choice):
    global ms_view,ms_last
    ms_commit(dict(ms_account,list=choice['id'],name=choice['name']))
    ms_view={'state':'loading','name':choice['name'],'tasks':[]}
    ms_last=-1e9


def ms_url():
    return MS_GRAPH+'/'+quote(ms_account['list'],safe='')+'/tasks'


def ms_item(row):
    due=row.get('dueDateTime') or {}
    raw=due.get('dateTime') or ''
    if not raw:
        return None
    try:
        value=dt.datetime.fromisoformat(raw.replace('Z','+00:00'))
        if value.tzinfo is None and due.get('timeZone') in ('UTC','Etc/UTC'):
            value=value.replace(tzinfo=dt.timezone.utc)
        if value.tzinfo:
            value=value.astimezone()
        done=row.get('status')=='completed'
        if done and (not config.get('sync_done') or value.date()!=dt.date.today()):return None
        return {'id':row['id'],'title':row.get('title') or 'Task','date':value.date().isoformat(),'done':done}
    except ValueError:
        return None


def ms_sync(force=False):
    global ms_view,ms_last
    if sleeping.is_set() or not ms_account.get('refresh') or not ms_lock.acquire(blocking=False):
        return
    try:
        if not ms_account.get('refresh') or (not force and time.monotonic()-ms_last<180):
            return
        ms_last=time.monotonic()
        if not ms_account.get('list'):
            ms_lists()
        params=urlencode({'$select':'id,title,status,dueDateTime','$top':100})
        seen={}
        for task in ms_pages(ms_url()+'?'+params):
            item=ms_item(task)
            if item: seen[item['id']]=item
        ms_view={'state':'ok','name':ms_account['name'],'tasks':list(seen.values()),
                 'updated':dt.datetime.now().strftime('%H:%M')}
        ms_last=time.monotonic()
    except Exception as error:
        message=str(error) if isinstance(error,TodoError) else 'Microsoft To Do could not refresh.'
        ms_view=dict(ms_view,state='stale' if ms_view.get('updated') else 'error',message=message)
    finally:
        ms_lock.release()


def ms_info():
    return {'ok':True,'connected':bool(ms_account.get('refresh')),'client':ms_account.get('client',''),
            'tenant':ms_account.get('tenant','common'),'selected':ms_account.get('list',''),
            'name':ms_account.get('name',''),'lists':list(ms_choices)}


def ms_command(payload, session):
    global ms_view, ms_last
    action=payload.get('action')
    if action=='status':
        return ms_info()
    if action=='disconnect':
        vault.remove(MS_FILE.name)
        ms_account.clear()
        ms_bearer.clear()
        ms_flow.clear()
        ms_choices.clear()
        ms_view={'state':'unconfigured'}
        ms_last=-1e9
        return ms_info()
    if action=='start':
        client=str(payload.get('client','')).strip()
        tenant=str(payload.get('tenant','')).strip().lower() or 'common'
        if not ms_guid(client):
            raise TodoError('Enter the Application (client) ID from your Microsoft app registration.')
        code=ms_identity(tenant,'devicecode',{'client_id':client,'scope':MS_SCOPE})
        if not code.get('user_code') or not code.get('device_code'):
            raise TodoError('Check your application ID, account type and public client setting.')
        interval=max(5,int(code.get('interval',5)))
        ms_flow.clear()
        ms_flow.update(session=session,auth={'client':client,'tenant':tenant},code=code['device_code'],
                       interval=interval,next=time.monotonic()+interval,until=time.monotonic()+int(code['expires_in']))
        return {'ok':True,'code':code['user_code'],'delay':interval}
    if action=='cancel':
        if session==ms_flow.get('session'):
            ms_flow.clear()
        return ms_info()
    if action=='poll':
        now=time.monotonic()
        if ms_flow.get('session')!=session or now>=ms_flow.get('until',0):
            raise TodoError('Code expired. Start sign-in again.')
        if now < ms_flow['next']:
            return {'ok':True,'delay':ms_flow['interval']}
        auth=ms_flow['auth']
        result=ms_identity(auth['tenant'],'token',{'client_id':auth['client'],'device_code':ms_flow['code'],
            'grant_type':'urn:ietf:params:oauth:grant-type:device_code'})
        if result.get('error') in ('authorization_pending','slow_down'):
            if result['error']=='slow_down':
                ms_flow['interval']+=5
            ms_flow['next']=time.monotonic()+ms_flow['interval']
            return {'ok':True,'delay':ms_flow['interval']}
        ms_flow.clear()
        if not valid_session(session):
            raise TodoError('Unlock Settings and sign in again.')
        ms_token(auth,result)
        ms_choices.clear()
        ms_view={'state':'loading'}
        ms_last=-1e9
        ms_lists()
        return ms_info()
    if action=='lists':
        ms_lists()
        return ms_info()
    if action=='select':
        choice=next((x for x in ms_choices if x['id']==payload.get('list')),None)
        if not choice:
            raise TodoError('Refresh the available lists.')
        ms_select(choice)
        return ms_info()
    if action=='complete':
        ident=payload.get('id')
        target=payload.get('done')
        today=dt.date.today().isoformat()
        item=next((i for i in ms_view.get('tasks',[]) if i['id']==ident and i['date']==today),None)
        if (not config.get('sync_done') or not ms_account.get('list') or not item or type(target)!=bool or
                payload.get('date')!=today or not isinstance(ident,str) or ident in ('.','..')):
            raise TodoError('Refresh your tasks before checking this item.')
        if item.get('done',False)!=target:
            status='completed' if target else 'notStarted'
            reply=ms_http(ms_url()+'/'+quote(ident,safe=''),bearer=ms_access(),body={'status':status},method='PATCH')
            if reply.get('status')!=status:raise TodoError('Refresh to check whether the task changed.')
            item['done']=target
        return {'ok':True,'todo':dict(ms_view,sync_done=True)}
    if action=='add':
        title=payload.get('title')
        if not isinstance(title,str) or not 0<len(title.strip())<=255:
            raise TodoError('Enter a task of up to 255 characters.')
        if not ms_account.get('list') or payload.get('name')!=ms_account.get('name'):
            raise TodoError('Your list changed. Refresh before adding a task.')
        today=dt.date.today().isoformat()
        if payload.get('date')!=today:
            raise TodoError('Check the tablet date and reopen the task form.')
        body={'title':title.strip(),'dueDateTime':{'dateTime':today+'T12:00:00','timeZone':'UTC'}}
        # Never retry a creation automatically. A timeout could follow a successful write.
        item=ms_item(ms_http(ms_url(),bearer=ms_access(),body=body))
        if not item:
            raise TodoError('Check Microsoft To Do before retrying. The result could not be verified.')
        current=[v for v in ms_view.get('tasks',[]) if v['id']!=item['id']]
        ms_view=dict(ms_view,tasks=[item]+current)
        return {'ok':True,'todo':ms_view}
    raise TodoError('Unknown To Do action.')


def ms_request(payload):
    session=str(payload.get('token',''))
    try:
        with ms_lock:
            if payload.get('action') not in ('add','complete') and not valid_session(session):
                return {'ok':False,'error':'Unlock Settings first.'},403
            if payload.get('action')=='sync_done':
                global ms_last,ms_view
                flag=payload.get('enabled')
                if type(flag)!=bool:raise TodoError('Invalid completion option.')
                with lock:
                    save_json(CONFIG,dict(config,sync_done=flag))
                    config['sync_done']=flag
                    if not flag:ms_view=dict(ms_view,tasks=[x for x in ms_view.get('tasks',[]) if not x.get('done')])
                    ms_last=-1e9
                return {'ok':True,'todo':dict(ms_view,sync_done=flag)},200
            result=ms_command(payload,session)
            if 'todo' in result:result['todo']=dict(result['todo'],sync_done=bool(config.get('sync_done')))
        if payload.get('action') in ('poll','select','lists') and result.get('connected'):
            threading.Thread(target=ms_sync,daemon=True).start()
        return result,200
    except TodoError as err:
        return {'ok':False,'error':str(err)},400
    except Exception:
        msg='Could not contact Microsoft. Check your connection and try again.'
        if payload.get('action')=='add':
            msg='Could not confirm creation. Check Microsoft To Do before retrying.'
        return {'ok':False,'error':msg},502



# Optional read-only Google Tasks connection, separate from private iCal feeds.
import base64
GFILE=ROOT/'google_tasks.json'
GCALLBACK=ORIGIN+'/google/callback'
GSCOPE='https://www.googleapis.com/auth/tasks.readonly'
google_lock=threading.Lock()
google_flow={}
google_account=read_json(GFILE)
google_last=-1e10
google_view={'state':'loading' if google_account.get('refresh') else 'unconfigured'}


def google_http(path=None,token=None,**fields):
    if sleeping.is_set():raise OSError()
    if path is None:
        request=Request('https://oauth2.googleapis.com/token',data=urlencode(fields).encode())
    else:
        request=Request('https://tasks.googleapis.com/tasks/v1/'+path+'?'+urlencode(fields),
                        headers={'Authorization':'Bearer '+token})
    with build_opener(MSNoRedirect).open(request,timeout=8) as response:
        return json.loads(response.read(2000000))


def google_settings(p):
    global google_last,google_view
    with google_lock:
        action=p.get('action')
        if action=='disconnect':
            vault.remove(GFILE.name)
            google_account.clear();google_flow.clear()
            google_view={'state':'unconfigured'}
        elif action=='start':
            client=str(p.get('client','')).strip()
            secret=str(p.get('secret','')).strip()
            if not re.fullmatch(r'[a-zA-Z0-9_-]{5,160}\.apps\.googleusercontent\.com',client) or not 6<=len(secret)<=300:
                raise ValueError('Enter your web client ID and secret.')
            google_flow.clear()
            google_flow.update(client_id=client,client_secret=secret,state=secrets.token_urlsafe(28),
                               verifier=secrets.token_urlsafe(48),until=time.monotonic()+300,
                               ticket=secrets.token_hex(6),session=p['token'])
            return dict(ok=True,url=ORIGIN+'/google/start?key='+google_flow['ticket'])
        return dict(ok=True,connected=bool(google_account.get('refresh')))


def google_login(url):
    global google_last,google_view
    query=parse_qs(urlsplit(url).query)
    with google_lock:
        f=google_flow
        if time.monotonic()>f.get('until',0) or not valid_session(f.get('session','')):
            raise ValueError()
        if url.startswith('/google/start?'):
            if not f.get('ticket') or not hmac.compare_digest(query.get('key',[''])[0],f['ticket']):raise ValueError()
            f.pop('ticket')
            challenge=base64.urlsafe_b64encode(hashlib.sha256(f['verifier'].encode()).digest()).decode().rstrip('=')
            return 'https://accounts.google.com/o/oauth2/v2/auth?'+urlencode(dict(
                client_id=f['client_id'],scope=GSCOPE,redirect_uri=GCALLBACK,response_type='code',
                access_type='offline',prompt='consent',state=f['state'],code_challenge_method='S256',code_challenge=challenge))
        if 'ticket' in f or not secrets.compare_digest(f['state'],query.get('state',[''])[0]):raise ValueError()
        flow=f.copy();f.clear()
    creds=dict(client_id=flow['client_id'],client_secret=flow['client_secret'])
    result=google_http(**creds,code=query['code'][0],code_verifier=flow['verifier'],
                       grant_type='authorization_code',redirect_uri=GCALLBACK)
    if not result.get('refresh_token') or GSCOPE not in result.get('scope',GSCOPE).split():raise ValueError()
    with google_lock:
        if not valid_session(flow['session']) or sleeping.is_set() or google_flow:raise ValueError()
        creds.update(refresh=result['refresh_token'])
        save_json(GFILE,creds)
        google_account.clear();google_account.update(creds)
        google_last=-1e10;google_view={'state':'loading'}


google_busy=threading.Lock()
def google_sync(force=False):
    global google_last,google_view
    if not google_busy.acquire(False):return
    try:
        with google_lock:
            if not google_account or sleeping.is_set() or (not force and time.monotonic()-google_last<300):return
            account=dict(google_account);google_last=time.monotonic()
        try:
            access=google_http(client_id=account['client_id'],client_secret=account['client_secret'],
                               grant_type='refresh_token',refresh_token=account['refresh'])['access_token']
            def pages(path,**args):
                for _ in range(30):
                    if sleeping.is_set() or google_account!=account:raise OSError()
                    reply=google_http(path,access,maxResults=100,**args)
                    yield from reply.get('items',[])
                    if not reply.get('nextPageToken'):return
                    args['pageToken']=reply['nextPageToken']
                raise ValueError()
            today=dt.date.today()
            end=(today+dt.timedelta(days=42)).isoformat()
            tasks=[]
            for group in pages('users/@me/lists'):
                key=group['id']
                for task in pages('lists/'+quote(key,safe='')+'/tasks',showCompleted='false',
                                  dueMin=today.isoformat()+'T00:00:00Z',dueMax=end+'T00:00:00Z'):
                    due=(task.get('due') or '')[:10]
                    if due and not task.get('deleted') and task.get('status')!='completed':
                        tasks.append(dict(name=task.get('title') or 'Task',day=due,id=key+'/'+task['id'],
                                          list=group.get('title','Google Tasks'),all_day=True,start=due,google=True))
            view=dict(state='ok',tasks=tasks)
        except Exception:
            view=dict(google_view,state='stale' if google_view.get('tasks') else 'error')
        with google_lock:
            if account==google_account:google_view=view
    finally:google_busy.release()


def update(name, force=False):
    fn, interval = sources[name]
    with lock:
        if sleeping.is_set() or name in busy or (not force and time.monotonic() - last.get(name, -1e9) < interval):
            return
        busy.add(name)
        snapshot=calendars() if name=='calendar' else None
        last[name] = time.monotonic()
    try:
        result = fn()
        with lock:
            if name=='calendar' and snapshot!=calendars():return
            if result['state'] == 'ok':
                result['updated'] = dt.datetime.now().astimezone().strftime('%d %b %H:%M')
                cache[name] = result
                save_json(CACHE, cache)
            results[name] = result
    except Exception:
        with lock:
            results[name] = dict(cache[name], state='stale') if name in cache else {'state': 'error'}
    finally:
        with lock:
            busy.discard(name)


_battery_lock = threading.Lock()
_battery_last = -1e9
_battery_cache = {'level': None, 'charging': None}

def battery_data():
    global _battery_last, _battery_cache
    with _battery_lock:
        if time.monotonic() - _battery_last < 60:
            return dict(_battery_cache)
        _battery_last = time.monotonic()
        result = {'level': None, 'charging': None}
        try:
            root = Path('/sys/class/power_supply/battery')
            level = int((root / 'capacity').read_text().strip())
            if 0 <= level <= 100:
                result['level'] = level
                try:
                    status = (root / 'status').read_text().strip().lower()
                    if status in ('charging', 'full', 'discharging', 'not charging'):
                        result['charging'] = status in ('charging', 'full')
                except OSError:
                    pass
        except (OSError, ValueError):
            pass
        if not IN_PANEL and result['level'] is None and shutil.which('termux-battery-status'):
            try:
                raw = subprocess.run(['termux-battery-status'], capture_output=True, text=True, timeout=4, check=True)
                data = json.loads(raw.stdout)
                level = int(data['percentage'])
                if 0 <= level <= 100:
                    result['level'] = level
                    status = str(data.get('status', '')).upper()
                    if status in ('CHARGING', 'FULL', 'DISCHARGING', 'NOT_CHARGING'):
                        result['charging'] = status in ('CHARGING', 'FULL')
            except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
                pass
        _battery_cache = result
        return dict(result)


# Fire OS releases are separate from local dashboard releases. Only inspect
# Amazon's public model table. Never download firmware or install an update.
FIRE_TABLE = ROOT / 'fire_releases.json'
FIRE_PREF = ROOT / 'fire_device.json'
FIRE_HELP = 'https://digprjsurvey.amazon.com/csad/help/node/G2JXLC4L34GX73TE?theme=light'
FIRE_MODELS = ['Fire HD 10 (13th Generation)', 'Fire Max 11 (13th Generation)', 'Fire HD 8 (12th Generation)', 'Fire 7 (12th Generation)', 'Fire HD 10 (11th Generation)', 'Fire HD 10 Plus (11th Generation)', 'Fire HD 8 (10th Generation)', 'Fire HD 8 Plus (10th Generation)', 'Fire HD 10 (9th Generation)', 'Fire 7 (9th Generation)', 'Fire HD 8 (8th Generation)', 'Fire HD 10 (7th Generation)', 'Fire HD 8 (7th Generation)', 'Fire (7th Generation)', 'Fire HD 8 (6th Generation)', 'Fire HD 10 (5th Generation)', 'Fire HD 8 (5th Generation)', 'Fire (5th Generation)', 'Fire HDX 8.9 (4th Generation)', 'Fire HD 7 (4th Generation)', 'Fire HD 6 (4th Generation)']
release_lock = threading.Lock()


def fire_version(s):
    s = str(s).strip()
    if not re.fullmatch(r'[4-9][0-9]?(?:\.\d{1,3}){2,4}',s):
        return ()
    return tuple(int(x) for x in s.split('.'))+(0,)*(4-s.count('.'))


def installed_version():
    try:
        if not IN_PANEL and Path('/system/bin/getprop').exists():
            value = subprocess.check_output(['/system/bin/getprop','ro.build.version.name'],timeout=2).decode().strip()
            value=re.sub(r'^Fire\s*OS\s*','',value,flags=re.I)
            if fire_version(value):
                return value
    except (OSError,ValueError,subprocess.SubprocessError):
        pass
    return ''


def parse_amazon(raw):
    import html
    parts=re.split(r'<h2\b[^>]*>(.*?)</h2>',raw.decode('utf-8','replace'),flags=re.I|re.S)
    table={}
    for i in range(1,len(parts)-1,2):
        title=' '.join(html.unescape(re.sub('<[^>]+>',' ',parts[i])).split())
        if not re.fullmatch(r'(?:Kindle )?Fire[^<>]{0,60}Generation\)',title):
            continue
        body=' '.join(html.unescape(re.sub('<[^>]+>',' ',parts[i+1])).split())
        versions=re.findall(r'Fire\s*OS\s*([4-9][0-9]?(?:\.\d{1,3}){2,4})(?![\d.])',body,re.I)
        if len(set(versions))==1:
            table[title]=versions[0]
    if not table:
        raise ValueError('Amazon release table unavailable')
    return table


def fire_info(payload):
    with release_lock:
        pref=read_json(FIRE_PREF)
        table=read_json(FIRE_TABLE)
        detected=installed_version()
        stale=False
        model=pref.get('model','')
        current=detected or pref.get('version','')
        choices=list(dict.fromkeys(FIRE_MODELS+list(table.get('versions',{}))))
        if payload.get('check'):
            model=payload.get('model','')
            current=str(payload.get('version','')).strip()
            if model not in choices or not fire_version(current):
                return {'ok':False,'error':'Select your exact tablet generation and enter the Fire OS version.'}
            save_json(FIRE_PREF,{'model':model,'version':current})
        if model and (payload.get('check') or time.time()-table.get('at',0)>86400):
            try:
                rows=parse_amazon(fetch(FIRE_HELP))
                table={'at':time.time(),'versions':rows}
                save_json(FIRE_TABLE,table)
            except Exception:
                stale=True
        models=list(dict.fromkeys(FIRE_MODELS+list(table.get('versions',{}))))
        latest=table.get('versions',{}).get(model,'')
        comparison='unknown'
        if fire_version(latest) and fire_version(current):
            comparison='newer' if fire_version(latest)>fire_version(current) else 'current'
        stamp=dt.datetime.fromtimestamp(table['at']).strftime('%d %b %Y, %H:%M') if table.get('at') else ''
        return dict(ok=True,models=models,model=model,current=current,detected=bool(detected),latest=latest,
                    comparison=comparison,stale=stale,checked=stamp)


SLEEP_FLAG = ROOT / 'bedtime'
sleeping = threading.Event()
# Optional trusted GitHub source. Keep source settings and staged code in
# private Termux storage. The Downloads folder never participates in automatic installs.
GH_FILE = ROOT / 'github.json'
GH_STAGE = ROOT / 'github_candidate.py'
GH_MUTEX = threading.Lock()
GH_BUSY = False
GH_LAST = 0
GH_HASH = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
GH_DEFAULT = dict(repo='rhn-ak/Ipad-Dashboard',branch='',path='',mode='notify',minutes=720,channel='releases')
gh = dict(GH_DEFAULT, **read_json(GH_FILE))
if not gh.get('repo'):
    gh=GH_DEFAULT.copy()
elif vault.read(GH_FILE.name) is not None and 'channel' not in read_json(GH_FILE):
    # Upgrade an existing V12 dual-source configuration without enabling new permissions.
    gh.update(channel='both',pending=None,checked=0,seen={})


def gh_due(c):
    last=c.get('checked',0)
    return not last or not 0<=time.time()-last<int(c['minutes'])*60


class GitRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != 'https' or target.netloc not in (
            'api.github.com','github.com','release-assets.githubusercontent.com',
            'objects.githubusercontent.com','raw.githubusercontent.com','github-releases.githubusercontent.com'
        ):
            raise ValueError('Unexpected GitHub redirect. Check the repository address.')
        return super().redirect_request(req,fp,code,msg,headers,newurl)


def gh_request(endpoint, raw=False):
    if sleeping.is_set():
        raise ValueError('Paused during bedtime.')
    req=Request('https://api.github.com/repos/'+endpoint,headers={
        'Accept':'application/octet-stream' if raw in ('asset','apk_asset') else
                 'application/vnd.github.raw+json' if raw else 'application/vnd.github+json',
        'User-Agent':'FireDashboard/14'})
    # Keep credentials out of URLs, redirected asset requests and all status responses.
    if gh.get('credential') and endpoint.split('/')[:2]==gh['repo'].split('/'):
        req.add_unredirected_header('Authorization','Bearer '+gh['credential'])
    with build_opener(GitRedirect).open(req,timeout=12) as res:
        limit=PANEL_MAX if raw in ('apk_asset','apk_raw') else UPDATE_LIMIT
        body=bytearray()
        while len(body)<=limit:
            if sleeping.is_set():raise ValueError('Paused during bedtime.')
            block=res.read(min(131072,limit+1-len(body)))
            if not block:break
            body.extend(block)
        if len(body)>limit:raise ValueError('GitHub file exceeds '+str(limit//1048576)+' MB.')
        body=bytes(body)
    return body if raw else json.loads(body)


def gh_config(p):
    repo=str(p.get('repo','')).strip().rstrip('/')
    repo=re.sub(r'^https://github\.com/','',repo,flags=re.I)
    repo=re.sub(r'\.git$','',repo)
    branch=str(p.get('branch','')).strip()
    path=str(p.get('path','')).strip()
    channel=p.get('channel','releases')
    mode=p.get('mode')
    if mode not in ('off','auto','notify') or str(p.get('minutes')) not in ('15','30','60','360','720','1440'):
        raise ValueError('Choose an update mode and interval.')
    if channel not in ('releases','both'):
        raise ValueError('Select releases only or releases and commits.')
    if not re.fullmatch(r'[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100}',repo) or '..' in repo or repo.endswith('/.'):
        raise ValueError('Use a GitHub URL or owner/repository.')
    for value in (branch,path):
        if value and (not re.fullmatch(r'[a-zA-Z0-9_.][a-zA-Z0-9_./ -]{0,179}',value) or '..' in value or '//' in value or value.endswith('/')):
            raise ValueError('Check the branch and file path.')
    if path and not path.endswith('.py'):
        raise ValueError('Enter a .py file path or leave it blank for automatic detection.')
    if mode=='auto' and p.get('trust') is not True:
        raise ValueError('Confirm that you trust the selected GitHub source.')
    c=dict(repo=repo,branch=branch,path=path,mode=mode,minutes=int(p['minutes']),channel=channel)
    supplied=str(p.get('credential','')).strip()
    if supplied and not re.fullmatch(r'[A-Za-z0-9_]{20,255}',supplied):
        raise ValueError('Check the fine-grained GitHub token.')
    if repo.lower()==gh.get('repo','').lower():
        for name in ('repository_id','credential','attempted'):
            if name in gh:c[name]=gh[name]
        if all(c[k]==gh.get(k) for k in ('branch','path','channel')) and not supplied and not p.get('forget'):
            for name in ('seen','checked','pending','message','resolved','panel','panel_message'):
                if name in gh:c[name]=gh[name]
    if p.get('forget') is True:c.pop('credential',None)
    elif supplied:c['credential']=supplied
    if mode=='off':c.update(panel=None,panel_message='')
    if mode=='off' and c.get('pending'):
        c.update(pending=None,seen={})
    return c


def gh_filename(entries, path=''):
    names=[a.get('name','') for a in entries if a.get('type','file')=='file']
    expected=path.split('/')[-1] or 'fire_dashboard.py'
    if expected in names:return expected
    return max((n for n in names if UPDATE_NAME.fullmatch(n)),
               key=lambda x:version_key(UPDATE_NAME.fullmatch(x)[1]),default='')


def gh_path(repo,ref,configured):
    if configured:return configured
    entries=gh_request(repo+'/contents?'+urlencode({'ref':ref}))
    return gh_filename(entries)


# APK discovery is independent of the Python update worker. Nothing here executes an APK.
import zipfile
import struct
PANEL_MAX=32*1024*1024
PANEL_STAGE=ROOT/'panel_candidate.apk'
PANEL_FILE=re.compile(r'Fire[_-]?Panel(?:[_. -]?v?([0-9]{1,6}(?:\.[0-9]{1,6}){0,3}))?\.apk', re.I)
PANEL_TICKETS={}
# One-time transfer for older viewers which do not have a native verifier.
PANEL_BOOTSTRAP={'f55dbd7cbc98bc6bc1e6dbf0712fd0575981e50567a46db7454cc6d8fd08244c','ec1afcc760f2b0d0a64b0746a358469a6964ca26129c6dabea5a755b4e2f9d72','1389ff6a84e83d0eb1fe6ab36c7a92bc310f17fe856a8bfe330f26dc641ba7e2','af4277a80bbc7cbc09c5d9176849b1510b1e826ec38b24e2f21ca84389497ec4','fa58ed660daf0c773657f3ec5afb52c8deeb2dc013a136ffd80947c45bcaa66e'}


# Keep the two newest verified downloads of each product. A matching name alone
# never authorizes removal. Private staging and rollback files stay outside this scan.
KNOWN_COPIES = {'2afd23df02e26a1f292aa38db66669f907ce63820ec7c348c518e5afda79052c':['dashboard','14.4'],'5ebb565fd67d7edcf835ce2899f2553306e4b95ca342faa12af67c291c87e4bc': ['dashboard', '7'], 'f77e013bc8069f3134cf800a63a2e70a9cd99dfd3e014386ad95be3014477dc8': ['dashboard', '9'], '28170e361a3922afc5f2e7f02d2a1ebac30f1892d6e777703789ebe3febcedaf': ['dashboard', '10'], 'e8d89f517b91aa221a107f6361c882c96f8fc6ca52f2cd1cead704d3f5f54795': ['dashboard', '11'], '29f45d08cf15eec894c2081c8c59dc35eab04639beea9d4843c76f66647756f2': ['dashboard', '12'], 'b4a95a4bce4b7ca0d8ee7eb29e25c450aebfd99cec5b7402da6a88eed024e054': ['dashboard', '13'], '527d4dde520c8dfc9c85935e5b71e4c7651b23b6bc58d874d56996b2ff5758b5': ['dashboard', '14'], '335e7418451bf1bcf03554e5b3eeae919b26992d4247b8029c51f62452159646': ['dashboard', '14.1'], '6a3e30f13e97fcb82afe5e6b698b4011295e691954a32da2c18807faf312aa1d': ['dashboard', '14.2'], 'e95069312622cb90b8b5716fee7586cfc48ef83a8211841bf55ad3d103d275bb': ['dashboard', '14.3'], '4eb3a96201a63a4b6e2fc2f3f01e9d6d901dd31e57b6450e35abda292f8ee09f': ['panel', '13'], 'af4277a80bbc7cbc09c5d9176849b1510b1e826ec38b24e2f21ca84389497ec4': ['panel', '14'], 'fa58ed660daf0c773657f3ec5afb52c8deeb2dc013a136ffd80947c45bcaa66e': ['panel', '15'], '1389ff6a84e83d0eb1fe6ab36c7a92bc310f17fe856a8bfe330f26dc641ba7e2': ['panel', '16'], 'ec1afcc760f2b0d0a64b0746a358469a6964ca26129c6dabea5a755b4e2f9d72': ['panel', '17'], 'f55dbd7cbc98bc6bc1e6dbf0712fd0575981e50567a46db7454cc6d8fd08244c': ['panel', '18']}
RECEIPTS = ROOT / 'verified_updates.json'
cleanup_guard = threading.Lock()
def remember_update(product,version,digest):
    try:
        with cleanup_guard:
            history=read_json(RECEIPTS)
            if not isinstance(history,dict):history={}
            history[digest]=[product,str(version)]
            _write_private(RECEIPTS,json.dumps(dict(list(history.items())[-100:])).encode())
    except OSError:pass

def trim_updates():
    with cleanup_guard:
        history=read_json(RECEIPTS)
        trusted=dict(history if isinstance(history,dict) else {})
        trusted.update(KNOWN_COPIES)
        trusted[GH_HASH]=['dashboard',str(DASHBOARD_VERSION)]
        groups={'panel':[],'dashboard':[]}
        protected={Path(__file__).resolve(),ACTIVE_SCRIPT.resolve(),UPDATE_BACKUP.resolve(),UPDATE_PENDING.resolve()}
        visited=set()
        for folder in [DOWNLOADS,DOWNLOADS/'FileTransfer',DOWNLOADS/'filetransfer']:
            try:
                if DOWNLOADS.is_symlink() or folder.is_symlink() or not folder.is_dir():continue
                directory=folder.stat()
                identity=(directory.st_dev,directory.st_ino)
                if identity in visited:continue
                visited.add(identity)
                paths=list(folder.iterdir())
            except OSError:continue
            for path in paths:
                try:
                    name=re.sub(r'\s*\([0-9]+\)(?=\.(?:apk|py)$)','',path.name,flags=re.I)
                    product='dashboard' if UPDATE_NAME.fullmatch(name) else 'panel' if PANEL_FILE.fullmatch(name) else None
                    if not product:continue
                    meta=path.lstat()
                    if not stat.S_ISREG(meta.st_mode) or meta.st_nlink!=1 or path.resolve() in protected:continue
                    if not 0<meta.st_size<=(PANEL_MAX if product=='panel' else UPDATE_LIMIT):continue
                    digest=hashlib.sha256()
                    with path.open('rb') as f:
                        if not os.path.samestat(meta,os.fstat(f.fileno())):continue
                        for block in iter(lambda:f.read(131072),b''):digest.update(block)
                    record=trusted.get(digest.hexdigest())
                    if not record or record[0]!=product:continue
                    key=version_key(record[1])
                    if product=='dashboard' and (key!=version_key(UPDATE_NAME.fullmatch(name)[1]) or key>version_key(DASHBOARD_VERSION)):continue
                    groups[product].append((key,meta.st_mtime_ns,path,meta))
                except (OSError,TypeError,ValueError,IndexError):continue
        for files in groups.values():
            seen=set()
            for key,_,path,meta in sorted(files,reverse=True):
                if key not in seen and len(seen)<2:
                    seen.add(key)
                    continue
                try:
                    current=path.lstat()
                    if (os.path.samestat(meta,current) and meta.st_size==current.st_size and
                        meta.st_mtime_ns==current.st_mtime_ns and meta.st_ctime_ns==current.st_ctime_ns
                        and current.st_nlink==1 and stat.S_ISREG(current.st_mode)):
                        path.unlink()
                except OSError:pass

def schedule_cleanup():
    if Path(__file__).resolve()==ACTIVE_SCRIPT.resolve() and not cleanup_guard.locked():
        threading.Thread(target=trim_updates,daemon=True).start()


def panel_manifest(body):
    """Read the typed package and versions from the binary Android manifest, never the filename."""
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            if len(archive.namelist())>30000 or archive.namelist().count('AndroidManifest.xml')!=1:raise ValueError()
            with archive.open('AndroidManifest.xml') as stream:data=stream.read(1024*1024+1)
        if len(data)>1024*1024:raise ValueError()
        def u16(i):return struct.unpack_from('<H',data,i)[0]
        def u32(i):return struct.unpack_from('<I',data,i)[0]
        if u16(0)!=3 or u32(4)!=len(data):raise ValueError()
        pos=u16(2)
        names=None
        while pos+8<=len(data):
            typ,head,size=struct.unpack_from('<HHI',data,pos)
            if head<8 or size<head or pos+size>len(data):raise ValueError()
            if typ==1:
                base=pos+u32(pos+20)
                offsets=pos+head
                count=u32(pos+8)
                utf8=u32(pos+16)&256
                def names(index):
                    if index>=count:raise ValueError()
                    k=base+u32(offsets+index*4)
                    if utf8:
                        k+=2 if data[k]&128 else 1
                        n=data[k];k+=1
                        if n&128:n=((n&127)<<8)+data[k];k+=1
                        return data[k:k+n].decode('utf8')
                    n=u16(k);k+=2
                    if n&32768:n=((n&32767)<<16)+u16(k);k+=2
                    return data[k:k+2*n].decode('utf-16le')
            elif typ==258 and names:
                ext=pos+head
                if names(u32(ext+4))!='manifest':raise ValueError()
                fields={}
                stride=u16(ext+10)
                if stride<20 or u16(ext+12)>256:raise ValueError()
                for j in range(u16(ext+12)):
                    a=ext+u16(ext+8)+j*stride
                    if a+20>pos+size:raise ValueError()
                    key=names(u32(a+4));value=u32(a+16)
                    if key in ('package','versionName','versionCode','versionCodeMajor'):
                        if key in fields:raise ValueError()
                        fields[key]=names(value) if data[a+15]==3 else value
                code=fields['versionCode']
                version=fields['versionName']
                if fields['package']!='local.fire.panel' or not isinstance(code,int) or not 0<code<2**31 or fields.get('versionCodeMajor',0):raise ValueError()
                if not re.fullmatch(r'[0-9][0-9A-Za-z._+-]{0,39}',version):raise ValueError()
                return code,version
            pos+=size
    except Exception:pass
    raise ValueError('Invalid APK or wrong package. Upload a signed Fire Panel build.')


def panel_file(entries):
    def rank(a):
        version=PANEL_FILE.fullmatch(a['name'])[1]
        if not version:return (1000001,)
        # The V13 and V14 files used the dashboard numbering. V2 supersedes both.
        return (1,int(version)) if version in ('13','14') else tuple(map(int,version.split('.')))
    files=[a for a in entries if a.get('type','file')=='file' and PANEL_FILE.fullmatch(a.get('name',''))]
    return max(files,key=rank,default=None)


def panel_sources(c,rel,branch):
    repo=c['repo']
    def asset(release):
        if release and not release.get('draft') and not release.get('prerelease'):
            return panel_file(release.get('assets',[]))
    a=asset(rel)
    if rel and not a:
        # A dashboard-only release must not hide the last app release.
        for older in gh_request(repo+'/releases?per_page=20'):
            a=asset(older)
            if a:rel=older;break
    if a:
        ident=str(int(a['id']))
        yield 'asset-'+ident,'Release '+str(rel['tag_name'])[:65],repo+'/releases/assets/'+ident,'apk_asset',a
    if c['channel']!='both':return
    try:
        file=panel_file(gh_request(repo+'/contents?'+urlencode({'ref':branch})))
        if not file:return
        rows=gh_request(repo+'/commits?'+urlencode({'sha':branch,'path':file['name'],'per_page':1}))
        if not rows:return
        sha=rows[0]['sha']
        if not re.fullmatch(r'[0-9a-f]{40}',sha):raise ValueError('Invalid app commit.')
        yield sha,'Commit '+sha[:8],repo+'/contents/'+quote(file['name'],safe='')+'?ref='+sha,'apk_raw',file
    except HTTPError as err:
        if err.code not in (404,409):raise


def panel_scan(c,rel,branch):
    cached=c.get('panel') or {}
    choice=None
    problem=''
    state=hashlib.sha256(PANEL_STAGE.read_bytes()).hexdigest() if cached and PANEL_STAGE.is_file() else ''
    try:
        for key,label,url,kind,asset in panel_sources(c,rel,branch):
            if sleeping.is_set():return
            try:
                if cached.get('key')==key and state and cached.get('id')==state:
                    info=cached
                    data=None
                else:
                    if int(asset.get('size',0))>PANEL_MAX:raise ValueError('APK exceeds 32 MB.')
                    data=gh_request(url,kind)
                    if not 0<len(data)<=PANEL_MAX:raise ValueError('Invalid APK size.')
                    digest=hashlib.sha256(data).hexdigest()
                    if asset.get('digest') and asset['digest']!='sha256:'+digest:raise ValueError('APK checksum mismatch.')
                    code,version=panel_manifest(data)
                    info=dict(key=key,label=label,name=asset['name'],id=digest,build=code,version=version,size=len(data))
                if not choice or info['build']>choice[0]['build']:choice=info,data
            except ValueError as e:problem=str(e)[:110]
            except Exception:problem='Unable to retrieve the APK. Check GitHub access.'
    except Exception:problem='Could not check all Fire Panel sources. Try again.'
    if sleeping.is_set():return
    if choice:
        item,data=choice
        if data is not None:_write_private(PANEL_STAGE,data)
        c['panel']=item
    else:c['panel']=None
    c['panel_message']=problem or ('' if choice else 'No Fire Panel APK found.')


def panel_grant(payload):
    """Caller holds the settings and GitHub locks. Never accept network URLs or local paths."""
    p=gh.get('panel') or {}
    if GH_BUSY or update_started or not p or p['id']!=payload.get('id'):
        raise ValueError('Check GitHub again before updating Fire Panel.')
    if gh['channel']=='releases' and not p['key'].startswith('asset-'):
        raise ValueError('Commit updates are off. Check again.')
    if payload['action']=='panel_save':
        if p['id'] not in PANEL_BOOTSTRAP:
            raise ValueError('Install the supplied Fire Panel V2 build first for native signature checks.')
        data=PANEL_STAGE.read_bytes()
        if hashlib.sha256(data).hexdigest()!=p['id']:raise ValueError('APK changed. Check GitHub again.')
        file=DOWNLOADS/({18:'FirePanel_V3.apk',17:'FirePanel_V2.2.apk',16:'FirePanel_V2.1.apk',15:'FirePanel_V2.apk',14:'FirePanel_V14.apk'}[p['build']])
        try:
            if file.exists():
                if file.is_symlink() or file.stat().st_size!=len(data) or file.read_bytes()!=data:
                    raise ValueError('Move the existing '+file.name+' from Downloads and try again.')
            else:
                with file.open('xb') as out:out.write(data)
        except OSError:raise ValueError('Allow Termux storage access, then try again.')
        schedule_cleanup()
        return dict(ok=True,file=file.name)
    ticket=os.urandom(32).hex()
    PANEL_TICKETS.clear()
    PANEL_TICKETS[ticket]=(time.monotonic()+60,p['id'],payload['token'])
    return dict(ok=True,ticket=ticket)


def panel_take(ticket):
    with lock,GH_MUTEX:
        grant=PANEL_TICKETS.pop(ticket,None)
        if not grant or time.monotonic()>=grant[0] or not valid_session(grant[2]) or sleeping.is_set() or update_started:return
        if (gh.get('panel') or {}).get('id')!=grant[1]:return
        try:
            with PANEL_STAGE.open('rb') as f:data=f.read(PANEL_MAX+1)
        except OSError:return
        if len(data)<=PANEL_MAX and hashlib.sha256(data).hexdigest()==grant[1]:return data


def gh_sources(c):
    repo=c['repo']
    identity=gh_request(repo)
    if identity.get('full_name','').lower()!=repo.lower() or not identity.get('id'):
        raise ValueError('Repository name changed. Confirm the new address in Settings.')
    if c.get('repository_id',identity['id'])!=identity['id']:
        raise ValueError('Repository identity changed. Automatic installation stopped.')
    c['repository_id']=identity['id']
    sources=[]
    try:
        rel=gh_request(repo+'/releases/latest')
    except HTTPError as e:
        if e.code!=404: raise
        rel={}
    c['_panel_source']=(rel,c['branch'] or identity.get('default_branch') or 'main')
    c['resolved']=''
    c.pop('branch_issue',None)
    if rel and not rel.get('draft') and not rel.get('prerelease'):
        tag=str(rel['tag_name'])
        assets=rel.get('assets',[])
        chosen=gh_filename(assets,c['path'])
        if chosen:
            a=next(a for a in assets if a.get('name')==chosen)
            key='asset-'+str(int(a['id']))
            sources.append((key,'Release '+tag,repo+'/releases/assets/'+str(int(a['id'])),'asset',a.get('digest')))
        else:
            try:target=gh_path(repo,tag,c['path'])
            except HTTPError as e:
                if e.code!=404:raise
                target=''
            if target:
                sources.append(('release-'+str(int(rel['id'])),'Release '+tag,
                                repo+'/contents/'+quote(target,safe='/')+'?ref='+quote(tag,safe=''),True,None))
            else:c['branch_issue']='No dashboard file found in the tagged release.'
    if c['channel']=='releases':
        return sources
    branch=c['branch'] or identity.get('default_branch') or 'main'
    try:
        file=gh_path(repo,branch,c['path'])
        if not file:
            c['branch_issue']='Set the dashboard file path to track commits.'
            return sources
        c['resolved']=branch+' · '+file
        rows=gh_request(repo+'/commits?'+urlencode({'sha':branch,'path':file,'per_page':1}))
    except HTTPError as e:
        if e.code not in (404,409):raise
        rows=[]
    if rows:
        rev=rows[0]['sha']
        if not re.fullmatch(r'[0-9a-f]{40}',rev):
            raise ValueError('Invalid GitHub commit reference.')
        sources.append((rev,'Commit '+rev[:8],repo+'/contents/'+quote(file,safe='/')+'?ref='+rev,True,None))
    else:c['branch_issue']='No matching commits. Check the branch and file path.'
    return sources


def gh_snapshot():
    c=gh
    panel=c.get('panel')
    return dict(ok=True,**{k:c[k] for k in GH_DEFAULT},busy=GH_BUSY,pending=c.get('pending'),
                panel=dict(panel,bootstrap=panel['id'] in PANEL_BOOTSTRAP) if panel else None,
                panel_message=c.get('panel_message',''),
                message=c.get('message','Ready to check GitHub.'),has_token=bool(c.get('credential')),
                resolved=c.get('resolved',''),next_check=dt.datetime.fromtimestamp(c['checked']+c['minutes']*60).strftime('%d %b, %H:%M') if c.get('checked') and c['mode']!='off' else '',
                checked=dt.datetime.fromtimestamp(c['checked']).strftime('%d %b, %H:%M') if c.get('checked') else '')


def gh_scan(c):
    global gh,GH_BUSY
    try:
        sources=gh_sources(c)
        panel_source=c.pop('_panel_source',None)
        if panel_source:
            try:panel_scan(c,*panel_source)
            except Exception:c.update(panel=None,panel_message='Could not stage the APK. Check available storage.')
        choices=[]
        seen=dict(c.get('seen',{}))
        pending=c.get('pending') or {}
        issues=[c['branch_issue']] if c.get('branch_issue') else []
        for key,label,url,raw,digest in sources:
            kind=label.split(' ')[0]
            if seen.get(kind)==key and pending.get('key')!=key:
                continue
            try:
                if pending.get('key')==key and GH_STAGE.exists():
                    code=GH_STAGE.read_bytes()
                    if hashlib.sha256(code).hexdigest()!=pending['id']:
                        code=gh_request(url,raw)
                else:
                    code=gh_request(url,raw)
                ident=hashlib.sha256(code).hexdigest()
                if digest and digest!='sha256:'+ident:
                    raise ValueError('Release digest mismatch.')
                version=validate_release(code,c['path'])
                seen[kind]=key
                if version_key(version)<version_key(DASHBOARD_VERSION) or ident==GH_HASH or ident==c.get('attempted'):
                    continue
                # Higher version wins. Prefer the branch for same-version changes.
                info=dict(key=key,id=ident,label=label,version=version)
                choices.append((version_key(version),kind=='Commit',info,code))
            except HTTPError as e:
                if e.code!=404: raise
                issues.append(label+' has no matching file.')
            except ValueError as e:
                issues.append(label+' · '+str(e))
        if sleeping.is_set(): return
        with GH_MUTEX:
            if gh.get('repo')!=c['repo']: return
            c.update(seen=seen,checked=time.time(),pending=None)
            message='No newer dashboard found.' if sources else ('No published releases yet.' if not issues else '')
            if choices:
                _,_,item,body=max(choices,key=lambda x:x[:2])
                _write_private(GH_STAGE,body)
                c['pending']=item
                message=item['label']+' · v'+str(item['version'])+' ready.'
            c['message']=' '.join([message]+issues)
            save_json(GH_FILE,c)
            gh=c
        schedule_cleanup()
    except Exception as e:
        if isinstance(e,HTTPError):
            reason={401:'GitHub authentication failed. Check your fine-grained token.',403:'GitHub denied the request. Check access or try again later.',404:'GitHub could not find this repository. Check the URL or add a read-only token for a private repository.',429:'GitHub rate limit reached. Try again later.'}.get(e.code,'GitHub returned HTTP '+str(e.code)+'.')
        elif isinstance(e,ValueError) and not isinstance(e,json.JSONDecodeError):
            reason=str(e)[:160]
        else: reason='Could not check GitHub. Check the connection and try again.'
        with GH_MUTEX:
            gh=dict(gh,message=reason,checked=time.time(),pending=None,seen={},panel=None,panel_message='App check incomplete.')
            save_json(GH_FILE,gh)
    finally:
        with GH_MUTEX: GH_BUSY=False


def gh_start(manual=False):
    # Caller holds GH_MUTEX
    global GH_BUSY,GH_LAST
    if GH_BUSY or (gh['mode']=='off' and not manual) or sleeping.is_set() or update_started:return
    GH_BUSY=True
    GH_LAST=time.monotonic()
    threading.Thread(target=gh_scan,args=(gh.copy(),),daemon=True).start()


def gh_apply(ident):
    # Caller holds the settings lock and GH_MUTEX in that order.
    global gh
    item=gh.get('pending') or {}
    if gh['channel']=='releases' and item.get('label','').startswith('Commit '):
        raise ValueError('Commit updates are off. Check for releases again.')
    if GH_BUSY or not ident or item.get('id')!=ident:
        raise ValueError('Check GitHub again before installing.')
    code=GH_STAGE.read_bytes()
    if hashlib.sha256(code).hexdigest()!=ident or validate_release(code,'fire_dashboard.py')!=item['version']:
        raise ValueError('The staged file changed. Check GitHub again.')
    if version_key(item['version'])<version_key(DASHBOARD_VERSION) or ident==GH_HASH:
        raise ValueError('The running version already covers this file.')
    with update_guard:
        if update_started or sleeping.is_set() or Path(__file__).resolve()!=ACTIVE_SCRIPT.resolve():
            raise ValueError('Run the dashboard as ~/fire_dashboard.py before installing.')
        previous=gh
        gh=dict(gh,pending=None,attempted=ident,message=item['label']+' · See installation result above.')
        save_json(GH_FILE,gh)
        try:return stage_release(code,item)
        except Exception:
            gh=previous
            save_json(GH_FILE,gh)
            raise


def gh_control(payload):
    global gh
    with lock, GH_MUTEX:
        if not valid_session(str(payload.get('token',''))) or sleeping.is_set():
            raise ValueError('Unlock settings first.')
        action=payload.get('action')
        if action=='get':return gh_snapshot()
        if action in ('panel_save','panel_install'):return panel_grant(payload)
        if action=='install':return gh_apply(payload.get('id'))
        if GH_BUSY:raise ValueError('A GitHub check is already running.')
        if action in ('save','savecheck'):
            new=gh_config(payload)
            if action=='save' and new['mode']=='off':
                new.update(message='Automatic checks are off. You can check manually.')
            save_json(GH_FILE,new)
            gh=new
        elif action!='check':raise ValueError('Unknown action.')
        gh_start(manual=action in ('check','savecheck'))
        return gh_snapshot()


def gh_watch(server):
    while not host_stop.wait(15):
        if sleeping.is_set() or update_started or gh['mode']=='off':continue
        try:
            with lock,GH_MUTEX:
                if GH_BUSY or sleeping.is_set() or update_started:continue
                if gh_due(gh) or (gh.get('pending') and not GH_LAST):
                    gh_start()
                    continue
                if gh['mode']!='auto' or not gh.get('pending'):continue
                if any(v>time.monotonic() for v in sessions.values()) or busy or ms_lock.locked():continue
                gh_apply(gh['pending']['id'])
            server.shutdown()
            return
        except (ValueError,OSError) as error:
            with GH_MUTEX:
                gh['message']=str(error)[:160]
                gh['mode']='notify'
                try:save_json(GH_FILE,gh)
                except OSError:pass

if SLEEP_FLAG.exists():
    sleeping.set()

# A passive charging listener, no periodic dashboard work.
SLEEP_HTML = r'''<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Sleep</title>
<style>
html,body{background:var(--skin-bg,#000);margin:0;width:100%;height:100%;overflow:hidden}
button{outline:none;touch-action:manipulation;-webkit-tap-highlight-color:transparent;user-select:none}
#wake{background:var(--skin-bg,#000);border:0;width:100%;height:100%;color:var(--skin-muted,#8193ac);font:500 17px sans-serif}
#prompt{position:fixed;top:50%;left:50%;transform:translate(-50%,-50%);color:var(--skin-muted,#687b92);background:var(--skin-bg,#090e14);border:1px solid var(--skin-line,#243142);padding:0 20px;height:54px;border-radius:17px;white-space:nowrap;font:600 16px sans-serif}
#prompt[hidden]{display:none}#prompt svg{vertical-align:middle;margin-right:9px}
</style></head><body>
<button aria-label="Double tap to wake dashboard" id="wake"></button>
<button id="prompt" hidden><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-width="1.8"><path d="M3 18h18M1 21h22M6 15a6 6 0 0 1 12 0M12 3v3M3 7l2 2m16-2-2 2"/></svg>Wake dashboard</button>
<script>
(function(){
 var b=document.getElementById('wake'),p=document.getElementById('prompt'),last=0,busy=false;
 var end=0,timer=0,charging=null;
 function hide(){clearTimeout(timer);end=0;p.hidden=true}
 function show(){
   hide();last=0;b.textContent='';end=Date.now()+45000;p.hidden=false;
   timer=setTimeout(hide,45000)
 }
 function wake(){
   if(busy)return;
   hide();last=0;busy=true;
   var x=new XMLHttpRequest();x.open('POST','/api/bedtime');x.timeout=6000;
   x.setRequestHeader('Content-Type','application/json');
   function fail(){busy=false;b.textContent='Could not wake. Double tap to retry.'}
   x.onload=function(){if(x.status===200)location.replace('/');else fail()};
   x.onerror=x.ontimeout=fail;x.send('{"sleep":false}')
 }
 b.onclick=function(){
   var t=Date.now();
   if(t-last>700||!last){last=t;return}
   wake()
 };
 p.onclick=function(){if(end>Date.now())wake();else hide()};
 function watch(battery){
   function read(){
     var now=battery.charging;
     if(typeof now!=='boolean')return;
     if(!now)hide();
     else if(charging===false&&!busy)show();
     charging=now;
   }
   read();battery.addEventListener('chargingchange',read);
   document.addEventListener('visibilitychange',function(){
     if(end&&Date.now()>=end)hide();
     if(!document.hidden)read()
   });
 }
 window.wakeFromBed=wake;
 if(window.FirePanel){window.FirePanel.bedtime(true);return}
 try{if(navigator.getBattery)navigator.getBattery().then(watch,function(){})}catch(e){}
})();</script></body></html>'''

HTML = r'''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Fire Dashboard</title><style>
:root{--bg:#09111c;--panel:#111d2b;--panel2:#162638;--line:#24384d;--text:#edf3fb;--muted:#9eb0c5;--blue:#4e7fd8;--blue2:#2e548f;--good:#82d8b0;--warn:#e7bf62;--danger:#e88f8f}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}html,body{margin:0;height:100%;overflow:hidden;background:var(--bg);color:var(--text);font-family:Arial,sans-serif}body{display:flex;flex-direction:column}
.topbar{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 14px;border-bottom:1px solid var(--line);background:linear-gradient(180deg,var(--skin-panel,#0d1725),var(--skin-bg,#0a1320))}
.timebox{display:flex;align-items:baseline;gap:10px;min-width:0}.clock{font-size:40px;font-weight:800;letter-spacing:.5px;line-height:1}.date{font-size:16px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.top-actions{display:flex;align-items:center;gap:10px}.sync-note{font-size:13px;color:var(--muted)}
.btn{border:1px solid var(--line);background:var(--panel2);color:var(--text);border-radius:14px;padding:14px 16px;font-size:17px;min-height:52px;cursor:pointer}.btn.primary{background:var(--blue2);border-color:var(--skin-outline,#426db2)}.btn.small{min-height:44px;padding:10px 14px;font-size:15px}.btn.wide{width:100%}
.workspace{display:flex;min-height:0;flex:1}
.sidebar{width:106px;flex:0 0 106px;border-right:1px solid var(--line);padding:6px;background:var(--skin-panel,#0c1623);overflow:auto}.tabbtn{width:100%;text-align:left;margin:0 0 10px 0;font-size:15px;font-weight:700;padding:16px 6px;border-radius:18px;border:1px solid var(--line);background:var(--panel);color:var(--text)}.tabbtn.active{background:linear-gradient(180deg,var(--skin-blue2,#3868bd),var(--skin-blue2,#294f8f));border-color:var(--skin-outline,#4e7fd8)}
.content{flex:1;min-width:0;padding:12px;overflow:auto}
.cards{display:grid;grid-template-columns:repeat(12,1fr);gap:12px}.card{background:linear-gradient(180deg,var(--skin-panel,#132131),var(--skin-panel,#101b29));border:1px solid var(--line);border-radius:18px;padding:14px;min-width:0}.card h2,.card h3{margin:0 0 12px 0}.span-12{grid-column:span 12}.span-8{grid-column:span 8}.span-7{grid-column:span 7}.span-6{grid-column:span 6}.span-5{grid-column:span 5}.span-4{grid-column:span 4}
.list-item{padding:10px 0;border-bottom:1px solid var(--line)}.list-item:last-child{border-bottom:0}.muted{color:var(--muted)}.empty{padding:8px 0;color:var(--muted)}
.section-title{font-size:24px;margin:0 0 10px 0}.big-value{font-size:28px;font-weight:800}.row{display:flex;gap:12px;align-items:center}.row.wrap{flex-wrap:wrap}.stack{display:flex;flex-direction:column;gap:10px}.pill{display:inline-flex;align-items:center;padding:5px 9px;border-radius:999px;background:var(--skin-blue2,#1c3048);color:var(--skin-muted,#cfe0fb);font-size:12px;font-weight:700}
.calendar-wrap{display:grid;grid-template-columns:1.35fr .95fr;gap:12px}.month-grid{display:grid;grid-template-columns:repeat(7,1fr);gap:8px}.day-head{font-size:13px;text-align:center;color:var(--muted);padding:4px 0 6px}.day{position:relative;min-height:48px;padding:8px;border-radius:14px;border:1px solid var(--line);background:var(--skin-panel,#0d1825)}.day.blank{visibility:hidden}.day.today{outline:2px solid var(--blue)}.day.past::before,.day.past::after{content:'';position:absolute;left:8px;right:8px;top:50%;height:2px;background:rgba(232,143,143,.6);transform:rotate(-12deg)}.day.past::before{transform:rotate(12deg)}.day-num{font-size:18px;font-weight:800}.dots{display:flex;gap:4px;flex-wrap:wrap;margin-top:6px}.dot{width:8px;height:8px;border-radius:50%;background:var(--good)}.day.past .dot{background:var(--warn)}.day-sub{margin-top:5px;font-size:11px;color:var(--muted);line-height:1.2;max-height:30px;overflow:hidden}
.trello-board{display:flex;gap:12px;overflow:auto;align-items:flex-start;padding-bottom:4px}.trello-list{min-width:250px;max-width:290px}.trello-card{padding:10px;border:1px solid var(--line);border-radius:12px;background:var(--skin-panel,#0d1825);margin-bottom:10px}.done{opacity:.7;text-decoration:line-through}
input,textarea{width:100%;background:var(--skin-panel,#0c1623);border:1px solid var(--line);color:var(--text);border-radius:14px;padding:14px;font-size:16px;min-height:52px}textarea{min-height:88px;resize:vertical}.label{font-size:14px;font-weight:700;color:var(--skin-muted,#cad7e7);margin-bottom:6px}.settings-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}.note{font-size:13px;color:var(--muted);line-height:1.45}.success{color:var(--good)}.error{color:var(--danger)}
@media (max-width:650px){.calendar-wrap{grid-template-columns:1fr}.cards .span-8,.cards .span-7,.cards .span-6,.cards .span-5,.cards .span-4{grid-column:span 12}.settings-grid{grid-template-columns:1fr}}

:root{--bg:#0b0c10;--panel:#17191f;--panel2:#242832;--line:#3a414d;--text:#ffffff;--muted:#c0c8d4;--blue:#9bc3ff;--blue2:#234c83;--good:#82e4b3;--warn:#ffcf70;--danger:#ff9299}
body{font-size:16px}.topbar{padding:8px 12px;background:var(--skin-bg,#101217);min-height:62px;flex-shrink:0}.timebox{gap:12px;align-items:center}.clock{font-size:40px;font-variant-numeric:tabular-nums}.date{font-size:15px;color:var(--text);white-space:normal;line-height:1.2}.top-actions{gap:8px}.sync-note{display:none}.btn,.tabbtn{display:flex;align-items:center;justify-content:center;text-align:center;line-height:1.15;white-space:normal;font-weight:700}.btn{background:var(--skin-panel2,#262b35);border-color:var(--skin-line,#454d5c);border-radius:12px;min-height:48px}.btn.primary{background:var(--skin-blue2,#28528d);border-color:var(--skin-outline,#94b9ef)}.btn.small{min-height:44px;padding:8px 12px}.sidebar{width:88px;flex:0 0 88px;background:var(--skin-bg,#111318);padding:6px;border-color:var(--skin-line,#30343e)}.tabbtn{min-height:58px;padding:8px 2px;margin:0 0 7px 0;font-size:15px;border-radius:12px;background:var(--skin-panel,#1c2028);border-color:var(--skin-line,#3b414c);flex-direction:column}.tabbtn.active{background:var(--skin-blue2,#294a72);border-color:var(--skin-outline,#91c3ff);color:var(--skin-text,#fff)}.tabicon{font-size:20px;line-height:1.15;margin-bottom:3px}.content{padding:9px;overscroll-behavior:contain}.card{background:var(--skin-panel,#171a21);border:1px solid var(--skin-line,#393f4b);border-radius:14px;padding:12px}.card h2{font-size:20px;margin-bottom:10px}.card h3{font-size:17px}.cards{gap:9px}.muted,.note,.empty{color:var(--skin-muted,#c0c8d4)}.list-item{padding:9px 0;border-color:var(--skin-line,#383e4a);font-size:16px}.list-item .muted{font-size:14px;margin-top:4px}.home-grid{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.2fr);gap:9px;align-items:stretch}.home-timeline{grid-column:1/-1}.rings{display:flex;flex-wrap:wrap;justify-content:space-evenly;align-items:center;gap:8px;padding:6px 0}.ring-unit{flex:1 1 90px;text-align:center;min-width:0}.ring{width:90px;height:90px;border:9px solid var(--skin-line,#434953);border-radius:50%;margin:0 auto 9px;display:flex;align-items:center;justify-content:center;font-weight:800;font-size:25px;color:var(--skin-text,#f4f6fb)}.ring-name{font-weight:700;font-size:16px}.ring-caption{font-size:12px;color:var(--muted);margin-top:4px}.battery{display:flex;align-items:center;gap:6px;font-size:16px;font-weight:700;white-space:nowrap}.battery-shell{position:relative;width:27px;height:15px;border:2px solid var(--skin-outline,#e4eaf3);border-radius:4px;padding:2px;display:inline-block;margin-right:2px}.battery-shell:after{content:'';position:absolute;right:-5px;top:3px;width:3px;height:5px;background:var(--skin-muted,#e4eaf3);border-radius:1px}.battery-fill{display:block;height:100%;width:0;background:var(--skin-blue,#82e4b3);border-radius:1px}.timeline-row{display:grid;grid-template-columns:94px minmax(0,1fr);align-items:center;gap:9px;border-bottom:1px solid var(--skin-line,#373d48);padding:9px 0}.timeline-row:last-child{border-bottom:0}.timeline-time{font-size:14px;color:var(--skin-muted,#d7dfeb);font-weight:700;line-height:1.35}.timeline-event{min-width:0;background:var(--skin-panel2,#252a34);border-radius:9px;border-left:5px solid var(--skin-outline,#9cc5ff);padding:9px 10px;font-size:17px;font-weight:700;overflow-wrap:break-word}.timeline-event.live{border-color:var(--skin-outline,#82e4b3);background:var(--skin-blue2,#1b382d)}.timeline-event.past{border-color:var(--skin-outline,#8491a4);color:var(--skin-muted,#c1cad7)}.timeline-track{height:5px;background:var(--skin-line,#444b57);border-radius:5px;margin-top:8px;position:relative}.timeline-bar{height:5px;position:absolute;background:var(--skin-blue,#9cc5ff);border-radius:5px;min-width:2px}.timeline-event.live .timeline-bar{background:var(--skin-blue,#82e4b3)}.timeline-event.past .timeline-bar{background:var(--skin-blue,#8491a4)}.timeline-scale{display:flex;justify-content:space-between;color:var(--skin-muted,#c0c8d4);font-size:11px;padding-left:103px}.timeline-tag{font-size:11px;color:var(--skin-good,#9deac0);margin-left:8px}.timeline-summary{color:var(--muted);font-size:14px;margin-bottom:8px}.calendar-wrap{grid-template-columns:minmax(0,1.3fr) minmax(0,1fr);gap:9px}.month-grid{gap:4px}.day{min-height:46px;background:var(--skin-tile,#232831);border-color:var(--skin-line,#424955);border-radius:8px;padding:5px;text-align:center}.day-num{font-size:18px}.day.today{outline:2px solid var(--skin-outline,#9bc3ff);background:var(--skin-blue2,#294a72)}.day.past{background:var(--skin-panel,#15171d);color:var(--skin-muted,#b1bac9)}.day.past::before,.day.past::after{background:var(--skin-danger,#c58b90);left:6px;right:6px;opacity:.75}.dots{justify-content:center;gap:3px;margin-top:4px}.day-sub{display:none}.trello-list{min-width:200px;max-width:260px;background:var(--skin-panel,#1d2027)}.trello-card{background:var(--skin-panel2,#252a33);border-color:var(--skin-line,#414957);border-left:4px solid var(--skin-outline,#9bc3ff);font-size:16px}.trello-list:nth-child(4n+2) .trello-card{border-left-color:var(--skin-outline,#ffbc79)}.trello-list:nth-child(4n+3) .trello-card{border-left-color:var(--skin-outline,#82e4b3)}.trello-list:nth-child(4n+4) .trello-card{border-left-color:var(--skin-outline,#c7a5ff)}input,textarea{background:var(--skin-bg,#101217);border-color:var(--skin-outline,#535d6d);color:var(--skin-text,#fff);font-size:17px}.label{color:var(--skin-text,#e2e8f3)}.settings-grid{gap:10px}
@media(max-width:740px){.clock{font-size:34px}.date{font-size:13px}.sidebar{width:76px;flex-basis:76px}.tabbtn{font-size:13px;min-height:49px;margin-bottom:5px}.tabicon{font-size:17px}.topbar{min-height:54px;padding:6px 8px}.btn.small{font-size:13px;min-height:40px;padding:6px 9px}.content{padding:6px}.card{padding:9px}.card h2{font-size:18px}.ring{width:72px;height:72px;border-width:7px;font-size:22px}.ring-name{font-size:14px}.home-grid{grid-template-columns:minmax(0,1fr) minmax(0,1.2fr)}.calendar-wrap{grid-template-columns:minmax(0,1.3fr) minmax(0,1fr)}.day-head{font-size:11px}.day{min-height:36px;padding:3px}.day-num{font-size:15px}.timeline-row{grid-template-columns:78px minmax(0,1fr)}.timeline-scale{padding-left:87px}.timeline-event{font-size:15px}.timeline-time{font-size:12px}.list-item{font-size:15px}.list-item .muted{font-size:12px}.battery{font-size:14px}}
@media(max-width:480px){.home-grid,.calendar-wrap{grid-template-columns:1fr}.date{max-width:110px}.battery-shell{width:22px}.sidebar{width:68px;flex-basis:68px}.tabbtn{font-size:12px}}

.home-grid{height:100%;grid-template-rows:minmax(0,47%) minmax(0,1fr)}.home-grid>.card{overflow:auto;min-height:0}.home-grid>.card h2{position:sticky;top:0;background:var(--skin-panel,#171a21);z-index:1}.home-grid .list-item{padding:6px 0}.home-grid .list-item .muted{margin-top:3px}.timeline-row:nth-of-type(4n+2) .timeline-event:not(.live):not(.past){border-left-color:var(--skin-outline,#c7a5ff)}.timeline-row:nth-of-type(4n+2) .timeline-event:not(.live):not(.past) .timeline-bar{background:var(--skin-blue,#c7a5ff)}.timeline-row:nth-of-type(4n+3) .timeline-event:not(.live):not(.past){border-left-color:var(--skin-outline,#ffbc79)}.timeline-row:nth-of-type(4n+3) .timeline-event:not(.live):not(.past) .timeline-bar{background:var(--skin-danger,#ffbc79)}.timeline-row:nth-of-type(4n+4) .timeline-event:not(.live):not(.past){border-left-color:var(--skin-outline,#82e4b3)}.timeline-row:nth-of-type(4n+4) .timeline-event:not(.live):not(.past) .timeline-bar{background:var(--skin-blue,#82e4b3)}
@media(max-height:420px) and (min-width:481px){.home-grid{grid-template-rows:minmax(0,52%) minmax(0,1fr);gap:6px}.home-grid .card h2{margin-bottom:5px}.home-grid .ring{width:58px;height:58px;border-width:6px;margin-bottom:5px;font-size:20px}.home-grid .ring-unit{flex-basis:72px}.home-grid .rings{padding:2px 0;gap:4px}.home-grid .ring-caption{font-size:11px;margin-top:2px}.home-grid .list-item{padding:5px 0}.home-grid .timeline-row{padding:4px 0}.home-grid .timeline-event{padding:6px 8px}.home-grid .timeline-track{margin-top:4px}.tabbtn{min-height:44px;margin-bottom:4px;padding:4px 2px}.tabicon{font-size:16px;margin-bottom:1px}}
@media(max-width:480px){.home-grid{height:auto;grid-template-rows:auto;}.home-grid>.card{overflow:visible}}

/* Additions scoped to new Home, Calendar and Timeline views. Original V3 theme stays intact. */
.home-grid{grid-template-columns:minmax(0,1.25fr) minmax(0,1fr);grid-template-rows:minmax(0,1fr) minmax(0,1fr)}
.home-grid>.card{min-height:0;overflow:auto}.home-progress{display:flex;flex-direction:column;justify-content:center}.home-progress .rings{flex:1;min-height:0;flex-wrap:nowrap;padding:0}.home-progress .ring-unit{flex:1 1 0}.progress-svg{display:block;width:100%;height:clamp(65px,19vh,128px);margin:0 auto 2px}.home-progress .ring-caption{margin-top:2px}.year-progress{padding-top:8px;margin-top:8px;border-top:1px solid var(--line)}.year-labels,.year-ends{display:flex;justify-content:space-between;gap:6px;font-size:13px}.year-labels{font-weight:700}.year-ends{color:var(--muted);font-size:11px;margin-top:4px}.year-track{position:relative;height:8px;background:var(--skin-line,#434953);border-radius:8px;margin:9px 4px 3px}.year-fill{height:100%;background:var(--good);border-radius:8px}.year-check{position:absolute;top:50%;width:13px;height:13px;border:2px solid var(--skin-line,#171a21);border-radius:50%;background:var(--good);transform:translate(-50%,-50%)}
.home-schedule .list-item{display:flex;align-items:center;gap:8px;padding:7px 0}.schedule-time{flex:0 0 48px;font-weight:700;font-size:14px;line-height:1.2}.schedule-time small{display:block;color:var(--muted);font-size:12px;font-weight:400}.schedule-name{border-left:3px solid var(--good);padding-left:8px;font-weight:700;font-size:15px;overflow-wrap:anywhere;min-width:0}.home-mini{display:flex;flex-direction:column}.mini-head{display:flex;align-items:center;justify-content:space-between;gap:4px;flex-shrink:0;margin-bottom:3px}.mini-head h2{margin:0!important;font-size:18px;text-align:center}.mini-head .btn{padding:0 10px;min-height:40px;min-width:40px;font-size:22px}.mini-grid{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));grid-template-rows:repeat(7,minmax(0,1fr));flex:1;min-height:130px;align-items:center;text-align:center;gap:1px}.mini-weekday{color:var(--muted);font-size:12px}.mini-day{font-size:17px;font-weight:700;display:flex;justify-content:center;align-items:center;height:100%}.mini-day span{display:flex;align-items:center;justify-content:center;width:26px;height:26px;border-radius:50%}.mini-day.out{color:var(--skin-muted,#626e80)}.mini-day.elapsed{color:var(--skin-muted,#8994a6)}.mini-day.current span{background:var(--skin-blue2,#294a72);outline:1px solid var(--skin-outline,#91c3ff);color:var(--skin-text,white)}.home-weather{display:flex;flex-direction:column}.weather-main{display:flex;align-items:center;gap:12px;flex:1;min-height:60px}.weather-sun{font-size:52px;color:var(--skin-danger,#ffcf70);line-height:1}.weather-temp{font-size:44px;font-weight:800;line-height:1}.weather-desc{color:var(--muted);font-size:16px;margin-top:4px}.weather-stats{display:flex;justify-content:space-between;gap:8px;padding-top:10px;border-top:1px solid var(--line);font-weight:700;font-size:15px}.weather-stats small{display:block;font-weight:400;color:var(--muted);font-size:11px;margin-top:4px}.weather-preview{font-size:11px;font-weight:400;color:var(--muted)}
.calendar-full{height:100%;min-height:300px;grid-template-columns:minmax(0,1.45fr) minmax(0,.85fr)}.calendar-full>.card{min-height:0;overflow:auto}.calendar-full .month-card{display:flex;flex-direction:column}.calendar-full .month-grid{flex:1;grid-template-rows:26px repeat(var(--weeks,6),minmax(34px,1fr));min-height:0}.calendar-full .day{min-height:0;display:flex;flex-direction:column;align-items:center;justify-content:center;aspect-ratio:auto}.calendar-full .day-num{font-size:23px}.calendar-full .day.past{background:var(--skin-redwash,#38242b);border-color:var(--skin-line,#55313a);color:var(--skin-muted,#b8969f);opacity:.72}.calendar-full .day.past::before,.calendar-full .day.past::after{display:none;content:none}.calendar-full .day.past .dot{background:var(--skin-danger,#b77b85)}.calendar-full .section-title{font-size:20px}.calendar-full .month-card h2{margin-bottom:6px}
.timeline-full{height:100%;min-height:300px;display:flex;flex-direction:column;overflow:hidden}.timeline-full h2{margin-bottom:6px}.timeline-full .timeline-summary{margin-bottom:6px}.timeline-chart{flex:1;min-height:0;overflow:auto;padding:0 14px 0 0}.timeline-chart-inner{min-height:100%;height:100%;display:flex;flex-direction:column;--label-width:135px;min-width:460px}.time-axis{height:32px;flex:0 0 32px;position:relative;margin-left:var(--label-width)}.time-axis span{position:absolute;transform:translateX(-50%);font-size:10px;color:var(--skin-muted,#8994a6);top:6px;white-space:nowrap}.time-axis .major{font-size:13px;font-weight:800;color:var(--skin-text,#fff);top:2px}.time-axis span:first-child{transform:none}.time-axis span:last-child{transform:translateX(-100%)}.timeline-lanes{flex:1;min-height:210px;position:relative;display:flex;flex-direction:column}.time-grid{position:absolute;top:0;bottom:0;left:var(--label-width);right:0;pointer-events:none}.time-grid i{position:absolute;height:100%;border-left:1px dotted var(--skin-outline,#555d6b)}.time-grid i.major{border-left-color:var(--skin-outline,#9ba5b5)}.time-grid .current-line{position:absolute;top:0;bottom:0;width:2px;background:var(--good);z-index:3}.event-lane{display:flex;align-items:stretch;flex:1 1 0;min-height:38px;position:relative}.lane-caption{width:var(--label-width);flex:0 0 var(--label-width);display:flex;flex-direction:column;justify-content:center;padding-right:8px;font-size:14px;font-weight:700;overflow:hidden}.lane-caption small{color:var(--muted);font-weight:400;font-size:12px;margin-top:3px}.lane-plot{flex:1;position:relative;min-width:0}.timed-block{position:absolute;top:12%;bottom:12%;border:1px solid var(--event-color);border-left-width:4px;border-radius:10px;background:var(--event-bg);color:var(--skin-text,white);box-shadow:inset 0 1px 0 #ffffff29;display:flex;align-items:center;overflow:hidden;white-space:nowrap;padding:4px;font-size:13px;font-weight:700;cursor:pointer}.timed-block span{overflow:hidden;text-overflow:ellipsis}.timed-block.passed{opacity:.66}
@media(max-width:740px){.calendar-full .day-num{font-size:18px}.home-schedule .schedule-name{font-size:13px}.home-schedule .schedule-time{flex-basis:39px;font-size:12px}.schedule-time small{font-size:10px}.mini-day{font-size:14px}.mini-head h2{font-size:15px}.mini-head .btn{min-height:34px;min-width:34px}.mini-day span{width:20px;height:20px}.weather-temp{font-size:34px}.weather-sun{font-size:40px}.weather-desc{font-size:13px}.weather-stats{font-size:12px}.year-labels{font-size:11px}.timeline-chart-inner{--label-width:100px}.lane-caption{font-size:12px}.lane-caption small{font-size:10px}.time-axis span:not(.major){font-size:8px}}
@media(max-height:420px){.home-grid{height:auto;grid-template-rows:repeat(2,minmax(170px,auto))}.home-grid .card{min-height:170px}.calendar-full{min-height:290px}.timeline-full{min-height:290px}.year-progress{padding-top:4px;margin-top:4px}.weather-stats{padding-top:6px}}
/* Compact schedule and aligned time-axis labels. */
.home-schedule .list-item{padding:4px 0;min-height:0}.home-schedule .schedule-time{line-height:1.02}.home-schedule .schedule-time small{line-height:1.05}.home-schedule h2{margin-bottom:5px}.time-axis span:first-child,.time-axis span:last-child{transform:translateX(-50%)}.timeline-chart{padding-right:20px}

.progress-svg{height:110px;height:clamp(65px,19vh,128px)} .timeline-lanes{min-height:210px} .timed-block{min-width:0}.timed-block.instant{width:2px!important;padding:0;border:0;background:var(--event-color)}
/* V5: new features only; retain V4 palette, navigation, Trello and settings. */
.home-grid{grid-template-columns:repeat(6,minmax(0,1fr));grid-template-rows:minmax(0,1.08fr) minmax(0,1fr)}
.home-grid>.home-progress,.home-grid>.home-mini{grid-column:span 3}.home-grid>.home-schedule,.home-grid>.home-tasks,.home-grid>.home-weather{grid-column:span 2}
.home-progress{justify-content:space-between}.home-progress .progress-svg{height:clamp(48px,14vh,100px)}.home-progress .rings{min-height:88px}.home-progress .year-progress{margin-top:4px;padding-top:5px}.home-progress .ring-caption{margin-top:0}.home-progress .ring-name{font-size:15px}.mini-day.current span{border-radius:6px}.mini-day.elapsed{color:var(--skin-blue,#9bc3ff)}.mini-day.out{color:var(--skin-text,#505965)}.mini-day{min-height:0}.mini-day span{width:25px;height:25px}.mini-grid{min-height:0}.home-grid .home-mini{overflow:hidden}.home-tasks .task-title{font-weight:700;font-size:15px;overflow-wrap:break-word}.home-tasks .muted{font-size:12px}.home-weather .weather-main{gap:6px}.home-weather .weather-temp{font-size:36px}.home-weather .weather-sun{font-size:38px}.home-weather .weather-stats{flex-wrap:wrap;font-size:13px}.home-weather .weather-stats small{font-size:10px}.home-grid>.card h2{font-size:18px}
.month-toolbar{display:flex;align-items:center;justify-content:space-between;gap:4px;flex-shrink:0}.month-toolbar .section-title{margin:0;font-size:21px;font-weight:700}.month-arrows{display:flex;gap:5px}.month-arrows .btn{min-width:42px;padding:5px 10px;font-size:23px}.habit-controls{display:flex;gap:5px;align-items:center;flex-wrap:wrap;margin:5px 0}.habit-controls .btn{font-size:13px;min-height:40px;padding:5px 8px}.habit-target{font-size:13px;color:var(--muted);flex:1;min-width:40px}.mark-blue{background:var(--skin-blue2,#294a72);border-color:var(--skin-outline,#91c3ff)}.mark-red{background:var(--skin-redwash,#582c36);border-color:var(--skin-outline,#e88f8f)}.habit-controls button:disabled{opacity:.45}.habit-message:empty{display:none}.habit-message{font-size:12px;color:var(--danger)}.calendar-full .day{color:var(--text);font-family:inherit;cursor:pointer;overflow:hidden;min-width:0}.calendar-full .day.habit-blue{background:var(--skin-blue2,#294a72);border-color:var(--skin-outline,#5b86bb);color:var(--skin-text,#e8f1ff)}.calendar-full .day.habit-red{background:var(--skin-redwash,#582c36);border-color:var(--skin-outline,#ab5966);color:var(--skin-text,#ffe0e4)}.calendar-full .day.habit-untracked{background:var(--skin-tile,#1c293a);border-color:var(--skin-line,#354960);color:var(--skin-muted,#9cacc2)}.calendar-full .day.selected{outline:2px solid var(--skin-outline,#fff);outline-offset:-2px}.calendar-full .day.today:not(.selected){outline:2px solid var(--blue);outline-offset:-2px}.calendar-full .day.today:not(.habit-red):not(.habit-blue){background:var(--skin-tile,#232831)}.hijri-day{font-size:10px;color:var(--skin-warn,#d5c3a0);white-space:nowrap;line-height:1.1;margin-top:3px}.calendar-legend{font-size:11px;color:var(--muted);padding-top:5px;flex-shrink:0}.agenda-card{display:flex;flex-direction:column}.agenda-head{display:flex;align-items:center;justify-content:space-between;gap:5px;flex-shrink:0}.agenda-head h2{margin:0 0 6px}.agenda-head .btn{font-size:12px;padding:5px 8px}.agenda-scroll{flex:1;min-height:0;overflow:auto}.agenda-group{border-left:3px solid var(--skin-outline,#9bc3ff);padding:3px 0 4px 9px;margin:8px 0 13px}.agenda-group:nth-child(3n+2){border-color:var(--skin-outline,#82e4b3)}.agenda-group:nth-child(3n+3){border-color:var(--skin-outline,#ffbc79)}.agenda-date{font-weight:800;color:var(--skin-blue,#9bc3ff);font-size:14px;margin:0 0 5px}.agenda-event{padding:6px 0;border-bottom:1px solid var(--line);overflow-wrap:break-word}.agenda-event:last-child{border:0}.agenda-name{font-size:15px;font-weight:700}.agenda-event small{font-size:12px;display:block;margin-top:3px}.tracker-grid{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:9px;align-items:start}.tracker-metrics{display:flex;gap:8px}.tracker-metric{flex:1;padding:9px;border:1px solid var(--line);border-radius:10px;background:var(--panel2)}.tracker-metric .big-value{margin:5px 0;color:var(--blue)}.tracker-delta{font-size:18px;font-weight:700;margin-top:10px}.trend-row{display:grid;grid-template-columns:60px 1fr 58px;align-items:center;gap:7px;margin:12px 0;font-size:14px}.trend-track{height:13px;background:var(--skin-line,#434953);border-radius:6px;overflow:hidden}.trend-fill{display:block;height:100%;background:var(--skin-blue,#9bc3ff);border-radius:6px}.trend-pct{text-align:right}.pattern-row{display:flex;justify-content:space-between;gap:8px;font-size:14px;padding:6px 0;border-bottom:1px solid var(--line)}.tracker-import .label{margin-top:10px}.import-confirm{display:flex;align-items:center;gap:8px;margin:10px 0;font-size:14px}.import-confirm input{width:25px;height:25px;min-height:0;flex-shrink:0}.tracker-import textarea{min-height:65px}.tracker-import .btn{margin-top:8px}
@media(max-height:450px){.home-grid{height:auto;grid-template-rows:minmax(205px,auto) minmax(180px,auto)}.home-grid>.card{min-height:0}.home-progress .progress-svg{height:75px}.calendar-full{min-height:390px}}@media(max-width:740px){.home-grid .home-weather h2,.home-grid .home-tasks h2,.home-grid .home-schedule h2{font-size:15px}.home-weather .weather-temp{font-size:28px}.home-weather .weather-sun{font-size:28px}.home-weather .weather-stats{font-size:11px;gap:5px}.home-weather .weather-desc{font-size:12px}.home-tasks .task-title{font-size:13px}.home-progress .ring-name{font-size:13px}.home-progress .ring-caption{font-size:11px}.month-toolbar .section-title{font-size:17px}.habit-controls .btn{font-size:11px}.hijri-day{font-size:9px}.calendar-full .day-num{font-size:17px}.calendar-full .month-grid{gap:3px}.agenda-name{font-size:13px}}@media(max-width:480px){.home-grid{height:auto;grid-template-columns:1fr;grid-template-rows:auto}.home-grid>.card{grid-column:1;min-height:180px}.tracker-grid{grid-template-columns:1fr}}


.header-left{display:flex;align-items:center;gap:12px;min-width:0}.settings-shortcut{width:48px;min-width:48px;height:48px;padding:0;font-size:26px;flex-shrink:0}.settings-shortcut.active{background:var(--skin-blue2,#294a72);border-color:var(--skin-outline,#91c3ff)}.refresh-icon{display:inline-block;margin-right:6px;font-size:20px;line-height:1}.refreshing .refresh-icon{animation:refresh-spin .8s linear infinite}.refreshing{opacity:.85}.refresh-ok{border-color:var(--skin-outline,#82e4b3)!important}.refresh-error{border-color:var(--skin-outline,#ff9299)!important}@keyframes refresh-spin{to{transform:rotate(360deg)}}.event-lane{flex:0 0 58px;min-height:58px;max-height:58px}.timed-block{top:50%;bottom:auto;height:42px;min-height:42px;max-height:42px;transform:translateY(-50%)}.timeline-chart-inner{height:auto;min-height:100%}.timeline-lanes{flex:1 0 auto}.lane-caption{overflow:hidden}.lane-caption small{flex-shrink:0}.timeline-chart{overflow:auto}@media(max-width:740px){.header-left{gap:7px}.settings-shortcut{width:42px;min-width:42px;height:42px;min-height:42px}.event-lane{flex-basis:52px;min-height:52px;max-height:52px}.timed-block{height:38px;min-height:38px;max-height:38px}}@media(max-width:480px){.header-left .date{font-size:11px}.header-left .timebox{gap:5px}.refresh-icon{margin-right:3px}}
/* Home and shared tablet controls */
button{cursor:pointer;font-family:inherit;color:inherit;touch-action:manipulation}
button:focus-visible{outline:2px solid var(--skin-outline,#a5e3ff);outline-offset:2px}
button:active{filter:brightness(1.22)}
.still .refresh-icon{animation:none}
.clock{white-space:nowrap}
.sidebar{display:flex;flex-direction:column;gap:5px}
.tabbtn{margin:0;min-height:45px;max-height:75px;flex:1 0 45px;padding:3px 0}
.home-grid{grid-template-columns:repeat(12,minmax(0,1fr));grid-template-rows:minmax(0,1.05fr) minmax(0,1fr)}
.home-grid>.home-progress{grid-column:span 7;background:linear-gradient(120deg,var(--skin-tile,#1b222f),var(--skin-panel,#171b22) 60%)}
.home-grid>.home-mini{grid-column:span 5}
.balanced .home-grid>.home-progress,.balanced .home-grid>.home-mini{grid-column:span 6}
.home-grid>.home-schedule,.home-grid>.home-tasks,.home-grid>.home-weather{grid-column:span 4}
.home-progress .rings{min-height:0;align-items:stretch;gap:2px}
.home-progress .ring-unit{display:flex;flex-direction:column;align-items:center;justify-content:center;min-height:0}
.ring-graphic{flex:1 1 0;min-height:0;width:100%;position:relative}
.home-progress .progress-svg{position:absolute;top:0;left:0;width:100%;height:100%;margin:0}
.home-progress .ring-caption{font-size:13px;margin-top:2px}
.home-progress .year-progress{padding:9px 4px 1px;margin-top:10px}
.home-progress .ring-name{font-size:16px}
.year-labels{font-size:14px}.year-fill,.year-check{background:var(--skin-blue,#c6afff)}.year-track{margin:10px 4px 5px}
.home-grid .home-weather{padding:12px 15px;justify-content:space-between;background:radial-gradient(ellipse at 8% 28%,var(--skin-blue2,#223b55),transparent 65%),linear-gradient(150deg,var(--skin-tile,#192737),var(--skin-panel,#141d2a));border-color:var(--skin-line,#344b62);gap:4px}
.city-link{background:none;border:none;display:flex;width:100%;align-items:center;justify-content:space-between;font-weight:700;font-size:18px;padding:0;min-height:26px}
.city-link span{font-size:13px;color:var(--skin-blue,#aad8ff);font-weight:500}
.sky-hero,.wx-head{display:flex;align-items:center;gap:9px}
.sky-hero{flex:1.25;justify-content:space-evenly;min-height:53px}
.sky,.tiny-sky{width:54px;display:inline-block;flex:none;line-height:0}
.sky svg,.tiny-sky svg{width:100%;height:auto}
.sky-hero .degrees{font-size:42px;letter-spacing:-1.5px}
.sky-hero b{font-size:15px}.sky-hero small{font-size:13px;display:block;margin-top:4px;color:var(--skin-blue,#c3dafa);white-space:pre}
.wx-metrics{display:flex;justify-content:space-between;align-items:center;gap:3px;border-top:1px solid #ffffff20;padding:6px 0;flex:.5}
.wx-metrics small,.detail-stats small,.forecast-strip small,.wx-head small,.time-strip small{font-size:12px;display:block;color:var(--skin-muted,#b4c7db)}
.wx-metrics strong,.detail-stats strong{display:block;margin-top:4px;font-size:15px}
.forecast-strip{display:flex;justify-content:space-around;text-align:center;border-radius:11px;background:#080f1955;align-items:center;flex:1.05;min-height:57px;padding:5px}
.tiny-sky{width:23px;margin:2px auto;display:block}
.forecast-strip b{font-size:14px;display:block}
.stamp{font-size:11px;color:var(--skin-muted,#a9bccd);text-align:right}.cached{color:var(--skin-danger,#ffcf83)!important}
/* Weather */
.weather-page{height:100%;min-height:420px;display:flex;flex-direction:column;gap:8px}
.wx-toolbar,.control-head,.wx-foot,.wx-caption,.place,.legend,.option{display:flex;align-items:center;justify-content:space-between;gap:9px}
.wx-toolbar h2,.control-head h2{font-size:24px;margin:0 auto 0 4px;letter-spacing:-.5px}
.segments{display:flex;background:var(--skin-panel,#12161e);border:1px solid var(--skin-line,#373f4f);padding:3px;border-radius:13px;gap:3px}
.segments button,.time-strip button,.setting-menu button,.place{border:1px solid transparent;border-radius:9px;background:none;font-size:14px;font-weight:600;padding:9px 14px;color:var(--skin-muted,#becbdc)}
.segments button{min-width:56px;min-height:35px}
.segments .chosen,.time-strip .chosen,.setting-menu .current{background:var(--skin-blue2,#254463);color:var(--skin-text,#e6f3ff);border-color:var(--skin-outline,#5686b5)}
.wx-body{flex:1;min-height:0;display:grid;grid-template-columns:minmax(0,1fr) minmax(247px,29%);gap:9px}
.map-card,.location-card{display:flex;flex-direction:column;min-height:0;overflow:hidden}
.map-card{padding:0;position:relative;border-color:var(--skin-line,#344758)}
.atlas{position:relative;flex:1;isolation:isolate;overflow:hidden;background:radial-gradient(ellipse at 48% 50%,var(--skin-blue2,#123750),var(--skin-blue2,#0b2034) 74%);min-height:0}
.basemap{width:100%;height:100%;position:absolute;inset:0;overflow:visible;pointer-events:none}
.atlas:after{content:'';position:absolute;inset:0;box-shadow:inset 0 0 35px #0003;pointer-events:none}
.compass,.map-scale{position:absolute;color:var(--skin-muted,#b2cddb);font-size:11px;text-shadow:0 1px 3px #0a111b}
.compass{right:13px;top:12px;text-align:center}.compass span{display:block}.map-scale{bottom:7px;left:10px}
.pin{position:absolute;background:none;border:0;width:28px;height:28px;padding:0;transform:translate(-50%,-50%);border-radius:50%;font-size:12px;z-index:1}
.pin:before{content:'';background:var(--ink);box-shadow:0 0 0 2px var(--skin-line,#0d2031),0 0 9px var(--ink);width:8px;height:8px;position:absolute;top:10px;left:10px;border-radius:50%}
.pin.picked{z-index:3;box-shadow:inset 0 0 0 1px #b1e8ff80;background:#82cfff22}
.pin.picked:before{background:var(--skin-muted,white);width:10px;height:10px;top:9px;left:9px}
.pin i{position:absolute;left:50%;top:50%;height:1px;transform-origin:0 50%;background:#9cbcca88;pointer-events:none;z-index:-1}
.map-label{background:#101d2bf5;position:absolute;transform:translate(14px,14px);display:flex;gap:5px;align-items:center;padding:4px 6px;border:1px solid var(--skin-outline,#52697d);border-radius:7px;white-space:nowrap}
.map-name{color:var(--skin-text,#e0edfc)}.map-label b{font-size:13px}.arrow{display:inline-block;line-height:1;font-size:16px;font-weight:bold}
.picked .map-label{border-color:var(--skin-outline,#b6e0ff);background:var(--skin-blue2,#245581);box-shadow:0 2px 8px #0004}
.legend{padding:9px 12px;font-size:12px;justify-content:flex-end;background:var(--skin-panel,#16212d)}
.legend b{margin-right:auto}
.time-strip{display:flex;padding:6px;gap:5px;background:var(--skin-panel,#151f2a)}
.time-strip button{flex:1;min-width:0;padding:5px 2px;font-size:14px}
.time-strip small{margin-top:3px}
.location-card{padding:14px;background:linear-gradient(160deg,var(--skin-blue2,#1b2d42),var(--skin-panel,#171a21) 56%)}
.wx-head>div{margin-right:auto}.wx-head strong{font-size:20px}.wx-head small{margin-top:4px}
.wx-head .sky{width:38px}.detail-temp{font-size:30px;letter-spacing:-1px}
.wx-description{font-size:13px;color:var(--skin-blue,#c1d9f6);margin:10px 0}
.detail-stats{display:grid;grid-template-columns:1fr 1fr;gap:1px;background:#ffffff13;border-radius:11px;overflow:hidden;flex-shrink:0}
.detail-stats>div{padding:9px;background:var(--skin-panel,#121d2b)}
.detail-stats strong{font-size:17px}
.wx-caption{margin:15px 0 5px;color:var(--skin-muted,#a7bbd3);font-size:12px;font-weight:bold}
.place-list{flex:1;overflow:auto;min-height:0;scrollbar-width:thin}
.place{width:100%;padding:10px 8px;font-weight:400;border-bottom:1px solid #ffffff16;border-radius:0;color:var(--skin-text,white)}
.place.selected{background:var(--skin-blue2,#2a405a);border-radius:8px}
.place .arrow{margin-right:6px}
.wx-foot{color:var(--skin-muted,#9bb1c7);font-size:12px;margin:0 3px;flex-wrap:wrap;gap:4px}
.wx-foot a{color:var(--skin-blue,#a8d1f5)}
.map-blank{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);padding:18px;border:1px solid var(--skin-outline,#536671);background:#111c2cee;border-radius:14px;text-align:center}
.map-blank button{margin:14px auto 0}
/* Settings */
.control-room{max-width:1024px;margin:0 auto;padding:8px}
.control-head{margin:0 0 15px}.controls-grid{display:grid;grid-template-columns:195px minmax(0,1fr);gap:14px}
.setting-menu{display:flex;flex-direction:column;gap:6px}
.setting-menu button{display:flex;align-items:center;gap:11px;padding:13px 10px;font-size:15px;text-align:left}
.setting-menu span{width:25px;font-size:21px;line-height:1;text-align:center;color:var(--skin-blue,#97c6f9)}
.setting-pane,.gate{padding:22px;background:linear-gradient(145deg,var(--skin-tile,#1c2430),var(--skin-panel,#161920) 70%)}
.gate{width:100%;max-width:405px;margin:clamp(0px,7vh,72px) auto 0;border-radius:21px;background:radial-gradient(ellipse at top,var(--skin-blue2,#223954),var(--skin-panel,#181e28) 54%);padding:26px}
.gate h2,.gate p{text-align:center}.gate p{margin:8px 0 20px;font-size:14px}
.gate-icon{margin:0 auto 14px;width:52px;height:52px;background:var(--skin-blue2,#244b71);color:var(--skin-blue,#b1dbff);border:1px solid var(--skin-outline,#527fa7);border-radius:17px;padding:10px}
.setting-pane h2,.gate h2{letter-spacing:-.4px;font-size:22px;margin-bottom:5px}
.subpane .note{margin:0 0 16px}.control-room .label{display:block}
.option{border-top:1px solid var(--skin-line,#343c49);padding:11px 0;font-size:15px}
.option:last-child{padding-bottom:0}.control-room input{min-height:46px;padding:11px;font-size:15px;border-radius:11px}
.subpane>.row,.subpane>.btn,.subpane>.error,.subpane>.success{margin-top:14px}
.subpane>div>.label{margin-top:12px}
#prefNote{text-align:center;font-size:13px;margin:15px 0 2px;color:var(--skin-blue,#a7bed9)}
#prefNote.success{color:var(--good)}#prefNote.error{color:var(--danger)}
@media(min-height:710px) and (min-width:950px){
 .sky-hero .degrees{font-size:50px}.sky-hero .sky{width:64px}.tiny-sky{width:29px}
 .home-grid .home-weather{padding:15px 18px;gap:6px}.wx-metrics strong{font-size:17px}
 .home-progress .ring-name{font-size:19px}.home-progress .ring-caption{font-size:15px}
 .mini-day{font-size:20px}.mini-day span{height:32px;width:32px}
 .pin{font-size:13px}.map-label{padding:6px 8px}
}
@media(max-height:630px),(max-width:950px){
 .home-grid .home-weather{gap:3px;padding:9px 11px}.sky-hero{gap:5px}.sky{width:43px}.sky-hero .degrees{font-size:36px}
 .wx-metrics{padding:5px 0}.wx-metrics small{font-size:11px}.wx-metrics strong{font-size:14px}
 .forecast-strip{min-height:52px;padding:4px 2px}.tiny-sky{width:20px}.forecast-strip small{font-size:11px}.forecast-strip b{font-size:12px}
 .home-progress .year-progress{padding-top:6px;margin-top:6px}.year-track{margin:7px 4px 3px}
 .location-card{padding:10px}.detail-stats>div{padding:7px}.wx-caption{margin-top:9px}
 .control-room{padding:3px}.controls-grid{grid-template-columns:165px minmax(0,1fr);gap:10px}
 .setting-pane{padding:15px}.option{padding:7px 0;font-size:14px}.segments button{padding:7px 9px}
 .gate{margin-top:4px;padding:20px}.control-head{margin-bottom:10px}
}
@media(max-height:555px) and (min-width:701px){
 .home-grid{min-height:395px}.home-grid .home-weather{gap:2px;padding:6px 9px}
 .forecast-strip>div{display:flex;align-items:center;gap:2px;flex-direction:column}.forecast-strip{min-height:32px}
 .forecast-strip .tiny-sky{display:none}.sky-hero{min-height:43px}
 .home-progress .ring-caption,.year-ends{display:none}.mini-day span{height:20px;width:20px}
 .mini-head .btn{min-height:32px}.wx-toolbar h2{font-size:20px}
}
@media(max-width:890px){
 .wx-toolbar h2{font-size:19px}.weather-page{gap:5px}
 .wx-body{grid-template-columns:minmax(0,1fr) 222px;gap:6px}
 .wx-head strong{font-size:17px}.wx-head .sky{width:29px}.detail-temp{font-size:26px}
 .wx-head small,.detail-stats small{font-size:11px}.detail-stats strong{font-size:15px}
 .home-grid .home-weather{padding:8px}.sky-hero .sky{width:38px}.sky-hero .degrees{font-size:31px}
 .sky-hero b{font-size:13px}.sky-hero small{font-size:12px}.wx-metrics strong{font-size:13px}
 .pin{font-size:11px}.map-label{padding:3px 4px;gap:3px}.map-label b{font-size:12px}
 .segments button{padding:7px 8px;min-width:48px;font-size:13px}
 .date{font-size:13px}.clock{font-size:32px}
}
@media(max-width:700px){
 .home-grid{height:auto;grid-template-columns:repeat(2,minmax(0,1fr));grid-template-rows:245px 225px auto}
 .home-grid>.card,.balanced .home-grid>.card{grid-column:span 1}
 .home-grid>.home-weather,.balanced .home-grid>.home-weather{grid-column:span 2;min-height:219px}
 .home-progress .year-labels{font-size:11px}.home-grid .mini-head h2{font-size:15px}
 .controls-grid{display:block}.setting-menu{flex-direction:row;gap:3px;margin-bottom:10px}
 .setting-menu button{font-size:13px;justify-content:center;flex:1;padding:11px 3px;gap:3px}.setting-menu span{display:none}
 .weather-page{height:auto}.wx-body{display:flex;flex-direction:column}.map-card{height:465px}
 .location-card{height:400px}.wx-toolbar h2{display:none}.wx-toolbar{flex-wrap:wrap}
 .header-left .date{display:none}.wx-foot{font-size:11px}.option{flex-wrap:wrap}
}
@media(max-width:540px){
 .home-grid{display:flex;flex-direction:column}.home-grid>.card{min-height:185px;max-height:310px}
 .home-grid>.home-progress,.home-grid>.home-mini{height:254px}
 .setting-menu{display:grid;grid-template-columns:1fr 1fr}.clock{font-size:22px}
 .topbar,.top-actions{gap:5px}.battery-shell{display:none}.battery{font-size:12px}
 .map-card{height:400px}.legend{font-size:10px;gap:4px}.year-labels{font-size:12px}
 .weather-page .segments{flex:1}.weather-page .segments button{flex:1}
 .gate{padding:14px}.header-left{gap:4px}.mini-day span{height:22px;width:22px}
}
.home-weather{cursor:pointer}.city-link span{font-size:14px}
.time-strip button:disabled{opacity:.4;cursor:default}
.peak{font-size:12px;padding-top:9px;color:var(--skin-blue,#a6d8ff)}
.wx-description,.peak,.wx-caption,.wx-head{flex-shrink:0}
@media(max-width:780px){.wx-toolbar h2{display:none}.wx-toolbar{justify-content:space-between}}
@media(max-width:830px){.option{flex-wrap:wrap}}
@media(max-height:510px){.weather-page{min-height:373px}.wx-description,.wx-caption{margin:6px 0}.peak{padding-top:5px}}
@media(max-width:460px){.legend{flex-wrap:wrap;justify-content:space-between}.legend b{width:100%}}
.time-strip .hour-read{display:flex;gap:4px;align-items:center;justify-content:center;height:18px}
.hour-read .tiny-sky{width:18px;margin:0}
.tabicon{line-height:0}
@media(orientation:portrait) and (min-width:541px) and (max-width:1000px){
 .weather-page{height:100%;min-height:740px;gap:7px}
 .wx-body{display:grid;grid-template-columns:1fr;grid-template-rows:minmax(410px,1fr) 255px}
 .map-card,.location-card{height:auto}
 .location-card{display:grid;grid-template-columns:1fr 1fr;grid-template-rows:46px 34px minmax(105px,1fr) 29px;column-gap:16px;padding:13px}
 .location-card>.wx-caption{grid-area:1/2/2/3;margin:0 0 5px}
 .location-card>.place-list{grid-area:2/2/5/3}
 .location-card>.wx-head,.location-card>.wx-description,.location-card>.detail-stats,.location-card>.peak{grid-column:1}
 .location-card>.detail-stats>div{display:flex;flex-direction:column;justify-content:center}
 .home-grid{height:100%;grid-template-columns:repeat(2,minmax(0,1fr));grid-template-rows:minmax(225px,1fr) minmax(175px,1fr) minmax(210px,.9fr)}
 .home-grid>.card,.balanced .home-grid>.card{grid-column:span 1}
 .home-grid>.home-weather,.balanced .home-grid>.home-weather{grid-column:span 2;min-height:210px;padding:12px 20px;display:grid;grid-template-columns:1fr 1.1fr;grid-template-rows:auto 1fr auto auto;column-gap:16px}
 .home-weather .city-link,.home-weather .stamp{grid-column:1/-1}
 .home-weather .forecast-strip{grid-area:2/2/4/3;display:grid;grid-template-columns:1fr 1fr;gap:7px}
 .home-weather .forecast-strip>div{display:flex;flex-wrap:wrap;justify-content:center;align-items:center;gap:6px}
 .home-weather .forecast-strip small{width:100%}
 .home-weather .forecast-strip .tiny-sky{margin:0;width:26px}
 .home-weather .forecast-strip b{font-size:15px}
 .home-weather .sky-hero:last-of-type{grid-column:1/-1}
 .home-weather.no-hours .sky-hero,.home-weather.no-hours .wx-metrics,.home-weather .empty{grid-column:1/-1}
 .home-weather .wx-metrics{padding-top:11px}
 .home-grid .home-progress .year-labels{font-size:12px}
}
@media(orientation:portrait) and (min-width:541px) and (max-width:1000px){
 .location-card .wx-description{margin:0;align-self:center}
 .location-card .detail-stats>div{padding:5px 7px}
 .location-card .detail-stats strong{font-size:15px}
 .location-card .detail-stats small{font-size:11px}
 .location-card .wx-head strong{font-size:17px}
 .location-card .peak{font-size:11px}
 .header-left .date{display:block;font-size:12px}
}

.update-badge{background:var(--skin-blue2,#244d3b)!important;border-color:var(--skin-outline,#6ec8a1)!important;color:var(--skin-good,#b2f5cd)!important;font-weight:700;white-space:nowrap}
.update-version{display:flex;justify-content:space-between;align-items:center;border:1px solid var(--skin-line,#3b4e63);background:var(--skin-blue2,#1b3048);padding:15px;border-radius:12px;font-size:16px}
.update-version span{color:var(--skin-blue,#9fd2ff);font-weight:700}
.update-detail{margin:14px 0;white-space:pre-line;overflow-wrap:anywhere;font-size:15px;line-height:1.5}
.update-controls{gap:8px;flex-wrap:wrap}.update-controls .btn{min-height:46px}
.update-badge[hidden],.update-controls [hidden]{display:none!important}
@media(max-width:890px){.update-badge{font-size:13px;padding:7px 9px;min-width:0}}
@media(max-width:540px){.update-badge{font-size:12px;padding:6px}}
/* Tablet navigation. Keep the bottom corner clear for WallPanel. */
.nav-rail{flex:0 0 88px;min-width:0;padding-bottom:72px;background:var(--skin-bg,#111318);border-right:1px solid var(--skin-line,#30343e);position:relative}
.nav-rail .sidebar{width:100%;height:100%;position:relative;border:0;overflow-y:auto;overflow-x:hidden;overscroll-behavior:contain;scrollbar-width:none;touch-action:pan-y;padding:6px 6px 22px;gap:6px}
.sidebar::-webkit-scrollbar{display:none}
.nav-rail:after{content:'';position:absolute;bottom:71px;left:0;right:0;height:25px;pointer-events:none;background:linear-gradient(transparent,var(--skin-bg,#111318))}
.nav-rail .tabbtn{flex:1 0 60px;min-height:60px;max-height:76px;font-size:14px}
[hidden]{display:none!important}
/* Home */
.home-progress .ring-unit{display:flex;flex-flow:row nowrap;height:100%;gap:7px;padding:0 4px}
.ring-words{flex:none;text-align:left}
.home-progress .ring-graphic{height:100%;min-width:0}
.home-progress .ring-name{font-size:19px}
.home-progress .ring-caption{display:block;font-size:13px;color:var(--skin-muted,#abb5c5);margin-top:5px}
.home-progress .year-progress{padding:6px 3px 0;margin-top:7px}
.home-mini[role],.home-weather[role]{cursor:pointer;touch-action:manipulation}
.home-mini:focus-visible,.home-weather:focus-visible{outline:2px solid var(--blue)}
.mini-day{position:relative;color:var(--skin-text,#f1f3f8)}
.mini-day.elapsed{color:var(--skin-muted,#8794a6);font-weight:500}
.mini-day.current span{background:var(--skin-blue2,#354968);outline-color:var(--skin-outline,#a7c6ee)}
.mini-day .day-dash{position:absolute;top:2px;width:19px;height:3px;border-radius:4px;z-index:1}
.day-dash.blue,.journal .blue:not(.log-day){background:var(--skin-blue,#92bafa)}
.day-dash.red,.journal .red:not(.log-day){background:var(--skin-danger,#d59199)}
.home-mini .mini-head button,.month-toolbar button.btn.small{min-width:65px;height:42px;padding:0;font-size:24px}
.home-grid>.home-weather{display:flex;flex-direction:column;background:var(--skin-panel,#171a21);border-color:var(--skin-line,#393f4b);padding:13px 16px;gap:5px}
.conditions-title,.conditions,.current-stats{display:flex;align-items:center;justify-content:space-between}
.conditions-title strong{font-size:18px}.conditions-title span{font-size:12px;color:var(--skin-muted,#a7b1c2)}
.conditions{flex:1;justify-content:center;gap:9%;min-height:0}
.conditions .sky{width:30%;max-width:96px}
.conditions b{display:block;line-height:1.1;font-size:clamp(36px,6.6vh,66px);letter-spacing:-2px}
.conditions span:not(.sky){color:var(--skin-muted,#c1cad7);margin-top:4px;font-size:16px}
.current-stats{padding:12px 0 4px;border-top:1px solid var(--line);gap:5px}
.current-stats small{color:var(--skin-muted,#aab6c8);font-size:12px;display:block;margin-bottom:5px}
.current-stats strong{font-size:15px}
/* Month and Agenda */
.month-toolbar .section-title{flex:1;text-align:center}
.hijri-range{display:block;font-size:12px;color:var(--skin-muted,#d5c5a7);margin-top:3px;font-weight:400}
.calendar-tools,.mark-group,.checkin,.history-head,.csv-actions{display:flex;align-items:center;gap:7px}
.calendar-tools{margin:10px 0 5px;position:relative}
.calendar-target{flex:1;text-align:right;font-size:14px;margin-right:5px;color:var(--skin-muted,#bdc5d2)}
.calendar-tools .btn,.mark-group button,.return-now,.values-button{font-weight:700;font-size:14px;min-height:41px;border:1px solid var(--skin-line,#464d59);border-radius:10px;background:var(--skin-panel2,#262b35);padding:8px 12px}
.hijri-toggle[aria-pressed=true]{background:var(--skin-line,#493f32);border-color:var(--skin-outline,#a59477);color:var(--skin-warn,#ecdbaf)}
.mark-group .mark-blue,.log-day.blue{background:var(--skin-blue2,#2b394c);color:var(--skin-muted,#d2e6ff);border-color:var(--skin-outline,#536e92)}
.mark-group .mark-red,.log-day.red{background:var(--skin-panel2,#443339);color:var(--skin-danger,#ffd9dc);border-color:var(--skin-outline,#835b65)}
.mark-group .checked{box-shadow:inset 0 0 0 1px currentColor}
.mark-group .mark-clear{font-size:13px;font-weight:500;color:var(--skin-muted,#dce0e9)}
.mark-group button:disabled,.csv-actions button:disabled,.csv-review button:disabled{opacity:.38}
.habit-message:not(:empty){position:absolute;top:100%;left:0;z-index:5;padding:6px;background:var(--skin-tile,#20232c);border-radius:6px}
.calendar-full .month-grid{grid-template-rows:24px repeat(var(--weeks,6),minmax(32px,1fr));gap:5px}
.calendar-full .day{position:relative;border-radius:11px;background:var(--skin-tile,#23272f);border:1px solid var(--skin-line,#393e49)}
.calendar-full .day.blank{visibility:hidden}
.calendar-full .day.habit-untracked{background:var(--skin-panel,#1b1f26);border-color:var(--skin-line,#2a303a);color:var(--skin-muted,#909bad)}
.calendar-full .day.habit-blue{background:var(--skin-line,#303d4d);border-color:var(--skin-outline,#475b71);color:var(--skin-muted,#b6c9df)}
.calendar-full .day.habit-red{background:var(--skin-panel2,#433438);border-color:var(--skin-line,#61494f);color:var(--skin-danger,#dfbcc0)}
.calendar-full .day.today{outline:2px solid var(--skin-outline,#94bbef);outline-offset:-2px;color:var(--skin-text,#fff)}
.calendar-full .day.selected{outline:2px solid var(--skin-outline,#fff);outline-offset:-2px}
.calendar-full .day:has(.hijri-day){align-items:flex-start;padding-left:10%}
.calendar-full .day .hijri-day{position:absolute;right:7%;top:12%;font-weight:500;color:var(--skin-muted,#dbcaab);font-size:12px;margin:0}
.calendar-full .day .dots{position:absolute;bottom:7%;left:0;right:0;margin:0}
.agenda-card .agenda-head{min-height:42px;padding:0 1px}
.agenda-head h2{margin:0}.agenda-scroll{padding:4px 1px}
.agenda-scroll .agenda-group{border:1px solid var(--skin-line,#3c4350);background:var(--skin-tile,#222730);border-radius:12px;margin:7px 0 12px;padding:0;overflow:hidden}
.agenda-group .agenda-date{display:flex;align-items:center;justify-content:space-between;width:100%;margin:0;border:0;padding:11px 12px;background:var(--skin-panel2,#303641);color:var(--skin-text,#fff);font-size:16px;text-align:left;font-weight:700}
.agenda-date small{color:var(--skin-muted,#c4d4e9);font-size:13px}
.agenda-event{position:relative;display:flex;align-items:center;gap:10px;padding:11px 10px 11px 16px;border-color:var(--skin-line,#373f4e)}
.agenda-event:before{content:'';position:absolute;left:6px;top:9px;bottom:9px;width:3px;border-radius:3px;background:var(--skin-muted,#fafafa)}
.agenda-time{font-size:14px;flex:0 0 47px;font-weight:700}.agenda-time small{font-weight:400;font-size:12px;margin-top:2px}
.agenda-name{overflow-wrap:anywhere;min-width:0;font-weight:500}
/* Check-in, periods and weekday distribution */
.journal{height:100%;min-height:435px;display:grid;grid-template-columns:minmax(0,.95fr) minmax(0,1.15fr);grid-template-rows:auto minmax(205px,1.06fr) minmax(160px,1fr);gap:9px}
.journal>.card{min-height:0;display:flex;flex-direction:column;padding:14px 17px}
.journal .checkin{position:relative;grid-column:1/-1;flex-direction:row;padding:10px 15px;gap:12px}
.selected-date strong{font-size:21px}.selected-date small{color:var(--skin-muted,#afbaca);font-size:14px;margin-left:10px}
.checkin .mark-group{margin-left:auto}.checkin button{min-width:96px;font-size:16px}
.checkin .mark-clear,.checkin .return-now{font-size:14px;min-width:59px}
.run-pair{display:flex;justify-content:space-around;border-bottom:1px solid var(--line);padding-bottom:10px}
.run-pair>div{flex:1;text-align:center}.run-pair>div+div{border-left:1px solid var(--line)}
.run-pair strong{display:block;margin-top:3px;font-size:31px;color:var(--skin-blue,#a8ceff);line-height:1.1}
.run-pair strong span{font-size:16px}
.journal small{font-size:13px;color:var(--skin-muted,#bdc6d5)}
.period-results{flex:1;min-height:0;display:flex;align-items:center;justify-content:space-evenly;gap:10px;padding-top:9px}
.score-ring{position:relative;display:grid;place-items:center;background:var(--skin-line,#363d49);width:clamp(80px,17vh,145px);height:clamp(80px,17vh,145px);border-radius:50%}
.score-ring:before{content:'';position:absolute;inset:10%;border-radius:50%;background:var(--skin-panel,#171a21)}
.score-ring strong{position:relative;font-size:clamp(18px,3.3vh,30px)}
.breakdown{width:46%;font-size:14px}.breakdown>div{margin-top:7px;background:none!important;display:flex;align-items:center;gap:7px;color:var(--skin-muted,#cad3df)}
.breakdown>div b{margin-left:auto;color:var(--skin-text,white)}
.breakdown i{height:9px;width:9px;background:var(--skin-line,#535c6a);border-radius:50%}
.breakdown .red i{background:var(--skin-danger,#d59199)}.breakdown .blue i{background:var(--skin-blue,#92bafa)}
.journal h2{margin:0;font-size:18px}.history-head{justify-content:space-between}
.history-head .segments button{padding:5px 10px;font-size:13px;min-height:32px}
.history-cells{display:grid;flex:1;min-height:0;grid-template-columns:repeat(7,minmax(0,1fr));grid-template-rows:20px;grid-auto-rows:1fr;gap:5px;margin-top:7px}
.history-cells small{text-align:center;align-self:center}
.log-day{border-radius:8px;padding:0;font-size:16px;border:1px solid var(--skin-line,#3a414d);background:var(--skin-tile,#22272f);color:var(--skin-muted,#a9b4c6);font-weight:600}
.log-day.picked-day{outline:2px solid var(--skin-outline,#fff);outline-offset:-2px}
.month-bars{flex:1;display:grid;grid-template-rows:repeat(6,1fr);margin-top:8px}
.journal-row{display:grid;grid-template-columns:36px 1fr 44px;align-items:center;gap:8px;font-size:14px}
.journal-row b{text-align:right;font-size:13px}
.split-bar,.weekday-bar{display:flex;overflow:hidden;background:var(--skin-panel2,#333944);border-radius:5px}
.split-bar{height:11px}.weekday-bar{width:50%;max-width:38px;flex-direction:column;flex:1;margin:5px 0}
.week-bars{display:flex;flex:1;min-height:0;gap:5px;margin:12px 0 6px}
.week-bars>div{flex:1;display:flex;flex-direction:column;align-items:center;font-size:13px}
.record-note{color:var(--skin-muted,#aeb9ca);text-align:center;font-size:12px}
.csv-info,.csv-review:not(:empty){background:var(--skin-panel2,#232c39);padding:13px;border-radius:10px;margin-bottom:12px;overflow-wrap:anywhere}
.csv-actions{flex-wrap:wrap;margin:12px 0}
.csv-review label{display:flex;align-items:center;font-size:14px;margin-bottom:10px;gap:10px}
.control-room .csv-review input{width:22px;min-height:22px;flex-shrink:0}
.csv-review p{font-size:14px}
/* Shaded forecast field and quiet city selection */
.field-map,.flow-map{position:absolute;pointer-events:none}
.field-map{left:50%;top:50%;transform:translate(-50%,-50%)}
.flow-map{left:0;top:0;width:100%;height:100%}
.compass,.map-scale{z-index:1}
.atlas .pin:not(.picked):before{background:var(--skin-muted,#d9e4ed);box-shadow:0 0 0 1.5px var(--skin-line,#132436);opacity:.88;height:6px;width:6px;top:11px;left:11px}
.atlas .pin.picked .map-label{background:var(--skin-panel,#17212e);border-color:var(--skin-outline,#a1c8f6)}
.map-card,.location-card,.time-strip,.legend{background:var(--skin-panel,#171a21);border-color:var(--skin-line,#393f4b)}
.legend{padding:11px 14px;gap:10px;font-size:13px}
.legend .ramp{width:31%;height:7px;border-radius:6px}
.values-button{order:3;min-height:44px;padding:8px 14px}
.values-button[aria-pressed=true]{background:var(--skin-blue2,#294a72);border-color:var(--blue)}
.wx-toolbar{justify-content:flex-start}.wx-toolbar .segments:nth-of-type(2){margin-left:auto}
.location-card{padding:16px}
.detail-stats{background:none;gap:7px;overflow:visible}
.detail-stats>div{background:var(--skin-tile,#222730);border-radius:9px;padding:10px}
.detail-stats strong{font-size:16px}.peak{color:var(--skin-muted,#bdc7d6)}
.wx-caption{border-top:1px solid var(--line);padding-top:12px}
.place.selected{background:var(--skin-blue2,#29384d)}
.wx-foot{font-size:11px}.time-strip{gap:8px}
@media(max-height:670px),(max-width:950px){
 .journal>.card{padding:10px 12px}.journal .checkin{padding:7px 12px}
 .score-ring{width:clamp(77px,15vh,100px);height:clamp(77px,15vh,100px)}
 .run-pair strong{font-size:26px}.breakdown{font-size:13px}.breakdown>div{margin-top:5px}
 .journal h2{font-size:17px}.journal-row{font-size:13px}
 .history-cells{gap:4px;margin-top:4px}.history-head .segments button{min-height:30px}
 .location-card{padding:11px}.detail-stats>div{padding:8px}.wx-caption{margin-top:10px;padding-top:9px}
 .month-toolbar button.btn.small,.home-mini .mini-head button{min-width:56px;min-height:36px;height:36px}
 .mini-day span{height:80%;max-height:26px;max-width:27px}.mini-day .day-dash{height:2px;top:0}
 .calendar-tools{margin:7px 0 3px}.calendar-tools button,.calendar-tools .btn{font-size:13px;padding:6px 9px;min-height:37px}
 .calendar-full .day-num{font-size:20px}.calendar-full .day .hijri-day{font-size:11px}
 .home-progress .ring-name{font-size:17px}.home-progress .ring-caption{font-size:12px}
 .home-grid>.home-weather{padding:11px 12px}
}
@media(max-height:560px),(max-width:900px){
 .home-progress .ring-unit{padding:0 2px;gap:5px}.home-progress .ring-name{font-size:15px}.home-progress .ring-caption{font-size:11px}
 .calendar-tools,.mark-group{gap:4px}.calendar-target{font-size:12px;margin-right:0}
 .calendar-tools button,.calendar-tools .btn{font-size:12px;padding:5px 7px;min-height:34px}
 .calendar-full .day-num{font-size:17px}.calendar-full .day .hijri-day{font-size:10px}
 .calendar-full .day .dot{height:4px;width:4px}.calendar-full .month-grid{gap:3px}
 .calendar-full .month-card{padding:8px}.calendar-full .day:has(.hijri-day){padding-left:7%}
 .calendar-full .month-toolbar .section-title{font-size:17px}
 .conditions-title strong{font-size:16px}.current-stats small{font-size:11px}.current-stats strong{font-size:13px}
 .current-stats{padding:7px 0 2px}.conditions span:not(.sky){font-size:14px}
 .location-card{padding:9px}.detail-stats>div{padding:6px}.detail-stats strong{font-size:14px}
 .wx-caption{margin:7px 0 3px;padding-top:7px}.peak{font-size:11px}
 .journal{min-height:390px;gap:7px;grid-template-rows:auto minmax(165px,1.1fr) minmax(144px,1fr)}
 .journal>.card{padding:8px 10px}.journal .checkin{padding:5px 10px}
 .journal .checkin button{font-size:14px;min-height:38px}
 .journal small,.breakdown,.journal-row b,.week-bars>div,.record-note{font-size:12px}
 .history-head .segments button{min-height:25px;font-size:12px}
 .history-cells{grid-template-rows:16px;gap:3px}.log-day{font-size:14px}
 .week-bars{margin:6px 0}.run-pair{padding-bottom:6px}.month-bars{margin-top:5px}
 .run-pair strong{font-size:23px}.split-bar{height:8px}
 .agenda-date,.agenda-name{font-size:14px}.agenda-time{font-size:13px;flex-basis:41px}
}
@media(max-width:740px){
 .nav-rail{flex-basis:75px}.nav-rail .tabbtn{font-size:13px}
 .mini-head h2{font-size:14px!important}.home-mini .mini-head button{min-width:40px;height:34px}
 .calendar-full{grid-template-columns:1fr;grid-template-rows:460px minmax(280px,1fr);height:auto}
 .journal{height:auto;grid-template-columns:1fr;grid-template-rows:auto 215px 245px 200px 210px}
 .journal .checkin{flex-wrap:wrap;gap:6px}.journal .checkin button{min-width:0;padding:8px 10px}
 .selected-date small{display:none}.journal .checkin .mark-group{margin-left:auto}
 .home-progress .ring-unit{flex-direction:column}.home-progress .ring-words{text-align:center}
 .home-progress .ring-graphic{flex:1;width:100%}
 .setting-menu{display:grid;grid-template-columns:repeat(3,1fr)}
 .wx-toolbar{gap:4px;flex-wrap:wrap}.values-button{font-size:12px;padding:6px 9px}
}
@media(orientation:portrait) and (min-width:541px) and (max-width:1000px){
 .home-grid>.home-weather{display:grid;grid-template-rows:auto 1fr;grid-template-columns:1fr 1fr;padding:14px 19px}
 .conditions-title{grid-column:1/-1}.current-stats{flex-direction:column;gap:12px;border:0;padding:0;width:100%}
 .current-stats>div{display:flex;align-items:center;justify-content:space-between;width:90%;border-bottom:1px solid var(--skin-line,#343b47);padding-bottom:9px}
 .current-stats small{margin:0;font-size:14px}.current-stats strong{font-size:16px}
 .home-progress .ring-unit{flex-direction:column}.home-progress .ring-words{text-align:center}.home-progress .ring-graphic{width:100%}
 .calendar-full{height:100%;grid-template-columns:1fr;grid-template-rows:minmax(420px,1.4fr) minmax(250px,1fr)}
 .journal{height:100%;grid-template-columns:1fr 1fr;grid-template-rows:auto 1fr 1.25fr 1fr;min-height:715px}
 .journal .run-card,.journal .history{grid-column:1/-1}
 .score-ring{width:116px;height:116px}
 .location-card{grid-template-rows:40px 33px 1fr 24px;padding:10px}
 .wx-caption{border:0}
}
@media(max-width:540px){
 .nav-rail{flex-basis:66px}.nav-rail .tabbtn{font-size:11px}.calendar-tools{flex-wrap:wrap}
 .wx-toolbar .segments{flex:auto}.wx-toolbar .segments button{padding:6px 2px;min-width:36px}
 .calendar-full .day .hijri-day{font-size:9px;position:static}.calendar-full .day{align-items:center!important}
 .home-grid>.home-weather{min-height:230px}.journal .checkin .mark-group{width:100%}
 .calendar-full .month-toolbar .btn.small{min-width:40px}
}
/* Keep small screens legible and leave a little space above each marker. */
.nav-rail .tabbtn{flex-basis:57px;min-height:57px}
.mini-day .day-dash{top:calc(50% - 12px);height:3px;width:16px}
.mini-day span{transform:translateY(2px)}
.mini-day.current span{height:69%;max-height:24px}
.calendar-full .day.with-hijri{align-items:flex-start;padding-left:9%}
.calendar-full .day .hijri-day{right:8%;font-variant-numeric:tabular-nums}
.hijri-day.month-start{font-weight:bold;border-bottom:1px solid currentColor}
.current-stats>div{white-space:nowrap}
.journal .selected-date small{display:inline}
@media(max-height:545px){
 .mini-day .day-dash{top:1px;height:2px;width:14px}
 .mini-day span{font-size:14px;transform:translateY(2px)}
 .mini-day.current span{height:76%}
 .home-grid .home-mini{padding:7px}
 .calendar-full .day.with-hijri .day-num{transform:translateY(2px)}
 .home-progress .year-ends{display:none}
}
@media(max-width:740px) and (min-width:651px) and (orientation:landscape){
 .calendar-full{height:100%;min-height:390px;grid-template-columns:minmax(0,1.4fr) minmax(0,.86fr);grid-template-rows:1fr}
 .journal{height:100%;grid-template-columns:1fr 1.1fr;grid-template-rows:auto minmax(172px,1.1fr) minmax(140px,1fr)}
 .journal .checkin .mark-group{margin-left:auto}
 .history-head .segments button{padding:4px}
 .run-pair strong{font-size:21px}
 .calendar-tools button,.calendar-tools .btn{padding:4px;font-size:11px}
 .calendar-full .day .hijri-day{font-size:9px}
 .mini-day span{font-size:13px}.current-stats{gap:2px}
 .home-grid>.home-weather{padding:7px}
 .conditions-title span{font-size:10px}.current-stats small{font-size:10px}
 .home-progress .ring-unit{flex-direction:row}.home-progress .ring-words{text-align:left}
 .home-progress .ring-name{font-size:14px}.home-progress .ring-caption{font-size:10px}
 .year-labels{font-size:11px}
}
@media(max-width:740px) and (orientation:portrait){
 .week-bars{gap:2px}.week-bars>div,.week-bars small{font-size:10px}
 .current-stats{justify-content:space-evenly}
}
@media(max-width:540px){.journal .selected-date small{display:none}}

/* Keep both calendar systems centred. Size the pair to the available day cell. */
.calendar-full .month-card .month-grid .day.with-hijri{
 align-items:center;justify-content:center;flex-direction:column;gap:2px;
 padding:1px 0 6px;font-variant-numeric:tabular-nums;line-height:1
}
.calendar-full .month-grid .day.with-hijri .day-num{
 font-size:var(--civil-size,24px);font-weight:700;line-height:1;transform:none
}
.calendar-full .month-grid .day.with-hijri .hijri-day{
 position:static;color:var(--skin-warn,#e4cda0);font-size:var(--lunar-size,17px);
 line-height:1;font-weight:600;margin:0;border:none
}
.calendar-full .month-grid .day.with-hijri .month-start{color:var(--skin-danger,#ffda8a)}
.calendar-full .month-card .month-grid.paired .day.with-hijri{flex-direction:row;gap:5px}
.calendar-full .month-grid .day.with-hijri .dots{bottom:2px;gap:3px}
.calendar-full .month-grid .day.with-hijri .dot{width:4px;height:4px}
.calendar-full .hijri-range{font-size:14px;letter-spacing:.15px}
.todo-setup{padding:0 0 12px;border-bottom:1px solid var(--line);margin-bottom:14px}
.todo-setup h3{font-size:17px;margin-bottom:10px}
.todo-form,.todo-connected,.todo-actions,.task-heading{display:flex;align-items:center;gap:9px;justify-content:space-between}
.todo-form{align-items:flex-end;margin-bottom:8px}.todo-form>div,.todo-form select{min-width:0;flex:1}
.todo-form select{font:inherit;background:var(--skin-panel,#12161e);border:1px solid var(--skin-line,#465161);color:var(--skin-text,#fff);padding:10px;border-radius:10px;min-height:44px}
.todo-connected{margin:4px 0 10px}.todo-setup .note,.todo-dialog .note{margin:7px 0;overflow-wrap:anywhere}
.todo-setup .note:empty,.todo-dialog .note:empty{display:none}
.todo-code{letter-spacing:4px;font-size:26px;color:var(--blue);font-weight:700;margin:13px 0}
.todo-help summary{cursor:pointer;padding:8px 0;color:var(--blue);font-size:14px}
.todo-help li{margin-bottom:8px;line-height:1.45;color:var(--skin-muted,#c0cad7);font-size:14px}
.todo-setup .error,.todo-dialog .error{margin:8px 0;font-size:14px}
.task-plus{border:1px solid var(--skin-outline,#55759c);border-radius:10px;padding:0;width:42px;height:37px;flex:none;background:var(--skin-blue2,#263d5a);color:var(--skin-blue,#cde5ff);font-size:25px;line-height:1}
.todo-overlay{position:fixed;inset:0;top:0;left:0;bottom:0;right:0;z-index:200;background:rgba(5,7,11,.8);overflow:auto;display:flex;padding:12px}
.todo-dialog{width:420px;max-width:100%;margin:auto;padding:20px}
.todo-dialog label{display:block;margin-top:14px}.todo-dialog input{background:var(--skin-bg,#0e1118)}
.todo-actions{justify-content:flex-end;margin-top:15px}.todo-actions button:disabled{opacity:.65}
@media(max-width:740px){.todo-form{flex-wrap:wrap}.todo-form>div{min-width:150px}.calendar-full .hijri-range{font-size:12px}}
.calendar-full .month-card .month-grid .day.with-hijri{gap:3px}
.calendar-full .month-card .month-grid.paired .day.with-hijri{gap:5px}

#moon{width:44px;height:44px;min-width:44px;padding:0;color:var(--skin-blue,#c0ceff);display:flex;align-items:center;justify-content:center}
#bed[hidden]{display:none!important}#bed{position:fixed;inset:0;top:0;bottom:0;left:0;right:0;z-index:9999;display:flex;align-items:center;justify-content:center;background:#060912dc;padding:16px}
#bed section{width:430px;max-width:100%;max-height:100%;overflow:auto;padding:24px;border-radius:22px;background:linear-gradient(150deg,var(--skin-blue2,#202d42),var(--skin-panel,#151a23));border:1px solid var(--skin-line,#435372)}
#bed h2{font-size:24px;margin:0}#bed p{color:var(--skin-muted,#c5d3e6);font-size:16px;line-height:1.4;margin:12px 0}
#bedMessage{color:var(--skin-danger,#ffadaf)}.bedActions{display:flex;gap:10px;margin-top:20px}.bedActions button{flex:1;min-height:48px}
/* Keep the main date prominent. The first of each lunar month has a gold label. */
.calendar-full .month-card .month-grid .day.with-hijri{display:block;position:relative;padding:0;text-align:center}
.calendar-full .month-card .month-grid .day.with-hijri .day-num{position:absolute;left:44%;top:60%;transform:translate(-50%,-50%);line-height:1;font-size:var(--civil-size,25px)}
.calendar-full .month-card .month-grid .day.with-hijri .hijri-day{position:absolute;top:5%;right:5%;color:var(--skin-warn,#e1cba7);font-weight:500;line-height:1.1;font-size:var(--lunar-size,15px);white-space:nowrap}
.calendar-full .month-card .month-grid .day.with-hijri .month-start{background:var(--skin-line,#544634);color:var(--skin-warn,#ffe4ae);border-radius:5px;padding:1px 3px;top:4%;right:5%;font-size:var(--start-size,12px);font-weight:700}
.calendar-full .month-card .month-grid .day.new-lunar{border-color:var(--skin-outline,#9e835e)}
.calendar-full .month-card .month-grid .day.new-lunar .day-num{top:61%;left:49%}
.calendar-full .month-card .month-grid .day.with-hijri .dots{bottom:4%}
.calendar-full .month-card .month-grid.tight .day.with-hijri .day-num{left:38%;top:60%}
.calendar-full .month-card .month-grid.tight .day.new-lunar .day-num{left:44%;top:61%;font-size:var(--start-civil)}
.calendar-full .month-card .month-grid.tight .day.with-hijri .month-start{padding:1px 3px}
.fire-settings{border-top:1px solid var(--line);margin-top:18px;padding-top:16px}
.fire-title,.fire-form,.guard-tools{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:10px}
.fire-title{justify-content:space-between}.fire-title h3{margin:0;font-size:19px}
.fire-form select,.fire-form input{min-width:0;background:var(--skin-panel,#10151f);color:var(--skin-text,#eef5fd);font:inherit;border:1px solid var(--skin-line,#454f61);border-radius:10px;padding:10px;height:45px}
.fire-form select{flex:2 1 215px;max-width:100%}.fire-form input{flex:1 1 125px}
.fire-badge{background:var(--skin-blue2,#273449);color:var(--skin-blue,#c9e0ff);border-radius:8px;padding:7px 10px;font-size:13px}
.fire-badge.available{color:var(--skin-danger,#ffdc9d);background:var(--skin-line,#4b3d2c)}
.fire-settings .note{margin:8px 0 12px}.guard-tools .note{width:100%;margin-bottom:0}
.fire-notes summary{padding:12px 0;color:var(--blue);cursor:pointer}
.guard-tools{margin-top:14px;padding-top:5px;border-top:1px solid var(--line)}
@media(max-width:850px){.topbar .date{font-size:12px}.topbar .clock{font-size:29px}}
@media(max-width:745px){.topbar .date{display:none}}
@media(max-width:520px){#refreshLabel,.topbar .battery{display:none!important}.topbar .clock{font-size:21px}.refresh-icon{margin:0}}
body.pin-active .topbar,body.pin-active .nav-rail{display:none}
body.pin-active .content{padding:0}
.pin-screen{background:radial-gradient(ellipse at 24% 42%,var(--skin-blue2,#1a293d) 0%,var(--skin-panel,#121923) 38%,var(--skin-bg,#0e1118) 76%);height:100%;min-height:350px;display:flex;flex-direction:column;color:var(--skin-text,#f3f7ff);padding:0 5vw 4vh}
.pin-top{display:flex;align-items:center;justify-content:space-between;min-height:64px;height:12vh}
.pin-top button,.pin-pad button{font-family:inherit;cursor:pointer;display:flex;align-items:center;justify-content:center;touch-action:manipulation;transition:background .1s}
.pin-top .pin-back{padding:0 16px 0 10px;height:44px;border-radius:14px;gap:5px;color:var(--skin-muted,#d3dfef);font-size:16px;border:1px solid var(--skin-line,#394352);background:var(--skin-tile,#1c2430)}
.pin-clock{font-size:19px;font-weight:600;font-variant-numeric:tabular-nums;color:var(--skin-muted,#bdcadd)}
.pin-grid{display:grid;grid-template-columns:1fr 1fr;flex:1;align-items:center;width:100%;max-width:1160px;margin:auto;min-height:0;padding-bottom:3vh}
.pin-info{display:flex;flex-direction:column;align-items:center;text-align:center;padding:0 3vw 0 0}
.pin-icon{display:grid;place-items:center;width:12vh;height:12vh;min-height:56px;min-width:56px;max-height:90px;max-width:90px;border:1px solid var(--skin-outline,#4b688d);background:linear-gradient(145deg,var(--skin-blue2,#304f76),var(--skin-blue2,#1d304c));color:var(--skin-blue,#b8d6ff);border-radius:29%;margin-bottom:4vh}
.pin-icon svg{width:50%;height:50%}
.pin-label{text-transform:uppercase;color:var(--skin-blue,#a4c9f9);letter-spacing:2.3px;font-weight:700;font-size:13px}
.pin-info h1{font-size:clamp(32px,4.6vw,54px);letter-spacing:-1.5px;margin:1.5vh 0 4vh;line-height:1.15}
.pin-dots{display:flex;gap:clamp(7px,1.45vw,18px)}
.pin-dots i{width:clamp(13px,1.65vw,22px);height:clamp(13px,1.65vw,22px);border:2px solid var(--skin-outline,#7489a4);border-radius:50%}
.pin-dots i.filled{background:var(--skin-blue,#9dc9ff);border-color:var(--skin-outline,#9dc9ff)}
.pin-note{margin:4vh 0 0;color:var(--skin-muted,#b7c3d5);font-size:clamp(15px,1.7vw,20px);line-height:1.5;min-height:3em;max-width:340px}
.pin-error{color:var(--skin-danger,#ffafb4)}
.pin-pad{display:grid;width:96%;max-width:460px;margin:auto;grid-template-columns:repeat(3,1fr);grid-template-rows:repeat(4,minmax(0,1fr)) minmax(0,.86fr);height:100%;max-height:550px;gap:clamp(8px,1.9vh,16px)}
.pin-key,.pin-submit{border-radius:clamp(14px,2.8vh,22px);border:1px solid var(--skin-line,#3b4658);background:linear-gradient(145deg,var(--skin-panel2,#252e3d),var(--skin-tile,#1e2531));color:var(--skin-text,#f5f8ff);font-size:clamp(26px,5.1vh,41px);font-weight:500;padding:0}
.pin-pad .pin-fn{font-size:17px;font-weight:600;color:var(--skin-muted,#b8cbe5);background:var(--skin-panel,#171e29)}
.pin-submit{grid-column:1/-1;gap:14px;font-size:clamp(17px,3vh,23px);font-weight:600;background:var(--skin-blue2,#315d9d);border-color:var(--skin-outline,#6895d6)}
.pin-arr{font-size:1.4em;font-weight:400}
.pin-submit:disabled{color:var(--skin-blue,#b2c8e6);background:var(--skin-blue2,#203653);border-color:var(--skin-line,#355175);cursor:default}
.pin-screen button:active:not(:disabled){background:var(--skin-blue2,#416797)}
.pin-screen button:focus-visible{outline:3px solid var(--skin-outline,#93beff);outline-offset:2px}
@media(orientation:portrait),(max-width:555px){
 .pin-screen{padding:0 6vw 4vh;min-height:580px}
 .pin-top{height:9vh;min-height:54px}
 .pin-grid{grid-template-columns:1fr;grid-template-rows:auto 1fr;gap:2vh;padding:0}
 .pin-info{padding:0}.pin-icon{width:7vh;height:7vh;min-width:40px;min-height:40px;margin-bottom:2vh}
 .pin-info h1{font-size:clamp(26px,4.3vh,46px);margin:1vh 0 2.5vh}
 .pin-note{margin:2vh 0 0;min-height:2em}
 .pin-pad{gap:1.2vh;max-height:600px}
}
.control-room .option{flex-wrap:wrap;gap:9px;padding:13px 0}
.option .segments{max-width:100%;flex-wrap:wrap}
.control-room .segments button{font-size:14px;min-height:39px;padding:8px 12px}
.setting-menu{position:sticky;top:0;align-self:start;max-height:calc(100vh - 90px);overflow:auto;background:var(--skin-panel,#10141c);z-index:2;padding:6px;border:1px solid var(--skin-line,#303846);border-radius:16px}
.control-room .option strong{font-weight:600}
.control-room .subpane h2{font-size:23px}
.subpane .subhead{font-size:13px;color:var(--skin-blue,#a2c7f4);text-transform:uppercase;letter-spacing:1.5px;margin:18px 0 8px}
.control-room .option .segments .chosen{background:var(--skin-blue2,#2a4a70);border-color:var(--skin-outline,#608cc4);color:var(--skin-text,white)}
#prefNote{margin:12px 0;text-align:center;font-size:13px}
body.no-date #date,body.no-dash .day-dash,body.icons-only .tabbtn span+span{display:none!important}
body.icons-only .nav-rail{flex-basis:64px}
body.icons-only .tabbtn{justify-content:center;align-items:center}
body.icons-only .tabicon svg{height:26px;width:26px}
body.compact-agenda .agenda-event{padding-top:6px;padding-bottom:6px}
body.compact-agenda .agenda-card{margin-bottom:6px}
.github{border-top:1px solid var(--line);margin-top:18px;padding-top:16px}
.github h3{margin:0;font-size:19px}
.github .gh-fields{display:grid;grid-template-columns:1fr 2fr;gap:12px;margin-bottom:12px}
.gh-fields>div:first-child{grid-column:1/-1}
.gh-fields>div{min-width:0}.github input{width:100%}
.github .gh-status{line-height:1.5;font-size:15px;color:var(--skin-muted,#c8d8f0);margin:12px 0;overflow-wrap:anywhere}
.github label.trust{display:flex;align-items:center;gap:12px;font-size:14px;line-height:1.5;margin:10px 0 16px}
.github label.trust input{min-height:22px;width:22px;height:22px;flex-shrink:0}
@media(max-width:760px){.setting-menu{position:static}.control-room .segments button{padding:7px 9px}.pin-dots{gap:8px}}
.update-tabs{margin:6px 0 15px}
.update-tabs .segments button{flex:1;min-height:43px}
.update-tabs .segments{border-radius:14px}
.github,.fire-settings{margin:0;border:0;padding:0}
.repo-line,.gh-end{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
.repo-line b{font-size:17px;overflow-wrap:anywhere}
.repo-line small{display:block;margin-top:6px;color:var(--skin-muted,#a5b3c8);font-size:13px}
.repo-line button,.gh-end button{font-weight:600;min-height:45px;font-size:15px;padding:10px 15px}
.github .gh-status{font-size:14px;background:var(--skin-panel,#141a24);color:var(--skin-blue,#bbd2ef);border-radius:11px;padding:10px 12px;margin:12px 0 8px}
.gh-options .option{padding:8px 0}
.gh-options .option:first-child{border:0}
.gh-options .option button{padding:8px 10px;font-size:14px}
.gh-options .segments[aria-label="Check every"]{display:grid;grid-template-columns:repeat(6,1fr);max-width:100%}
.gh-access{margin:12px 0 16px;border-top:1px solid var(--skin-line,#38414e);border-bottom:1px solid var(--skin-line,#38414e)}
.gh-access summary{font-size:15px;font-weight:600;cursor:pointer;padding:15px 0;color:var(--skin-blue,#afcff9)}
.github .gh-fields>div:last-child{grid-column:1/-1}
.gh-end .note{margin:0;flex:1}
.gh-end button:disabled{opacity:.55}
.ota-states{display:grid;gap:7px;margin:8px 0 14px;width:100%}
.ota-row{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;padding:10px 14px;background:var(--skin-panel,#131922);border-radius:10px;font-size:15px}
.ota-row span{color:var(--skin-danger,#edc98d);font-size:14px}
.ota-row span.filtered{color:var(--skin-good,#9edec1)}
.guard-tools{border:0;padding:0;margin:0 0 18px}
#updateResult:empty{display:none}
@media(max-width:980px){.gh-options .segments[aria-label="Check every"]{grid-template-columns:repeat(3,1fr)}.gh-options .segments button{min-width:60px}}
@media(max-width:620px){.update-tabs .segments button{padding:6px 4px}.gh-options .option button{font-size:13px;padding:7px 6px}.repo-line button{width:100%}}
.github .release-pair{margin:16px 0 8px;background:var(--skin-panel,#141a24);border:1px solid var(--skin-line,#303b4d);border-radius:16px;overflow:hidden}
.github .release-line{padding:13px 15px;display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
.github .release-line+.release-line{border-top:1px solid var(--skin-line,#303b4d)}
.github .release-line>div:first-child{flex:1;min-width:min(175px,100%)}
.github .release-line strong{font-weight:600;font-size:16px;letter-spacing:.1px;color:var(--skin-text,#e9eef8)}
.github .release-line .gh-status,.github .panel-status{font-size:14px;color:var(--skin-muted,#afc1dc);line-height:1.4;overflow-wrap:anywhere;padding:0;margin:4px 0 0}
.github .release-line button{font-size:14px;font-weight:600;min-height:43px;white-space:normal}
.panel-buttons{display:flex;gap:6px;flex-wrap:wrap}
.release-line button[hidden]{display:none!important}
/* Tap targets and grouped header controls */
.top-actions{flex-shrink:0}.bar-pair{display:flex;align-items:center;gap:7px}
.topbar #moon,.topbar #refreshBtn{display:flex;align-items:center;justify-content:center;gap:7px;min-width:45px;width:auto;height:45px;padding:0 13px;font-size:15px;font-weight:600;border-radius:12px;line-height:1}
.bar-pair svg{width:22px;height:22px;flex:none}.bar-pair .refresh-icon{display:flex;margin:0}
body.bar-icons #moon,body.bar-icons #refreshBtn{padding:0;width:45px}
.bar-icons .bar-pair .bar-word{position:absolute;overflow:hidden;clip:rect(0,0,0,0);height:1px;width:1px}
.header-left{min-width:0}.topbar .date{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
@media(max-width:920px){.topbar .date{display:none}.bar-pair{gap:5px}.topbar #moon,.topbar #refreshBtn{padding:0 8px;font-size:14px}}
@media(max-width:700px){.topbar .clock{font-size:24px}.bar-pair svg{width:19px;height:19px}.topbar .update-badge{font-size:12px;padding:6px}.topbar .header-left{gap:6px}}
@media(max-width:600px){.topbar .battery{display:none!important}.topbar #moon,.topbar #refreshBtn{font-size:13px;gap:4px;padding:0 6px}.topbar{padding:6px;flex-wrap:wrap}.topbar .bar-pair #refreshLabel{display:inline!important}}
@media(max-width:430px){.topbar .clock{font-size:20px}.topbar .bar-pair{gap:4px}.top-actions{margin-left:auto}}
button.tap-row{display:block;text-align:left;cursor:pointer;color:inherit;background:none;border:0;width:100%;font:inherit;line-height:1.22;border-bottom:1px solid var(--line);min-height:45px;touch-action:manipulation}
.home-schedule button.tap-row{display:flex;min-height:45px}.home-tasks button.tap-row{padding:7px 0}
.tap-row:active{background-color:var(--skin-blue2,#233149)}.tap-row[aria-pressed=true],.tap-row[aria-pressed=true] *,.is-finished,.is-finished *{color:var(--skin-muted,#929ba9)!important;text-decoration:line-through;text-decoration-thickness:1px}
.tap-row[aria-pressed=true] .schedule-name{border-color:var(--skin-outline,#59616c)!important}.is-finished .timed-block{background:var(--skin-panel2,#323841)!important;border-color:var(--skin-outline,#747983)!important}.task-row:before,.home-tasks .task-title:before{display:none!important}
.tap-row:focus-visible,.prayer-row:focus-visible,.faith-week button:focus-visible{outline:2px solid var(--skin-outline,#a6cbff);outline-offset:-2px}
.tap-row.saving{opacity:.7}.faith-options .segments,.faith-choice .segments{flex-wrap:wrap}
.faith-inputs{display:flex;flex-wrap:wrap;gap:12px;margin:16px 0}.faith-inputs label{color:var(--skin-muted,#ced9eb);flex:1;min-width:105px}
.faith-inputs input{width:100%;color-scheme:dark;padding:8px;margin-top:7px;background:var(--skin-panel,#111722);color:var(--skin-text,white);border-radius:10px;font:inherit;border:1px solid var(--skin-line,#364962);min-height:44px}
.faith-view{height:100%;display:grid;grid-template-rows:auto minmax(303px,1fr) auto auto;gap:clamp(8px,1.7vh,18px);font-variant-numeric:tabular-nums}
.faith-heading,.faith-now,.faith-list-head,.faith-foot{display:flex;justify-content:space-between;align-items:center;gap:8px}
.faith-heading{padding:1px 4px}.faith-heading h2{font-size:clamp(21px,3.9vh,32px);margin:0 0 3px;letter-spacing:-.3px}
.faith-muted,.faith-foot,.faith-event{color:var(--skin-muted,#b1bdcf);font-size:14px}.faith-right{text-align:right}.faith-right b{display:block;font-size:17px;margin-bottom:3px;color:var(--skin-text,#d4e7ff)}
.faith-board{display:grid;grid-template-columns:minmax(0,1.46fr) minmax(280px,1fr);gap:13px;min-height:0}
.faith-hero,.faith-list,.faith-week{border:1px solid var(--skin-line,#303b4b);border-radius:20px;overflow:hidden;min-width:0}
.faith-hero{background:var(--skin-blue2,#19283e);display:flex;flex-direction:column}
.faith-now{padding:clamp(13px,2.6vh,30px) 21px 0}.faith-now small{font-size:12px;letter-spacing:1.7px;font-weight:700;color:var(--skin-blue,#c0d5f2)}
.faith-now strong{display:block;font-size:clamp(25px,3.35vw,46px);line-height:1.14;letter-spacing:-.7px;margin-top:4px}
.faith-now .faith-right strong{color:var(--skin-warn,#ffe4b5)}.faith-sky,.faith-empty{min-height:95px;flex:1;position:relative}.faith-empty{display:flex;align-items:center;justify-content:center;text-align:center;padding:14px;color:var(--skin-muted,#ced9eb)}
.horizon{position:absolute;inset:0;width:100%;height:100%}
.faith-desc{background:var(--skin-panel,#151e2d);padding:13px 20px 17px;color:var(--skin-muted,#d9e4f5);line-height:1.45;overflow:auto;max-height:39%;font-size:16px}
.faith-desc>b{display:block;font-size:14px;color:var(--skin-danger,#f8d9aa);margin-bottom:4px}.faith-extra{display:grid;grid-template-columns:auto 1fr auto auto;align-items:center;gap:10px}
.faith-extra span{color:var(--skin-muted,#aec0da);font-size:14px}.faith-extra b{font-size:18px;color:var(--skin-text,white)}.faith-event{margin-top:6px}
.faith-list{display:flex;flex-direction:column;padding:clamp(13px,2.8vh,24px);gap:4px;background:var(--skin-panel,#171b23)}
.faith-list-head strong{font-size:clamp(17px,2vw,22px)}.faith-list-head b{color:var(--skin-good,#96e7c4);font-size:17px}
.faith-bar{background:var(--skin-line,#35404e);height:4px;border-radius:3px;margin:8px 0 6px;flex:none}
.faith-bar>div{height:100%;background:var(--skin-blue,#8adfbb);border-radius:3px}
.prayer-row{min-height:40px;cursor:pointer;display:flex;flex:1;min-width:0;align-items:center;gap:10px;padding:3px 11px;text-align:left;font:inherit;font-weight:600;font-size:clamp(16px,1.85vw,22px);background:transparent;color:var(--skin-text,#e4ecf9);border-radius:12px;border:1px solid transparent}
.prayer-row b{margin-left:auto;font-weight:600;white-space:nowrap}.prayer-row .prayer-icon{display:flex;color:var(--skin-blue,#96b9e8)}
.prayer-row.next{background:var(--skin-blue2,#263c59);border-color:var(--skin-outline,#43648e)}.prayer-row.next b{color:var(--skin-danger,#ffdfad)}.prayer-row.recorded{color:var(--skin-muted,#92b5a9);background:var(--skin-tile,#1c2b2d);border-color:var(--skin-line,#2b4845)}
.prayer-row.recorded .prayer-icon{color:var(--skin-blue,#86e2b7)}.prayer-row small{color:var(--skin-muted,#a7b8ce);font-size:12px;display:block;margin-top:3px;font-weight:400}
.faith-week{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));background:var(--skin-panel,#171b23);padding:6px;gap:4px;border-radius:16px}
.faith-week button{background:transparent;color:var(--skin-muted,#c4d1e4);border:1px solid transparent;font:inherit;font-weight:600;font-size:15px;min-width:0;padding:10px 0;cursor:pointer;border-radius:11px}
.faith-week button.selected{background:var(--skin-blue2,#253b56);color:var(--skin-text,#e8f3ff);border-color:var(--skin-outline,#46668e)}.faith-dots{display:flex;justify-content:center;gap:4px;margin-top:9px}
.faith-dots i{width:9px;height:5px;background:var(--skin-blue2,#445269);border-radius:3px}.faith-dots i.marked{background:var(--skin-blue,#85e2b6)}
.faith-foot{padding:0 5px;font-size:13px}
@media(max-height:560px),(max-width:850px){
.faith-view{grid-template-rows:auto minmax(258px,1fr) auto auto;gap:7px}.faith-heading h2{font-size:20px}.faith-muted,.faith-foot{font-size:12px}
.faith-list{gap:1px;padding:10px}.faith-board{gap:8px;grid-template-columns:minmax(0,1.4fr) minmax(235px,1fr)}
.faith-now{padding:10px 13px 0}.faith-now small{font-size:10px}.faith-now strong{font-size:23px}.faith-desc{font-size:14px;padding:7px 12px 10px}
.faith-extra{gap:6px}.faith-extra span{font-size:12px}.faith-extra b{font-size:15px}
.faith-week{padding:4px}.faith-week button{padding:6px 0;font-size:13px}.faith-dots{margin-top:5px;gap:3px}.faith-dots i{height:4px;width:7px}
.prayer-row{padding:3px 6px;gap:6px;font-size:16px}.faith-bar{margin:5px 0}.faith-right b{font-size:15px}
}
@media(max-width:680px),(orientation:portrait){
.faith-view{height:auto;min-height:100%;grid-template-rows:auto auto auto auto}.faith-board{display:flex;flex-direction:column}.faith-hero{min-height:273px}.faith-sky{min-height:140px}.faith-list{min-height:302px}.faith-foot{flex-wrap:wrap}.faith-week button{font-size:12px}.faith-dots i{width:5px}.faith-dots{gap:2px}.faith-now strong{font-size:23px}.faith-week{gap:1px}.faith-desc{max-height:170px}.faith-heading h2{font-size:18px}
}
.faith-view{grid-template-rows:auto minmax(274px,1fr) auto auto auto;gap:clamp(6px,1.35vh,14px)}
.faith-board{min-height:0}.faith-heading .faith-right{max-width:48%;overflow:hidden}
.faith-heading .faith-right b,.faith-heading .faith-right div{white-space:nowrap;text-overflow:ellipsis;overflow:hidden}
.faith-list{padding:clamp(9px,2vh,20px);gap:3px}
.faith-week{grid-template-columns:repeat(14,minmax(46px,1fr));overflow-x:auto;gap:3px;position:relative;padding:4px;scrollbar-width:none}
.faith-week::-webkit-scrollbar,.holy-bar::-webkit-scrollbar{display:none}
.faith-week button{position:relative;padding:5px 0;min-height:52px;font-size:12px}
.faith-week button b{display:block;font-size:17px;margin-top:2px}
.faith-week button.future:not(.selected){color:var(--skin-blue,#b4d2f6)}
.faith-week button.future .faith-dots{visibility:hidden}
.faith-dots{gap:3px;margin-top:4px}
.faith-dots i{width:6px;height:4px}
.faith-week .feast:after,.faith-week .minor-feast:after,.calendar-full .day.feast:after,.calendar-full .day.minor-feast:after{position:absolute;top:6px;left:4px;width:5px;height:5px;border-radius:50%;background:var(--skin-danger,#f0c988);content:""}
.faith-week .minor-feast:after,.calendar-full .day.minor-feast:after{background:var(--skin-blue,#818998)}
.holy-bar{display:flex;align-items:center;gap:10px;white-space:nowrap;overflow-x:auto;min-width:0;padding:0 4px;min-height:35px;font-size:14px;scrollbar-width:none}
.holy-bar strong{color:var(--skin-muted,#c6d1e2);font-size:13px}.holy-tag{font:inherit;display:block;padding:7px 12px;border:1px solid var(--skin-line,#5b503f);border-radius:11px;background:var(--skin-tile,#29261f);color:var(--skin-danger,#ffdeaa);font-weight:600}
button.holy-tag{cursor:pointer}.holy-tag.secondary{background:var(--skin-panel,#1a1d22);border-color:var(--skin-line,#353a43);color:var(--skin-muted,#a1a8b3)}
.agenda-event.other-rite *{color:var(--skin-muted,#949eac)!important}.agenda-event.main-rite *{color:var(--skin-danger,#f1d097)!important}.agenda-event.main-rite .agenda-time,.agenda-event.other-rite .agenda-time{font-size:12px;min-width:73px}
.prayer-row:disabled{opacity:1;cursor:default}
.faith-place{margin:8px 0 16px}.city-name{color:var(--skin-blue,#c2dcff);font-weight:600;overflow-wrap:anywhere;text-align:right}
.place-input,.feed-inputs{display:grid;gap:8px;align-items:center;grid-template-columns:minmax(80px,1fr) auto auto}
.feed-inputs{grid-template-columns:1fr 1.65fr}.feed-inputs>div{min-width:0}
.place-input input,.feed-inputs input,.task-connect input{background:var(--skin-panel,#10151e);color:var(--skin-text,#f0f4fc);border:1px solid var(--skin-line,#3b4657);border-radius:10px;padding:10px 12px;font:inherit;min-width:0;width:100%;height:44px}
.place-matches{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:6px}
.place-matches button{margin-top:5px;white-space:normal;text-align:left}.place-matches small{display:block;color:var(--skin-muted,#b0bed3);font-weight:400}
.task-connect{margin:14px 0;padding:13px;border-radius:13px;background:var(--skin-panel,#121822);border:1px solid var(--skin-line,#344055)}
.task-connect summary{cursor:pointer;font-weight:600;padding:5px}
.task-connect code{display:block;padding:8px 0;overflow-wrap:anywhere;user-select:text;-webkit-user-select:text}
.task-connect .btn{margin:8px 6px 0 0}.setting-pane .segments{flex-wrap:wrap}
@media(max-height:560px),(max-width:850px){
.faith-view{grid-template-rows:auto minmax(244px,1fr) auto auto auto;gap:5px}
.faith-heading h2{font-size:18px}.faith-heading .faith-right div{font-size:11px}
.faith-week{grid-template-columns:repeat(14,minmax(42px,1fr));gap:1px;padding:3px}
.faith-week button{min-height:44px;font-size:11px;padding:2px 0}.faith-week button b{font-size:15px}
.faith-list{padding:6px 9px;gap:1px}.prayer-row{min-height:39px}.faith-desc{padding:6px 10px}
.holy-bar{min-height:31px}.holy-tag{font-size:13px;padding:5px 9px}
.faith-week .feast:after,.faith-week .minor-feast:after{top:3px;left:2px;width:4px;height:4px}
.faith-now strong{font-size:21px}.faith-foot{font-size:11px}.faith-foot button{min-height:30px;padding:4px 9px}
}
@media(max-width:680px),(orientation:portrait){
.faith-view{grid-template-rows:auto auto auto auto auto;grid-template-columns:minmax(0,1fr)}
.feed-inputs{grid-template-columns:1fr}.place-input{grid-template-columns:1fr 1fr}.place-input input{grid-column:1/-1}
}
.faith-view{grid-template-columns:minmax(0,1fr)}.faith-now strong{overflow-wrap:normal}

.faith-week{grid-template-columns:repeat(7,minmax(0,1fr));gap:5px}
.faith-week button{display:flex;flex-direction:column;align-items:center;justify-content:center;min-width:0}
.faith-week button span:first-child{font-size:14px}.faith-week .faith-dots{gap:4px}.faith-week .faith-dots i{width:9px}
.faith-week button[data-offset="0"]:not(.selected){border-color:var(--skin-outline,#6186b3)}
.faith-week .feast:after,.faith-week .minor-feast:after{top:8px;left:9px}
.setting-menu .locked-pane i{margin-left:auto;display:flex;color:var(--skin-blue,#a6bdd5)}
.place-head,.notice-help{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
.quick-place{margin:14px 0 8px}.place-head{font-size:15px;margin:0 0 10px}.place-head span{color:var(--skin-blue,#b0c7e7);font-size:14px}
.city-picker{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:9px}
.city-picker select,.city-picker input{color-scheme:dark;background:var(--skin-panel,#111927);color:var(--skin-text,#eaf3ff);min-width:0;border:1px solid var(--skin-outline,#465c78);border-radius:11px;font:inherit;font-weight:600;font-size:17px;width:100%;padding:10px 12px;min-height:48px}
.city-picker button{min-height:48px}.city-picker select option{background:var(--skin-panel,#111927);color:var(--skin-text,#eff5ff)}
.world-search summary{font-size:14px;color:var(--skin-blue,#abcfff);padding:13px 0;cursor:pointer;font-weight:600}
.city-hint{color:var(--skin-good,#a5dfcc);font-size:13px;overflow-wrap:anywhere}.notice-help{margin:7px 0}.notice-help .note{flex:1;min-width:135px}
.prayer-notice{position:fixed;z-index:5000;display:flex;align-items:center;justify-content:center;color:var(--skin-text,white);background:var(--skin-blue2,#17489b);isolation:isolate;overflow:auto;font-variant-numeric:tabular-nums}
.notice-full{inset:0;top:0;left:0;right:0;bottom:0;background:radial-gradient(ellipse at 50% 102%,var(--skin-blue,#327ade) 0%,var(--skin-blue2,#205bbe) 39%,var(--skin-blue2,#123e91) 73%,var(--skin-blue2,#0e347a) 100%);text-align:center}
.notice-full:before,.notice-full:after{content:'';position:absolute;z-index:-1;left:50%;transform:translateX(-50%);width:141vw;height:73vh;top:78%;border:1px solid #a0c9ff42;border-radius:50%;pointer-events:none;background:#71b0ff0c}
.notice-full:after{width:132vw;top:83%;background:#83beff10}
.notice-inner{padding:26px 20px;display:flex;flex-direction:column;align-items:center;max-width:100%;max-height:100%;justify-content:center}
.notice-intro,.notice-times,.notice-actions{display:flex;align-items:center;justify-content:center;gap:12px}
.notice-intro{font-size:clamp(16px,2.2vw,26px);font-weight:600;color:var(--skin-text,#d9ebff);letter-spacing:.25px}
.notice-intro svg{width:1.5em;height:1.5em;display:block}
.notice-inner h2{font-size:clamp(44px,8.7vw,116px);line-height:1.05;letter-spacing:-.045em;margin:3vh 0 6vh;color:var(--skin-text,white);font-weight:700}
.notice-times{gap:clamp(16px,4vw,68px)}.notice-times small,.notice-times b{display:block}
.notice-times small{color:var(--skin-muted,#d4e6ff);font-weight:500;font-size:clamp(15px,1.85vw,24px);margin-bottom:6px}
.notice-times b{font-size:clamp(24px,4.2vw,61px);letter-spacing:-.035em;white-space:nowrap}
.notice-times>span{color:var(--skin-blue,#b4d4ff);font-size:clamp(24px,4vw,54px)}
.notice-actions{margin-top:8vh;gap:14px}
.notice-actions button{font:inherit;cursor:pointer;padding:13px 27px;font-size:clamp(16px,1.9vw,24px);font-weight:600;min-height:50px;border-radius:15px}
.notice-close{background:#123d8f75;border:1px solid #cde1ff73;color:var(--skin-text,#fff)}
.notice-done{background:var(--skin-muted,#f4f8ff);color:var(--skin-blue,#153f8b);border:1px solid var(--skin-outline,white)}
.notice-actions button:focus-visible{outline-offset:4px;outline:2px solid var(--skin-outline,#fff)}
.notice-popup{right:14px;top:72px;width:min(354px,calc(100vw - 28px));background:linear-gradient(140deg,var(--skin-blue2,#1a3459),var(--skin-blue2,#19273c) 80%);border:1px solid var(--skin-outline,#527caf);border-radius:20px;box-shadow:0 15px 40px #0007}
.notice-popup .notice-inner{width:100%;padding:17px 19px;text-align:left;align-items:stretch}
.notice-popup .notice-intro{justify-content:flex-start;font-size:14px;gap:8px;color:var(--skin-blue,#b2d4fa)}
.notice-popup h2{font-size:28px;margin:10px 0 15px;letter-spacing:-.03em}
.notice-popup .notice-times{gap:9px;justify-content:space-between}.notice-popup .notice-times div:last-child{text-align:right}
.notice-popup .notice-times small{font-size:13px;margin-bottom:4px}.notice-popup .notice-times b{font-size:20px}.notice-popup .notice-times span{font-size:21px}
.notice-popup .notice-actions{gap:9px;margin-top:18px}.notice-popup button{font-size:15px;padding:8px;flex:1;min-height:44px;border-radius:11px}
@media(max-width:850px){
 .faith-week button span:first-child{font-size:12px}.faith-week .faith-dots i{width:6px}.setting-menu .locked-pane i{margin-left:1px}
 .city-picker select,.city-picker input{font-size:16px}.city-picker button{font-size:14px;padding:6px 10px}
 .faith-week .feast:after,.faith-week .minor-feast:after{top:5px;left:5px}
}
@media(max-width:540px){
 .faith-week{gap:2px}.faith-week button span:first-child{font-size:11px}.faith-week .faith-dots{gap:2px}.faith-week .faith-dots i{width:4px}
 .notice-actions button{padding:10px 15px}.notice-full .notice-times{gap:10px}.notice-full .notice-times b{font-size:21px}
 .setting-menu .locked-pane i{display:none}
}
.setting-menu .locked-pane{gap:7px;padding-left:8px;padding-right:8px}
.setting-menu .locked-pane i{flex:none}
@media(max-width:1024px){.setting-menu .locked-pane{font-size:14px;gap:6px;padding-left:6px;padding-right:5px}}
@media(max-width:760px){.setting-menu .locked-pane{font-size:13px;gap:3px;padding:8px 3px}.setting-menu .locked-pane i{margin:0}}
@media(max-width:580px){.setting-menu .locked-pane i{display:none}}
.panel-controls{display:flex;flex-direction:column;gap:12px}
.panel-header,.panel-guide{display:flex;align-items:center;flex-wrap:wrap;gap:13px;padding:16px;background:var(--skin-blue2,#1c2a3e);border:1px solid var(--skin-line,#364d6a);border-radius:16px}
.panel-header>div:nth-child(2),.panel-guide>div{flex:1;min-width:160px}
.panel-header strong,.panel-header span{display:block}
.panel-header strong{font-size:21px;letter-spacing:-.5px}
.panel-header span{color:var(--skin-blue,#b8d2ef);font-size:14px;margin-top:5px}
.panel-mark{width:46px;height:46px;display:grid;place-items:center;border-radius:13px;background:var(--skin-blue2,#305682);color:var(--skin-text,#d4e9ff)}
.panel-mark svg{width:29px;height:29px}
.panel-controls .btn{min-height:45px;font-size:15px;font-weight:600}
.panel-rows .option{border:0;border-top:1px solid var(--skin-line,#303b4c)}
.panel-flag{color:var(--skin-blue,#9ee5cd);font-size:15px}
.panel-controls .note,.panel-controls .panel-hint{margin:0;font-size:14px;line-height:1.42}
.panel-guide{background:var(--skin-panel,#131c29);border-color:var(--skin-line,#303f55)}
.panel-guide strong{font-size:17px}.panel-guide .note{margin-top:3px}
.panel-hint{color:var(--skin-muted,#a5b6cc)}
.panel-inline summary{cursor:pointer;padding:10px 0;color:var(--skin-blue,#c9dfff)}
.panel-inline pre{white-space:pre-wrap;overflow-wrap:anywhere;user-select:text;-webkit-user-select:text;padding:10px;border-radius:10px;background:var(--skin-panel,#101720)}
@media(min-width:761px) and (max-height:640px){
 .setting-menu{gap:3px}.setting-menu button{min-height:44px;padding-top:9px;padding-bottom:9px}
 .panel-controls{gap:9px}.panel-header,.panel-guide{padding:13px}.panel-rows .option{padding:8px 0}
}
@media(max-width:760px),(max-height:500px){
 .panel-controls{gap:8px}.panel-controls .note,.panel-controls .panel-hint{font-size:13px}
 .panel-header,.panel-guide{padding:11px;gap:9px}.panel-header strong{font-size:18px}
 .panel-mark{width:38px;height:38px}.panel-controls .btn{font-size:14px;padding:8px 10px}
 .panel-rows .option{padding:7px 0}
}
@media(max-width:760px){.setting-menu{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:3px}.setting-menu button{font-size:13px;padding:9px 2px;min-height:42px}.setting-menu .locked-pane i{display:none}}
@media(max-width:510px){.setting-menu{grid-template-columns:repeat(2,minmax(0,1fr))}.panel-header .btn,.panel-guide .btn{width:100%}}
body.panel-integrated .nav-rail{padding-bottom:0}
body.panel-integrated .nav-rail:after{bottom:0;height:15px}
.panel-rows .option>div{flex:1;min-width:180px}
.panel-rows .option .note{margin:4px 0 0;color:var(--skin-muted,#a6b7c9)}
.panel-controls .panel-rows .option{padding:13px 0}
@media(max-height:500px){
 .panel-controls .panel-rows .option{padding:7px 0}
 .panel-controls .panel-header,.panel-controls .panel-guide{padding:8px 10px}
 .panel-controls .panel-rows .option .note{margin-top:2px}
 .panel-controls .panel-hint{font-size:12px}
}
.power-links{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
.power-link.btn{display:flex;align-items:center;text-align:left;gap:10px;padding:12px;background:var(--skin-blue2,#152337);border:1px solid var(--skin-line,#324968);color:var(--skin-text,#edf4ff)}
.power-link.btn:active{background:var(--skin-blue2,#28446a)}
.power-link b,.power-link small{display:block}.power-link small{font-weight:400;color:var(--skin-muted,#adbed5);font-size:13px;margin-top:4px}
.power-icon{color:var(--skin-blue,#91e0c1);display:flex}.power-link:last-child .power-icon{color:var(--skin-blue,#a9caff)}
.power-next{color:var(--skin-muted,#a6b7cc);margin-left:auto;font-size:22px}
.power-cover{position:fixed;inset:0;z-index:9100;background:rgba(3,8,15,.55);display:flex;align-items:flex-start;justify-content:flex-end;padding:14px}
.power-sheet{padding:21px;background:var(--skin-panel,#142033);border:1px solid var(--skin-line,#364c69);border-radius:20px;width:430px;max-width:100%;box-shadow:0 16px 45px #0006}
.power-top,.power-readout{display:flex;align-items:center;gap:19px;font-size:19px}.power-top{justify-content:space-between}
.power-readout{margin:18px 0}.power-sheet .note{font-size:14px;line-height:1.5;margin:5px 0 0;color:var(--skin-muted,#b6c8df)}
.power-circle,.power-circle strong{width:94px;height:94px;border-radius:50%;display:grid;place-items:center;flex-shrink:0}
.power-circle strong{width:80px;height:80px;background:var(--skin-panel,#142033);font-size:24px}
@media(max-height:520px){.power-link.btn{padding:9px}.power-link small{font-size:12px}}
@media(max-width:540px){.power-links{grid-template-columns:1fr}}

/* Shared surfaces use the active palette, including during PIN entry and alerts. */
body,.pin-screen,.notice-full{background:var(--bg);color:var(--text)}
.topbar{background:var(--header);border-color:var(--line)}
.nav-rail,.setting-menu{background:var(--rail);border-color:var(--line)}
.nav-rail:after{background:linear-gradient(transparent,var(--rail))}
.card,.setting-pane,.tabbtn,.setting-menu button,.btn,.option select{color:var(--text);border-color:var(--line)}
.card,.setting-pane,.subpane input,.segments{background:var(--panel)}
.tabbtn,.btn,.segments button,.panel-guide,.panel-header,.power-link.btn{background:var(--tile);border-color:var(--line)}
.setting-menu button.current,.tabbtn.active,.btn.primary,.control-room .option .segments .chosen,.pin-submit,.notice-actions .notice-done{color:var(--text);border:1px solid var(--outline);background:var(--blue2)}
.setting-menu button:not(.current),.control-room .note,.pin-screen .pin-clock,.pin-note,.notice-times small,.notice-intro,.power-link small{color:var(--muted)}
.pin-screen{padding:0 4vw 4vh}
.pin-top{border-bottom:1px solid var(--line);margin-bottom:3vh}
.pin-top .pin-back,.pin-key,.notice-close{background:var(--panel2);color:var(--text);border:1px solid var(--line)}
.pin-info{padding:0 2vw 0 0}
.pin-icon{color:var(--blue);background:var(--panel2);border:1px solid var(--line);box-shadow:none;border-radius:24%}
.pin-label,.notice-intro svg,.notice-times>span,.pin-arr{color:var(--blue)}
.pin-dots i{border:2px solid var(--muted);opacity:.55}
.pin-dots i.filled{background:var(--blue);border-color:var(--blue);opacity:1}
.pin-error{color:var(--danger)}
.pin-pad{padding:clamp(10px,2.6vh,20px);border:1px solid var(--line);border-radius:24px;background:var(--panel);gap:clamp(6px,1.5vh,12px)}
.pin-pad .pin-fn{color:var(--blue);background:var(--tile)}
.pin-submit:disabled{background:var(--tile);border:1px solid var(--line);color:var(--muted)}
.pin-screen button:active:not(:disabled),.notice-actions button:active{background:var(--accent)}
.pin-screen button:focus-visible,.notice-actions button:focus-visible{outline:2px solid var(--blue)}
.prayer-notice,.notice-inner h2{color:var(--text)}
.notice-full:before,.notice-full:after{display:none}
.notice-full .notice-inner{padding:clamp(18px,4.8vh,45px) 4vw;max-height:none;width:min(84vw,850px);border:1px solid var(--line);border-radius:26px;background:var(--panel);margin:auto}
.notice-full .notice-intro{font-size:clamp(16px,2.2vw,22px);font-weight:500}
.notice-full .notice-intro span:first-child{background:var(--panel2);padding:9px;border-radius:14px;color:var(--blue)}
.notice-full .notice-inner h2{font-size:clamp(35px,min(7.4vw,11vh),85px);margin:3.6vh 0 4.5vh;letter-spacing:-.04em;overflow-wrap:anywhere}
.notice-full .notice-times{width:100%;padding:3.3vh 0;border-top:1px solid var(--line);border-bottom:1px solid var(--line);gap:3vw}
.notice-full .notice-times div{flex:1 1 0;min-width:0}
.notice-full .notice-times small{font-size:clamp(14px,1.9vw,21px)}
.notice-full .notice-times b{font-size:clamp(22px,3.9vw,48px)}
.notice-full .notice-times span{font-weight:300;color:var(--blue);font-size:clamp(22px,3.5vw,42px)}
.notice-full .notice-actions{margin-top:4vh;width:100%;gap:12px}
.notice-full .notice-actions button{min-width:32%;font-size:clamp(16px,1.9vw,22px)}
.notice-popup{background:var(--panel);border-color:var(--line)}
.notice-popup .notice-intro,.notice-popup .notice-times small{color:var(--muted)}
.theme-select{background:var(--panel2);color:var(--text);border:1px solid var(--line);border-radius:12px;min-height:46px;min-width:164px;font:inherit;padding:8px 15px}
.theme-picker{display:flex;align-items:center;gap:10px}
.theme-preview{display:flex;gap:4px}.theme-preview i{width:16px;height:16px;border-radius:50%;border:1px solid var(--line)}
.panel-local{display:flex;gap:8px;flex-wrap:wrap}.panel-local button{flex:1}
@media(max-width:555px){.notice-full .notice-inner{width:94vw}.notice-full .notice-actions button{padding:10px;flex:1}.notice-full .notice-times b{font-size:clamp(18px,5vw,25px)}.pin-pad{max-height:475px}}
@media(max-height:440px){.pin-top{min-height:46px;margin-bottom:1.5vh}.pin-grid{padding-bottom:0}.pin-pad{padding:8px}.pin-key{font-size:24px}.pin-note{margin-top:2vh}.notice-full .notice-inner{padding:13px 3vw}}

.fp-row{display:flex;align-items:center;justify-content:space-between;gap:12px;border-bottom:1px solid var(--line);padding:9px 0;color:var(--text);min-height:55px;font-size:16px}
.fp-row select,.fp-row input{font:inherit;max-width:55%;min-height:40px;border:1px solid var(--line);background:var(--panel2);color:var(--text);border-radius:11px;padding:6px 10px;cursor:pointer}
.fp-row input[type=checkbox]{appearance:none;-webkit-appearance:none;box-sizing:border-box;min-width:50px;width:50px;min-height:29px;height:29px;max-height:29px;display:block;border-radius:22px;padding:3px;margin:6px 0;transition:.18s}
.fp-row input[type=checkbox]:before{content:'';display:block;width:21px;height:21px;border-radius:100%;background:var(--muted);transition:.18s}
.fp-row input[type=checkbox]:checked{background:var(--blue2);border-color:var(--outline)}
.fp-row input[type=checkbox]:checked:before{transform:translateX(21px);background:var(--text)}
.fp-stat{font-size:16px;font-weight:600;color:var(--blue);margin:12px 0 7px}
.fp-track{background:var(--panel2);height:6px;border-radius:10px;overflow:hidden;margin:10px 0}
.fp-track i{display:block;background:var(--blue);height:100%;border-radius:10px}
.fp-library{background:var(--panel);padding:0 0 12px;margin:8px 0 18px}
.fp-methods{display:grid;grid-template-columns:repeat(auto-fit,minmax(128px,1fr));gap:7px;margin:10px 0 14px}
.fp-methods .btn{font-size:15px;min-height:46px;white-space:normal;padding:8px}
.fp-desk{padding:18px;border-radius:18px;border:1px solid var(--line);background:var(--tile);margin-top:13px}
.fp-desk h3{font-size:21px;margin:0 0 10px}.fp-desk .pair-url{font-weight:650;font-size:clamp(18px,2.6vw,29px);color:var(--blue);overflow-wrap:anywhere;user-select:text}
.fp-desk .pair-code{font-size:31px;letter-spacing:4px;font-variant-numeric:tabular-nums;font-weight:bold;margin-bottom:14px}
.fp-desk details{font-size:15px;color:var(--muted);margin:14px 0;line-height:1.55;overflow-wrap:anywhere}
.fp-desk summary{cursor:pointer;color:var(--blue);padding:7px 0}
.fp-desk button{min-height:46px}.fp-desk .desk-stop{float:right;min-height:38px;color:var(--danger);margin:-4px 0 0 12px}.fp-desk .fp-count{padding-top:5px}.fp-desk h3+p{clear:both}.fp-desk .pair-code{margin-bottom:0}
.fp-desk .fp-count{float:right;color:var(--good);font-variant-numeric:tabular-nums}
.fp-live{color:var(--muted);font-size:15px;line-height:1.5;min-height:22px}
.fp-live.fail{color:var(--danger)}
.panel-controls .fp-library .note{line-height:1.5;margin:10px 0}
#folderButton{margin:6px}@media(max-width:760px){.setting-menu{grid-template-columns:repeat(3,minmax(0,1fr))}.fp-desk{padding:12px}}

h3.subhead.fp-heading{display:flex;align-items:center;gap:10px;margin:20px 0 5px;color:var(--text);font-size:17px;letter-spacing:0;text-transform:none}
.fp-heading i{display:grid;place-items:center;flex:none;background:var(--blue2);border-radius:11px;width:34px;height:34px;color:var(--blue)}
.fp-heading svg{width:20px;height:20px}
:root[data-theme]:not([data-theme="Graphite"]){
 --skin-bg:var(--bg);--skin-tile:var(--tile);--skin-line:var(--line);--skin-panel:var(--panel);--skin-panel2:var(--panel2);--skin-blue2:var(--blue2);--skin-blue:var(--blue);--skin-outline:var(--outline);--skin-good:var(--good);--skin-warn:var(--warn);--skin-text:var(--text);--skin-muted:var(--muted);--skin-danger:var(--danger);--skin-redwash:#40222d;
 --history-blue:#1c304a;--history-red:#372228;--history-ink:#a7caf5;--history-rose:#f4abb4;--track-blue:#8ab9f5;--track-red:#ec979f
}
:root[data-theme][data-tone="light"]{--skin-redwash:#ffe2df;--history-blue:#e1eaf7;--history-red:#fae5e6;--history-ink:#345a89;--history-rose:#8e3543;--track-blue:#3069ab;--track-red:#b64055}
[data-theme="Pure Black"] .home-grid>.card,[data-theme="Pure Black"] .setting-pane,[data-theme="Pure Black"] .notice-full .notice-inner{background:#000;box-shadow:none}
[data-tone] input,[data-tone] select{color-scheme:inherit}
[data-tone] .progress-svg circle:first-child{stroke:var(--line)}
[data-tone] #dayArc{stroke:var(--blue)}
[data-tone] #monthArc{stroke:var(--good)}
[data-tone] .progress-svg text{fill:var(--muted)}
[data-tone] .progress-svg text[id]{fill:var(--text)}
[data-tone] .year-track{background:var(--line)}
[data-tone] .year-fill,[data-tone] .year-check{background:var(--outline)}
[data-tone] .mini-day.current span,[data-tone] .faith-week button.selected{background:var(--blue2);color:var(--text);outline-color:var(--outline)}
[data-tone] .mini-day.elapsed:not(.current){color:var(--muted);opacity:.83}
[data-tone] .calendar-full .day.habit-blue,[data-tone] .journal .log-day.blue{background:var(--history-blue);color:var(--history-ink);border-color:var(--history-ink)}
[data-tone] .calendar-full .day.habit-red,[data-tone] .journal .log-day.red{background:var(--history-red);color:var(--history-rose);border-color:var(--history-rose)}
[data-tone] .day-dash.blue,[data-tone] .journal .blue:not(.log-day){background:var(--track-blue)}
[data-tone] .day-dash.red,[data-tone] .journal .red:not(.log-day){background:var(--track-red)}
[data-tone] .calendar-full .day.today,[data-tone] .calendar-full .day.selected{outline-color:var(--blue)}
[data-tone] .segments button{color:var(--muted)}
[data-tone] .segments button.chosen,[data-tone] .btn.primary{background:var(--blue2);color:var(--text)}
[data-tone] .pin-screen .pin-message,[data-tone] .notice-inner h2{color:var(--text)}
[data-tone] button:focus-visible{outline:2px solid var(--blue)}
[data-tone] .fp-desk .pair-url{color:var(--blue)}
[data-tone] .card,.notice-full .notice-inner,.theme-select{transition:background-color .15s,border-color .15s}
.notice-full.tap-close{cursor:pointer;touch-action:manipulation}
.notice-full .notice-how{margin:1.5vh 0 0;font-size:clamp(14px,1.8vw,19px);color:var(--muted);font-weight:500}
.notice-full .notice-inner{overflow-y:auto;max-height:96vh;justify-content:flex-start}
.notice-full .notice-inner>*{flex-shrink:0}
.notice-full.auto-close .notice-inner{position:relative}
.notice-full.auto-close .notice-how{display:flex;align-items:center;justify-content:center;gap:7px}
.notice-how svg{width:17px;height:17px}
@media(max-height:480px){.notice-full .notice-inner h2{margin:2vh 0 3vh}.notice-full .notice-actions{margin-top:2.5vh}.notice-full .notice-times{padding:2vh 0}}
@media(max-width:620px){.theme-preview{display:none}.theme-select{min-width:0;max-width:100%}.theme-picker{min-width:0}}
/* The map keeps the dark base underneath its colored meteorological layers. */
[data-tone] .atlas{background:radial-gradient(ellipse at 48% 50%,#123750,#0b2034 74%)}
[data-tone] .atlas .map-label{background:#122337;color:#fff;border-color:#65829b}
[data-tone] .atlas .picked .map-label{background:#22486c;border-color:#98cafa}
[data-tone] .atlas .map-name,[data-tone] .atlas .compass,[data-tone] .atlas .map-scale{color:#e3f3ff}
[data-tone] .map-blank{color:var(--text);background:var(--panel);border-color:var(--line)}
[data-tone="light"] .place [style*="color"]{color:var(--blue)!important}
[data-tone="light"] .home-weather .sky{filter:drop-shadow(0 2px 3px rgba(24,60,100,.22))}
[data-tone="light"] .calendar-full .day .hijri-day{color:var(--muted)}
[data-tone="light"] .calendar-full .month-card .month-grid .day.with-hijri .hijri-day{color:var(--warn)}
[data-tone="light"] .calendar-full .month-card .month-grid .day.with-hijri .month-start{background:var(--panel2);color:var(--warn)}
[data-tone] .theme-select{color:var(--text);background:var(--panel2)}
.fp-desk .fp-stage{font-size:15px;color:var(--good);font-weight:600;margin:9px 0}.fp-desk .pair-url{font-size:clamp(19px,2.8vw,30px)}.fp-desk .option{flex-wrap:wrap}.fp-desk .fp-live{min-height:0}.fp-desk .btn{min-height:45px}
</style></head><body><div class="topbar"><div class="header-left"><button class="btn settings-shortcut" id="settingsBtn" aria-label="Settings" title="Settings">⚙</button><div class="timebox"><div class="clock" id="clock">--:--</div><div class="date" id="date"></div></div></div><div class="top-actions"><button class="btn small update-badge" id="updateBadge" hidden aria-label="Dashboard update available"></button><div class="battery" id="battery" aria-label="Battery"><span class="battery-shell"><span class="battery-fill" id="batteryFill"></span></span><span id="batteryText">—%</span></div><div class="sync-note" id="syncNote">Syncing…</div><div class="bar-pair"><button class="btn small" id="refreshBtn" aria-label="Refresh" title="Refresh"><span class="refresh-icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 10a8 8 0 1 0-1 6M20 4v6h-6"/></svg></span><span id="refreshLabel" class="bar-word" aria-live="polite">Refresh</span></button><button class="btn" id="moon" title="Bedtime" aria-label="Bedtime"><svg width="23" height="23" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><path d="M20.6 14.3A9 9 0 0 1 9.7 3.4a9 9 0 1 0 10.9 10.9Z"/></svg><span class="bar-word">Sleep</span></button></div></div></div><div class="workspace"><div class="nav-rail"><aside class="sidebar" id="tabs"></aside></div><main class="content" id="content"></main></div><div id="bed" hidden><section role="dialog" aria-modal="true" aria-labelledby="bedTitle">
<h2 id="bedTitle">Ready for sleep?</h2>
<p>Double tap the black screen to wake. When charging resumes, a dim wake button can appear for 45 seconds.</p>
<p>If the display is off, use the power button first. Fire Panel pauses camera and motion detection during Bedtime.</p>
<div id="bedMessage" role="status"></div><div class="bedActions"><button class="btn" id="bedCancel">Cancel</button><button class="btn primary" id="bedStart">Sleep now</button></div>
</section></div><script>
(function(){
var tabs=['Home','Calendar','Timeline','Weather','Trello','Tracker','AI'];
var viewMemory=/*PROFILE_DATA*/{},viewNonce=/*PROFILE_TOKEN*/'';
var profileStore=(function(){
 var allowed=['fire_theme','fire_display_v7','fire_cities_v1','fire_prayers_v1','fire_done_v1','fire_notice_v1'];
 var queue=[],sending=false;
 function persist(values,migration){
  queue.push({nonce:viewNonce,values:values,migration:migration});pump()
 }
 function pump(){
  if(sending||!queue.length)return;
  sending=true;
  var item=queue[0];
  saveJson('/api/profile',item,function(r){
   sending=false;
   if(!r.ok){
    var note=document.getElementById('prefNote');
    if(note){note.textContent='Waiting to save encrypted preferences.';note.className='error'}
    setTimeout(pump,4000);return
   }
   if(item.migration){
    allowed.forEach(function(k){try{window.localStorage.removeItem(k)}catch(e){}});
    if(window.FirePanel&&window.FirePanel.displaySaved)window.FirePanel.displaySaved()
   }
   queue.shift();pump()
  })
 }
 var legacy={},copied={},needed=false;
 try{if(location.port==='8787'&&window.FirePanel&&window.FirePanel.takeDisplay)copied=JSON.parse(window.FirePanel.takeDisplay()||'{}')}catch(e){}
 allowed.forEach(function(k){
  var v=null;try{v=window.localStorage.getItem(k)}catch(e){}
  if(copied[k])v=copied[k];
  if(typeof v!=='string')return;
  needed=true;
  if(viewMemory[k]!==undefined)return;
  try{if(k!=='fire_theme')JSON.parse(v);legacy[k]=v;viewMemory[k]=v}catch(e){}
 });
 if(needed)persist(legacy,true);
 return {getItem:function(k){return viewMemory[k]||null},setItem:function(k,v){
   if(allowed.indexOf(k)<0)return;
   viewMemory[k]=String(v);var update={};update[k]=String(v);persist(update,false)
 }}
})();

var dashboardThemes=/*THEME_OPTIONS*/{};
function applyTheme(name){
 if(!Object.prototype.hasOwnProperty.call(dashboardThemes,name))name='Graphite';
 var colors=dashboardThemes[name]||{};
 Object.keys(colors).forEach(function(k){document.documentElement.style.setProperty('--'+k,colors[k])});
 var root=document.documentElement;
 root.setAttribute('data-theme',name);
 var light=parseInt(colors.bg.slice(1,3),16)*.2126+parseInt(colors.bg.slice(3,5),16)*.7152+parseInt(colors.bg.slice(5),16)*.0722>140;
 if(name==='Graphite')root.removeAttribute('data-tone');else root.setAttribute('data-tone',light?'light':'dark');
 root.style.colorScheme=light?'light':'dark';
}
function themePicker(box){
 var row=add(box,'div',undefined,'option');
 var label=add(row,'strong','Theme');
 var wrap=add(row,'div',undefined,'theme-picker');
 var icons=add(wrap,'div',undefined,'theme-preview');
 ['panel2','blue','good'].forEach(function(k){add(icons,'i').style.background='var(--'+k+')'});
 var menu=add(wrap,'select',undefined,'theme-select');
 menu.setAttribute('aria-label','Theme');
 Object.keys(dashboardThemes).forEach(function(name){var o=add(menu,'option',name);o.value=name});
 menu.value=document.documentElement.getAttribute('data-theme')||'Graphite';
 menu.onchange=function(){
   applyTheme(this.value);
   try{profileStore.setItem('fire_theme',this.value)}catch(e){}
 };
}
try{applyTheme(profileStore.getItem('fire_theme'))}catch(e){applyTheme('Graphite')}

var tab='Home';
var data={};
var bed=document.getElementById('bed'), moon=document.getElementById('moon'),startSleep=document.getElementById('bedStart');
moon.onclick=function(){
 hideReminder(false);
 document.getElementById('bedMessage').textContent='';
 bed.hidden=false;document.getElementById('bedCancel').focus()
};
document.getElementById('bedCancel').onclick=function(){bed.hidden=true;moon.focus()};
startSleep.onclick=function(){
 var msg=document.getElementById('bedMessage');
 if(updateBusy||habitBusy){msg.textContent='Wait for the current save or update to finish.';return}
 startSleep.disabled=true;document.getElementById('bedCancel').disabled=true;
 var x=new XMLHttpRequest();x.open('POST','/api/bedtime');x.timeout=6000;
 x.setRequestHeader('Content-Type','application/json');
 function fail(){startSleep.disabled=false;document.getElementById('bedCancel').disabled=false;msg.textContent='Unable to pause. Try again.'}
 x.onload=function(){if(x.status===200)location.replace('/');else fail()};
 x.onerror=x.ontimeout=fail;x.send('{"sleep":true}')
};
if(window.FirePanel){
 window.FirePanel.bedtime(false);
 document.querySelectorAll('#bed p')[1].textContent='Fire Panel will release the camera and let the display turn off. Use the power button if the screen stays off.';
}
var settingsUnlocked=false,lockScope='all',lastPublic='Display';
function advanced(t){return ['App','Advanced','Connections','PIN','Updates','Tracker'].indexOf(t)>=0}
function needPin(){return !settingsUnlocked&&(!pinSet||lockScope!=='advanced'||advanced(section))}
function scopePicker(pane){
 var box=add(pane,'div',undefined,'option'),note=add(pane,'p','','note');
 function draw(){
   clear(box);add(box,'strong','Require PIN for');
   var picker=segments(box,[['all','All settings'],['advanced','Advanced only']],lockScope,function(v){
     if(v===lockScope)return;
     Array.prototype.forEach.call(picker.children,function(b){b.disabled=true});
     saveJson('/api/settings/access',{token:settingsToken,scope:v},function(r){
       if(r.ok)lockScope=r.scope;
       draw();if(!r.ok)note.textContent=r.error||'Unlock settings and try again.'
     })
   },'Require PIN for');
   note.textContent='Advanced only keeps App, computer access, Connections, PIN, Updates and Tracker settings locked. Anyone can change Display, Weather and Faith, including prayer reminders.'
 }
 draw()
}
var settingsToken='';
var unlockTimer,lockDeadline=0;
function lockSettings(redraw){if(closeComputer)closeComputer();updateConfirm='';if(settingsToken)saveJson('/api/settings/lock',{token:settingsToken},function(){});settingsUnlocked=false;settingsToken='';clearTimeout(unlockTimer);if(lockScope==='advanced')section=lastPublic;if(redraw)render()}
function opened(r){if(tab!=='Settings'){saveJson('/api/settings/lock',{token:r.token},function(){});return}settingsUnlocked=true;settingsToken=r.token||'';lockDeadline=Date.now()+1000*Math.min(300,Number(pref.lockAfter)||300);clearTimeout(unlockTimer);unlockTimer=setTimeout(function(){lockSettings(tab==='Settings')},Math.min(300,Number(pref.lockAfter)||300)*1000);render()}
var pinSet=false,pinLength=0;
var content=document.getElementById('content');
var nav=document.getElementById('tabs');
function el(tag,text,cls){var x=document.createElement(tag);if(text!==undefined)x.textContent=text;if(cls)x.className=cls;return x}
function add(parent,tag,text,cls){
 var x=el(tag,text,cls);
 if(cls==='subhead'&&tag==='h3'){
   x.className+=' fp-heading';x.textContent='';
   var mark=el('i');mark.innerHTML=symbol(text==='Today’s tasks'?'Tracker':text==='Google Calendars'?'Calendar':text==='Add photos'?'Photos':'Settings');
   x.appendChild(mark);x.appendChild(el('span',text))
 }
 parent.appendChild(x);return x
}
function clear(node){while(node.firstChild)node.removeChild(node.firstChild)}
function card(parent,title,cls){var c=add(parent,'section',undefined,'card '+(cls||'')); if(title)add(c,'h2',title); return c}
function syncText(){var note=document.getElementById('syncNote');var c=data.calendar||{};var t=data.trello||{};var stamp=t.updated||c.updated||'';note.textContent=stamp?('Updated '+stamp):'';}
function statusMessage(container,d,type){var s=(d||{}).state;var map={unconfigured:'Not connected yet.',loading:'Checking…',dependency:'Calendar packages are missing.',error:'Could not refresh right now.',stale:'Showing cached information.'};if(map[s])add(container,'p',map[s],'empty');return s==='ok'||s==='stale'}
function symbol(name){
 var shapes={
 Photos:'<rect x="3" y="4" width="18" height="16" rx="3"/><circle cx="8" cy="9" r="1.5"/><path d="m4 17 4-4 3 3 4-5 6 6"/>',
 Thermometer:'<path d="M9 14V5a3 3 0 0 1 6 0v9a5 5 0 1 1-6 0M12 9v9M18 5h3m-3 4h2"/><circle cx="12" cy="18" r="1"/>',
 Advanced:'<rect x="2" y="3" width="20" height="14" rx="3"/><path d="M8 21h8m-4-4v4M7 10h10m-3-3 3 3-3 3"/>',
 App:'<rect x="2" y="4" width="20" height="16" rx="3"/><path d="M6 8h7v5H6zM16 8h2m-2 4h2M6 16h12"/>',
 Home:'<path d="M3 10 12 3l9 7v11h-6v-7H9v7H3Z"/>',
 Calendar:'<rect x="3" y="5" width="18" height="16" rx="3"/><path d="M7 3v4m10-4v4M3 10h18M7 14h2m3 0h2m3 0h1M7 17h2m3 0h2"/>',
 Weather:'<path d="M6 20a4 4 0 1 1 1-8 6 6 0 0 1 11-1 4.5 4.5 0 0 1 0 9ZM4 9a4 4 0 0 1 7-3M7 2v1M2 4l1 1m-2 4h1m11-5-1 1"/>',
 Faith:'<path d="M2 17h20M5 21h14M6 17a6 6 0 0 1 12 0M12 3v4m-8 1 2 2m14-2-2 2"/>',
 Rise:'<path d="M2 17h20M4 21h16M6 17a6 6 0 0 1 12 0M12 3v4m-8 1 2 2m14-2-2 2"/>',
 Sun:'<circle cx="12" cy="12" r="4.5"/><path d="M12 1v3M12 20v3M1 12h3M20 12h3M4 4l2 2m12 12 2 2M4 20l2-2M18 6l2-2"/>',
 Night:'<path d="M21 14a9 9 0 1 1-11-11 9 9 0 0 0 11 11Z"/>',
 Timeline:'<circle cx="12" cy="12" r="9"/><path d="M12 6v6l4 2"/>',
 Tracker:'<path d="m5 12 5 5 9-11"/><circle cx="12" cy="12" r="10"/>',
 Trello:'<rect x="3" y="3" width="18" height="18" rx="3"/><path d="M8 8v8m4-8v4m4-4v6"/>',
 AI:'<path d="M11 2Q10 11 2 12q8 1 9 10 1-9 9-10-8-1-9-10ZM19 2v5m-2.5-2.5h5"/>',
 Connections:'<path d="M4 8h16l-5-5m5 13H4l5 5"/>',
 Display:'<rect x="2" y="4" width="20" height="14" rx="3"/><path d="M12 18v3m-4 0h8"/>',
 Updates:'<path d="M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4"/>',
 PIN:'<rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3m-4 5v2"/>',
 Settings:'<path d="m10 2-1 3-2 1-3-.5-2 3.4 2.2 2V13L2 15l2 3.5 3-.5 2 1 1 3h4l1-3 2-1 3 .5 2-3.5-2.2-2v-2L22 9l-2-3.5-3 .5-2-1-1-3Z"/><circle cx="12" cy="12" r="3.5"/>'
 };
 return '<svg width="22" height="22" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'+shapes[name]+'</svg>'
}

document.getElementById('settingsBtn').innerHTML=symbol('Settings');
function renderTabs(){var sb=document.getElementById('settingsBtn');sb.className='btn settings-shortcut'+(tab==='Settings'?' active':'');sb.setAttribute('aria-pressed',tab==='Settings'?'true':'false');var oldY=nav.scrollTop;clear(nav);tabs.forEach(function(t){var b=add(nav,'button',undefined,'tabbtn'+(t===tab?' active':''));add(b,'span',undefined,'tabicon').innerHTML=symbol(t);add(b,'span',t);b.title=t;b.setAttribute('aria-label',t);b.onclick=function(){if(tab==='Settings'&&t!=='Settings'){lockSettings(false)}tab=t;if(t==='Faith')faithOffset=0;if(t==='Weather')enterWeather();content.scrollTop=0;render()}});
 nav.scrollTop=oldY;
 if(nav.dataset.active!==tab){
   nav.dataset.active=tab;var active=nav.querySelector('.active');
   if(active&&active.offsetTop+active.offsetHeight>nav.scrollTop+nav.clientHeight-16)nav.scrollTop=active.offsetTop+active.offsetHeight-nav.clientHeight+20;
   if(active&&active.offsetTop<nav.scrollTop)nav.scrollTop=active.offsetTop
 }
}
var miniMonth=new Date();miniMonth=new Date(miniMonth.getFullYear(),miniMonth.getMonth(),1);
function todayEntries(d){var now=new Date(),ds=new Date(now.getFullYear(),now.getMonth(),now.getDate()),de=new Date(now.getFullYear(),now.getMonth(),now.getDate()+1),today=dateKey(now);return (d.agenda||[]).filter(function(e){if(e.all_day)return e.day===today||(e.start<=today&&e.end&&e.end>today);if(!e.start)return false;var a=new Date(e.start),b=new Date(e.end||e.start);return a<de&&(b>ds||a>=ds)});}
function eventColor(e,i){var colors=[['#9bc3ff','#294a72'],['#82e4b3','#28513f'],['#ffbc79','#69462b'],['#c7a5ff','#4e3869'],['#ff9299','#67333e'],['#7bd8df','#254f57']];if(e.color&&/^#[0-9a-f]{6}$/i.test(e.color))return [e.color,'#252a34'];return colors[i%colors.length];}
// Preferences stay in this browser. The PIN and all connections stay on the server.
var defaults={reminder:'off',noticeClose:'auto',noticeSeconds:'45',reminderMinutes:'30',ishaEnd:'middle',autoPIN:'on',taskSource:'both',trelloToday:'show',church:'catholic',orthoDate:'modern',jewish:'orthodox',region:'diaspora',otherFaith:'hide',barStyle:'both',faith:'off',faithCity:'Muscat',asr:'standard',method:'3',shema:'',nightfall:'tzeit85deg',testament:'both',bible:'web',prayer0:'07:00',prayer1:'12:00',prayer2:'19:00',clock:'auto',layout:'wide',motion:'on',temp:'C',wind:'km/h',radius:'500',layer:'rain',hours:'show',battery:'show',startup:'Home',dateStyle:'long',navStyle:'full',marks:'show',agenda:'relaxed',forecast:'0',values:'hide',intensity:'normal',lockAfter:'300'};
var pref={}, section='Display';
try{pref=JSON.parse(profileStore.getItem('fire_display_v7')||'{}')||{}}catch(e){}
Object.keys(defaults).forEach(function(k){if(typeof pref[k]!=='string')pref[k]=defaults[k]});
var faithLabels={islam:'Islam',christianity:'Christianity',judaism:'Judaism'};
var faithRows={islam:['Fajr','Dhuhr','Asr','Maghrib','Isha'],christianity:['Morning prayer','Midday prayer','Evening prayer'],judaism:['Shacharit','Mincha','Maariv']};
var faithOffset=0,faithStore={},faithPending={},prayerLog={},doneLog={},taskPending={};
try{prayerLog=JSON.parse(profileStore.getItem('fire_prayers_v1')||'{}')||{};doneLog=JSON.parse(profileStore.getItem('fire_done_v1')||'{}')||{}}catch(e){}
var schools={standard:'Standard',hanafi:'Hanafi',shafii:'Shafi‘i',maliki:'Maliki',hanbali:'Hanbali'};
var churches={catholic:'Catholic',protestant:'Protestant',anglican:'Anglican',orthodox:'Eastern Orthodox'};
var movements={orthodox:'Orthodox',conservative:'Conservative',reform:'Reform',reconstructionist:'Reconstructionist'};
var hebYears={},holyPending={},holyRetry={},zoneClocks={};
function pairs(obj){return Object.keys(obj).map(function(k){return [k,obj[k]]})}
function locationZone(){return pref.place?pref.place.zone:'Asia/Muscat'}
function partsAt(d,zone){
 if(!zoneClocks[zone])zoneClocks[zone]=new Intl.DateTimeFormat('en-GB',{timeZone:zone,year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false});
 var a={};zoneClocks[zone].formatToParts(d).forEach(function(p){a[p.type]=Number(p.value)});
 return Date.UTC(a.year,a.month-1,a.day,a.hour%24,a.minute)
}
function faithNow(){
 try{return new Date(partsAt(new Date(),locationZone()))}
 catch(e){return new Date(Date.now()+240*60000)}
}
function minutesUntil(day,minutes){
 var start=new Date(),zone=locationZone(),target=Date.parse(day+'T00:00:00Z')+minutes*60000;
 var now=Math.floor(start.getTime()/60000)*60000,instant=target+now-partsAt(start,zone);
 for(var i=0;i<2;i++)instant+=target-partsAt(new Date(instant),zone);
 return Math.round((instant-now)/60000)
}
function locationPicker(box){
 var area=add(box,'section',undefined,'quick-place'),title=add(area,'div',undefined,'place-head');
 add(title,'strong','Prayer location');
 var zoneText=add(title,'span');
 var row=add(area,'div',undefined,'city-picker'),select=add(row,'select');
 select.setAttribute('aria-label','Prayer location');
 var places=[],recent=[];
 try{recent=JSON.parse(profileStore.getItem('fire_cities_v1')||'[]')}catch(e){}
 var gps=button(row,'Use device','btn',function(){
   if(!navigator.geolocation){fallback();return}
   gps.disabled=true;hint.textContent='Waiting for location permission…';
   var timer=setTimeout(fallback,10000);
   navigator.geolocation.getCurrentPosition(function(r){
     clearTimeout(timer);if(!gps.disabled)return;
     gps.disabled=false;
     choose({name:'My location',lat:+r.coords.latitude.toFixed(2),lon:+r.coords.longitude.toFixed(2),zone:Intl.DateTimeFormat().resolvedOptions().timeZone})
   },function(){clearTimeout(timer);fallback()},{enableHighAccuracy:false,timeout:8500,maximumAge:180000})
 });
 function fallback(){gps.disabled=false;hint.textContent='Choose a city from the list or search below.'}
 var other=add(area,'details',undefined,'world-search');add(other,'summary','Find another city');
 var line=add(other,'div',undefined,'city-picker');
 var q=add(line,'input');q.type='search';q.placeholder='City or town';q.setAttribute('aria-label','Find a city');
 var find=button(line,'Search','btn primary',search);
 var matches=add(other,'div',undefined,'place-matches');
 add(other,'p','City search by Open-Meteo and GeoNames. Device location uses the tablet’s time zone.','note');
 var hint=add(area,'div','','city-hint');hint.setAttribute('role','status');
 function draw(){
    clear(select);places=[];
    function group(name,rows){
      if(!rows.length)return;
      var g=add(select,'optgroup');g.label=name;
      rows.forEach(function(v){
        var val=typeof v.name==='string'?v:{name:v[0],lat:v[1],lon:v[2],zone:v[3]||'Asia/Muscat'};
        var o=add(g,'option',val.name+(val.area?' · '+val.area:''));o.value=String(places.length);
        if(val.name===pref.faithCity&&(!pref.place||val.zone===pref.place.zone&&Math.abs(val.lat-pref.place.lat)<0.001))o.selected=true;
        places.push(val)
      })
    }
    var om=[['Muscat',23.59,58.41],['Duqm',19.67,57.70],['Fahud',22.35,56.48],['Haima',19.96,56.28],['Ibri',23.23,56.52],['Khasab',26.18,56.25],['Masirah',20.66,58.89],['Nizwa',22.93,57.53],['Salalah',17.02,54.09],['Sohar',24.35,56.73],['Sur',22.57,59.53]];
    var near=[['Abu Dhabi',24.45,54.38,'Asia/Dubai'],['Dubai',25.2,55.27,'Asia/Dubai'],['Karachi',24.86,67.01,'Asia/Karachi'],['Mumbai',19.08,72.88,'Asia/Kolkata'],['Riyadh',24.71,46.68,'Asia/Riyadh']];
    function preset(p){return om.concat(near).some(function(v){return v[0]===p.name&&v[1]===p.lat&&v[2]===p.lon})}
    var history=(pref.place&&!preset(pref.place)?[pref.place]:[]).concat(recent.filter(function(v){return v.name!==pref.faithCity&&!preset(v)}));
    group('Recent',history);group('Oman',om);group('Nearby',near);
    zoneText.textContent=locationZone().replace(/_/g,' ')
 }
 function choose(v){
   if(!document.body.contains(area))return;
   try{partsAt(new Date(),v.zone)}catch(e){hint.textContent='Time zone unavailable. Choose a nearby city.';draw();return}
   pref.place=v;pref.faithCity=v.name;faithOffset=0;saveView();clear(matches);q.value='';other.open=false;
   if(v.area){
     recent=[v].concat(recent.filter(function(p){return p.name!==v.name||p.zone!==v.zone})).slice(0,5);
     try{profileStore.setItem('fire_cities_v1',JSON.stringify(recent))}catch(e){}
   }
   draw();hint.textContent='Saved · '+v.name
 }
 select.onchange=function(){choose(places[Number(select.value)])};
 function search(){
   if(q.value.trim().length<2){hint.textContent='Enter at least two letters.';return}
   find.disabled=true;clear(matches);hint.textContent='Searching…';
   saveJson('/api/search-place',{token:settingsToken,query:q.value.trim()},function(r){
     find.disabled=false;
     if(!r.ok){hint.textContent=r.error||'Check your connection.';return}
     hint.textContent=r.places.length?'':'No matches. Try a nearby town.';
     r.places.forEach(function(v){
       var b=button(matches,undefined,'btn',function(){choose(v)});
       add(b,'b',v.name);add(b,'small',v.area||v.zone)
     })
   })
 }
 q.onkeydown=function(e){if(e.key==='Enter'){e.preventDefault();search()}};
 draw()
}

function holyYear(y){
 var key=y+pref.region;
 if(!hebYears[key]&&!holyPending[key]&&!(holyRetry[key]>Date.now())){
   holyPending[key]=true;
   saveJson('/api/jewish-year',{year:y,israel:pref.region==='israel'},function(r){
     delete holyPending[key];if(r.ok)hebYears[key]=r.events;else holyRetry[key]=Date.now()+180000;
     if(tab==='Calendar'||tab==='Faith')renderQuiet()
   })
 }
 return hebYears[key]||{}
}
function easterDay(y,east){
 var f=Math.floor,a=y%19;
 if(east){
   var d=(19*a+15)%30,e=(2*(y%4)+4*(y%7)-d+34)%7;
   return new Date(y,2,22+d+e+f(y/100)-f(y/400)-2)
 }
 var b=f(y/100),c=y%100,h=(19*a+b-f(b/4)-f((b-f((b+8)/25)+1)/3)+15)%30;
 var l=(32+2*(b%4)+2*f(c/4)-h-c%4)%7;
 return new Date(y,2,22+h+l-7*f((a+11*h+22*l)/451))
}
function churchEvents(d){
 var y=d.getFullYear(),branch=pref.church,east=branch==='orthodox',out=[];
 var fixed=east&&pref.orthoDate==='julian'?shift(d,-(Math.floor(y/100)-Math.floor(y/400)-2)):d;
 var md=(fixed.getMonth()+1)+'-'+fixed.getDate();
 var holiday={'12-25':'Christmas','1-6':east?'Theophany':'Epiphany','3-25':'Annunciation'}[md];
 if(holiday)out.push(holiday);
 if(branch==='catholic'&&md==='8-15')out.push('Assumption of Mary');
 if(branch==='catholic'&&md==='11-1')out.push('All Saints’ Day');
 if(branch==='anglican'&&md==='12-28')out.push('Holy Innocents');
 if(branch==='protestant'&&md==='10-31')out.push('Reformation Day');
 if(east&&md==='8-15')out.push('Dormition');
 var delta=Math.round((d-easterDay(y,east))/86400000);
 var name=({'-7':'Palm Sunday','-3':'Holy Thursday','-2':'Good Friday',0:east?'Pascha':'Easter Sunday',39:'Ascension',49:'Pentecost'})[delta];
 if(name)out.push(name);
 if(east&&delta===-48)out.push('Clean Monday');
 if(!east&&delta===-46)out.push('Ash Wednesday');
 if(!out.length&&d.getDay()===0)out.push(branch==='catholic'?'Sunday Mass':east?'Divine Liturgy':'Sunday worship');
 return out
}
var lunarDays={'1 Muh':'1-1','10 Muh':'1-10','12 Rab I':'3-12','27 Raj':'7-27','1 Ram':'9-1','27 Ram':'9-27','1 Shaw':'10-1','9 Dhu H':'12-9','10 Dhu H':'12-10'};
function ceremonies(day,live){
 if(!faithRows[pref.faith])return [];
 var d=parseDay(day),all=[];
 [pref.faith].concat(pref.otherFaith==='show'?Object.keys(faithLabels).filter(function(k){return k!==pref.faith}):[]).forEach(function(k){
   var list=[];
   if(k==='christianity')list=churchEvents(d);
   if(k==='judaism'){
     list=(holyYear(d.getFullYear())[day]||[]).slice();
     if(d.getDay()===6)list.push('Shabbat');
     if(d.getDay()===5)list.push('Shabbat begins at sunset')
   }
   if(k==='islam'){
     var h=live&&live.hijri||lunarDays[hijriText(d,false)];
     var special=({'1-1':'Islamic New Year','1-10':'Ashura','3-12':'Mawlid','7-27':'Isra and Mi‘raj','9-1':'Ramadan begins','9-27':'Laylat al-Qadr · commonly observed','10-1':'Eid al-Fitr','12-9':'Day of Arafah','12-10':'Eid al-Adha'})[h];
     if(special)list.push(special);
     if(d.getDay()===5)list.push('Jumu‘ah')
   }
   list.forEach(function(name){all.push({day:day,start:day,all_day:true,ceremony:k,name:name,muted:k!==pref.faith})})
 });
 return all
}
function ceremonyBar(wrap,day,live){
 var bar=add(wrap,'div',undefined,'holy-bar'),items=ceremonies(day,live),next=false;
 if(!items.length){
   for(var j=1;j<=7;j++){
     var future=dateKey(shift(parseDay(day),j));if(future>faithDate(3))break;
     var coming=ceremonies(future).filter(function(e){return !e.muted});
     if(coming.length){items=coming;next=true;break}
   }
 }
 add(bar,'strong',next?'Coming up':'Observances');
 if(!items.length)add(bar,'span','No observances listed for this day.','faith-muted');
 items.forEach(function(e){
   var dayOffset=Math.round((parseDay(e.day)-parseDay(faithDate(0)))/86400000);
   var label=(next?shortDate(e.day)+' · ':'')+e.name+' · '+faithLabels[e.ceremony];
   if(next)button(bar,label,'holy-tag',function(){faithOffset=dayOffset;renderQuiet()});
   else add(bar,'span',label,'holy-tag'+(e.muted?' secondary':''))
 });
 if((pref.faith==='judaism'||pref.otherFaith==='show')&&holyRetry[day.slice(0,4)+pref.region]>Date.now())add(bar,'span','Hebcal holidays unavailable','faith-muted')
}

function faithDate(offset){return new Date(faithNow().getTime()+offset*86400000).toISOString().slice(0,10)}
function faithTime(t){return t==null?'—':headerTime(new Date(2000,0,1,0,t))}
function faithParams(day){
 var k=pref.faith;
 return {kind:k,date:day,city:pref.faithCity,place:pref.place||null,variant:k==='islam'?pref.asr:k==='judaism'?pref.shema:pref.testament,
 method:k==='islam'?pref.method:k==='judaism'?pref.nightfall:pref.bible}
}
function faithRead(day,force){
 var request=faithParams(day),key=JSON.stringify(request),old=faithStore[key];
 if(!faithPending[key]&&(force||!old||Date.now()-old.seen>(old.ok?6*3600000:120000))){
   faithPending[key]=true;request.refresh=!!force;
   var x=new XMLHttpRequest();x.open('POST','/api/faith');x.timeout=21000;x.setRequestHeader('Content-Type','application/json');
   function got(r){
     delete faithPending[key];if(!r.ok&&old&&old.ok){r=old;r.stale=true}
     r.seen=Date.now();faithStore[key]=r;queueReminder();
     if(tab==='Faith'&&JSON.stringify(faithParams(day))===key)renderQuiet()
   }
   x.onload=function(){var r={};try{r=JSON.parse(x.responseText)}catch(e){}got(r)};
   x.onerror=x.ontimeout=function(){got({ok:false})};x.send(JSON.stringify(request))
 }
 return old
}
function faithTabs(){
 tabs=tabs.filter(function(t){return t!=='Faith'});
 if(faithRows[pref.faith])tabs.splice(tabs.indexOf('Tracker'),0,'Faith');
 else if(pref.startup==='Faith')pref.startup='Home'
}
function saveView(){
 var note=document.getElementById('prefNote');
 try{profileStore.setItem('fire_display_v7',JSON.stringify(pref));if(note){note.textContent='Saved on this device';note.className='success'}}
 catch(e){if(note){note.textContent='Storage unavailable · Changes last until reload';note.className='error'}}
}
function faithProfile(box,title,key,options,fields,draw){
 var row=add(box,'div',undefined,'option');add(row,'strong',title);
 segments(row,pairs(options),pref[key],function(v){
    if(v===pref[key])return;
    var saved=pref.profiles||{};
    var record={};fields.forEach(function(field){record[field]=pref[field]});
    saved[key+'-'+pref[key]]=record;pref.profiles=saved;pref[key]=v;
    var dest=saved[key+'-'+v]||{};
    fields.forEach(function(field){pref[field]=dest[field]!==undefined?dest[field]:defaults[field]});
    saveView();draw()
 },title)
}
function cityLabel(day){
 var zone=locationZone(),label=pref.faithCity;
 if(zone==='Asia/Muscat')return label+' · GST';
 try{
    var stamp=Date.parse(day+'T12:00:00Z'),gap=(partsAt(new Date(stamp),zone)-stamp)/60000;
    return label+' · UTC'+(gap>=0?'+':'−')+Math.floor(Math.abs(gap)/60)+(gap%60?':'+('0'+Math.abs(gap%60)).slice(-2):'')
 }catch(e){return label}
}

function faithSettings(pane){
 var opts=add(pane,'div',undefined,'option faith-choice');add(opts,'strong','Faith tab');
 var extra=add(pane,'div',undefined,'faith-options');
 function draw(){
   clear(extra);var k=pref.faith;
   if(!faithRows[k]){add(extra,'p','Choose a tradition to show the tab. Turning it off keeps your check-ins and stops requests.','note');return}
   locationPicker(extra);
   reminderSettings(extra,k);
   option(extra,'Other faiths’ observances','otherFaith',[['hide','Hide'],['show','Show in grey']]);
   if(k==='islam'){
     option(extra,'Asr school','asr',pairs(schools));
     option(extra,'Calculation','method',[['3','MWL'],['4','Umm al-Qura'],['1','Karachi'],['8','Gulf']]);
     add(extra,'p','Standard uses the Shafi‘i, Maliki and Hanbali Asr calculation. MWL is the Muslim World League. AlAdhan times and Hijri dates can differ from local mosque times and moon sightings.','note')
   }else if(k==='judaism'){
     faithProfile(extra,'Movement','jewish',movements,['region','shema','nightfall'],draw);
     option(extra,'Festival calendar','region',[['diaspora','Diaspora'],['israel','Israel']]);
     option(extra,'Latest Shema','shema',[['','Gra'],['MGA','Magen Avraham']]);
     option(extra,'Nightfall','nightfall',[['tzeit85deg','8.5°'],['tzeit42min','+42 min'],['tzeit72min','+72 min']]);
     add(extra,'p','Each movement saves its own festival calendar and timing choices. Choose the settings used in your community. Hebcal shows sunrise for Shacharit, earliest Mincha and your chosen nightfall for Maariv. These are reference times. Check local practice with your community.','note')
   }else{
     faithProfile(extra,'Tradition','church',churches,['testament','bible','prayer0','prayer1','prayer2','orthoDate'],draw);
     if(pref.church==='orthodox')option(extra,'Orthodox fixed feasts','orthoDate',[['modern','New calendar'],['julian','Julian']]);
     option(extra,'Reading plan','testament',[['old','Old Testament'],['new','New Testament'],['both','Alternate']]);
     option(extra,'Translation','bible',[['web','World English'],['kjv','King James']]);
     var line=add(extra,'div',undefined,'faith-inputs'),warn=add(extra,'div','','note');warn.setAttribute('role','status');
     var inputs=['Morning','Midday','Evening'].map(function(title,i){
       var label=add(line,'label',title),field=add(label,'input');field.type='time';field.value=pref['prayer'+i];
       field.onchange=function(){
         var a=inputs.map(function(x){return x.value});
         if(!a[0]||!a[1]||!a[2]||a[0]>=a[1]||a[1]>=a[2]){warn.textContent='Enter three times in order to save.';return}
         warn.textContent='';a.forEach(function(t,j){pref['prayer'+j]=t});saveView()
       };return field
     });
     add(extra,'p','Choose personal prayer times in the selected time zone. Each tradition saves its own times and readings. The daily reading rotates through a short selection from Bible API.','note')
   }
   add(extra,'p','Today is in the middle, with three days on either side. Check-ins stay on this device. Calendar observances are a selection and may differ by community. Islamic calendar estimates can differ from moon sightings. Jewish festivals use Hebcal.com (CC BY 4.0).','note')
 }
 segments(opts,[['off','Off'],['islam','Islam'],['christianity','Christianity'],['judaism','Judaism']],pref.faith,function(k){
    pref.faith=k;faithOffset=0;faithTabs();saveView();renderTabs();draw()
 },'Faith tab');draw()
}
function prayerKey(day){return pref.faith+'|'+day}
function prayerCount(day){var a=prayerLog[prayerKey(day)]||{};return faithRows[pref.faith].filter(function(t){return a[t]}).length}
function faithArt(times,min,next,history){
 function pos(t){var u=t/1440;return [22+516*u,150-109*Math.sin(Math.PI*u)]}
 var path='';for(var i=0;i<=72;i++)path+=(i?' L':'M')+pos(i*20).join(' ');
 var p=pos(min),night=min<355||min>=1110;
 var svg='<svg class="horizon" viewBox="0 0 560 196" preserveAspectRatio="none" aria-hidden="true"><defs>'+
 '<linearGradient id="sky" x1="0" y1="0" x2="0" y2="1"><stop stop-color="#19283e"/><stop offset=".55" stop-color="'+(night?'#24395f':'#345887')+'"/><stop offset="1" stop-color="'+(night?'#536590':'#cf9371')+'"/></linearGradient>'+
 '<radialGradient id="halo"><stop stop-color="#ffdd9a" stop-opacity=".48"/><stop offset="1" stop-color="#ffdd9a" stop-opacity="0"/></radialGradient>'+
 '<linearGradient id="edge"><stop stop-color="#c4d7f1"/><stop offset=".5" stop-color="#ffdc9d"/><stop offset="1" stop-color="#a4c8ff"/></linearGradient></defs>'+
 '<rect width="560" height="196" fill="url(#sky)"/>';
 for(var j=1;j<45;j++)svg+='<circle cx="'+(j*119%559)+'" cy="'+(j*j*17%123)+'" r="'+(j%3===1?1:.55)+'" fill="#fff" opacity="'+(night ? .54 : .24)+'"/>';
 svg+='<path d="M0 144L47 119L81 130L135 105L173 116L216 137L251 130L322 143L377 126L425 133L489 107L533 128L560 118V196H0Z" fill="#1c304b" opacity=".62"/>'+
 '<path d="M0 156Q57 139 133 155T289 156T417 151T560 159V196H0Z" fill="#1c2c42"/>'+
 '<path d="M0 171Q96 181 178 168T346 173T560 163V196H0Z" fill="#151e2d"/>'+
 '<path d="'+path+'" fill="none" stroke="url(#edge)" stroke-width="2" stroke-dasharray="4 5"/>';
 if(!history)svg+='<circle cx="'+p[0]+'" cy="'+p[1]+'" r="39" fill="url(#halo)"/><circle cx="'+p[0]+'" cy="'+p[1]+'" r="7" fill="#ffe2aa"/>';
 times.forEach(function(t,i){var a=pos(t),f=i===next?'#ffe6ad':'#b7d7ff';
 var lx=a[0],ly=a[1]-17;
 if(pref.faith==='islam'){
    if(i===2)lx-=17;
    if(i===3)ly-=27;
    if(i===4)lx+=17;
 }else if(i>0&&t-times[i-1]<235)ly=a[1]+28;
 lx=Math.max(43,Math.min(516,lx));
 if(pref.faith==='islam'&&i===3)svg+='<path d="M'+lx+' '+(ly+6)+'V'+(a[1]-10)+'" stroke="'+f+'" opacity=".55"/>';
 svg+='<path d="M'+a.join(' ')+'V163" stroke="'+f+'" opacity=".28" stroke-dasharray="3 4"/><circle cx="'+a[0]+'" cy="'+a[1]+'" r="'+(i===next?7:5)+'" fill="#162336" stroke="'+f+'" stroke-width="3"/>'+
 '<text x="'+lx+'" y="'+ly+'" text-anchor="middle" font-size="15" font-weight="600" fill="'+f+'">'+faithRows[pref.faith][i].split(' ')[0]+'</text>'
 });
 return svg+'<g fill="#b8c7db" font-size="14" text-anchor="middle"><text x="25" y="187">00</text><text x="151" y="187">06</text><text x="280" y="187">12</text><text x="409" y="187">18</text><text x="534" y="187">24</text></g></svg>'
}
function renderFaith(force){
 var key=pref.faith,names=faithRows[key];if(!names)return;
 var isC=key==='christianity',isJ=key==='judaism',past=faithOffset!==0,future=faithOffset>0;
 var day=faithDate(faithOffset),dt=parseDay(day),now=faithNow(),minute=now.getUTCHours()*60+now.getUTCMinutes();
 var load=faithRead(day,force),a=(load&&load.data)||{},times=a.times||[];
 if(isC)times=[0,1,2].map(function(i){var v=pref['prayer'+i].split(':');return (+v[0])*60+Number(v[1])});
 var next=past?-1:times.findIndex(function(t){return t>minute}),tomorrow=!past&&times.length&&next<0;
 var after=!past&&a.sunset!=null&&minute>=a.sunset;
 var following=(!isC&&(tomorrow||after))?faithRead(faithDate(1),force):null;
 var other=following&&following.data,at=tomorrow?(isC?times[0]:other&&other.times[0]):times[next];
 var wrap=add(content,'div',undefined,'faith-view'),top=add(wrap,'div',undefined,'faith-heading');
 var dateBox=add(top,'div'),cal=after?(other?other.calendar:null):a.calendar;
 add(dateBox,'h2',isC?'Daily prayer':cal||faithLabels[key]);
 add(dateBox,'div',dt.toLocaleDateString('en-GB',{weekday:'long',day:'numeric',month:'long',year:'numeric'})+(after&&other?' · after sunset':''),'faith-muted');
 var meta=isC?churches[pref.church]:isJ?movements[pref.jewish]+' · '+(pref.shema||'Gra')+' · '+({'tzeit85deg':'8.5°','tzeit42min':'+42 min','tzeit72min':'+72 min'})[pref.nightfall]:schools[pref.asr]+' · '+({'3':'MWL','4':'Umm al-Qura','1':'Karachi','8':'Gulf'})[pref.method];
 var loc=add(top,'div',undefined,'faith-right');add(loc,'b',cityLabel(day));add(loc,'div',meta,'faith-muted');
 var board=add(wrap,'div',undefined,'faith-board'),main=add(board,'section',undefined,'faith-hero'),details=add(main,'div',undefined,'faith-now');
 var left=add(details,'div'),eta=add(details,'div',undefined,'faith-right');
 var diff=at==null?null:at-minute+(tomorrow?1440:0);
 if(at!=null)try{diff=minutesUntil(faithDate(tomorrow?1:0),at)}catch(e){}
 add(left,'small',past?(future?'UPCOMING':'DAILY RECORD'):tomorrow?'TOMORROW':'NEXT PRAYER');
 add(left,'strong',past?shortDate(day):tomorrow?names[0]:names[next]||'—');
 if(past){button(eta,'Today','btn small',function(){faithOffset=0;renderQuiet()})}
 else{add(eta,'small',diff==null?(tomorrow?(following?'TIMES UNAVAILABLE':'LOADING…'):'LOCAL TIME'):('IN '+(diff>=60?Math.floor(diff/60)+' H ':'')+diff%60+' MIN'));add(eta,'strong',faithTime(at))}
 if(times.length)add(main,'div',undefined,'faith-sky').innerHTML=faithArt(times,minute,next,past);
 else add(main,'div',load?'Times unavailable. Check your connection.':'Getting local times…','faith-empty');
 var desc=add(main,'div',undefined,'faith-desc');
 if(isC){
   add(desc,'b',a.reference?a.reference+' · '+pref.bible.toUpperCase():'Daily reading');
   add(desc,'div',a.verse||(load?'Reading unavailable. Your personal prayer times still work.':'Loading the reading…'))
 }else if(times.length){
   var info=add(desc,'div',undefined,'faith-extra');
   add(info,'span',isJ?'Latest Shema':'Sunrise');add(info,'b',faithTime(isJ?a.shema:a.rise));
   add(info,'span','Sunset');add(info,'b',faithTime(a.sunset));
   if(isJ&&a.event)add(desc,'div',a.event,'faith-event')
 }
 var list=add(board,'section',undefined,'faith-list'),head=add(list,'div',undefined,'faith-list-head'),count=prayerCount(day);
 add(head,'strong',future?'Prayer times':past?'Prayers':'Today’s prayers');add(head,'b',future?'Preview':count+' / '+names.length);
 var bar=add(list,'div',undefined,'faith-bar');add(bar,'div').style.width=100*count/names.length+'%';
 var checked=prayerLog[prayerKey(day)]||{};
 names.forEach(function(name,i){
   var marked=!!checked[name];
   var row=button(list,undefined,'prayer-row'+(i===next?' next':'')+(marked?' recorded':''),function(){
     if(future||day>faithDate(0))return;
     if(checked[name])delete checked[name];else checked[name]=true;
     prayerLog[prayerKey(day)]=checked;
     try{profileStore.setItem('fire_prayers_v1',JSON.stringify(prayerLog))}catch(e){alert('Check-in saved in memory only. Browser storage is unavailable.')}
     renderQuiet()
   });
   row.disabled=future;row.setAttribute('aria-pressed',String(marked));var ico=add(row,'span',undefined,'prayer-icon');
   ico.innerHTML=marked?symbol('Tracker'):symbol(i===0?'Rise':i===names.length-1?'Night':'Sun');
   var text=add(row,'span',name);if(isJ)add(text,'small',['Sunrise','Earliest','Nightfall'][i]);
   add(row,'b',faithTime(times[i]))
 });
 ceremonyBar(wrap,day,a);
 var week=add(wrap,'div',undefined,'faith-week');
 for(var n=-3;n<=3;n++)(function(offset){
    var k=faithDate(offset),value=prayerCount(k),d=parseDay(k);
    var b=button(week,undefined,offset===faithOffset?'selected':'',function(){faithOffset=offset;renderQuiet()});
    b.dataset.offset=offset;
    b.setAttribute('aria-pressed',String(offset===faithOffset));b.setAttribute('aria-label',shortDate(k)+(offset>0?' · Preview':' · '+value+' of '+names.length+' prayers'));
    if(offset>0)b.classList.add('future');
    add(b,'span',offset===0?'Today':d.toLocaleDateString('en-GB',{weekday:'short'}));add(b,'b',String(d.getDate()));
    var events=ceremonies(k,k===day?a:null);
    if(events.length){b.title=events.map(function(e){return e.name}).join(' · ');b.classList.add(events[0].muted?'minor-feast':'feast')}
    var dots=add(b,'span',undefined,'faith-dots');names.forEach(function(name){add(dots,'i',undefined,(prayerLog[prayerKey(k)]||{})[name]?'marked':'')})
 })(n);
 var sel=week.querySelector('.selected');
 if(sel)week.scrollLeft=sel.offsetLeft-(week.clientWidth-sel.clientWidth)/2;
 var bottom=add(wrap,'div',undefined,'faith-foot');
 var source=isC?'Bible API · '+(a.testament==='old'?'Old Testament':a.testament==='new'?'New Testament':'Reading plan'):isJ?'Hebcal.com · Zmanim & Hebrew date':'AlAdhan · Local mosque times and dates may vary';
 if(following&&!following.ok)source='Tomorrow’s times and date are unavailable';
 add(bottom,'span',source+(load&&load.stale?' · Offline copy':load&&load.cached?' · Cached':''));
 if(load&&!load.ok||following&&!following.ok||load&&load.stale)button(bottom,'Retry','btn small',function(){clear(content);renderFaith(true)});
 else add(bottom,'span',future?'Check-ins open on the day':'Tap a prayer to mark or undo')
}

function completionID(type,item,day){
 var text=JSON.stringify([type,item.id||item.name||item.title,type==='schedule'?item.start:'',type==='trello'&&!item.id?item.list:'']);
 var a=5381,b=0;
 for(var i=0;i<text.length;i++){a=(a*33)^text.charCodeAt(i);b=(b*31+text.charCodeAt(i))|0}
 return day+'|'+type+'|'+a+'|'+b
}
function isComplete(type,item,day){
 var id=completionID(type,item,day);
 if(taskPending[id]!==undefined)return taskPending[id];
 return type==='ms'&&data.todo&&data.todo.sync_done?!!item.done:!!doneLog[id]
}
function tapRow(parent,cls,type,item,day){
 var id=completionID(type,item,day),row=button(parent,undefined,cls+' tap-row',function(){
   if(taskPending[id]!==undefined)return;
   var value=!isComplete(type,item,day);
   if(type==='ms'&&data.todo&&data.todo.sync_done){
     taskPending[id]=value;paint();
     todoPost({action:'complete',id:item.id,date:day,done:value},function(r){
        delete taskPending[id];
        if(r.ok)data.todo=r.todo;
        else alert(r.error||'Could not save completion. Check Microsoft To Do.');
        if(tab==='Home'||tab==='Calendar')renderQuiet()
     });
   }else{
     if(value)doneLog[id]=true;else delete doneLog[id];
     var cutoff=dateKey(shift(new Date(),-120));
     Object.keys(doneLog).forEach(function(k){if(k.slice(0,10)<cutoff)delete doneLog[k]});
     try{profileStore.setItem('fire_done_v1',JSON.stringify(doneLog))}catch(e){alert('Saved in memory only. Browser storage is unavailable.')}
     paint();if(type==='schedule'&&tab==='Home')renderQuiet()
   }
 });
 function paint(){
   var on=isComplete(type,item,day);
   row.setAttribute('aria-pressed',String(on));row.title=on?'Tap to undo':'Tap to complete';
   row.classList.toggle('saving',taskPending[id]!==undefined);row.disabled=taskPending[id]!==undefined
 }
 paint();return row
}
function completionSettings(box){
 var r=add(box,'div',undefined,'option');add(r,'strong','Microsoft To Do check-offs');
 var message=add(box,'p','Schedule and Trello marks stay on this tablet. Sync also completes or reopens tasks in Microsoft To Do.','note');
 var picker=add(r,'div');
 function draw(value){
    clear(picker);
    segments(picker,[['local','Local'],['sync','Sync']],value?'sync':'local',function(v){
      var after=v==='sync';if(after===value)return;
      picker.querySelectorAll('button').forEach(function(b){b.disabled=true});
      todoPost({token:settingsToken,action:'sync_done',enabled:after},function(res){
        if(!res.ok){message.textContent=res.error||'Could not save.';draw(value);return}
        data.todo=res.todo;draw(after);
        message.textContent=after?'Microsoft To Do will update when you tap a task. Schedule and Trello stay local.':'Tap to complete on this tablet only.'
      })
    },'Microsoft check-offs')
 }
 draw(data.todo&&data.todo.sync_done)
}

faithTabs();
// Reminders run only in the live page. The separate bedtime page has no scheduler.
var notice=null,noticeTimer=0,noticeQueue=0,lastInput=Date.now(),lastNotice={},lastNoticeMinute='';
try{lastNotice=JSON.parse(profileStore.getItem('fire_notice_v1')||'{}')||{}}catch(e){}
function reminderSettings(parent,k){
 var box=add(parent,'div',undefined,'reminder-settings'),line=add(box,'div',undefined,'option');
 add(line,'strong','Prayer reminders');
 var more=add(box,'div');
 function details(){
   clear(more);if(pref.reminder==='off')return;
   if(k==='islam'){
     option(more,'Isha reminder ends','ishaEnd',[['middle','Midpoint of night'],['fajr','Next Fajr']])
   }else{
     option(more,'Reminder window','reminderMinutes',[['15','15 min'],['30','30 min'],['60','1 hour']])
   }
   var full=pref.reminder==='full';
   if(full){
     var row=add(more,'div',undefined,'option');add(row,'strong','Close reminder');
     segments(row,[['auto','Auto-close'],['tap','Tap anywhere'],['button','Dismiss button']],pref.noticeClose,function(v){
       pref.noticeClose=v;saveView();details()
     },'Close reminder');
     if(pref.noticeClose==='auto')option(more,'Close after','noticeSeconds',[['10','10 sec'],['30','30 sec'],['45','45 sec'],['60','1 min'],['120','2 min']])
   }
   var help=add(more,'div',undefined,'notice-help');
   var info=!full?'Pop-ups close after 45 seconds.':pref.noticeClose==='tap'?'Tap anywhere to close without recording a prayer.':pref.noticeClose==='button'?'Choose Dismiss or Mark prayed. No automatic timer.':'The countdown starts when the reminder appears.';
   add(help,'span',info+' Reminders wait for activity when the screen is idle.','note');
   button(help,'Preview','btn small',function(){
     showReminder({name:faithRows[k][0],start:326,end:k==='islam'?407:326+Number(pref.reminderMinutes),day:faithDate(0),preview:true})
   })
 }
 segments(line,[['off','Off'],['popup','Top right'],['full','Full screen']],pref.reminder,function(v){
    pref.reminder=v;saveView();details()
 },'Prayer reminders');details()
}
function awake(){
 if(document.hidden||!bed.hidden||document.getElementById('addTodo'))return false;
 if(window.FirePanel&&window.FirePanel.dashboardActive){
   try{return !!window.FirePanel.dashboardActive()}catch(e){return false}
 }
 return Date.now()-lastInput<60000
}
function activePrayer(){
 var kind=pref.faith,now=faithNow(),minute=now.getUTCHours()*60+now.getUTCMinutes(),day=faithDate(0);
 function read(offset){
   if(kind==='christianity')return {times:[0,1,2].map(function(i){var hm=pref['prayer'+i].split(':');return 60*Number(hm[0])+Number(hm[1])})};
   var res=faithRead(faithDate(offset));return res&&res.ok?res.data:null
 }
 var a=read(0);if(!a||!a.times)return null;
 var next=null;
 if(minute<a.times[0]){
   if(kind!=='islam'&&minute>=Number(pref.reminderMinutes))return null;
   next=a;a=read(-1);day=faithDate(-1);minute+=1440;
   if(!a||!a.times)return null
 }
 var t=a.times.slice(),ends=[];
 if(kind==='islam'){
    if(t[4]<t[3])t[4]+=1440;
    ends=[a.rise,t[2],a.sunset,t[4]];
    if(minute>=t[4]){
       next=next||read(1);
       if(!next||!next.times)return null;
       var sunriseLimit=1440+next.times[0];
       ends[4]=pref.ishaEnd==='fajr'?sunriseLimit:Math.floor((a.sunset+sunriseLimit)/2)
    }
 }else{
    ends=t.map(function(start,i){return Math.min(start+Number(pref.reminderMinutes),t[i+1]||1440+(next||a).times[0])})
 }
 for(var i=t.length-1;i>=0;i--){
   if(minute>=t[i]&&minute<ends[i]){
     var name=faithRows[kind][i],id=kind+'|'+day+'|'+name;
     if(lastNotice[id]||(prayerLog[prayerKey(day)]||{})[name])return null;
     return {id:id,name:name,day:day,start:t[i]%1440,end:ends[i]%1440,overnight:ends[i]>=1440&&t[i]<1440}
   }
 }
 return null
}
function hideReminder(seen){
 if(!notice)return;
 var n=notice;notice=null;clearTimeout(noticeTimer);clearInterval(n.countdown);
 if(n.node.parentNode)n.node.parentNode.removeChild(n.node);
 if(seen&&!n.preview){
    lastNotice[n.id]=Date.now();
    Object.keys(lastNotice).forEach(function(id){if(Date.now()-lastNotice[id]>4*86400000)delete lastNotice[id]});
    try{profileStore.setItem('fire_notice_v1',JSON.stringify(lastNotice))}catch(e){}
 }
 if(n.focus&&document.body.contains(n.focus)&&n.focus!==document.body)n.focus.focus()
}
function showReminder(n){
 hideReminder(false);
 var full=pref.reminder==='full';
 n.mode=full&&['tap','button'].indexOf(pref.noticeClose)>=0?pref.noticeClose:'auto';
 var seconds=full&&['10','30','45','60','120'].indexOf(pref.noticeSeconds)>=0?Number(pref.noticeSeconds):45;
 var root=add(document.body,'section',undefined,'prayer-notice '+(full?'notice-full':'notice-popup'));
 n.node=root;n.focus=document.activeElement;notice=n;
 root.setAttribute('role',full?'dialog':'status');root.setAttribute('aria-label','Prayer reminder');
 if(full)root.setAttribute('aria-modal','true');
 var inner=add(root,'div',undefined,'notice-inner');
 var intro=add(inner,'div',undefined,'notice-intro');
 add(intro,'span').innerHTML=symbol('Faith');
 add(intro,'span',(n.preview?'Sample reminder':pref.faithCity)+' · '+shortDate(n.day));
 add(inner,'h2',pref.faith==='islam'?'It’s '+n.name+' time':n.name);
 var times=add(inner,'div',undefined,'notice-times');
 function label(title,time){var b=add(times,'div');add(b,'small',title);add(b,'b',faithTime(time))}
 label('Starts',n.start);
 add(times,'span','→');
 label((pref.faith==='islam'&&n.name!=='Isha'?'Ends':'Reminder ends')+(n.overnight?' tomorrow':''),n.end);
 var actions=add(inner,'div',undefined,'notice-actions');
 var dismiss=button(actions,n.preview?'Close preview':'Dismiss','notice-close',function(){hideReminder(true)});
 if(!n.preview)button(actions,'Mark prayed','notice-done',function(){
   var key=prayerKey(n.day);if(!prayerLog[key])prayerLog[key]={};prayerLog[key][n.name]=true;
   try{profileStore.setItem('fire_prayers_v1',JSON.stringify(prayerLog))}catch(e){alert('Saved only until reload. Browser storage is unavailable.')}
   hideReminder(true);if(tab==='Faith')renderQuiet()
 });
 if(full){
   if(n.mode==='tap'){
     root.classList.add('tap-close');
     add(inner,'div','Tap anywhere to close','notice-how');
     root.addEventListener('click',function(e){
       if(notice===n&&!actions.contains(e.target))hideReminder(true)
     })
   }else if(n.mode==='auto'){
     root.classList.add('auto-close');
     var hint=add(inner,'div',undefined,'notice-how');
     add(hint,'span').innerHTML=symbol('Timeline');
     var counter=add(hint,'span','Closes in '+seconds+'s'),left=seconds;
     n.countdown=setInterval(function(){
       if(notice===n)counter.textContent='Closes in '+Math.max(0,--left)+'s'
     },1000)
   }
   dismiss.focus();
   root.onkeydown=function(e){
     if(e.key==='Tab'){e.preventDefault();(document.activeElement===dismiss?actions.lastChild:dismiss).focus()}
   }
 }
 if(n.mode==='auto')noticeTimer=setTimeout(function(){if(notice===n)hideReminder(awake())},seconds*1000)
}
function checkReminder(){
 if(notice&&notice.preview){if(tab!=='Settings'||!awake())hideReminder(false);return}
 if(pref.reminder==='off'||!faithRows[pref.faith]||tab==='Settings'||!awake()){hideReminder(false);return}
 var next=activePrayer();
 if(notice&&(!next||notice.id!==next.id))hideReminder(false);
 if(next&&!notice)showReminder(next)
}
function queueReminder(){
 if(noticeQueue)return;
 noticeQueue=setTimeout(function(){noticeQueue=0;checkReminder()},150)
}
function beginReminders(){
 function input(){var inactive=Date.now()-lastInput>=60000;lastInput=Date.now();if(inactive)queueReminder()}
 function resume(){lastInput=Date.now();queueReminder()}
 window.fireActivityChanged=function(){if(!awake())hideReminder(false);else queueReminder()};
 document.addEventListener('visibilitychange',function(){if(document.hidden)hideReminder(false);else resume()});
 window.addEventListener('focus',resume);
 window.addEventListener('pageshow',resume);
 ['touchstart','pointerdown','keydown','wheel'].forEach(function(k){document.addEventListener(k,input,true)});
 document.addEventListener('keydown',function(e){if(notice&&e.key==='Escape'){e.preventDefault();if(notice.mode!=='button')hideReminder(true)}});
 setInterval(function(){
   if(!notice&&pref.reminder==='off')return;
   var now=Math.floor(Date.now()/60000);
   if(lastNoticeMinute!==now){lastNoticeMinute=now;checkReminder()}
   else if(notice&&!awake())hideReminder(false)
 },1000);queueReminder()
}

function enterWeather(){
 layer=pref.layer;radius=pref.radius;hour=Number(pref.forecast);city='Muscat';showReadings=pref.values==='show'
}
function applyPrefs(){
 document.body.classList.toggle('bar-icons',pref.barStyle==='icons');
 document.body.classList.toggle('no-date',pref.dateStyle==='off');
 document.body.classList.toggle('icons-only',pref.navStyle==='icons');
 document.body.classList.toggle('compact-agenda',pref.agenda==='compact');
 document.body.classList.toggle('no-dash',pref.marks==='hide');
 document.body.classList.toggle('still',pref.motion==='off');
 document.body.classList.toggle('balanced',pref.layout==='even');
 document.getElementById('battery').style.display=pref.battery==='show'?'':'none';
}
function headerTime(d){
 if(pref.clock==='24')return localTime(d);
 var opt={hour:'2-digit',minute:'2-digit'};
 if(pref.clock==='12')opt.hour12=true;
 return d.toLocaleTimeString([],opt);
}
function button(parent,label,cls,run){
 var b=add(parent,'button',label,cls);b.type='button';b.onclick=run;return b
}
function segments(parent,options,value,action,label){
 var group=add(parent,'div',undefined,'segments');
 group.setAttribute('role','group');group.setAttribute('aria-label',label);
 options.forEach(function(pair){
   var b=button(group,pair[1],value===pair[0]?'chosen':'',function(){
     for(var i=0;i<group.children.length;i++){
       var s=group.children[i];s.className=s===b?'chosen':'';s.setAttribute('aria-pressed',s===b?'true':'false')
     }
     action(pair[0])
   });b.setAttribute('aria-pressed',value===pair[0]?'true':'false')
 });return group
}
var scales=[['500','500 km'],['5000','5,000 km']],layers=[['rain','Rain'],['chance','Precip. %'],['wind','Wind'],['temp','Temp']];
var radius=pref.radius,layer=pref.layer,hour=0,city='Muscat',batches={},pending={},requestAt={},mapStatus={};
var units={chance:'%',rain:'mm',temp:'°',wind:'km/h'};
function temperature(v){return v==null?'—':Math.round(pref.temp==='F'?v*1.8+32:v)+'°'}
function speed(v){return v==null?'—':String(Math.round(v*(pref.wind==='mph'?0.621371:pref.wind==='m/s'?1/3.6:1)))}
function percent(v){return v==null?'—':Math.round(v)+'%'}
function amount(v){return v==null?'—':v>0&&v<0.1?'<0.1':String(Math.round(v*10)/10)}
function windFrom(v){return v==null?'':['N','NE','E','SE','S','SW','W','NW'][Math.round(v/45)%8]}
function condition(d){
 var c=d.code;
 if(c==null)return ['Unknown','cloud'];
 if(c===0)return ['Clear',d.day?'sun':'moon'];
 if(c===1||c===2)return [c===1?'Mostly clear':'Partly cloudy',d.day?'part':'night'];
 if(c===3)return ['Overcast','cloud'];
 if(c===45||c===48)return ['Fog','fog'];
 if(c>=95)return ['Thunderstorms','storm'];
 if((c>=71&&c<=77)||c===85||c===86)return ['Snow','snow'];
 return [c<60?'Drizzle':c>=80?'Showers':'Rain','rain']
}
function sky(parent,d,cls){
 var state=condition(d),kind=state[1],wrap=add(parent,'span',undefined,cls||'sky');
 var sun='<g stroke="#ffd17c" stroke-width="3" stroke-linecap="round"><path d="M32 4v6m0 44v6M4 32h6m44 0h6M12 12l4 4m32 32 4 4M12 52l4-4m32-32 4-4"/><circle fill="#ffc26b" cx="32" cy="32" r="15"/></g>';
 var moon='<path d="M40 6a25 25 0 1 0 17 37A24 24 0 0 1 40 6" fill="#ffe4a0"/><path d="M50 8v14m-7-7h14" stroke="#fff3bc" stroke-width="3" stroke-linecap="round"/>';
 var cloud='<path fill="#c9e6ff" d="M15 49a12 12 0 0 1-1-24 17 17 0 0 1 33-1A12.5 12.5 0 0 1 49 49Z"/><path fill="#94bfe9" d="M7 46q19 0 26-12 9-15 23-7 13 12-4 22H16q-7 0-9-3"/>';
 var extra={rain:'<path d="M19 49l-4 9m18-9-4 9m18-9-4 9" stroke="#64d6ff" stroke-width="4" stroke-linecap="round"/>',storm:'<path fill="#ffcf70" d="M30 34 20 51h11l-3 12 16-20H34l5-9Z"/>',fog:'<path d="M8 49h42M16 57h38" stroke="#bce2fc" stroke-width="4" stroke-linecap="round"/>',snow:'<g fill="#e1f6ff"><circle cx="17" cy="54" r="3"/><circle cx="32" cy="54" r="3"/><circle cx="47" cy="54" r="3"/></g>'};
 var art=kind==='sun'?sun:kind==='moon'?moon:kind==='part'||kind==='night'?'<g transform="translate(20 0) scale(.67)">'+(kind==='part'?sun:moon)+'</g><g transform="translate(0 11) scale(.88)">'+cloud+'</g>':extra[kind]?'<g transform="translate(0 -6)">'+cloud+'</g>'+extra[kind]:cloud;
 wrap.innerHTML='<svg aria-hidden="true" viewBox="0 0 64 64">'+art+'</svg>';wrap.title=state[0]
}
function metric(p,name,value){var a=add(p,'div');add(a,'small',name);add(a,'strong',value);return a}
function tileLink(c,label,run){
 c.tabIndex=0;c.setAttribute('role','link');c.setAttribute('aria-label',label);
 c.onclick=function(e){if(!e.target.closest('button'))run(e.target)};
 c.onkeydown=function(e){if(e.target===c&&(e.key==='Enter'||e.key===' ')){e.preventDefault();run(c)}}
}
function renderWeather(w){
 var d=data.weather||{state:'loading'};
 tileLink(w,'Open Muscat weather',function(){tab='Weather';enterWeather();content.scrollTop=0;render()});
 var head=add(w,'div',undefined,'conditions-title');add(head,'strong','Muscat');
 if(!d.hours){add(w,'div',d.state==='loading'?'Checking weather…':'Weather unavailable. Tap Refresh to retry.','empty');return}
 add(head,'span',d.state==='stale'?'Cached · '+d.updated:d.time.slice(11,16)+' GST',d.state==='stale'?'cached':'');
 var hero=add(w,'div',undefined,'conditions');
 sky(hero,d);var info=add(hero,'div');add(info,'b',temperature(d.temp));add(info,'span',condition(d)[0]);
 var metrics=add(w,'div',undefined,'current-stats');
 metric(metrics,'Humidity',percent(d.humidity));metric(metrics,'Wind '+windFrom(d.direction),speed(d.wind)+' '+pref.wind);
 metric(metrics,'Rain · '+d.interval+' min',amount(d.rain)+' mm')
}
function loadMap(force){
 var r=radius,now=Date.now();
 if(pending[r]||(!force&&requestAt[r]&&now-requestAt[r]<(mapStatus[r]==='ok'?300000:60000)))return;
 requestAt[r]=now;pending[r]=true;
 var xhr=new XMLHttpRequest();xhr.open('GET','/api/weather/'+r+(force?'?refresh=1':''));xhr.timeout=25000;
 function finish(resp){
   pending[r]=false;
   if(resp&&resp.points&&resp.points.length){batches[r]=resp;mapStatus[r]=resp.state}
   else mapStatus[r]='error';
   if(tab==='Weather'&&radius===r)renderQuiet()
 }
 xhr.onload=function(){var d;try{d=JSON.parse(xhr.responseText)}catch(e){}finish(d)};
 xhr.onerror=xhr.ontimeout=function(){finish(null)};xhr.send()
}
function frame(p){return hour===0?p:p.hours[hour-1]}
function ink(d){
 var v=d[layer];
 if(v==null)return '#94a6b5';
 if(layer==='chance')return v>=60?'#d3a2ff':v>=20?'#65d4ff':'#aabeca';
 if(layer==='wind')return v>=40?'#ff9d8e':v>=20?'#ffce77':'#7ce3c2';
 if(layer==='temp')return v>=35?'#ff977e':v>=23?'#ffcf83':'#87d7ff';
 return v>=2?'#d3a2ff':v>0?'#65d4ff':'#aabeca'
}
function reading(d){return layer==='chance'?percent(d.chance):layer==='temp'?temperature(d.temp):layer==='wind'?speed(d.wind):amount(d.rain)}
function paintValue(p,d){
 if(layer==='wind'&&d.direction!=null&&d.wind>0){
   var a=add(p,'span','↑','arrow');a.style.transform='rotate('+(d.direction+180)+'deg)';a.title='From '+windFrom(d.direction)
 }
 add(p,'b',reading(d));p.style.color=ink(d)
}
function chooseCity(p){city=p.name;renderQuiet()}
var showReadings=false;
function colorScale(v){
 var stops=layer==='temp'?[-10,5,15,23,29,36,44]:layer==='wind'?[0,8,15,23,35,50,75]:layer==='chance'?[0,10,25,40,60,80,100]:[0,.1,.3,.8,2,5,10];
 var colors=layer==='temp'?[[115,87,207],[70,132,240],[43,194,206],[85,197,151],[240,207,91],[246,130,68],[232,69,91]]:
 layer==='wind'?[[25,74,119],[23,131,174],[59,183,163],[132,211,119],[238,200,80],[248,113,96],[224,100,202]]:
 [[30,73,117],[58,129,242],[65,199,255],[91,232,177],[254,210,81],[234,129,148],[181,101,247]];
 var i=0;while(i<5&&v>stops[i+1])i++;
 var f=Math.max(0,Math.min(1,(v-stops[i])/(stops[i+1]-stops[i])));
 return colors[i].map(function(c,k){return c+(colors[i+1][k]-c)*f})
}
function fieldMap(area,points){
 var canvas=add(area,'canvas',undefined,'field-map'),ctx=canvas.getContext('2d');
 var values=points.concat((batches[radius]||{}).samples||[]).map(function(p){
   var d=frame(p),angle=(d.direction+180)*Math.PI/180;
   return {x:p.x/radius,y:p.y/radius,v:d[layer],u:d.wind*Math.sin(angle),w:-d.wind*Math.cos(angle)}
 }).filter(function(s){return s.v!=null});
 function sample(x,y){
   var sum=0,v=0,u=0,w=0,min=Infinity;
   for(var i=0;i<values.length;i++){
     var p=values[i],dx=p.x-x,dy=p.y-y,d=dx*dx+dy*dy+.001;
     min=Math.min(min,d);
     var weight=1/(d*d);
     sum+=weight;v+=p.v*weight;u+=p.u*weight;w+=p.w*weight
   }
   return {v:v/sum,u:u/sum,w:w/sum,dist:Math.sqrt(min)}
 }
 var wind=add(area,'canvas',undefined,'flow-map');
 function draw(){
   if(!area.clientWidth||!area.clientHeight||!values.length)return;
   var width=area.clientWidth,height=area.clientHeight,scale=Math.min(width,height)/2.208;
   var size=120;canvas.width=canvas.height=size;
   canvas.style.width=canvas.style.height=2*scale+'px';
   var img=ctx.createImageData(size,size);
   for(var i=0;i<size*size;i++){
     var x=2*(i%size+.5)/size-1,y=2*(Math.floor(i/size)+.5)/size-1,r=Math.sqrt(x*x+y*y);
     if(r>1)continue;
     var f=sample(x,y),v=f.v,clr=colorScale(v),opacity=layer==='rain'?Math.min(.88,1.4*Math.sqrt(v)):layer==='chance'? .08+.008*v : .70;
     var off=i*4;
     for(var k=0;k<3;k++)img.data[off+k]=clr[k];
     img.data[off+3]=255*(pref.intensity==='soft'? .65:pref.intensity==='bold'?1.28:1)*opacity*Math.min(1,(1-r)*22,Math.max(0,(.62-f.dist)*3.8))
   }
   ctx.putImageData(img,0,0);
   wind.width=width;wind.height=height;
   var g=wind.getContext('2d');
   if(layer==='wind'){
     g.lineCap='round';
     var lineCount=Math.min(180,Math.floor(scale*.77));for(var j=0;j<lineCount;j++){
       var a=2.399963*j,m=.96*Math.sqrt((j+.5)/lineCount),px=m*Math.cos(a),py=m*Math.sin(a);
       var f=sample(px,py);if(f.v<1||f.dist>.52)continue;
       var len=8+Math.min(26,f.v*.8),steps=7;
       for(var k=0;k<steps;k++){
         f=sample(px,py);var dir=Math.atan2(f.w,f.u);
         var xx=width/2+px*scale,yy=height/2+py*scale;
         px+=Math.cos(dir)*len/steps/scale;py+=Math.sin(dir)*len/steps/scale;
         if(px*px+py*py>1)break;
         g.strokeStyle='rgba(229,251,255,'+(.13+.107*k)+')';g.lineWidth=.65+k*.15;
         g.beginPath();g.moveTo(xx,yy);g.lineTo(width/2+px*scale,height/2+py*scale);g.stroke();
         if(k===steps-1){g.beginPath();g.arc(width/2+px*scale,height/2+py*scale,1.5,0,Math.PI*2);g.fillStyle='#edffff';g.fill()}
       }
     }
   }
   if(layer==='rain'||layer==='chance'){
     var placed=[];
     values.slice().sort(function(a,b){return b.v-a.v}).forEach(function(v){
       if(v.v<(layer==='chance'?30:.05))return;
       var x=width/2+v.x*scale,y=height/2+v.y*scale;
       if(placed.some(function(a){return Math.abs(a[0]-x)<42&&Math.abs(a[1]-y)<36}))return;
       placed.push([x,y]);g.save();g.translate(x,y-9);
       g.fillStyle='#e0f4ff';g.shadowColor='#15364e';g.shadowBlur=4;
       g.beginPath();g.arc(-6,-4,4,0,Math.PI*2);g.arc(0,-7,6,0,Math.PI*2);g.arc(6,-4,4,0,Math.PI*2);g.fill();
       g.lineWidth=2;g.strokeStyle='#bceaff';g.lineCap='round';
       for(var n=-5;n<=6;n+=5){g.beginPath();g.moveTo(n,2);g.lineTo(n-2,6);g.stroke()}g.restore()
     })
   }
 }
 return draw
}

function renderMap(parent,points){
 var area=add(parent,'div',undefined,'atlas');
 var paths=geography[radius];
 area.innerHTML='<svg class="basemap" preserveAspectRatio="xMidYMid meet" viewBox="-552 -552 1104 1104" aria-hidden="true">'+
 '<path fill="#263c49" fill-rule="evenodd" stroke="#4c7081" stroke-width="1.8" d="'+paths[0]+'"/><path fill="none" stroke="#55717d" stroke-width="1.6" d="'+paths[1]+'"/>'+
 '<g fill="none" stroke="#74d9ea"><circle r="500" stroke-width="2.4" stroke-opacity=".62"/><circle r="250" stroke-width="2" stroke-opacity=".42" stroke-dasharray="8 10"/><path d="M0 -500V500M-500 0H500" stroke-width="1.5" opacity=".32" stroke-dasharray="5 9"/></g></svg>';
 var paint=fieldMap(area,points);var compass=add(area,'div','N','compass');add(compass,'span','▲');
 add(area,'div',radius==='500'?'250 / 500 km':'2,500 / 5,000 km','map-scale');
 var ordered=points.slice().sort(function(a,b){return (a.name===city?-1:b.name===city?1:a.km-b.km)});
 var markers=ordered.map(function(p){
   var d=frame(p), picked=p.name===city;
   var pin=button(area,undefined,'pin'+(picked?' picked':''),function(){chooseCity(p)});
   pin.setAttribute('aria-label',p.name+' '+reading(d)+' '+(layer==='chance'?'':layer==='temp'?pref.temp:units[layer]));pin.setAttribute('aria-pressed',String(picked));
   pin.style.setProperty('--ink',ink(d));
   var line=add(pin,'i'),label=add(pin,'span',undefined,'map-label');
   add(label,'span',p.name,'map-name');paintValue(label,d);
   return {p:p,pin:pin,label:label,line:line}
 });
 // Fit labels around their projected city dots without moving the dots.
 function arrange(){
   if(!area.parentNode||!document.body.contains(area))return;
   paint();var w=area.clientWidth,h=area.clientHeight,scale=Math.min(w,h)/2.208/Number(radius);
   var boxes=[],dots=markers.map(function(m){return [w/2+scale*m.p.x,h/2+scale*m.p.y]});
   markers.forEach(function(m,i){
     var x=dots[i][0],y=dots[i][1],dx,dy,hit,l,t;
     if(!showReadings&&m.p.name!==city){
       m.pin.style.left=x+'px';m.pin.style.top=y+'px';
       m.label.style.visibility=m.line.style.visibility='hidden';return
     }
     m.pin.style.left=x+'px';m.pin.style.top=y+'px';
     var width=m.label.offsetWidth,height=m.label.offsetHeight;
     var side=x>w/2?1:-1;
     var tests=[[side,0],[-side,0],[0,-1],[0,1],[side,-1],[side,1],[-side,-1],[-side,1]];
     for(var j=0;j<24;j++){
       var v=tests[j%8],pad=8+Math.floor(j/8)*18;
       dx=v[0]*(width/2+pad);dy=v[1]*(height/2+pad);
       l=x+dx-width/2;t=y+dy-height/2;
       hit=l<3||t<3||l+width>w-3||t+height>h-3||(l<76&&t+height>h-20)||
          boxes.some(function(b){return l<b[2]+3&&l+width>b[0]-3&&t<b[3]+3&&t+height>b[1]-3})||
          dots.some(function(b){return b[0]>l-6&&b[0]<l+width+6&&b[1]>t-6&&b[1]<t+height+6});
       if(!hit&&j>=8&&i>0){
         hit=boxes.some(function(b){for(var step=1;step<8;step++){var mx=x+dx*step/8,my=y+dy*step/8;if(mx>b[0]&&mx<b[2]&&my>b[1]&&my<b[3])return true}return false})
       }
       if(!hit)break
     }
     m.label.style.visibility=m.line.style.visibility=hit?'hidden':'visible';
     if(!hit){
       boxes.push([l,t,l+width,t+height]);
       m.label.style.left=(l-x)+'px';m.label.style.top=(t-y)+'px';
       m.line.style.width=Math.sqrt(dx*dx+dy*dy)+'px';m.line.style.transform='rotate('+Math.atan2(dy,dx)+'rad)'
     }
   })
 }
 requestAnimationFrame(arrange);relayout=arrange
}
var relayout;
window.addEventListener('resize',function(){if(tab==='Weather'&&relayout)requestAnimationFrame(relayout)});
function renderDetail(side,p,points){
 var d=frame(p),head=add(side,'div',undefined,'wx-head');
 var name=add(head,'div');add(name,'strong',p.name);
 add(name,'small',p.km?p.km.toLocaleString('en-US')+' km from Muscat':'Map centre');
 sky(head,d);add(head,'b',temperature(d.temp),'detail-temp');
 var conditionText=condition(d)[0]+' · '+percent(d.humidity)+' humidity';
 add(side,'div',conditionText,'wx-description');
 var stats=add(side,'div',undefined,'detail-stats');
 metric(stats,'Rain · '+(hour?'1 h':p.interval+' min'),amount(d.rain)+' mm');
 metric(stats,hour?'Precip. chance':'Precip. by '+p.hours[0].time.slice(11,16),percent(hour?d.chance:p.hours[0].chance));
 metric(stats,'Wind '+windFrom(d.direction),speed(d.wind)+' '+pref.wind);
 metric(stats,'Gusts',speed(d.gust)+' '+pref.wind);
 var chances=p.hours.filter(function(h){return h.chance!=null});
 if(chances.length){
   var peak=chances.reduce(function(a,b){return b.chance>a.chance?b:a});
   add(side,'div','12 h peak precip. '+percent(peak.chance)+(peak.chance?' at '+peak.time.slice(11,16):''),'peak')
 }
 var sorted=points.slice().sort(function(a,b){
   var av=frame(a)[layer],bv=frame(b)[layer];
   return (bv==null?-Infinity:bv)-(av==null?-Infinity:av)||a.km-b.km
 });
 var cap=add(side,'div','Locations · '+points.length,'wx-caption');
 add(cap,'span',layer==='temp'?'°'+pref.temp:units[layer]);
 var list=add(side,'div',undefined,'place-list');
 sorted.forEach(function(place){
   var b=button(list,undefined,'place'+(place.name===city?' selected':''),function(){chooseCity(place)});
   add(b,'span',place.name);var num=add(b,'span');paintValue(num,frame(place))
 })
}
function renderAtlas(){
 if(layer==='chance'&&!hour)hour=1;
 loadMap(false);units.wind=pref.wind;
 var page=add(content,'section',undefined,'weather-page');
 var bar=add(page,'div',undefined,'wx-toolbar');
 var labels=button(bar,'Values','values-button',function(){showReadings=!showReadings;renderQuiet()});
 labels.setAttribute('aria-pressed',String(showReadings));
 segments(bar,layers.filter(function(x){return x[0]===pref.layer}).concat(layers.filter(function(x){return x[0]!==pref.layer})),layer,function(k){layer=k;renderQuiet()},'Weather layer');
 segments(bar,scales,radius,function(k){radius=k;city='Muscat';render()},'Radius around Muscat');
 var body=add(page,'div',undefined,'wx-body'),left=card(body,null,'map-card'),side=card(body,null,'location-card');
 var batch=batches[radius],points=batch?batch.points:[],main=points[0],state=mapStatus[radius];
 if(!points.length){
   renderMap(left,[]);
   var blank=add(left,'div',undefined,'map-blank');
   add(blank,'b',pending[radius]?'Loading regional forecasts…':'Regional weather unavailable');
   if(!pending[radius])button(blank,'Try again','btn small',function(){loadMap(true);render()});
   var home=data.weather;if(home&&home.hours){if(home.state==='stale')add(side,'div','Cached · '+home.updated,'stamp cached');renderDetail(side,home,[home])}else add(side,'p','Waiting for Muscat weather…','note')
 }else{
   var selected=points.filter(function(p){return p.name===city})[0]||main;
   var legend=add(left,'div',undefined,'legend');
   var unit=layer==='chance'?'Precipitation · 1 h':layer==='rain'?'Rain · mm / '+(hour?'1 h':main.interval+' min'):layer==='wind'?'Wind · '+pref.wind:'Temperature · °'+pref.temp;
   add(legend,'b',unit);
   var limits=layer==='temp'?[-10,44]:layer==='wind'?[0,75]:layer==='rain'?[0,10]:[0,100];
   function scaleLabel(v){return layer==='temp'?temperature(v):layer==='wind'?speed(v):v+(layer==='chance'?'%':'')}
   add(legend,'span',scaleLabel(limits[0]));
   var ramp=add(legend,'i',undefined,'ramp'),colors=[];
   for(var index=0;index<=20;index++){
     var v=limits[0]+(limits[1]-limits[0])*index/20;
     colors.push('rgb('+colorScale(v).map(Math.round).join(',')+')')
   }
   ramp.style.background='linear-gradient(90deg,'+colors.join(',')+')';
   add(legend,'span',scaleLabel(limits[1]));
   renderMap(left,points);
   var hours=add(left,'div',undefined,'time-strip');
   [0,1,3,6,12].forEach(function(n){
     var h=n?main.hours[n-1]:main;
     var b=button(hours,undefined,n===hour?'chosen':'',function(){hour=n;renderQuiet()});
     b.disabled=layer==='chance'&&!n;
     add(b,'b',n?h.time.slice(11,16):state==='ok'?'Now':'Cached');
     if(n){
       var target=selected.hours[n-1],read=add(b,'small',undefined,'hour-read');
       sky(read,target,'tiny-sky');add(read,'span',temperature(target.temp))
     }else add(b,'small',h.time.slice(11,16));
     b.setAttribute('aria-pressed',String(n===hour))
   });
   renderDetail(side,selected,points)
 }
 var foot=add(page,'div',undefined,'wx-foot');
 var status=pending[radius]?'Updating…':batch?(state==='ok'?'':'Cached · ')+batch.updated+' GST':'Offline';
 add(foot,'span',status,state!=='ok'?'cached':'');
 if(main&&hour)add(foot,'span',(frame(main).time.slice(0,10)===main.time.slice(0,10)?'Forecast':'Next day')+' · '+frame(main).time.slice(11,16)+' GST');
 var credit=add(foot,'span','Interpolated estimates · ');
 var link=add(credit,'a','Open-Meteo');link.href='https://open-meteo.com/';link.target='_blank';link.rel='noopener noreferrer';
 add(credit,'span',' · Natural Earth')
}

// Simplified Natural Earth 1:50m outlines, projected and clipped offline.
var geography={"500": ["M-522,-83 -509,-86 -503,-96 -506,-100 -514,-93 -529,-88ZM33,375 38,369 44,352 56,342 49,323 39,344 24,362 24,376ZM-589,-89 -583,-94 -585,-99 -590,-97ZM-220,-372 -211,-375 -218,-381 -232,-379 -248,-371 -263,-376 -264,-374 -261,-366 -263,-361 -305,-343 -310,-345 -308,-337 -297,-336 -285,-340 -272,-347 -255,-352 -250,-352 -244,-348 -230,-359ZM-455,-72 -464,-82 -479,-77 -484,-73 -468,-68 -465,-70 -455,-69ZM-780,-277 -779,-304 -783,-312 -780,-317 -792,-316 -794,-312 -791,-297 -794,-287 -784,-269ZM-996,-725 -990,-708 -986,-707 -980,-709 -973,-716 -972,-725ZM-430,724 -356,725 -345,712 -333,694 -331,687 -332,680 -337,673 -335,664 -311,636 -296,632 -227,625 -215,622 -197,602 -185,555 -167,537 -153,529 -130,521 -103,516 -77,515 -63,508 -73,435 -64,404 -57,372 -32,336 -25,334 -17,333 -21,352 -15,355 -6,356 7,354 29,309 50,275 68,256 93,239 99,232 114,201 128,182 131,170 143,152 147,129 145,119 116,112 105,103 92,88 80,69 63,51 59,39 51,28 43,21 37,8 17,-6 -9,-4 -29,-14 -81,-24 -121,-38 -152,-63 -166,-84 -179,-99 -194,-127 -205,-160 -205,-222 -212,-231 -211,-237 -204,-248 -199,-282 -197,-306 -199,-308 -202,-309 -210,-296 -221,-295 -224,-293 -233,-276 -239,-261 -247,-247 -290,-215 -310,-194 -312,-187 -334,-165 -370,-141 -379,-130 -387,-113 -392,-110 -400,-91 -407,-82 -458,-61 -516,-66 -546,-72 -584,-75 -625,-59 -639,-57 -661,-59 -667,-62 -672,-70 -673,-90 -684,-90 -689,-100 -693,-94 -697,-94 -719,-101 -712,-116 -707,-122 -707,-127 -715,-126 -722,-131 -705,-137 -688,-170 -685,-179 -685,-190 -695,-232 -685,-260 -687,-274 -702,-287 -713,-303 -729,-296 -740,-286 -756,-245 -768,-227 -769,-222 -768,-197 -763,-165 -767,-154 -790,-189 -794,-213 -799,-227 -815,-244 -819,-250 -832,-289 -836,-306 -834,-307 -824,-304 -817,-327 -819,-337 -834,-352 -835,-369 -833,-371 -821,-366 -836,-386 -862,-402 -878,-425 -891,-429 -911,-459 -905,-465 -936,-482 -946,-493 -942,-502 -944,-512 -959,-540 -969,-576 -978,-597 -982,-612 -995,-637 -1005,-680 -1009,-684 -1024,-683 -1036,-687 -1035,-690 -1010,-710 -994,-704 -1001,-725 -1175,-725 -1175,725 -452,725ZM-792,-725 -776,-701 -762,-685 -752,-670 -751,-661 -754,-647 -752,-640 -740,-636 -733,-629 -733,-623 -737,-614 -735,-608 -721,-597 -717,-591 -715,-567 -699,-533 -700,-523 -677,-498 -671,-492 -663,-490 -646,-489 -628,-486 -612,-473 -585,-461 -573,-446 -570,-435 -565,-427 -537,-406 -491,-382 -487,-371 -467,-357 -456,-354 -431,-356 -414,-352 -387,-339 -375,-330 -363,-329 -350,-334 -323,-352 -309,-359 -297,-357 -287,-363 -280,-375 -274,-379 -245,-386 -227,-397 -203,-403 -167,-394 -158,-390 -149,-379 -136,-358 -133,-344 -130,-310 -121,-286 -120,-273 -108,-245 -68,-238 -62,-230 -47,-234 -39,-228 -21,-223 12,-223 39,-219 64,-203 82,-205 105,-211 121,-202 141,-202 149,-198 162,-200 200,-193 211,-207 219,-204 222,-195 227,-190 302,-171 314,-182 336,-176 352,-176 370,-179 381,-187 393,-177 401,-179 406,-185 419,-191 428,-193 463,-189 479,-193 511,-190 511,-199 517,-206 533,-210 555,-206 560,-207 567,-213 574,-210 577,-206 617,-197 629,-191 640,-206 668,-207 703,-216 730,-215 750,-224 785,-230 809,-230 797,-236 775,-233 777,-240 783,-244 793,-246 804,-244 815,-234 819,-223 833,-207 835,-194 834,-173 836,-166 877,-161 884,-157 899,-115 902,-93 908,-84 920,-77 924,-68 930,-62 938,-67 941,-55 956,-58 960,-67 970,-59 975,-59 978,-62 987,-52 991,-64 1000,-35 1011,-38 1019,-49 1026,-54 1053,-68 1022,-40 1019,-34 1045,7 1064,21 1108,41 1153,47 1160,45 1175,33 1175,-725ZM1171,80 1162,80 1155,87 1144,87 1117,103 1108,98 1101,90 1093,88 1086,94 1086,105 1090,115 1111,137 1132,152 1175,190 1175,78ZM-399,-100 -406,-108 -412,-104 -410,-101 -403,-99 -400,-98Z", "M-331,95 -328,58 -295,-18 -293,-28 -294,-36 -299,-42 -291,-48 -276,-51 -267,-50 -246,-55 -245,-58 -252,-72 -265,-73 -269,-75 -264,-87 -267,-103 -263,-119 -264,-145 -261,-149 -251,-156 -243,-154 -241,-149 -242,-145 -246,-143 -237,-130 -233,-131 -216,-144 -207,-155 -204,-156M-722,-131 -740,-128 -752,-129 -763,-142 -767,-154M-1154,-664 -1129,-690 -1113,-710 -1105,-725M-974,-587 -1049,-592 -1057,-603 -1061,-627 -1068,-644 -1154,-664M-1175,684 -1167,679 -1150,643 -1083,568 -988,527 -972,523 -677,497M-677,497 -604,688 -597,692 -584,725M-331,95 -285,174 -359,396 -677,497M-331,95 -339,104 -599,61 -692,-71 -694,-77 -693,-94M-1154,-664 -1175,-662M320,-183 327,-238 326,-244 335,-255 339,-291 342,-297 367,-308 370,-314 382,-313 383,-321 388,-328 401,-336 420,-340 435,-347 466,-346 472,-348 474,-369 480,-374 478,-387 479,-396 485,-402 484,-405 479,-411 470,-415 446,-411 431,-414 430,-426 434,-441 425,-497 426,-524 407,-523 394,-537 386,-542 354,-550 340,-556 314,-582 284,-634 282,-646 235,-699M235,-699 256,-725M235,-699 395,-653 500,-667 552,-657 559,-665 580,-675 592,-678 648,-680 750,-717 759,-725M-233,-277 -224,-275 -227,-235 -223,-230 -217,-228 -212,-231M-219,-192 -221,-182 -218,-182 -214,-185 -213,-189 -214,-192M1175,-544 1162,-534 1153,-524 1133,-480 1103,-444 1101,-438 1097,-402 1101,-395 1125,-384 1143,-381 1158,-381 1167,-374 1168,-342 1164,-325 1165,-316 1168,-307 1175,-299M1175,-115 1168,-112 1146,-111 1129,-120 1085,-117 1062,-118 1055,-114 1050,-119 1045,-113 1047,-80 1012,-76 1003,-72 991,-64"], "5000": ["M976,226 972,225 970,214 968,211 968,209 966,209 963,214 962,233 961,232 959,239 962,244 959,249 957,264 959,284 957,301 949,326 945,330 940,333 931,330 929,324 920,323 914,317 906,314 904,315 903,312 898,312 889,305 895,287 894,278 898,274 900,274 905,257 900,255 898,263 896,263 895,260 891,262 894,255 884,264 880,262 877,264 863,264 860,260 857,263 853,260 851,262 848,260 847,263 850,264 854,263 857,265 857,272 854,275 852,274 843,279 841,276 837,285 834,284 834,287 829,293 830,298 825,303 820,317 823,319 822,320 825,322 823,323 823,327 818,325 818,329 816,325 811,325 805,335 806,326 798,318 791,316 788,323 786,321 784,324 782,321 781,329 780,331 779,329 777,331 777,327 776,330 772,335 774,340 770,339 768,342 770,345 766,344 763,348 764,355 765,353 762,359 766,360 758,360 756,362 754,360 752,365 756,370 755,373 752,372 752,379 745,365 736,380 737,390 731,397 720,414 704,423 698,424 678,437 670,438 646,457 638,467 639,458 637,460 633,470 632,480 627,494 633,512 632,518 629,518 628,515 627,516 627,512 625,510 627,521 624,522 623,516 622,518 621,518 627,532 627,542 632,555 630,574 634,592 627,612 623,616 620,614 618,625 623,626 626,631 631,633 645,634 665,623 671,617 688,614 695,615 695,616 710,614 722,601 743,589 758,587 778,577 803,572 813,579 819,578 823,581 827,581 832,586 829,593 829,596 833,597 835,608 834,617 832,616 831,618 834,623 836,622 837,624 838,619 847,608 858,601 870,584 869,592 866,600 858,610 852,622 849,622 845,627 854,626 864,609 864,623 856,633 860,633 869,629 868,633 865,632 868,645 862,660 864,671 868,674 870,679 874,677 880,679 888,687 904,677 902,676 909,672 909,675 903,679 904,682 912,678 908,683 911,686 911,690 913,689 913,694 916,689 915,690 915,687 922,686 938,673 955,671 962,667 978,636 991,620 1007,593 1027,570 1038,551 1062,496 1063,467 1069,443 1066,422 1063,419 1061,411 1055,406 1052,401 1053,382 1051,385 1047,379 1045,386 1043,384 1042,385 1041,370 1034,354 1037,351 1036,348 1025,342 1022,337 1019,338 1011,333 1011,326 1008,322 1009,310 1007,299 1006,299 1002,292 1001,267 991,258 986,264 983,263 979,236 975,232ZM781,106 778,105 781,99 778,92 779,87 776,93 775,104 778,107 782,122 787,126 792,127 785,120 783,113 783,110 794,110 786,106 789,98 788,92 783,97ZM11,-635 15,-638 13,-641 9,-637ZM-2,-629 2,-631 -3,-633ZM-264,-682 -259,-685 -263,-687 -263,-691 -269,-690 -268,-684ZM1154,83 1153,88 1156,93 1167,88 1166,85 1161,82 1156,85ZM644,55 654,38 655,28 663,17 658,7 658,19 644,50ZM690,-12 680,-11 683,-9 686,7 693,-2 695,-9 694,-13 692,-10ZM703,19 705,16 701,9 701,-5 697,-6 695,-3 697,7 693,13 696,17ZM709,-17 706,-18 709,-11 712,-13 714,-11 716,-3 719,-3 717,-7 720,-5 720,-7 716,-12 714,-18 712,-19ZM710,-36 701,-31 702,-29 711,-25 712,-21 716,-18 722,-19 717,-25 715,-33ZM666,-27 658,-23 672,-12 673,-19 671,-25ZM1105,61 1103,57 1098,55 1093,48 1088,47 1090,56 1096,60 1099,66 1103,66ZM1067,49 1067,39 1065,36 1052,28 1036,25 1036,29 1040,28 1056,32 1062,39 1064,47ZM917,192 923,177 920,174 913,180 909,194ZM811,149 794,156 791,162 792,166 794,160 799,163 802,158 809,158 813,155 825,158 825,154 821,149ZM780,165 771,169 773,174 779,176 785,171 784,167ZM742,257 744,252 743,249 737,258 733,257 727,261 717,259 709,264 708,268 710,269 722,267ZM711,276 702,279 699,282 707,283 717,287 721,283ZM690,267 688,265 684,267 685,269 690,271 687,274 682,271 678,271 674,275 674,281 677,281 692,272 693,274 700,269 698,265 696,267 694,266ZM672,280 673,272 669,272 663,281ZM661,276 655,273 647,277 654,280 655,284ZM549,227 542,217 540,220 539,218 537,219 534,225 542,225 545,233 553,234 554,227ZM-214,-430 -219,-431 -219,-427 -221,-425 -211,-427ZM-90,-633 -94,-633 -95,-626 -100,-623 -95,-622 -97,-619 -88,-621 -91,-625 -89,-627 -91,-629ZM8,-637 3,-637 2,-633 6,-632ZM-23,-638 -24,-637 -29,-637 -27,-634 -23,-637 -21,-636ZM-17,-638 -20,-634 -26,-633 -25,-631 -23,-630 -21,-632 -14,-636ZM-36,-509 -41,-513 -44,-510 -44,-505 -39,-505ZM9,-515 3,-521 0,-520 5,-513 9,-513ZM43,-553 48,-555 45,-558 42,-556ZM77,-641 77,-644 71,-643 73,-641ZM168,-625 163,-624 164,-621 169,-621ZM219,-691 215,-694 214,-692ZM-307,-177 -311,-179 -313,-178 -313,-175 -306,-172 -304,-168 -292,-166 -289,-169 -295,-168 -294,-171 -306,-174ZM-301,-217 -306,-217 -295,-203 -296,-211ZM-217,-155 -225,-154 -231,-155 -232,-153 -237,-153 -237,-150 -232,-146 -222,-149 -222,-152ZM-238,-431 -241,-432 -245,-430 -249,-424 -242,-427ZM-298,-420 -285,-431 -287,-433 -292,-430 -291,-433 -297,-433ZM-299,-432 -304,-434 -306,-430 -302,-427ZM-456,-297 -454,-299 -463,-298 -459,-292 -454,-294ZM1054,47 1051,47 1054,59 1051,62 1048,73 1040,79 1038,71 1037,82 1021,90 1022,95 1031,96 1033,94 1037,96 1046,90 1053,79 1055,71 1060,66 1058,60 1061,53 1060,44 1056,44ZM793,238 789,238 769,249 753,267 753,277 756,277 762,272 772,257 784,248ZM890,725 883,720 880,725ZM78,-656 70,-658 68,-652 70,-652 70,-646 76,-645 81,-651ZM83,-650 78,-647 79,-639 86,-637 97,-640 92,-644 90,-650 85,-650 86,-647ZM103,-644 98,-649 99,-648 97,-648 104,-632 112,-643 111,-645 103,-649ZM197,-699 187,-697 188,-694 197,-688 205,-688 208,-690 204,-693 207,-694 206,-700 209,-700 207,-703 197,-703 197,-705 205,-703 207,-706 201,-711 190,-703ZM221,-696 220,-693 226,-686 225,-690 231,-697 226,-698ZM208,-725 207,-719 204,-719 204,-714 201,-714 206,-712 213,-719 212,-724ZM734,1 725,-1 728,8 725,10 725,12 722,12 722,18 718,19 718,25 714,29 713,24 708,22 705,32 698,38 699,52 701,51 703,38 706,40 708,37 712,39 712,34 714,33 721,36 720,43 725,51 734,52 736,48 738,54 740,52 740,44 736,39 737,30 738,29 745,40 744,33 746,26 741,14 739,11 736,10 737,5ZM641,-90 637,-86 639,-75 646,-56 644,-54 640,-55 649,-39 654,-36 656,-37 654,-42 658,-41 657,-33 659,-29 661,-31 667,-30 670,-36 681,-31 677,-39 678,-40 686,-37 689,-32 696,-34 696,-31 699,-30 697,-36 693,-36 689,-41 690,-45 685,-45 684,-40 680,-45 677,-45 673,-41 674,-38 669,-39 660,-51 659,-60 663,-66 662,-79 656,-84 653,-94 650,-90ZM846,101 839,99 833,101 823,113 821,123 832,120 834,126 838,128 855,118 854,127 848,127 844,134 838,135 835,138 845,141 849,152 854,147 854,139 857,132 856,139 860,143 870,140 868,143 875,146 884,144 899,143 909,147 909,151 912,149 911,152 913,152 915,159 920,165 918,167 921,169 924,168 920,171 924,175 924,186 927,180 928,183 934,179 936,175 935,180 950,191 962,185 967,185 974,176 974,172 970,169 963,171 960,169 964,170 975,162 974,159 979,156 974,150 980,152 984,147 988,146 990,148 1002,147 1010,158 1014,158 1015,164 1025,171 1047,166 1050,168 1054,168 1057,164 1055,161 1059,157 1048,159 1046,156 1049,152 1040,153 1039,146 1032,149 1025,136 1013,129 1009,121 1018,113 1017,107 1014,105 992,105 991,95 985,90 982,91 974,87 969,89 962,86 951,88 935,87 930,89 928,87 919,91 896,88 889,98 889,102 882,108 875,128 871,130 868,129 867,125 866,126 864,121 863,126 858,120 856,112 857,106 853,99ZM745,126 751,109 749,107 737,124 726,128 722,128 712,130 706,129 702,137 698,137 694,153 697,163 695,161 694,165 694,179 692,187 689,191 691,200 693,201 698,199 701,206 699,224 702,227 712,224 710,218 709,198 706,189 710,184 714,183 714,194 723,199 724,208 729,208 729,203 738,199 737,194 735,195 729,190 730,184 729,181 716,171 719,170 725,163 731,151 737,151 737,147 733,146 721,155 716,156 713,164 707,166 698,156 700,144 702,142 729,132 732,133 738,132ZM568,270 560,268 558,271 549,271 546,278 541,284 551,283 555,284 555,288 572,289 587,285 613,287 627,285 633,282 649,284 646,280 646,272 642,271 630,274 627,274 624,266 608,267 604,265 600,272 581,275 575,269ZM427,160 417,158 412,159 412,162 418,169 428,177 435,178 443,185 445,191 455,195 464,211 470,214 478,223 486,239 495,248 532,274 532,269 538,271 541,268 545,270 544,243 546,236 538,229 533,230 530,233 531,227 527,224 524,215 517,215 513,212 513,207 516,203 515,201 511,199 506,203 502,205 507,201 506,198 499,197 494,191 488,190 482,184 480,185 481,188 477,186 466,176 449,169 448,165 439,158ZM645,77 644,74 638,95 634,99 636,101 635,105 631,107 630,106 621,115 621,119 613,136 598,147 598,151 595,152 595,163 597,165 581,164 578,162 573,170 572,179 574,185 578,188 577,194 580,196 579,199 584,199 588,202 593,222 601,220 601,222 610,217 612,225 617,221 622,219 625,214 629,217 632,215 633,218 640,213 640,216 642,214 645,224 659,213 661,205 660,203 662,202 661,198 663,197 663,194 660,192 662,189 659,188 664,180 663,177 665,178 672,170 669,157 673,147 672,145 679,146 684,142 668,133 671,128 664,120 661,120 660,117 656,115 664,112 660,107 661,104 665,104 670,100 665,95 666,93 675,88 675,84 664,82 660,85 661,83 660,81 655,85 656,78 650,76 649,73ZM29,-587 31,-593 27,-596 18,-588 9,-586 8,-584 1,-581 -3,-575 -9,-573 -6,-571 -10,-568 -8,-566 -16,-558 -15,-554 -5,-554 -4,-559 -2,-558 1,-563 0,-566 4,-567 10,-575ZM-7,-552 -19,-552 -19,-549 -22,-548 -22,-543 -26,-540 -27,-535 -26,-533 -20,-534 -17,-529 -21,-526 -5,-523 -3,-524 -8,-528 -12,-538 -11,-545ZM472,-588 472,-585 478,-584 482,-580 481,-578 482,-575 494,-566 500,-562 508,-561 535,-539 545,-535 561,-519 568,-516 562,-526 566,-530 573,-526 569,-530 565,-533 563,-531 550,-535 535,-550 537,-557 547,-556 503,-572 491,-581ZM596,-512 572,-511 572,-509 583,-501 594,-488 594,-485 590,-481 594,-478 594,-472 608,-461 607,-469 609,-472 600,-471 598,-475 603,-476 604,-484 617,-489 610,-502 613,-510 612,-520 611,-516 606,-517 600,-525 602,-517ZM615,-471 611,-468 613,-465 615,-464 616,-467 619,-463 618,-460 613,-463 612,-461 622,-444 624,-445 627,-444 633,-435 638,-424 641,-407 639,-395 633,-397 632,-404 631,-399 636,-391 638,-381 641,-374 638,-369 635,-371 630,-360 623,-354 622,-332 620,-330 622,-325 627,-330 632,-331 629,-337 635,-342 641,-357 647,-360 648,-355 651,-352 657,-349 659,-350 657,-362 659,-367 654,-369 652,-374 655,-371 658,-375 658,-371 665,-379 663,-388 665,-389 669,-384 665,-394 669,-395 665,-402 667,-403 668,-398 672,-394 672,-401 670,-405 670,-410 663,-413 657,-425 646,-435 646,-442 638,-455 628,-462 622,-464ZM645,-351 640,-348 638,-338 635,-339 637,-332 635,-325 637,-328 644,-322 646,-323 644,-333 645,-337 651,-337 650,-347ZM627,-322 621,-323 619,-308 625,-306 621,-307 625,-302 626,-306 629,-307 624,-312 629,-310 631,-308 632,-299 637,-295 637,-291 642,-292 639,-296 640,-299 644,-290 645,-296 644,-297 646,-299 639,-319 635,-323 632,-321 631,-325ZM622,-129 620,-147 616,-165 614,-171 610,-172 606,-167 606,-146 612,-135ZM540,-57 534,-61 534,-59 522,-53 518,-44 521,-35 530,-34 535,-39ZM238,138 243,142 240,141 238,159 237,157 240,172 243,180 248,181 260,174 262,164 255,152 247,142 241,138ZM-98,406 -107,395 -112,399 -110,403 -112,408 -118,413 -121,412 -121,415 -123,420 -121,423 -123,423 -127,427 -127,424 -128,424 -131,432 -133,429 -138,432 -139,437 -142,435 -161,439 -162,445 -167,452 -166,462 -161,475 -161,481 -168,495 -171,496 -174,508 -168,521 -168,530 -164,538 -151,544 -133,540 -128,536 -105,465 -104,453 -100,448 -101,433 -99,433 -95,439 -93,435 -92,430ZM-78,-646 -80,-653 -83,-650 -85,-652 -84,-650 -87,-649 -83,-645 -86,-644 -81,-639 -82,-638 -76,-637 -69,-640 -68,-643 -72,-647 -75,-647 -73,-650ZM-88,-649 -89,-653 -98,-643 -94,-652 -99,-649 -100,-653 -95,-654 -99,-654 -101,-657 -103,-655 -106,-651 -103,-651 -106,-648 -107,-649 -110,-640 -106,-640 -103,-643 -101,-642 -104,-639 -99,-639 -101,-636 -111,-638 -113,-635 -105,-632 -115,-633 -117,-620 -94,-635 -89,-635 -88,-639 -91,-643 -89,-646 -92,-645ZM-402,-277 -401,-288 -409,-286 -411,-288 -415,-275 -420,-269 -419,-265 -417,-264 -415,-266 -411,-264ZM-394,-296 -390,-306 -392,-303 -400,-302 -403,-293 -401,-289ZM-368,-232 -384,-235 -387,-239 -391,-239 -391,-241 -396,-238 -384,-220 -379,-217 -376,-220 -376,-225ZM-1175,-122 -1165,-135 -1171,-145 -1175,-148ZM-343,-510 -343,-512 -351,-518 -354,-515 -357,-515 -358,-513 -360,-514 -363,-513 -370,-506 -374,-506 -373,-503 -369,-503 -385,-492 -377,-497 -373,-497 -377,-495 -373,-496 -374,-493 -376,-493 -378,-489 -386,-487 -387,-483 -385,-484 -382,-479 -376,-477 -382,-476 -384,-470 -382,-469 -389,-464 -389,-460 -389,-463 -391,-461 -394,-465 -398,-465 -403,-464 -399,-463 -402,-458 -406,-457 -413,-458 -415,-456 -415,-454 -411,-453 -410,-451 -412,-450 -408,-444 -401,-444 -409,-442 -415,-446 -433,-442 -430,-440 -422,-439 -420,-435 -416,-438 -413,-437 -408,-431 -402,-431 -394,-423 -384,-422 -383,-424 -388,-429 -384,-428 -384,-430 -376,-431 -370,-437 -372,-441 -377,-443 -378,-445 -373,-448 -375,-455 -372,-451 -368,-457 -369,-467 -364,-477 -364,-485 -367,-486 -369,-489 -369,-491 -367,-488 -362,-488 -364,-491 -359,-490 -347,-495 -346,-498 -357,-506 -352,-508ZM-394,-496 -391,-497 -392,-499 -396,-497 -397,-497 -394,-500 -398,-502 -405,-500 -402,-497 -408,-495 -415,-502 -418,-498 -417,-496 -423,-495 -420,-487 -431,-486 -424,-482 -430,-485 -432,-485 -433,-483 -436,-485 -435,-482 -440,-482 -436,-479 -441,-479 -437,-476 -441,-476 -435,-472 -431,-471 -430,-473 -429,-471 -420,-469 -416,-466 -409,-471 -400,-483 -394,-482 -392,-485 -391,-483 -390,-485 -392,-486 -390,-487 -388,-493ZM-303,-620 -301,-625 -305,-624 -307,-626 -310,-626 -310,-631 -314,-627 -311,-633 -313,-634 -317,-633 -314,-638 -321,-636 -321,-637 -327,-637 -322,-641 -318,-642 -314,-649 -315,-651 -321,-646 -319,-652 -324,-651 -325,-648 -326,-652 -328,-650 -330,-652 -330,-649 -326,-646 -326,-641 -330,-642 -329,-639 -331,-638 -337,-646 -338,-645 -335,-639 -338,-636 -335,-635 -340,-635 -338,-633 -338,-632 -344,-633 -344,-636 -348,-634 -343,-628 -344,-625 -343,-624 -346,-622 -344,-614 -323,-605 -312,-605 -306,-608 -308,-612 -305,-613 -306,-614 -303,-616 -303,-618 -299,-618ZM-336,-281 -335,-279 -333,-278 -333,-279ZM-331,-280 -336,-284 -337,-284 -335,-282ZM-219,-40 -215,-37 -218,-41ZM-11,-630 -11,-632 -14,-631 -13,-630ZM-3,-631 -5,-631 -6,-629 -3,-628ZM-43,122 -53,120 -56,122 -51,125ZM3,37 6,34 5,32 2,36ZM-22,-37 -26,-38 -31,-34 -24,-35ZM-173,69 -175,65 -176,64 -177,66ZM-193,78 -198,74 -198,77ZM-78,-28 -78,-32 -79,-32 -79,-29ZM-98,-71 -97,-73 -99,-75 -100,-73ZM1153,68 1152,64 1147,62 1138,59 1135,59 1141,65ZM1124,62 1120,61 1117,57 1111,56 1111,59 1120,65 1124,64ZM696,67 692,67 691,70ZM631,268 642,263 640,261 628,265 626,268ZM827,-20 827,-22 826,-25 826,-21ZM890,-170 889,-175 888,-176 888,-171ZM1169,128 1167,127 1162,125 1162,127ZM1161,58 1160,60 1164,70 1172,79 1168,67 1165,66 1165,62ZM1175,91 1173,91 1173,94 1175,93ZM1157,75 1157,77 1160,77 1160,76ZM1129,78 1126,74 1124,83 1127,79 1131,84ZM1134,86 1134,81 1133,81 1132,85ZM1125,87 1126,88 1126,84ZM1117,79 1118,74 1115,73 1115,76ZM1123,79 1122,76 1121,75 1120,79ZM1104,70 1106,68 1104,68ZM908,312 907,311 907,310 906,312ZM856,260 856,258 855,255 854,256ZM1010,320 1008,321 1010,325 1011,323ZM931,321 937,315 936,313 932,316ZM903,283 903,281 899,290 906,290 906,288 904,287 905,282ZM900,246 902,242 903,239ZM833,275 829,269 827,276ZM833,268 830,266 832,272 837,275 844,266 840,263ZM621,516 621,514 620,509 619,513ZM881,710 884,707 886,701 882,706ZM921,717 917,718 918,719 920,720ZM923,706 920,708 919,716 924,711ZM850,635 850,633 848,633 838,638 839,640 846,641 854,637 853,635ZM1066,469 1068,464 1066,466ZM1069,439 1075,425 1075,419 1069,436ZM1056,401 1054,402 1055,406ZM664,17 666,15 664,14ZM661,-7 658,-7 660,-3 663,-5ZM661,1 661,-2 659,-3ZM692,5 693,1 693,0 691,2ZM704,13 707,-2 704,-14 703,6ZM716,3 715,0 712,-1 708,6 712,8ZM686,83 685,81 682,86ZM702,58 704,55 701,54 698,57ZM730,-5 732,-5 730,-8ZM726,-4 724,-8 724,-11 723,-6ZM673,-32 673,-29 675,-28 675,-32ZM680,-14 679,-21 679,-22 678,-17ZM685,-19 684,-22 683,-21ZM691,-28 686,-32 685,-31ZM696,-25 690,-26 692,-17 694,-23 702,-20ZM695,-43 696,-48 693,-50 693,-44ZM668,-51 666,-50 668,-46 669,-47ZM1018,98 1018,94 1015,94 1015,96ZM1008,97 1008,93 1007,93 1006,95ZM999,39 991,43 990,48 997,43ZM1087,48 1087,43 1086,40 1085,43ZM1021,16 1020,14 1019,14 1019,16ZM1033,29 1032,26 1030,26 1027,30 1030,31ZM1061,152 1061,151 1057,148 1060,154 1063,154 1063,150ZM1052,147 1051,143 1050,143 1049,146ZM1054,143 1053,149 1058,148 1058,144ZM1059,129 1059,126 1058,124 1057,126ZM1080,124 1075,126 1077,127 1080,127ZM1099,159 1097,158 1096,161ZM1093,165 1088,164 1087,164 1088,167 1091,167ZM976,169 974,168 971,168 975,170ZM867,90 870,91 871,90 874,94 879,91 872,88ZM870,103 879,103 886,98 878,100ZM923,188 922,186 920,189 920,190ZM815,130 811,132 809,135 815,135 816,133ZM821,121 821,116 819,116 817,118 819,121ZM819,114 814,117 813,118 818,116ZM815,104 811,107 810,109 814,110 815,108 816,110 817,108 814,106 818,108 822,105 821,103ZM782,88 785,83 784,78 781,84ZM777,128 778,124 777,124ZM779,131 778,129 778,131ZM781,123 778,125 779,127 781,130 785,130 785,128 782,127ZM791,139 784,137 782,142 784,143ZM872,167 870,164 866,170 868,171 867,175 870,178 873,176ZM871,179 866,177 867,186 869,188ZM852,180 854,173 854,169ZM850,180 850,176 849,175ZM796,168 797,164 793,169ZM741,200 740,198 738,202 737,217 743,210 740,208ZM736,211 737,206 736,202 733,206 733,214ZM730,216 729,212 728,211 727,214ZM740,196 741,192 738,193ZM769,159 768,153 767,153 766,155ZM771,149 762,153 761,154ZM760,155 750,155 750,160ZM735,154 732,155 733,161 735,156 736,160 736,157 739,156 738,154 736,156ZM759,68 760,64 758,61ZM750,81 748,78 747,78 748,81ZM714,235 714,228 713,226ZM844,202 843,200 841,201ZM832,223 834,221 836,219 835,219ZM838,216 841,209 840,202 835,212 836,217ZM820,223 821,219 818,220ZM799,231 801,233 802,231ZM787,229 777,232 776,237 783,234ZM746,288 751,283 750,281 744,286ZM762,244 760,248 768,244 767,243ZM757,251 758,246 755,250ZM755,248 749,250 747,254 751,253ZM748,252 747,250 745,253ZM703,269 705,266 704,265ZM663,108 664,105 661,105ZM661,218 663,214 662,207 659,213ZM582,203 585,200 582,200ZM560,146 561,142 559,139 556,143 559,144 558,146ZM490,184 487,186 488,189 490,188ZM500,196 499,193 497,191 498,195ZM507,197 506,196 500,194 501,197ZM508,195 506,193 503,193 503,194ZM519,189 516,191 518,191ZM523,187 521,188 520,190 522,189 524,192ZM530,204 525,202 524,204ZM525,206 522,208 524,210 526,207ZM516,208 514,207 513,209 515,209ZM569,232 570,225 564,225 564,233 566,231ZM443,202 439,203 448,212 449,207ZM505,275 506,273 503,273ZM483,253 482,249 479,247ZM477,247 479,245 477,244ZM475,242 473,239 471,239 472,242ZM466,237 467,235 463,228 460,228 459,231 462,236ZM455,224 458,220 455,217ZM431,194 424,189 422,190 423,192ZM-211,-432 -211,-435 -215,-435 -214,-431ZM-70,-628 -72,-630 -74,-629ZM-16,-627 -17,-629 -19,-628 -18,-627ZM-1,-644 -6,-642 -5,-641 -1,-640 0,-643ZM-8,-640 -8,-636 -2,-636 -4,-638ZM0,-639 -2,-639 0,-636 1,-637ZM-113,-642 -109,-650 -112,-645ZM-22,-528 -22,-532 -25,-532ZM60,-554 60,-556 57,-556 58,-555ZM70,-549 75,-553 71,-553ZM78,-556 77,-558 75,-560 74,-557ZM92,-588 90,-586 92,-586ZM75,-585 74,-588 73,-586ZM110,-612 107,-611 107,-610 111,-611ZM103,-618 103,-621 101,-618ZM41,-628 43,-627 45,-627 44,-628ZM120,-645 118,-646 117,-644ZM195,-684 193,-687 189,-687ZM215,-678 212,-679 209,-678ZM248,-671 246,-672 246,-669ZM557,-641 551,-650 549,-651 553,-642ZM599,-565 597,-573 595,-578ZM601,-547 600,-559 598,-560 599,-554 597,-552 605,-537ZM450,-567 446,-565 449,-561 453,-561ZM448,-560 445,-561 446,-558ZM601,-532 605,-522 608,-520 603,-534ZM638,-178 637,-176 638,-175 638,-176ZM636,-173 634,-174 634,-172ZM657,-226 656,-228 654,-224 656,-215ZM656,-251 656,-255 656,-256 653,-250ZM648,-280 649,-283 647,-283ZM650,-285 650,-288 649,-291ZM616,-298 617,-296 618,-296 618,-298ZM630,-300 630,-302 629,-304 628,-303ZM635,-414 634,-418 631,-420 632,-416ZM647,-354 646,-355 645,-357 645,-352ZM618,-301 618,-303 616,-304 617,-302ZM608,-319 608,-322 606,-323ZM601,-320 599,-322 598,-319ZM596,-316 594,-317 593,-316 595,-314ZM593,-289 598,-293 597,-295 594,-292ZM573,-245 568,-246 566,-245 570,-244ZM584,-229 586,-231 583,-230ZM500,-62 499,-62 499,-60ZM499,78 496,79 499,82 499,80ZM516,187 515,186 513,188 515,188ZM463,138 460,138 461,140ZM442,125 443,121 442,121ZM395,147 396,145 394,143 393,146ZM374,107 374,105 373,103 372,105ZM374,95 375,83 373,79 374,71 372,74 374,87 372,92ZM435,88 433,89 436,91 436,90ZM437,78 435,78 436,81 437,81ZM434,70 432,68 433,72ZM369,11 369,8 366,9 367,10ZM367,1 368,3 369,3 370,2ZM333,-22 334,-24 333,-27ZM331,-21 331,-26 327,-29 329,-23 328,-20ZM-234,-630 -230,-628 -228,-629 -229,-630ZM-274,-172 -271,-173 -269,-177 -274,-175ZM-282,-170 -281,-169 -280,-172ZM-279,-183 -277,-183 -275,-184 -276,-184ZM-290,-189 -289,-191 -290,-192 -292,-191ZM-293,-199 -292,-201 -294,-202ZM-281,-202 -279,-205 -282,-206 -283,-202ZM-275,-213 -276,-214 -280,-213 -276,-212 -278,-211 -275,-209ZM-280,-223 -283,-224 -284,-222 -282,-221ZM-653,-332 -654,-329 -650,-328 -651,-330ZM-689,-274 -680,-277 -688,-279ZM-661,-266 -657,-265 -655,-268 -659,-267ZM-671,-261 -666,-259 -662,-264ZM-774,9 -774,6 -778,5ZM-678,-267 -680,-269 -682,-268 -683,-265 -680,-264ZM-840,-198 -837,-199 -838,-201 -840,-201ZM-701,-279 -699,-280 -702,-281ZM-826,-172 -827,-170 -826,-169 -824,-170ZM-848,-165 -846,-167 -848,-167ZM-694,-287 -691,-289 -691,-292 -693,-291ZM-833,-186 -835,-189 -836,-186ZM-838,-160 -838,-162 -839,-166 -841,-161ZM-162,393 -165,393 -161,396 -161,394ZM-154,403 -153,401 -155,399 -155,402ZM-173,390 -174,384 -175,384 -176,388ZM-218,342 -215,342 -214,339ZM-219,325 -219,322 -221,317 -222,322ZM-9,490 -7,487 -9,485 -13,489ZM-30,499 -32,495 -36,495 -35,499ZM-214,308 -216,308 -216,314 -214,312ZM-558,145 -562,150 -560,152 -556,148ZM-588,184 -586,182 -588,180 -590,182ZM-1166,364 -1168,362 -1169,364 -1168,365ZM-430,-199 -428,-199 -430,-201ZM-391,-475 -387,-478 -392,-476ZM-381,-490 -379,-493 -379,-494 -382,-492ZM-376,-501 -374,-503 -375,-506 -378,-503ZM-381,-499 -384,-500 -385,-497 -383,-497ZM-317,-521 -321,-520 -320,-518 -323,-515 -317,-519ZM-395,-466 -397,-469 -399,-466ZM-339,-512 -338,-516 -340,-515ZM-321,-556 -322,-558 -324,-554 -323,-556ZM-367,-519 -357,-523 -363,-523ZM-368,-512 -365,-516 -369,-515 -370,-508 -366,-509ZM-369,-519 -370,-520 -371,-520 -370,-518ZM-217,-453 -220,-454 -221,-452ZM-262,-422 -252,-431 -261,-425ZM-278,-413 -277,-414 -278,-417 -280,-415ZM-290,-410 -289,-412 -290,-415 -294,-411ZM-293,-420 -294,-422 -296,-421 -296,-420ZM-299,-419 -302,-424 -303,-423ZM-305,-424 -302,-426 -301,-427 -305,-425ZM-402,-428 -403,-430 -405,-430 -404,-428ZM-383,-301 -386,-301 -386,-300 -384,-299ZM-447,-292 -446,-295 -449,-297 -449,-295ZM-476,-296 -472,-295 -472,-297ZM-656,-462 -655,-463 -657,-465 -657,-464ZM-661,-466 -661,-468 -661,-472 -662,-469ZM-664,-468 -664,-471 -665,-472 -666,-470ZM-656,-439 -658,-445 -659,-443ZM-341,-310 -339,-309 -340,-311ZM-341,-302 -340,-300 -341,-305ZM-343,-306 -342,-309 -342,-312 -343,-309ZM-326,-218 -329,-217 -326,-214 -326,-215ZM-326,-231 -326,-235 -328,-236 -328,-232ZM-1116,183 -1114,182 -1114,180ZM-1173,-158 -1174,-161 -1175,-162 -1175,-156ZM-1165,-196 -1164,-200 -1165,-202 -1167,-197ZM-1173,-149 -1172,-152 -1175,-154 -1175,-150ZM-1175,-166 -1173,-169 -1175,-170ZM709,-19 707,-21 705,-20 707,-19ZM682,270 683,268 683,267 681,268ZM56,-481 56,-483 53,-483 54,-481ZM-1165,-187 -1168,-196 -1167,-204 -1155,-249 -1155,-253 -1158,-250 -1155,-262 -1159,-259 -1156,-266 -1156,-270 -1157,-270 -1155,-273 -1155,-288 -1159,-306 -1165,-302 -1160,-309 -1164,-324 -1170,-177 -1168,-178ZM-1175,-174 -1175,-115 -1174,-111 -1172,-117 -1170,-177ZM-1175,367 -1171,366 -1172,361 -1164,360 -1162,363 -1165,363 -1164,364 -1157,364 -1157,358 -1154,364 -1144,367 -1144,359 -1142,355 -1135,351 -1136,335 -1126,306 -1126,280 -1121,271 -1121,261 -1118,236 -1120,191 -1115,180 -1116,177 -1114,175 -1112,182 -1109,182 -1102,171 -1097,157 -1098,160 -1095,154 -1086,148 -1078,137 -1077,138 -1071,132 -1063,113 -1061,96 -1062,59 -1073,50 -1079,43 -1087,13 -1099,-14 -1104,-19 -1114,-25 -1117,-31 -1121,-33 -1130,-51 -1132,-49 -1137,-51 -1141,-49 -1138,-55 -1139,-56 -1144,-49 -1148,-47 -1143,-57 -1140,-59 -1139,-63 -1143,-62 -1143,-64 -1140,-66 -1139,-73 -1141,-73 -1142,-82 -1146,-80 -1145,-88 -1157,-118 -1159,-119 -1159,-117 -1160,-120 -1165,-124 -1172,-117 -1175,-41ZM-138,-554 -144,-555 -144,-554 -142,-552ZM-139,-551 -141,-551 -142,-549 -140,-550ZM-190,-547 -194,-548 -195,-546ZM-167,-553 -171,-551 -173,-548 -169,-548 -166,-551ZM-157,-553 -157,-556 -165,-551 -159,-551ZM-181,-546 -178,-551 -175,-553 -182,-548 -190,-546 -182,-544 -178,-545 -177,-548ZM-183,-548 -181,-552 -186,-550ZM-110,-712 -109,-713 -107,-714 -109,-714ZM-136,-702 -133,-703 -133,-704 -138,-705ZM-161,-697 -159,-697 -155,-699 -157,-699ZM-186,-687 -178,-690 -178,-691 -182,-690ZM-194,-682 -196,-684 -200,-682 -198,-679ZM-107,-722 -101,-719 -97,-725 -108,-725ZM-351,-725 -352,-722 -348,-720 -345,-724 -342,-715 -338,-717 -339,-715 -334,-714 -332,-717 -333,-712 -343,-713 -342,-711 -339,-710 -340,-708 -337,-708 -339,-707 -335,-704 -331,-707 -333,-703 -326,-700 -312,-699 -307,-696 -301,-699 -305,-692 -302,-692 -300,-686 -292,-677 -277,-673 -276,-671 -274,-672 -268,-668 -268,-681 -272,-686 -275,-686 -274,-687 -268,-685 -271,-694 -266,-692 -263,-694 -262,-688 -257,-686 -254,-687 -254,-692 -253,-692 -252,-688 -256,-682 -264,-674 -264,-672 -258,-673 -263,-671 -261,-668 -249,-674 -253,-675 -251,-676 -246,-676 -240,-688 -241,-689 -234,-690 -238,-695 -232,-690 -238,-686 -241,-679 -231,-682 -226,-690 -234,-699 -233,-700 -231,-697 -229,-700 -230,-695 -226,-693 -222,-696 -224,-693 -222,-692 -226,-684 -221,-680 -216,-681 -217,-687 -213,-689 -209,-689 -213,-688 -213,-683 -210,-681 -206,-682 -201,-686 -207,-686 -201,-689 -203,-690 -202,-692 -198,-688 -198,-685 -191,-688 -185,-692 -186,-695 -181,-700 -181,-697 -177,-696 -177,-690 -170,-693 -170,-697 -167,-699 -167,-696 -165,-697 -164,-701 -168,-701 -166,-702 -154,-704 -146,-702 -134,-708 -132,-707 -130,-702 -126,-704 -121,-701 -118,-702 -111,-700 -108,-705 -110,-708 -115,-709 -113,-713 -127,-716 -108,-717 -110,-720 -115,-721 -111,-723 -111,-725ZM-363,-725 -364,-722 -360,-720 -354,-724ZM-380,-724 -380,-722 -371,-720 -365,-721 -364,-725ZM-385,-725 -382,-723 -380,-725ZM-416,-724 -413,-722 -400,-722 -399,-724 -397,-722 -387,-725ZM-424,-724 -425,-722 -423,-721 -417,-725ZM269,-725 269,-720 261,-716 263,-712 259,-715 256,-710 252,-714 247,-710 246,-706 252,-700 253,-696 246,-701 251,-701 246,-704 246,-696 244,-698 244,-703 233,-687 237,-687 239,-680 241,-679 242,-682 244,-679 250,-678 247,-673 252,-670 244,-666 244,-661 242,-658 234,-657 246,-645 239,-644 231,-644 231,-647 228,-647 230,-645 221,-646 220,-646 226,-648 222,-651 220,-649 219,-652 216,-651 214,-654 207,-653 205,-651 207,-649 204,-649 204,-647 198,-646 197,-643 203,-640 204,-637 203,-636 203,-634 197,-629 191,-627 189,-631 179,-624 177,-618 179,-618 183,-612 186,-611 183,-611 172,-620 172,-617 169,-616 167,-618 164,-615 165,-612 168,-614 168,-610 162,-600 162,-596 161,-594 160,-601 162,-608 161,-629 158,-634 151,-635 156,-635 149,-640 150,-637 146,-640 141,-640 133,-635 134,-632 132,-630 130,-635 122,-631 123,-637 116,-636 115,-625 119,-621 121,-621 114,-618 119,-616 121,-614 121,-612 120,-615 116,-615 113,-609 112,-610 110,-608 110,-610 109,-610 103,-606 103,-604 106,-606 98,-598 93,-590 91,-590 93,-588 93,-586 90,-585 90,-583 96,-582 93,-581 92,-580 100,-576 97,-571 101,-568 96,-570 97,-576 78,-566 83,-555 97,-549 98,-543 103,-537 102,-532 100,-533 98,-541 98,-534 97,-536 94,-543 95,-549 90,-548 79,-552 74,-551 72,-548 76,-546 74,-545 71,-546 68,-544 71,-541 83,-537 80,-536 67,-538 66,-548 63,-553 60,-553 63,-546 59,-542 58,-537 66,-529 65,-520 67,-513 72,-513 77,-515 85,-513 88,-507 88,-501 95,-500 90,-499 86,-501 84,-508 79,-513 74,-510 72,-509 72,-505 76,-498 73,-489 67,-479 56,-480 51,-483 59,-484 58,-482 60,-481 63,-484 62,-487 64,-488 68,-497 68,-505 63,-510 58,-532 53,-536 54,-551 41,-552 39,-537 33,-530 34,-527 36,-526 37,-513 37,-515 40,-514 45,-507 48,-507 45,-500 25,-512 11,-515 8,-512 11,-505 7,-502 6,-498 3,-499 3,-505 -6,-500 -13,-500 -16,-496 -23,-497 -20,-499 -21,-504 -17,-505 -20,-505 -27,-502 -26,-500 -27,-499 -29,-501 -45,-495 -45,-493 -49,-492 -51,-486 -57,-484 -63,-492 -60,-495 -54,-496 -56,-503 -67,-507 -64,-502 -69,-491 -67,-487 -71,-477 -74,-482 -78,-484 -93,-477 -92,-467 -96,-466 -108,-475 -111,-471 -110,-467 -106,-465 -106,-462 -110,-460 -120,-470 -120,-481 -116,-487 -121,-492 -119,-493 -124,-503 -119,-501 -119,-498 -115,-493 -97,-483 -89,-484 -82,-489 -81,-499 -98,-520 -106,-524 -108,-522 -109,-522 -107,-525 -111,-527 -111,-529 -107,-529 -110,-533 -113,-530 -117,-534 -120,-533 -119,-536 -122,-539 -116,-537 -112,-539 -118,-546 -123,-541 -121,-545 -122,-546 -119,-548 -121,-550 -126,-545 -129,-545 -125,-550 -136,-544 -129,-550 -132,-554 -143,-546 -143,-551 -149,-552 -149,-547 -150,-549 -154,-550 -156,-546 -160,-545 -155,-551 -161,-547 -158,-551 -164,-549 -164,-547 -166,-550 -168,-547 -179,-544 -176,-541 -182,-543 -184,-538 -183,-543 -191,-541 -192,-540 -189,-540 -191,-535 -192,-538 -196,-537 -193,-534 -199,-536 -202,-535 -202,-533 -206,-534 -209,-530 -205,-528 -212,-529 -212,-527 -220,-524 -220,-522 -217,-522 -219,-521 -226,-522 -227,-520 -244,-515 -243,-512 -234,-514 -235,-511 -241,-509 -244,-511 -244,-514 -247,-514 -246,-515 -249,-517 -251,-514 -254,-514 -255,-510 -257,-515 -264,-514 -258,-511 -261,-510 -266,-514 -269,-513 -267,-512 -270,-513 -270,-514 -275,-514 -277,-511 -271,-506 -279,-512 -280,-507 -282,-507 -284,-505 -278,-500 -276,-501 -275,-498 -271,-500 -272,-497 -277,-496 -277,-499 -285,-504 -288,-500 -285,-498 -290,-498 -290,-493 -292,-494 -296,-490 -286,-494 -281,-492 -292,-490 -290,-488 -297,-489 -300,-485 -291,-485 -297,-482 -296,-480 -298,-480 -300,-482 -303,-478 -300,-468 -294,-466 -280,-469 -279,-471 -277,-468 -269,-474 -273,-468 -270,-465 -271,-465 -276,-458 -280,-436 -283,-432 -284,-434 -285,-427 -288,-423 -281,-419 -278,-424 -273,-425 -266,-422 -257,-430 -247,-443 -246,-443 -249,-447 -244,-445 -234,-446 -231,-448 -235,-449 -227,-451 -227,-462 -230,-465 -225,-474 -218,-479 -218,-482 -213,-482 -212,-485 -212,-484 -207,-487 -192,-489 -185,-493 -185,-498 -180,-502 -173,-506 -170,-503 -163,-501 -162,-496 -164,-491 -169,-491 -188,-480 -193,-480 -198,-476 -202,-464 -209,-454 -204,-449 -207,-446 -203,-446 -203,-444 -205,-442 -188,-441 -181,-443 -183,-441 -171,-440 -171,-436 -166,-433 -166,-428 -170,-432 -176,-430 -177,-431 -180,-428 -192,-435 -206,-434 -209,-425 -204,-423 -211,-412 -217,-411 -219,-421 -225,-422 -234,-413 -242,-395 -246,-397 -241,-400 -239,-403 -244,-398 -250,-398 -256,-394 -260,-395 -260,-400 -258,-399 -261,-402 -289,-404 -291,-407 -292,-404 -289,-402 -290,-400 -292,-408 -294,-413 -296,-415 -307,-413 -309,-416 -306,-419 -312,-424 -309,-425 -310,-431 -306,-435 -297,-440 -292,-440 -294,-444 -284,-454 -295,-452 -299,-454 -304,-452 -301,-450 -297,-452 -299,-448 -301,-449 -304,-448 -305,-451 -313,-441 -312,-437 -316,-427 -320,-426 -319,-415 -320,-420 -323,-422 -327,-417 -327,-420 -329,-419 -328,-422 -330,-423 -333,-425 -335,-421 -336,-424 -345,-427 -352,-426 -364,-419 -366,-416 -366,-414 -370,-417 -367,-413 -371,-416 -384,-418 -393,-411 -403,-413 -405,-411 -404,-409 -408,-410 -413,-415 -412,-419 -415,-421 -421,-409 -429,-414 -430,-419 -441,-423 -442,-422 -440,-419 -442,-420 -442,-418 -445,-418 -445,-414 -437,-405 -436,-402 -438,-401 -435,-398 -434,-396 -437,-398 -439,-394 -440,-389 -438,-384 -443,-378 -442,-374 -444,-368 -444,-376 -461,-358 -466,-358 -475,-367 -482,-371 -489,-380 -497,-385 -499,-391 -513,-392 -518,-381 -523,-377 -528,-368 -552,-349 -550,-346 -546,-348 -545,-348 -549,-346 -551,-346 -553,-344 -549,-342 -549,-341 -550,-342 -562,-328 -554,-321 -546,-318 -546,-311 -545,-312 -544,-311 -547,-309 -548,-302 -546,-298 -540,-300 -532,-299 -516,-289 -507,-293 -499,-291 -492,-298 -484,-299 -485,-304 -483,-310 -466,-317 -466,-319 -462,-320 -453,-317 -441,-319 -436,-330 -432,-333 -424,-333 -413,-319 -394,-320 -386,-323 -378,-313 -382,-301 -381,-293 -378,-290 -375,-278 -372,-273 -368,-271 -367,-265 -365,-263 -366,-262 -363,-261 -363,-256 -359,-251 -360,-238 -369,-230 -366,-227 -360,-231 -357,-235 -352,-235 -350,-240 -353,-246 -347,-252 -340,-247 -338,-241 -336,-245 -338,-251 -349,-267 -345,-270 -353,-274 -356,-279 -358,-286 -356,-297 -361,-308 -359,-314 -356,-316 -355,-322 -343,-320 -343,-318 -346,-318 -347,-310 -341,-313 -339,-312 -340,-303 -338,-298 -341,-298 -338,-288 -332,-284 -329,-276 -332,-279 -333,-280 -324,-268 -320,-259 -328,-244 -325,-239 -325,-229 -322,-225 -319,-224 -323,-223 -322,-217 -311,-214 -306,-209 -309,-207 -317,-214 -324,-211 -322,-204 -324,-201 -322,-196 -320,-199 -319,-192 -315,-195 -313,-190 -312,-203 -309,-199 -306,-200 -308,-206 -304,-206 -301,-201 -300,-202 -299,-208 -308,-218 -303,-219 -303,-222 -302,-219 -301,-219 -303,-231 -301,-236 -298,-236 -297,-228 -295,-227 -296,-231 -292,-226 -293,-231 -289,-227 -291,-232 -291,-236 -279,-235 -274,-231 -272,-228 -267,-227 -274,-222 -260,-229 -248,-226 -246,-228 -252,-234 -254,-245 -250,-247 -246,-254 -242,-254 -234,-269 -234,-267 -229,-267 -226,-276 -221,-277 -214,-283 -207,-284 -206,-282 -204,-288 -204,-281 -200,-280 -202,-279 -208,-281 -205,-279 -207,-278 -203,-274 -194,-273 -194,-271 -205,-267 -198,-262 -200,-256 -197,-253 -183,-258 -176,-256 -173,-260 -182,-261 -184,-266 -184,-271 -181,-273 -183,-270 -176,-275 -148,-277 -148,-274 -155,-273 -155,-271 -161,-272 -157,-265 -161,-264 -165,-258 -169,-257 -171,-260 -173,-257 -159,-244 -152,-234 -141,-223 -139,-215 -143,-209 -154,-205 -161,-208 -170,-208 -182,-215 -185,-215 -187,-220 -193,-221 -195,-226 -208,-228 -218,-227 -228,-222 -245,-228 -247,-225 -241,-221 -249,-222 -251,-221 -249,-219 -268,-224 -275,-220 -277,-215 -270,-214 -272,-212 -271,-207 -274,-206 -272,-202 -276,-202 -277,-206 -279,-202 -272,-196 -275,-193 -273,-187 -276,-185 -267,-183 -274,-181 -262,-178 -261,-173 -257,-171 -250,-170 -247,-176 -242,-175 -230,-163 -222,-163 -211,-168 -206,-164 -199,-167 -198,-165 -203,-160 -205,-141 -209,-138 -223,-113 -229,-108 -245,-108 -248,-111 -249,-109 -252,-112 -250,-114 -248,-112 -250,-115 -257,-117 -278,-112 -298,-125 -312,-129 -313,-135 -327,-142 -327,-147 -339,-155 -355,-151 -359,-147 -359,-138 -362,-135 -367,-132 -373,-133 -381,-144 -398,-156 -398,-169 -413,-181 -421,-184 -429,-192 -429,-197 -432,-197 -431,-199 -434,-201 -434,-207 -420,-215 -420,-227 -411,-233 -411,-235 -418,-234 -417,-240 -420,-240 -420,-243 -437,-245 -440,-249 -444,-250 -447,-253 -459,-253 -462,-258 -469,-263 -480,-265 -491,-270 -525,-269 -532,-274 -531,-278 -535,-278 -544,-284 -546,-292 -544,-295 -550,-297 -570,-283 -588,-284 -598,-280 -611,-271 -616,-263 -619,-255 -628,-250 -647,-245 -661,-249 -674,-239 -684,-239 -699,-224 -713,-220 -726,-208 -733,-205 -744,-191 -741,-193 -741,-178 -748,-170 -746,-170 -749,-169 -749,-163 -754,-147 -772,-123 -782,-117 -787,-117 -784,-113 -784,-102 -782,-102 -784,-101 -784,-92 -774,-87 -784,-91 -787,-95 -791,-84 -788,-82 -792,-83 -792,-81 -788,-76 -790,-74 -787,-70 -788,-68 -778,-65 -784,-65 -784,-63 -780,-60 -784,-61 -785,-57 -785,-54 -782,-54 -784,-50 -782,-51 -780,-47 -781,-39 -775,-30 -777,-25 -773,-13 -775,-13 -776,-10 -773,-9 -777,-8 -776,2 -772,5 -774,10 -767,18 -747,58 -740,68 -733,75 -713,74 -704,76 -706,74 -693,79 -699,77 -693,78 -686,83 -683,81 -682,85 -685,84 -672,94 -645,90 -638,92 -633,89 -610,94 -606,93 -609,94 -599,99 -593,110 -589,112 -592,112 -589,114 -591,115 -591,121 -586,130 -583,129 -584,130 -580,131 -580,129 -577,132 -577,127 -576,132 -573,131 -574,128 -572,131 -561,134 -560,130 -557,133 -558,135 -557,134 -554,136 -554,142 -550,146 -547,145 -546,147 -549,147 -546,158 -549,171 -555,180 -553,181 -554,187 -557,187 -555,191 -550,193 -553,194 -557,189 -559,198 -563,201 -566,199 -563,209 -560,210 -561,212 -558,214 -561,214 -558,224 -553,227 -557,225 -536,257 -532,273 -530,276 -523,276 -532,277 -521,307 -521,311 -525,315 -516,341 -519,356 -526,361 -531,368 -537,393 -540,397 -539,424 -504,484 -501,506 -487,545 -468,568 -458,586 -446,602 -443,612 -447,615 -438,627 -437,634 -437,631 -434,631 -432,635 -419,640 -414,637 -400,636 -393,632 -370,635 -366,633 -360,634 -358,630 -349,630 -337,623 -313,600 -304,582 -294,574 -292,569 -289,553 -289,545 -290,547 -293,543 -291,539 -285,535 -267,529 -262,523 -261,520 -263,520 -263,502 -263,501 -265,504 -266,495 -273,481 -274,472 -271,474 -260,465 -254,463 -248,454 -242,450 -224,444 -215,439 -216,437 -207,428 -204,421 -204,417 -206,418 -207,400 -209,400 -207,396 -209,381 -207,374 -217,366 -218,357 -221,348 -220,343 -221,337 -218,332 -227,320 -221,305 -218,303 -208,283 -202,281 -200,276 -195,275 -188,266 -171,249 -140,230 -118,209 -84,156 -83,146 -78,145 -80,143 -81,144 -78,129 -83,127 -91,132 -99,134 -121,134 -130,138 -139,137 -148,140 -156,140 -167,126 -174,126 -164,121 -167,112 -174,107 -175,103 -181,98 -186,90 -196,84 -199,79 -200,82 -205,73 -209,48 -220,38 -221,23 -219,12 -222,0 -232,-11 -232,-21 -229,-22 -234,-29 -242,-56 -243,-71 -249,-84 -250,-92 -249,-95 -244,-79 -237,-68 -226,-87 -232,-71 -227,-69 -213,-35 -213,-30 -211,-23 -202,-16 -198,-2 -200,6 -198,16 -194,23 -184,32 -177,52 -171,60 -167,68 -167,76 -169,85 -167,88 -163,114 -157,115 -146,114 -139,109 -126,108 -113,103 -106,103 -98,97 -67,87 -66,81 -62,78 -46,73 -36,72 -31,64 -21,62 -17,54 -6,51 -6,37 -3,33 1,35 14,15 15,12 10,10 4,1 -12,-4 -18,-10 -21,-16 -20,-31 -43,-7 -58,-7 -64,-6 -72,-10 -71,-12 -72,-13 -68,-18 -69,-27 -71,-30 -74,-29 -77,-22 -77,-15 -83,-29 -82,-33 -83,-37 -82,-37 -95,-49 -100,-68 -104,-69 -99,-70 -100,-75 -92,-75 -90,-80 -85,-74 -80,-76 -68,-50 -58,-46 -47,-36 -36,-33 -23,-40 -17,-39 -14,-36 -11,-25 6,-20 20,-19 21,-21 30,-17 51,-19 57,-21 63,-19 81,-23 77,-23 80,-24 84,-17 88,-16 93,-6 99,-6 100,-4 105,-7 102,-3 106,2 115,5 123,0 121,6 112,10 109,9 109,11 121,23 128,26 141,21 143,16 140,13 143,10 142,8 148,8 145,9 145,11 147,11 146,14 152,13 147,17 151,25 149,35 151,40 153,41 151,41 151,43 153,43 152,48 159,72 172,93 180,114 190,126 198,142 201,153 213,161 218,157 222,148 233,146 228,145 227,143 230,134 236,133 235,123 233,122 238,98 235,95 235,94 237,96 233,79 234,71 238,69 242,70 244,63 254,59 254,53 270,36 282,18 279,19 280,17 290,13 295,3 294,-4 302,-10 304,-15 302,-16 302,-18 305,-16 305,-10 310,-11 309,-16 311,-11 312,-13 314,-12 313,-17 317,-13 317,-20 319,-14 322,-23 322,-19 325,-20 324,-17 326,-17 328,-24 326,-28 326,-34 322,-35 325,-36 325,-38 327,-31 331,-27 336,-32 341,-27 346,-14 349,-10 355,-5 354,-8 356,-4 358,-7 360,-1 361,-4 366,-3 365,-2 370,1 369,4 365,3 371,8 371,3 381,21 381,40 385,33 386,40 387,36 389,40 391,40 392,36 394,40 397,34 402,30 399,26 403,29 406,25 405,17 409,20 412,26 416,24 416,31 421,44 424,46 427,56 427,53 433,61 437,78 440,78 438,91 440,98 442,96 440,114 441,120 444,118 455,127 457,127 459,132 467,139 476,164 483,171 484,176 511,189 516,186 516,184 520,185 513,173 508,169 505,148 501,142 479,128 474,129 467,127 463,123 464,120 468,126 463,114 459,111 456,103 450,105 446,93 451,69 448,55 454,51 458,51 459,61 468,58 478,61 486,68 488,74 491,71 494,73 493,77 500,75 510,79 511,97 514,96 517,89 524,83 519,77 526,80 527,79 521,73 527,76 528,72 525,71 528,70 526,69 529,68 529,65 533,67 548,50 549,42 547,33 548,32 549,33 539,9 526,-4 512,-10 500,-17 502,-17 501,-20 492,-25 489,-29 489,-41 493,-47 492,-56 497,-57 501,-66 507,-71 506,-74 510,-72 513,-72 514,-71 518,-74 517,-75 522,-74 521,-67 526,-60 530,-62 531,-65 526,-69 527,-75 529,-74 532,-79 537,-82 539,-87 543,-87 543,-90 546,-89 549,-92 548,-96 550,-95 553,-98 547,-105 548,-108 556,-104 555,-102 559,-102 558,-105 561,-106 561,-109 563,-109 565,-112 569,-113 577,-120 577,-130 580,-133 581,-132 584,-143 581,-144 588,-150 587,-158 590,-160 588,-162 592,-164 588,-171 586,-169 584,-170 587,-171 589,-176 584,-180 585,-182 587,-179 588,-180 589,-192 586,-200 588,-205 592,-207 588,-211 588,-215 585,-216 587,-219 589,-219 586,-224 583,-221 586,-228 576,-229 572,-223 570,-225 568,-222 573,-228 577,-239 576,-240 561,-245 556,-241 558,-245 571,-247 570,-250 557,-253 555,-257 542,-268 530,-269 530,-287 528,-289 531,-288 532,-290 530,-296 535,-306 539,-307 537,-314 530,-310 521,-309 518,-305 518,-297 515,-294 511,-295 506,-302 498,-299 494,-300 490,-308 498,-315 497,-323 501,-333 501,-344 505,-346 504,-348 511,-345 512,-330 513,-328 517,-331 518,-327 515,-323 517,-321 522,-339 529,-351 534,-348 534,-351 539,-351 544,-343 547,-344 545,-340 546,-333 550,-335 550,-333 554,-332 555,-337 559,-337 559,-340 562,-340 571,-333 571,-331 567,-331 567,-327 570,-328 578,-320 580,-310 584,-307 585,-308 584,-305 589,-302 590,-311 593,-308 591,-313 594,-313 592,-316 594,-319 598,-319 596,-322 600,-326 600,-330 596,-339 595,-338 584,-350 566,-359 555,-359 552,-366 555,-375 556,-390 548,-399 547,-406 549,-411 545,-414 548,-416 546,-426 547,-428 548,-425 548,-430 552,-425 559,-429 561,-449 550,-486 532,-525 516,-542 507,-547 494,-564 490,-564 486,-568 481,-567 483,-568 481,-572 464,-570 460,-564 465,-561 468,-557 468,-555 464,-560 466,-554 464,-550 461,-556 458,-555 457,-558 456,-554 460,-552 459,-549 450,-556 447,-551 443,-549 441,-550 436,-573 429,-584 424,-599 419,-605 412,-620 416,-637 420,-638 417,-643 421,-647 421,-652 424,-654 420,-655 421,-657 419,-658 418,-661 423,-666 423,-665 423,-670 428,-673 429,-666 433,-666 432,-673 434,-675 430,-680 433,-683 433,-690 429,-690 427,-686 423,-688 402,-708 398,-714 396,-724 399,-725ZM-56,-263 -49,-260 -46,-261 -42,-260 -42,-252 -45,-246 -42,-243 -56,-244 -60,-239 -56,-235 -65,-236 -66,-233 -62,-231 -59,-220 -48,-214 -50,-205 -47,-197 -46,-206 -39,-207 -31,-194 -35,-192 -35,-191 -39,-190 -47,-195 -49,-186 -48,-184 -47,-181 -47,-183 -43,-182 -42,-178 -45,-179 -46,-175 -41,-174 -40,-172 -39,-148 -56,-146 -65,-148 -74,-156 -83,-160 -82,-176 -81,-175 -79,-178 -76,-188 -69,-188 -76,-194 -89,-216 -91,-221 -88,-230 -90,-226 -90,-233 -95,-238 -89,-245 -87,-250 -86,-249 -77,-251 -77,-254 -71,-258ZM430,-724 451,-703 453,-693 458,-693 467,-684 476,-678 492,-671 547,-657 537,-672 530,-678 521,-681 523,-682 519,-690 521,-692 511,-694 506,-698 501,-704 502,-710 499,-715 488,-715 474,-725Z", "M-116,170 -105,154 -104,134M-116,170 -152,202 -167,202 -176,207 -187,210M-214,-117 -219,-119 -221,-112 -219,-111 -223,-107 -217,-107M-211,-121 -209,-128M-222,-150 -233,-153M176,-146 178,-147 183,-137 189,-135 187,-131 190,-125M170,-141 167,-136 159,-132 155,-133M324,-87 332,-91 337,-102 342,-104 347,-113 355,-112 361,-118 363,-117 363,-113 365,-115 367,-112 365,-107 376,-108M567,-359 567,-354 561,-348 562,-340M-628,-221 -633,-216 -638,-219 -643,-218 -649,-226 -655,-228 -657,-225 -663,-221 -667,-222 -678,-210 -685,-209 -691,-205 -698,-205 -710,-191 -720,-184 -739,-198M-253,196 -255,187 -260,185M324,-87 323,-89 319,-90 317,-88 310,-88M-244,-353 -238,-355 -231,-353 -220,-347 -217,-343 -213,-343 -210,-340 -207,-342 -206,-339 -200,-338 -198,-335 -195,-341 -187,-342M-209,-128 -201,-136 -202,-141 -205,-141M181,-224 180,-230 182,-232 181,-234 184,-236 178,-246 177,-253 172,-254 185,-262 192,-261 192,-264 189,-265 189,-284 204,-284 208,-287 205,-302 211,-306 211,-312 214,-313M-233,-379 -228,-377 -219,-378 -218,-376 -218,-378 -214,-383 -206,-386 -208,-387 -205,-390M402,-414 409,-392 411,-390 415,-389 418,-395 424,-395 424,-400 428,-404 442,-401 447,-397 440,-393 435,-385 433,-385 434,-382 429,-378 431,-371 430,-365 423,-360 421,-349 408,-345 409,-336 417,-331 413,-323 413,-315 407,-307 389,-296 380,-282 376,-281 375,-283 370,-279 356,-278 349,-280 309,-266 294,-280 288,-279 277,-283 256,-279 253,-282 253,-288 248,-298 238,-306 231,-305 221,-309 217,-315M-324,-352 -328,-362 -326,-373 -326,-371 -308,-372 -307,-374 -305,-370M-192,-409 -197,-411 -202,-419 -208,-419M-192,-409 -190,-405 -194,-401 -192,-397 -194,-392M-237,-407 -229,-408 -218,-402 -212,-402 -205,-390M-160,-541 -162,-542 -167,-536 -172,-541 -178,-536 -179,-538 -182,-538 -199,-525 -204,-525 -211,-518 -220,-513 -219,-510 -221,-507 -228,-509 -233,-507 -247,-489 -247,-482 -252,-481 -258,-472 -265,-469 -270,-463 -271,-466 -274,-465M-160,-541 -154,-542 -155,-535 -152,-532 -149,-533 -146,-529 -140,-532 -135,-538 -126,-540 -123,-533 -127,-527M503,76 507,74 508,69 515,65 520,66 514,57 520,55 519,52 530,43 527,30 522,22 523,15M-368,-385 -365,-388 -365,-393M-379,-417 -380,-412 -378,-411 -378,-404 -375,-402 -378,-399 -372,-398 -375,-394 -371,-388M-365,-393 -368,-392 -371,-388M-101,-209 -107,-213 -106,-216 -112,-220 -121,-219 -121,-221 -129,-227 -138,-229 -145,-233 -151,-233M-313,-244 -315,-250 -311,-257M-311,-257 -312,-265M-142,-210 -135,-208 -132,-209 -127,-203M435,-44 438,-40 443,-42 437,-53 438,-56 442,-56M132,-185 134,-187 134,-192 141,-196 140,-198 146,-200 148,-197 153,-198 157,-206 167,-209 169,-213 182,-223 181,-224M-127,-203 -114,-203M181,-224 171,-229 153,-228 140,-225 130,-228 125,-224 126,-218 111,-220 107,-219 105,-213M-315,-435 -316,-432 -310,-428M-458,-165 -449,-168 -447,-176 -444,-178 -430,-182 -427,-190M-114,-203 -109,-198 -111,-195 -107,-191 -111,-188 -103,-183 -104,-176M-118,-186 -109,-183 -107,-176M-294,-304 -287,-303 -275,-314 -266,-316M108,-191 114,-191 125,-199 117,-201 112,-206 110,-201 100,-204 107,-213 105,-213M-287,-344 -285,-342 -282,-343 -282,-338 -280,-337 -277,-338 -268,-335 -263,-329M-394,-497 -405,-495 -405,-490 -400,-489 -401,-485 -399,-483M-287,-344 -286,-349 -291,-354 -290,-356 -295,-359 -295,-357 -298,-357 -299,-361 -297,-364 -299,-364 -303,-371 -305,-370M108,-191 104,-187 99,-190 96,-188 94,-186 94,-182 105,-183 108,-181 113,-184 116,-181 120,-181 132,-185M-326,-235 -324,-233 -322,-237 -319,-237 -313,-244M-292,406 -295,405 -299,400 -295,396 -295,389 -289,387 -292,384 -290,373 -292,370 -287,366 -295,352M-269,-323 -263,-329M-765,22 -753,15 -747,7M-379,129 -378,133 -372,136 -369,141 -369,145 -358,157 -357,164 -350,169 -349,175M-170,132 -166,127M-170,132 -183,131 -182,123 -175,115M-334,290 -334,312 -326,322 -320,336M-175,115 -171,117 -167,113M-324,-352 -324,-349 -320,-347 -315,-350 -304,-340M-143,-160 -139,-162 -127,-160 -126,-156 -122,-158M-320,-324 -316,-324 -312,-329 -313,-332 -308,-330 -306,-333M-388,-346 -383,-343 -375,-346 -375,-337 -369,-343 -365,-338 -363,-341 -361,-340 -359,-343M-359,-343 -363,-348M-122,-158 -122,-164 -126,-167 -123,-171 -125,-183 -122,-183 -119,-187 -118,-185M-233,-379 -233,-382 -236,-385M-320,336 -317,341 -295,352M-335,-421 -341,-415 -343,-416 -343,-412 -347,-409 -353,-410 -355,-406 -360,-403 -361,-400M-732,28 -729,29 -725,24 -726,18 -720,21 -721,15 -719,12 -718,7 -721,5 -719,-2 -716,-3M-399,-321 -395,-325 -399,-330 -395,-334 -396,-338 -391,-340 -391,-345 -388,-346M-127,-527 -130,-527 -129,-525 -132,-519 -130,-511 -137,-505 -139,-491 -141,-490 -145,-483 -144,-473 -149,-470 -145,-458 -150,-453 -176,-439M-115,-532 -117,-530 -119,-532 -127,-527M-33,9 -30,-4 -25,-5 -27,-8 -26,-14 -24,-15 -24,-13 -20,-16M-83,-207 -90,-200 -94,-201 -101,-209M-101,-209 -103,-206 -99,-202 -101,-200 -111,-205 -114,-203M-740,-50 -738,-57 -741,-70 -738,-77 -737,-86M-1175,-237 -1164,-247 -1158,-250M-617,92 -609,59 -606,60 -600,52 -597,50 -596,46 -594,46 -592,38 -594,33 -591,30M-521,261 -524,258 -534,263M-319,-319 -327,-318 -333,-311 -337,-313 -337,-316 -340,-315 -345,-318M-305,-306 -313,-307 -319,-319M-294,-304 -298,-306 -305,-306M-383,441 -372,463 -360,470 -358,475 -354,476 -354,482 -349,488 -337,492 -337,494 -333,497M176,-146 166,-147M-252,-239 -260,-242 -266,-240M483,66 472,46 474,45 479,34 495,28 498,29 500,27M299,-76 298,-74 299,-72 307,-71 314,-74 330,-78 329,-83 324,-85 324,-87M518,188 515,186 512,190M465,136 466,133 475,136 477,143 482,139 485,139 487,133M-361,-400 -361,-395 -365,-393M-478,50 -481,41M-115,-66 -109,-76 -101,-75M290,-80 294,-84 296,-83 299,-76M757,263 760,263 761,259M767,254 767,255 769,254 767,258 769,261M632,107 635,113 633,113 631,107M578,162 579,167 590,174 596,169 604,167 611,158 616,157 624,158 627,155 633,153 636,145 635,141 638,137 637,132 640,129 639,117 641,111 664,105M-359,-343 -356,-340 -353,-341 -346,-339 -346,-334 -338,-328M-338,-328 -342,-326 -341,-325 -343,-323 -344,-318M-338,270 -337,269 -330,272 -328,271 -327,267 -320,268M349,-24 351,-17 348,-17 347,-15 350,-10M-449,-334 -452,-340 -454,-339 -461,-346 -465,-352 -463,-354 -464,-358M-448,-332 -446,-329 -438,-325M147,-162 149,-164 146,-166 144,-175 135,-176 132,-185M147,-162 142,-160 144,-159M-313,-244 -308,-243 -295,-244M-302,-258 -311,-257M-296,-256 -302,-258M-296,-256 -292,-262 -287,-264 -289,-272 -284,-277M-295,-244 -293,-248 -296,-256M-325,-270 -329,-276M-309,-268 -303,-271 -299,-262 -302,-258M-314,-279 -309,-268M-1175,-291 -1170,-300 -1165,-302M-160,-541 -155,-525 -158,-520 -160,-512 -164,-509 -167,-499M-367,-413 -370,-412 -372,-416M-361,-400 -362,-402 -359,-404 -361,-411 -367,-413M-368,-385 -368,-381 -360,-373 -369,-367 -373,-361M-361,-353 -365,-359 -367,-358 -373,-361M-388,-346 -386,-352 -393,-353 -378,-362 -373,-361M-550,-320 -546,-326 -539,-329 -540,-334 -533,-338 -532,-347 -527,-346 -517,-358 -508,-360 -507,-366 -518,-373 -516,-377 -521,-378M-324,-352 -326,-349 -328,-351 -335,-348 -338,-341 -342,-346 -351,-346 -354,-350 -358,-348 -358,-351 -361,-353M-320,-324 -322,-322 -330,-325 -333,-324 -338,-328M-325,-270 -322,-275 -317,-277 -316,-279 -314,-279M-314,-279 -312,-279 -312,-283 -309,-283 -311,-288 -307,-293 -322,-304 -328,-304 -331,-307 -334,-303 -329,-277M-309,-294 -307,-296 -305,-296 -307,-299 -305,-306M-304,-340 -302,-342 -297,-341 -287,-344M-306,-333 -304,-340M-306,-333 -303,-329 -296,-326 -295,-328 -286,-326 -280,-329 -269,-323M-305,-370 -302,-374 -301,-381 -296,-388 -297,-394 -294,-396 -290,-404M-266,-316 -269,-323M-241,-257 -251,-265 -265,-263 -285,-272 -283,-274 -284,-277M-294,-304 -292,-298 -293,-295 -289,-290 -292,-287M-295,-244 -282,-243 -277,-237 -271,-236 -267,-240 -265,-236 -272,-230M-312,-265 -315,-265 -315,-268 -320,-264 -321,-260M-238,-311 -236,-309 -233,-293 -238,-276M-266,-316 -263,-317 -254,-312 -252,-309 -238,-311M-263,-329 -261,-328 -260,-335 -246,-341 -244,-353M-242,-400 -233,-393 -236,-385M-187,-342 -187,-353 -185,-354 -181,-352 -176,-354 -176,-358 -181,-360 -179,-362 -183,-373 -179,-381 -182,-385 -188,-385 -187,-388 -194,-392M-187,-342 -173,-341 -170,-333 -172,-333 -173,-328 -167,-326 -166,-316 -159,-313 -153,-314 -150,-307 -148,-309 -136,-301 -137,-297 -140,-295 -138,-293 -142,-291 -140,-287 -142,-283 -149,-283 -154,-281 -156,-276M-127,-203 -125,-198 -127,-192 -122,-190 -118,-186M217,-315 219,-319 227,-323 229,-330 242,-344 248,-343 256,-345 261,-340 271,-344 281,-345 284,-353 277,-360 278,-374 287,-373 303,-376 309,-368 318,-368 323,-370 329,-377 339,-380 344,-379 349,-381 351,-378 357,-377 372,-383 382,-395 385,-409 395,-409 398,-414 402,-414M402,-414 412,-416 415,-428 412,-431 406,-454 401,-458 397,-456 396,-458 396,-466 407,-481 416,-482 421,-485 426,-485 458,-469 461,-465 466,-465 469,-469 473,-469 475,-472 483,-471 485,-472 499,-464 506,-473 505,-480 508,-489 511,-490 517,-486 518,-479 528,-467 535,-452 535,-450 526,-446 526,-437 542,-424 545,-418 543,-413 546,-412M546,-412 538,-412 541,-406 540,-403 541,-397 536,-392 541,-389 542,-386 534,-382 531,-383 532,-369 529,-359 529,-351M108,-191 103,-192 105,-196 102,-199 97,-194 93,-195 93,-189 88,-188 91,-188 87,-181 81,-181 78,-180 78,-177 85,-174 85,-169 88,-166 84,-154M-203,-156 -201,-155 -196,-158 -194,-164 -188,-161 -180,-163 -171,-159 -158,-162 -144,-162 -143,-160M-217,-107 -226,-87M-214,-117 -217,-107M290,-80 280,-78 275,-80 273,-77 270,-79 269,-76 265,-79 260,-79 260,-82 256,-81 250,-84 248,-87 243,-86 226,-96 220,-95 218,-91 217,-92M376,-108 377,-105 374,-99 378,-95 373,-96 368,-94 361,-83 362,-77 359,-67 361,-65 359,-50 351,-50 353,-42 352,-34 354,-28 353,-25 350,-26 349,-24M429,-26 423,-25 424,-22 420,-20 419,-16 410,-13 411,1 407,3 410,5 412,10 422,18 426,24 429,23 426,28 428,36 424,39 425,41 438,53 440,61 448,75 441,90 442,96M466,-10 467,-14 474,-15 485,-8 489,3 500,10 502,23 500,27M429,-26 431,-28 434,-26 436,-19 443,-21 445,-14 446,3 449,3 456,-8 463,-5 466,-9 466,-10M435,-44 432,-39 433,-34 429,-31 429,-26M376,-108 377,-112 383,-110 387,-103 391,-105 394,-96 397,-85 391,-76 390,-70 393,-64 393,-60 404,-66 404,-63 408,-55 415,-55 414,-44 422,-45 426,-40 431,-41 434,-46 435,-44M442,-56 450,-50 451,-52 453,-51 453,-46 457,-42 463,-42 467,-46 473,-45 471,-42 478,-39 476,-33 471,-31 470,-27 485,-23 486,-20 505,-8 508,-3 510,-4 517,-1 515,3 522,8 523,15M-348,177 -369,170 -375,174 -383,172 -393,174 -399,172 -405,178 -425,170 -429,164 -436,159 -447,166 -449,176M-320,268 -322,274 -318,276 -318,279 -328,290 -334,290M-338,270 -335,274 -334,290M-330,255 -335,259 -336,264 -339,266 -338,270M-260,185 -265,171 -273,160 -283,154 -279,149 -270,149 -269,138M-389,100 -393,98 -401,100 -403,104 -420,114 -435,113 -434,117 -441,122 -451,121 -462,123 -464,119 -471,122 -476,120M-510,178 -529,172 -532,173M-543,247 -538,243 -534,246 -533,242 -537,235 -536,229 -526,231 -526,226 -524,225 -520,232 -515,234 -511,232 -509,237 -504,230 -501,215 -507,209 -506,202 -499,197 -501,190 -512,189 -510,178M-476,120 -475,117 -478,107 -487,90 -484,87 -469,91 -473,82 -470,68 -471,59 -474,52 -478,50M-478,50 -478,59 -474,63 -476,70 -485,73 -490,78 -502,97 -509,101 -517,112 -516,114 -524,120 -530,111 -532,113 -535,110 -540,112 -550,120 -558,133M-591,30 -588,20 -583,16 -580,10 -573,9 -564,11 -557,16 -552,27 -542,26 -534,34 -525,39 -520,35 -515,35 -505,38 -495,45 -489,42 -481,41M-634,90 -639,77 -633,59 -635,53 -631,46 -634,43 -630,34 -633,27 -631,22M-664,31 -667,48 -671,50 -680,64 -679,83 -680,85 -683,85M-690,6 -682,-11 -671,-13 -670,-18 -667,-18 -667,-23 -664,-24 -662,-24 -659,-20 -656,-20 -654,-24 -651,-23 -645,-28 -640,-25 -638,-28 -623,-30 -614,-24M-664,31 -666,31 -668,23 -674,20 -681,21 -684,19 -690,6M-732,28 -732,37 -737,41 -730,48 -730,52 -727,56 -733,75M-732,28 -733,26 -737,30 -740,30 -742,25 -739,13 -741,9 -747,7M-690,6 -698,5 -696,-2 -699,-1 -701,-3 -702,1 -705,0 -706,2 -710,-4 -716,-3M-783,-52 -777,-57 -767,-54 -766,-62 -763,-62 -762,-67M-740,-50 -742,-48 -741,-45 -737,-45 -736,-40 -730,-41 -726,-36 -721,-37 -720,-40 -717,-37 -718,-27 -715,-21 -720,-18 -716,-16 -718,-9 -716,-3M523,15 518,21 512,20 508,25 510,29 502,29 500,27M621,114 629,119 630,114 628,110 631,107M-50,-204 -45,-207 -36,-209 -30,-205 -25,-197 -21,-197M-21,-197 -12,-197 -12,-203 -9,-206 -5,-207 -3,-210 1,-208 -2,-212 1,-213 8,-208 13,-207 15,-203 14,-198 30,-195 35,-183 47,-174 64,-165 72,-163 72,-155M-72,-256 -77,-259 -77,-261 -74,-261 -79,-272 -85,-273 -86,-279 -89,-281 -85,-289 -86,-295 -80,-302 -75,-296 -71,-296 -72,-304 -59,-310 -55,-315 -51,-312 -44,-314 -42,-311 -37,-311 -28,-300 -27,-305 -20,-300 -14,-305 -7,-304 -4,-306 0,-305 8,-299 12,-303 19,-302 22,-304 23,-309 12,-315 18,-320 17,-324 18,-327 26,-328 19,-330 22,-333 18,-334 19,-339 24,-338 45,-343 48,-347 65,-352 65,-354 70,-357 78,-356 82,-358 86,-350 86,-346 93,-348 96,-344 97,-346 101,-345 104,-347 102,-342 103,-340 106,-342 110,-341 116,-349 124,-355 123,-349 134,-343 156,-319 160,-325 163,-325 163,-322 165,-323 167,-321 174,-322 179,-326 184,-325 189,-320 194,-319 197,-315 204,-315 207,-319 207,-317 214,-313M-229,-108 -227,-86M-276,198 -271,194M-187,210 -195,210 -199,206 -210,209 -214,213 -217,213 -230,210 -243,200 -252,198 -253,196M-405,437 -435,438 -456,433 -463,427 -513,420 -523,414 -530,416 -539,415M-383,441 -363,445 -353,433 -343,430 -342,424 -335,421 -325,421M-405,437 -389,437 -383,441M-311,501 -299,489 -298,482 -293,474 -297,462 -294,455 -295,436 -315,427 -324,426 -325,421M-532,276 -521,276 -484,284 -481,288 -479,301 -472,313 -452,315 -449,305 -445,304 -437,305 -437,309 -423,311 -424,337 -419,347 -419,357 -401,359 -399,357M-784,-96 -774,-89 -768,-89 -764,-81 -760,-79 -760,-76 -766,-79 -771,-87 -773,-85 -778,-88 -780,-85 -789,-90M-614,-24 -616,-19 -616,-12 -610,-1 -612,-2 -614,2 -609,10 -603,11 -603,15 -605,16 -603,22M-449,176 -450,174 -454,175 -461,171 -471,171 -478,185M-478,185 -480,192 -483,188 -496,181 -510,178M-476,120 -490,135 -489,138 -490,153 -487,158 -487,163 -478,177 -478,185M-276,198 -282,202 -287,200 -297,203 -301,199 -303,200 -308,198 -312,201M-521,261 -529,265 -529,272 -532,272M-301,542 -301,525 -311,501M-292,406 -327,414 -325,421M-272,379 -276,380 -279,385 -277,399 -269,406 -261,418 -262,431 -267,432 -269,437 -268,443 -270,442 -270,440 -280,428 -277,422 -277,414 -279,411 -287,412 -292,406M-330,255 -324,230 -308,218 -309,216 -314,213 -312,201M-236,88 -236,78 -229,65 -227,57 -223,57 -209,49M-175,115 -190,95 -197,90 -207,89 -209,87 -216,89 -221,83 -225,91 -228,87 -236,88M-192,-409 -188,-411 -186,-422 -179,-428M149,-112 159,-108M-236,-385 -254,-394M-97,-59 -105,-59 -107,-64 -115,-66M-122,-158 -118,-144 -110,-141 -113,-139 -112,-134 -119,-128 -120,-122 -115,-115 -115,-110 -104,-103 -100,-95 -102,-87 -99,-86 -100,-80 -95,-74M26,-134 24,-145 17,-145 8,-155 -1,-157 -9,-160 -11,-163 -27,-161 -33,-155 -40,-154M933,88 941,138 948,190M-458,-165 -460,-164 -461,-151 -470,-125 -478,-118 -477,-98 -466,-90 -465,-79M-762,-67 -776,-75 -781,-75 -792,-80M-740,-50 -751,-55 -756,-60 -756,-62 -762,-67M-622,27 -631,22M-744,-190 -740,-196 -706,-172 -697,-190 -690,-193 -684,-191 -667,-221 -639,-202 -631,-217M-631,-217 -612,-169M-628,-221 -621,-233 -609,-235 -602,-235 -598,-232 -596,-234 -587,-230 -579,-233 -566,-232 -562,-241 -555,-239 -552,-240 -539,-233M-737,-86 -741,-102 -741,-108 -745,-112 -748,-123 -764,-132 -771,-125M-612,-169 -627,-179 -655,-104 -664,-72 -663,-67 -668,-58 -704,-77 -704,-80 -706,-78 -719,-85 -722,-82 -725,-92 -729,-91 -733,-85 -736,-84 -737,-86M-557,-58 -566,-59 -568,-62 -564,-70 -576,-83 -579,-91 -578,-94 -612,-169M-557,-58 -540,-55 -518,-65 -465,-79M-458,-165 -453,-187 -457,-195 -457,-213 -456,-216 -446,-220 -442,-225 -437,-240 -431,-243M-358,4 -426,-64 -437,-63M-342,-22 -347,0 -357,-2 -358,4M-312,-131 -316,-128 -317,-121 -321,-116 -321,-104 -342,-22M-389,100 -387,95 -391,91 -391,78 -396,75 -391,70 -391,64 -386,61 -386,56 -379,51 -378,46 -376,45 -367,47 -358,4M-342,-22 -280,-9 -276,-11 -277,-8 -221,1M-187,210 -198,222 -200,264 -194,274M-170,132 -173,137 -172,141 -160,156 -127,169 -116,170M-320,336 -342,337 -342,340 -348,344 -345,360 -348,372 -340,382 -336,383 -335,381 -332,380 -332,395 -335,393 -341,393 -348,383 -358,378 -362,370 -366,374 -376,372 -383,368 -384,363 -395,364 -395,361 -399,357M-405,437 -420,423 -421,419 -422,380 -399,382 -399,357M-281,257 -279,244 -273,235 -269,233 -266,227 -267,218 -271,210 -271,205 -276,198M-281,257 -239,285 -239,290 -221,305M-532,173 -547,169 -549,167M-532,173 -534,187 -553,182M-383,441 -395,442 -402,447 -407,441 -432,442 -430,486 -441,485 -438,518M-438,519 -432,563 -437,565 -441,569 -453,567 -460,564 -462,559 -466,556 -472,563M-622,27 -625,34 -621,41 -621,54 -628,80 -627,89 -629,90M-167,72 -163,69 -162,61 -159,60 -154,62 -141,63 -124,66 -120,70 -108,57 -99,53 -68,50M-68,50 -57,76M-33,9 -29,17 -36,40 -68,50M-33,9 -60,6 -69,-9M-143,-160 -154,-153 -155,-145 -160,-132 -182,-123M-211,-121 -203,-114 -182,-123M-181,-109 -180,-110 -182,-111 -182,-123M-226,-84 -216,-81 -208,-87 -201,-87 -195,-92 -203,-105 -181,-109M-115,-66 -133,-69 -156,-93 -170,-105 -181,-109M32,-18 34,-30 40,-34 47,-35 48,-40 43,-41 43,-52 34,-56 24,-70M24,-70 33,-82 31,-87 23,-88 20,-105 23,-110 20,-112 19,-117 23,-120 21,-122 25,-126 26,-134M137,-157 144,-159M24,-70 39,-65 55,-66 76,-72 76,-83 80,-88 86,-88 89,-89 87,-91 92,-95 99,-93 103,-97 104,-109 111,-113 106,-121 117,-122 115,-127 121,-135 116,-145 124,-153 137,-157M105,-213 91,-203 87,-193 84,-193 81,-199 70,-198 68,-207 64,-207 64,-218 61,-216 53,-225 50,-223 29,-222 21,-232 1,-244 -20,-238 -21,-197M-481,41 -481,33 -467,20 -452,10 -440,-24 -437,-29 -441,-45 -437,-63M-465,-79 -451,-70 -446,-61 -437,-63M-614,-24 -606,-22 -602,-24 -579,-15 -575,-18 -566,-32 -557,-58M-631,22 -634,20 -638,22 -660,11 -663,16 -664,31M-775,-17 -772,-16 -762,-23 -750,-18 -747,-6 -748,3 -752,7 -747,7M-319,253 -326,257 -330,255M-319,253 -316,259 -316,266 -317,268 -320,268M-281,257 -319,253M-238,-311 -231,-311 -221,-302 -223,-297 -219,-283 -228,-286 -230,-281 -238,-276M84,-154 86,-152 94,-157 97,-155 99,-160 105,-161 104,-165 110,-171 113,-170 114,-165 116,-166 116,-157 119,-152 133,-163 136,-162 136,-160 142,-163 147,-162M72,-155 84,-154M26,-134 36,-129 39,-130 42,-133 43,-137 51,-139 55,-143 57,-152 64,-154 65,-157 72,-155M349,-24 341,-43 338,-42 337,-33 334,-35 334,-34 331,-40 331,-45 336,-48 338,-56 340,-57 335,-59 313,-55 309,-65 307,-62 302,-66 301,-64 296,-66 295,-58 305,-53 300,-51 297,-43 305,-41 305,-34 310,-29 313,-17M-603,22 -602,18 -597,18 -591,30M-449,176 -457,193 -464,222 -475,228 -483,238 -485,254 -489,259 -503,268 -506,266 -506,260 -514,260 -515,263 -518,264 -521,261M-329,588 -326,579 -335,571 -345,575 -351,582 -346,591 -342,594 -338,595 -335,589M-333,497 -311,501M-438,519 -432,524 -427,533 -427,544 -416,545 -406,538 -402,528 -382,536 -375,535 -370,524 -365,523 -360,519 -358,511 -351,507 -346,502 -333,497M-272,379 -261,379 -256,382 -249,381 -244,383 -238,379 -231,381 -221,378 -208,372M-194,-392 -199,-390 -205,-390M-238,-276 -234,-273 -229,-273 -227,-271M-292,-287 -288,-281 -283,-281 -285,-279 -284,-277M-298,553 -289,553M-272,379 -276,373 -277,361 -282,355 -284,356M503,-67 500,-68 496,-66 488,-68 485,-73 486,-77 476,-76 469,-78 466,-70 460,-68 459,-64 455,-66 455,-63 453,-65 450,-60 444,-62 442,-56M110,-187 109,-187 108,-190 110,-189M616,-518 611,-520 606,-519 601,-526 595,-530M-539,-233 -535,-236 -536,-243 -526,-265 -527,-271M-324,128 -319,127 -317,124 -312,122 -305,130 -300,130 -285,117 -285,110 -287,106 -280,107 -280,105 -275,106 -278,122 -270,130 -271,137 -269,138M-379,129 -374,127 -366,112 -357,112 -350,125 -337,126M-337,126 -335,129 -327,131 -324,128M-284,356 -295,352M-194,-273 -192,-273 -185,-266M170,-141 166,-147M170,-141 176,-146M193,-123 195,-123 197,-118 195,-115M195,-115 192,-113 190,-115 187,-115 189,-111M192,-107 194,-101M194,-101 196,-103 199,-100M208,-95 217,-92M310,-88 309,-90 305,-88M305,-88 300,-80M159,-108 152,-100 155,-92 148,-85 148,-81 144,-79 141,-68 136,-64 132,-55 122,-51 118,-55 110,-44 110,-40 117,-37 117,-31 123,-28 128,-15 115,-11 105,-12 105,-8 99,-6M-172,-262 -174,-255M155,-133 146,-134 142,-129 143,-125 146,-125 144,-122 146,-119 145,-116 149,-112M-244,-353 -242,-358 -243,-362 -236,-366 -233,-379M-269,138 -265,125 -262,123 -260,125 -258,124 -255,113 -248,105 -243,104 -236,88M-603,22 -609,26 -615,24 -622,27M-301,542 -307,540 -309,541 -313,547 -313,551 -305,558 -299,558 -299,552 -298,553M-298,553 -301,542M166,-147 164,-149 160,-148 158,-150 158,-154M-349,175 -340,187 -334,186 -329,188 -324,187 -312,201M-389,100 -382,114 -385,126 -379,129M-118,-186 -113,-178 -107,-176M-104,-176 -90,-183 -88,-180 -90,-178 -88,-175 -91,-174 -86,-168 -84,-168M217,-92 212,-86 210,-75 239,-65 244,-65 252,-68 264,-62 269,-63 270,-61 292,-63 293,-67 290,-72 290,-80M158,-154 151,-159 144,-159"]};
function updateProgress(){var d=new Date(),ds=new Date(d.getFullYear(),d.getMonth(),d.getDate()),de=new Date(d.getFullYear(),d.getMonth(),d.getDate()+1),ms=new Date(d.getFullYear(),d.getMonth(),1),me=new Date(d.getFullYear(),d.getMonth()+1,1),ys=new Date(d.getFullYear(),0,1),ye=new Date(d.getFullYear()+1,0,1);[['day',(d-ds)/(de-ds)*100],['month',(d-ms)/(me-ms)*100]].forEach(function(v){var id=v[0],p=v[1],arc=document.getElementById(id+'Arc');if(!arc)return;arc.setAttribute('stroke-dasharray',(2*Math.PI*48*p/100)+' '+(2*Math.PI*48));document.getElementById(id+'Pct').textContent=p.toFixed(1)+'%';document.getElementById(id+'Left').textContent=(100-p).toFixed(1)+'% left'});var yf=document.getElementById('yearFill');if(yf){var y=(d-ys)/(ye-ys)*100;yf.style.width=y+'%';document.getElementById('yearCheck').style.left=y+'%';document.getElementById('yearPct').textContent=d.getFullYear()+' · '+y.toFixed(1)+'% elapsed';document.getElementById('yearLeft').textContent=(100-y).toFixed(1)+'% left';document.getElementById('yearEnd').textContent='1 Jan '+(d.getFullYear()+1)}var n=document.querySelector('.current-line');if(n)n.style.left=(d-ds)/(de-ds)*100+'%';}
var habitState={start:'',marks:{},hijri:false}, habitBusy=false, trackerDirty=false;
var calendarMonth=new Date();calendarMonth=new Date(calendarMonth.getFullYear(),calendarMonth.getMonth(),1);
var selectedDay='', monthViews={}, monthPending={}, monthGeneration=0;
function monthKey(d){return dateKey(d).slice(0,7)}
function parseDay(s){var p=s.split('-');return new Date(+p[0],+p[1]-1,+p[2])}
function monthDays(d){return new Date(d.getFullYear(),d.getMonth()+1,0).getDate()}
function weekCount(d){return Math.ceil((d.getDay()+monthDays(d))/7)}
function dayStatus(key){
 var explicit=(habitState.marks||{})[key];
 if(explicit)return explicit;
 return key&&habitState.start&&key>=habitState.start&&key<=dateKey(new Date())?'blue':''
}
function hijriText(d,full){ // Civil/tabular Islamic calendar, independent of network and WebView Intl support.
 var jd=Math.floor(Date.UTC(d.getFullYear(),d.getMonth(),d.getDate())/86400000)+2440587.5;
 var epoch=1948439.5, year=Math.floor((30*(jd-epoch)+10646)/10631);
 function first(y,m){return 1+Math.ceil(29.5*(m-1))+(y-1)*354+Math.floor((3+11*y)/30)+epoch-1}
 var m=Math.max(1,Math.min(12,Math.ceil((jd-29-first(year,1))/29.5)+1));
 var day=Math.floor(jd-first(year,m)+1);
 var names=['Muh','Saf','Rab I','Rab II','Jum I','Jum II','Raj','Sha','Ram','Shaw','Dhu Q','Dhu H'];
 if(full)names=['Muharram','Safar','Rabi I','Rabi II','Jumada I','Jumada II','Rajab','Sha’ban','Ramadan','Shawwal','Dhu’l-Qidah','Dhu’l-Hijjah'];
 return day+' '+names[m-1]+(full?' '+year+' AH':'');
}
function renderMini(mini){var h=add(mini,'div',undefined,'mini-head');var prev=add(h,'button','‹','btn small');prev.setAttribute('aria-label','Previous mini calendar month');var title=add(h,'h2');var next=add(h,'button','›','btn small');next.setAttribute('aria-label','Next mini calendar month');var mg=add(mini,'div',undefined,'mini-grid');function draw(){clear(mg);title.textContent=miniMonth.toLocaleDateString('en-GB',{month:'long',year:'numeric'});['S','M','T','W','T','F','S'].forEach(function(w){add(mg,'div',w,'mini-weekday')});var now=dateKey(new Date()),weeks=weekCount(miniMonth);mg.style.gridTemplateRows='repeat('+(weeks+1)+',minmax(0,1fr))';for(var j=0;j<weeks*7;j++){var d=new Date(miniMonth.getFullYear(),miniMonth.getMonth(),j-miniMonth.getDay()+1),out=d.getMonth()!==miniMonth.getMonth(),key=dateKey(d),current=key===now;var cell=add(mg,'div',undefined,'mini-day'+(out?' out':current?' current':key<now?' elapsed':''));if(!out){cell.dataset.key=key;var mark=dayStatus(key);if(mark)add(cell,'i',undefined,'day-dash '+mark)}
 add(cell,'span',String(d.getDate()))}}prev.onclick=function(){miniMonth.setMonth(miniMonth.getMonth()-1);draw()};next.onclick=function(){miniMonth.setMonth(miniMonth.getMonth()+1);draw()};draw();
 tileLink(mini,'Open calendar',function(node){
   calendarMonth=new Date(miniMonth);var day=node.closest('.mini-day');selectedDay=day&&day.dataset.key||'';
   tab='Calendar';content.scrollTop=0;render()
 })
}
function todoPost(payload,done){
 var x=new XMLHttpRequest();x.open('POST','/api/todo');x.timeout=45000;
 x.setRequestHeader('Content-Type','application/json');
 function fail(){done({ok:false,error:payload.action==='add'?'Check Microsoft To Do before retrying. The task may have been saved.':'Could not reach the dashboard. Try again.'})}
 x.onerror=x.ontimeout=fail;
 x.onload=function(){var result;try{result=JSON.parse(x.responseText)}catch(e){fail();return}done(result)};
 x.send(JSON.stringify(payload))
}
function todoSetup(parent){
 var box=add(parent,'section',undefined,'todo-setup');
 add(box,'h3','Microsoft To Do');
 var body=add(box,'div'),msg=add(box,'div','','note');msg.setAttribute('role','status');
 var generation=0,timer,session=settingsToken;
 function active(){return document.body.contains(box)&&settingsUnlocked&&settingsToken===session}
 function send(action,args,callback){
   if(!active())return;
   var rev=++generation;
   clearTimeout(timer);args.action=action;args.token=session;
   msg.textContent=action==='poll'?'Waiting for Microsoft…':'Checking…';msg.className='note';
   todoPost(args,function(r){
     if(!active()||rev!==generation)return;
     msg.textContent='';
     if(!r.ok){
       msg.className='error';msg.textContent=r.error||'Could not connect.';
       if(action==='poll'){clear(body);button(body,'Back','btn small',function(){send('status',{},display)})}
       return
     }
     callback(r)
   })
 }
 function display(r){
   clear(body);
   if(!r.connected){
     var form=add(body,'div',undefined,'todo-form');
     var client=field(form,'Application (client) ID','text','todoClient','Microsoft app ID');
     var connect=button(form,'Connect','btn primary',function(){
       if(!client.value.trim()){client.focus();msg.textContent='Enter your app ID. See the setup steps below.';return}
       send('start',{client:client.value.trim(),tenant:tenant.value.trim()},showCode)
     });
     var help=add(body,'details',undefined,'todo-help');
     add(help,'summary','One-time Microsoft setup');
     var steps=add(help,'ol');
     add(steps,'li','On your PC, open entra.microsoft.com → App registrations → New registration. Use a name you recognise, such as Fire Dashboard.');
     add(steps,'li','Choose accounts in any organizational directory and personal Microsoft accounts. Leave Redirect URI blank and register.');
     add(steps,'li','Under Authentication, turn on Allow public client flows and save.');
     add(steps,'li','Under API permissions, add Microsoft Graph → Delegated permissions → Tasks.ReadWrite. You may need approval from your organisation.');
     add(steps,'li','Copy the Application (client) ID from Overview. Enter it above and tap Connect. No client secret is needed.');
     var tenant=field(help,'Optional directory ID for single-tenant apps','text','todoTenant','Blank for common, or consumers for personal only');
     add(help,'p','This dashboard requests task access and offline access. A refresh token stays in the private Termux folder. Anyone who can use Home can add tasks to your selected list.','note');
     return
   }
   var line=add(body,'div',undefined,'todo-connected');add(line,'span','Connected','success');
   button(line,'Disconnect','btn small',function(){
     var b=this;
     if(b.textContent==='Disconnect'){b.textContent='Confirm disconnect';return}
     send('disconnect',{},function(s){delete data.todo;display(s);sync(true)})
   });
   var row=add(body,'div',undefined,'todo-form');
   if(r.lists&&r.lists.length){
     var sel=add(row,'select');sel.setAttribute('aria-label','Daily Microsoft To Do list');
     if(!r.lists.some(function(l){return l.id===r.selected})){var empty=add(sel,'option','Choose a list');empty.value='';empty.disabled=true;empty.selected=true}
     r.lists.forEach(function(l){var o=add(sel,'option',l.name);o.value=l.id;o.selected=l.id===r.selected});
     sel.onchange=function(){send('select',{list:sel.value},function(s){display(s);sync(true);setTimeout(function(){sync(false)},1800)})}
   }else add(row,'b',r.name||'Select a list');
   button(row,'Refresh lists','btn small',function(){send('lists',{},display)});
   add(body,'p','Open tasks due today appear on Home alongside Trello. Tap + on Home to add a task to this list.','note')
 }
 function showCode(r){
   clear(body);add(body,'p','On your phone or PC, go to microsoft.com/devicelogin and enter this code. Approve only the app you registered.','note');
   add(body,'div',r.code,'todo-code');
   button(body,'Cancel','btn small',function(){send('cancel',{},display)});
   function again(info){
     if(info.connected){display(info);sync(true);setTimeout(function(){sync(false)},1800);return}
     timer=setTimeout(function(){send('poll',{},again)},Math.max(5,info.delay||5)*1000)
   }
   again(r)
 }
 send('status',{},display)
}
function taskDialog(list){
 if(document.getElementById('addTodo'))return;
 var modal=add(document.body,'div',undefined,'todo-overlay');modal.id='addTodo';
 var pane=card(modal,'Add a task','todo-dialog');
 pane.setAttribute('role','dialog');pane.setAttribute('aria-modal','true');pane.setAttribute('aria-label','Add a task');
 add(pane,'div','Microsoft To Do · '+list+' · Due today','note');
 var form=add(pane,'form'),entry=field(form,'Task name','text','newTodo','What needs doing?');
 entry.maxLength=255;entry.required=true;
 var msg=add(form,'div','','note');msg.setAttribute('role','status');
 var row=add(form,'div',undefined,'todo-actions');
 function close(){if(!submit.disabled&&modal.parentNode)modal.parentNode.removeChild(modal)}
 var cancel=button(row,'Cancel','btn',close);
 var submit=add(row,'button','Add task','btn primary');submit.type='submit';
 form.onsubmit=function(e){
   e.preventDefault();if(submit.disabled||!entry.value.trim())return;
   submit.disabled=cancel.disabled=entry.disabled=true;submit.textContent='Adding…';
   todoPost({action:'add',title:entry.value.trim(),name:list,date:dateKey(new Date())},function(r){
     submit.disabled=cancel.disabled=entry.disabled=false;submit.textContent='Add task';
     if(!r.ok){msg.textContent=r.error;msg.className='error';return}
     data.todo=r.todo;close();if(tab==='Home')renderQuiet();
     var panel=document.querySelector('.home-tasks');if(panel)panel.scrollTop=0
   })
 };
 modal.onkeydown=function(e){if(e.key==='Escape')close()};
 modal.onclick=function(e){if(e.target===modal)close()};entry.focus()
}
function connections141(parent){
 add(parent,'h3','Today’s tasks','subhead');
 option(parent,'Task sources','taskSource',[['both','Both'],['ms','Microsoft'],['google','Google Tasks']]);

 option(parent,'Trello cards','trelloToday',[['show','Show'],['hide','Hide']]);
 add(parent,'p','Only dated tasks appear here. Google Calendar events stay in Schedule and the calendar. Google Tasks check-offs are local.','note');
 add(parent,'h3','Google Calendars','subhead');
 var list=add(parent,'div'),inputs=add(parent,'div',undefined,'feed-inputs');
 var name=field(inputs,'Calendar name','text','feedName','School or family');
 var url=field(inputs,'Secret iCal address','password','feedUrl','https://calendar.google.com/…ics');
 var msg=add(parent,'p','', 'note');
 var connect=button(parent,'Connect calendar','btn primary',function(){
   send({action:'add',address:url.value.trim(),name:name.value.trim()})
 });
 function send(req){
   req.token=settingsToken;connect.disabled=true;
   saveJson('/api/calendars',req,function(r){
     connect.disabled=false;
     if(!r.ok){msg.textContent=r.error||'Could not load calendars.';return}
     clear(list);
     r.calendars.forEach(function(x){
       var line=add(list,'div',undefined,'option');add(line,'strong',x.name);
       button(line,'Remove','btn small',function(){if(confirm('Disconnect '+x.name+' from this dashboard?'))send({action:'remove',id:x.id})})
     });
     msg.textContent=r.calendars.length+' of 10 connected · Use the secret iCal address from each Google Calendar’s integration settings.';
     if(req.action!=='list'){
       if(req.action==='add'){url.value='';name.value=''}
       monthGeneration++;monthViews={};monthPending={};delete data.calendar;sync(true)
     }
   })
 }
 send({action:'list'});
 var section=add(parent,'details',undefined,'task-connect');
 add(section,'summary','Google Tasks · optional');
 var info=add(section,'div');
 function load(){
   saveJson('/api/google',{token:settingsToken,action:'status'},function(r){
     clear(info);
     if(!r.ok){add(info,'p','Unlock Settings again to continue.','note');return}
     if(r.connected){
       add(info,'p','Connected · Open tasks with due dates appear automatically. Check-offs are local.','success');
       button(info,'Disconnect Google Tasks','btn',function(){
         if(confirm('Remove Google Tasks access from this dashboard?'))saveJson('/api/google',{token:settingsToken,action:'disconnect'},function(r){if(r.ok){load();sync(true)}})
       });return
     }
     add(info,'p','For tasks created with the Task option in Google Calendar, enable the Google Tasks API in Google Cloud. Create a Web application OAuth client. Register this exact redirect URI.','note');
     add(info,'code','http://127.0.0.1:8080/google/callback');
     var client=field(info,'Client ID','text','googleClient','…apps.googleusercontent.com');
     var secret=field(info,'Client secret','password','googleSecret','Saved on this device only');
     var status=add(info,'div',undefined,'note');
     button(info,'Prepare Google sign-in','btn',function(){
       saveJson('/api/google',{token:settingsToken,action:'start',client:client.value,secret:secret.value},function(res){
         if(!res.ok){status.textContent=res.error||'Unable to start sign-in.';return}
         secret.value='';status.textContent='Open this one-time address in Silk on this tablet before Settings locks. After signing in, return and check the connection.';
         var address=add(status,'code',res.url);
         button(status,'Copy address','btn small',function(){
           if(navigator.clipboard)navigator.clipboard.writeText(res.url).then(function(){address.textContent='Copied · '+res.url},function(){address.textContent=res.url})
         });button(status,'Check connection','btn small',load)
       })
     })
   })
 }
 section.ontoggle=function(){if(section.open)load()};
}
function renderTasks(panel){
 var t=data.todo||{},ms=pref.taskSource!=='google',google=pref.taskSource!=='ms',today=dateKey(new Date()),items=[];
 function info(text){add(panel,'div',text,'note')}
 if(ms&&t.state&&t.state!=='unconfigured'){
   var h=panel.querySelector('h2');h.classList.add('task-heading');
   if(t.name)button(h,'+','task-plus',function(){taskDialog(t.name)}).setAttribute('aria-label','Add Microsoft To Do task');
   if(t.state==='loading')info('Checking To Do…');
   if(t.message)info(t.message);
   (t.tasks||[]).forEach(function(v){if(v.date===today)items.push({name:v.title,id:v.id,done:v.done,kind:'ms',list:'To Do · '+t.name})})
 }
 if(google){
   var g=data.google||{};
   if(g.state==='error'||g.state==='stale')info('Google Tasks could not refresh.');
   (g.tasks||[]).forEach(function(x){if(x.day===today)items.push(Object.assign({},x,{kind:'google',list:'Google · '+x.list}))});
 }
 if(pref.trelloToday==='show'){
   var cards=[];
   ((data.trello||{}).lists||[]).forEach(function(l){(l.cards||[]).forEach(function(c){
     if(c.due&&!c.done){var due=new Date(c.due);if(!isNaN(due.getTime())&&dateKey(due)===today)cards.push({name:c.name,id:c.id,list:headerTime(due)+' · '+l.name,due:due,kind:'trello'})}
   })});cards.sort(function(a,b){return a.due-b.due});items=items.concat(cards)
 }
 if(!items.length)add(panel,'p','No tasks due today.','empty');
 items.forEach(function(c){var row=tapRow(panel,'list-item task-row',c.kind,c,today);add(row,'div',c.name,'task-title');add(row,'div',c.list,'muted')})
}

function monthRequest(force){var key=monthKey(calendarMonth),old=monthViews[key],generation=monthGeneration;if(monthPending[key]||(!force&&old&&Date.now()-old.at<300000))return;monthPending[key]=true;var x=new XMLHttpRequest();x.open('GET','/api/month?month='+key);x.timeout=25000;function finish(result){if(generation!==monthGeneration)return;delete monthPending[key];monthViews[key]={data:result,at:Date.now()};var keys=Object.keys(monthViews);if(keys.length>12)delete monthViews[keys[0]];if(tab==='Calendar'&&monthKey(calendarMonth)===key)renderQuiet()};x.onload=function(){try{finish(JSON.parse(x.responseText))}catch(e){finish({state:'error'})}};x.onerror=x.ontimeout=function(){finish({state:'error'})};x.send()}
function dayEvents(items,key){var d=parseDay(key),end=new Date(d.getFullYear(),d.getMonth(),d.getDate()+1),next=dateKey(end);return items.filter(function(e){if(e.all_day)return (e.start||e.day)<next&&(e.end?e.end>key:e.day===key);if(!e.start)return e.day===key;var a=new Date(e.start),b=new Date(e.end||e.start);return a<end&&(b>d||a>=d)})}
function trackerWrite(path,payload,msg,after){if(habitBusy)return;habitBusy=true;msg.textContent='Saving…';saveJson(path,payload,function(r){habitBusy=false;if(r.ok){habitState=r.habits;after()}else{msg.textContent=r.error||'Could not save.';msg.className='error'}})}
var dateObserver;
function sizeDates(grid){
 var cell=grid.querySelector('.day.with-hijri');
 function measure(){
   if(!cell||!cell.clientWidth||!cell.clientHeight)return;
   var w=cell.clientWidth,h=cell.clientHeight;
   var tight=h<54||w<56;
   grid.classList.toggle('tight',tight);
   var big=Math.floor(Math.min(37,w*.42,h*.45)),small=Math.floor(Math.min(19,w*.25,h*.30));
   grid.style.setProperty('--civil-size',Math.max(16,big)+'px');
   grid.style.setProperty('--lunar-size',Math.max(11,small)+'px');
   grid.style.setProperty('--start-size',Math.max(9,Math.min(14,Math.floor(w*.196),Math.floor(h*.212)))+'px');
   grid.style.setProperty('--start-civil',Math.max(15,big-1)+'px');
   Array.prototype.forEach.call(grid.querySelectorAll('.month-start'),function(tag){
     tag.textContent=tag.title;
     if(tag.offsetWidth>w*.91)tag.textContent=tag.dataset.short
   })
 }
 measure();
 if(window.ResizeObserver){dateObserver=new ResizeObserver(measure);dateObserver.observe(cell)}
}
function renderCalendar(){var wrap=add(content,'div',undefined,'calendar-wrap calendar-full');var monthCard=card(wrap,null,'month-card');var head=add(monthCard,'div',undefined,'month-toolbar');var label=add(head,'div',calendarMonth.toLocaleDateString('en-GB',{month:'long',year:'numeric'}),'section-title');var arrows=add(head,'div',undefined,'month-arrows');var prev=add(arrows,'button','‹','btn small');prev.setAttribute('aria-label','Previous month');var next=add(arrows,'button','›','btn small');next.setAttribute('aria-label','Next month');function move(n){var d=new Date(calendarMonth.getFullYear(),calendarMonth.getMonth()+n,1);if(d.getFullYear()<1900||d.getFullYear()>2100)return;calendarMonth=d;selectedDay='';render()};prev.onclick=function(){move(-1)};next.onclick=function(){move(1)};
 head.insertBefore(prev,label);head.appendChild(next);head.removeChild(arrows);
 var today=dateKey(new Date()),key=monthKey(calendarMonth),target=selectedDay||(today.slice(0,7)===key?today:'');
 if(habitState.hijri){
   var start=hijriText(calendarMonth,true).replace(/^\d+ /,''),end=hijriText(shift(calendarMonth,monthDays(calendarMonth)-1),true).replace(/^\d+ /,'');
   var range=add(label,'small',start===end?start:start.replace(/ \d+ AH$/,'')+' – '+end,'hijri-range');range.title='Civil Hijri dates may differ from local moon sightings'
 }
 var controls=add(monthCard,'div',undefined,'calendar-tools');
 var hij=button(controls,'Hijri','btn small hijri-toggle',function(){
   trackerWrite('/api/habits/calendar-option',{hijri:!habitState.hijri},controls.querySelector('.habit-message'),renderQuiet)
 });hij.setAttribute('aria-pressed',String(!!habitState.hijri));
 add(controls,'span',!target?'Pick a day':target===today?'Today':shortDate(target),'calendar-target');
 markControls(controls,target);
 var view=monthViews[key],d=view?view.data:{state:'loading'},items=(d.agenda||[]).slice(),weeks=weekCount(calendarMonth);
 ((data.trello||{}).lists||[]).forEach(function(l){(l.cards||[]).forEach(function(c){
   if(c.due&&!c.done&&!isNaN(Date.parse(c.due))){
     items.push({name:c.name,id:c.id,list:l.name,day:dateKey(new Date(c.due)),start:c.due,task:true})
   }
 })});
 items=items.concat((data.google||{}).tasks||[]);
 ((data.todo||{}).tasks||[]).forEach(function(t){
   items.push({name:t.title,id:t.id,done:t.done,day:t.date,start:t.date,all_day:true,microsoft:true})
 });
 items.sort(function(a,b){return (b.all_day?1:0)-(a.all_day?1:0)||Date.parse(a.start)-Date.parse(b.start)});
 var mg=add(monthCard,'div',undefined,'month-grid');mg.style.setProperty('--weeks',weeks);
 ['Sun','Mon','Tue','Wed','Thu','Fri','Sat'].forEach(function(w){add(mg,'div',w,'day-head')});
 var offset=calendarMonth.getDay(),byDate={};
 for(var i=0;i<weeks*7;i++){
   var day=i-offset+1;
   if(day<1||day>monthDays(calendarMonth)){add(mg,'div',undefined,'day blank');continue}
   var date=shift(calendarMonth,day-1),iso=dateKey(date),color=dayStatus(iso);
   var c=add(mg,'button',undefined,'day'+(iso===today?' today':'')+(iso===selectedDay?' selected':'')+(color?' habit-'+color:iso<today?' habit-untracked':''));
   c.setAttribute('aria-label',iso+' '+(color||'unmarked')+(habitState.hijri?' '+hijriText(date,true):''));c.dataset.date=iso;
   add(c,'div',String(day),'day-num');
   if(habitState.hijri){
     var hd=hijriText(date,false),parts=hd.split(' ');
     c.classList.add('with-hijri');
     var firstDay=parts[0]==='1';if(firstDay)c.classList.add('new-lunar');
     
     var tag=add(c,'small',firstDay?hd:parts[0],'hijri-day'+(firstDay?' month-start':''));
     tag.dataset.short=hd;tag.title=hijriText(date,true).replace(/ [0-9]+ AH$/,'')
   }
   var rites=ceremonies(iso),es=rites.concat(dayEvents(items,iso));byDate[iso]=es;
   if(rites.length)c.classList.add(rites[0].muted?'minor-feast':'feast');
   if(es.length){var dots=add(c,'div',undefined,'dots');for(var j=0;j<Math.min(es.length,3);j++)add(dots,'span',undefined,'dot')}
   c.onclick=function(){var k=this.dataset.date;selectedDay=selectedDay===k?'':k;render()}
 }
 if(habitState.hijri)sizeDates(mg);
 var agenda=card(wrap,null,'agenda-card'),ah=add(agenda,'div',undefined,'agenda-head');
 add(ah,'h2',selectedDay?parseDay(selectedDay).toLocaleDateString('en-GB',{weekday:'short',day:'numeric',month:'short'}):'Agenda');
 if(selectedDay)button(ah,'All days','btn small',function(){selectedDay='';render()});
 else if(key!==today.slice(0,7))button(ah,'Today','btn small',function(){calendarMonth=parseDay(today.slice(0,7)+'-01');selectedDay=today;render()});
 if(habitState.hijri&&selectedDay)add(agenda,'div',hijriText(parseDay(selectedDay),true),'note');
 if(d.partial&&d.partial.length)add(agenda,'p','Unavailable · '+d.partial.join(', '),'note');
 var available=d.state==='unconfigured'&&faithRows[pref.faith]?true:statusMessage(agenda,d);
 var scroll=add(agenda,'div',undefined,'agenda-scroll'),count=0;
 (selectedDay?[selectedDay]:Object.keys(byDate).filter(function(k){return k>=today})).forEach(function(k){
   var es=byDate[k]||[];if(!es.length)return;count+=es.length;
   var group=add(scroll,'section',undefined,'agenda-group');group.dataset.date=k;
   var datebutton=button(group,parseDay(k).toLocaleDateString('en-GB',{weekday:'long',day:'numeric',month:'short'}),'agenda-date',function(){selectedDay=selectedDay?'':k;render()});
   add(datebutton,'small',k===today?'Today':String(es.length));
   es.forEach(function(e){
     var row=add(group,'div',undefined,'agenda-event'),start=new Date(e.start),end=e.end?new Date(e.end):null;
     if(e.ceremony){
       row.classList.add(e.muted?'other-rite':'main-rite');
       add(row,'div',faithLabels[e.ceremony],'agenda-time');
       add(row,'div',e.name,'agenda-name');return
     }
     var time=e.all_day?'All day':(e.day<k?'00:00':localTime(start));
     var label=add(row,'div',time,'agenda-time');
     if(e.google)label.textContent='Google';else if(e.microsoft)label.textContent='To Do';else if(e.task)add(label,'small','Trello');else if(!e.all_day&&end)add(label,'small',dateKey(end)>k?'24:00':localTime(end));
     add(row,'div',e.name,'agenda-name');row.classList.toggle('is-finished',isComplete(e.google?'google':e.microsoft?'ms':e.task?'trello':'schedule',e,k))
   })
 });
 if(!count&&(available||d.state==='unconfigured'))add(scroll,'p',selectedDay?'No events on this day.':key<today.slice(0,7)?'Select a date to view past events.':'Nothing else scheduled this month.','empty');
 monthRequest(false)
}

var focusDay='',historySpan=28;
function shift(d,n){return new Date(d.getFullYear(),d.getMonth(),d.getDate()+n)}
function shortDate(key){return parseDay(key).toLocaleDateString('en-GB',{day:'numeric',month:'short'})}
function score(keys){
 var b=0,r=0;
 keys.forEach(function(k){if(dayStatus(k)==='blue')b++;else if(dayStatus(k)==='red')r++});
 return {blue:b,red:r,missing:keys.length-b-r,rate:b+r?Math.round(100*b/(b+r)):null}
}
function runStats(today){
 var keys=Object.keys(habitState.marks||{}).filter(function(k){return k<=today&&k<habitState.start&&dayStatus(k)==='blue'}).sort();
 if(habitState.start){
   for(var cursor=parseDay(habitState.start);dateKey(cursor)<=today;cursor=shift(cursor,1)){
     var iso=dateKey(cursor);if(dayStatus(iso)==='blue')keys.push(iso)
   }
 }
 var prev='',best=0,run=0;
 keys.forEach(function(k){run=prev===dateKey(shift(parseDay(k),-1))?run+1:1;prev=k;best=Math.max(best,run)});
 var end=dayStatus(today)?today:dateKey(shift(parseDay(today),-1));
 return [prev===end?run:0,best]
}
function markControls(host,key,full){
 var group=add(host,'div',undefined,'mark-group'),status=dayStatus(key);
 var msg=add(host,'span','','habit-message');msg.setAttribute('role','status');
 [['blue','Avoided','✓'],['red','Did it','×'],['clear','Clear','↶']].forEach(function(v){
   var clear=v[0]==='clear',active=status===v[0];
   var b=button(group,clear?'Clear':v[2]+' '+v[1],'mark-'+v[0]+(active?' checked':''),function(){
     trackerWrite('/api/habits/mark',{date:key,color:v[0]},msg,renderQuiet)
   });
   if(!clear)b.setAttribute('aria-pressed',String(active));
   b.disabled=!key||key>dateKey(new Date())||clear&&!(habitState.marks||{})[key];
   b.title=clear?'Restore the automatic value':v[1]
 })
}
function renderTracker(){
 var now=new Date(),today=dateKey(now),runs=runStats(today),days=[];
 for(var n=historySpan-1;n>=0;n--)days.push(dateKey(shift(now,-n)));
 if(days.indexOf(focusDay)<0)focusDay='';
 var key=focusDay||today,st=score(days),wrap=add(content,'div',undefined,'journal');
 var toolbar=card(wrap,null,'checkin');
 var selected=add(toolbar,'div',undefined,'selected-date');
 add(selected,'strong',key===today?'Today':shortDate(key));
 add(selected,'small',dayStatus(key)==='blue'?((habitState.marks||{})[key]?'Avoided':'Auto · Avoided'):dayStatus(key)==='red'?'Did it':Object.keys(habitState.marks||{}).length?'Unmarked':'Log your first day');
 if(key!==today)button(toolbar,'Today','return-now',function(){focusDay='';renderQuiet()});
 markControls(toolbar,key,true);
 var top=card(wrap,null,'run-card');
 var streak=add(top,'div',undefined,'run-pair');
 [['Current streak',runs[0]],['Best streak',runs[1]]].forEach(function(v){
   var box=add(streak,'div');add(box,'small',v[0]);var a=add(box,'strong',v[1]+'');add(a,'span',v[1]===1?' day':' days')
 });
 var result=add(top,'div',undefined,'period-results'),ring=add(result,'div',undefined,'score-ring');
 var total=st.blue+st.red,portion=total?100*st.blue/total:0;
 if(total)ring.style.background='conic-gradient(#96c6ff '+portion+'%,#d48f9a 0)';
 add(ring,'strong',total?st.rate+'%':'—');
 var breakdown=add(result,'div',undefined,'breakdown');
 add(breakdown,'b','Last '+historySpan+' days');
 [['Avoided',st.blue,'blue'],['Did it',st.red,'red'],['Unmarked',st.missing,'neutral']].forEach(function(v){
   var line=add(breakdown,'div',undefined,v[2]);add(line,'i');add(line,'span',v[0]);add(line,'b',String(v[1]))
 });
 var history=card(wrap,null,'history');
 var hh=add(history,'div',undefined,'history-head');add(hh,'h2','Daily log');
 segments(hh,[[14,'14 days'],[28,'28 days']],historySpan,function(n){historySpan=n;renderQuiet()},'Log length');
 var cells=add(history,'div',undefined,'history-cells');
 days.slice(0,7).forEach(function(k){add(cells,'small',parseDay(k).toLocaleDateString('en-GB',{weekday:'short'}))});
 days.forEach(function(k){
   var status=dayStatus(k),b=button(cells,parseDay(k).getDate(),'log-day '+status+(k===key?' picked-day':''),function(){focusDay=k===today?'':k;renderQuiet()});
   b.setAttribute('aria-label',k+' '+(status||'unmarked'));b.title=shortDate(k);b.setAttribute('aria-pressed',String(k===key))
 });
 var trend=card(wrap,'Monthly progress','journal-trend');
 var bars=add(trend,'div',undefined,'month-bars');
 for(var i=5;i>=0;i--){
   var d=new Date(now.getFullYear(),now.getMonth()-i,1),list=[];
   for(var j=0;j<monthDays(d)&&dateKey(shift(d,j))<=today;j++)list.push(dateKey(shift(d,j)));
   var t=score(list),row=add(bars,'div',undefined,'journal-row');
   add(row,'span',d.toLocaleDateString('en-GB',{month:'short'}));
   var track=add(row,'div',undefined,'split-bar');
   ['blue','red'].forEach(function(color){var fill=add(track,'div',undefined,color);fill.style.width=100*t[color]/list.length+'%'});
   add(row,'b',t.rate===null?'—':t.rate+'%');row.title=t.blue+' avoided · '+t.red+' did it · '+t.missing+' unmarked'
 }
 var pattern=card(wrap,null,'week-card'),wh=add(pattern,'div',undefined,'history-head');
 add(wh,'h2','By weekday');add(wh,'small','Last 90 days');
 var columns=add(pattern,'div',undefined,'week-bars'),week=[[],[],[],[],[],[],[]];
 for(var a=0;a<90;a++){var date=shift(now,-a);week[date.getDay()].push(dateKey(date))}
 week.forEach(function(keys,index){
   var stat=score(keys),col=add(columns,'div'),count=stat.blue+stat.red;
   add(col,'b',count?stat.blue+'/'+count:'—');
   var bar=add(col,'div',undefined,'weekday-bar');
   ['red','blue'].forEach(function(c){var fill=add(bar,'div',undefined,c);fill.style.height=(count?100*stat[c]/count:0)+'%'});
   add(col,'small',['Sun','Mon','Tue','Wed','Thu','Fri','Sat'][index])
 });
 add(pattern,'div','Avoided / tracked days','record-note')
}
function renderCSV(box){
 var info=add(box,'div',undefined,'csv-info');
 var actions=add(box,'div',undefined,'csv-actions');
 var file=add(box,'input');file.type='file';file.accept='.csv,text/csv,text/plain';file.hidden=true;
 var preview=add(box,'div',undefined,'csv-review'),msg=add(box,'p','','note');
 msg.setAttribute('role','status');
 var picked=null,busy=false;
 function request(action,extras,done){
   if(busy)return;busy=true;
   var payload={action:action,token:settingsToken};
   if(picked!==null&&(action==='preview'||action==='apply'))payload.text=picked;
   Object.keys(extras).forEach(function(k){payload[k]=extras[k]});
   saveJson('/api/tracker/csv',payload,function(r){
     busy=false;if(!document.body.contains(box))return;
     if(!r.ok){msg.textContent=r.error||'Could not read CSV.';msg.className='error';return}
     if(r.habits)habitState=r.habits;
     done(r)
   })
 }
 function scan(){request('status',{},function(r){
   info.textContent=location.port==='8787'?'Choose a CSV file to preview its dates and marks.':r.name?'Downloads · '+r.name:'Place tracker.csv in Downloads or choose a file.';
   undo.hidden=!r.undo
 })}
 function review(text){
   if(busy)return;
   picked=text;clear(preview);msg.textContent='Checking dates…';msg.className='note';
   request('preview',{},function(r){
     msg.textContent='';add(preview,'b',r.name+' · '+r.first+' — '+r.last);
     add(preview,'p',r.blue+' avoided · '+r.red+' did it · '+r.new+' new · '+r.conflicts+(r.conflicts===1?' conflict':' conflicts'));
     var check=null;
     if(r.conflicts){
       var label=add(preview,'label');check=add(label,'input');check.type='checkbox';
       add(label,'span','Replace '+r.conflicts+(r.conflicts===1?' existing mark (':' existing marks (')+r.examples.join(', ')+(r.conflicts>4?'…':'')+')')
     }
     var confirm=button(preview,'Import new dates','btn primary',function(){
       request('apply',{stamp:r.stamp,replace:!!(check&&check.checked)},function(){
         clear(preview);msg.textContent='Tracker updated.';msg.className='success';scan()
       })
     });
     confirm.disabled=!r.new;
     if(check)check.onchange=function(){confirm.disabled=!r.new&&!check.checked;confirm.textContent=check.checked?'Import and replace':'Import new dates'};
     if(!r.new&&!r.conflicts)msg.textContent='All records already match.'
   })
 }
 if(location.port!=='8787')button(actions,'Preview latest CSV','btn primary',function(){review(null)});
 button(actions,'Choose file','btn',function(){file.value='';file.click()});
 var undo=button(actions,'Undo last import','btn',function(){
   if(undo.textContent!=='Confirm undo'){undo.textContent='Confirm undo';return}
   request('undo',{},function(){clear(preview);msg.textContent='Previous marks restored.';msg.className='success';undo.textContent='Undo last import';scan()})
 });undo.hidden=true;
 file.onchange=function(){
   var f=file.files[0];if(!f)return;
   clear(preview);if(f.size>262144){msg.textContent='Choose a file under 256 KB.';return}
   var reader=new FileReader();reader.onload=function(){review(reader.result)};reader.onerror=function(){msg.textContent='Could not open this file.'};reader.readAsText(f)
 };
 add(box,'p','UTF-8 CSV · Use the header date,status. Enter dates as YYYY-MM-DD and mark each day blue (avoided) or red (did it). Other dates stay untouched.','note');
 scan()
}
function renderHome(){var grid=add(content,'div',undefined,'home-grid');var left=card(grid,null,'home-progress');var rings=add(left,'div',undefined,'rings');['day','month'].forEach(function(id,i){var unit=add(rings,'div',undefined,'ring-unit');var svg=add(unit,'div',undefined,'ring-graphic');svg.innerHTML='<svg class="progress-svg" viewBox="6 6 108 108"><circle cx="60" cy="60" r="48" fill="none" stroke="#434953" stroke-width="9"/><circle id="'+id+'Arc" cx="60" cy="60" r="48" fill="none" stroke="'+(i?'#82e4b3':'#9bc3ff')+'" stroke-width="9" stroke-linecap="round" transform="rotate(-90 60 60)"/><text id="'+id+'Pct" x="60" y="60" fill="#ffffff" text-anchor="middle" font-size="21" font-weight="700">—</text><text x="60" y="77" fill="#c0c8d4" text-anchor="middle" font-size="11">elapsed</text></svg>';var words=add(unit,'div',undefined,'ring-words');add(words,'div',i?'Month':'Day','ring-name');var leftText=add(words,'div','—','ring-caption');leftText.id=id+'Left';});var year=add(left,'div',undefined,'year-progress');year.innerHTML='<div class="year-labels"><span id="yearPct"></span><span id="yearLeft"></span></div><div class="year-track"><div id="yearFill" class="year-fill"></div><div id="yearCheck" class="year-check"></div></div><div class="year-ends"><span>1 Jan</span><span id="yearEnd"></span></div>';var mini=card(grid,null,'home-mini');renderMini(mini);var right=card(grid,'Today’s schedule','home-schedule');var cd=data.calendar||{state:'loading'};if(statusMessage(right,cd)){if(cd.partial&&cd.partial.length)add(right,'div','Unavailable · '+cd.partial.join(', '),'note');var events=todayEntries(cd);if(!events.length)add(right,'p','No events today.','empty');events.forEach(function(e,i){var row=tapRow(right,'list-item','schedule',e,dateKey(new Date()));var time=add(row,'div',e.all_day?'All day':localTime(new Date(e.start)),'schedule-time');if(!e.all_day&&e.end)add(time,'small',localTime(new Date(e.end)));var name=add(row,'div',e.name,'schedule-name');name.style.borderLeftColor=eventColor(e,i)[0]});}var tasks=card(grid,'Today’s tasks','home-tasks');renderTasks(tasks);var w=card(grid,null,'home-weather');renderWeather(w);updateProgress();}
function dateKey(d){return d.getFullYear()+'-'+('0'+(d.getMonth()+1)).slice(-2)+'-'+('0'+d.getDate()).slice(-2)}
function localTime(d){return ('0'+d.getHours()).slice(-2)+':'+('0'+d.getMinutes()).slice(-2)}
function upcoming(items){var now=Date.now();return items.filter(function(e){if(e.all_day)return e.day>=dateKey(new Date());if(!e.start)return true;var finish=new Date(e.end||e.start).getTime();return isNaN(finish)||finish>=now})}
function renderTimelineInto(panel,limit){var d=data.calendar||{state:'loading'};if(!statusMessage(panel,d))return;var now=new Date(),today=dateKey(now),startDay=new Date(now.getFullYear(),now.getMonth(),now.getDate()),endDay=new Date(now.getFullYear(),now.getMonth(),now.getDate()+1);var entries=(d.agenda||[]).filter(function(e){if(e.all_day)return e.day===today||(e.start&&e.start<=today&&e.end&&e.end>today);if(!e.start)return e.day===today;var a=new Date(e.start),b=new Date(e.end||e.start);return a<endDay&&(b>startDay||a>=startDay)});if(!entries.length){add(panel,'p','No events today.','empty');return}var scale=add(panel,'div',undefined,'timeline-scale');['00','06','12','18','24'].forEach(function(h){add(scale,'span',h)});entries.slice(0,limit).forEach(function(e,i){var row=add(panel,'div',undefined,'timeline-row');var a=e.start&&!e.all_day?new Date(e.start):null,b=e.end&&!e.all_day?new Date(e.end):null;var valid=a&&!isNaN(a.getTime()),endValid=b&&!isNaN(b.getTime());var t=e.all_day?'All day':valid?localTime(a)+(endValid?' – '+localTime(b):''):e.when||'';add(row,'div',t,'timeline-time');var state=valid&&endValid&&a<=now&&b>now?' live':valid&&(endValid?b:a)<now?' past':'';var ev=add(row,'div',e.name,'timeline-event'+state);if(state===' live')add(ev,'span','NOW','timeline-tag');if(valid&&endValid&&b>a){var left=Math.max(0,Math.min(100,(a-startDay)/(endDay-startDay)*100));var right=Math.max(left,Math.min(100,(b-startDay)/(endDay-startDay)*100));var tr=add(ev,'div',undefined,'timeline-track');var bar=add(tr,'div',undefined,'timeline-bar');bar.style.left=left+'%';bar.style.width=(right-left)+'%'}});if(entries.length>limit)add(panel,'p','Open Timeline for all '+entries.length+' events.','note')}
function renderTimeline(){var p=card(content,'Today’s timeline','timeline-full');var subtitle=add(p,'div',new Date().toLocaleDateString([],{weekday:'long',day:'numeric',month:'long'}),'timeline-summary');var cd=data.calendar||{state:'loading'};if(!statusMessage(p,cd))return;var entries=todayEntries(cd);if(!entries.length){add(p,'p','No events today.','empty');return;}var wrap=add(p,'div',undefined,'timeline-chart');var inner=add(wrap,'div',undefined,'timeline-chart-inner');var axis=add(inner,'div',undefined,'time-axis');var lanes=add(inner,'div',undefined,'timeline-lanes');var grid=add(lanes,'div',undefined,'time-grid');for(var i=0;i<=24;i++){var major=i%6===0;var t=add(axis,'span',('0'+i).slice(-2)+(major?':00':''),major?'major':'');t.style.left=i/24*100+'%';var line=add(grid,'i',undefined,major?'major':'');line.style.left=i/24*100+'%'}add(grid,'div',undefined,'current-line');var now=new Date(),ds=new Date(now.getFullYear(),now.getMonth(),now.getDate()),de=new Date(now.getFullYear(),now.getMonth(),now.getDate()+1);entries.forEach(function(e,j){var a=new Date(e.start),b=new Date(e.end||e.start),start=e.all_day?0:Math.max(0,Math.min(100,(a-ds)/(de-ds)*100)),end=e.all_day?100:Math.max(start,Math.min(100,(b-ds)/(de-ds)*100));var c=eventColor(e,j);var lane=add(lanes,'div',undefined,'event-lane');lane.classList.toggle('is-finished',isComplete('schedule',e,today));var label=add(lane,'div',e.name,'lane-caption');add(label,'small',e.all_day?'All day':localTime(a)+' – '+(b>=de?'24:00':localTime(b)));var plot=add(lane,'div',undefined,'lane-plot');var block=add(plot,'button',undefined,'timed-block'+(!e.all_day&&b<now?' passed':'')+(end===start?' instant':''));block.style.left=start+'%';block.style.width=(end-start)+'%';block.style.setProperty('--event-color',c[0]);block.style.setProperty('--event-bg',c[1]);block.title=e.name+' · '+(e.all_day?'All day':localTime(a)+' – '+(b>=de?'24:00':localTime(b)));block.onclick=function(){subtitle.textContent=block.title};add(block,'span',e.name)});lanes.style.minHeight=Math.max(210,entries.length*58)+'px';updateProgress();}
function renderAgenda(panel,limit){var d=data.calendar||{state:'loading'}; if(!statusMessage(panel,d)) return; var items=upcoming(d.agenda||d.items||[]); if(!items.length){add(panel,'p','No upcoming events.','empty'); return;} items.slice(0,limit).forEach(function(e){var row=add(panel,'div',undefined,'list-item'); add(row,'div',e.name); add(row,'div',e.when,'muted');});}
function renderTrelloLists(parent,small){var d=data.trello||{state:'loading'}; if(!statusMessage(parent,d)) return; var lists=d.lists||[]; if(!lists.length){add(parent,'p','No open lists.','empty'); return;} var board=add(parent,'div',undefined,'trello-board'); lists.slice(0,small?2:100).forEach(function(l){var col=add(board,'section',undefined,'card trello-list'); add(col,'h3',l.name+' ('+l.cards.length+')'); (l.cards||[]).slice(0,small?4:200).forEach(function(c){var row=add(col,'div',undefined,'trello-card'+(c.done?' done':'')); add(row,'div',c.name);if(c.due&&!isNaN(Date.parse(c.due))&&isComplete('trello',{id:c.id,name:c.name,list:l.name},dateKey(new Date(c.due))))row.classList.add('is-finished'); if(c.due){add(row,'div',(c.done?'Completed · ':'Due · ')+new Date(c.due).toLocaleString(),'muted');}}); if(!(l.cards||[]).length) add(col,'p','No cards.','empty');});}
function renderTrello(){var grid=add(content,'div',undefined,'cards'); var board=card(grid,'Trello board','span-12'); renderTrelloLists(board,false);}
function renderAI(){var grid=add(content,'div',undefined,'cards'); var c=card(grid,'AI assistant','span-12'); add(c,'p','AI integrations not connected.','note');}
function field(parent,label,type,id,placeholder){var wrap=add(parent,'div'); add(wrap,'label',label,'label').htmlFor=id; var inp=document.createElement(type==='textarea'?'textarea':'input'); if(type!=='textarea') inp.type=type||'text'; inp.autocomplete='off'; inp.spellcheck=false; if(/pin/i.test(id))inp.inputMode='numeric'; inp.id=id; if(placeholder) inp.placeholder=placeholder; wrap.appendChild(inp); return inp;}
function saveJson(url,obj,cb){var xhr=new XMLHttpRequest(); xhr.open('POST',url);
 if(url==='/api/computer'){
    xhr.timeout=obj.action==='start'?30000:9000;
    xhr.ontimeout=function(){cb({ok:false,error:'Tablet did not respond. Check the built-in dashboard and try again.'},0)};
 } xhr.setRequestHeader('Content-Type','application/json'); xhr.onload=function(){try{cb(JSON.parse(xhr.responseText||'{}'),xhr.status)}catch(e){cb({ok:false,error:'Bad response'},xhr.status)}}; xhr.onerror=function(){cb({ok:false,error:'Network error'},0)}; xhr.send(JSON.stringify(obj));}
function option(box,label,key,options){
 var row=add(box,'div',undefined,'option');add(row,'strong',label);
 segments(row,options,pref[key],function(v){
   pref[key]=v;
   if(key==='radius'){radius=v;city='Muscat'}
   if(key==='layer')layer=v;
   applyPrefs();tick();
   var note=document.getElementById('prefNote');
   try{profileStore.setItem('fire_display_v7',JSON.stringify(pref));note.textContent='Saved on this device';note.className='success'}
   catch(e){note.textContent='Storage unavailable · Changes last until reload';note.className='error'}
 },label)
}
var updateState=null, updateBusy=false, updateConfirm='', updateChecking=false;
function updateRequest(cb){
 var x=new XMLHttpRequest();x.open('GET','/api/update/status');x.timeout=5000;
 x.onload=function(){try{cb(x.status===200?JSON.parse(x.responseText):null)}catch(e){cb(null)}};
 x.onerror=x.ontimeout=function(){cb(null)};x.send()
}
function paintUpdate(){
 var s=updateState||{}, c=s.candidate, result=s.result||{};
 var badge=document.getElementById('updateBadge');
 var installed=installedPanel(), appReady=s.panel_build>(installed||14);
 badge.hidden=!c&&!s.remote&&!appReady&&!updateBusy;badge.textContent=updateBusy?'Updating…':(c?'↑ Update v'+c.version:s.remote?'↑ GitHub':appReady?'↑ Fire Panel':'');
 badge.disabled=updateBusy;
 var current=document.getElementById('updateCurrent');if(!current)return;
 current.textContent=s.version?'Version '+s.version:'Checking…';
 var detail=document.getElementById('updateDetail'),install=document.getElementById('updateInstall'),
     cancel=document.getElementById('updateCancel'),check=document.getElementById('updateCheck');
 var valid=!!c&&s.stable_install&&!updateBusy;
 if(c&&updateConfirm&&updateConfirm!==c.id)updateConfirm='';
 if(!c)updateConfirm='';
 if(updateBusy){detail.textContent='Installing the update and checking the server. Please wait…'}
 else if(!s.version){detail.textContent='Checking Downloads for new releases…'}
 else if(!s.stable_install){detail.textContent='One-time setup needed: run the dashboard as fire_dashboard.py in Termux.'}
 else if(!s.downloads_access){detail.textContent='Downloads is not accessible. Grant Termux storage access first.'}
 else if(c){detail.textContent='Version '+c.version+' available · '+c.name+' ('+Math.ceil(c.size/1024)+' KB)'+(updateConfirm?'\nConfirm that you trust this file. It will run with Termux permissions.':'')}
 else{detail.textContent='No newer dashboard file found in Downloads.'}
 var msg=document.getElementById('updateResult');
 if(!updateBusy){msg.textContent=result.message||'';msg.className=result.state==='installed'?'success':(['failed','rolled_back','interrupted'].indexOf(result.state)>=0?'error':'note')}
 install.hidden=!c||!s.stable_install;install.disabled=!valid;
 install.textContent=updateConfirm?'Confirm installation':(c?'Install v'+c.version:'Install update');
 cancel.hidden=!updateConfirm||updateBusy;
 check.disabled=updateChecking||updateBusy;check.textContent=updateChecking?'Checking…':'Check Downloads';
}
function installedPanel(){
 try{if(window.FirePanel&&window.FirePanel.panelBuild)return Number(window.FirePanel.panelBuild())||0}catch(e){}
 return 0
}
var runningBuild='';
function checkUpdate(){
 if(updateBusy||updateChecking)return;
 updateChecking=true;paintUpdate();
 updateRequest(function(r){updateChecking=false;if(r){if(runningBuild&&r.build&&r.build!==runningBuild&&!habitBusy&&!trackerDirty&&!settingsUnlocked){location.reload();return}if(!runningBuild)runningBuild=r.build;updateState=r}paintUpdate()})
}
function openUpdates(){
 if(tab!=='Settings')fromTab=tab;tab='Settings';section='Updates';updatePage=updateState&&updateState.candidate?'local':'github';content.scrollTop=0;render();checkUpdate()
}
function waitForUpdate(target,attempt){
 updateRequest(function(r){
  if(r&&r.version===target&&r.result&&r.result.state==='installed'){location.reload();return}
  if(r&&r.result&&r.result.target===target&&['rolled_back','failed'].indexOf(r.result.state)>=0){
   updateBusy=false;updateState=r;paintUpdate();return
  }
  if(attempt>=40){updateBusy=false;if(r)updateState=r;paintUpdate();var msg=document.getElementById('updateResult');if(msg){msg.textContent='Could not confirm the restart. Reopen Fire Panel or check dashboard.log in Termux.';msg.className='error'}return}
  setTimeout(function(){waitForUpdate(target,attempt+1)},1500)
 })
}
function installUpdate(){
 var c=updateState&&updateState.candidate;
 if(!c||updateBusy||!settingsUnlocked)return;
 if(updateConfirm!==c.id){updateConfirm=c.id;paintUpdate();return}
 updateConfirm='';updateBusy=true;paintUpdate();
 saveJson('/api/update/install',{token:settingsToken,id:c.id},function(r,status){
  if(r.ok||status===0){setTimeout(function(){waitForUpdate(c.version,0)},1200);return}
  updateBusy=false;paintUpdate();var msg=document.getElementById('updateResult');
  if(msg){msg.textContent=r.error||'Update could not start.';msg.className='error'}
 })
}
var panelBridge=window.FirePanel||null;
if(panelBridge&&panelBridge.appSettings&&panelBridge.userGuide)document.body.classList.add('panel-integrated');
function showFire(pane){
 var wrap=add(pane,'section',undefined,'fire-settings');
 var heading=add(wrap,'div',undefined,'fire-title');
 add(heading,'h3','Amazon Fire OS');
 var state=add(heading,'span','Fire OS','fire-badge');
 var line=add(wrap,'div',undefined,'fire-form');
 var model=add(line,'select');model.setAttribute('aria-label','Fire tablet model');
 var version=add(line,'input');version.placeholder='Fire OS version';version.inputMode='decimal';
 version.setAttribute('aria-label','Installed Fire OS version');
 var msg=add(wrap,'p','Find the model under Device Options → About Fire Tablet. Use the version shown in System Updates.','note');
 var check=button(wrap,'Check Amazon releases','btn small',function(){query(true)});
 var notes=add(wrap,'div',undefined,'fire-notes');
 function query(force){
   if(!settingsUnlocked||!wrap.parentNode)return;
   check.disabled=true;check.textContent='Checking…';
   saveJson('/api/fire/releases',{token:settingsToken,check:force,model:model.value,version:version.value},function(r){
     if(!document.body.contains(wrap))return;
     check.disabled=false;check.textContent='Check Amazon releases';
     if(!r.ok){state.textContent='Check needed';notes.textContent=r.error||'Unable to check.';return}
     clear(model);var first=add(model,'option','Select tablet model');first.value='';
     r.models.forEach(function(m){var opt=add(model,'option',m);opt.value=m});
     model.value=r.model;version.value=r.current;clear(notes);
     state.className='fire-badge';state.textContent='Fire OS';
     if(!r.model)return;
     var v=r.latest, prefix=r.stale?'Cached · ':'';
     if(r.comparison==='newer'){
       state.textContent=prefix+'Update available';state.className+=' available';
       check.textContent='New Fire OS '+v+' · Details';
       var disclosure=add(notes,'details');disclosure.open=force;
       add(disclosure,'summary','Installed '+r.current+'   →   Amazon lists '+v);
       add(disclosure,'p','Amazon describes these releases as general improvements and performance enhancements. Its tablet list provides no change log for this version.','note');
       check.onclick=function(){disclosure.open=!disclosure.open};
       button(notes,'Check again','btn small',function(){query(true)})
     }else{
       check.onclick=function(){query(true)};
       state.textContent=prefix+(r.comparison==='current'?'No newer listing':'Unknown');
       add(notes,'p',v?'Amazon lists Fire OS '+v+' for this model.':'No matching release could be verified for this model.','note')
     }
     if(r.checked)add(notes,'p','Amazon device list · '+r.checked,'note');
     if(r.stale)add(notes,'p','The live check failed. The listing may be out of date.','error');
     if(!r.detected)add(notes,'p','Installed version entered manually. Update it here after installing Fire OS.','note')
   })
 }
 function edit(){check.onclick=function(){query(true)};check.textContent='Check Amazon releases';clear(notes);state.className='fire-badge';state.textContent='Fire OS'}
 version.oninput=model.onchange=edit;
 var controls=add(wrap,'div',undefined,'guard-tools');
 if(panelBridge){
   var badge=add(controls,'p','','note');
   var guard=button(controls,'Manage update blocking','btn small',function(){panelBridge.manageUpdates()});
   var states=add(controls,'div',undefined,'ota-states');
   function refresh(){
     if(!document.body.contains(wrap))return;
     badge.textContent=panelBridge.guardStatus();clear(states);
     if(panelBridge.updaterStates){
       var values=panelBridge.updaterStates().split('|');
       ['Fire OS updater','OTA override','Amazon Appstore'].forEach(function(t,i){
         var row=add(states,'div',undefined,'ota-row');add(row,'b',t);
         add(row,'span',values[i]||'Unknown',/^(Disabled|Local filter active)/.test(values[i])?'filtered':'')
       })
     }else add(states,'span','Install Fire Panel V2 to see individual package states.','note')
   }
   window.displayGuard=refresh;refresh();
   button(controls,'Refresh status','btn small',refresh);
   button(controls,'Open device settings','btn small',function(){panelBridge.deviceSettings()});
 }else add(controls,'p','Open the dashboard in Fire Panel to manage update blocking. A browser cannot control Fire OS.','note');
 wrap.insertBefore(controls,line);
 add(wrap,'p','This checks the public version list only. Blocking future downloads cannot cancel an update already on the tablet. Pausing updates can delay security fixes.','note');
 add(wrap,'p','The optional Windows helper Fire_Updates.cmd can request a pause for this tablet profile. Protected components may refuse.','note');
 add(wrap,'p','For Appstore apps, turn off Automatic Updates in Amazon Appstore settings.','note');
 query(false)
}
// The two-finger recovery menu routes through the dashboard's normal PIN gate.
window.openPanelSection=function(){
 if(!bed.hidden||document.getElementById('addTodo'))return false;
 hideReminder(false);
 if(tab!=='Settings')fromTab=tab;
 section='App';tab='Settings';content.scrollTop=0;render();
 return true
};
function nativePower(){
 try{return panelBridge&&panelBridge.powerInfo?JSON.parse(panelBridge.powerInfo()):null}catch(e){return null}
}
function batteryDetails(){
 var info=nativePower();if(!info||typeof info.level!=='number')return;
 var old=document.getElementById('powerDetails');if(old){old.remove();return}
 var cover=add(document.body,'div',undefined,'power-cover');cover.id='powerDetails';
 var card=add(cover,'section',undefined,'power-sheet');card.setAttribute('role','dialog');card.setAttribute('aria-label','Battery');
 var top=add(card,'div',undefined,'power-top');add(top,'b','Battery');
 function done(){cover.remove();clearTimeout(timeout)}
 var timeout=setTimeout(done,15000);
 button(top,'Close','btn small',done);
 cover.onclick=function(e){if(e.target===cover)done()};
 var row=add(card,'div',undefined,'power-readout');
 var gauge=add(row,'div',undefined,'power-circle');
 var level=Math.max(0,Math.min(100,info.level));
 gauge.style.background='conic-gradient('+(level<=20?'#fac395':'#8ce5c5')+' '+level+'%,#2a3c51 0)';
 add(gauge,'strong',info.level<0?'—':level+'%');
 var text=add(row,'div');
 add(text,'b',info.estimate==='Learning'?'Estimating time left':info.estimate);
 add(text,'p',info.temperature>0?'Battery temperature · '+(info.temperature/10).toFixed(1)+' °C':'Temperature unavailable','note');
 add(card,'p',info.estimate==='Learning'?'Allow at least 10 minutes and a 2% drop on battery.':'Manage reminders in Settings → App → Battery.','note')
}
if(panelBridge&&panelBridge.powerInfo){
 var indicator=document.getElementById('battery');
 indicator.setAttribute('role','button');indicator.setAttribute('tabindex','0');indicator.setAttribute('aria-label','Battery details');
 indicator.onclick=batteryDetails;
 indicator.onkeydown=function(e){if(e.key==='Enter'||e.key===' '){e.preventDefault();batteryDetails()}};
 document.addEventListener('visibilitychange',function(){var c=document.getElementById('powerDetails');if(c&&document.hidden)c.remove()});
}
function deviceForm(root,d,save,which){
 root.textContent='';
 function el(parent,tag,txt,cls){var a=document.createElement(tag);if(cls)a.className=cls;if(txt!==undefined)a.textContent=txt;parent.appendChild(a);return a}
 function row(key,title,vals,suffix){
  var line=el(root,'label',undefined,'fp-row');el(line,'span',title);
  var control=el(line,vals?'select':'input');control.setAttribute('aria-label',title);
  if(vals){
   vals.forEach(function(v){
    var label=v===0?'Off':suffix==='time'?(v>=60?v/60+' min':v+' sec'):v+suffix;
    var opt=el(control,'option',label);opt.value=v
   });
   if(vals.indexOf(d[key])<0)el(control,'option','Custom').value=d[key];
   control.value=d[key]
  }else{control.type='checkbox';control.checked=!!d[key]}
  control.onchange=function(){
   control.disabled=true;
   save(key,vals?Number(control.value):control.checked,function(ok){
    control.disabled=false;if(!ok){if(vals)control.value=d[key];else control.checked=d[key]}
   })
  }
 }
 if(which==='battery'){
  var power=d.power||{},label=power.level>=0?power.level+'%':'Battery';
  if(power.temperature>0)label+='  ·  '+(power.temperature/10).toFixed(1)+' °C';
  if(power.estimate)label+='  ·  '+power.estimate;
  el(root,'div',label,'fp-stat');
  row('low','Low battery',[0,5,10,15,20,25,30,35,40,45,50],'%');
  row('high','High charge',[0,55,60,65,70,75,80,85,90,95,100],'%');
  row('hot','Temperature alert',[0,35,38,40,42,45,48,50],' °C');
  row('shift','Shift pixels while idle');
 }
 if(which==='photos'){
  el(root,'div',d.count+' / 40 photos   ·   '+(d.used/1048576).toFixed(1)+' / 24 MB','fp-stat');
  var track=el(root,'div',undefined,'fp-track');
  el(track,'i').style.width=Math.min(100,Math.max(d.count/40,d.used/25165824)*100)+'%';
  row('photos','Show memories while idle');
  row('interval','Photo duration',[5,10,15,30,60,120,300],' sec');
  row('shuffle','Shuffle photos');row('fill','Fill screen and crop edges');
 }
 if(which==='bedtime'||which==='desktop'){
  el(root,'div','Bedtime','fp-stat');
  row('morning','Wake prompt when power returns');
  row('prompt','Prompt duration',[30,45,60],' sec');
  el(root,'p','Bedtime suspends motion and keeps the screen black.','note');
 }
 if(which==='saver'||which==='desktop'||which==='photos'){
  if(which!=='photos')el(root,'div','Screensaver','fp-stat');
  if(which!=='desktop')row('delay','Start after inactivity',[15,30,60,120,180,300,600,1800],'time');
  if(which!=='photos'){
   row('clockFirst','Show clock first');
   if(d.clockFirst)row('clockMinutes','Clock duration',[1,2,5,10,15,20,30,45,60],' min');
   el(root,'p',d.clockFirst?'Continued inactivity starts the slideshow after the clock. Touch or motion returns to the dashboard.':'Enable the clock to add a stage before your slideshow.','note');
   if(!d.photos||!d.count)el(root,'p','Enable Photo memories and add a photo for the slideshow.','note')
  }
 }
}

var closeComputer=null;
function desktopSettings(box){
 var token=settingsToken,interval,misses=0,ack=0,tracker=0,busy=false,stamp=0,gen=0;
 var card=add(box,'div',undefined,'fp-desk'),running=false,transport='wifi',lastPulse=0;
 var support=add(box,'div',undefined,'fp-desk');
 add(support,'h3','Control this tablet');
 add(support,'p','Use your computer’s keyboard and mouse across the whole tablet. Authorize full control separately from web pairing.','note');
 var method=add(support,'div',undefined,'fp-methods');
 if(panelBridge&&panelBridge.tabletSupport){
   button(method,'Open AnyDesk','btn',function(){
     if(!present())return;
     if(running||busy)stop();
     lockSettings(true);panelBridge.tabletSupport()
   })
 }
 var instructions=add(support,'details');
 add(instructions,'summary','Wireless and USB instructions');
 add(instructions,'p','Wireless · Open AnyDesk on both devices and type the tablet ID on your computer. Approve only your request and the Android screen-sharing prompt. Use the suggested input plugin if supported. End the session inside AnyDesk.');
 add(instructions,'p','USB · Connect a data cable. On Windows put FirePanel_Connect.cmd in the official scrcpy folder, run it and choose 2. Approve this computer on the tablet. Close the mirror and disconnect USB when done.');
 add(support,'p','AnyDesk manages its own session. The dashboard timer and Stop access apply only to the browser.','note');
 var status=add(box,'div','','fp-live');status.setAttribute('role','status');
 function present(){return token===settingsToken&&settingsUnlocked&&document.body.contains(box)&&section==='Advanced'&&tab==='Settings'&&!document.hidden}
 function rest(text){
  clearInterval(interval);clear(card);running=false;busy=false;gen++;
  add(card,'h3','Connect a computer');
  add(card,'p','Use the browser to send photos, exchange tracker CSVs or change settings.','note');
  add(card,'p','Access ends when you leave Advanced, lock Settings or enter Bedtime. The maximum time is five minutes.','note');
  var methodRow=add(card,'div',undefined,'option');
  add(methodRow,'strong','Browser connection');
  var hint=add(card,'p','','note');
  function select(v){
    transport=v;
    hint.textContent=v==='usb'?'Plug the tablet into the PC. Run FirePanel_Connect.cmd and select 1 after starting access.':'Connect both devices to the same private network.';
  }
  segments(methodRow,[['wifi','Wi-Fi'],['usb','USB cable']],transport,select,'Browser connection');select(transport);
  var start=button(card,'Start computer access','btn primary',function(){
   if(!present()||busy)return;
   methodRow.style.display='none';
   busy=true;start.disabled=true;start.textContent='Checking HTTPS…';status.textContent='';
   var n=++gen;
   var view={theme:document.documentElement.getAttribute('data-theme')||'Graphite'};
   ['noticeClose','noticeSeconds','clock','dateStyle','navStyle','barStyle','layout','marks','battery','layer','radius','temp','wind','startup','agenda'].forEach(function(k){view[k]=pref[k]});
   saveJson('/api/computer',{action:'start',transport:transport,token:token,view:view,left:Math.ceil((lockDeadline-Date.now())/1000)},function(r){
    if(n!==gen||!present()){stop();return}
    busy=false;
    if(!r.ok||r.closed){rest(r.error||'Could not open the connection.');return}
    ack=0;tracker=0;misses=0;running=true;renderConnection(r)
   })
  });
  status.textContent=text||'Computer access is off.';card.appendChild(status)
 }
 function receive(res){
  if(res.tracker>tracker){tracker=res.tracker;sync(true);status.textContent='Tracker updated.'}
  if(res.rev>ack&&res.changes){
   if(res.changes.theme&&dashboardThemes[res.changes.theme]){
      applyTheme(res.changes.theme);profileStore.setItem('fire_theme',res.changes.theme);
      var menu=document.querySelector('.theme-select');if(menu)menu.value=res.changes.theme
   }
   Object.keys(res.changes).forEach(function(k){if(Object.prototype.hasOwnProperty.call(defaults,k))pref[k]=res.changes[k]});
   applyPrefs();tick();saveView();enterWeather();ack=res.rev;status.textContent='Display settings received.'
  }
 }
 function stop(){
  if(running||busy)saveJson('/api/computer',{action:'stop',token:token},function(r){if(r.ok)receive(r)});
  rest('Computer access is off.')
 }
 function renderConnection(r){
  clear(card);card.appendChild(status);
  var timer=add(card,'strong','','fp-count');
  add(card,'h3','Computer access');
  add(card,'p',r.usb?'1   Run the Windows USB helper and select 1':'1   Enter this entire address in your computer browser','note');
  add(card,'div',r.url,'pair-url');card.scrollIntoView({block:'start'});
  var state=add(card,'p','','fp-stage');
  var details=add(card,'details');
  add(details,'summary','Compare the certificate fingerprint');
  add(details,'p','Your browser may warn about this local certificate. Compare its SHA-256 fingerprint with the one below before continuing. Stop if they differ.');
  add(details,'code',r.fingerprint);
  var trouble=add(card,'details');
  add(trouble,'summary','Page won’t open?');
  add(trouble,'p',r.usb?'Use a data cable, approve USB debugging on the tablet and keep the helper window open.':'Keep this screen open. Use the entire HTTPS address including the port. Both devices must be on the same private Wi-Fi. Guest isolation or a VPN can block the connection. If Wi-Fi changed, stop and start a new session.');
  var note=add(card,'p','','note'),code=add(card,'div','','pair-code');
  var end=button(card,'Stop access','btn desk-stop',stop);card.insertBefore(end,timer);card.appendChild(status);
  var pending='',review=button(card,'Review photo source','btn primary',function(){
   if(present()&&pending&&panelBridge&&panelBridge.reviewAlbum){var link=pending;stop();panelBridge.reviewAlbum(link)}
  });
  review.style.display='none';
  function update(res){
   if(res.album&&panelBridge&&panelBridge.reviewAlbum){
    pending=res.album;review.style.display='';
    review.textContent='Review link from '+new URL(pending).hostname+' · ends access'
   }
   if(res.ok)receive(res);
   if(!res.ok||res.closed){rest(res.error||'Connection closed.');return}
   stamp=Date.now()+1000*res.left;
   state.textContent=res.paired?'Paired · Browser active':res.opened?'Browser reached · Enter the code':res.reached?'Computer reached tablet · Check the certificate':'HTTPS test passed · Waiting for browser';
   if(panelBridge&&panelBridge.pairingVisible&&Date.now()-lastPulse>8000){panelBridge.pairingVisible();lastPulse=Date.now()}
   note.textContent=res.paired?'Connected  ·  One computer':'2   Enter this one-time code';
   code.textContent=res.paired?'':res.code.slice(0,3)+' '+res.code.slice(3);
   code.hidden=res.paired;
   if(!status.textContent)status.textContent=res.paired?'Changes apply on this tablet.':'Waiting for a computer…';
   if(res.paired&&status.textContent==='Waiting for a computer…')status.textContent='Connected. Changes apply on this tablet.'
  }
  function tickTime(){
   var left=Math.max(0,Math.ceil((stamp-Date.now())/1000));
   timer.textContent=Math.floor(left/60)+':'+('0'+left%60).slice(-2);
   if(!present()||left===0){stop();return}
  }
  update(r);tickTime();
  if(!running)return;
  interval=setInterval(function(){
   tickTime();if(!running||busy)return;busy=true;
   var n=gen;
   saveJson('/api/computer',{action:'poll',token:token,ack:ack},function(res){
    if(gen!==n||!running)return;busy=false;
    if(!res.ok&&!res.closed&&++misses<3){status.textContent='Checking the connection…';return}
    if(res.ok&&misses)status.textContent=res.paired?'Connected. Changes apply on this tablet.':'Waiting for a computer…';
    misses=0;update(res)
   })
  },1300)
 }
 rest();closeComputer=function(){if(running||busy)stop()}
}
document.addEventListener('visibilitychange',function(){if(document.hidden&&closeComputer)closeComputer()});
window.addEventListener('pagehide',function(){if(closeComputer)closeComputer()});
function inlineDevice(wrap){
 if(location.port!=='8787'||!panelBridge||!panelBridge.photoSource){powerButtons(wrap);return}
 var box=add(wrap,'div',undefined,'fp-library'),sectionName='photos',last=null,session=settingsToken;
 var toolbar=add(box,'div',undefined,'fp-methods');
 var actions=add(box,'div'),body=add(box,'div'),msg=add(box,'div','','fp-live');
 var bat=button(toolbar,'Battery','btn',function(){sectionName='battery';paint()});
 var pho=button(toolbar,'Photos','btn',function(){sectionName='photos';paint()});
 var bed=button(toolbar,'Bedtime','btn',function(){sectionName='bedtime';paint()});
 var saver=button(toolbar,'Screensaver','btn',function(){sectionName='saver';paint()});
 msg.setAttribute('role','status');
 function alive(){return document.body.contains(box)&&settingsUnlocked&&session===settingsToken}
 function refresh(change,done){
  saveJson('/api/computer',{action:'device',token:session,change:change||null},function(r){
   if(!alive())return;
   if(!r.ok||!r.device){
     msg.textContent=r.error||'Use Fire Panel V6 to edit these options.';msg.className='fp-live fail';if(done)done(false);return
   }
   last=r.device;if(done)done(true);
   msg.textContent=change?'Saved on this tablet.':'';msg.className='fp-live';paint()
  })
 }
 function paint(){
  bat.className='btn'+(sectionName==='battery'?' primary':'');
  pho.className='btn'+(sectionName==='photos'?' primary':'');
  bed.className='btn'+(sectionName==='bedtime'?' primary':'');
  saver.className='btn'+(sectionName==='saver'?' primary':'');
  clear(actions);if(!last)return;
  deviceForm(body,last,function(k,v,done){refresh({key:k,value:v},done)},sectionName);
  if(sectionName==='photos'){
    add(actions,'h3','Add photos','subhead');
    var list=add(actions,'div',undefined,'fp-methods');
    [['gallery','Choose photos'],['files','Choose files'],['share','Immich Share'],['scan','Scan QR'],['qrfile','QR image'],['link','Link / ZIP / API'],['google','Google Photos'],['immich','Immich'],['nas','NAS folder'],['zip','ZIP album']].forEach(function(item){
     button(list,item[1],'btn',function(){if(alive()&&section==='App')panelBridge.photoSource(item[0])})
    });
    button(list,'Manage album','btn',function(){if(alive()&&section==='App')panelBridge.powerPhotos(true)});
    button(list,'Computer','btn',function(){if(alive())document.querySelector('.setting-menu button[data-tab="Advanced"]').click()});
    add(actions,'p','Scan a photo, album, ZIP, Google Photos, NAS or API link. You can also use Share → Fire Panel photos.','note')
  }else if(sectionName==='battery'){
   add(actions,'p','Low alerts appear on battery, high alerts on power. Temperature depends on Fire OS. The estimate uses recent discharge.','note')
  }
 }
 window.refreshPowerCards=function(){if(alive()&&section==='App')refresh()};
 refresh()
}

function powerButtons(wrap){
 if(!panelBridge||!panelBridge.powerPhotos)return;
 var links=add(wrap,'div',undefined,'power-links');
 function make(title,icon,isPhoto){
   var b=button(links,undefined,'btn power-link',function(){
     if(settingsUnlocked&&tab==='Settings'&&section==='App')panelBridge.powerPhotos(isPhoto)
   });
   b.setAttribute('aria-label',title);
   var item=add(b,'span',undefined,'power-icon');
   item.innerHTML='<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round" stroke-linecap="round">'+icon+'</svg>';
   var label=add(b,'span');add(label,'b',title);var hint=add(label,'small');
   add(b,'span','›','power-next');return hint
 }
 var battery=make('Battery','<rect x="2" y="6" width="17" height="12" rx="3"/><path d="M22 10v4M6 10v4m4-4v4m4-4v4"/>',false);
 var photos=make('Photos','<rect x="3" y="3" width="18" height="18" rx="4"/><circle cx="9" cy="9" r="2"/><path d="m4 18 5-4 3 2 4-5 5 5"/>',true);
 window.refreshPowerCards=function(){
  if(!document.body.contains(wrap)||!settingsUnlocked)return;
  var i=nativePower()||{};
  battery.textContent=(i.temperature>0?(i.temperature/10).toFixed(1)+' °C · ':'')+'Reminders';
  photos.textContent=i.count?i.count+' photos · '+(i.photos?'On':'Off'):'Set up memories'
 };
 window.refreshPowerCards()
}

function appSettings(box){
 var inPanel=!!panelBridge,ready=!!(inPanel&&panelBridge.appSettings&&panelBridge.userGuide);
 var wrap=add(box,'div',undefined,'panel-controls');
 var hero=add(wrap,'div',undefined,'panel-header');
 var mark=add(hero,'div',undefined,'panel-mark');mark.innerHTML=symbol('App');
 var identity=add(hero,'div');
 var version='';
 try{version=inPanel&&panelBridge.panelVersion?' '+panelBridge.panelVersion():''}catch(e){}
 add(identity,'strong','Fire Panel'+version);
 add(identity,'span',ready?'Connected to this tablet':inPanel?'Update to Fire Panel 6':'Browser preview');
 var tip=add(wrap,'p','','note');
 function command(name){
   if(!settingsUnlocked||tab!=='Settings'||section!=='App')return;
   try{panelBridge[name]()}catch(e){tip.textContent='Could not open Fire Panel. Reopen the app and try again.'}
 }
 if(ready){
   var launch=button(hero,'Open app settings','btn primary',function(){command('appSettings')});
   launch.setAttribute('aria-label','Open app settings');
   tip.textContent='Change the URL, camera, display and boot options. Fire Panel may ask for its code.'
 }else{
   tip.textContent=inPanel?'Use the floating gear in this version. Install Fire Panel 6 from Updates to open settings here.':'Open this dashboard in Fire Panel 6 on your tablet for native settings and the offline guide.'
 }
 if(ready&&panelBridge.dashboardFiles){
   var actions=add(wrap,'div',undefined,'panel-local');
   button(actions,'Dashboard files','btn',function(){command('dashboardFiles')});
   if(location.port==='8080'&&panelBridge.moveDashboard){
     button(actions,'Copy to Fire Panel','btn',function(){
       if(!settingsUnlocked||tab!=='Settings'||section!=='App')return;
       var values={};
       ['fire_theme','fire_display_v7','fire_cities_v1','fire_prayers_v1','fire_done_v1','fire_notice_v1'].forEach(function(k){var v=profileStore.getItem(k);if(v)values[k]=v});
       panelBridge.moveDashboard(settingsToken,JSON.stringify(values))
     });
   }
   add(wrap,'p',location.port==='8080'?'External server · Copy settings and history to start inside Fire Panel.':'Built-in server · Import a theme or your own dashboard in Dashboard files.','note')
 }
 inlineDevice(wrap);
 var list=add(wrap,'div',undefined,'panel-rows');
 if(inPanel&&panelBridge.motionSettings&&panelBridge.motionEnabled)motionSettings(list);
 if(ready&&panelBridge.wakePrompt){
   var row=add(list,'div',undefined,'option');var wake=add(row,'div');add(wake,'strong','Power return prompt');
   var value=add(row,'span','','panel-flag');
   window.refreshPanelInfo=function(){
     if(!document.body.contains(box)||!settingsUnlocked)return;
     if(window.refreshPowerCards)window.refreshPowerCards();
     try{var v=panelBridge.wakePrompt();value.textContent=v==='off'?'Off':v+' seconds'}catch(e){value.textContent='Unavailable'}
   };
   window.refreshPanelInfo();
   add(wake,'p','Change the duration in App settings → Bedtime.','note')
 }
 var guide=add(wrap,'div',undefined,'panel-guide');
 var copy=add(guide,'div');add(copy,'strong','Use your own dashboard');
 add(copy,'p','Add Fire Panel links to your web app.','note');
 if(ready)button(guide,'User guide','btn',function(){command('userGuide')});
 else{
   var fallback=add(wrap,'details',undefined,'panel-inline');
   add(fallback,'summary','Integration instructions');
   add(fallback,'p','Set Dashboard URL in Fire Panel to your site. Place these links in its settings menu, then test them in Fire Panel 6.','note');
   add(fallback,'pre','<a href="firepanel://settings">App settings</a>\n<a href="firepanel://guide">User guide</a>');
   add(fallback,'p','To hide the floating gear, add this tag to the page head.','note');
   add(fallback,'pre','<meta name="firepanel-settings" content="integrated">')
 }
 if(ready)add(wrap,'p','Hold two fingers still for two seconds to open the Fire Panel menu.','panel-hint')
}

function motionSettings(box){
 if(!panelBridge)return;
 var panel=add(box,'div',undefined,'option');var info=add(panel,'div');add(info,'strong','Daytime motion wake');
 var b=button(panel,'','btn small',function(){panelBridge.motionSettings()});
 window.displayMotion=function(){b.textContent=panelBridge.motionEnabled()?'On':'Off'};
 window.displayMotion();
 add(info,'p','Wake on motion or touch. Bedtime stops the camera.','note')
}

function gitSettings(pane){
 var wrap=add(pane,'section',undefined,'github');
 var header=add(wrap,'div',undefined,'repo-line');
 var left=add(header,'div'),name=add(left,'b','GitHub'),stamp=add(left,'small','Loading…');
 var check=button(header,'Check for updates now','btn primary',function(){request(dirty?'savecheck':'check')});
 var releases=add(wrap,'div',undefined,'release-pair');
 var dash=add(releases,'div',undefined,'release-line'), dashText=add(dash,'div');
 add(dashText,'strong','Dashboard · v16.2');
 var status=add(dashText,'div','','gh-status');status.setAttribute('role','status');
 var install=button(dash,'Review','btn',function(){
   if(install.textContent==='Confirm install')request('install');else{install.textContent='Confirm install';status.textContent='Install '+stage.label+'? This file will run with Termux permissions.'}
 });
 var mode='notify',channel='releases',minutes=720,stage=null,token=settingsToken,dirty=false,timer,loaded=false;
 var panel=null,panelIssue='',appRunning=false,appMessage='',build=installedPanel();
 var nativeInstall=!!(build&&panelBridge&&panelBridge.installPanel);
 var app=add(releases,'div',undefined,'release-line');
 var appText=add(app,'div'),appTitle=add(appText,'strong','Fire Panel');
 var info=add(appText,'div','','panel-status');info.setAttribute('role','status');
 var actions=add(app,'div',undefined,'panel-buttons');
 var appButton=button(actions,'Update app','btn primary',function(){appAction(nativeInstall?'panel_install':'panel_save')});
 var fallback=button(actions,'Save to Downloads','btn',function(){appAction('panel_save')});
 function showPanel(waiting){
   var label=build?' · v'+panelBridge.panelVersion():'';
   appTitle.textContent='Fire Panel'+label;
   var ready=panel&&(!build?panel.build>=14:panel.build>build);
   var enabled=ready&&!dirty&&(nativeInstall||panel.bootstrap);
   appButton.hidden=!enabled;appButton.disabled=waiting||updateBusy;
   fallback.hidden=!enabled||!nativeInstall||!panel.bootstrap;
   fallback.disabled=appButton.disabled;
   appButton.textContent=appRunning?'Preparing…':nativeInstall?'Update app':'Save to Downloads';
   var note=panelIssue||'Check GitHub to find an app update.';
   if(panel){
     var size=(panel.size/1048576).toFixed(1)+' MB';
     note=ready?'v'+panel.version+' · '+panel.label+' · '+size:'Up to date · build '+build;
     if(!build&&panel.build<14)note='Earlier build on GitHub. Upload FirePanel_V6.2.apk to enable app updates.';
     if(ready&&!nativeInstall)note+=panel.bootstrap?' · Open the saved APK once to enable in-app updates.':' · Open the signed Fire Panel APK from Downloads to update this viewer.';
     if(panelIssue)note+=' · '+panelIssue
   }
   info.textContent=dirty?'Save and check the new source.':appMessage||(waiting?'Checking…':note);
 }
 function appAction(action){
   if(!panel||dirty||appRunning||token!==settingsToken||!settingsUnlocked)return;
   var id=panel.id;
   appRunning=true;appMessage=action==='panel_save'?'Saving to Downloads…':'Preparing the installer…';enable(false);
   saveJson('/api/github',{token:token,action:action,id:id},function(r){
     appRunning=false;
     if(token!==settingsToken||!document.body.contains(wrap))return;
     if(!r.ok)appMessage=r.error||'Could not prepare the APK. Try again.';
     else if(r.file)appMessage='Saved · Open '+r.file+' in Downloads and confirm Update.';
     else{
       try{panelBridge.installPanel(r.ticket,id);appMessage='Confirm Update in Fire OS. If cancelled, tap Update app again.'}
       catch(e){appMessage='Reopen Fire Panel to retry.'}
     }
     enable(false)
   })
 }

 var choices=add(wrap,'div',undefined,'gh-options');
 var confirm=add(wrap,'label',undefined,'trust');
 var trust=add(confirm,'input');trust.type='checkbox';
 add(confirm,'span','I trust this repository. Selected updates may run with Termux permissions and access dashboard data.');
 var access=add(wrap,'details',undefined,'gh-access');
 add(access,'summary','Repository & access');
 var fields=add(access,'div',undefined,'gh-fields');
 var repo=field(fields,'Repository URL','text','gitRepo','https://github.com/owner/repo.git');
 var branch=field(fields,'Branch','text','gitBranch','Auto');
 var path=field(fields,'Dashboard file','text','gitPath','Auto · fire_dashboard.py');
 var credential=field(fields,'Private repository token (optional)','password','gitCredential','Read-only access to this repository');
 credential.autocomplete='new-password';credential.setAttribute('autocapitalize','none');
 var forgetLine=add(access,'label',undefined,'trust');
 var forget=add(forgetLine,'input');forget.type='checkbox';
 add(forgetLine,'span','Remove saved token');
 var resolved=add(access,'p','','note');
 add(access,'p','Attach FirePanel.apk or FirePanel_V6.2.apk to a published release. For commit checks, put the APK in the repository root. Use one APK per release or branch. Cleanup keeps the two newest verified downloads per product in Downloads and FileTransfer.','note');
 add(access,'p','For private repositories, use a fine-grained token limited to this repository with Contents set to Read-only. It stays in private Termux storage.','note');
 var row=add(wrap,'div',undefined,'gh-end');
 var hint=add(row,'div',undefined,'note');
 var save=button(row,'Save settings','btn',function(){request('save')});
 function edit(){dirty=true;trust.checked=false;enable(false)}
 function enable(busy){
   var waiting=busy||!loaded||appRunning;
   showPanel(waiting);
   confirm.hidden=mode!=='auto';
   var confirmNeeded=mode==='auto'&&!trust.checked;
   save.disabled=waiting||confirmNeeded||!dirty;
   check.disabled=waiting||confirmNeeded||updateBusy;
   check.textContent=busy?'Checking…':dirty?'Save & check now':'Check for updates now';
   install.hidden=!stage||dirty;install.disabled=waiting||updateBusy;
   install.textContent=stage?'Install v'+stage.version:'Install';
   fields.querySelectorAll('input').forEach(function(e){e.disabled=waiting});
   choices.querySelectorAll('button').forEach(function(e){e.disabled=waiting});
   trust.disabled=forget.disabled=waiting;
   hint.textContent=dirty?'Unsaved changes':mode==='auto'?'Dashboard installs after Settings locks. Fire Panel needs your approval.':mode==='notify'?'New updates need your confirmation.':'Use the button above to check manually.'
 }
 trust.onchange=function(){enable(false)};
 repo.oninput=branch.oninput=path.oninput=edit;
 credential.oninput=function(){if(credential.value)forget.checked=false;edit()};
 forget.onchange=function(){if(forget.checked)credential.value='';edit()};
 function draw(c){
   name.textContent=c.repo;
   repo.value='https://github.com/'+c.repo+'.git';branch.value=c.branch;path.value=c.path;
   credential.value='';credential.placeholder=c.has_token?'Saved · leave blank to keep':'Read-only token';
   forgetLine.hidden=!c.has_token;forget.checked=false;
   mode=c.mode;minutes=c.minutes;channel=c.channel;clear(choices);
   function pick(title,opts,value,fn){var r=add(choices,'div',undefined,'option');add(r,'strong',title);segments(r,opts,value,fn,title)}
   pick('Track',[['releases','Releases only'],['both','Releases + commits']],channel,function(v){channel=v;edit()});
   pick('Dashboard',[['off','Manual'],['notify','Notify'],['auto','Auto-install']],mode,function(m){mode=m;edit()});
   pick('Check every',[['15','15 min'],['30','30 min'],['60','1 h'],['360','6 h'],['720','12 h'],['1440','24 h']],String(minutes),function(n){minutes=Number(n);dirty=true;enable(false)});
   trust.checked=c.mode==='auto';dirty=false;loaded=true
 }
 function request(action){
   clearTimeout(timer);
   if(token!==settingsToken||tab!=='Settings')return;
   enable(true);
   if(action!=='get')status.textContent='Working…';
   var obj={token:token,action:action,id:stage&&stage.id};
   if(action==='save'||action==='savecheck'){
     Object.assign(obj,{mode:mode,channel:channel,repo:repo.value,branch:branch.value,path:path.value,minutes:minutes,trust:trust.checked,credential:credential.value,forget:forget.checked})
   }
   if(action==='install')updateBusy=true;
   saveJson('/api/github',obj,function(c){
     if(action==='install'){
       if(c.ok){setTimeout(function(){waitForUpdate(c.target,0)},1200);return}
       updateBusy=false
     }
     if(!document.body.contains(wrap))return;
     if(!c.ok){status.textContent=c.error||'Could not check GitHub.';enable(false);return}
     if(action==='save'||action==='savecheck'||!loaded)draw(c);
     stage=c.pending;panel=c.panel;panelIssue=c.panel_message;appMessage='';
     resolved.textContent=c.resolved?'Following '+c.resolved:'Leave both fields blank to detect the default branch and dashboard file.';
     status.textContent=c.busy?(c.channel==='releases'?'Checking published releases…':'Checking releases and commits…'):c.message;
     stamp.textContent=(c.checked?'Last check · '+c.checked:'No checks yet')+(c.next_check?'   /   Next · '+c.next_check:'');
     enable(c.busy);
     if(c.busy)timer=setTimeout(function(){if(document.body.contains(wrap)&&!dirty)request('get')},950);
     else checkUpdate()
   })
 }
 enable(true);request('get')
}

var updatePage='github';
function renderUpdatePane(pane){
 var tabs=add(pane,'div',undefined,'update-tabs');
 var pages={github:add(pane,'div'),local:add(pane,'div'),fire:add(pane,'div')};
 function show(k){
  updatePage=k;
  Object.keys(pages).forEach(function(id){pages[id].hidden=id!==k});
  if(k==='fire'&&window.displayGuard)window.displayGuard();
  if(k==='local')checkUpdate()
 }
 segments(tabs,location.port==='8787'?[['github','GitHub'],['fire','Fire OS']]:[['github','GitHub'],['local','Downloads'],['fire','Fire OS']],updatePage,show,'Update source');
 gitSettings(pages.github);
 var local=pages.local;
 var line=add(local,'div',undefined,'update-version');
 add(line,'strong','Installed dashboard');add(line,'span','Checking…').id='updateCurrent';
 add(local,'p','','update-detail').id='updateDetail';
 add(local,'p','Save fire_dashboard_vNN.py in the Fire tablet’s Download folder. Local files always require your approval.','note');
 var row=add(local,'div',undefined,'row wrap update-controls');
 button(row,'Check Downloads','btn',checkUpdate).id='updateCheck';
 button(row,'Install update','btn primary',installUpdate).id='updateInstall';
 button(row,'Cancel','btn',function(){updateConfirm='';paintUpdate()}).id='updateCancel';
 add(pane,'p','','note').id='updateResult';
 paintUpdate();showFire(pages.fire);show(updatePage)
}

var handlePin=null,fromTab='Home';
function showGate(){
 var root=add(content,'section',undefined,'pin-screen');
 root.setAttribute('aria-label','Dashboard settings');
 var top=add(root,'div',undefined,'pin-top');
 var back=button(top,undefined,'pin-back',close);
 back.innerHTML='<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 5l-7 7 7 7"/></svg>Back';
 var clock=add(top,'span',headerTime(new Date()),'pin-clock');
 var grid=add(root,'div',undefined,'pin-grid'),left=add(grid,'div',undefined,'pin-info');
 var emblem=add(left,'div',undefined,'pin-icon');emblem.innerHTML=symbol('PIN');
 var label=add(left,'div','Dashboard settings','pin-label');
 var title=add(left,'h1');
 var dots=add(left,'div',undefined,'pin-dots');dots.setAttribute('role','status');
 var note=add(left,'div','','pin-note');note.setAttribute('aria-live','polite');
 var right=add(grid,'div',undefined,'pin-pad');
 var digits='',first='',message='',sending=false;
 function close(){
   if(sending)return;
   if(first){first='';digits='';message='';paint();return}
   if(lockScope==='advanced'&&pinSet){section=lastPublic;render();return}
   tab=fromTab;lockSettings(false);render()
 }
 function paint(){
   title.textContent=pinSet?'Enter PIN':first?'Confirm PIN':'Create PIN';
   clear(dots);
   for(var i=0;i<Math.max(pinSet&&pref.autoPIN==='on'?pinLength:0,6,digits.length);i++)add(dots,'i',undefined,i<digits.length?'filled':'');
   dots.setAttribute('aria-label',digits.length+' digits entered');
   note.textContent=message||(first?'Enter the same PIN again.':pinSet?'Enter your settings PIN to continue.':'Choose a PIN with 6 to 12 digits.');
   note.className='pin-note'+(message?' pin-error':'');
   submit.disabled=digits.length<6||sending;
   submit.firstChild.textContent=sending?'Checking…':pinSet?'Unlock settings':first?'Save PIN':'Continue'
 }
 function key(k){
   if(sending)return;
   message='';
   if(k==='Backspace')digits=digits.slice(0,-1);
   else if(k==='Clear')digits='';
   else if(k==='Enter'){
     if(digits.length<6){message='Enter at least 6 digits.';paint();return}
     if(!pinSet&&!first){first=digits;digits='';paint();return}
     if(!pinSet&&first!==digits){message='PINs differ. Repeat the first PIN or go back.';digits='';paint();return}
     sending=true;paint();
     saveJson('/api/settings/'+(pinSet?'unlock':'set-pin'),pinSet?{pin:digits}:{new_pin:digits},function(r){
       if(r.ok)pinLength=digits.length;
       digits='';sending=false;
       if(!document.body.contains(root)){if(r.token)saveJson('/api/settings/lock',{token:r.token},function(){});return}
       if(r.ok){first='';pinSet=true;opened(r);return}
       message=r.error||'Try again.';paint()
     });return
   }else if(digits.length<12&&/^[0-9]$/.test(k)){
     digits+=k;
     if(pinSet&&pref.autoPIN==='on'&&pinLength>=6&&digits.length===pinLength){key('Enter');return}
   }
   paint()
 }
 ['1','2','3','4','5','6','7','8','9','Clear','0','Backspace'].forEach(function(k){
   var b=button(right,k,'pin-key'+(k.length>1?' pin-fn':''),function(){key(k)});
   if(k==='Backspace'){b.setAttribute('aria-label','Backspace');b.innerHTML='<svg width="30" height="26" viewBox="0 0 28 24" fill="none" stroke="currentColor" stroke-linejoin="round" stroke-linecap="round" stroke-width="1.7"><path d="M11 4h13a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H11L2 12Z M14 9l6 6m-6 0 6-6"/></svg>'}
 });
 var submit=button(right,undefined,'pin-submit',function(){key('Enter')});
 add(submit,'span');add(submit,'span','→','pin-arr').setAttribute('aria-hidden','true');paint();
 handlePin=function(e){
   if(e.ctrlKey||e.metaKey||e.altKey)return;
   if(e.key==='Escape'){e.preventDefault();close();return}
   if(e.key==='Enter'&&e.target.tagName==='BUTTON'&&!digits)return;
   if(/^[0-9]$/.test(e.key)||e.key==='Enter'||e.key==='Backspace'||e.key==='Delete'){
     e.preventDefault();if(!e.repeat)key(e.key==='Delete'?'Clear':e.key)
   }
 }
}
document.addEventListener('keydown',function(e){if(handlePin)handlePin(e)});

function renderSettings(){
 if(closeComputer){closeComputer();closeComputer=null}
 if(needPin()){showGate();return}
 var wrap=add(content,'div',undefined,'control-room');
 var head=add(wrap,'div',undefined,'control-head');add(head,'h2','Settings');
 if(settingsUnlocked)button(head,'Lock settings','btn small',function(){lockSettings(true)});
 else button(head,'Unlock advanced','btn small',function(){section='Connections';render()});
 var grid=add(wrap,'div',undefined,'controls-grid');
 var menu=add(grid,'div',undefined,'setting-menu'),box=card(grid,null,'setting-pane');
 var panels=['Display','Weather','App','Advanced','Connections','PIN','Updates','Tracker','Faith'];
 panels.forEach(function(t,i){
   var b=button(menu,undefined,section===t?'current':'',function(){
     if(section===t)return;
     if(section==='Advanced'&&closeComputer){closeComputer();section=t;content.scrollTop=0;render();return}
     if(t==='App'&&window.refreshPowerCards)setTimeout(window.refreshPowerCards,0);
     section=t;content.scrollTop=0;box.scrollTop=0;
     if(needPin()){render();return}
     if(!advanced(t))lastPublic=t;
     Array.prototype.forEach.call(menu.children,function(el){el.classList.toggle('current',el===b)});
     Array.prototype.forEach.call(box.children,function(el,j){el.hidden=j!==i})
   });
   b.setAttribute('data-tab',t);add(b,'span').innerHTML=symbol(t);add(b,'b',t);
   if(!settingsUnlocked&&advanced(t)){
     b.classList.add('locked-pane');b.setAttribute('aria-label',t+' · PIN required');
     add(b,'i').innerHTML='<svg viewBox="0 0 24 24" width="15" height="15" stroke="currentColor" fill="none" stroke-width="2"><rect x="5" y="10" width="14" height="11" rx="3"/><path d="M8 10V7a4 4 0 0 1 8 0v3"/></svg>'
   }
 });
 function pane(title,subtitle){
   var node=add(box,'div',undefined,'subpane');node.hidden=title!==section;
   add(node,'h2',title);if(subtitle)add(node,'p',subtitle,'note');return node
 }
 var disp=pane('Display','Choose how this dashboard opens and looks.');
 var toggle=[['show','Show'],['hide','Hide']];
 function sub(p,t){
   var icons={'Startup & navigation':'Display','Status bar':'Timeline','Home & calendar':'Calendar','When Weather opens':'Weather','Units':'Thermometer','Change PIN':'PIN'};
   var h=add(p,'h3',undefined,'subhead fp-heading');add(h,'i').innerHTML=symbol(icons[t]||'Settings');add(h,'span',t)
 }
 themePicker(disp);
 sub(disp,'Startup & navigation');
 option(disp,'Open on','startup',[['Home','Home'],['Calendar','Calendar'],['Weather','Weather'],['Tracker','Tracker']]);
 option(disp,'Sidebar','navStyle',[['full','Icons + labels'],['icons','Icons only']]);
 sub(disp,'Status bar');
 option(disp,'Date','dateStyle',[['long','Full'],['short','Short'],['off','Hide']]);
 option(disp,'Clock format','clock',[['auto','Device'],['12','12 h'],['24','24 h']]);

 option(disp,'Refresh & sleep','barStyle',[['both','Icons + text'],['icons','Icons only']]);
 option(disp,'Battery indicator','battery',toggle);
 option(disp,'Refresh animation','motion',[['on','On'],['off','Off']]);

 sub(disp,'Home & calendar');
 option(disp,'Home layout','layout',[['wide','Wider progress'],['even','Equal tiles']]);
 option(disp,'Home habit marks','marks',toggle);
 option(disp,'Agenda spacing','agenda',[['relaxed','Relaxed'],['compact','Compact']]);
 var weather=pane('Weather','Map centred on Muscat. All forecast times use Gulf Standard Time.');
 sub(weather,'When Weather opens');
 option(weather,'Starting layer','layer',[['rain','Rain'],['chance','Precip. %'],['wind','Wind'],['temp','Temperature']]);
 option(weather,'Map radius','radius',scales);
 option(weather,'Forecast time','forecast',[['0','Now'],['1','+1 h'],['3','+3 h'],['6','+6 h'],['12','+12 h']]);
 add(weather,'p','Precipitation probability starts at the next hour when Now is selected.','note');
 option(weather,'City values','values',toggle);
 option(weather,'Map colours','intensity',[['soft','Soft'],['normal','Normal'],['bold','Bold']]);
 sub(weather,'Units');
 option(weather,'Temperature','temp',[['C','°C'],['F','°F']]);
 option(weather,'Wind speed','wind',[['km/h','km/h'],['m/s','m/s'],['mph','mph']]);

 
 var note=add(wrap,'div','Preferences save automatically on this browser.','note');note.id='prefNote';note.setAttribute('role','status');
 if(!settingsUnlocked){
   ['App','Advanced','Connections','PIN','Updates','Tracker'].forEach(function(t){var inert=add(box,'div');inert.hidden=true});
   faithSettings(pane('Faith','Choose the tradition and daily practices you want to see.'));
   return
 }
 appSettings(pane('App',''));
 desktopSettings(pane('Advanced','Temporary access for a computer on your network.'));
 var integrations=pane('Connections','Only fill in the values you want to change. Saved credentials stay hidden.');
 var pinCard=pane('PIN','Settings also lock when you leave. A new timeout applies the next time you unlock.');
 scopePicker(pinCard);
 option(pinCard,'Auto-submit PIN','autoPIN',[['on','On'],['off','Off']]);
 add(pinCard,'p','Automatically check the PIN after the last digit. The PIN length is learned on the first successful unlock.','note');
 option(pinCard,'Lock after','lockAfter',[['60','1 min'],['120','2 min'],['300','5 min']]);
 sub(pinCard,'Change PIN');
 var updatesPane=pane('Updates','Fire Dashboard v16.2 · App installs require Fire OS confirmation.');renderUpdatePane(updatesPane);
 renderCSV(pane('Tracker','Preview a CSV before adding it to your local history.'));
 faithSettings(pane('Faith','Choose the tradition and daily practices you want to see.'));
 connections141(integrations);completionSettings(integrations);

  todoSetup(integrations);
 var forms=add(integrations,'div',undefined,'settings-grid'); var left=add(forms,'div',undefined,'stack'); var right=add(forms,'div',undefined,'stack'); field(left,'Trello board ID / short link','text','cfgBoard','Leave blank to keep current value'); field(right,'Trello API key','password','cfgKey','Leave blank to keep current value'); field(right,'Trello read-only token','password','cfgToken','Leave blank to keep current value'); var msg=add(integrations,'div',''); var row=add(integrations,'div',undefined,'row wrap'); var saveBtn=add(row,'button','Save integrations','btn primary');  saveBtn.onclick=function(){saveJson('/api/settings/update',{token:settingsToken,trello_board:document.getElementById('cfgBoard').value,trello_key:document.getElementById('cfgKey').value,trello_token:document.getElementById('cfgToken').value},function(r){if(r.ok){msg.textContent='Saved. Refreshing data…';msg.className='success';monthGeneration++;monthViews={};monthPending={}; sync(true);  document.getElementById('cfgBoard').value=''; document.getElementById('cfgKey').value=''; document.getElementById('cfgToken').value='';} else {msg.textContent=r.error||'Save failed.';msg.className='error';}})}; 
  field(pinCard,'Current PIN','password','oldPin','Required'); field(pinCard,'New PIN','password','nextPin','6–12 digits'); field(pinCard,'Confirm new PIN','password','nextPin2','Repeat new PIN'); var msg2=add(pinCard,'div',''); var pinBtn=add(pinCard,'button','Change PIN','btn wide'); pinBtn.onclick=function(){var oldp=document.getElementById('oldPin').value; var n1=document.getElementById('nextPin').value; var n2=document.getElementById('nextPin2').value; if(!/^\d{6,12}$/.test(n1)){msg2.textContent='New PIN must contain 6–12 digits.';msg2.className='error';return} if(n1!==n2){msg2.textContent='New PINs do not match.';msg2.className='error';return} saveJson('/api/settings/change-pin',{token:settingsToken,pin:oldp,new_pin:n1},function(r){if(r.ok){pinLength=n1.length;lockSettings(true);}else{msg2.textContent=r.error||'PIN change failed.';msg2.className='error';}})};
}
 function render(){if(closeComputer&&tab!=='Settings'){closeComputer();closeComputer=null}handlePin=null;queueReminder();document.body.classList.toggle('pin-active',tab==='Settings'&&needPin());if(dateObserver){dateObserver.disconnect();dateObserver=null}relayout=null;renderTabs(); clear(content); syncText(); if(tab==='Home') renderHome(); else if(tab==='Faith')renderFaith(false); else if(tab==='Calendar') renderCalendar(); else if(tab==='Timeline') renderTimeline(); else if(tab==='Weather') renderAtlas(); else if(tab==='Trello') renderTrello(); else if(tab==='Tracker') renderTracker(); else if(tab==='AI') renderAI(); else renderSettings();}
 function renderQuiet(){var top=content.scrollTop;var panels=content.querySelectorAll('.home-grid>.card,.trello-board,.agenda-scroll,.month-card,.place-list');var offsets=[];for(var i=0;i<panels.length;i++)offsets.push([panels[i].scrollTop,panels[i].scrollLeft]);render();content.scrollTop=top;panels=content.querySelectorAll('.home-grid>.card,.trello-board,.agenda-scroll,.month-card,.place-list');for(var j=0;j<panels.length&&j<offsets.length;j++){panels[j].scrollTop=offsets[j][0];panels[j].scrollLeft=offsets[j][1]}}
 var minuteKey=''; function tick(){var d=new Date();var m=dateKey(d)+' '+localTime(d);if(minuteKey&&minuteKey!==m&&(tab==='Faith'||tab==='Home'||tab==='Timeline'||tab==='Calendar'||(tab==='Tracker'&&!trackerDirty&&minuteKey.slice(0,10)!==m.slice(0,10))))renderQuiet();minuteKey=m; document.getElementById('clock').textContent=headerTime(d); var pc=document.querySelector('.pin-clock');if(pc)pc.textContent=headerTime(d);document.getElementById('date').textContent=d.toLocaleDateString([],pref.dateStyle==='short'?{weekday:'short',day:'numeric',month:'short'}:{weekday:'long',day:'numeric',month:'long',year:'numeric'}); updateProgress(); }
 var previous='',manualBusy=false;
 window.addEventListener('pageshow',function(e){if(e.persisted)location.reload()});
 document.addEventListener('visibilitychange',function(){if(!document.hidden)sync(false)});
 function sync(force,done){if(manualBusy&&!done)return;var xhr=new XMLHttpRequest(); xhr.open('GET','/api/state'+(done?'?refresh=1&t='+Date.now():force?('?t='+(Date.now())):''));xhr.timeout=45000; xhr.onload=function(){ if(xhr.status===423){location.replace('/');return} if(xhr.status===200){ try{ var payload=JSON.parse(xhr.responseText); var text=JSON.stringify(payload); if(text!==previous || force){ previous=text; data=payload.data||{}; var scope=payload.meta.lock_scope==='advanced'?'advanced':'all';var changed=pinSet!==!!payload.meta.pin_set||(!settingsUnlocked&&scope!==lockScope);if(!settingsUnlocked)lockScope=scope; var firstHabits=!habitState.start;var habitsChanged=JSON.stringify(habitState)!==JSON.stringify(payload.meta.habits||habitState);if(!habitBusy)habitState=payload.meta.habits||habitState; pinSet=!!payload.meta.pin_set;pinLength=payload.meta.pin_length||0; syncText(); if((tab!=='Settings'&&tab!=='Tracker')||changed||(tab==='Tracker'&&firstHabits)||(tab==='Tracker'&&habitsChanged&&!habitBusy&&!trackerDirty&&document.activeElement.tagName!=='INPUT'&&document.activeElement.tagName!=='TEXTAREA'))renderQuiet(); } if(done)done(!payload.meta.refresh_pending&&Object.keys(payload.data||{}).every(function(k){return ['ok','unconfigured','not_configured','missing'].indexOf(payload.data[k].state)>=0;})); }catch(e){if(done)done(false)} }else if(done)done(false); };xhr.onerror=xhr.ontimeout=function(){if(done)done(false)}; xhr.send() }
 var browserBattery=false;function showBattery(level,charging){var known=typeof level==='number'&&isFinite(level)&&level>=0&&level<=100;var fill=document.getElementById('batteryFill');fill.style.width=(known?level:0)+'%';fill.style.background=known&&level<=15?'#ff9299':'#82e4b3';document.getElementById('batteryText').textContent=(known?Math.round(level)+'%':'—%')+(charging===true?' ⚡':'');document.getElementById('battery').title=known?(charging===true?'Charging':'Battery level'):'Battery reading unavailable'}function batteryPoll(){var panel=nativePower();if(panel&&panel.level>=0){browserBattery=true;showBattery(panel.level,panel.plugged);if(window.refreshPowerCards)window.refreshPowerCards();return}if(browserBattery)return;var x=new XMLHttpRequest();x.open('GET','/api/battery');x.onload=function(){try{var b=JSON.parse(x.responseText);if(!browserBattery)showBattery(b.level,b.charging)}catch(e){}};x.send()}if(!(panelBridge&&panelBridge.powerInfo)&&navigator.getBattery){try{navigator.getBattery().then(function(b){function read(){if(typeof b.level==='number'&&isFinite(b.level)){browserBattery=true;showBattery(b.level*100,b.charging)}}read();b.addEventListener('levelchange',read);b.addEventListener('chargingchange',read)},batteryPoll)}catch(e){batteryPoll()}}batteryPoll();setInterval(batteryPoll,60000);document.getElementById('settingsBtn').onclick=function(){if(tab==='Settings'){lockSettings(false);tab='Home'}else{fromTab=tab;tab='Settings';section=lastPublic='Display'}content.scrollTop=0;render()};var refreshTimer;document.getElementById('refreshBtn').onclick=function(){if(manualBusy)return;if(tab==='Faith'){clear(content);renderFaith(true)}manualBusy=true;clearTimeout(refreshTimer);var b=this,l=document.getElementById('refreshLabel');b.disabled=true;b.className='btn small refreshing';l.textContent='Syncing…';var started=Date.now();if(tab==='Calendar')monthRequest(true);if(tab==='Weather'){loadMap(true);renderQuiet()}batteryPoll();sync(true,function(ok){setTimeout(function(){manualBusy=false;b.disabled=false;b.className='btn small '+(ok?'refresh-ok':'refresh-error');l.textContent=ok?'Updated':'Check sync';refreshTimer=setTimeout(function(){b.className='btn small';l.textContent='Refresh'},2500)},Math.max(0,500-(Date.now()-started)))})}; document.getElementById('updateBadge').onclick=openUpdates;if(tabs.indexOf(pref.startup)>=0)tab=pref.startup;if(tab==='Weather')enterWeather();applyPrefs();tick(); render(); checkUpdate();setInterval(checkUpdate,30000); sync(true);setTimeout(function(){sync(false)},2000);setInterval(function(){if(tab==='Weather')loadMap(false)},60000); setInterval(tick,1000);beginReminders(); setInterval(function(){sync(false)},10000);
})();</script></body></html>'''


# Themes are data only. Never insert user CSS, markup or JavaScript.
BASE_COLORS={'bg': '#0b0c10', 'panel': '#17191f', 'panel2': '#242832', 'line': '#3a414d', 'text': '#ffffff', 'muted': '#c0c8d4', 'blue': '#9bc3ff', 'blue2': '#234c83', 'good': '#82e4b3', 'warn': '#ffcf70', 'danger': '#ff9299', 'header': '#101217', 'rail': '#111318', 'tile': '#1b1e25', 'accent': '#305681', 'outline': '#658bb8'}
# Generated from the five companion theme files so a script-only update works too.
BUNDLED_THEMES={'Glacier': {'bg': '#eaf1f8', 'panel': '#ffffff', 'panel2': '#e1edf9', 'line': '#c5d5e6', 'text': '#142c43', 'muted': '#476079', 'blue': '#145eb5', 'blue2': '#cce4ff', 'good': '#0b786a', 'warn': '#8e5406', 'danger': '#ad3049', 'header': '#f7fbff', 'rail': '#f5faff', 'tile': '#f2f7fd', 'accent': '#c0dcf9', 'outline': '#6e9acb'}, 'Linen': {'bg': '#f4efe5', 'panel': '#fffdf7', 'panel2': '#f5ecdc', 'line': '#ded1be', 'text': '#352a28', 'muted': '#68564e', 'blue': '#9d4326', 'blue2': '#ffdfc8', 'good': '#286e55', 'warn': '#8a5304', 'danger': '#a73343', 'header': '#fffaf0', 'rail': '#faf5eb', 'tile': '#f8f2e7', 'accent': '#f5d3b5', 'outline': '#c48360'}, 'Evergreen': {'bg': '#081410', 'panel': '#10231d', 'panel2': '#1b342a', 'line': '#325046', 'text': '#effbf3', 'muted': '#aacbbb', 'blue': '#80e4ae', 'blue2': '#21563f', 'good': '#74d7d2', 'warn': '#f2c981', 'danger': '#ff9b9e', 'header': '#0c1c16', 'rail': '#0b1914', 'tile': '#152b23', 'accent': '#246047', 'outline': '#488b6b'}, 'Midnight': {'bg': '#0d0b1a', 'panel': '#19162a', 'panel2': '#282341', 'line': '#3e3859', 'text': '#f5f2ff', 'muted': '#c0bada', 'blue': '#c2a4ff', 'blue2': '#493578', 'good': '#75dcd7', 'warn': '#f7cc92', 'danger': '#ff9fb2', 'header': '#120f21', 'rail': '#130f23', 'tile': '#201c34', 'accent': '#573f88', 'outline': '#8875c9'}, 'Pure Black': {'bg': '#000000', 'panel': '#000000', 'panel2': '#101010', 'line': '#303030', 'text': '#ffffff', 'muted': '#bcbcbc', 'blue': '#eaeaea', 'blue2': '#242424', 'good': '#a3e6c2', 'warn': '#ffd684', 'danger': '#ff9b9b', 'header': '#000000', 'rail': '#000000', 'tile': '#000000', 'accent': '#303030', 'outline': '#818181'}}
def theme_options():
    options={'Graphite':BASE_COLORS,**BUNDLED_THEMES}
    here=Path(__file__).resolve().parent
    for folder in dict.fromkeys([here,here/'themes',ROOT/'themes']):
        try:
            files=sorted(folder.glob('*.theme.json'))[:48]
        except OSError:continue
        for file in files:
            try:
                if file.is_symlink() or not file.is_file() or file.stat().st_size>16384:continue
                item=json.loads(file.read_text('utf-8-sig'))
                name=item['name'];colors=item['colors']
                if not isinstance(name,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9 _-]{0,31}',name):continue
                if not isinstance(colors,dict) or not colors or not set(colors)<=set(BASE_COLORS):continue
                if not all(isinstance(v,str) and re.fullmatch('#[a-fA-F0-9]{6}',v) for v in colors.values()):continue
                options[name]=dict(options['Graphite'],**colors)
            except (OSError,ValueError,KeyError,TypeError,RecursionError):continue
    return options

def dashboard_page():
    options=theme_options()
    palette=json.dumps(options,separators=(',',':'))
    page=HTML.replace('/*THEME_OPTIONS*/{}',palette,1)
    view=json.dumps({k:v for k,v in read_json(VIEW_FILE).items() if k in VIEW_KEYS},ensure_ascii=True).replace('<',chr(92)+'u003c')
    page=page.replace("/*PROFILE_TOKEN*/''",json.dumps(VIEW_NONCE),1).replace('/*PROFILE_DATA*/{}',view,1)
    if IN_PANEL:
        page=page.replace('http://127.0.0.1:8080/google/',ORIGIN+'/google/')
        page=page.replace('Termux permissions','Fire Panel permissions').replace('private Termux','private Fire Panel')
        page=page.replace('Reopen Fire Panel or check dashboard.log in Termux.','Reopen Fire Panel and check the installed version.')
        page=page.replace('Cleanup keeps the two newest verified downloads per product in Downloads and FileTransfer.', 'Fire Panel keeps the previous script for rollback and uses its own storage.')
    return page

def portable_data():
    # Explicit PIN-protected device transfer. Never export staged code or server caches.
    items={}
    for file in [CONFIG,HABITS,MS_FILE,GFILE,FIRE_PREF,GH_FILE,VIEW_FILE]:
        if vault.read(file.name) is not None and len(str(vault.read(file.name)))<=2*1024*1024:
            data=read_json(file)
            if file==GH_FILE:
                data=dict(data,pending=None,panel=None,seen={},mode='notify' if data.get('mode')=='auto' else data.get('mode','off'))
            items[file.name]=data
    return dict(ok=True,items=items)


COMPUTER_PAGE = '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">\n<title>Fire Panel · Computer access</title><style>\n:root{color-scheme:dark;--bg:#0b0c10;--panel:#17191f;--tile:#1b1e25;--panel2:#242832;--line:#363d48;--text:#f8faff;--muted:#acb6c6;--blue:#9bc3ff;--blue2:#234c83;--outline:#658bb8;--good:#82e4b3;--danger:#ff9299}\n*{box-sizing:border-box}body{margin:0;color:var(--text);background:var(--bg);font:16px/1.5 system-ui,sans-serif}\nmain{max-width:1060px;padding:0 26px 42px;margin:auto}\nheader,nav,.line{display:flex;align-items:center;gap:12px;flex-wrap:wrap}header{padding:25px 0;border-bottom:1px solid var(--line);font-size:21px}\n.grow{flex:1}svg{color:var(--blue);flex:none;vertical-align:middle}\nbutton,.pick,select,input{border-radius:12px;padding:11px 17px;font:inherit;color:inherit;border:1px solid var(--line);background:var(--panel2);font-weight:550;cursor:pointer}\nbutton:hover,.pick:hover{border-color:var(--blue)}button:disabled{opacity:.45;cursor:default}.primary,.active{background:var(--blue2);border-color:var(--outline)}\n#pair{margin:clamp(26px,11vh,130px) auto 0;max-width:470px;text-align:center;padding:33px}\nsection,.card{background:var(--panel);border:1px solid var(--line);padding:24px;border-radius:22px}\nh1,h2,h3,p{margin:0}h1{letter-spacing:-.04em;font-size:32px;line-height:1.18;margin:12px 0}\nh2{letter-spacing:-.035em;font-size:24px}p{color:var(--muted);margin:8px 0 16px}small{color:var(--blue);font-weight:650;letter-spacing:.13em}\n#code{display:block;width:100%;font-size:32px;letter-spacing:.3em;text-align:center;padding:12px 4px 12px 14px;font-variant-numeric:tabular-nums;cursor:text}\n#pair button{display:block;width:100%;margin-top:14px}\n#message{font-size:15px;min-height:26px;color:var(--good);padding:6px 0;overflow-wrap:anywhere}\n#time{color:var(--good);font-size:15px;font-variant-numeric:tabular-nums}nav{margin:23px 0 0;gap:8px}\nnav button{background:transparent;border-color:transparent;color:var(--muted)}nav .active{color:white}\n.columns{display:grid;grid-template-columns:minmax(0,1.2fr) minmax(0,1fr);gap:18px;align-items:start}\n#drop{border:2px dashed #526077;background:#12161d;text-align:center;padding:46px 10px;border-radius:17px;margin-top:24px}\n#drop.over{background:#1a3042;border-color:var(--blue)}\n#progress{width:100%;accent-color:var(--blue);margin-top:15px}\n#log{font-size:15px;color:var(--muted);margin:12px 0 0}\n#csv,#images{max-width:100%;font-size:14px}\n#review{background:var(--panel2);padding:18px;border-radius:15px;margin-top:15px}\n#review label{display:block;margin-bottom:12px}\n#review input{width:19px;height:19px;vertical-align:middle;accent-color:var(--blue)}\n#expired{text-align:center;max-width:520px;margin:16vh auto}\n[hidden]{display:none!important}\n@media(max-width:780px){.columns{grid-template-columns:1fr}main{padding:0 12px}section,.card{padding:17px}header{font-size:17px}nav button{padding:10px}h1{font-size:26px}}\n.fp-row{display:flex;align-items:center;justify-content:space-between;gap:12px;border-bottom:1px solid var(--line);padding:9px 0;color:var(--text);min-height:55px;font-size:16px}\n.fp-row select,.fp-row input{font:inherit;max-width:55%;min-height:40px;border:1px solid var(--line);background:var(--panel2);color:var(--text);border-radius:11px;padding:6px 10px;cursor:pointer}\n.fp-row input[type=checkbox]{appearance:none;-webkit-appearance:none;box-sizing:border-box;min-width:50px;width:50px;min-height:29px;height:29px;max-height:29px;display:block;border-radius:22px;padding:3px;margin:6px 0;transition:.18s}\n.fp-row input[type=checkbox]:before{content:\'\';display:block;width:21px;height:21px;border-radius:100%;background:var(--muted);transition:.18s}\n.fp-row input[type=checkbox]:checked{background:var(--blue2);border-color:var(--outline)}\n.fp-row input[type=checkbox]:checked:before{transform:translateX(21px);background:var(--text)}\n.fp-stat{font-size:16px;font-weight:600;color:var(--blue);margin:12px 0 7px}\n.fp-track{background:var(--panel2);height:6px;border-radius:10px;overflow:hidden;margin:10px 0}\n.fp-track i{display:block;background:var(--blue);height:100%;border-radius:10px}\n.fp-library{background:var(--panel);padding:0 0 12px;margin:8px 0 18px}\n.fp-methods{display:grid;grid-template-columns:repeat(auto-fit,minmax(128px,1fr));gap:7px;margin:10px 0 14px}\n.fp-methods .btn{font-size:15px;min-height:46px;white-space:normal;padding:8px}\n.fp-desk{padding:18px;border-radius:18px;border:1px solid var(--line);background:var(--tile);margin-top:13px}\n.fp-desk h3{font-size:21px;margin:0 0 10px}.fp-desk .pair-url{font-weight:650;font-size:clamp(18px,2.6vw,29px);color:var(--blue);overflow-wrap:anywhere;user-select:text}\n.fp-desk .pair-code{font-size:31px;letter-spacing:4px;font-variant-numeric:tabular-nums;font-weight:bold;margin-bottom:14px}\n.fp-desk details{font-size:15px;color:var(--muted);margin:14px 0;line-height:1.55;overflow-wrap:anywhere}\n.fp-desk summary{cursor:pointer;color:var(--blue);padding:7px 0}\n.fp-desk button{min-height:46px}.fp-desk .desk-stop{float:right;min-height:38px;color:var(--danger);margin:-4px 0 0 12px}.fp-desk .fp-count{padding-top:5px}.fp-desk h3+p{clear:both}.fp-desk .pair-code{margin-bottom:0}\n.fp-desk .fp-count{float:right;color:var(--good);font-variant-numeric:tabular-nums}\n.fp-live{color:var(--muted);font-size:15px;line-height:1.5;min-height:22px}\n.fp-live.fail{color:var(--danger)}\n.panel-controls .fp-library .note{line-height:1.5;margin:10px 0}\n#folderButton{margin:6px}@media(max-width:760px){.setting-menu{grid-template-columns:repeat(3,minmax(0,1fr))}.fp-desk{padding:12px}}\n\nh3.subhead.fp-heading{display:flex;align-items:center;gap:10px;margin:20px 0 5px;color:var(--text);font-size:17px;letter-spacing:0;text-transform:none}\n.fp-heading i{display:grid;place-items:center;flex:none;background:var(--blue2);border-radius:11px;width:34px;height:34px;color:var(--blue)}\n.fp-heading svg{width:20px;height:20px}\n\n</style></head><body><main>\n<header><svg width="33" height="33" viewBox="0 0 32 32" stroke="currentColor" fill="none" stroke-width="2"><rect x="2" y="5" width="28" height="22" rx="5"/><path d="M8 11h9v10H8zM21 12h4m-4 4h4m-4 4h4"/></svg><b class="grow">Fire Panel</b><span id="time">Local connection</span><button id="stop" hidden>Disconnect</button></header>\n<section id="pair"><small>COMPUTER ACCESS</small><h1>Connect to your tablet</h1><p>Enter the six digits shown in Advanced settings. Keep that screen open.</p>\n<input id="code" aria-label="One-time code" inputmode="numeric" maxlength="6" autocomplete="off" placeholder="000000" autofocus><button class="primary" id="connect">Connect</button><p id="error" role="alert"></p></section>\n<section hidden id="expired"><h2>Connection closed</h2><p>Start a new session from Advanced settings on the tablet.</p></section>\n<div hidden id="work">\n<nav><button data-page="photos" class="active">Photos</button><button data-page="tracker">Tracker</button><button data-page="settings">Settings</button></nav>\n<div id="message" role="status"></div>\n<div id="photos" class="columns">\n<section><small>PHOTO MEMORIES</small><h1>Send to the slideshow</h1><p>Choose several photos at once. The browser makes smaller copies before sending them to the tablet.</p>\n<div id="drop"><svg width="52" height="52" viewBox="0 0 48 48" stroke="currentColor" fill="none" stroke-width="2"><rect x="5" y="5" width="38" height="38" rx="9"/><circle cx="16" cy="16" r="4"/><path d="m6 35 11-11 7 7 7-11 11 14"/></svg><h2>Drop photos here</h2><p>JPEG, PNG or WebP</p><button class="primary" id="pick">Choose photos</button><button id="folderButton">Choose folder</button><input hidden type="file" id="folder" webkitdirectory multiple><input hidden id="images" type="file" accept="image/jpeg,image/png,image/webp" multiple></div>\n<h2>Send a photo source</h2><p>Paste a photo, ZIP, Google Photos, Immich, WebDAV or JSON API link. Review it on the tablet. Enter passwords and tokens only there. Localhost links require Wi-Fi mode.</p>\n<input id="albumURL" type="url" autocomplete="off" aria-label="Album link" placeholder="https://photos.example/share/…" style="width:100%;margin-bottom:10px"><button id="sendAlbum">Send link to tablet</button>\n<progress id="progress" hidden></progress><div id="log" role="status"></div>\n</section>\n<section><h2>Slideshow</h2><div id="slide"></div><div id="stages"></div></section>\n</div>\n<div id="tracker" class="columns" hidden>\n<section><small>HABIT TRACKER</small><h1>Import CSV</h1><p>Choose a CSV to preview the dates and any conflicts. Blue means avoided and red means did it.</p>\n<input type="file" id="csv" accept=".csv,text/csv"><div id="review" hidden><strong id="period"></strong><p id="totals"></p><label><input id="replace" type="checkbox"> Replace conflicting dates</label><button class="primary" id="apply">Import dates</button></div></section>\n<section><h2>Export your history</h2><p>Save explicitly recorded dates as a CSV. Unmarked days stay unmarked.</p><button id="export">Download tracker.csv</button><p>Use the same format for your next import.</p><pre>date,status\n2026-01-01,blue\n2026-01-02,red</pre></section>\n</div>\n<div id="settings" class="columns" hidden><section><h2>Dashboard</h2><p>Changes sync while Advanced stays open.</p><div id="display"></div></section><section><h2>Battery and idle display</h2><div id="power"></div></section></div>\n</div></main><script>\n\'use strict\';\nfunction deviceForm(root,d,save,which){\n root.textContent=\'\';\n function el(parent,tag,txt,cls){var a=document.createElement(tag);if(cls)a.className=cls;if(txt!==undefined)a.textContent=txt;parent.appendChild(a);return a}\n function row(key,title,vals,suffix){\n  var line=el(root,\'label\',undefined,\'fp-row\');el(line,\'span\',title);\n  var control=el(line,vals?\'select\':\'input\');control.setAttribute(\'aria-label\',title);\n  if(vals){\n   vals.forEach(function(v){\n    var label=v===0?\'Off\':suffix===\'time\'?(v>=60?v/60+\' min\':v+\' sec\'):v+suffix;\n    var opt=el(control,\'option\',label);opt.value=v\n   });\n   if(vals.indexOf(d[key])<0)el(control,\'option\',\'Custom\').value=d[key];\n   control.value=d[key]\n  }else{control.type=\'checkbox\';control.checked=!!d[key]}\n  control.onchange=function(){\n   control.disabled=true;\n   save(key,vals?Number(control.value):control.checked,function(ok){\n    control.disabled=false;if(!ok){if(vals)control.value=d[key];else control.checked=d[key]}\n   })\n  }\n }\n if(which===\'battery\'){\n  var power=d.power||{},label=power.level>=0?power.level+\'%\':\'Battery\';\n  if(power.temperature>0)label+=\'  ·  \'+(power.temperature/10).toFixed(1)+\' °C\';\n  if(power.estimate)label+=\'  ·  \'+power.estimate;\n  el(root,\'div\',label,\'fp-stat\');\n  row(\'low\',\'Low battery\',[0,5,10,15,20,25,30,35,40,45,50],\'%\');\n  row(\'high\',\'High charge\',[0,55,60,65,70,75,80,85,90,95,100],\'%\');\n  row(\'hot\',\'Temperature alert\',[0,35,38,40,42,45,48,50],\' °C\');\n  row(\'shift\',\'Shift pixels while idle\');\n }\n if(which===\'photos\'){\n  el(root,\'div\',d.count+\' / 40 photos   ·   \'+(d.used/1048576).toFixed(1)+\' / 24 MB\',\'fp-stat\');\n  var track=el(root,\'div\',undefined,\'fp-track\');\n  el(track,\'i\').style.width=Math.min(100,Math.max(d.count/40,d.used/25165824)*100)+\'%\';\n  row(\'photos\',\'Show memories while idle\');\n  row(\'interval\',\'Photo duration\',[5,10,15,30,60,120,300],\' sec\');\n  row(\'shuffle\',\'Shuffle photos\');row(\'fill\',\'Fill screen and crop edges\');\n }\n if(which===\'bedtime\'||which===\'desktop\'){\n  el(root,\'div\',\'Bedtime\',\'fp-stat\');\n  row(\'morning\',\'Wake prompt when power returns\');\n  row(\'prompt\',\'Prompt duration\',[30,45,60],\' sec\');\n  el(root,\'p\',\'Bedtime suspends motion and keeps the screen black.\',\'note\');\n }\n if(which===\'saver\'||which===\'desktop\'||which===\'photos\'){\n  if(which!==\'photos\')el(root,\'div\',\'Screensaver\',\'fp-stat\');\n  if(which!==\'desktop\')row(\'delay\',\'Start after inactivity\',[15,30,60,120,180,300,600,1800],\'time\');\n  if(which!==\'photos\'){\n   row(\'clockFirst\',\'Show clock first\');\n   if(d.clockFirst)row(\'clockMinutes\',\'Clock duration\',[1,2,5,10,15,20,30,45,60],\' min\');\n   el(root,\'p\',d.clockFirst?\'Continued inactivity starts the slideshow after the clock. Touch or motion returns to the dashboard.\':\'Enable the clock to add a stage before your slideshow.\',\'note\');\n   if(!d.photos||!d.count)el(root,\'p\',\'Enable Photo memories and add a photo for the slideshow.\',\'note\')\n  }\n }\n}\n\nconst $=id=>document.getElementById(id);\nlet token=\'\',dead=false,deadline=0,task=null,pendingCSV=null,connected=false;\nfunction note(msg,bad=false){$(\'message\').textContent=msg;$(\'message\').style.color=bad?\'var(--danger)\':\'var(--good)\'}\nfunction expire(){\n if(dead)return;dead=true;token=\'\';pendingCSV=null;clearInterval(task);\n $(\'time\').textContent=\'Offline\';$(\'pair\').remove();$(\'stop\').hidden=true;$(\'work\').remove();$(\'expired\').hidden=false\n}\nasync function send(path,obj){\n if(dead)throw Error(\'Closed\');\n const headers={\'Content-Type\':path===\'/photo\'?\'application/octet-stream\':\'application/json\'};\n if(token)headers.Authorization=token;\n const res=await fetch(path,{method:\'POST\',headers,body:path===\'/photo\'?obj:JSON.stringify(obj),cache:\'no-store\',credentials:\'omit\',redirect:\'error\'});\n if(res.status===403){expire();throw Error(\'Closed\')}\n const data=await res.json();\n if(!res.ok||!data.ok)throw Error(data.error||\'Try again.\');\n return data\n}\n$(\'sendAlbum\').onclick=async()=>{\n try{await action(\'album\',{url:$(\'albumURL\').value.trim()});$(\'albumURL\').value=\'\';note(\'Review the link in Advanced on your tablet to finish importing.\')}\n catch(e){error(e)}\n};\nfunction action(action,body={}){return send(\'/action\',{...body,action})}\nfunction error(e){if(!dead)note(e.message||\'Connection interrupted.\',true)}\nconst displayRows=[\n [\'theme\',\'Theme\',[\'Graphite\',\'Glacier\',\'Linen\',\'Evergreen\',\'Midnight\',\'Pure Black\']],\n [\'noticeClose\',\'Full-screen prayer reminders\',\'auto tap button\',\'Auto-close|Tap anywhere|Dismiss button\'],\n [\'noticeSeconds\',\'Auto-close after\',\'10 30 45 60 120\',\'10 sec|30 sec|45 sec|1 min|2 min\'],\n [\'startup\',\'Open on\',\'Home Calendar Weather Tracker\'],[\'clock\',\'Clock format\',\'auto 12 24\',\'Device|12 hour|24 hour\'],\n [\'dateStyle\',\'Date\',\'long short off\',\'Long|Short|Hide\'],[\'barStyle\',\'Refresh and sleep\',\'both icons\',\'Icons + labels|Icons only\'],\n [\'navStyle\',\'Sidebar\',\'full icons\',\'Icons + labels|Icons only\'],[\'layout\',\'Home layout\',\'wide even\',\'Wider progress|Equal tiles\'],\n [\'marks\',\'Home habit marks\',\'show hide\',\'Show|Hide\'],[\'battery\',\'Battery indicator\',\'show hide\',\'Show|Hide\'],[\'agenda\',\'Agenda\',\'relaxed compact\',\'Relaxed|Compact\'],\n [\'layer\',\'Weather layer\',\'rain chance temp wind\',\'Rain|Precipitation|Temperature|Wind\'],[\'radius\',\'Radius\',\'500 5000\',\'500 km|5,000 km\'],\n [\'temp\',\'Temperature\',\'C F\',\'°C|°F\'],[\'wind\',\'Wind speed\',\'km/h m/s mph\']];\nfunction drawDevice(device){\n if(!device){\n  $(\'power\').textContent=\'Use Fire Panel V6 for battery controls.\';$(\'photos\').hidden=true;\n  document.querySelector(\'[data-page=photos]\').hidden=true;\n  document.querySelector(\'[data-page=tracker]\').click();return\n }\n function change(key,value,done){\n  action(\'device\',{key,value}).then(r=>{done(true);drawDevice(r.device);note(\'Saved on the tablet.\')}).catch(e=>{done(false);error(e)})\n }\n deviceForm($(\'slide\'),device,change,\'photos\');\n deviceForm($(\'stages\'),device,change,\'desktop\');\n deviceForm($(\'power\'),device,change,\'battery\')\n}\nfunction draw(state){\n drawDevice(state.device);\n for(const [key,label,values,labels] of displayRows){\n  const row=document.createElement(\'label\'),select=document.createElement(\'select\');\n  row.className=\'fp-row\';row.textContent=label;select.setAttribute(\'aria-label\',label);\n  (Array.isArray(values)?values:values.split(\' \')).forEach((v,i)=>select.add(new Option(labels?labels.split(\'|\')[i]:v,v)));\n  select.value=state.view[key];row.append(select);$(\'display\').append(row);\n  select.onchange=async()=>{\n   select.disabled=true;\n   try{await action(\'view\',{values:{[key]:select.value}});state.view[key]=select.value;note(\'Sent to the tablet.\')}\n   catch(e){select.value=state.view[key];error(e)}finally{select.disabled=false}\n  }\n }\n}\nfunction clock(){\n const remaining=Math.ceil((deadline-Date.now())/1000);\n if(remaining<=0){expire();return}\n $(\'time\').textContent=\'●  Connected   \'+Math.floor(remaining/60)+\':\'+String(remaining%60).padStart(2,\'0\')\n}\n$(\'code\').addEventListener(\'keydown\',e=>{if(e.key===\'Enter\')$(\'connect\').click()});\n$(\'connect\').onclick=async()=>{\n const code=$(\'code\').value.trim();if(!/^\\d{6}$/.test(code)){$(\'error\').textContent=\'Enter all six digits.\';return}\n $(\'connect\').disabled=true;\n try{\n  const res=await send(\'/pair\',{code});token=res.token;$(\'code\').value=\'\';\n  const state=await action(\'state\');\n  deadline=Date.now()+state.left*1000;draw(state);connected=true;\n  $(\'pair\').hidden=true;$(\'stop\').hidden=false;$(\'work\').hidden=false;\n  clock();let n=0,misses=0,pinging=false;\n  task=setInterval(async()=>{clock();if(dead||++n%3||pinging)return;pinging=true;\n    try{const check=await action(\'ping\');deadline=Date.now()+check.left*1000;if(misses)note(\'Reconnected.\');misses=0}\n    catch(e){if(dead||++misses>=3)expire();else note(\'Wi-Fi interrupted. Reconnecting…\',true)}finally{pinging=false}\n  },1000)\n }catch(e){if(token){expire()}else if(!dead){$(\'error\').textContent=e.message;$(\'connect\').disabled=false;$(\'code\').select()}}\n};\n$(\'code\').onkeydown=e=>{if(e.key===\'Enter\')$(\'connect\').click()};\n$(\'stop\').onclick=async()=>{try{await action(\'close\')}finally{expire()}};\nwindow.addEventListener(\'pagehide\',()=>{if(token&&!dead)fetch(\'/action\',{method:\'POST\',headers:{\'Content-Type\':\'application/json\',Authorization:token},body:\'{"action":"close"}\',keepalive:true}).catch(()=>{})});\nfor(const b of document.querySelectorAll(\'[data-page]\'))b.onclick=()=>{\n for(const tab of document.querySelectorAll(\'[data-page]\')){\n  $(tab.dataset.page).hidden=tab!==b;tab.classList.toggle(\'active\',tab===b)\n }note(\'\')\n};\n$(\'export\').onclick=async()=>{\n try{\n  const {csv}=await action(\'export\');\n  const href=URL.createObjectURL(new Blob([csv],{type:\'text/csv;charset=utf-8\'}));\n  const a=document.createElement(\'a\');a.download=\'tracker.csv\';a.href=href;a.click();setTimeout(()=>URL.revokeObjectURL(href),5000);\n  note(\'CSV prepared.\')\n }catch(e){error(e)}\n};\n$(\'csv\').onchange=async()=>{\n const file=$(\'csv\').files[0];pendingCSV=null;$(\'review\').hidden=true;\n if(!file)return;if(file.size>262144)return note(\'Choose a file under 256 KB.\',true);\n try{\n  const text=await file.text(),r=await action(\'preview\',{text});\n  if($(\'csv\').files[0]!==file)return;\n  pendingCSV={text,stamp:r.stamp};$(\'replace\').checked=false;\n  $(\'period\').textContent=r.first+\' — \'+r.last;\n  $(\'totals\').textContent=r.blue+\' avoided · \'+r.red+\' did it · \'+r.new+\' new · \'+r.conflicts+\' conflicts\';\n  $(\'review\').hidden=false;note(\'Preview ready. No dates changed.\')\n }catch(e){error(e)}\n};\n$(\'apply\').onclick=async()=>{\n if(!pendingCSV)return;$(\'apply\').disabled=true;\n try{await action(\'apply\',{...pendingCSV,replace:$(\'replace\').checked});$(\'review\').hidden=true;pendingCSV=null;$(\'csv\').value=\'\';note(\'Tracker saved. Undo is available on the tablet until the next change.\')}\n catch(e){error(e)}finally{if(!dead)$(\'apply\').disabled=false}\n};\nasync function resize(file){\n if(!/^image\\/(jpeg|png|webp)$/.test(file.type)||file.size>32*1024*1024)throw Error(\'Unsupported photo\');\n const img=await createImageBitmap(file);\n try{\n  const factor=Math.min(1,1280/Math.max(img.width,img.height)),cv=document.createElement(\'canvas\');\n  cv.width=Math.max(1,Math.round(img.width*factor));cv.height=Math.max(1,Math.round(img.height*factor));\n  const ct=cv.getContext(\'2d\');ct.fillStyle=\'#111\';ct.fillRect(0,0,cv.width,cv.height);ct.drawImage(img,0,0,cv.width,cv.height);\n  const out=await new Promise(resolve=>cv.toBlob(resolve,\'image/jpeg\',.9));if(!out)throw Error(\'Image unavailable\');return out\n }finally{img.close()}\n}\nlet sending=false;\nasync function upload(list){\n if(sending||!list.length)return;\n const files=Array.from(list);sending=true;$(\'pick\').disabled=$(\'folderButton\').disabled=true;let added=0,skipped=0,count=0;\n const bar=$(\'progress\');bar.hidden=false;bar.value=0;bar.max=files.length;\n try{\n  for(const file of files){\n   if(dead)return;\n   $(\'log\').textContent=\'Preparing \'+(count+1)+\' of \'+files.length+\'…\';\n   let blob;try{blob=await resize(file)}catch(e){skipped++;bar.value=++count;continue}\n   const r=await send(\'/photo\',blob);if(dead)return;\n   drawDevice(r.device);bar.value=++count;\n   if(r.status===\'full\'){note(\'The album is full. Manage photos on your tablet.\',true);break}\n   if(r.status===\'added\')added++;else skipped++\n  }\n  if(!dead)$(\'log\').textContent=added+\' added · \'+skipped+\' skipped · \'+(files.length-count)+\' remaining\'\n }catch(e){error(e)}finally{sending=false;if(!dead){$(\'images\').value=\'\';$(\'pick\').disabled=$(\'folderButton\').disabled=false}}\n}\nif(!(\'webkitdirectory\' in $(\'folder\')))$(\'folderButton\').hidden=true;\n$(\'folderButton\').onclick=()=>$(\'folder\').click();\n$(\'folder\').onchange=()=>{\n const all=Array.from($(\'folder\').files).filter(f=>/^image\\/(jpeg|png|webp)$/.test(f.type));\n $(\'folder\').value=\'\';\n if(!all.length)return note(\'No supported images found in this folder.\',true);\n if(confirm(\'Send up to \'+Math.min(all.length,40)+\' photos from this folder and its subfolders?\'))upload(all.slice(0,40))\n};\n$(\'pick\').onclick=()=>$(\'images\').click();\n$(\'images\').onchange=()=>upload($(\'images\').files);\n$(\'drop\').ondragover=e=>{e.preventDefault();$(\'drop\').classList.add(\'over\')};\n$(\'drop\').ondragleave=()=>$(\'drop\').classList.remove(\'over\');\n$(\'drop\').ondrop=e=>{e.preventDefault();$(\'drop\').classList.remove(\'over\');upload(e.dataTransfer.files)};\n</script></body></html>\n'
# Computer access uses a separate, short-lived HTTPS listener. The dashboard stays on loopback.
import tempfile
import ipaddress
import socket
import ssl

def panel_device():
    if IN_PANEL:
        try:
            from java import jclass
            return jclass("local.fire.panel.PanelDevice")
        except Exception:pass
    return None

def wifi_host():
    device=panel_device()
    if device:
        raw=str(device.network())
    elif not IN_PANEL:
        # Route lookup only. No packet is sent by this UDP connect.
        with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:
            s.connect(('192.0.2.1',9))
            raw=s.getsockname()[0]
    else:raise ValueError('Install Fire Panel V6 first.')
    if not raw or not any(ipaddress.ip_address(raw) in ipaddress.ip_network(block) for block in
                          ('192.168.0.0/16','10.0.0.0/8','172.16.0.0/12')):
        raise ValueError('Connect this tablet to a private Wi-Fi network first.')
    return raw

def make_credentials(ip,identity):
    from asn1crypto import x509, keys, pem
    now=dt.datetime.now(dt.timezone.utc)
    name=x509.Name.build({'common_name':'Fire Panel'})
    algo={'algorithm':'sha256_rsa'}
    body=x509.TbsCertificate({
        'version':'v3','serial_number':secrets.randbits(126)+1,
        'signature':algo,'issuer':name,'subject':name,
        'validity':{'not_before':x509.Time({'utc_time':now-dt.timedelta(minutes=5)}),
                    'not_after':x509.Time({'utc_time':now+dt.timedelta(minutes=15)})},
        'subject_public_key_info':keys.PublicKeyInfo.load(base64.b64decode(str(identity.pub()))),
        'extensions':[{'extn_id':'subject_alt_name','extn_value':x509.GeneralNames([x509.GeneralName('ip_address',ip)])},
                      {'extn_id':'basic_constraints','critical':True,'extn_value':x509.BasicConstraints({'ca':False})}]
    })
    signed=identity.sign(base64.b64encode(body.dump()).decode('ascii'))
    der=x509.Certificate({'tbs_certificate':body,'signature_algorithm':algo,
                          'signature_value':base64.b64decode(str(signed))}).dump()
    return pem.armor('CERTIFICATE',der),pem.armor('PRIVATE KEY',base64.b64decode(str(identity.privatePemData())))

def temporary_tls(ip):
    ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version=ssl.TLSVersion.TLSv1_2
    with tempfile.TemporaryDirectory(dir=ROOT) as scratch:
        cert=Path(scratch)/'cert.pem'
        key=Path(scratch)/'key.pem'
        if IN_PANEL:
            from java import jclass
            public,private=make_credentials(ip,jclass("local.fire.panel.PanelDevice$Identity")())
            cert.write_bytes(public);key.write_bytes(private)
        else:
            if not shutil.which('openssl'):raise ValueError('Use the built-in V6 dashboard for computer access or install OpenSSL on this host.')
            subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1',
                            '-subj','/CN=Fire Panel','-addext','subjectAltName=IP:'+ip,
                            '-keyout',str(key),'-out',str(cert)],check=True,timeout=15,capture_output=True)
        ctx.load_cert_chain(str(cert),str(key))
        fp=hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).hexdigest().upper()
        return ctx,' '.join(fp[i:i+4] for i in range(0,len(fp),4)),cert.read_text()

def check_listener(server,certificate):
    # Verify the real HTTPS endpoint using only the certificate created for this session.
    import http.client
    ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cadata=certificate)
    conn=http.client.HTTPSConnection(server.server_name,server.server_port,timeout=4,context=ctx)
    try:
        conn.request('GET','/health')
        resp=conn.getresponse()
        if resp.status!=200 or resp.read(128)!=b'fire-panel-ready':raise OSError('Health check')
    finally:conn.close()


DESK_OPTIONS={
 'clock':['auto','12','24'],'dateStyle':['long','short','off'],'navStyle':['full','icons'],
 'barStyle':['both','icons'],'layout':['wide','even'],'marks':['show','hide'],'battery':['show','hide'],
 'layer':['rain','wind','temp','chance'],'radius':['500','5000'],'temp':['C','F'],'wind':['km/h','m/s','mph'],
 'startup':['Home','Calendar','Weather','Tracker'],'agenda':['relaxed','compact'],
 'theme':['Graphite',*BUNDLED_THEMES],'noticeClose':['auto','tap','button'],'noticeSeconds':['10','30','45','60','120']}
def clean_view(data):
    return {k:v for k,v in data.items() if k in DESK_OPTIONS and v in DESK_OPTIONS[k]} if isinstance(data,dict) else {}

def device_action(change=None):
    d=panel_device()
    if not d:return None
    return json.loads(str(d.state() if change is None else d.change(json.dumps(change))))

class DeskServer(ThreadingHTTPServer):
    daemon_threads=True
    allow_reuse_address=True
    def server_bind(self):
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name,self.server_port=self.server_address[:2]
    def process_request(self,request,address):
        if address[0]!=self.server_name:self.reached=True
        if not self.slots.acquire(False):
            self.shutdown_request(request);return
        try:super().process_request(request,address)
        except Exception:self.slots.release();raise
    def process_request_thread(self,request,address):
        try:
            request.settimeout(12)
            with self.ctx.wrap_socket(request,server_side=True) as tls:
                self.finish_request(tls,address)
                tls.settimeout(.35)
                try:tls.unwrap().close()
                except (OSError,ValueError):pass
        except Exception:pass
        finally:request.close();self.slots.release()
    def handle_error(self,*args):pass
    def active(self):
        now=time.monotonic()
        return (not self.halt.is_set() and not host_stop.is_set() and not sleeping.is_set()
                and not update_started and valid_session(self.owner)
                and now<self.deadline and now-self.heartbeat<20)
    def serve(self):
        try:
            self.timeout=.3
            while self.active():self.handle_request()
        finally:
            self.halt.set()
            self.server_close()
    def end(self):
        self.halt.set()
        self.bearer=None
        self.code=None
    def allowed(self,token):
        return self.active() and self.bearer and hmac.compare_digest(token,self.bearer)
    def status(self,ack):
        with self.mutex:
            self.heartbeat=time.monotonic()
            if ack==self.rev:self.changes={}
            return dict(ok=True,url=self.url,code=self.code,paired=bool(self.bearer),fingerprint=self.fp,
                        usb=self.usb,reached=self.reached,opened=self.page_open,verified=self.verified,
                        left=max(0,math.ceil(self.deadline-time.monotonic())),rev=self.rev,changes=self.changes.copy(),
                        tracker=self.tracker,album=getattr(self,'album',''))

class DeskHandler(BaseHTTPRequestHandler):
    server_version='FirePanel'
    sys_version=''
    def log_message(self,*args):pass
    def respond(self,data,status=200,mime='application/json'):
        body=data if isinstance(data,bytes) else json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type',mime+'; charset=utf-8')
        self.send_header('Content-Length',str(len(body)))
        self.send_header('Cache-Control','no-store')
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Content-Security-Policy',"default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; img-src blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(body)
    def deny(self,message='Access closed. Reconnect from the tablet.',status=403):
        self.respond(dict(ok=False,error=message),status)
    def ready(self):
        return self.server.active() and self.headers.get('Host')==self.server.url[8:]
    def do_GET(self):
        if not self.ready():return self.deny()
        if self.path=='/health':return self.respond(b'fire-panel-ready',mime='text/plain')
        if self.path!='/':return self.deny()
        self.opened=True
        self.server.page_open=True
        self.respond(COMPUTER_PAGE.encode(),mime='text/html')
    def do_POST(self):
        s=self.server
        if not self.ready() or self.headers.get('Origin')!=s.url or self.headers.get('Transfer-Encoding'):return self.deny()
        try:
            if self.path not in ('/pair','/action','/photo'):return self.deny()
            token=self.headers.get('Authorization','')
            if self.path!='/pair' and not s.allowed(token):return self.deny()
            image=self.path=='/photo'
            limit=8388608 if image else 256 if self.path=='/pair' else CSV_LIMIT*2
            if self.headers.get_content_type()!=('application/octet-stream' if image else 'application/json'):return self.deny()
            length=int(self.headers.get('Content-Length','0'))
            if not 0<length<=limit:return self.deny('File too large or empty.',413)
            if image:return self.photo(length,token)
            data=json.loads(self.rfile.read(length))
            if not isinstance(data,dict):return self.deny()
            if self.path=='/pair':
                with s.mutex:
                    if not s.active() or s.bearer or not s.code:return self.deny()
                    if not hmac.compare_digest(str(data.get('code','')),s.code):
                        s.tries+=1
                        if s.tries>=5:s.end()
                        return self.deny('Check the code shown on the tablet.',401)
                    s.bearer='Bearer '+secrets.token_urlsafe(32)
                    s.code=None
                    reply=dict(ok=True,token=s.bearer)
            else:
                with s.mutex:
                    if not s.allowed(token):return self.deny()
                    reply=self.action(data)
            return self.respond(reply)
        except (ValueError,TypeError,csv.Error,UnicodeError,KeyError):
            return self.deny('Please check the selected value or file.',400)
        except Exception:return self.deny('The tablet could not complete this action.',400)
    def photo(self,size,token):
        s=self.server
        device=panel_device()
        if device is None:return self.deny('Use the built-in Fire Panel V6 dashboard.',400)
        if not s.upload.acquire(False):return self.deny('Wait for the current photo to finish.',409)
        try:
            with tempfile.NamedTemporaryFile(prefix='desk-',dir=ROOT.parent) as f:
                while size:
                    if not s.allowed(token):return self.deny()
                    chunk=self.rfile.read(min(size,65536))
                    if not chunk:return self.deny()
                    f.write(chunk);size-=len(chunk)
                f.flush()
                if not s.allowed(token):return self.deny()
                status=str(device.receive(f.name))
            return self.respond(dict(ok=True,status=status,device=device_action()))
        finally:s.upload.release()
    def action(self,data):
        s=self.server
        op=data.get('action')
        if op=='close':s.end();return dict(ok=True)
        if op=='ping':return dict(ok=True,left=max(0,math.ceil(s.deadline-time.monotonic())))
        if op=='album':
            if not panel_device():raise ValueError()
            raw=data.get('url','').strip()
            u=urlsplit(raw)
            if u.scheme not in ('http','https') or not u.hostname or u.username or u.password or u.fragment or len(raw)>4096 or any(ord(c)<33 or c==chr(92) for c in raw):
                return dict(ok=False,error='Use a photo or share URL without account credentials.')
            if u.hostname in ('localhost','127.0.0.1','::1'):
                if getattr(s,'usb',False):return dict(ok=False,error='USB mode needs a reachable album address. To send photos from this computer, choose files directly.')
                raw=u._replace(netloc=self.client_address[0]+(':'+str(u.port) if u.port else '')).geturl()
            if u.scheme=='http':
                try: local=any(ipaddress.ip_address(urlsplit(raw).hostname) in ipaddress.ip_network(b) for b in ('192.168.0.0/16','172.16.0.0/12','10.0.0.0/8'))
                except ValueError:local=False
                if not local:return dict(ok=False,error='Use HTTPS or a private Wi-Fi address.')
            s.album=raw
            return dict(ok=True)
        if op=='view':
            values=clean_view(data.get('values'))
            if not values:raise ValueError()
            s.view.update(values)
            s.changes.update(values)
            s.rev+=1
        elif op=='device':
            if not panel_device():raise ValueError()
            device_action(dict(key=data.get('key'),value=data.get('value')))
        elif op in ('preview','apply','export'):
            with lock:
                if not s.active():raise ValueError()
                if op=='export':
                    stream=io.StringIO()
                    writer=csv.writer(stream)
                    writer.writerow(['date','status'])
                    for k,v in sorted(habits.get('marks',{}).items()):
                        if re.fullmatch(r'\d{4}-\d\d-\d\d',k) and v in ('blue','red'):writer.writerow([k,v])
                    return dict(ok=True,csv=stream.getvalue())
                if not isinstance(data.get('text'),str):raise ValueError()
                try:result=csv_action(data)
                except (UnicodeError,csv.Error):return dict(ok=False,error='Choose a UTF-8 CSV file with date,status columns.')
                except ValueError as error:return dict(ok=False,error=str(error))
                if op=='preview':return result
                s.tracker+=1
                return dict(ok=True)
        elif op!='state':raise ValueError()
        return dict(ok=True,view=s.view.copy(),device=device_action(),left=max(0,math.ceil(s.deadline-time.monotonic())))

desk=None
desk_mutex=threading.Lock()
def close_desk(owner=None):
    global desk
    if desk and (owner is None or owner==desk.owner):
        desk.end()
        desk=None

def desk_action(payload):
    global desk
    token=payload.get('token','')
    if not isinstance(token,str) or not valid_session(token) or sleeping.is_set() or update_started:
        return dict(ok=False,error='Unlock advanced settings again.')
    command=payload.get('action')
    try:
        if command=='device':
            return dict(ok=True,device=device_action(payload.get('change')))
        with desk_mutex:
            if command=='start':
                if desk and desk.active():raise ValueError('Close the previous connection first.')
                usb=payload.get('transport')=='usb'
                ip='127.0.0.1' if usb else wifi_host()
                try:ctx,fp,cert=temporary_tls(ip)
                except Exception as e:
                    return dict(ok=False,error='Certificate setup failed ('+type(e).__name__+'). Check the tablet date and time and use the built-in Fire Panel host.')
                if not valid_session(token) or sleeping.is_set() or host_stop.is_set() or update_started:raise ValueError('Unlock Settings again.')
                try:s=DeskServer((ip,18443 if usb else 8443),DeskHandler)
                except OSError:
                    if usb:raise ValueError('USB port busy. Close the last session and retry in a moment.')
                    try:s=DeskServer((ip,0),DeskHandler)
                    except OSError:raise ValueError('Cannot open the Wi-Fi address. Reconnect Wi-Fi or choose USB.')
                s.usb=usb;s.reached=False;s.page_open=False;s.verified=False
                s.owner=token;s.ctx=ctx;s.fp=fp
                s.deadline=min(sessions[token],time.monotonic()+min(300,max(1,int(payload.get('left',300)))))
                s.heartbeat=time.monotonic()
                s.url='https://'+ip+':'+str(s.server_port)
                s.halt=threading.Event();s.mutex=threading.Lock()
                s.upload=threading.Lock();s.slots=threading.BoundedSemaphore(5)
                s.code='%06d'%secrets.randbelow(1000000);s.bearer=None;s.tries=0
                s.view=clean_view(payload.get('view'));s.changes={};s.rev=0;s.tracker=0
                desk=s
                threading.Thread(target=s.serve,daemon=True).start()
                try:
                    check_listener(s,cert)
                    s.verified=True
                except Exception as e:
                    s.end();desk=None
                    return dict(ok=False,error='Local HTTPS test failed ('+type(e).__name__+'). Check your clock, retry or switch to USB.')
            if not desk or desk.owner!=token:return dict(ok=True,closed=True)
            if not desk.active():
                final=dict(ok=True,closed=True,changes=dict(desk.changes),rev=desk.rev,tracker=desk.tracker)
                close_desk(token)
                return final
            if command=='stop':
                final=dict(ok=True,closed=True,changes=dict(desk.changes),rev=desk.rev,tracker=desk.tracker)
                close_desk(token)
                return final
            if command not in ('start','poll'):raise ValueError('Unknown action.')
            return desk.status(payload.get('ack'))
    except ValueError as err:return dict(ok=False,error=str(err)[:140])
    except (ssl.SSLError,ImportError):return dict(ok=False,error='Could not set up the temporary certificate. Check the tablet clock and reopen Fire Panel.')
    except OSError:return dict(ok=False,error='Wi-Fi address unavailable. Reconnect to your private Wi-Fi and start a new session.')
    except Exception:return dict(ok=False,error='Could not start computer access. Check Wi-Fi and reopen Fire Panel.')


class Handler(BaseHTTPRequestHandler):
    def _check_host(self):
        host = self.headers.get('Host', '')
        return host in ('127.0.0.1:'+str(PORT), 'localhost:'+str(PORT))

    def _send_json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._check_host():
            self.send_error(403)
            return
        if self.path=='/api/panel/apk':
            data=panel_take(self.headers.get('X-Fire-Ticket',''))
            if not data:
                self.send_error(403)
                return
            self.send_response(200)
            self.send_header('Content-Type','application/vnd.android.package-archive')
            self.send_header('Content-Length',str(len(data)))
            self.send_header('Cache-Control','no-store')
            self.send_header('X-Content-Type-Options','nosniff')
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == '/':
            body = (SLEEP_HTML if sleeping.is_set() else dashboard_page()).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)
        elif sleeping.is_set() and self.path!='/api/update/health':
            self._send_json({'sleeping':True},423)
        elif self.path.startswith(('/google/start?','/google/callback?')):
            try:
                target=google_login(self.path)
                if target:
                    self.send_response(302)
                    self.send_header('Location',target)
                    self.send_header('Referrer-Policy','no-referrer')
                    self.send_header('Cache-Control','no-store')
                    self.end_headers()
                    return
                msg=b'Google Tasks connected. You can close this page and return to the dashboard.'
            except Exception:
                msg=b'Google sign-in did not finish. Unlock Settings and prepare a new sign-in link.'
            self.send_response(200)
            self.send_header('Content-Type','text/plain')
            self.send_header('Referrer-Policy','no-referrer')
            self.send_header('Content-Length',str(len(msg)))
            self.send_header('Cache-Control','no-store')
            self.end_headers();self.wfile.write(msg)
        elif self.path.startswith('/api/month?month='):
            raw = self.path.split('=',1)[1]
            if not re.fullmatch(r'\d{4}-\d{2}', raw):
                self._send_json({'state':'error'},400); return
            try:
                month = dt.date.fromisoformat(raw+'-01')
                if not 1900 <= month.year <= 2100: raise ValueError()
            except ValueError:
                self._send_json({'state':'error'},400); return
            with lock:rows=calendars()
            key = hashlib.sha256(json.dumps(rows,sort_keys=True).encode()).hexdigest() + ':' + raw
            try:
                result = calendar_data(month, rows)
                if result.get('state') == 'ok':
                    result['updated'] = dt.datetime.now().astimezone().strftime('%d %b %H:%M')
                    with lock:
                        if calendars()==rows:
                            month_cache.pop(key,None)
                            month_cache[key] = result
                            while len(month_cache)>12: month_cache.pop(next(iter(month_cache)))
                            save_json(MONTH_CACHE,month_cache)
            except Exception:
                with lock:
                    result = dict(month_cache[key],state='stale') if key in month_cache else {'state':'error'}
            self._send_json(result)
        elif re.fullmatch(r'/api/weather/(500|5000)(?:\?refresh=1)?',self.path):
            radius = int(self.path.split('?')[0].rsplit('/',1)[1])
            self._send_json(region_data(radius, self.path.endswith('?refresh=1')))
        elif self.path == '/api/update/health':
            self._send_json({'version': DASHBOARD_VERSION})
        elif self.path == '/api/update/status':
            self._send_json(update_status())
        elif self.path == '/api/battery':
            self._send_json(battery_data())
        elif self.path.startswith('/api/state'):
            force = 'refresh=1' in self.path.split('?', 1)[-1].split('&')
            workers = []
            if google_account and (force or time.monotonic()-google_last>=300):
                worker=threading.Thread(target=google_sync,args=(force,),daemon=True)
                worker.start();workers.append(worker)
            if ms_account.get('refresh') and (force or time.monotonic()-ms_last>=180):
                worker = threading.Thread(target=ms_sync,args=(force,),daemon=True)
                worker.start()
                workers.append(worker)
            for name in sources:
                worker = threading.Thread(target=update, args=(name, force), daemon=True)
                worker.start()
                workers.append(worker)
            if force:
                for worker in workers: worker.join()
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    with lock:
                        if not busy: break
                    time.sleep(.1)
            with lock:
                state = {n: results.get(n, dict(cache[n], state='stale') if n in cache else {'state': 'loading'}) for n in sources}
                state['google']=google_view
                state['todo']=dict(ms_view,sync_done=bool(config.get('sync_done')))
                meta = {'pin_set': pin_configured(config), 'pin_length':config.get('pin_length',0), 'lock_scope':config.get('lock_scope','all'), 'habits': json.loads(json.dumps(habits)), 'refresh_pending': bool(busy)}
            self._send_json({'data': state, 'meta': meta})
        else:
            self.send_error(404)

    def do_POST(self):
        if not self._check_host():
            self.send_error(403)
            return
        if self.headers.get('Origin') not in (ORIGIN,'http://localhost:'+str(PORT)) or self.headers.get('Content-Type','').split(';')[0] != 'application/json':
            self._send_json({'ok':False,'error':'Forbidden'},403); return
        try: length = int(self.headers.get('Content-Length', '0') or '0')
        except ValueError: length = 0
        if not 0 < length <= (2*1024*1024 if self.path=='/api/profile' else CSV_LIMIT*2 if self.path=='/api/tracker/csv' else 16384):
            self._send_json({'ok':False,'error':'Invalid request'},400); return
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode() or '{}')
        except Exception:
            self._send_json({'ok': False, 'error': 'Invalid JSON'}, 400)
            return
        if not isinstance(payload, dict):
            self._send_json({'ok':False,'error':'Invalid request'},400); return
        if sleeping.is_set() and self.path!='/api/bedtime':
            self._send_json({'sleeping':True},423)
            return
        if self.path=='/api/profile':
            try:ok=save_view(payload)
            except Exception:ok=False
            self._send_json({'ok':ok},200 if ok else 400);return
        if self.path=='/api/computer':
            result=desk_action(payload)
            self._send_json(result,200 if result.get('ok') else 400);return
        if self.path=='/api/panel/transfer':
            with lock, GH_MUTEX:
                if IN_PANEL or not valid_session(str(payload.get('token',''))) or not pin_configured(config):
                    self._send_json({'ok':False},403);return
                data=portable_data()
            self._send_json(data);return
        if self.path in ('/api/google','/api/search-place','/api/jewish-year'):
            if (self.path!='/api/jewish-year'
                    and not (self.path=='/api/search-place' and config.get('lock_scope')=='advanced' and pin_configured(config))
                    and not valid_session(str(payload.get('token','')))):
                self._send_json(dict(ok=False,error='Unlock Settings again.'),403);return
            try:
                result={'/api/google':google_settings,'/api/search-place':search_places,'/api/jewish-year':jewish_year}[self.path](payload)
                self._send_json(result)
            except Exception:
                self._send_json(dict(ok=False,error='Check the client ID and secret.' if self.path=='/api/google' else 'Unable to load this data.'),400)
            return
        if self.path=='/api/faith':
            try:self._send_json(faith_data(payload))
            except (TypeError,ValueError):self._send_json({'ok':False},400)
            return
        if self.path=='/api/github':
            try:
                result=gh_control(payload)
            except (ValueError,OSError) as e:
                self._send_json({'ok':False,'error':str(e)},400)
                return
            try:self._send_json(result)
            finally:
                if payload.get('action')=='install' and result.get('ok'):
                    threading.Thread(target=self.server.shutdown,daemon=True).start()
            return
        if self.path=='/api/fire/releases':
            with lock:
                valid=valid_session(str(payload.get('token','')))
            if not valid:
                self._send_json({'ok':False,'error':'Unlock settings first.'},403)
                return
            try:
                self._send_json(fire_info(payload))
            except (OSError,ValueError):
                self._send_json({'ok':False,'error':'Could not read the release list.'},503)
            return
        if self.path=='/api/todo':
            response,status=ms_request(payload)
            self._send_json(response,status)
            return
        status = 200
        response = {'ok':False,'error':'Unlock settings first'}
        with lock:
            now = time.monotonic()
            for t in list(sessions):
                if not valid_session(t): sessions.pop(t, None)
            token = str(payload.get('token',''))
            if self.path == '/api/bedtime':
                if update_started:
                    status=409; response={'ok':False,'error':'Wait for the update to finish.'}
                elif type(payload.get('sleep')) is not bool:
                    status=400; response={'ok':False,'error':'Invalid mode'}
                else:
                    try:
                        if payload['sleep']:
                            SLEEP_FLAG.touch(mode=0o600)
                            sleeping.set()
                            close_desk()
                            sessions.clear()
                        else:
                            SLEEP_FLAG.unlink(missing_ok=True)
                            sleeping.clear()
                            last.clear()
                        response={'ok':True}
                    except OSError:
                        status=500; response={'ok':False,'error':'Could not save sleep mode.'}
            elif sleeping.is_set():
                status=423; response={'sleeping':True}
            elif self.path == '/api/habits/mark':
                try:
                    response = habit_change(payload)
                except (ValueError, TypeError, OverflowError):
                    status=400; response={'ok':False,'error':'Choose today or an earlier date.'}
                except OSError:
                    status=500; response={'ok':False,'error':'Could not save habit data.'}
            elif self.path == '/api/habits/calendar-option':
                if type(payload.get('hijri')) is not bool:
                    status=400; response={'ok':False,'error':'Invalid option'}
                else:
                    new = dict(habits,hijri=payload['hijri'])
                    try:
                        save_json(HABITS,new); habits.update(new); response={'ok':True,'habits':habits}
                    except OSError:
                        status=500; response={'ok':False,'error':'Could not save option'}
            elif self.path == '/api/settings/set-pin':
                pin = str(payload.get('new_pin',''))
                if pin_configured(config): status = 403
                elif not re.fullmatch(r'[0-9]{6,12}',pin):
                    status=400; response={'ok':False,'error':'Use 6–12 digits'}
                else:
                    set_pin(config,pin); save_json(CONFIG,config)
                    response={'ok':True,'token':new_session()}
            elif self.path == '/api/settings/unlock':
                failed_attempts[:] = [t for t in failed_attempts if now-t < 300]
                if len(failed_attempts)>=5:
                    status=429; response={'ok':False,'error':'Too many attempts. Wait 5 minutes.'}
                elif verify_pin(config,str(payload.get('pin',''))):
                    if config.get('pin_length')!=len(str(payload['pin'])):
                        config['pin_length']=len(str(payload['pin']))
                        save_json(CONFIG,config)
                    failed_attempts.clear(); response={'ok':True,'token':new_session()}
                else:
                    failed_attempts.append(now); status=403; response={'ok':False,'error':'Wrong PIN'}
            elif self.path == '/api/settings/lock':
                close_desk(token)
                sessions.pop(token,None); response={'ok':True}
            elif not valid_session(token): status=403
            elif self.path == '/api/settings/access':
                scope=payload.get('scope')
                if scope not in ('all','advanced'):
                    status=400;response=dict(ok=False,error='Unknown lock option.')
                else:
                    try:
                        save_json(CONFIG,dict(config,lock_scope=scope))
                        config['lock_scope']=scope
                        response=dict(ok=True,scope=scope)
                    except OSError:
                        status=500;response=dict(ok=False,error='Could not save lock option.')
            elif self.path == '/api/calendars':
                try:response=calendar_control(payload)
                except ValueError as err:status=400;response=dict(ok=False,error=str(err))
                except OSError:status=500;response=dict(ok=False,error='Could not save calendars.')
            elif self.path == '/api/tracker/csv':
                try:
                    response=csv_action(payload)
                except (csv.Error,UnicodeError):
                    status=400; response={'ok':False,'error':'Use a UTF-8 CSV with two columns.'}
                except ValueError as e:
                    status=400; response={'ok':False,'error':str(e)}
                except OSError:
                    status=500; response={'ok':False,'error':'Could not access the file. Check storage access.'}
            elif self.path == '/api/update/install':
                try:
                    response = begin_dashboard_update(str(payload.get('id','')))
                except ValueError as e:
                    status=400; response={'ok':False,'error':str(e)}
                except OSError:
                    status=500; response={'ok':False,'error':'Could not prepare update. No changes made.'}
            elif self.path == '/api/settings/change-pin':
                new_pin=str(payload.get('new_pin',''))
                if not verify_pin(config,str(payload.get('pin',''))): status=403; response={'ok':False,'error':'Wrong PIN'}
                elif not re.fullmatch(r'[0-9]{6,12}',new_pin): status=400; response={'ok':False,'error':'Use 6–12 digits'}
                else:
                    set_pin(config,new_pin); save_json(CONFIG,config); close_desk(); sessions.clear(); response={'ok':True}
            elif self.path == '/api/settings/update':
                updates={k:str(payload.get(k,'')).strip() for k in ('calendar','trello_key','trello_token','trello_board') if payload.get(k)}
                try:
                    if 'calendar' in updates:
                        p=urlsplit(updates['calendar'])
                        if p.scheme!='https' or p.netloc!='calendar.google.com' or not p.path.endswith('.ics'): raise ValueError('Use a Google Calendar secret iCal URL')
                    if 'trello_board' in updates:
                        b=updates['trello_board']; m=re.fullmatch(r'https://trello\.com/b/([A-Za-z0-9]+)(?:/[^?#]*)?',b)
                        if m: b=m.group(1)
                        if not re.fullmatch(r'[A-Za-z0-9]+',b): raise ValueError('Use a valid Trello board ID or link')
                        updates['trello_board']=b
                    for k in ('trello_key','trello_token'):
                        if k in updates and not re.fullmatch(r'[A-Za-z0-9_-]{8,512}',updates[k]): raise ValueError('Invalid Trello credential format')
                    config.update(updates); save_json(CONFIG,config)
                    if 'calendar' in updates:
                        month_cache.clear(); save_json(MONTH_CACHE,month_cache)
                        cache.pop('calendar',None); results.pop('calendar',None); save_json(CACHE,cache)
                    for k in sources: last[k]=-1e12
                    response={'ok':True}
                except ValueError as e: status=400; response={'ok':False,'error':str(e)}
            else: status=404
        try:
            self._send_json(response,status)
        finally:
            if self.path == '/api/update/install' and response.get('ok'):
                threading.Thread(target=self.server.shutdown, daemon=True).start()
        return
        self.send_error(404)

    def log_message(self, *args):
        pass


if __name__ == '__main__':
    with ThreadingHTTPServer(('127.0.0.1', 8080), Handler) as server:
        print(f'Fire Dashboard v{DASHBOARD_VERSION} running at http://127.0.0.1:8080', flush=True)
        cleanup_timer=threading.Timer(18,schedule_cleanup)
        cleanup_timer.daemon=True
        cleanup_timer.start()
        threading.Thread(target=gh_watch,args=(server,),daemon=True).start()
        server.serve_forever()
