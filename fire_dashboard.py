#!/usr/bin/env python3
"""Local Fire Dashboard v18.1. Run with python fire_dashboard.py.
The standalone server uses port 8080. Fire Panel manages its private copy on port 8787.
Weather from Open-Meteo (https://open-meteo.com/, CC BY 4.0), with local
unit conversions, city selection, rounded values and rain + showers totals.
Weather fields interpolated from model samples. Map outlines from Natural Earth, simplified in a Muscat-centred projection.
"""
import ast
import base64
import secrets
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
DASHBOARD_VERSION = '18.1'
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
            validate_calendar(address)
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
    with urlopen(Request(url, headers={'User-Agent': 'FireDashboard/18.1'}), timeout=8) as r:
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


def trello_snapshot():
    return tuple(config.get(k,'') for k in ('trello_key','trello_token','trello_board'))

def trello_data():
    key, token, board = trello_snapshot()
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
            raise TodoError('Sign in again through Settings → Advanced → Connections.')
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


def ms_command(payload, session, active=None, pending=None):
    global ms_view, ms_last
    flow=ms_flow if pending is None else pending
    action=payload.get('action')
    if action=='status':
        return ms_info()
    if action=='disconnect':
        vault.remove(MS_FILE.name)
        ms_account.clear()
        ms_bearer.clear()
        flow.clear()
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
        if active and not active():raise TodoError('Pairing closed.')
        interval=max(5,int(code.get('interval',5)))
        flow.clear()
        flow.update(session=session,auth={'client':client,'tenant':tenant},code=code['device_code'],
                       interval=interval,next=time.monotonic()+interval,until=time.monotonic()+int(code['expires_in']))
        return {'ok':True,'code':code['user_code'],'delay':interval}
    if action=='cancel':
        if session==flow.get('session'):
            flow.clear()
        return ms_info()
    if action=='poll':
        now=time.monotonic()
        if flow.get('session')!=session or now>=flow.get('until',0):
            raise TodoError('Code expired. Start sign-in again.')
        if now < flow['next']:
            return {'ok':True,'delay':flow['interval']}
        auth=flow['auth']
        result=ms_identity(auth['tenant'],'token',{'client_id':auth['client'],'device_code':flow['code'],
            'grant_type':'urn:ietf:params:oauth:grant-type:device_code'})
        if active and not active():raise TodoError('Pairing closed.')
        if result.get('error') in ('authorization_pending','slow_down'):
            if result['error']=='slow_down':
                flow['interval']+=5
            flow['next']=time.monotonic()+flow['interval']
            return {'ok':True,'delay':flow['interval']}
        flow.clear()
        if not valid_session(session) or (active and not active()):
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


def ms_request(payload,active=None,pending=None):
    session=str(payload.get('token',''))
    try:
        with ms_lock:
            if active and not active():raise TodoError('Pairing closed.')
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
            result=ms_command(payload,session,active,pending)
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
            flow=google_begin(p)
            google_flow.clear()
            google_flow.update(flow)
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
            return google_authorize(f,GCALLBACK)
        if 'ticket' in f or not secrets.compare_digest(f['state'],query.get('state',[''])[0]):raise ValueError()
        flow=f.copy();f.clear()
    google_exchange(flow,query['code'][0],GCALLBACK)


def google_begin(p):
    client=str(p.get('client','')).strip()
    secret=str(p.get('secret','')).strip()
    if not re.fullmatch(r'[a-zA-Z0-9_-]{5,160}\.apps\.googleusercontent\.com',client) or not 6<=len(secret)<=300:
        raise ValueError('Enter your web client ID and secret.')
    return dict(client_id=client,client_secret=secret,state=secrets.token_urlsafe(28),
                       verifier=secrets.token_urlsafe(48),until=time.monotonic()+300,
                       ticket=secrets.token_hex(6),session=p['token'])

def google_authorize(f,redirect):
    challenge=base64.urlsafe_b64encode(hashlib.sha256(f['verifier'].encode()).digest()).decode().rstrip('=')
    return 'https://accounts.google.com/o/oauth2/v2/auth?'+urlencode(dict(
        client_id=f['client_id'],scope=GSCOPE,redirect_uri=redirect,response_type='code',
        access_type='offline',prompt='consent',state=f['state'],code_challenge_method='S256',code_challenge=challenge))

def google_exchange(flow,code,redirect,active=None):
    global google_last,google_view
    creds=dict(client_id=flow['client_id'],client_secret=flow['client_secret'])
    result=google_http(**creds,code=code,code_verifier=flow['verifier'],
                       grant_type='authorization_code',redirect_uri=redirect)
    if not result.get('refresh_token') or GSCOPE not in result.get('scope',GSCOPE).split():raise ValueError()
    with google_lock:
        if google_flow and (time.monotonic()>google_flow.get('until',0) or not valid_session(google_flow.get('session',''))):
            google_flow.clear()
        if not valid_session(flow['session']) or sleeping.is_set() or google_flow or (active and not active()):raise ValueError()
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


def source_snapshot(name):
    if name=='calendar':return calendars()
    if name=='trello':return trello_snapshot()

def source_due(name, force=False):
    # Called under lock, checked again in the worker in case of competing clients.
    return (not sleeping.is_set() and name not in busy and
            (force or time.monotonic() - last.get(name, -1e9) >= sources[name][1]))

def update(name, force=False):
    fn = sources[name][0]
    with lock:
        if not source_due(name, force):
            return
        busy.add(name)
        snapshot=source_snapshot(name)
        last[name] = time.monotonic()
    try:
        result = fn()
        with lock:
            if snapshot!=source_snapshot(name):return
            if result['state'] == 'ok':
                result['updated'] = dt.datetime.now().astimezone().strftime('%d %b %H:%M')
                cache[name] = result
                save_json(CACHE, cache)
            results[name] = result
    except Exception:
        with lock:
            if snapshot!=source_snapshot(name):return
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
html,body{background:var(--sleepBg);margin:0;width:100%;height:100%;overflow:hidden}
button{outline:none;touch-action:manipulation;-webkit-tap-highlight-color:transparent;user-select:none}
#wake{background:var(--sleepBg);border:0;width:100%;height:100%;color:var(--wakeText);font:500 17px sans-serif}
#prompt{position:fixed;top:50%;left:50%;transform:translate(-50%,-50%);color:var(--wakeText);background:var(--wakePanel);border:1px solid var(--wakeLine);padding:0 20px;height:54px;border-radius:17px;white-space:nowrap;font:600 16px sans-serif}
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

# Shared across the tablet and the paired computer.
DEVICE_FORM = r'''function deviceForm(root,d,save,which){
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
  if(which==='desktop')el(root,'div','Bedtime','fp-stat');
  row('morning','Wake prompt when power returns');
  row('prompt','Prompt duration',[30,45,60],' sec');
  el(root,'p','Bedtime suspends motion and keeps the screen black.','note');
 }
 if(which==='saver'||which==='desktop'){
  if(which==='desktop')el(root,'div','Screensaver','fp-stat');
  row('delay','Start after inactivity',[15,30,60,120,180,300,600,1800],'time');
  row('clockFirst','Show clock first');
  if(d.clockFirst)row('clockMinutes','Clock duration',[1,2,5,10,15,20,30,45,60],' min');
  el(root,'p',d.clockFirst?'Continued inactivity starts the slideshow after the clock. Touch or motion returns to the dashboard.':'Enable the clock to add a stage before your slideshow.','note');
  if(!d.photos||!d.count)el(root,'p','Enable Photo memories and add a photo for the slideshow.','note')
 }
}
'''
DEVICE_CSS = r'''.fp-row{display:flex;align-items:center;justify-content:space-between;gap:12px;border-bottom:1px solid var(--line);padding:9px 0;color:var(--text);min-height:55px;font-size:16px}
.fp-row select,.fp-row input{font:inherit;max-width:55%;min-height:40px;border:1px solid var(--line);background:var(--panel2);color:var(--text);border-radius:11px;padding:6px 10px;cursor:pointer}
.fp-row input[type=checkbox]{appearance:none;-webkit-appearance:none;box-sizing:border-box;min-width:50px;width:50px;min-height:29px;height:29px;max-height:29px;display:block;border-radius:22px;padding:3px;margin:6px 0;transition:.18s}
.fp-row input[type=checkbox]:before{content:'';display:block;width:21px;height:21px;border-radius:100%;background:var(--muted);transition:.18s}
.fp-row input[type=checkbox]:checked{background:var(--blue2);border-color:var(--outline)}
.fp-row input[type=checkbox]:checked:before{transform:translateX(21px);background:var(--text)}
.fp-stat{font-size:16px;font-weight:600;color:var(--blue);margin:12px 0 7px}
.fp-track{background:var(--panel2);height:6px;border-radius:10px;overflow:hidden;margin:10px 0}
.fp-track i{display:block;background:var(--blue);height:100%;border-radius:10px}
'''
FIELD_JS = r'''// Pure functions shared by the map worker, legend and legacy browser fallback.
function sampleAt(values,x,y,vector){
 var sum=0,v=0,u=0,w=0,min=Infinity;
 for(var i=0;i<values.length;i++){
   var p=values[i],dx=p.x-x,dy=p.y-y,d=dx*dx+dy*dy+.001;
   min=Math.min(min,d);
   var weight=1/(d*d);
   sum+=weight;v+=p.v*weight;
   if(vector){u+=p.u*weight;w+=p.w*weight}
 }
 return {v:v/sum,u:u/sum,w:w/sum,dist:Math.sqrt(min)}
}
function scaleRGB(scale,v){
 var stops=scale.stops,colors=scale.colors,i=0;
 while(i<5&&v>stops[i+1])i++;
 var f=Math.max(0,Math.min(1,(v-stops[i])/(stops[i+1]-stops[i])));
 var a=colors[i],b=colors[i+1];
 return [a[0]+(b[0]-a[0])*f,a[1]+(b[1]-a[1])*f,a[2]+(b[2]-a[2])*f]
}
function fieldPixels(job){
 var size=job.size,data=new Uint8ClampedArray(4*size*size);
 for(var i=0;i<size*size;i++){
   var x=2*(i%size+.5)/size-1,y=2*(Math.floor(i/size)+.5)/size-1,r=Math.sqrt(x*x+y*y);
   if(r>1)continue;
   var f=sampleAt(job.values,x,y,false),v=f.v,clr=scaleRGB(job.scale,v);
   var opacity=job.layer==='rain'?Math.min(.88,1.4*Math.sqrt(v)):job.layer==='chance'? .08+.008*v:.70;
   var off=i*4;
   data[off]=clr[0];data[off+1]=clr[1];data[off+2]=clr[2];
   data[off+3]=255*job.intensity*opacity*Math.min(1,(1-r)*22,Math.max(0,(.62-f.dist)*3.8))
 }
 return data
}
'''
WEATHER_WORKER = (FIELD_JS + '''
self.onmessage=function(e){
 var pixels=fieldPixels(e.data.job);
 self.postMessage({id:e.data.id,pixels:pixels},[pixels.buffer])
};
''').encode()
# Natural Earth 1:50m. Keep projected coastlines outside the initial page.
# Keep the large vector data compressed until the matching radius is requested.
import zlib
OUTLINES = {'500': b'c-mc<TaM&94n((N^tTHzMe4PP+&~Xz|J#^2A!pr-`6;vX78#77@;`q*KfSg4XXW+NpDklx<o&a4jQb~^M^==Y7}OZF{(ds=oc+pm=h#=(oxNRs+*$3aeP_!n^{Kj=`bP6-j=$P)vBcI|i+u{C%b;aHGNuN#CM##Vep&=p$6B&h$jU~WX0)Ph(l!!nU=>zjF?Wn_@6fn>v{{z!lEEI;X=9a~8n-7FGnU8c@@=wP(c5Y3oT@)xtJtj;r*hlY@r!|+zBtRmn7Z}U8nx6ilP+yK76ya0k!KC&&!wdr!zc6d(Pbv?%4pZ=&7gO4v=~_R?cKVx?(w#@g~g`LOYc26nr^-E_Iz}Ly=Z$TmfPgnJ+<9r>COE$gL~<Uv*|FYP<s*i@1AU%Lc}1NnQ;#`O+{&}2V>rYD`)n548|y^!(P^DM&ib%G0jodn5LFcD8_@KNc66*81wE#DSF;Qq70p<H$^ps*=|2*NNB9$-MN}>QOW;x7hdf1Hmr2E6Xve3+C%M`Y;PoM3w@cV&$!gtg=7I*u2JZl@Tl-Lb?v-c?rU#-+7(Ka_QVx!-J!ULoDqs`RNkR=qvjntdB|-M`o_>#?LwvQa4DW^T?&GdiYvs`wW;=uyRA!$=(6(Wx^&(jVsrn1bA3YJMdZ0m1NVztD0Cxnog%z^&wX+&07o=XO-96cUaK`{ohG)7H~*S*;{ik<J#<?E>kX3NIo`I!<?R8KV5pH{4Jv8Ppd`MHRp62)#0cc{ChL)%P5$8zcVaG~be@Kx#i`<8i_;H!C%r{xb2TAC*3v2wAdUoyAh{m6B{1fjlAQz$*iFuXC3=mMw%tie_=OMA5_r<$T{{mr#VvynXz*};JQxrf2GftRUj`lfCA)#gFlM+fuzX0+%h`eeycW3|gs0I9RR=+t4jDliOP2`m4q*kPcr5R~2`KsHwl+Kt7ekMeKplPvxJCHW9{Ua1ECPTaOeMR5B6mzUtNB!8zff^om~S9i2W8@$=<Gol1G+zKL{O&T!zzori9xYw>pI^`pK4=`7hH>QCj_-xy?nSxfjq11m%h(9@^>XvJ-kZ360zD>4$jKlZ4K>K(9D{;M?pag1}*qy1O6h~8;=)v+srKhw1G<j<y~5(KW@_rI)u18h(SR1Fm_C(3-Fj|$xM$UM#HrBu!$*C=EfvrAFe!*XfXsxT^^ej3y&p1CLrJVcs`!>#LM#$v;W()Rbqz2>DCap&1o3`UwB23A@*3{Yl?$FKNbffNl!0#G+IpQ6Mql9_gX|e$rUJS`q*aX7OyWRk?cEOtoH$~!AOUZCyCoxWr*D6?}bHNHn;|JWvn|I;AS);NpuI9RY;F(jB>V<rB$Rm)M0h#NN|Cr&PfZ*)i#Mj6l9DMRNy+Hfg&dm1uek1&W!k?&jgg>Z7LTmNXaD#en}S(sE*2{?+oIdAnlYO?9sdm^xdrZE`nzLmOlN(Fxn}mGevW^Cy!RD4J1HwX`s}8=Z5j$p>k&j85k~KK#}FcnIFw{h@rP$4lo5EF2fQ5wL&Pqj`Mn1MP=k=6*;A#+9YXEfQ|?FB{r5l6y`cxJ_zKm0X-_%;eEuR?XeEzbtFk_&`cVFdowdiUhE2}FX6UO%#xrW#mSvRS(v@OhNVOPNQ4tzNmx2mcNN(~SGfjOCY0$~Ag#8}G0Jo&z`3@grE@TLe+_gS-w00KVkhr*iafWB=iH(bDu}VqddJLn)`)qyb+mW)VOFNganSVncx4qS`6}iFU((rYn)DT-1-dZicC0jbx+`T^an(hA2^Y_8V`x^LmP6Btu}?rvs_br_MVw8&G3ml%V%f#Yp_E(5VF=NSqz;{M6CF8hgDR2S24`~nK2)co>an)&M55IWDpZbbvQDtw_>OiWsHEAmzu$G{kvU4MO%AKz6dSrWml3Bll0ogH3hZgD$(WwrTrJjwcTCbnm8*~Ns{$-YhT^LkqCrXbb1OB>u5#%w;r{)|j9Y{rpx9r9e=$Wm;jbc0;pa6$yEeTydn*cy!>Bgjb-v-0k)q;5O;v4~tRcm8aml{G@6fznY0AiN0djy0@s`UCM50_-JuZs!l!d2ET7UoCdK*&8Q?sQY4_P#%Dr^vb8_<ypdE80mXz`>AHR*nt5e&*p7@DHm)a3<xI|Wzs8wjRDD@}BMIn8%EE;^4ms^-%f)!!$cxPrB?;Ne#JRv)c?dr{~!gHuGg0G)5a=u$LJx$9o$x&rfYALDm?{#}8Qhk*;MfnmM#`KtX>|9n6@kmk{&I)8s9J0f4n4s)QuqNf@8-;cV(ejR~RH`-}Vf4J;u9^lubdHcJ==g9jh8sPt7st>Wjs6*j;Q4GKL6i=4nY4<Cwwddz+s704namk}xEA6)^_Bp?>;E5d5uR$Iu<6q1CB1g<`sCD53^&PG@Y}9!Wzm@U-xrz)LqkXcuew2i?d2}b+IIP5Lk|+6<mKTv@5@epfY4sD>P4SWdQM_NuTF1|5o>5fJ$*T&k=P_9R(Lsq{E*_QH#j`0zg>`-d&|vE?KY1KUF17e)iFsrIH<W7)X_(*orKELNN$1KXhqAX^t<XaGpvvLmZLJK_beOaXrC}Xir%X{IbiZA?1r?|$`E!}QByTvcE6oyQcIAPUuS@wF#~9+V=Au*AX{UJHpRaMXets7CrzKsNcF7Wypx2J1i|HK$AgdVe%RDS&yG&ftr*%qLi;yZi8T-Ze`{0}3N1)UEgw<BQ^+dC1o;u<@Lq9+5$Zva}k_h_wLFl#Ws5CnIzBf+WZl43DF2tCH<+eK1ZI^~CpfWeRdh$3RQI?54Pb^QHoFc2a@?soJ!%tFisw`W^-t=y?6?6TQRAVkg$1gT-?=xSy5P`lYJ>>3JRrnVL7>OFm{GpNzG4MD`lHZP;w7bnh_8gwHZuucBi&w8TjRYJ>Vw!tjjr{Z9{{ge6$%O', '5000': b'c-m#1S#otD4y3o@sAu1Z!wie?2CAd?zl~OYDUSVDKiF_NGlLLPD)~SE`8jKT*E+w>s*#RJpYK}w*O@!g;`BL@&P-b#kMmoLv_x9J&Nz`Cm-p`9J${e%U1$E@o!{+=`}XtQ^xQtaTYDmXB8~gC;@?%r<NO-sHOfo>Ze@L)XGR+3kABDdJ}uJvwa<3C<GN?W?-9>ik@oMpHplDIbx)>od@TPS!^dZfbY>dI=M!ms->klm&fA^u+52(%^7n1k3+dzQ`0lvRX!$$u)3<;3d;IZrqvvmx52vfTeCc=Py?2lMtrKb7Z_TgW;=CQlTc>`V#&<{k)f4w?asLzFU!$I%_^tXZI<9()`_vls`}laRF0U=qIIl##M!#?x=a-qki_=H#r*zVui+0$N#_<xr_vU_U>v)N@)2?gR{9U;3+G_v!y^eoJz54g!Jy!Hn^@|n#RL@&0?$h;K*TwnKPg}44-Q#%l*B1S7MZ2^f?=$24q4Id&5$_ZIw2kBQqCM8wnd*1kC+gk5<Gg4O%9nn}^{csj)lB0)>c={-#d$l<i*{*8X?)*__m6t-(QjAu+aC2Xqn>)y!(5TJ6=@uA`)l_3-J@U57UfgviQiEk_v`UKv$gNOl-BPa&zUvKPp5oD|5y2l`k&GMPIsh(^G39X(>O2MdlX+kq8(=Kk*d7qdG|gg(>SkHr#+t&^*N(|jiu+u^~c9&@qH%uc_NMD(SPEZF0U$|-!s}b{vwU~i293re9dT|srp$_9{qGi|Ka)=k5k`48vUyHzAN5yhCEp@F2+8z<Jjsik*?^!As>duQBkV?8}%Z2pzquz(&bd&vnS(bXxxx$e8qXue!InUpUwEvd+B_=$JYCoEZ4Y+_MaL@(Oyxfk?Q>q<DKi{{q(*&+Iwic&O^QJ=!f%pe7ro2ckUB%(y8iYArDl4JNoksc}%M3j!8XA{y5cjI==I_>bLrLjE^1te@YJN`c+&m`4aCnRZmOh3pvMcwZmS>U6r3Ft`GTho_J2wuT#roozHnY%8Sn1@mtqRjz@h(J(I@xIMFUM+Kn{&@d^3j-y@F?KUeLn>r|gH{!WZTz4zfe;`q{c#_^Cl(dWL(^DG*&JZj;klDKq?5}CNBN83iGF~}klqpa)XXoeou?L*OSktvbURq@3B=&ER%{!kLKW$WY+?k$9Hd7_mi4I&fbVC&?rbGkD1o>Pz{@jensIwV=ai%EEdu!?scNVCXD-02OY-?pYh61=Ttrs@&TMs!Ce&MEor_2@N1DrY99kHa~dhZglzL#~`XJwNZp{BxG(ap?m?^ZI{(B%q@b7*O${2<&tCc`D+1TRKNwued0_FV9^F`4Vro_KH-KgMO<#&WlD`@z7FQrtv!_S<-kZo*9#Q%w3v8^sG4RtpEPRcYkI~0nsxejVfu8_UH=w8OJ|0GST&wgoOF%aBC`$zW!0C{M4b7qcx&ThvO46cZza48l5k4TSvPd8Uru-Z=~&eZ>4;4DRcRE^c*#BiT<KKq2qh}_h<GHj3Ku)pM)44QcFV0#RrFQi^1;y(bG8bi3`s2{gDLSN<%`%XMf^w)JdFs;zvaasx0d3Q#6^xx0bke#psJ$t(cT0BcrVk|34C(D?Y_nHh%eTTprcEbai}pyw-|d^U)m6?~tvf@|ab6{+_zWiY`eKH}(V<k0Dt;B|gHJ?7YQ^XN27TG{4(N^Lup6kLG)|YRnIuSo0aWuyUcF!g0NSwC0TZ{#4iAhY6#)+E(KNO(1cBTJF)55iP=05JTWd4k(Qwt`Qa8t5Y5#S>x$Q6e|spHhtZkaieEyuKglyq?+?B5bE~uts_%}z~gf14%KqU*M$xc^?l--N_6Z~)f*PNZjo*pJ-Wo)E}2?RbUrCtC7#Uq7!&2HNJ-Inn$zV{R^p9|l*p*m5`%l|21<29DX$?`_)QwZzH(m;@_4eem!%tPbT{5a!@I2M0lTcdMTd_ILYhf^UR`Q&W%`x6FSSQvWyQ3~@hWw;(0o<uR=knK&3dE;Z>I682SzhjZd|O_s$WRYok#12cz{IOc5jn@yW-X3w}*=aniK^o&JzV)zXx~b_|h<1D9|zf{d?_9tzeUG{a#K_MFH0s(RJ&2@_zXo77B|oSk*n$0jo5!)qG({5vNTzRFCziAp@3F9=*{*G;krZA)0%{oL{4B4^?te8jlWfIYJk#F(!s8IlB0et{)wa^GFA4vY|Cc=u$&Bu1G`;!`>v(G-$iTqH|S}FX}RKl7@wxE|C<H;_#7-aYphsq<Bag9jk9q2vmeiywYb&V8;0U97$>2b4!@&F)oSTwh`1{%}Mp`r;@67Z5HdF+I>QZhnvw;;=}SBl`t1X?SIO;mp%8SnJ->P&IG>fxtGOzmwvC0G5Z;zP<^_@Wk|bEbnTB+WM^XP`$YXK6C+nghQ2_$vjm@-$JcQzI%e0=SZTz9?;}mQ>v#-}Xsk%%k!yM0avD8MFBMA2@_ZHohuKFGg{djD$-)d4k1R}4HBO=#HEmVq!%(4U?C8Gws2DXLiIxzxMY*G#1Z1dWH>VFn;zwtVoCNk%Ju<0;boo>@p~OOzjrXX|TjjmB^Ek=eva*mIm()kia40MEN4?ijk5l7F7DeNfTh{dCp-bBOH}~A5UGK%*(9g{ccb|PbxLUHSm8<IB-M`c6^*FVIyLzmTmDS-r?!_T4BG<AWeDNu7nU8Yu$)`|tT|JMl=aTlkPw7LSA4`eIb>-C8)UaBfN7+%XzDK2VJfnMN3jNZl7Fqs1HK9b`TFny;T4#LwDpn}bOQWBk$6DlJVv66IutGYYR6O||i%!l9!NGk(5^*0bCYa#1XT*?Tqq)3yPi#G2bV)|GjlM=YZTwjnKbF(ASVWUf%T_JsnI$B%`wqzvQfJAk5IWD2Rbum76I66*&3qc%S`PEO=I>0SPb`gjEpIfIMszhPPjg76)PZ;uvPA15OArKCm%Yh@5V1G3{>qdaO6z=Dp23}Bg`zu!{@^=kn(r1WrBn~(f~MN3c&>@NaJDq^O(q%@iK*7$P^gmi88@@7hgNPK+Gc%Lj&b#{n35uMZboWYj5F@@Co_CQmE<`yGVx|hs~UZ8911ytOpM-85ukb)0(7fn<a@N@m-e9(Eyg>l$$ama0(jX!nSP&k-#V1ED#^n+s;gDihhj1dS%^4@WPfjdXf>duq9WWxiUUfs612kpjS?v>#L7iQ3zo$~7O9OQK}V52<4cONI%>R-j7VBREp$(rl9Y7r8Dm|FhV)h0ZyN8S%Vq7T7<*(}(!w$>h*5|t#NfaXWQ9m(t2m|FN~Gs?-?~eMh(uagoD#ZL;ksh`5vzx&y7OTE`9xF59Q2X4(luR877d?xc64FQDv?SjKj;)vv!{ekvySnR*+$xO%sF!`snL-lcD|&WNF9%*bfgdFD6ZdGu1QMw)i{bT&}xMHYHFa8^}A<UsBP|}KB)U>-NOBjpRaz`2U?obp7+giJ&&~c{H5>NC{?`2)b|#@zszFHka7R1{&f7^vFx5hizlUz>M`U&SM|!?bF_?=d553XD^WCJ%s7=5s?0iCxyp=Fs?0ah7iI1lot3Q2xlZGEv$?0p9NOZ%cwd=qO1!_!I59u@x^6R0kr;}0C^E~$`|>-!t3*GO8K(3Hvy6Z1J`?kEiQcuP=|?$Bgua|ceaPIR8ByjHJ&&aXsWkrMB}QnkN5e;EfNF*RR4Mj5mmtNzWzJD5vrDL6EJ<Qu7MXEWFEaC}x9U87uZ~AOmt(U`iRJK_%jxPYB%D^<3_O>Gu+G1~b^O8npcM}1>%FxQ8F_t(<)a0QzH7Ta&)(F}IjXm9gGXV`EDvj*$n=}hy}PX}g?TPC@#2Z@p&FQJGqdt!wfw~DqgPp;eGAjE`V=e2Y-J|o!c3__-I;RTFn%bjMl}t~M75oCx<`#tFzqbtCw}LU;71ER(xQp{#Hf*NES55=>!=f1$YN-0J7Cmcp(4Z-qIS`-_HayMHGYN47}v?w5vOb$S(L=fMXE<__c--<EeTupL=1|u<qQm#B@K~!dpSV(Eo+8Gj(W5lGOEC5;s`lfYHCDC>J8bIBodEpMNRjWL3i?8i+fuR^n8hGJzopMBFS@hrk$#mq|w?}1`f3o<*d`(Q?;IpNf!yE9y(<JdmgXvp5pr*n@eJz^1_qJq_P;(d+=K;)-;Zk<0+)b@T`8eJ#Cb2V@WLD<2#z~8zU(u%Sg|kv@tVqT;H$rHImNYc)@{?_to!h!w5_9au_Mhj<extC`?W3H<iL82`9}+BV7)V;?AnMvak|&-{<?$upT4~^(=>qp4&9nsowK_wNM-K48{u#JYKOX9bQngdL^BB-iAC?TdPr4?2(TAtu&6aZjROLwkK<95?4dj{4G;LXtSEybe*O?mdo5<<+-45_Uv&TDGT$jiK!v(_jE7Z@c`C%USZ)s7KVaYut~<nT+%iAv`|yei}6hwvZy07<F{mBXt7-_6(87pL&kOW?C4p2xCMKR47pHyx>UO?4pj@niL12B#n`o+w`-4dYFU3PvbbWktXD<L))F$GiVX?Ec~$32`<8j&@$x@<0_Fo%MD*C9iip+fkm-a}F5K!gM&2lso){}yM#9kC5j}D|S*{Tf!e__?qvPuF(eu0Jpil<8Mwq@^GB|o{mjsE1>XOl_7g>;_q5E3QC0&vu=7O$~ulkf6jfUwBYn7CqSbi*Y8$3%}GEWYsc&XVue@|8ZGw>fte5my$X5_Cb_`8%IdXvQMQ1_1EKpMkiNKAyNCXL}U5FdkHp<yv(!j48CSi&B9sl>?81hj{b(|bK^hdws6=b?#8m8Xe`RQ_{4Cn{V1HHnuHk51z^;w0X`*oHIJNciI_HXixu)OqC3<2-eelA}U?IoXC}!zG;_4LV<)M*c<l-E~~XC)Jlm>(fw_^j<1gV`7nx#&p^_PqxX)M1HuBzIRI8?<XzT3xAyk!K8j36g16_QruMEl%vRbBAiUvy6;Au$V^*m-dFXa_aTkvV<Mk!PaT(eSLJGNo%h&ZNGgRw;yiw<w@j?_Gsd=FT1n>~+qaNhk)gi%SHbwE!g!p%CiDPV>Y|4(t&L>U36Z4bk9<n9L&-T<WZKazt0bm4C7~)PvEO0HxT2%6O8-b>m%&69@F5$D&X;{frfyk=J_Qp||N7ii%Keai!zbv@(N`Z|r-L}Jc+P)+K6<Mmqt^MGv3*3DeKXC*vC$vf)J7Xwf^kDPlo>-tno*C<WkZ%fy_f8M7{0o{pz6hSTN&T9;thEf!c^w?!Kf!Q5P#H<<U?d01j9$pSeHayNtEzy<KZJ?+&t7$4A`cJhu9n#(&CNB#8MX}vIfX$J*55XMaSf09)@q0oGh8c-#N5o2w52u(UUji5#zzY8W~w$$>@D(&6os^n>Xe^Ep_BdAADg5dS@ODdYvs%sqg6$6VAjlSorLFXx&4a$n>dQs*9G=UAAT|?tMsCX->dYr3Ii~sH=}+byDwEb9D_>dW6QdR@pfDX&;R$+DBsI;pLa_JS2D?zG8*=RX5bbIJ-wr<wjj|Cx@mUCJUElRjkO;y9#gr+>@K1%J-<(_3kM-GDah~r0L`~kn$MjSn>A9$cI?!S=4=mp^)s0Lmi<XC7ul;Q+#>TIM(GYr;S)~9%hOtv4Zdsrb8Hnk36ruSOe9dLt3v=Qu7TdX`EA#z#sWyeM8AGo+V+|SKe91-iEu6Lp2xL-2ya9o-CO)OXj+Zb)8f5<;Q(zt=F5{+nIuZ`^d-4lD8p}RicJxalCt$AjNMTs-z?DRr5>$y5X_p_Q{LtEnfV0O%`NIF0Z?$5xu-z1sEV`I5HqY)Pnl<N>8ZS?z4MF|H#FSokA{dH;-2I)TWm7ZDnInqGwQ|$w5{Qxwv_l;6yG-+=yF+8Yjae)RAdJKrJON!)5twrd63~^N_lmODf2eJaq0MJq%EbN>m?oK;5TRn{s*AddAHZW@0S5bmV%bKc162Cf>(y??c_jVZP8e<XN}>>gDN)wdB)f7Nv%@Dxw23-{LoAsHTA)aZnH<99o&tWNgRokjsf#1eekWX)8e-l8gyMx}n-sx+MJ?T~qcRL}m-+xw0(SUscL*^oFVxa4%n!$Bin>lI8MMeO}A~RmxwC+dA$0tkO3^z|>*=tZHe_{j?0-a!hSt7%`2?3p+ID$ZU6%dA`-PDd`W>QJgGaPOMNPQ*TCBg%H5zPf2aJgv|QJG3JbB!n!jPRgba12#2M)u?VQ;k^_<}YBrv(8C6h#P->Nll1@q7keOLHlUehebx)SsAg@p7yFxV*OhwL>@4@H9Avv6!k$*uBAy2%~{bPaP7h_`AJC8<1jc*C>k1W((&J;QDy3~Qtq`z@!oRjJB8_PAWPdNINN4mwff&H^FkjJUlvi`BDJibLXJeMq+$bF7J+-7uX48`{M&#vjOTWN{^;L_5YW89aLvZ{^tpEYjA4~-Yv`#$633!Qrz9!tHDP4wq_EXVa&O10vcGOB~fso^lw4{B=SKX}W^Epx5i?^BQSJLl2oUeVjVbFZ#>fA&fLLms4k3}~UdHbYxzv-D6J=0dO5W7TEtlD)oFGW*^?orpf92D4{F`e6raA#Y&EQMcuHl8RA7c@6RYmg$jN8p|p6EjWzIbe?)q2Z=HJJ#W6(PJDo;Tckzqu^^3{B$q~Je;!L&%|SY^y)Scc!UE=yGfkbT>eHHflh(_c=>N%eDcLv`Re8Qb)zjqUu^UpIE6d2K8loQMWT;fG=EXvdYq)(%cUGlxNQI0`9qQ)vZUZe!&m7&JV5tFbZl?pe*+?yiAi5@H3*}6evih4tUF3>$a~Q_u4{Vsi&&u;MN7;DG?)~~{`K_7T)(PW&Dih9$`t19C#@733G<LkhT#LupWixA5pwldy-0xTuyt(JiwQL`$e(nxPpN8s64?=h4+H<d<ZwlxdIlY0#V@H!5w@3Cd-(1f=hdAp6r$JGUyU1scGA)Ti_sZO{s*-on=;$b*lxa%q8o?dCMg5Hak09(QylvmNYU@5j-eSLfd%u@8617(8%PpPGZKLI$_vr1nb{13j+y%v}(bDM7<+gc$TeZKfFPYTVu=bT#s5Tf))Fk~%>U!k*ZQq$o66v7I&3hjGh1@CcQ9VP;tIYL#bZ{Qy<L#5EglFGTK_4HijrNrg?y__fIy6r9b8<ju+1v417CujQqG9<lvdoo#-Uc}%8`$Tex!_`Ffu!g5+U|KYu!cpKQbi?nRw?`K5~`xk(!;ry!>70TmW_Kwf8J|n4yn$HhMaUmhE$f#d+n<C4P+tkb7eE=_1rSv)S{TR*SsB?qbv{^)aSmv>y!qjo_+Lr%j#|P^Sq*gx@tf<T23~AIzaL?CMEhYGoUO2jT!JaNACrIQZMR+$*Xy4)3rwGw0j=1yWYt#bGp`OA9B@5nYd!-jOuGUc$Sefw6E>F%SjcWfg<wJk@I)Md+nn;RhHJCTSksMa~}6|uDnON_D<!k-3h$4b+2eURiD<zd)~fZ=`zO3b8|l0-khG%FZe2Ry0-6Ilbtr&_b6@D+ifF_Lcm!*$~*)D3MdmGh38^_1Wnh1M(5Sr(#%&J<yv|~nQsmh&>^P|qyAp8do|PtK3H=+P$TD<;~UdGb<QO{>n(G-c!T7@v;bO*C9g7gubIOW$yNSEa!F4!$V*Skk_-Qu#sz;|Yf^|B@Z?zFU~~M)*2r(!AVXDXLIntt{RNUhksx}nnr}04Nq<<4b>r0<3dRzaU3&ZYM(+-}KC!1QfTW)i>a}X6gfv?{)0JAb+Eb}MYMtLy$T@Uejd!3O*4sa<9yI=Cssx`r!6#Qev=jv%2$Uj_!cjV$h6I|xV{7*bL~01MvVh4-EtOM~^yF~?oOQm|^n%GQ{AwiSdkMYV?6klRJ<~3Y4JcugRhS1seKfoYJW{H_qY1#*X)zY)Ba`w5ex?{Gi6?muG9!qbfN-)OgTt05zG$%}2W4gej0?BKIS)7{t(t_ukA*0Br$X?<7uq0*UxH9{VYJ{;okWYisVY_FuI=@`^em;zPk7Tw?H)CCq*F~z?Exc?&*srlU&fcmidz8#q<U107^f8+d0c@jmpkpeqpvJ^tFrxw7%r=2>US`#EBdyq+C?i~Ub+f420}XP<C*R|1aJKJM?o91dmJsb6%0uFWDs6dkes}ZZkxb<1&<&~PRP>%X1YAYmt~Yf`O1=U0~n$fiTR5|M_3uf^a(m6BxQVhD^u^$a2+}=pdVyDIfOT4Dm(n+;5UN%BtwYq6D&Y3tX_QsnJa|*AgoSqm3ioeRh7koxg9q*CqNM5@PxV51>Ii7O}`fYm;kAnfl?hyjBLO%HGu=&vE*Hf=-H}dMbt!35ac9u>GkOA)Eo+JR6B-L6*fcIC}A;HeRM+8nJ#!X{`*xX;EW|arGf}Ghd6DZQb-jnBNR$I-&&gr{GwTmAfmSL$xn$a$GuFj>54n+83~iH_k&R&mc8S<({jo<I7Wv!Nl-us#q@6(8gIOeaL=7!2f6*yk<*Qa{v>>V8PC&fXB<9Q3`)9oQVE>;Jsh*Z|HnRj#VrU-gD3k_iLm<+X%`<SKzVc~!Ump<LICbH`5|XxG>6<ku@;i~cndwDTPhrkd&y@m&{)SsK7>(k4t0=DIB?K^;zj~4d^&#q&vqg>7c;KV;mts))eN{=%yUlVPItIR$5EyL2&dJEE6nm*t;rtfb*|$=Bq%3~;hmVQYD`rtme3NZfUOjB2cp-I3585J_JWWTV6R4R$vAshkUH%&);8P<zsh6du?&c;5<o{rr#;&k7NDh3;crR@iAopTk+eBR$?5z)f>g(tR{ZdhMG72`u$3{-b;;Q$7OjreP=Qi_dy$Sj0U(p$HL^Q8Ug}MGz6SO&5QnHK2Drn++T-7<G(fHf@k}Esi~-{5GEx$;CGY2N=3xL_z>%~E-f=vc>G(bq(3{6v!hr;r;ofA7`aKB@B9r)AVPpIzl{?AbOwk&7(#i?YhiDXe=s_r*mDneR`b<7k<4E(l!e5MV+864y4GxQQio-n=B@R4mB}|Msk!_fkrhTD;LJ$kKCS=hn{?*k7_A=ZkCfluvA5U$gm^7MF_#<M*QrgMWd;oe{>Xn_)H6VP#ZwZkkoPw}(LgGmJQ9cM!F2ZIT%vTKRQ>>=?0_ie{uK>K#9d#hyRG1wFcM3GX2?AuzeB{&pNXc-4eH49J9I)o&+mGh=%HQ4KC*4TDt8rYskx;jaklUO18exVsMQlRsG_x;SbUU0*&?A0xKwn()fP?XhIxoR`8rd8ej^82R&LA%0cy6jY?^Kb9C=y&%?)jFHdqV%<u2)^kj~{)4)+5e+;_n9*M*Qdk2*`28*Mgf+)v2o}fRqcCPn5HK0w~brRq+G>iCoR8@Hm>yeBc2u0)|qK?nNh7jJZ4PqAP<fGp0)rT(DWq;0vOX6xgOHrQ+jNwg`c3YcW_#pf7%NLCfE;9a!WGUIA(g6td|Nh;QPAZu|#eUIi-x>rx9(k3j{f7Xr^$rkW1*H7kR=q^@#6Vn??`+9>q=PdXLl*BrhDBufVb@luc#<^Br7!ITPK-%ghAybcIh+$aQ$>QQQOCv;k(LC+D;Ou+?lFxC$w`&(Xbkk%~`*TD0HYf(E(F%o`Ib*w;U+5!ZA1@;6pfkq>Bet^i<f-bhHTVHXkTIo)lQ1gPN@%;Esiv7|Z1pe0irMR~m<6#R_(;WX+JsuViDUBSNl@+I2>E1+0soAVKt^}v)+bbV0O;S~qd={#s3Xj0f-%DUD)s`aL3biLybD;w3rH0{M0ytJhASm2RwXa7FT`4LE0OKo97<oWi>U0>Vbj@Ytnx^4~7(s`6MuK2cUjhx3>>Nh-tc(8n@6S-wo3LDpii_6q??))U2V9Q86dLeDbB<6JS_=zorr&b>F+D|v^z$UTE74q<EVj^WkH@p18yX3QhqXwT;b8zQ<!cn;FjN8K$c*&>LiK3qES<oac|rqx@tZ0@PV!oiL5bT_@J>b=2ben+Zc5Nuo-=S`a)IE?ii`p)_sE|)49^0csasPpxk4~agXeSyNd~<fXt_9`0RVcg(QA#KJF3w`UmJq`DJpOF-xS=*bm#1hlnU-mZ6h3<`nzy(ew5mOxgHcSsPC^@<ac#nLdz;~HeEs6Qo{tXi%b@bFaPd3FjxTf)r>t{B~ungal-V-=<3%^;Kj!H?&|kShlf~)_eK3+7+}^1gAmjsqf};0HD?DpF1TbhED#{94LfgOmUAO*Jek8DE-MdFJ=jBPntN8y7(zf(*cj~<J4QQkHbz2Xu1b0xXWHyWTJef~b(r#G?cC|RyY{)7sqK^h{dv-YSDijSTyDU*{dRWroir$B6wpY65ilt`)2kyA2U`DQq?c2{2Qzihpk#p|Tx&R*P)@3Wkk~$REn~wtK|&wQm~^%TU`hEO=uxB+Oa^3eret5s1NLSXslJ4BmYaDpl&O>(2UT_kHF-s!M!;U&0=7XeLLNzbTHFe;MT&?j=})#(6TKJLtnhOuL-Gqg%)J!ksADk=5icZu3F4ljB#vPZ4Hcwf@B~|+j1+<~GR9KiW7<XNWbDBTl2w}t$R($nu%EK3392VhsDNo|9{_C^CnZD#9*C%DUlwiW%Y^m8C7~YCfs{>s`SiUtsKK#yJ$FpTf8MEsXw$K7B;b8+yZ5Y#4g<pl6it&C7#hHr1V;)C=8|zUT6i|XGaCR}K?!a~y>DQ9%P=7gbD&7Zjbet=+(M368#3c&rlV_^>;OI)m5o2y(aj%6Xsa?nayzs0BnfQbDhhxEy#^9SJ>ySCl>yj9;Li43j1JJ8Zmdz0CJjtR3_E;Y*JOx4r6z={OOH2DYxD#X5im6_hKr19rEt&km6>Kx4Ua2?M=@}B!gI*fgx6rtqVZ((qKoJlou*0I84i$|hW&|&X%HGk3F~%ELa;pS>}+z9)5ioa8g{R%+hR%R!|=!26ZJ@mqy}<-*jOM)B7X8>Y+{vtd^n7oiTXEvG{s}H?D4AWP`rI~Kc4@XVzuN6u`-I6YyK@EASI=F=5Q*_LbvTU%z~G%>h0CbuO<w3j4`?X<ban8OS(rp%{qr%+gf%xjT5xEh<1^y6a7aAj>=g^>2SQb3PUXDr0Dg{Q8N0a+LPN&=u}x*;~Qg;NJUYiH*M&=I)`LRA6B6>;NCEn$|E>^0}UnlOG98P+3`Q_^CicrNI6Kq<cw_`*9$(fTiGd6znXe%jJb4@=m2rlUry&2uCQoCTuz|?<F=CG8$bFDX>WJ3tT?s6?b=1fiK}OXcLnFLTJoF_9iB&-tai28UCx{v_Pw8!81mtWmqS-;=E<BaQ}W)_1#3qqE?U>@bHm3WR-sIw1_zfPV!;oD9VZJFVc_WU`tU%#h14WJS{Qb}qqH;$nD<01YNh2{NDcOj|1IM-n=tfzZ*;aiQEq$RkqB{*oqC_AuKGdb38nZkYE#v0#G$G_L5QkwA{`ah@xihO>_!|F=>@ZGQ%+n9Vfl$beaiU!aag7-FCX)m2ufkb6T!iWax~mVJZMp(WGdN;8vS52RM1O4T#Y#S2=2}&@<boijkM~LBTAsHl?|emnHz+oEayHjx8U9*$P-VVEr}W(AN)6TG(0=>B$rK4UvxA8T$(auf%?cS4KVSR@!fQR4KB?1pqo?wF%J&?M;7~!B+*9;Mt8Z*q$i!m-=Nj-&FRhBNooVFIX@W00O>V>X5{_JjJVt8&8U_N)@>b&ejt0d7z+}8h`qa}|4-a+0QZE)#S@qr(Zg+&U=!A%`DR8@!6!YR&3qgOY9}Z<8gvTq_30_+8`y>Hq9WJ$#;adMX@i&b`8J%Q8ce82WzwPYqy!OyH8S&0hEW68qMqSZ-;igt5_kDwy(l-i7l`_j!3t1O3!-fj^1vlJn?)gYQXtyvV6HY4dmo&4f6D-=wI_R@;;b^)-ri>@!@9Vzj&u1KsiecZTsX=)F9?d<3v)6v#+rucUmR9T3{4`kfSI)4J6_0+Q78sytqbkZqSd$t(3#Eg5;~Ds3Xo#8U3?hl6&eY<`<xf+0<g-EC_V<h5&ZEjBOHtu7}Cq~F=Hk`f(R1e4up>Qfy2}$e&WUBfKI~GQriXH`7y*slnVs%>l&~I=*JW(TypLm*K@yhy<ffj)tBf4kQTH80JlsxW3mnqMRf3S5ma@WjRujv4LkQ_)9IWpTPfT-Rl&p}pt>g;kiJ<qayIGZoor0?aV|UyUXotRn|oeb55CY89v1=8U1w6uvyj6xfimER^XQAY1m|VcTYD0^lsTio=x5DZr=fa(bI%1gGH^SJHB2GKiVJ{bg?ha?9?g^o-f7i)qH_q?F%8rAyaNi)@P5xlE3x~Ys_3Pe+czgE&s@}}=d}JF?g>nC;DJvB5cRx|ZcLpQ%Epw}S&cX1D!^O<f)^_f{l3wLKK#^MNd35MT*Rhfr@g*cS0niEQ97}a20NiV28`CLI%ICVCxUEpZX|N38nI-|DnbtB7_2T~!1c{N2A*oFBGRj%acNplw5bImSq5!FQ<;9C{gK%&OHqeFJbW;i-8&nSyv&93d%OOdeSYz;M4tJ&dEPVDb9vxSI#dgGNI^CDEx~0Dtp^t*V2|CBbE_EKLHjDmX&QGn5;F%2#V)^}r>P6!|9&Z`5Z)MV$e%<O<a&Yb%?1{$OU6i_RE^->vtpIm<#X3>7I;#7vwPn=&};l=Evxv+9^^J?)phx#-kh&4OTk-#zqMV)+t8)FEmPK?Tioju24o0w%XSgisN{1MTJ!<W(q_vyyt#g7P!TKt=G@7~dsK`geui?cDKS!lb{8h7fpIT_UKkEtr54Q0q2&P_se~|+^ZUsNZy0+u_rnL|N%0lMUY{HWK$T<}%b_99UFIroq))mkLF3C{%$GmM4v!Ch-;x-7$Nzuq_-rn-NAP36EP)^L;?lLmzQ=bz(dX$v&k}lpyXp=+=-`C^0D;jM@Qcff{sCz7Y4`I##^g5>k$eE^eB50LAEXSJr^~R{k;4*{O_4`CVSVHXG$i*Bf|FOcxouf{bN!y@P6IhiyU)#Byp^k1vxOT)rjG3O8qwt)0L5SI?79O0Y+Mf58~}eh^0<&Zf1!>;O2fzY{+6MlASI~)>Ibeh=W2$k`m-&lFkMnD0Dx(COmiIxiCTkHSnqu>W^y7bigQ@ic*pTxaxJZ>`+4y=?}>z_c7kvAd+%{C-t~Q*=bq=Xey<>q0OKr5a@p^TackuBp6{p1^t#HmATRgEW!j`$#sZ{4{FD($usYpbcQBGDpQxSWYVv1gZkT<_pFhzjcncU%dGYCm%T6v-K5HH~$E8m#XWCS&N$D-a49gvPapEh?{B#nq$S6v}D9x){EmH_Od>O0CVW#u}HB`>tt6YriVxp$6yDVv@v@Cy*wyaL(d#W?<Qr>HyR3O%Kk-M3LQEMd@m3qYxlV!Ko(FGRD2S#a@2<GRy%3zjJ=`~fw%sr;ovdv@K2BT}&wN=QXZM)3GYC}*I%zNgf<!HTkAwbHx{_@%G%W(^{;DHix<{Kp2EoIeoV<F_$y~}v-GWxv&gZa6-dR{Rvqb|&ZtG_wU+xLrj+Pd1kzXMA=S8!*|4HYxJVDV|pC->Z^;a|X{gxL#*Ua->VvIhPs<2$%won#mEo0_}qdGEr}mTmb`oY{DmWzT(vuWiXVNK4n+|1Eo;vF~DM?#IjPY&U!!)Gm%Az6gH?IhXA>r#s`B;o9e|ae5eE`MmA+yfuV(hOc~kormb&Z%)IJfHBJU?WdLqgdpycbwJKSWZgcVIpjrh#@*a<tYZqB`Cc){dsL(L$ymmldu7|`SEBV_dDnA<GSe~|nSFiKqp>@lGw)aSJzC!Hcq}0^cF*@KjPsKLcox1D;XCgYp6s5KO}?U*d*|BT9D+^V-GYtJM6k_!F+pQ+-o>)+xiZeVn(JtvIPX*PHr#uUd+%NI(Rne8KJ_y0NSqRPBsj$P1~1O@&Xv*FQS##2@5Oc8i)+i5Aby4uF&sns=gjlPuvT?3(xLbpDWH)NlD3EqXaM`l5;yM5Lt-(skeT;T`9dU+>Dj^-4V=Ts+s;66*wS?fU8pn1<L?y(5Pxa}`Er%Wev5aprwF!$TTh-d@3Usf%R{}k^dO`;NhkfRPysANelsFWO#VsB5}ka5Rm`_YCId_@M?&SuL!wE{coqv09U|Ug^rVCwEomcl=!U17Hu5*KzC7;bb~S6Iu4?vu`yBD{QqtzlTxLok5>4TIJ+q+-7x*-VLqrzHExb-<2>z8f8F3<SvP*PTb#Re0F}BQSD*)%b_hA|-BEKDZA0{+`I-QBjnYy0Lz{mn8h=8XWZrW%e&)Gi2SBwmxDdT05pPA_ygIwqmBHr&A*Nd)7re%<BX_xS`B|HIf#G#tx^W`!X7aC5W0bJR{C!F-3(-V}TP4(^N)&__4$<D;H=n`e*4apGGbCP!yXZ@3(Y==Hv<~PI1^Jajsx&*)W5oMfG?Yxj_OB_K<9KmDwfK%-Nq_pPok~jkp|60k+FMHJ!Cm`Y*u7KpvC#)pGK}8<J<svcMCaWp-cngr401Dq*+XZn-aT-m^rP{ur`%<qKj$c+_tfa;<N<#R(ET2~6DcANfss3XcO>SmAXXl&j$IoF20xzZSGn4e$c#h`Za?P?Bsm66EsA!s6hqZ@X)XVX~rjlt!b(8@Ot$uIp(JRy9?|L4-OUCJ))@+-o^E-8)<gmWXG)~9Y$_P#3M@1d79HMB0&GR)fU=X96$lA7p3TLv{zy~6xk?PRFnLIb(!bM}T{hXQ6)Bf&?AxQN$vi^Ing;)}b6TF$F2l|N+G_Z2Z1Df^IvR-;dR)d^~dg)m|J?jO4jfP9fdi?WKpPvLdu7u_~Y{~LH)5;Hf4w;#8qxHsL*Q|CkBR!WZ3E$*%Gx-n`D?LfI<f~5l9^j?ME<4g$0YCL|44T6;F~mxhq|R}EJ$co*fwW_$3xj?n&1m*~`WwgVFkW#el#BpgH&WD5;vL!tAHt&|d(pYErl>(Z4LE7sMZRzvQY1+xu30&cLPhap0J(G9hOK-bWE&rb+@l&wy-pd*hSj-~k-W%I&O0}jeP>67SAq!U*KczYIOA7?x2hOSbC=thTV_J?2adYl+<A{)&WDl4ANN*MGng~0{vJK<>z`uW*U66_Sgp!$*}f(OTsGj-YPlu^Gj`2;KP(7#{5+}k=6UDMjeC^QgGqv;E~~FarrkT6sva}UOC3fI+sk;aX~v^gcNz0ui=^YZ<F%vA@?QHIPw0@`#kutwW}aLFxD3hF(^Z<au`g>`LB3(@vpuEd3dZL#^}xZg&&_cZi{^Pr%Ff#gr`>itx3#J#nepaYuDUpnbsBA6jm%=5R$rpDnmq^AjlPz-n(MyIo%9u=^tlXyforN?R*Cv@PM~eVB~f81E0^G&Jqz-R^5zIfU2kr__dBNj@=DuB$9n}Wh!^c;vtTu!NB4b(iPxUAC-~^h8Aq^#`_A?Qwl~+)QjxiJ@5k&4oMT;&C(b=28Q_b|^;fp;SEgP+E_X&e<o%wskXT}`8~mTSlWhM;@4Dan?e{L8TYq!!UI184OjE!W^Oo%^$nw1BUdw9!tjn$N+#r1KDB#>mVeC6&F@Q0HNa^R&3fKpU*PF6;FNW@&8ZJoyHQ8-LTK7ChYf<;@mccYJuazisGkG_BzjlE(#_aC9&4KHR-fmutcI%*=>!_{o)4(&}1GK+)y<0L|UW;lfv39p<kUXG2;~-=Nz}dm73f2q8LN~+VO4bYKW=*?|zo?G;<%E!95i0xEIE)_7UCM;a^|Y>dqB?hODf>=9<?SzJC+%Juq4AyAc@CDO-DwP+$<~m|qEX&in(Y8+b7WKIc9KOPkzh_i4%wZK51BgPO{pPz$)8+Lc?HvnpJB;bvc{38E~6hHJIOJF(QeFYZo!@3X6CDPx4U2!h!>yQ@Oj=pW26-AuM~BUcrIUxvEb#($zFc<s42Gv>y?BC1>n`iE(e^Gac=rRtaistckV-tkqlDnT+3y%{qwnZL9yam*!GYSIJ!~eP%)4eCn*YZoLhpNd)|5P;-l{fEq4<XPzl(IyEzuX8qB+K2&jYdi#oV<1;d8<VV-&G6uHsgr}Y=w&@Y6|y#%PqsL9ztnKvwf^8)AsyQ^@&-}B(hFoVvySGa6kmYH&Uj^7!^4wO5f5GZ{0a&q{~UG^kM#T+?|+H!e6^5~1ffKsqtb`JCFv@2Dx)6+{}lyI%}E1U2w_zf6u+>c&tpvz2Pi8*(8gZZ`$BcQw-NPq<xm!(`p2U`VE8!lrbgLBDf*guFGD&z7Km2(-0Fsq^da)rOQUjmr&lE+lGBf3}_lg#*N&AM_<?+2RvZ?0eBnP*&D8i;Y=Yh)E-5<gwh7%4Na$g-0oh3ATB($@lL>)<KY&NmQwrMjN@EceYpbHfG`a5>F+bHqMt`2YcIgUE&rB_#DaTSq{z1B_bIQD9@iy_8GBPl1?p?NV;%a|cA4>aoLYkXj=lBh+_ckj>n=M?r2nr~7I2<k9-(%6q?RNSslh!${C_pHcRkEB9%IyY#ngC9Yt=82Z$_g1vyo3u_sdUQ(#61VIi^8D1+IMz37G`v~oKZz00KC7U|XB6=cquRfkR_8_W8tA7Yh@KGahPWG1uR>?%DEeVpGqdgc=z}XqKJ2^UyqHByJ+Sib#l5fw^YN+10G%>)FR!i<Gum+4q(5l$OEBs<WVP{Po8%PA_fWsLLQqt&dcDM<2`nlI48GN)PF3z|f^_<KBqQ_w046rxHRUH?4q);pSB+W(F5`Uj%yg@&S#6=<jLGk@GQkoGeCt2g*;cM?cQEev6sJ{qoCPy0*369wMVw&pZsH6Y2w<q$>MpL;}+r?FtUkKG@9ik6$o^zDJ_(e~Ip$D)Oyl|BL68)g5s&9ZYM#_W9F+!^M<X|#`A34}~D&XpoGX&6U<^|x`K3Xo9l%ZK{E(Wd(_Cox!#E%%b)f3<CYoE95xn*FDct7B!JQr9xTv7#`EPJD!>)mAovu0e>dEekk&Lp7d%#E2V_i4{_!Rw6Gmu1PYGbj*^F>DDn$48uH<)5RT_e-MASQ}(+Id&(vT0<W{7qMncedWA+7j%_8uO#1M=I$Dd5r8k*S1>Ml2BWdwm;uA%8Aq&t2?MIvf9oqeqV7tQ@lnSeJw9*T4cVL{9%7z1cfGNho7w+xp#ZGM8&dI<K9@-fZL``_+OrpDt|V}Q9$TN=i`mO6kB+x&rEEfzuBL117eVISdj+O2T88xp&j4dW8;z@HSI}8&-lIhFU??+2zoezZFt&Z4fwu1Fau*D0+y%27br06cxt=x|U*X)f&WO^+AP^+0%YYLhW5)&1RG>%>L3r+)jteSbOqaKPagi`;f%sJLZ@uMM#d<{ehM)G_HH33~IaloQ=2o(IvKFfNTiwU!Z7thh_U)5MntHeV^HF3rYYo3&$@Qhr8~>KEa%JwR*IL0Fu!`obSTQ@ggi%p$Obv3#qr$d~`UbAdH@DuS=PkPu$#FE;8GvPi5O74z$dQ-vHf*X}61%}(j;vE0)dQxBJ~^Hn%F{DI(4!0-9;;(*eUZB-&btQl{*ES#zLv4__G}_H7z<$Y==UOe_L>eHUX}C)eaEORtbo)WncE47q{a*Os{x>_-gmauYX4g{?zdsTTJKTbs$NdJQr|r;jnmZ?y}r4N9b%_R=Fl=OkEM@}`yKFI`YzNxjC`~VjC_PgF{|+gXdbSilbR82gnmza1o}PmOy*W<RhcVqxWk>TGPf=hZ+SU+>$<GF*27B5Z0If-jppe!pXu{&uBCpDEbi81PHO95YmG67Th+Q$OFgk#gFmT<b;l2(qnDIOgPC1*VC_|MXb{MzemdIK_0Wcq)T#Mi4H=+1dNx{+gBjKD2jNp(aWdTW!yX05HHVUdVn>fq`w||?7dadipgGb<-#b0O5gYa9&ecK0Y~isFvlCKkq31}3i6Fv3ZHo{hjaujQZHvCU2w0zQ?(U+RIbAV&_PXWmt5voyxKivDH`jASIrr3io^zCy%&8(35BAyjN?ubpQ_YI%MO)*2w5>YOP;DdqQ3X3w@{q*EVt>e<m-87=O>f7Vebn^Jyx%v&OX7gOCERcr*6K{p*LMc1?ky>KIhDfhgM_!SmQlvrfPa?9VIFcuHT~qFljm+9sIKARn&B*XXw(=>OkW=nxXf%~iAOa*A1-b@)x-mVACYG__>Gvp<Z?_NF@oz<g)oT`V#nSyLd1y-N!Sl@BYoJ`Nd7rTpvpV%;}1L6$fM71#SpUqR4}Ywd}sqRmXq4ijLbHDQIvS|BWGBU3NPKb%Dc^d*qF#A4<tg)aA<imLT4&tZ{CuYC#(8c^eXn262<pQ;1C+do!Qh-19o^f#4PDvDr-9?XIMrL6OgbbcC4AU(^K=0er{$$U*(d;GCUFHTCF2yxuJSI&vM55arqIa<;hek=U^W2E^gXahs~`7L}25lEIIzJO3lNvQvF?M050iSQoA34aMmNxItIJKFN;HTF~~>Mr)0WthC`Sz%D1+ha0XLBh|@-!Dm)Jpgn|MGmrn-?NW9waAqGXhG<q}kQ0*CxL2QWpAK57~JE<UIaKUrewVMFun)r$V1+s_&F%pIP1|zIygvs<HPC;g$cosCY&g5*BnF=2vtnm<Q^kT+AuxO^SJ>nj$w!4`CH)`Hox8fs$;8u)8tl6X8ozb&u@(E8b!20*F-y|}a_{9@AGw>L^HW}6(A<l3!YBA(}kdC%APG?Z=gA~=mVnzW2Sf)iEiV_%I;y3fun?Vzc%b$eU;+&Tb*LQ+=`;EM|6GHnZqem&66vZnhjDA-^HpIq~)i&Icdol?7g>_YH5=`q_&e%Gx3~G@!w1t^h=U{{mIg**>XjYXpuX3WqPLbuf6M|AlZVBJKVN`S^DoQ1ngqHwlIa;tfa0s`Y4q<WEo_k)7)$ez`MOT*s@AZmyMq_~^E}9GduXd+z4?W4ML1eFG#L95gZDu|B_|d?U2aWS`t9ithD2Q5OLY-+(#)^m&tL0*;^z>;v1Cwm-yWvdkap^;#^plZ*pn!sdC*H+wAokM6$-Gm2_CoUc_F@!vR=3No;O$DZ8$^_CR?6Sq&P!(O2{AEbE{;#?^kb&GcwNn!MKJr`)-18Bq_acrCn1u#pk}RM{Cv95=EWkLl&5(DuGTbj*$h4wUCbYtKV97U9xY$(B+{^QYtO9Zxt-E4#GH^@qyR@If~R|x>QE}p0+gujSW;@Q&?h&}a4U#1>hWeE5`VgxlIc0QGF8WYY-0Ro$NK^~b7f0);dlmwK?A~QoEh4yIeNI@fnqQ%Y)1_P;FtESX7{sh+990c#TCPzQb<EFoPJDn3NUAy(Fip}C)fPly!VO5FDiC|buRHyMX7P)L%uM)!%EHVR9f!JqL<!DQjOc^-2r9atw?ew5-bRygT2>_)5mc_0FAqMd{GM-)8!9g>jZD@{IP{N(NT|~Pyk!J1vM1iVj(4l&_=hfngkatP(hn%A2){^PAqS1;a-h|6XzR?6!2}uFgOw53d87)*bNDUB2(22QjneMzblZ-0TlBANC^e<cfulJ#}su(@c=9kRRi}FBvV`^`X#a9UxI>$YWF3<q5ng-(AJ+idpVhKkBZo^xo`nCtwxxFI4$s(ibbIKS0>Gcjmt$08X8J;Qz2zVmnzApdn>SBugSKSl`Ymq9$1U1040gpZb{@@f)wX2uriPo(8mi2T9JnWD#MxiC5O6JA)FumOraD4ST}Z6B<X;w1;1`+!V*Kv8$C^<s}napg`@6@xg*iGiI28Yuj~){RoN-?OAv#o9?i^ASu$bjzno}a*g~Vev8+aCZz*z|?k{|h{2o4!ovzfYj?1xT#BXnN^~Ih6G1zP!&~}b1%S}aYJ8(P~yK(zUTk)4|)p6Y96<^I17fHj?{X6Dk(w5gpBXeDwnQqg#v`gzEu%iikZEug?tQF&W+eN;xPQ+~njKWy{<DlgTz6-I+6bkX?eAz()y^N`7Iz@s_7SYluy!1<U3k|(Z4^%ioQ{nV4DFR>G$VI=7PdSys)BS6S5MOca!fA?maem1Y8d6AGw}{~95i9JMcBc?AT!C;`feE6EgJj}MMv-ogxagJId3R*epwyY>+hKRz$0R%(hMxGPt!JZ`iDIyOG{{}0AVnE46wSyEyzq~$OudJ($n6TOcN5}JImWb{kkd@oF?PPayn=8WO_(j95!~K6w?M?_oq$Eqr_lv-A?$i4qwgpV$IsLA*&DmDBQWpDUfR>;pjah=#0}=zOY~vlIg%PK2E~vIxlithLJg(@?;gpavZTUq_Sn>~4UfC18AE`}G^3A<_FJN3Y+AR9{7KY;MHKLSxEL8@fQXPW#zT@N3IbeM=xVVcV6b`XwLDQpR3>jZUbUlg^mFY|sb6MHR2@|~Mo9*H6;JJ}xxbT)O`zzIkRnFxVu+`ZU5q80he@?Zu_S=9N)yIYGsW)uW&fwP8pb2)v==^BmIRKghZ%D2>)2+LNE8?rHP;PC_|VW!yN?q|)TtTGk!*{%ayz`~%8|iin1qQfm}L@i`JtYC-SKs3TE`oW?#jnX1sl>8ZYthNVs?*N>rSPLK58M<x?vK#v%OELdJHE>B@#W0=6bf-#!NJ@Ym(V{GB)F9-puiysLl+VSJ^jJmZyQnAyP9k+DR2wC^Z$9P&FOXbH62`4P~ZQQ)9~-+Z&+DbnHW_EV!WNJz3SglP}0OT=#Mg9b2+}NIeo>bXB6yIe8xrrNPzgXHPzq&8*EewX#IJw>mR?LlM$)LwN+ak2BNOL9?jUa!a%k^h~BT`^s9fu+>Y@R=t^Yo}7D{`Ktc73E*zS{R?H`zHDyA&NAOnl{wNpJ4}qA4wK|g^g!<-{+K@rR0L#lEjM^eR6%xEF@$&<NA-l3dtTBr<#F~-k1(JXV-^g(P#v0~&s=a?e<MdsQwJHI$W6^)cf7T)Kn>m7!fhXtX~Rel)fmKi?Pk<}o?%#q%okubctlgRlxk#xK_RMDG|!g9wbgtv?#v;zm$!ViTw+U7wz}lbWGK0Z0Bo@3`pWk)bR<V6uL>YUTVgt+l5UDHT1RVUhTd<6=B}Ap_miCwXU6)QsoCy)p!bEzp+}?ap6z9{$G#=Qowl*{xT#Z;X;9~!1Og-pVe@eKLrZvG%EB)*7S`N^xQQ+D$=z~&NR<h7VY^RP7d6V~WF?T%BP4Xaxovj!hL}sZ9rdi;JrQ^URE>*a;v7M-sCnVJe6p&ALp7zJfQZAGui*;UhHH#3Vc2LU1y(Q$g!czpLvRil|Gw@v)ZKlR3;{OGsU?{`0ieGn+8P?Dw5S2+y=q=!Pu5Oj-OR|7MgD0Je9w~cK$r+MK_B<zktDBuyeB^f>i3a*e4BDqS9#Cs0?(ok^^6w)%p-!+?j6mofXT%C#r}@k4+@CdL~qNDIdK|k8<AczXt37|Yjj4hQ8OITC+nSSZma1#>*e8mRc#Oyryb0l8JSVl)eITu4LPUXlZmp^A>!_|TR5|=HWF_cDD4bn!{=r)HrkI6<>ONw_uIUgQipevu-6QaRVeJZ&Lrb^z)q!W-lF!&jBFbCnpqOpbgx;6cgO1BSQ?i(2pzq_rj*`09BY`;PkNki;A2;Q(%;nAbra5uGWmtR=n&@83u77So5Im4Ym_e^{v62iP!#Y=uIs40{^j00p?>=HF5|pq2fLZxW4pT8R59uPcov|#++CP2r38O<+VPT$uckj5MFD@yxxO<T-f03MLy11n)9~~zr#S7Ivt=J)ixb)E$mCYGhJJAsR>PIfK<4azttq&iR$@<>YsJ7z=UNb47Y7%2$0j$AOELtjY8aWZVO!A@(E-9~j+{tEhhW`M8@`(oKyy)ZB=RWPTYX3hOG(NGCQ`*XGbJkg8QoXW)4=}}Vcqf8DYG(6{6F9Sfntd*8rV!W>2u_L>3<K6`fWBT@qRxE=B8T-eNoF}roeQ%m&*|Y^v3RYmzC@G2L!>w`dLZ!UFr)DsQV}32H3cvZXE3g6pQ){#3O8@LRV=SYAh!bXb^dv;9Mzn{Fp>Zh7-Hz=a-pl6d;P$+u9FncJaPSdK|62m$hK%K%^jpkCTRLFo5g>sKYWapbl%LKNHc=W)eFY5x~jAU)}6~+&`YTHRH`>8)ouB#mH&@Cq2`u7`C^kS3}wi0%d}l!47Do%Dn8LW*NPR7WPZ>U5v|;L(%-Ek6n+(-k3O(;KsAB2ODb%u3?OFxP&b*)JV9>rh|fvM42pte`{3D9cm?3lk?b$62lcM%+@W?p76f_7ak)+H`>bw*!t})_A#Kz^-Flsdb%wPxCN5ZTH4Z4H*9=1VHGNfgBpCr&)esc7^A%5T?tq*bmhmmDh07)WmF(HXe9L`TOoC*TWr%qD_u2}aDvz+Jd9k@UV0~CT$$<a#R5t=v-?*<(UjR%)OjB%Yz!J{<Iadop;%A*@sMfQ??F4SJ1oIqgM<Qaow=RZxVCQ;TiX{q)o4{7dY&H>70MX#9Am5jl}J4Ut1jF(Gq^$}i~znFxtEx@6$xP=`ctfj$OmcIxWpx^j6FO}JHxwG&({q*Pcaf4`P;5;AO<uv3W2&o)@upiS8dapiF9TIl4WW!GFj&=Ysk&E0a>>m0|UJ$^e$fpAa4^hgZoQh?zSyXNE1U%#ROqu+UKh#o9~xVUAvj;f)WtE;+Sw|e;FBxDRpP#Hd7Xw2|^1i4}>y)j8|>%4yCZA+Pb*fn=6SWZOp!WCYWMcbUi;Ad4r?myb(3ejX<c5PdNXc_hg&^$VL;~vNSlCg)4f-k9|jufFWk#xqZ(OFgQe>`lol@IMEybG<wcC86oR9{Bp^&Tz1}A&)>++lQFssALq*5joXoyrQP_-lD^4|9<2LDOA=*HS-&xPnR}T?@mb>OF#FPY<LaK|%FKAV%efS~{y$$yR3%@D6&DdT?*0#st|gwT&l^`vOgl%3@Z@_P-}~Iy;C7j5MqNMJ4rJMeC6m&F{aq_w3{Q`CvXuQwI*9fp9H<$?ib%KZu6b(|nI^P5$4D~RwlCVgdADa;vHc{KE@*6%uhzR8HF)clG9Y)Oe(q5sslfIVQNmFoN{Fv%nk?=!68Yaw{d=_7&UfRmYcl)gyh$vzaiaBNrk%rQTQAxfcC_lc9;qe50TQ_%V+M^<$DF~g!1i6OpEq~$;IuaCetELR>dQ^!H}wXm?Z-Pj_pc1N@w!abV#o}d%UQT#r2OF)GB-moqPf?ZsFGr=nH^HFb(fx&EkM6oA;^8?LnFbaNve6wvZBiK{3dT#PJKV`>%tG{7yq3X(Tbr?Ndp$omkI*q2_**fi>f4PRSBN2?ERT`G@Ns_P}z687l(=g1St*~`~inzplLT$ZYLzMc<=0fmnHZQy;5O;BSDjIpP~K5d;ukwKgATLm$-@L1@t0jZN<^F=8uE&Stt1}`||N|wAz+MfZfXQ3BbFi&vt0d{DEbloFsN3Q-?90#V)5}(iR%2JXzwHf&TS&_1|jq<NA%gwOWL$7p2Kg;2XDVw8mPuY+h9fj;2=6yA}Jo5p1jwoqOI*#ffDr@3!F(E&R{B%#5}oil8~(P;USz;iLiR=2l{MGp8whmW*S7tu)In<8sb)Ijj9v>XW16<RbUv!tr!Bozv>-Qw#c1Z>npB7d{3`tOA#>JNSP7;ri_<Ez&c%Zmf!PmK#3+kNT6J%q*%e$xzUd;2UM`t_aq^<X+oZWz6rCcn5}y%h6Rs6Yo43T=m<CYicJZfk`F8jc8n!)doYul-ewTOG|cdRA6U@kyfy-DiR9VcVoA?W9(I|(0>5yn_X29xtM_dl<b5D7B&=YiHl)E(Y9~I(KJ})t-d&JNzj+3(dLs44l%DNK%4fjCe*W+wRh=&7-=J6U|v}fabVt9)BM+z#V*5lJ1#3n8Jc^zA8|))^x|C2-5qFO08iGofT4LQqW9Z7;|5LO-7k;4%T`)|9e?JdGi{}gSZi*FlFJ=OdUf4-{9eI%ng{cp@7sgVuXpzZbOf{L)^UXv=k3c!l7!1U`}m*LgjI52MXVCW&ut$ESMi>2Kl~GNOMq&*ThBXK*14L&XQ-A0y%7$}I-7CQ9B|#T0%D{@Zx$4iEx)wKvr_F`W)L=bU2Ou$qP4iUCthl4*JKxG>4#E%%#XzuA)0XRv$=xHXil52f%4DWIOlDWlOBh+v437AEGY<`t5-QS$qH(S>4Djn{xSs7EgkIN?`{PsBoNt{6qt}5Y~brXO0#3VHs`H5)PKx|W5v-lG|x*uQ~#)o@mb#llL1zOB*v6P+Z075x3D))h|x$$#rb2DkrZaEYZ7SZhA3Rs>|Z6VrIGU7D3?6=<izVZpsQ#AzBUFNU1%kie%%t-itv@rOSE0hq60I!nUj+l{6~axhE~Va&2}l;)?D_Gn9ta{B4!$ZOh;Q>EA5$9pm_QXeEA61_yZOf%P*S&f<u;2o9Hp;2EZEJu`?L5nP_&s0hjBBZJNk_WI$+Kk-G_)vfenmJHa$9&;Do|XW#Sk3hx`>==+fFeI|UiJI-`}d#en=Oo`Z31{x80-goleLRsQW_v?pB@W&=M$;g`LP_J`C{!l->>D0rfgfi3f8ki#4fbf785$Mw%Klx(7g8negFD<C;T=(x-mZwu5xQ=#i!V<f^`;ivu7@$U`u?`Z}>D_^9;uw@FDDR7=J9$_%|0&#@-^<u11)YNiVN=}W9W9aR^KwX7E}!vt4J3>OF){+slpKEZYKlM^G1ZQrnn*etP?jDE7nuqC;odrQHt#Juz4L1w=ZC#TNA5AI{av-A<okR3_bfl!*G!g2ZG9%=q%4U}*`@eL?m`^w(gcK35XMSN#pB(ar_8~k?HBB2Y_>U*5-_!Mqkan{rajVhU&!pdKNrvIg-zyUqSf|uQUhjpAi)$qQ~QhymQ%{zuJoTN4cFfrT<uA)U;AF>dIlgjtqE@KZsq`?0|Cu-ydlugJoh`Qw6E++&^Q4}4d8uRRUBNd{d;HfRD_27V|$NaR>c@ENAjeVSYRxP#OKE=6W+0p^yP|GBfr3O2e^dhNCl=djY~Pk)z_qYum>Q@1)F)GaF|>{_HCXid!koC-K#zA+)%s*()w$7S@bHdf3B)ldVKOY|EzJbIvN2#Qh#;qG26(z>t06^6Wf+Y|CTwrm{?bwEAuj;P|MyxYjKy6&vg_sz~{WnPsW0;=Qp<eCnLM(8zl`anb~C4zwd&Oa1450@lFt4<*m!5@b2sIubF1tIeWY`aU2EZZ5F*tVcgI8`G*|j*977X2LBZu*9b<hw^@XvrTkKi{A+NzlosekHua%4(m@wy(2~!<hHjxmh`n76`=9gvsHXEO(LeykOU^Ls-zyAZP#qZFP^SY(+%HW_K@<-&98)Ev5X9&(|1pi0`z`~8SyL~rb(S*5W)KF0Zg!(y^g{ot`}0-zx8WGpItfd#G_cgD_bXot4-k`H7C_{~72~~2*55yhKd_LOV8$|qudM${p+8-<X5h8qqwCV%xHD$A{HKGK`cH0ON&)9exl{`;!H3_<1P1%&Y&Kp=d~fOo51Vy|4b%9O8){lt$lOYDkU#oEE}U{u*`&Zy9ECp@`9JTH=kHSMZ&}M;QqS!<Uhd<4*>4$!2}jp>CHwO(?e81dh+T3l_<k>enkk#krKw4>B`v<^CC2!@vje`zrMn|gwZ0@Gm{3ws-O&EOBI{S{y5uSrUPMvYnQ&>BqMH5@a{J-{>>98k<|SB|H!!!pSO5o$OWC~U#cPKAlY2=uSf5u1<^QC2%`qY~X=PZ>(T6ySNc~$wm*@pbhE}fGJFoTqeqI|xhL^i7=X1?SCe*p4gN&$Z@6Yw^How7LP+rg6_0f$>pvJ6-xv`B)DCV+t$%1^;Bm^fVS8=pMyJh>5MIuk3Im_J2KJ@Ft`13C7Y9O90Fbl8x<`P}zIiS@`hel0$+n|yg0^0t^8jTTJOzv}%iW34H)`0{z+lGo&vgJ0fX;SvuF!6g?w(pA2xp9dsa+9O^j|JCe#(fPRaH|^3{=Cco`E&hErWe;LhQJ@GQMh%qHa5qasLc76o=z?;hwC+3(6u>d=SsQmbp6`=ICakU(6&U0HcQ*yv}aA>i>)MoQ!}O0W0hZ1gb8cphBKqov13jxZn3ZR!B}}Rji;5uPJ%dZ*cT1q9rwuW>+ZDQ^N$16Bwh0>Il6Y1$h`>fnqW>QOxs`HxNl5@h+LACx!uHp#Yn1-mov?%9ayt64yHK<eJLgoJeV^l51Fj-uz<lI1@^21T)!pWH8Ala9gO-&DrfwB+aPbO4NTBL;4T>=7*P@V0tD?iiG~^BjKCHGlT1sjsbWgUWf~hjiO`JAEA{7Q;yybwCgu}tFO5Ew$gwyW94F6d;GL^I)#Eyd0k1Z;5(7r~0yuw>oPSNjE&U}=?x99JkPPo<8B63%XNS{xq9MZ@)^nvhQBmNNB3%h7CXGI}bFVMbnb(WM993KM5$`bWrX0{sKs;;n9mZ+QcfRscCPE8<zooGE)3|$<T8Veg2F{-sXY<DJ{R`Gf5YD>{-CjrIsnBortN0XLnsQptT#vKugnmE2DZcCpI{-0-J0*f}3xL*h|ALbn8Yo&wz3UXawL|1yfJ}_fM60v)rkJ-?tH=8~>keqbryGc)aV%Y01Dl<Umdoex@9|g!klM4>ydrbti~@7KPq`OwViWfw@28to$Pj~?Xogx1Vgv%|K%x#*rh$kkjO#|3(UO8<RYICHtc4hp>9YCP1{oo%L)=?Nh7ipPOo(A2*PloS3XvVcGe-9p+=Aei9|VE!4brF^+y&Z8%}0ns!<0f?ME$Pq8dl!VGT_@N3w{HnvjdV1xQFi?gSD|keKW#z6PfZ!VRXLoRsMJ~k*kU0=!xDaU-{twZE2yTfO8c`7=75go00Z-w{IF<LsMoQ9niD@^~A$2;M(cTY19V+j5E__G>8DFm_e0xzoaI-er4_B+Mw$3)_>*4{G{780kn_tejsb%UUsVUVXUpLn(kmC$`Q{pbrqM}<84eJW~buHF}B3*r|#jH1PkhIG2I-2l7S`#lUBn;zkfaS3Rqt0QUJs!F9TT2Mm$q4^IW0`=vD32v(K~+U!}%E0;yXdY~*5PTgZ;fXZ~EPh*u(JtW#(<rbIHiJbN8HRW8^+hL@37{T_NSY55Q<SJ5M&(6-}v@VxxzBF?NQo6$%#6wnUoOYt+xw$&4u;f$)KX{{z&43^?i8*n2kOzU|}+*x2otPUW90uz1}^^S5W5DRRZBe^t0fP-&~FfPau*F8r8WmTqPg$2WIQ?ueVUxg0&BeL>uEY+G44H8zZuwrgHRL$Rj%MsED7TppeV1t!mK`tXS#1d*8$T^~yK>4E?-X#jX)2c&Z6X0V7AB8?hD{<3WC|D1U2lWxSB2+(WNi3+)WB7A^?gyH))Ab|cBFscFqVX2T)VG(}f#9T!w!$^POst~HqL+mn!yJYk^^ZMOX&wi79gn1+ZU@W@i%-pltn=Hdd5i50=0PbLAg(InZ3T4!n@TH`X8s}5s1Q4N2}n2@wi2}zc7O8?)ythSlPKje848GQb%P`mnI;{D`J)r?Nb}MvV(>U_FWOdvnwA*28)O`ZhGP>A_ZpUGTyLhBWSWUyf;*#$sX}SNZK3lzzaO5b^Xl^PTD>iAONgi}A=*(MN~HLl2{X+}=9(uNYog(Xc3>x<f9_-;U?+NF)WO~E1f9Ma4UK7k%-y2C->vNRxG`_$o->k5U;@Vh?fRJB$52?6)Fd95*iri5&zYHShz7*w#O)p53a1lTT7AYJzhbLI^~;^4HQy2%YC9bS;uDLSJV1Z1YqYAab3p!+Y5j(f2to-vuFmU(zjYX^4Zyb(uOuW>dNx)LrS+SiLzEBeF<+5qg4cz)2so+9YlM#s{G3i<TR$C|?PkEC|Mje)weR$-^^p!WXFNkv2Ola0<J+`56&?XF!kojRaoORT6a~Y~6p16wSJsf=ob!Hzr!bZs3dK@ju-7Nmk*N5F>K_-;l#{n;o0)^eo$blrn^Al{9T_LlGZX{s*e^$Dx*NSHUP;h!P?oc#)IS-P&?g<3@9m8Ay2OP^{8tRn*)A>VC8a(dMgDsg?j7x=e%cjpBvWV89HE?6((ifWX7#z6_H{#yZ=eE1TK#6Om3?1|$9;{Dh8UMT#9k<Oqj1b`aE4u*AZDqPj1<_rY|=m=rl)cw4EbZ<N_S+4U7YLMo_5;VF(KTYaBO+ch_uhTgv9n@J}%AxK>!!3wG3OkwoeOyJTCf;jDd4RU;nzXesoy@(XQnpEjS!!7c={2OkTXd9Ld+dY}Z&{*H1Ik9)&F^h8gNyGzPYWSi9Ml{y6O>p^$|cJ7xD4R4Ok|8bgZhrI(bVSFcZHIRV2+iSh2mh$NZ4i!I^it#C=pXv8v-yV=`Q3x#Jx-J7Z2HBFYBv|4G?wVsEtm5Dq8D@{#MI(2%Z{{ReQ8sg>2th5n1v;Kn8e`y|TI_bq*S?*>Waoe98Pm&Bk&WIpj8tu<m)h(+5yel&;$+xu1tmfvgd1r?x{Gi)Hj3h0tGo=nuB{lopV1ZYVC`9R!L2#l2gDvUd=xEljD_vI^7S((o`4_vHsH*w2q`(>gQ_1{!4d@e`;f6+!nkGtsFyLP?Bjk1;ElHuG%Druc;0OduNHH+}W_%}`z6hV@pNE<`Y}$uHMtT?|iP9r*DBy&LPExyyqveijQZW{N#Fxcz@YrO28#i;j10+M7B`ozU2C{xLV_CJfBkEA{lf;AbQV~jqX;tq`PnyBBFl1)tOh$?15(I`?UhR>5gM@=gh*7eMJo&l0L2^Jc>659Z)%(B>Sv~cthZ!0|h>TVOB~#7NS|&~ZmhO}*A=Q|D=lFOX0Vm!&DC^go*+j_PjQKH5_$d{Vwvg`~zPkTkwT1#E6~SW7@WJtpj*Z=jjJ4xj1-=jc9dSEjx@2ngkU7dUyH%3FI!BZIz+Basjmtl17cIy}X6{-hGC$l0a61`uuhPT+fFR{s_r?mhugb|`uvxq+9RFIqHE&TYa<W{#8ACZsGMR-c!=@MVn|KGBnd3{4R__-R!kVp3oO$eMGDq4HSz2=M_L56R$3kqC<aRwBXV|+ut+{Se{Ulj;R005=E2G{TlY;{Xl^CVAV<Nok%=$K&T5~GOuk#n~810Mw|9A-{(Rw!n_V&QjzoSVA;E9?%#i0x)?9zk(3E<cljL)u{d^qx6xN5@)q_&s}V*k9pnd=FXpoSykIBYO8>+UrV)a4%>BF+SOpi4&Md0({Rz0F|W=@)&78wD+q7b_V|cXQ8$U>m+|GvbG7Q=coX*^umHs5&rI{eWH*i4p7*1I<9`zGhdY3!Tmw&~oXHSDIcOhd45tb@ZPjR!%{Q3nTH!<|0Y+2bm555B3wn1xN8x*Hpya^u!3?1x1H<TwtMW`|8hC(v!NBAXxTW9+!#r`K!NUmeQdylU#Mo|55g5t^ch2lB70QD<+v<5IZkcAuEqgA}V1W-Ivxj0}6}Rp9b+w42nfh%3KQ8GS5FDjr9@}&*zfK&*yHeVDetf6sD=yWDI<SMYrkao0&NCJTE4b_cP<E!J_pi5ekHGBt-Bs@uKHC$GRuOJCmIku3c2{R&%~lQ0e<Y`ivwLaqJ})qv@TPGxTyUuRlL9$g1mtR8(f?O725UvwA;MmIe--yIPIF)GOVID9m;zI*mz3W2Q0%-v@vS$O5oEY`6XJKH8>gg~XQ%g!XjVivFjGes4s#8VSd6f6iX{r;CrvLXPdz@#Evh-(V?5B6f5A-(6@hP9?welf2f|h~^O2QX{6t3Fm;K^ks$%KX*Hh1Tdyc9C&&2w7wH`QLKLvtvhcHkc4me*9Isn)i9XXk?{ptEpOe*@|9p;tdXKnDo#N^MXipEaWb-dVzd$P#;oCf)%ztlTh8TgzuT}S&tv&V8y0hH@+X>tU(AWC|Ap7XzPs#}wuqH!)F}34n0|(I|3z)byBK?}3<wV~EcM(S312!TEB65b{w;ef(V|jtjYg8iguOkKIcdCgtX7P!%<Q~s=!Qw2ZcvBpG#G(3>+`HohM=p}rb-RSs&M60JDKuFkNj2ct7i0OLUr$cRPT%F<X!(<B~P@0AJJ~cWJDc$R|}yh;VYceRJ~FxnB%op@nS=nC%3|LJoI}*nW>pDl{vrkr$5)!n^eXypm&g$e-E{nrdS$b{k!Urx{m=cL?xTw$<xFkIb3`QYt^)Qnt&WUNrF2%bA0lc$?-lMMODm*s}Viea4GuF@Z=RIV|I<&5Pb-XgrQOS&L*;7c1!i1(jAUWX(5lrBn;Le$sFprAlB4cl%5%nz`rS~vd7p3`!NfKUafS&&qf2Au3)1sMOzLtVgl;6m3WA7>|)umv197#&wHW|&9uA4Ap9pJ1j6-kH^d<Jg;jKhv6zJYU*3Y28xs5;1&d+^Qhc`MZrxEz`R6V*B{|!+n+A6$*Xon&8{*bsXyrlR;`8=@vBf4fNw^0{5p<1zPH#zzh<SxAlI5ENXoHmlCs_KxFeS35=tOS{$>D@8m=zrD_an%Eo3>N2%IU`Aw=~IPZ!_hh_bk@!u(j3sm8#hfs23?=FBbJa?U*Rd--#Ynzj7*Loo9oKlEdl|8hh_DF8BSRHZZ6t_R-qoaqM9!W&oujizf`Tfl6$8Pj#3jm{p`W*6bbkb$@Q?-IoaznsEW~MC(b-_<&frtc=Hm>g(}_*l${dtxis{mYiUZ12AiDL{f7jo^l~%cjKzpSZTL_m-RMntZ(nyg$w%b<8Y_mckj6IXQItX-cBvl2Ig*9ZSFb0i)jLE>s8%)sumaoA>F?U2`ZX3i=Wgz?Uks>bI)(hSjBo1D{Rd8Kgr+!?tm~;okcqv*PaZSiWN7?E1^Ca=T?M{&#-t$=z10R_mIdZF;6HnGo<N7)PWj)C464>FR-rMoP+gi(w)?E`4>!gUGFYl)%0uS4*)NrA@t`GqYns3JP<W}xGw|OHm&K6a1?0-ORIGQ7o*)AQ95tm6(XFBMi^r<?vKpSItTC>h;V0~3k^3ptq%R9?fJ#8+%*+f)WbLx=^q!$tDW>Lz~sdMHj?>o`QbA^7IqX_QPZ~l;_K;~?F(qFAR8Ex^}Cxp)y7V9rHXd6xi5Q%$L;F`yF!r_K+KC(5bk3bR3?ZBYu9Sd*eS3X)K!kffX!i`5d%UULZt!z{_;MU&E>r~)%y^pdoG9UPg;sRNEi`kW$NIeKNh6rT?phpuJ#%$aC6%_#9)`N6B;6!fatIa@~5BTt_46%1}|;DnL+#r$~-D$+HihA1`j~R(V)XywT;LW>wv@2LB$OE3cDC5G1cQF@OfN~Z*0Mt9Ub(?;PbEEfdGQXwPmKW7tPGA2IA#mHjs|P=GnsN!S^5(12hT3)pH-g+acf=9-c=uNKZ??GkzJpGbsBETl!;V3YqK7m{t!(f^JZ8%tEF_X*<u+779BDxOr0^RO6o)Gn(`h?L2>pE$;BXeC+FPdz3k_;b|8$p3}S`JPX{hbMJ;@e-Oy~&-Mifq<;)(EAhpSo{nlX!;W<7F=2;*nly>Odv^Gq`?ml?SqVdlRV#3nH4Qry5et^sB(u}`V6Qsdy4;8KvSJOxXQnxLHQ-)017w#-44!i{+jfUMbbheb4ra;XAPnXnHTirfnWh*VgyXf>LeMULdU)%_W}L()&6c<BTg^>N8o{EuU0}I!zQr5w4ewqe2|z||VkF&8%zzAr<w+R3ad+EHy@db!5PK1%Dbn|mec0y8i%j_q&F=X=icuq!WUQMJEMYi$DO9PSoAF@u<y!o)F7^lh+}8gSsrz@cy83P(2cCTXWzfnPzu%G!|NCL@HCap0RGnEiZn>n4pPMn^5qj6jJ-bZXRno~6dfAW9k)QN<-=d$J`7%HfCm<HeP)eVjV8R3unqA8BU93}}r}j^#mf!pNxh76%)O9CQg2AD&v9mZW)=1Yex5nI_Bo%8#5U-R%Z%c%wbL3>)d!~;SOA(bBO>KW2gc#T#Q{OB(ttTdRo3;MOK=V3tO9`=U{ao&{jP{c2vggKTUdTWrKX0a|T1!bW7d`fnYwrDriL0j<(|bj<`38JLGmzonKewwU^vYYeC;ACg7A3;VuuI-Z@RSgt9t}MKR@XxPJ4?bB9!jR8y1mBy$DyDp<FUPc^xR*1^dwpsBe@_3-=HPpZzeZ`v#7knGw=L!d-xYYT|$a^-3P^fk`!kKJI=9}NBRZp^~S<|I@qRoO3kJG>j?N`ZK_5h33%=?>mmOSvxrrQ{g+wfGLSgZnz;Q-X6zE3Zkps_8bq8@=1bmen4-*24wo;en1szO-sGX?dW#;RRHGv<tkY5(4Dd8nzm^5eTKauFn}8*b6<T77e{PMjcL9*)yTJR;|NVdDFeY~'}

def outline(radius):
    return zlib.decompress(base64.b85decode(OUTLINES[radius]))

HTML = r'''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Fire Dashboard</title><style>
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;height:100%;overflow:hidden;background:var(--bg);color:var(--text);font-family:Arial,sans-serif}
body{display:flex;flex-direction:column}
.topbar{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 14px;border-bottom:1px solid var(--line);background:linear-gradient(180deg,var(--panel),var(--bg))}
.timebox{display:flex;align-items:baseline;gap:10px;min-width:0}
.clock{font-size:40px;font-weight:800;letter-spacing:.5px;line-height:1}
.date{font-size:16px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.top-actions{display:flex;align-items:center;gap:10px}
.sync-note{font-size:13px;color:var(--muted)}
.btn{border:1px solid var(--line);background:var(--panel2);color:var(--text);border-radius:14px;padding:14px 16px;font-size:17px;min-height:52px;cursor:pointer}
.btn.primary{background:var(--blue2);border-color:var(--outline)}
.btn.small{min-height:44px;padding:10px 14px;font-size:15px}
.btn.wide{width:100%}
.workspace{display:flex;min-height:0;flex:1}
.sidebar{width:106px;flex:0 0 106px;border-right:1px solid var(--line);padding:6px;background:var(--panel);overflow:auto}
.tabbtn{width:100%;text-align:left;margin:0 0 10px 0;font-size:15px;font-weight:700;padding:16px 6px;border-radius:18px;border:1px solid var(--line);background:var(--panel);color:var(--text)}
.tabbtn.active{background:linear-gradient(180deg,var(--blue2),var(--blue2));border-color:var(--outline)}
.content{flex:1;min-width:0;padding:12px;overflow:auto}
.cards{display:grid;grid-template-columns:repeat(12,1fr);gap:12px}
.card{background:linear-gradient(180deg,var(--panel),var(--panel));border:1px solid var(--line);border-radius:18px;padding:14px;min-width:0}
.card h2,.card h3{margin:0 0 12px 0}
.span-12{grid-column:span 12}
.span-8{grid-column:span 8}
.span-7{grid-column:span 7}
.span-6{grid-column:span 6}
.span-5{grid-column:span 5}
.span-4{grid-column:span 4}
.list-item{padding:10px 0;border-bottom:1px solid var(--line)}
.list-item:last-child{border-bottom:0}
.muted{color:var(--muted)}
.empty{padding:8px 0;color:var(--muted)}
.section-title{font-size:24px;margin:0 0 10px 0}
.row{display:flex;gap:12px;align-items:center}
.row.wrap{flex-wrap:wrap}
.stack{display:flex;flex-direction:column;gap:10px}
.calendar-wrap{display:grid;grid-template-columns:1.35fr .95fr;gap:12px}
.month-grid{display:grid;grid-template-columns:repeat(7,1fr);gap:8px}
.day-head{font-size:13px;text-align:center;color:var(--muted);padding:4px 0 6px}
.day{position:relative;min-height:48px;padding:8px;border-radius:14px;border:1px solid var(--line);background:var(--panel)}
.day.blank{visibility:hidden}
.day.today{outline:2px solid var(--blue)}
.day.past::before,.day.past::after{content:'';position:absolute;left:8px;right:8px;top:50%;height:2px;background:rgba(var(--dangerRgb),.6);transform:rotate(-12deg)}
.day.past::before{transform:rotate(12deg)}
.day-num{font-size:18px;font-weight:800}
.dots{display:flex;gap:4px;flex-wrap:wrap;margin-top:6px}
.dot{width:8px;height:8px;border-radius:50%;background:var(--good)}
.day.past .dot{background:var(--warn)}
.trello-board{display:flex;gap:12px;overflow:auto;align-items:flex-start;padding-bottom:4px}
.trello-list{min-width:250px;max-width:290px}
.trello-card{padding:10px;border:1px solid var(--line);border-radius:12px;background:var(--panel);margin-bottom:10px}
.done{opacity:.7;text-decoration:line-through}
input,textarea{width:100%;background:var(--panel);border:1px solid var(--line);color:var(--text);border-radius:14px;padding:14px;font-size:16px;min-height:52px}
textarea{min-height:88px;resize:vertical}
.label{font-size:14px;font-weight:700;color:var(--muted);margin-bottom:6px}
.settings-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.note{font-size:13px;color:var(--muted);line-height:1.45}
.success{color:var(--good)}
.error{color:var(--danger)}
@media (max-width:650px){.calendar-wrap{grid-template-columns:1fr}
.cards .span-8,.cards .span-7,.cards .span-6,.cards .span-5,.cards .span-4{grid-column:span 12}
.settings-grid{grid-template-columns:1fr}}

body{font-size:16px}
.topbar{padding:8px 12px;background:var(--bg);min-height:62px;flex-shrink:0}
.timebox{gap:12px;align-items:center}
.clock{font-size:40px;font-variant-numeric:tabular-nums}
.date{font-size:15px;color:var(--text);white-space:normal;line-height:1.2}
.top-actions{gap:8px}
.sync-note{display:none}
.btn,.tabbtn{display:flex;align-items:center;justify-content:center;text-align:center;line-height:1.15;white-space:normal;font-weight:700}
.btn{background:var(--panel2);border-color:var(--line);border-radius:12px;min-height:48px}
.btn.primary{background:var(--blue2);border-color:var(--outline)}
.btn.small{min-height:44px;padding:8px 12px}
.sidebar{width:88px;flex:0 0 88px;background:var(--bg);padding:6px;border-color:var(--line)}
.tabbtn{min-height:58px;padding:8px 2px;margin:0 0 7px 0;font-size:15px;border-radius:12px;background:var(--panel);border-color:var(--line);flex-direction:column}
.tabbtn.active{background:var(--blue2);border-color:var(--outline);color:var(--text)}
.tabicon{font-size:20px;line-height:1.15;margin-bottom:3px}
.content{padding:9px;overscroll-behavior:contain}
.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:12px}
.card h2{font-size:20px;margin-bottom:10px}
.card h3{font-size:17px}
.cards{gap:9px}
.muted,.note,.empty{color:var(--muted)}
.list-item{padding:9px 0;border-color:var(--line);font-size:16px}
.list-item .muted{font-size:14px;margin-top:4px}
.home-grid{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.2fr);gap:9px;align-items:stretch}
.rings{display:flex;flex-wrap:wrap;justify-content:space-evenly;align-items:center;gap:8px;padding:6px 0}
.ring-unit{flex:1 1 90px;text-align:center;min-width:0}
.ring{width:90px;height:90px;border:9px solid var(--line);border-radius:50%;margin:0 auto 9px;display:flex;align-items:center;justify-content:center;font-weight:800;font-size:25px;color:var(--text)}
.ring-name{font-weight:700;font-size:16px}
.ring-caption{font-size:12px;color:var(--muted);margin-top:4px}
.battery{display:flex;align-items:center;gap:6px;font-size:16px;font-weight:700;white-space:nowrap}
.battery-shell{position:relative;width:27px;height:15px;border:2px solid var(--outline);border-radius:4px;padding:2px;display:inline-block;margin-right:2px}
.battery-shell:after{content:'';position:absolute;right:-5px;top:3px;width:3px;height:5px;background:var(--muted);border-radius:1px}
.battery-fill{display:block;height:100%;width:0;background:var(--blue);border-radius:1px}
.timeline-summary{color:var(--muted);font-size:14px;margin-bottom:8px}
.calendar-wrap{grid-template-columns:minmax(0,1.3fr) minmax(0,1fr);gap:9px}
.month-grid{gap:4px}
.day{min-height:46px;background:var(--tile);border-color:var(--line);border-radius:8px;padding:5px;text-align:center}
.day-num{font-size:18px}
.day.today{outline:2px solid var(--outline);background:var(--blue2)}
.day.past{background:var(--panel);color:var(--muted)}
.day.past::before,.day.past::after{background:var(--danger);left:6px;right:6px;opacity:.75}
.dots{justify-content:center;gap:3px;margin-top:4px}
.trello-list{min-width:200px;max-width:260px;background:var(--panel)}
.trello-card{background:var(--panel2);border-color:var(--line);border-left:4px solid var(--outline);font-size:16px}
.trello-list:nth-child(4n+2) .trello-card{border-left-color:var(--outline)}
.trello-list:nth-child(4n+3) .trello-card{border-left-color:var(--outline)}
.trello-list:nth-child(4n+4) .trello-card{border-left-color:var(--outline)}
input,textarea{background:var(--bg);border-color:var(--outline);color:var(--text);font-size:17px}
.label{color:var(--text)}
.settings-grid{gap:10px}
@media(max-width:740px){.clock{font-size:34px}
.date{font-size:13px}
.sidebar{width:76px;flex-basis:76px}
.tabbtn{font-size:13px;min-height:49px;margin-bottom:5px}
.tabicon{font-size:17px}
.topbar{min-height:54px;padding:6px 8px}
.btn.small{font-size:13px;min-height:40px;padding:6px 9px}
.content{padding:6px}
.card{padding:9px}
.card h2{font-size:18px}
.ring{width:72px;height:72px;border-width:7px;font-size:22px}
.ring-name{font-size:14px}
.home-grid{grid-template-columns:minmax(0,1fr) minmax(0,1.2fr)}
.calendar-wrap{grid-template-columns:minmax(0,1.3fr) minmax(0,1fr)}
.day-head{font-size:11px}
.day{min-height:36px;padding:3px}
.day-num{font-size:15px}
.list-item{font-size:15px}
.list-item .muted{font-size:12px}
.battery{font-size:14px}}
@media(max-width:480px){.home-grid,.calendar-wrap{grid-template-columns:1fr}
.date{max-width:110px}
.battery-shell{width:22px}
.sidebar{width:68px;flex-basis:68px}
.tabbtn{font-size:12px}}

.home-grid{height:100%;grid-template-rows:minmax(0,47%) minmax(0,1fr)}
.home-grid>.card{overflow:auto;min-height:0}
.home-grid>.card h2{position:sticky;top:0;background:var(--panel);z-index:1}
.home-grid .list-item{padding:6px 0}
.home-grid .list-item .muted{margin-top:3px}
.timeline-row:nth-of-type(4n+2) .timeline-event:not(.live):not(.past){border-left-color:var(--outline)}
.timeline-row:nth-of-type(4n+2) .timeline-event:not(.live):not(.past) .timeline-bar{background:var(--blue)}
.timeline-row:nth-of-type(4n+3) .timeline-event:not(.live):not(.past){border-left-color:var(--outline)}
.timeline-row:nth-of-type(4n+3) .timeline-event:not(.live):not(.past) .timeline-bar{background:var(--danger)}
.timeline-row:nth-of-type(4n+4) .timeline-event:not(.live):not(.past){border-left-color:var(--outline)}
.timeline-row:nth-of-type(4n+4) .timeline-event:not(.live):not(.past) .timeline-bar{background:var(--blue)}
@media(max-height:420px) and (min-width:481px){.home-grid{grid-template-rows:minmax(0,52%) minmax(0,1fr);gap:6px}
.home-grid .card h2{margin-bottom:5px}
.home-grid .ring{width:58px;height:58px;border-width:6px;margin-bottom:5px;font-size:20px}
.home-grid .ring-unit{flex-basis:72px}
.home-grid .rings{padding:2px 0;gap:4px}
.home-grid .ring-caption{font-size:11px;margin-top:2px}
.home-grid .list-item{padding:5px 0}
.tabbtn{min-height:44px;margin-bottom:4px;padding:4px 2px}
.tabicon{font-size:16px;margin-bottom:1px}}
@media(max-width:480px){.home-grid{height:auto;grid-template-rows:auto;}
.home-grid>.card{overflow:visible}}

/* Home, calendar and timeline layout */
.home-grid{grid-template-columns:minmax(0,1.25fr) minmax(0,1fr);grid-template-rows:minmax(0,1fr) minmax(0,1fr)}
.home-grid>.card{min-height:0;overflow:auto}
.home-progress{display:flex;flex-direction:column;justify-content:center}
.home-progress .rings{flex:1;min-height:0;flex-wrap:nowrap;padding:0}
.home-progress .ring-unit{flex:1 1 0}
.progress-svg{display:block;width:100%;height:clamp(65px,19vh,128px);margin:0 auto 2px}
.home-progress .ring-caption{margin-top:2px}
.year-progress{padding-top:8px;margin-top:8px;border-top:1px solid var(--line)}
.year-labels,.year-ends{display:flex;justify-content:space-between;gap:6px;font-size:13px}
.year-labels{font-weight:700}
.year-ends{color:var(--muted);font-size:11px;margin-top:4px}
.year-track{position:relative;height:8px;background:var(--line);border-radius:8px;margin:9px 4px 3px}
.year-fill{height:100%;background:var(--good);border-radius:8px}
.year-check{position:absolute;top:50%;width:13px;height:13px;border:2px solid var(--line);border-radius:50%;background:var(--good);transform:translate(-50%,-50%)}
.home-schedule .list-item{display:flex;align-items:center;gap:8px;padding:7px 0}
.schedule-time{flex:0 0 48px;font-weight:700;font-size:14px;line-height:1.2}
.schedule-time small{display:block;color:var(--muted);font-size:12px;font-weight:400}
.schedule-name{border-left:3px solid var(--good);padding-left:8px;font-weight:700;font-size:15px;overflow-wrap:anywhere;min-width:0}
.home-mini{display:flex;flex-direction:column}
.mini-head{display:flex;align-items:center;justify-content:space-between;gap:4px;flex-shrink:0;margin-bottom:3px}
.mini-head h2{margin:0!important;font-size:18px;text-align:center}
.mini-head .btn{padding:0 10px;min-height:40px;min-width:40px;font-size:22px}
.mini-grid{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));grid-template-rows:repeat(7,minmax(0,1fr));flex:1;min-height:130px;align-items:center;text-align:center;gap:1px}
.mini-weekday{color:var(--muted);font-size:12px}
.mini-day{font-size:17px;font-weight:700;display:flex;justify-content:center;align-items:center;height:100%}
.mini-day span{display:flex;align-items:center;justify-content:center;width:26px;height:26px;border-radius:50%}
.mini-day.out{color:var(--muted)}
.mini-day.elapsed{color:var(--muted)}
.mini-day.current span{background:var(--blue2);outline:1px solid var(--outline);color:var(--text)}
.home-weather{display:flex;flex-direction:column}
.calendar-full{height:100%;min-height:300px;grid-template-columns:minmax(0,1.45fr) minmax(0,.85fr)}
.calendar-full>.card{min-height:0;overflow:auto}
.calendar-full .month-card{display:flex;flex-direction:column}
.calendar-full .month-grid{flex:1;grid-template-rows:26px repeat(var(--weeks,6),minmax(34px,1fr));min-height:0}
.calendar-full .day{min-height:0;display:flex;flex-direction:column;align-items:center;justify-content:center;aspect-ratio:auto}
.calendar-full .day-num{font-size:23px}
.calendar-full .day.past{background:var(--redwash);border-color:var(--line);color:var(--muted);opacity:.72}
.calendar-full .day.past::before,.calendar-full .day.past::after{display:none;content:none}
.calendar-full .day.past .dot{background:var(--danger)}
.calendar-full .section-title{font-size:20px}
.calendar-full .month-card h2{margin-bottom:6px}
.timeline-full{height:100%;min-height:300px;display:flex;flex-direction:column;overflow:hidden}
.timeline-full h2{margin-bottom:6px}
.timeline-full .timeline-summary{margin-bottom:6px}
.timeline-chart{flex:1;min-height:0;overflow:auto;padding:0 14px 0 0}
.timeline-chart-inner{min-height:100%;height:100%;display:flex;flex-direction:column;--label-width:135px;min-width:460px}
.time-axis{height:32px;flex:0 0 32px;position:relative;margin-left:var(--label-width)}
.time-axis span{position:absolute;transform:translateX(-50%);font-size:10px;color:var(--muted);top:6px;white-space:nowrap}
.time-axis .major{font-size:13px;font-weight:800;color:var(--text);top:2px}
.time-axis span:first-child{transform:none}
.time-axis span:last-child{transform:translateX(-100%)}
.timeline-lanes{flex:1;min-height:210px;position:relative;display:flex;flex-direction:column}
.time-grid{position:absolute;top:0;bottom:0;left:var(--label-width);right:0;pointer-events:none}
.time-grid i{position:absolute;height:100%;border-left:1px dotted var(--outline)}
.time-grid i.major{border-left-color:var(--outline)}
.time-grid .current-line{position:absolute;top:0;bottom:0;width:2px;background:var(--good);z-index:3}
.event-lane{display:flex;align-items:stretch;flex:1 1 0;min-height:38px;position:relative}
.lane-caption{width:var(--label-width);flex:0 0 var(--label-width);display:flex;flex-direction:column;justify-content:center;padding-right:8px;font-size:14px;font-weight:700;overflow:hidden}
.lane-caption small{color:var(--muted);font-weight:400;font-size:12px;margin-top:3px}
.lane-plot{flex:1;position:relative;min-width:0}
.timed-block{position:absolute;top:12%;bottom:12%;border:1px solid var(--event-color);border-left-width:4px;border-radius:10px;background:var(--event-bg);color:var(--text);box-shadow:inset 0 1px 0 rgba(var(--textRgb),0.161);display:flex;align-items:center;overflow:hidden;white-space:nowrap;padding:4px;font-size:13px;font-weight:700;cursor:pointer}
.timed-block span{overflow:hidden;text-overflow:ellipsis}
.timed-block.passed{opacity:.66}
@media(max-width:740px){.calendar-full .day-num{font-size:18px}
.home-schedule .schedule-name{font-size:13px}
.home-schedule .schedule-time{flex-basis:39px;font-size:12px}
.schedule-time small{font-size:10px}
.mini-day{font-size:14px}
.mini-head h2{font-size:15px}
.mini-head .btn{min-height:34px;min-width:34px}
.mini-day span{width:20px;height:20px}
.year-labels{font-size:11px}
.timeline-chart-inner{--label-width:100px}
.lane-caption{font-size:12px}
.lane-caption small{font-size:10px}
.time-axis span:not(.major){font-size:8px}}
@media(max-height:420px){.home-grid{height:auto;grid-template-rows:repeat(2,minmax(170px,auto))}
.home-grid .card{min-height:170px}
.calendar-full{min-height:290px}
.timeline-full{min-height:290px}
.year-progress{padding-top:4px;margin-top:4px}}
/* Compact schedule and aligned time-axis labels. */
.home-schedule .list-item{padding:4px 0;min-height:0}
.home-schedule .schedule-time{line-height:1.02}
.home-schedule .schedule-time small{line-height:1.05}
.home-schedule h2{margin-bottom:5px}
.time-axis span:first-child,.time-axis span:last-child{transform:translateX(-50%)}
.timeline-chart{padding-right:20px}

.progress-svg{height:110px;height:clamp(65px,19vh,128px)} .timeline-lanes{min-height:210px} .timed-block{min-width:0}
.timed-block.instant{width:2px!important;padding:0;border:0;background:var(--event-color)}

.home-grid{grid-template-columns:repeat(6,minmax(0,1fr));grid-template-rows:minmax(0,1.08fr) minmax(0,1fr)}
.home-grid>.home-progress,.home-grid>.home-mini{grid-column:span 3}
.home-grid>.home-schedule,.home-grid>.home-tasks,.home-grid>.home-weather{grid-column:span 2}
.home-progress{justify-content:space-between}
.home-progress .progress-svg{height:clamp(48px,14vh,100px)}
.home-progress .rings{min-height:88px}
.home-progress .year-progress{margin-top:4px;padding-top:5px}
.home-progress .ring-caption{margin-top:0}
.home-progress .ring-name{font-size:15px}
.mini-day.current span{border-radius:6px}
.mini-day.elapsed{color:var(--blue)}
.mini-day.out{color:var(--text)}
.mini-day{min-height:0}
.mini-day span{width:25px;height:25px}
.mini-grid{min-height:0}
.home-grid .home-mini{overflow:hidden}
.home-tasks .task-title{font-weight:700;font-size:15px;overflow-wrap:break-word}
.home-tasks .muted{font-size:12px}
.home-grid>.card h2{font-size:18px}
.month-toolbar{display:flex;align-items:center;justify-content:space-between;gap:4px;flex-shrink:0}
.month-toolbar .section-title{margin:0;font-size:21px;font-weight:700}
.month-arrows{display:flex;gap:5px}
.month-arrows .btn{min-width:42px;padding:5px 10px;font-size:23px}
.mark-blue{background:var(--blue2);border-color:var(--outline)}
.mark-red{background:var(--redwash);border-color:var(--outline)}
.habit-message:empty{display:none}
.habit-message{font-size:12px;color:var(--danger)}
.calendar-full .day{color:var(--text);font-family:inherit;cursor:pointer;overflow:hidden;min-width:0}
.calendar-full .day.habit-blue{background:var(--blue2);border-color:var(--outline);color:var(--text)}
.calendar-full .day.habit-red{background:var(--redwash);border-color:var(--outline);color:var(--text)}
.calendar-full .day.habit-untracked{background:var(--tile);border-color:var(--line);color:var(--muted)}
.calendar-full .day.selected{outline:2px solid var(--outline);outline-offset:-2px}
.calendar-full .day.today:not(.selected){outline:2px solid var(--blue);outline-offset:-2px}
.calendar-full .day.today:not(.habit-red):not(.habit-blue){background:var(--tile)}
.hijri-day{font-size:10px;color:var(--warn);white-space:nowrap;line-height:1.1;margin-top:3px}
.agenda-card{display:flex;flex-direction:column}
.agenda-head{display:flex;align-items:center;justify-content:space-between;gap:5px;flex-shrink:0}
.agenda-head h2{margin:0 0 6px}
.agenda-head .btn{font-size:12px;padding:5px 8px}
.agenda-scroll{flex:1;min-height:0;overflow:auto}
.agenda-group{border-left:3px solid var(--outline);padding:3px 0 4px 9px;margin:8px 0 13px}
.agenda-group:nth-child(3n+2){border-color:var(--outline)}
.agenda-group:nth-child(3n+3){border-color:var(--outline)}
.agenda-date{font-weight:800;color:var(--blue);font-size:14px;margin:0 0 5px}
.agenda-event{padding:6px 0;border-bottom:1px solid var(--line);overflow-wrap:break-word}
.agenda-event:last-child{border:0}
.agenda-name{font-size:15px;font-weight:700}
.agenda-event small{font-size:12px;display:block;margin-top:3px}
@media(max-height:450px){.home-grid{height:auto;grid-template-rows:minmax(205px,auto) minmax(180px,auto)}
.home-grid>.card{min-height:0}
.home-progress .progress-svg{height:75px}
.calendar-full{min-height:390px}}
@media(max-width:740px){.home-grid .home-weather h2,.home-grid .home-tasks h2,.home-grid .home-schedule h2{font-size:15px}
.home-tasks .task-title{font-size:13px}
.home-progress .ring-name{font-size:13px}
.home-progress .ring-caption{font-size:11px}
.month-toolbar .section-title{font-size:17px}
.hijri-day{font-size:9px}
.calendar-full .day-num{font-size:17px}
.calendar-full .month-grid{gap:3px}
.agenda-name{font-size:13px}}
@media(max-width:480px){.home-grid{height:auto;grid-template-columns:1fr;grid-template-rows:auto}
.home-grid>.card{grid-column:1;min-height:180px}}


.header-left{display:flex;align-items:center;gap:12px;min-width:0}
.settings-shortcut{width:48px;min-width:48px;height:48px;padding:0;font-size:26px;flex-shrink:0}
.settings-shortcut.active{background:var(--blue2);border-color:var(--outline)}
.refresh-icon{display:inline-block;margin-right:6px;font-size:20px;line-height:1}
.refreshing .refresh-icon{animation:refresh-spin .8s linear infinite}
.refreshing{opacity:.85}
.refresh-ok{border-color:var(--outline)!important}
.refresh-error{border-color:var(--outline)!important}
@keyframes refresh-spin{to{transform:rotate(360deg)}}
.event-lane{flex:0 0 58px;min-height:58px;max-height:58px}
.timed-block{top:50%;bottom:auto;height:42px;min-height:42px;max-height:42px;transform:translateY(-50%)}
.timeline-chart-inner{height:auto;min-height:100%}
.timeline-lanes{flex:1 0 auto}
.lane-caption{overflow:hidden}
.lane-caption small{flex-shrink:0}
.timeline-chart{overflow:auto}
@media(max-width:740px){.header-left{gap:7px}
.settings-shortcut{width:42px;min-width:42px;height:42px;min-height:42px}
.event-lane{flex-basis:52px;min-height:52px;max-height:52px}
.timed-block{height:38px;min-height:38px;max-height:38px}}
@media(max-width:480px){.header-left .date{font-size:11px}
.header-left .timebox{gap:5px}
.refresh-icon{margin-right:3px}}
/* Home and shared tablet controls */
button{cursor:pointer;font-family:inherit;color:inherit;touch-action:manipulation}
button:focus-visible{outline:2px solid var(--outline);outline-offset:2px}
button:active{filter:brightness(1.22)}
.still .refresh-icon{animation:none}
.clock{white-space:nowrap}
.sidebar{display:flex;flex-direction:column;gap:5px}
.tabbtn{margin:0;min-height:45px;max-height:75px;flex:1 0 45px;padding:3px 0}
.home-grid{grid-template-columns:repeat(12,minmax(0,1fr));grid-template-rows:minmax(0,1.05fr) minmax(0,1fr)}
.home-grid>.home-progress{grid-column:span 7;background:linear-gradient(120deg,var(--tile),var(--panel) 60%)}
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
.year-labels{font-size:14px}
.year-fill,.year-check{background:var(--yearBar)}
.year-track{margin:10px 4px 5px}
.home-grid .home-weather{padding:12px 15px;justify-content:space-between;background:radial-gradient(ellipse at 8% 28%,var(--blue2),transparent 65%),linear-gradient(150deg,var(--tile),var(--panel));border-color:var(--line);gap:4px}
.wx-head{display:flex;align-items:center;gap:9px}
.sky,.tiny-sky{width:54px;display:inline-block;flex:none;line-height:0}
.sky svg,.tiny-sky svg{width:100%;height:auto}
.detail-stats small,.wx-head small,.time-strip small{font-size:12px;display:block;color:var(--muted)}
.detail-stats strong{display:block;margin-top:4px;font-size:15px}
.tiny-sky{width:23px;margin:2px auto;display:block}
.stamp{font-size:11px;color:var(--muted);text-align:right}
.cached{color:var(--danger)!important}
/* Weather */
.weather-page{height:100%;min-height:420px;display:flex;flex-direction:column;gap:8px}
.wx-toolbar,.control-head,.wx-foot,.wx-caption,.place,.legend,.option{display:flex;align-items:center;justify-content:space-between;gap:9px}
.wx-toolbar h2,.control-head h2{font-size:24px;margin:0 auto 0 4px;letter-spacing:-.5px}
.segments{display:flex;background:var(--panel);border:1px solid var(--line);padding:3px;border-radius:13px;gap:3px}
.segments button,.time-strip button,.setting-menu button,.place{border:1px solid transparent;border-radius:9px;background:none;font-size:14px;font-weight:600;padding:9px 14px;color:var(--muted)}
.segments button{min-width:56px;min-height:35px}
.segments .chosen,.time-strip .chosen,.setting-menu .current{background:var(--blue2);color:var(--text);border-color:var(--outline)}
.wx-body{flex:1;min-height:0;display:grid;grid-template-columns:minmax(0,1fr) minmax(247px,29%);gap:9px}
.map-card,.location-card{display:flex;flex-direction:column;min-height:0;overflow:hidden}
.map-card{padding:0;position:relative;border-color:var(--line)}
.atlas{position:relative;flex:1;isolation:isolate;overflow:hidden;background:radial-gradient(ellipse at 48% 50%,var(--blue2),var(--blue2) 74%);min-height:0}
.basemap{width:100%;height:100%;position:absolute;inset:0;overflow:visible;pointer-events:none}
.atlas:after{content:'';position:absolute;inset:0;box-shadow:inset 0 0 35px rgba(var(--shadowRgb),0.2);pointer-events:none}
.compass,.map-scale{position:absolute;color:var(--muted);font-size:11px;text-shadow:0 1px 3px var(--mapEdge)}
.compass{right:13px;top:12px;text-align:center}
.compass span{display:block}
.map-scale{bottom:7px;left:10px}
.pin{position:absolute;background:none;border:0;width:28px;height:28px;padding:0;transform:translate(-50%,-50%);border-radius:50%;font-size:12px;z-index:1}
.pin:before{content:'';background:var(--ink);box-shadow:0 0 0 2px var(--line),0 0 9px var(--ink);width:8px;height:8px;position:absolute;top:10px;left:10px;border-radius:50%}
.pin.picked{z-index:3;box-shadow:inset 0 0 0 1px rgba(var(--mapGridTextRgb),0.502);background:rgba(var(--mapGridRgb),0.133)}
.pin.picked:before{background:var(--muted);width:10px;height:10px;top:9px;left:9px}
.pin i{position:absolute;left:50%;top:50%;height:1px;transform-origin:0 50%;background:rgba(var(--mapPathRgb),0.533);pointer-events:none;z-index:-1}
.map-label{background:rgba(var(--mapLabelRgb),0.961);position:absolute;transform:translate(14px,14px);display:flex;gap:5px;align-items:center;padding:4px 6px;border:1px solid var(--outline);border-radius:7px;white-space:nowrap}
.map-name{color:var(--text)}
.map-label b{font-size:13px}
.arrow{display:inline-block;line-height:1;font-size:16px;font-weight:bold}
.picked .map-label{border-color:var(--outline);background:var(--blue2);box-shadow:0 2px 8px rgba(var(--shadowRgb),0.267)}
.legend{padding:9px 12px;font-size:12px;justify-content:flex-end;background:var(--panel)}
.legend b{margin-right:auto}
.time-strip{display:flex;padding:6px;gap:5px;background:var(--panel)}
.time-strip button{flex:1;min-width:0;padding:5px 2px;font-size:14px}
.time-strip small{margin-top:3px}
.location-card{padding:14px;background:linear-gradient(160deg,var(--blue2),var(--panel) 56%)}
.wx-head>div{margin-right:auto}
.wx-head strong{font-size:20px}
.wx-head small{margin-top:4px}
.wx-head .sky{width:38px}
.detail-temp{font-size:30px;letter-spacing:-1px}
.wx-description{font-size:13px;color:var(--blue);margin:10px 0}
.detail-stats{display:grid;grid-template-columns:1fr 1fr;gap:1px;background:rgba(var(--textRgb),0.075);border-radius:11px;overflow:hidden;flex-shrink:0}
.detail-stats>div{padding:9px;background:var(--panel)}
.detail-stats strong{font-size:17px}
.wx-caption{margin:15px 0 5px;color:var(--muted);font-size:12px;font-weight:bold}
.place-list{flex:1;overflow:auto;min-height:0;scrollbar-width:thin}
.place{width:100%;padding:10px 8px;font-weight:400;border-bottom:1px solid rgba(var(--textRgb),0.086);border-radius:0;color:var(--text)}
.place.selected{background:var(--blue2);border-radius:8px}
.place .arrow{margin-right:6px}
.wx-foot{color:var(--muted);font-size:12px;margin:0 3px;flex-wrap:wrap;gap:4px}
.wx-foot a{color:var(--blue)}
.map-blank{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);padding:18px;border:1px solid var(--outline);background:rgba(var(--mapLabelRgb),0.933);border-radius:14px;text-align:center}
.map-blank button{margin:14px auto 0}
/* Settings */
.control-room{max-width:1024px;margin:0 auto;padding:8px}
.control-head{margin:0 0 15px}
.controls-grid{display:grid;grid-template-columns:195px minmax(0,1fr);gap:14px}
.setting-menu{display:flex;flex-direction:column;gap:6px}
.setting-menu button{display:flex;align-items:center;gap:11px;padding:13px 10px;font-size:15px;text-align:left}
.setting-menu span{width:25px;font-size:21px;line-height:1;text-align:center;color:var(--blue)}
.setting-pane,.gate{padding:22px;background:linear-gradient(145deg,var(--tile),var(--panel) 70%)}
.gate{width:100%;max-width:405px;margin:clamp(0px,7vh,72px) auto 0;border-radius:21px;background:radial-gradient(ellipse at top,var(--blue2),var(--panel) 54%);padding:26px}
.gate h2,.gate p{text-align:center}
.gate p{margin:8px 0 20px;font-size:14px}
.setting-pane h2,.gate h2{letter-spacing:-.4px;font-size:22px;margin-bottom:5px}
.subpane .note{margin:0 0 16px}
.control-room .label{display:block}
.option{border-top:1px solid var(--line);padding:11px 0;font-size:15px}
.option:last-child{padding-bottom:0}
.control-room input{min-height:46px;padding:11px;font-size:15px;border-radius:11px}
.subpane>.row,.subpane>.btn,.subpane>.error,.subpane>.success{margin-top:14px}
.subpane>div>.label{margin-top:12px}
#prefNote{text-align:center;font-size:13px;margin:15px 0 2px;color:var(--blue)}
#prefNote.success{color:var(--good)}
#prefNote.error{color:var(--danger)}
@media(min-height:710px) and (min-width:950px){.tiny-sky{width:29px}
 .home-grid .home-weather{padding:15px 18px;gap:6px}
 .home-progress .ring-name{font-size:19px}
.home-progress .ring-caption{font-size:15px}
 .mini-day{font-size:20px}
.mini-day span{height:32px;width:32px}
 .pin{font-size:13px}
.map-label{padding:6px 8px}
}
@media(max-height:630px),(max-width:950px){
 .home-grid .home-weather{gap:3px;padding:9px 11px}
.sky{width:43px}
.tiny-sky{width:20px}
 .home-progress .year-progress{padding-top:6px;margin-top:6px}
.year-track{margin:7px 4px 3px}
 .location-card{padding:10px}
.detail-stats>div{padding:7px}
.wx-caption{margin-top:9px}
 .control-room{padding:3px}
.controls-grid{grid-template-columns:165px minmax(0,1fr);gap:10px}
 .setting-pane{padding:15px}
.option{padding:7px 0;font-size:14px}
.segments button{padding:7px 9px}
 .gate{margin-top:4px;padding:20px}
.control-head{margin-bottom:10px}
}
@media(max-height:555px) and (min-width:701px){
 .home-grid{min-height:395px}
.home-grid .home-weather{gap:2px;padding:6px 9px}
 .home-progress .ring-caption,.year-ends{display:none}
.mini-day span{height:20px;width:20px}
 .mini-head .btn{min-height:32px}
.wx-toolbar h2{font-size:20px}
}
@media(max-width:890px){
 .wx-toolbar h2{font-size:19px}
.weather-page{gap:5px}
 .wx-body{grid-template-columns:minmax(0,1fr) 222px;gap:6px}
 .wx-head strong{font-size:17px}
.wx-head .sky{width:29px}
.detail-temp{font-size:26px}
 .wx-head small,.detail-stats small{font-size:11px}
.detail-stats strong{font-size:15px}
 .home-grid .home-weather{padding:8px}
 .pin{font-size:11px}
.map-label{padding:3px 4px;gap:3px}
.map-label b{font-size:12px}
 .segments button{padding:7px 8px;min-width:48px;font-size:13px}
 .date{font-size:13px}
.clock{font-size:32px}
}
@media(max-width:700px){
 .home-grid{height:auto;grid-template-columns:repeat(2,minmax(0,1fr));grid-template-rows:245px 225px auto}
 .home-grid>.card,.balanced .home-grid>.card{grid-column:span 1}
 .home-grid>.home-weather,.balanced .home-grid>.home-weather{grid-column:span 2;min-height:219px}
 .home-progress .year-labels{font-size:11px}
.home-grid .mini-head h2{font-size:15px}
 .controls-grid{display:block}
.setting-menu{flex-direction:row;gap:3px;margin-bottom:10px}
 .setting-menu button{font-size:13px;justify-content:center;flex:1;padding:11px 3px;gap:3px}
.setting-menu span{display:none}
 .weather-page{height:auto}
.wx-body{display:flex;flex-direction:column}
.map-card{height:465px}
 .location-card{height:400px}
.wx-toolbar h2{display:none}
.wx-toolbar{flex-wrap:wrap}
 .header-left .date{display:none}
.wx-foot{font-size:11px}
.option{flex-wrap:wrap}
}
@media(max-width:540px){
 .home-grid{display:flex;flex-direction:column}
.home-grid>.card{min-height:185px;max-height:310px}
 .home-grid>.home-progress,.home-grid>.home-mini{height:254px}
 .setting-menu{display:grid;grid-template-columns:1fr 1fr}
.clock{font-size:22px}
 .topbar,.top-actions{gap:5px}
.battery-shell{display:none}
.battery{font-size:12px}
 .map-card{height:400px}
.legend{font-size:10px;gap:4px}
.year-labels{font-size:12px}
 .weather-page .segments{flex:1}
.weather-page .segments button{flex:1}
 .gate{padding:14px}
.header-left{gap:4px}
.mini-day span{height:22px;width:22px}
}
.home-weather{cursor:pointer}
.time-strip button:disabled{opacity:.4;cursor:default}
.peak{font-size:12px;padding-top:9px;color:var(--blue)}
.wx-description,.peak,.wx-caption,.wx-head{flex-shrink:0}
@media(max-width:780px){.wx-toolbar h2{display:none}
.wx-toolbar{justify-content:space-between}}
@media(max-width:830px){.option{flex-wrap:wrap}}
@media(max-height:510px){.weather-page{min-height:373px}
.wx-description,.wx-caption{margin:6px 0}
.peak{padding-top:5px}}
@media(max-width:460px){.legend{flex-wrap:wrap;justify-content:space-between}
.legend b{width:100%}}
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
.home-weather .stamp{grid-column:1/-1}
.home-weather .empty{grid-column:1/-1}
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

.update-badge{background:var(--blue2)!important;border-color:var(--outline)!important;color:var(--good)!important;font-weight:700;white-space:nowrap}
.update-version{display:flex;justify-content:space-between;align-items:center;border:1px solid var(--line);background:var(--blue2);padding:15px;border-radius:12px;font-size:16px}
.update-version span{color:var(--blue);font-weight:700}
.update-detail{margin:14px 0;white-space:pre-line;overflow-wrap:anywhere;font-size:15px;line-height:1.5}
.update-controls{gap:8px;flex-wrap:wrap}
.update-controls .btn{min-height:46px}
.update-badge[hidden],.update-controls [hidden]{display:none!important}
@media(max-width:890px){.update-badge{font-size:13px;padding:7px 9px;min-width:0}}
@media(max-width:540px){.update-badge{font-size:12px;padding:6px}}
/* Tablet navigation. Keep the bottom corner clear for WallPanel. */
.nav-rail{flex:0 0 88px;min-width:0;padding-bottom:72px;background:var(--bg);border-right:1px solid var(--line);position:relative}
.nav-rail .sidebar{width:100%;height:100%;position:relative;border:0;overflow-y:auto;overflow-x:hidden;overscroll-behavior:contain;scrollbar-width:none;touch-action:pan-y;padding:6px 6px 22px;gap:6px}
.sidebar::-webkit-scrollbar{display:none}
.nav-rail:after{content:'';position:absolute;bottom:71px;left:0;right:0;height:25px;pointer-events:none;background:linear-gradient(transparent,var(--bg))}
.nav-rail .tabbtn{flex:1 0 60px;min-height:60px;max-height:76px;font-size:14px}
[hidden]{display:none!important}
/* Home */
.home-progress .ring-unit{display:flex;flex-flow:row nowrap;height:100%;gap:7px;padding:0 4px}
.ring-words{flex:none;text-align:left}
.home-progress .ring-graphic{height:100%;min-width:0}
.home-progress .ring-name{font-size:19px}
.home-progress .ring-caption{display:block;font-size:13px;color:var(--muted);margin-top:5px}
.home-progress .year-progress{padding:6px 3px 0;margin-top:7px}
.home-mini[role],.home-weather[role]{cursor:pointer;touch-action:manipulation}
.home-mini:focus-visible,.home-weather:focus-visible{outline:2px solid var(--blue)}
.mini-day{position:relative;color:var(--text)}
.mini-day.elapsed{color:var(--muted);font-weight:500}
.mini-day.current span{background:var(--blue2);outline-color:var(--outline)}
.mini-day .day-dash{position:absolute;top:2px;width:19px;height:3px;border-radius:4px;z-index:1}
.day-dash.blue,.journal .blue:not(.log-day){background:var(--blue)}
.day-dash.red,.journal .red:not(.log-day){background:var(--danger)}
.home-mini .mini-head button,.month-toolbar button.btn.small{min-width:65px;height:42px;padding:0;font-size:24px}
.home-grid>.home-weather{display:flex;flex-direction:column;background:var(--panel);border-color:var(--line);padding:13px 16px;gap:5px}
.conditions-title,.conditions,.current-stats{display:flex;align-items:center;justify-content:space-between}
.conditions-title strong{font-size:18px}
.conditions-title span{font-size:12px;color:var(--muted)}
.conditions{flex:1;justify-content:center;gap:9%;min-height:0}
.conditions .sky{width:30%;max-width:96px}
.conditions b{display:block;line-height:1.1;font-size:clamp(36px,6.6vh,66px);letter-spacing:-2px}
.conditions span:not(.sky){color:var(--muted);margin-top:4px;font-size:16px}
.current-stats{padding:12px 0 4px;border-top:1px solid var(--line);gap:5px}
.current-stats small{color:var(--muted);font-size:12px;display:block;margin-bottom:5px}
.current-stats strong{font-size:15px}
/* Month and Agenda */
.month-toolbar .section-title{flex:1;text-align:center}
.hijri-range{display:block;font-size:12px;color:var(--muted);margin-top:3px;font-weight:400}
.calendar-tools,.mark-group,.checkin,.history-head,.csv-actions{display:flex;align-items:center;gap:7px}
.calendar-tools{margin:10px 0 5px;position:relative}
.calendar-target{flex:1;text-align:right;font-size:14px;margin-right:5px;color:var(--muted)}
.calendar-tools .btn,.mark-group button,.return-now,.values-button{font-weight:700;font-size:14px;min-height:41px;border:1px solid var(--line);border-radius:10px;background:var(--panel2);padding:8px 12px}
.hijri-toggle[aria-pressed=true]{background:var(--line);border-color:var(--outline);color:var(--warn)}
.mark-group .mark-blue,.log-day.blue{background:var(--blue2);color:var(--muted);border-color:var(--outline)}
.mark-group .mark-red,.log-day.red{background:var(--panel2);color:var(--danger);border-color:var(--outline)}
.mark-group .checked{box-shadow:inset 0 0 0 1px currentColor}
.mark-group .mark-clear{font-size:13px;font-weight:500;color:var(--muted)}
.mark-group button:disabled,.csv-actions button:disabled,.csv-review button:disabled{opacity:.38}
.habit-message:not(:empty){position:absolute;top:100%;left:0;z-index:5;padding:6px;background:var(--tile);border-radius:6px}
.calendar-full .month-grid{grid-template-rows:24px repeat(var(--weeks,6),minmax(32px,1fr));gap:5px}
.calendar-full .day{position:relative;border-radius:11px;background:var(--tile);border:1px solid var(--line)}
.calendar-full .day.blank{visibility:hidden}
.calendar-full .day.habit-untracked{background:var(--panel);border-color:var(--line);color:var(--muted)}
.calendar-full .day.habit-blue{background:var(--line);border-color:var(--outline);color:var(--muted)}
.calendar-full .day.habit-red{background:var(--panel2);border-color:var(--line);color:var(--danger)}
.calendar-full .day.today{outline:2px solid var(--outline);outline-offset:-2px;color:var(--text)}
.calendar-full .day.selected{outline:2px solid var(--outline);outline-offset:-2px}
.calendar-full .day:has(.hijri-day){align-items:flex-start;padding-left:10%}
.calendar-full .day .hijri-day{position:absolute;right:7%;top:12%;font-weight:500;color:var(--muted);font-size:12px;margin:0}
.calendar-full .day .dots{position:absolute;bottom:7%;left:0;right:0;margin:0}
.agenda-card .agenda-head{min-height:42px;padding:0 1px}
.agenda-head h2{margin:0}
.agenda-scroll{padding:4px 1px}
.agenda-scroll .agenda-group{border:1px solid var(--line);background:var(--tile);border-radius:12px;margin:7px 0 12px;padding:0;overflow:hidden}
.agenda-group .agenda-date{display:flex;align-items:center;justify-content:space-between;width:100%;margin:0;border:0;padding:11px 12px;background:var(--panel2);color:var(--text);font-size:16px;text-align:left;font-weight:700}
.agenda-date small{color:var(--muted);font-size:13px}
.agenda-event{position:relative;display:flex;align-items:center;gap:10px;padding:11px 10px 11px 16px;border-color:var(--line)}
.agenda-event:before{content:'';position:absolute;left:6px;top:9px;bottom:9px;width:3px;border-radius:3px;background:var(--muted)}
.agenda-time{font-size:14px;flex:0 0 47px;font-weight:700}
.agenda-time small{font-weight:400;font-size:12px;margin-top:2px}
.agenda-name{overflow-wrap:anywhere;min-width:0;font-weight:500}
/* Check-in, periods and weekday distribution */
.journal{height:100%;min-height:435px;display:grid;grid-template-columns:minmax(0,.95fr) minmax(0,1.15fr);grid-template-rows:auto minmax(205px,1.06fr) minmax(160px,1fr);gap:9px}
.journal>.card{min-height:0;display:flex;flex-direction:column;padding:14px 17px}
.journal .checkin{position:relative;grid-column:1/-1;flex-direction:row;padding:10px 15px;gap:12px}
.selected-date strong{font-size:21px}
.selected-date small{color:var(--muted);font-size:14px;margin-left:10px}
.checkin .mark-group{margin-left:auto}
.checkin button{min-width:96px;font-size:16px}
.checkin .mark-clear,.checkin .return-now{font-size:14px;min-width:59px}
.run-pair{display:flex;justify-content:space-around;border-bottom:1px solid var(--line);padding-bottom:10px}
.run-pair>div{flex:1;text-align:center}
.run-pair>div+div{border-left:1px solid var(--line)}
.run-pair strong{display:block;margin-top:3px;font-size:31px;color:var(--blue);line-height:1.1}
.run-pair strong span{font-size:16px}
.journal small{font-size:13px;color:var(--muted)}
.period-results{flex:1;min-height:0;display:flex;align-items:center;justify-content:space-evenly;gap:10px;padding-top:9px}
.score-ring{position:relative;display:grid;place-items:center;background:var(--line);width:clamp(80px,17vh,145px);height:clamp(80px,17vh,145px);border-radius:50%}
.score-ring:before{content:'';position:absolute;inset:10%;border-radius:50%;background:var(--panel)}
.score-ring strong{position:relative;font-size:clamp(18px,3.3vh,30px)}
.breakdown{width:46%;font-size:14px}
.breakdown>div{margin-top:7px;background:none!important;display:flex;align-items:center;gap:7px;color:var(--muted)}
.breakdown>div b{margin-left:auto;color:var(--text)}
.breakdown i{height:9px;width:9px;background:var(--line);border-radius:50%}
.breakdown .red i{background:var(--danger)}
.breakdown .blue i{background:var(--blue)}
.journal h2{margin:0;font-size:18px}
.history-head{justify-content:space-between}
.history-head .segments button{padding:5px 10px;font-size:13px;min-height:32px}
.history-cells{display:grid;flex:1;min-height:0;grid-template-columns:repeat(7,minmax(0,1fr));grid-template-rows:20px;grid-auto-rows:1fr;gap:5px;margin-top:7px}
.history-cells small{text-align:center;align-self:center}
.log-day{border-radius:8px;padding:0;font-size:16px;border:1px solid var(--line);background:var(--tile);color:var(--muted);font-weight:600}
.log-day.picked-day{outline:2px solid var(--outline);outline-offset:-2px}
.month-bars{flex:1;display:grid;grid-template-rows:repeat(6,1fr);margin-top:8px}
.journal-row{display:grid;grid-template-columns:36px 1fr 44px;align-items:center;gap:8px;font-size:14px}
.journal-row b{text-align:right;font-size:13px}
.split-bar,.weekday-bar{display:flex;overflow:hidden;background:var(--panel2);border-radius:5px}
.split-bar{height:11px}
.weekday-bar{width:50%;max-width:38px;flex-direction:column;flex:1;margin:5px 0}
.week-bars{display:flex;flex:1;min-height:0;gap:5px;margin:12px 0 6px}
.week-bars>div{flex:1;display:flex;flex-direction:column;align-items:center;font-size:13px}
.record-note{color:var(--muted);text-align:center;font-size:12px}
.csv-info,.csv-review:not(:empty){background:var(--panel2);padding:13px;border-radius:10px;margin-bottom:12px;overflow-wrap:anywhere}
.csv-actions{flex-wrap:wrap;margin:12px 0}
.csv-review label{display:flex;align-items:center;font-size:14px;margin-bottom:10px;gap:10px}
.control-room .csv-review input{width:22px;min-height:22px;flex-shrink:0}
.csv-review p{font-size:14px}
/* Shaded forecast field and quiet city selection */
.field-map,.flow-map{position:absolute;pointer-events:none}
.field-map{left:50%;top:50%;transform:translate(-50%,-50%)}
.flow-map{left:0;top:0;width:100%;height:100%}
.compass,.map-scale{z-index:1}
.atlas .pin:not(.picked):before{background:var(--muted);box-shadow:0 0 0 1.5px var(--line);opacity:.88;height:6px;width:6px;top:11px;left:11px}
.atlas .pin.picked .map-label{background:var(--panel);border-color:var(--outline)}
.map-card,.location-card,.time-strip,.legend{background:var(--panel);border-color:var(--line)}
.legend{padding:11px 14px;gap:10px;font-size:13px}
.legend .ramp{width:31%;height:7px;border-radius:6px}
.values-button{order:3;min-height:44px;padding:8px 14px}
.values-button[aria-pressed=true]{background:var(--blue2);border-color:var(--blue)}
.wx-toolbar{justify-content:flex-start}
.wx-toolbar .segments:nth-of-type(2){margin-left:auto}
.location-card{padding:16px}
.detail-stats{background:none;gap:7px;overflow:visible}
.detail-stats>div{background:var(--tile);border-radius:9px;padding:10px}
.detail-stats strong{font-size:16px}
.peak{color:var(--muted)}
.wx-caption{border-top:1px solid var(--line);padding-top:12px}
.place.selected{background:var(--blue2)}
.wx-foot{font-size:11px}
.time-strip{gap:8px}
@media(max-height:670px),(max-width:950px){
 .journal>.card{padding:10px 12px}
.journal .checkin{padding:7px 12px}
 .score-ring{width:clamp(77px,15vh,100px);height:clamp(77px,15vh,100px)}
 .run-pair strong{font-size:26px}
.breakdown{font-size:13px}
.breakdown>div{margin-top:5px}
 .journal h2{font-size:17px}
.journal-row{font-size:13px}
 .history-cells{gap:4px;margin-top:4px}
.history-head .segments button{min-height:30px}
 .location-card{padding:11px}
.detail-stats>div{padding:8px}
.wx-caption{margin-top:10px;padding-top:9px}
 .month-toolbar button.btn.small,.home-mini .mini-head button{min-width:56px;min-height:36px;height:36px}
 .mini-day span{height:80%;max-height:26px;max-width:27px}
.mini-day .day-dash{height:2px;top:0}
 .calendar-tools{margin:7px 0 3px}
.calendar-tools button,.calendar-tools .btn{font-size:13px;padding:6px 9px;min-height:37px}
 .calendar-full .day-num{font-size:20px}
.calendar-full .day .hijri-day{font-size:11px}
 .home-progress .ring-name{font-size:17px}
.home-progress .ring-caption{font-size:12px}
 .home-grid>.home-weather{padding:11px 12px}
}
@media(max-height:560px),(max-width:900px){
 .home-progress .ring-unit{padding:0 2px;gap:5px}
.home-progress .ring-name{font-size:15px}
.home-progress .ring-caption{font-size:11px}
 .calendar-tools,.mark-group{gap:4px}
.calendar-target{font-size:12px;margin-right:0}
 .calendar-tools button,.calendar-tools .btn{font-size:12px;padding:5px 7px;min-height:34px}
 .calendar-full .day-num{font-size:17px}
.calendar-full .day .hijri-day{font-size:10px}
 .calendar-full .day .dot{height:4px;width:4px}
.calendar-full .month-grid{gap:3px}
 .calendar-full .month-card{padding:8px}
.calendar-full .day:has(.hijri-day){padding-left:7%}
 .calendar-full .month-toolbar .section-title{font-size:17px}
 .conditions-title strong{font-size:16px}
.current-stats small{font-size:11px}
.current-stats strong{font-size:13px}
 .current-stats{padding:7px 0 2px}
.conditions span:not(.sky){font-size:14px}
 .location-card{padding:9px}
.detail-stats>div{padding:6px}
.detail-stats strong{font-size:14px}
 .wx-caption{margin:7px 0 3px;padding-top:7px}
.peak{font-size:11px}
 .journal{min-height:390px;gap:7px;grid-template-rows:auto minmax(165px,1.1fr) minmax(144px,1fr)}
 .journal>.card{padding:8px 10px}
.journal .checkin{padding:5px 10px}
 .journal .checkin button{font-size:14px;min-height:38px}
 .journal small,.breakdown,.journal-row b,.week-bars>div,.record-note{font-size:12px}
 .history-head .segments button{min-height:25px;font-size:12px}
 .history-cells{grid-template-rows:16px;gap:3px}
.log-day{font-size:14px}
 .week-bars{margin:6px 0}
.run-pair{padding-bottom:6px}
.month-bars{margin-top:5px}
 .run-pair strong{font-size:23px}
.split-bar{height:8px}
 .agenda-date,.agenda-name{font-size:14px}
.agenda-time{font-size:13px;flex-basis:41px}
}
@media(max-width:740px){
 .nav-rail{flex-basis:75px}
.nav-rail .tabbtn{font-size:13px}
 .mini-head h2{font-size:14px!important}
.home-mini .mini-head button{min-width:40px;height:34px}
 .calendar-full{grid-template-columns:1fr;grid-template-rows:460px minmax(280px,1fr);height:auto}
 .journal{height:auto;grid-template-columns:1fr;grid-template-rows:auto 215px 245px 200px 210px}
 .journal .checkin{flex-wrap:wrap;gap:6px}
.journal .checkin button{min-width:0;padding:8px 10px}
 .selected-date small{display:none}
.journal .checkin .mark-group{margin-left:auto}
 .home-progress .ring-unit{flex-direction:column}
.home-progress .ring-words{text-align:center}
 .home-progress .ring-graphic{flex:1;width:100%}
 .setting-menu{display:grid;grid-template-columns:repeat(3,1fr)}
 .wx-toolbar{gap:4px;flex-wrap:wrap}
.values-button{font-size:12px;padding:6px 9px}
}
@media(orientation:portrait) and (min-width:541px) and (max-width:1000px){
 .home-grid>.home-weather{display:grid;grid-template-rows:auto 1fr;grid-template-columns:1fr 1fr;padding:14px 19px}
 .conditions-title{grid-column:1/-1}
.current-stats{flex-direction:column;gap:12px;border:0;padding:0;width:100%}
 .current-stats>div{display:flex;align-items:center;justify-content:space-between;width:90%;border-bottom:1px solid var(--line);padding-bottom:9px}
 .current-stats small{margin:0;font-size:14px}
.current-stats strong{font-size:16px}
 .home-progress .ring-unit{flex-direction:column}
.home-progress .ring-words{text-align:center}
.home-progress .ring-graphic{width:100%}
 .calendar-full{height:100%;grid-template-columns:1fr;grid-template-rows:minmax(420px,1.4fr) minmax(250px,1fr)}
 .journal{height:100%;grid-template-columns:1fr 1fr;grid-template-rows:auto 1fr 1.25fr 1fr;min-height:715px}
 .journal .run-card,.journal .history{grid-column:1/-1}
 .score-ring{width:116px;height:116px}
 .location-card{grid-template-rows:40px 33px 1fr 24px;padding:10px}
 .wx-caption{border:0}
}
@media(max-width:540px){
 .nav-rail{flex-basis:66px}
.nav-rail .tabbtn{font-size:11px}
.calendar-tools{flex-wrap:wrap}
 .wx-toolbar .segments{flex:auto}
.wx-toolbar .segments button{padding:6px 2px;min-width:36px}
 .calendar-full .day .hijri-day{font-size:9px;position:static}
.calendar-full .day{align-items:center!important}
 .home-grid>.home-weather{min-height:230px}
.journal .checkin .mark-group{width:100%}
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
 .mini-day span{font-size:13px}
.current-stats{gap:2px}
 .home-grid>.home-weather{padding:7px}
 .conditions-title span{font-size:10px}
.current-stats small{font-size:10px}
 .home-progress .ring-unit{flex-direction:row}
.home-progress .ring-words{text-align:left}
 .home-progress .ring-name{font-size:14px}
.home-progress .ring-caption{font-size:10px}
 .year-labels{font-size:11px}
}
@media(max-width:740px) and (orientation:portrait){
 .week-bars{gap:2px}
.week-bars>div,.week-bars small{font-size:10px}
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
 position:static;color:var(--warn);font-size:var(--lunar-size,17px);
 line-height:1;font-weight:600;margin:0;border:none
}
.calendar-full .month-grid .day.with-hijri .month-start{color:var(--danger)}
.calendar-full .month-card .month-grid.paired .day.with-hijri{flex-direction:row;gap:5px}
.calendar-full .month-grid .day.with-hijri .dots{bottom:2px;gap:3px}
.calendar-full .month-grid .day.with-hijri .dot{width:4px;height:4px}
.calendar-full .hijri-range{font-size:14px;letter-spacing:.15px}
.todo-setup{padding:0 0 12px;border-bottom:1px solid var(--line);margin-bottom:14px}
.todo-setup h3{font-size:17px;margin-bottom:10px}
.todo-form,.todo-connected,.todo-actions,.task-heading{display:flex;align-items:center;gap:9px;justify-content:space-between}
.todo-form{align-items:flex-end;margin-bottom:8px}
.todo-form>div,.todo-form select{min-width:0;flex:1}
.todo-form select{font:inherit;background:var(--panel);border:1px solid var(--line);color:var(--text);padding:10px;border-radius:10px;min-height:44px}
.todo-connected{margin:4px 0 10px}
.todo-setup .note,.todo-dialog .note{margin:7px 0;overflow-wrap:anywhere}
.todo-setup .note:empty,.todo-dialog .note:empty{display:none}
.todo-code{letter-spacing:4px;font-size:26px;color:var(--blue);font-weight:700;margin:13px 0}
.todo-help summary{cursor:pointer;padding:8px 0;color:var(--blue);font-size:14px}
.todo-help li{margin-bottom:8px;line-height:1.45;color:var(--muted);font-size:14px}
.todo-setup .error,.todo-dialog .error{margin:8px 0;font-size:14px}
.task-plus{border:1px solid var(--outline);border-radius:10px;padding:0;width:42px;height:37px;flex:none;background:var(--blue2);color:var(--blue);font-size:25px;line-height:1}
.todo-overlay{position:fixed;inset:0;top:0;left:0;bottom:0;right:0;z-index:200;background:rgba(var(--shadeRgb),.8);overflow:auto;display:flex;padding:12px}
.todo-dialog{width:420px;max-width:100%;margin:auto;padding:20px}
.todo-dialog label{display:block;margin-top:14px}
.todo-dialog input{background:var(--bg)}
.todo-actions{justify-content:flex-end;margin-top:15px}
.todo-actions button:disabled{opacity:.65}
@media(max-width:740px){.todo-form{flex-wrap:wrap}
.todo-form>div{min-width:150px}
.calendar-full .hijri-range{font-size:12px}}
.calendar-full .month-card .month-grid .day.with-hijri{gap:3px}
.calendar-full .month-card .month-grid.paired .day.with-hijri{gap:5px}

#moon{width:44px;height:44px;min-width:44px;padding:0;color:var(--blue);display:flex;align-items:center;justify-content:center}
#bed[hidden]{display:none!important}
#bed{position:fixed;inset:0;top:0;bottom:0;left:0;right:0;z-index:9999;display:flex;align-items:center;justify-content:center;background:rgba(var(--shadeRgb),0.863);padding:16px}
#bed section{width:430px;max-width:100%;max-height:100%;overflow:auto;padding:24px;border-radius:22px;background:linear-gradient(150deg,var(--blue2),var(--panel));border:1px solid var(--line)}
#bed h2{font-size:24px;margin:0}
#bed p{color:var(--muted);font-size:16px;line-height:1.4;margin:12px 0}
#bedMessage{color:var(--danger)}
.bedActions{display:flex;gap:10px;margin-top:20px}
.bedActions button{flex:1;min-height:48px}
/* Keep the main date prominent. The first of each lunar month has a gold label. */
.calendar-full .month-card .month-grid .day.with-hijri{display:block;position:relative;padding:0;text-align:center}
.calendar-full .month-card .month-grid .day.with-hijri .day-num{position:absolute;left:44%;top:60%;transform:translate(-50%,-50%);line-height:1;font-size:var(--civil-size,25px)}
.calendar-full .month-card .month-grid .day.with-hijri .hijri-day{position:absolute;top:5%;right:5%;color:var(--warn);font-weight:500;line-height:1.1;font-size:var(--lunar-size,15px);white-space:nowrap}
.calendar-full .month-card .month-grid .day.with-hijri .month-start{background:var(--line);color:var(--warn);border-radius:5px;padding:1px 3px;top:4%;right:5%;font-size:var(--start-size,12px);font-weight:700}
.calendar-full .month-card .month-grid .day.new-lunar{border-color:var(--outline)}
.calendar-full .month-card .month-grid .day.new-lunar .day-num{top:61%;left:49%}
.calendar-full .month-card .month-grid .day.with-hijri .dots{bottom:4%}
.calendar-full .month-card .month-grid.tight .day.with-hijri .day-num{left:38%;top:60%}
.calendar-full .month-card .month-grid.tight .day.new-lunar .day-num{left:44%;top:61%;font-size:var(--start-civil)}
.calendar-full .month-card .month-grid.tight .day.with-hijri .month-start{padding:1px 3px}
.fire-settings{border-top:1px solid var(--line);margin-top:18px;padding-top:16px}
.fire-title,.fire-form,.guard-tools{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:10px}
.fire-title{justify-content:space-between}
.fire-title h3{margin:0;font-size:19px}
.fire-form select,.fire-form input{min-width:0;background:var(--panel);color:var(--text);font:inherit;border:1px solid var(--line);border-radius:10px;padding:10px;height:45px}
.fire-form select{flex:2 1 215px;max-width:100%}
.fire-form input{flex:1 1 125px}
.fire-badge{background:var(--blue2);color:var(--blue);border-radius:8px;padding:7px 10px;font-size:13px}
.fire-badge.available{color:var(--danger);background:var(--line)}
.fire-settings .note{margin:8px 0 12px}
.guard-tools .note{width:100%;margin-bottom:0}
.fire-notes summary{padding:12px 0;color:var(--blue);cursor:pointer}
.guard-tools{margin-top:14px;padding-top:5px;border-top:1px solid var(--line)}
@media(max-width:850px){.topbar .date{font-size:12px}
.topbar .clock{font-size:29px}}
@media(max-width:745px){.topbar .date{display:none}}
@media(max-width:520px){#refreshLabel,.topbar .battery{display:none!important}
.topbar .clock{font-size:21px}
.refresh-icon{margin:0}}
body.pin-active .topbar,body.pin-active .nav-rail{display:none}
body.pin-active .content{padding:0}
.pin-screen{background:radial-gradient(ellipse at 24% 42%,var(--blue2) 0%,var(--panel) 38%,var(--bg) 76%);height:100%;min-height:350px;display:flex;flex-direction:column;color:var(--text);padding:0 5vw 4vh}
.pin-top{display:flex;align-items:center;justify-content:space-between;min-height:64px;height:12vh}
.pin-top button,.pin-pad button{font-family:inherit;cursor:pointer;display:flex;align-items:center;justify-content:center;touch-action:manipulation;transition:background .1s}
.pin-top .pin-back{padding:0 16px 0 10px;height:44px;border-radius:14px;gap:5px;color:var(--muted);font-size:16px;border:1px solid var(--line);background:var(--tile)}
.pin-clock{font-size:19px;font-weight:600;font-variant-numeric:tabular-nums;color:var(--muted)}
.pin-grid{display:grid;grid-template-columns:1fr 1fr;flex:1;align-items:center;width:100%;max-width:1160px;margin:auto;min-height:0;padding-bottom:3vh}
.pin-info{display:flex;flex-direction:column;align-items:center;text-align:center;padding:0 3vw 0 0}
.pin-icon{display:grid;place-items:center;width:12vh;height:12vh;min-height:56px;min-width:56px;max-height:90px;max-width:90px;border:1px solid var(--outline);background:linear-gradient(145deg,var(--blue2),var(--blue2));color:var(--blue);border-radius:29%;margin-bottom:4vh}
.pin-icon svg{width:50%;height:50%}
.pin-label{text-transform:uppercase;color:var(--blue);letter-spacing:2.3px;font-weight:700;font-size:13px}
.pin-info h1{font-size:clamp(32px,4.6vw,54px);letter-spacing:-1.5px;margin:1.5vh 0 4vh;line-height:1.15}
.pin-dots{display:flex;gap:clamp(7px,1.45vw,18px)}
.pin-dots i{width:clamp(13px,1.65vw,22px);height:clamp(13px,1.65vw,22px);border:2px solid var(--outline);border-radius:50%}
.pin-dots i.filled{background:var(--blue);border-color:var(--outline)}
.pin-note{margin:4vh 0 0;color:var(--muted);font-size:clamp(15px,1.7vw,20px);line-height:1.5;min-height:3em;max-width:340px}
.pin-error{color:var(--danger)}
.pin-pad{display:grid;width:96%;max-width:460px;margin:auto;grid-template-columns:repeat(3,1fr);grid-template-rows:repeat(4,minmax(0,1fr)) minmax(0,.86fr);height:100%;max-height:550px;gap:clamp(8px,1.9vh,16px)}
.pin-key,.pin-submit{border-radius:clamp(14px,2.8vh,22px);border:1px solid var(--line);background:linear-gradient(145deg,var(--panel2),var(--tile));color:var(--text);font-size:clamp(26px,5.1vh,41px);font-weight:500;padding:0}
.pin-pad .pin-fn{font-size:17px;font-weight:600;color:var(--muted);background:var(--panel)}
.pin-submit{grid-column:1/-1;gap:14px;font-size:clamp(17px,3vh,23px);font-weight:600;background:var(--blue2);border-color:var(--outline)}
.pin-arr{font-size:1.4em;font-weight:400}
.pin-submit:disabled{color:var(--blue);background:var(--blue2);border-color:var(--line);cursor:default}
.pin-screen button:active:not(:disabled){background:var(--blue2)}
.pin-screen button:focus-visible{outline:3px solid var(--outline);outline-offset:2px}
@media(orientation:portrait),(max-width:555px){
 .pin-screen{padding:0 6vw 4vh;min-height:580px}
 .pin-top{height:9vh;min-height:54px}
 .pin-grid{grid-template-columns:1fr;grid-template-rows:auto 1fr;gap:2vh;padding:0}
 .pin-info{padding:0}
.pin-icon{width:7vh;height:7vh;min-width:40px;min-height:40px;margin-bottom:2vh}
 .pin-info h1{font-size:clamp(26px,4.3vh,46px);margin:1vh 0 2.5vh}
 .pin-note{margin:2vh 0 0;min-height:2em}
 .pin-pad{gap:1.2vh;max-height:600px}
}
.control-room .option{flex-wrap:wrap;gap:9px;padding:13px 0}
.option .segments{max-width:100%;flex-wrap:wrap}
.control-room .segments button{font-size:14px;min-height:39px;padding:8px 12px}
.setting-menu{position:sticky;top:0;align-self:start;max-height:calc(100vh - 90px);overflow:auto;background:var(--panel);z-index:2;padding:6px;border:1px solid var(--line);border-radius:16px}
.control-room .option strong{font-weight:600}
.control-room .subpane h2{font-size:23px}
.subpane .subhead{font-size:13px;color:var(--blue);text-transform:uppercase;letter-spacing:1.5px;margin:18px 0 8px}
.control-room .option .segments .chosen{background:var(--blue2);border-color:var(--outline);color:var(--text)}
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
.gh-fields>div{min-width:0}
.github input{width:100%}
.github .gh-status{line-height:1.5;font-size:15px;color:var(--muted);margin:12px 0;overflow-wrap:anywhere}
.github label.trust{display:flex;align-items:center;gap:12px;font-size:14px;line-height:1.5;margin:10px 0 16px}
.github label.trust input{min-height:22px;width:22px;height:22px;flex-shrink:0}
@media(max-width:760px){.setting-menu{position:static}
.control-room .segments button{padding:7px 9px}
.pin-dots{gap:8px}}
.update-tabs{margin:6px 0 15px}
.update-tabs .segments button{flex:1;min-height:43px}
.update-tabs .segments{border-radius:14px}
.github,.fire-settings{margin:0;border:0;padding:0}
.repo-line,.gh-end{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
.repo-line b{font-size:17px;overflow-wrap:anywhere}
.repo-line small{display:block;margin-top:6px;color:var(--muted);font-size:13px}
.repo-line button,.gh-end button{font-weight:600;min-height:45px;font-size:15px;padding:10px 15px}
.github .gh-status{font-size:14px;background:var(--panel);color:var(--blue);border-radius:11px;padding:10px 12px;margin:12px 0 8px}
.gh-options .option{padding:8px 0}
.gh-options .option:first-child{border:0}
.gh-options .option button{padding:8px 10px;font-size:14px}
.gh-options .segments[aria-label="Check every"]{display:grid;grid-template-columns:repeat(6,1fr);max-width:100%}
.gh-access{margin:12px 0 16px;border-top:1px solid var(--line);border-bottom:1px solid var(--line)}
.gh-access summary{font-size:15px;font-weight:600;cursor:pointer;padding:15px 0;color:var(--blue)}
.github .gh-fields>div:last-child{grid-column:1/-1}
.gh-end .note{margin:0;flex:1}
.gh-end button:disabled{opacity:.55}
.ota-states{display:grid;gap:7px;margin:8px 0 14px;width:100%}
.ota-row{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;padding:10px 14px;background:var(--panel);border-radius:10px;font-size:15px}
.ota-row span{color:var(--danger);font-size:14px}
.ota-row span.filtered{color:var(--good)}
.guard-tools{border:0;padding:0;margin:0 0 18px}
#updateResult:empty{display:none}
@media(max-width:980px){.gh-options .segments[aria-label="Check every"]{grid-template-columns:repeat(3,1fr)}
.gh-options .segments button{min-width:60px}}
@media(max-width:620px){.update-tabs .segments button{padding:6px 4px}
.gh-options .option button{font-size:13px;padding:7px 6px}
.repo-line button{width:100%}}
.github .release-pair{margin:16px 0 8px;background:var(--panel);border:1px solid var(--line);border-radius:16px;overflow:hidden}
.github .release-line{padding:13px 15px;display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
.github .release-line+.release-line{border-top:1px solid var(--line)}
.github .release-line>div:first-child{flex:1;min-width:min(175px,100%)}
.github .release-line strong{font-weight:600;font-size:16px;letter-spacing:.1px;color:var(--text)}
.github .release-line .gh-status,.github .panel-status{font-size:14px;color:var(--muted);line-height:1.4;overflow-wrap:anywhere;padding:0;margin:4px 0 0}
.github .release-line button{font-size:14px;font-weight:600;min-height:43px;white-space:normal}
.panel-buttons{display:flex;gap:6px;flex-wrap:wrap}
.release-line button[hidden]{display:none!important}
/* Tap targets and grouped header controls */
.top-actions{flex-shrink:0}
.bar-pair{display:flex;align-items:center;gap:7px}
.topbar #moon,.topbar #refreshBtn{display:flex;align-items:center;justify-content:center;gap:7px;min-width:45px;width:auto;height:45px;padding:0 13px;font-size:15px;font-weight:600;border-radius:12px;line-height:1}
.bar-pair svg{width:22px;height:22px;flex:none}
.bar-pair .refresh-icon{display:flex;margin:0}
body.bar-icons #moon,body.bar-icons #refreshBtn{padding:0;width:45px}
.bar-icons .bar-pair .bar-word{position:absolute;overflow:hidden;clip:rect(0,0,0,0);height:1px;width:1px}
.header-left{min-width:0}
.topbar .date{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
@media(max-width:920px){.topbar .date{display:none}
.bar-pair{gap:5px}
.topbar #moon,.topbar #refreshBtn{padding:0 8px;font-size:14px}}
@media(max-width:700px){.topbar .clock{font-size:24px}
.bar-pair svg{width:19px;height:19px}
.topbar .update-badge{font-size:12px;padding:6px}
.topbar .header-left{gap:6px}}
@media(max-width:600px){.topbar .battery{display:none!important}
.topbar #moon,.topbar #refreshBtn{font-size:13px;gap:4px;padding:0 6px}
.topbar{padding:6px;flex-wrap:wrap}
.topbar .bar-pair #refreshLabel{display:inline!important}}
@media(max-width:430px){.topbar .clock{font-size:20px}
.topbar .bar-pair{gap:4px}
.top-actions{margin-left:auto}}
button.tap-row{display:block;text-align:left;cursor:pointer;color:inherit;background:none;border:0;width:100%;font:inherit;line-height:1.22;border-bottom:1px solid var(--line);min-height:45px;touch-action:manipulation}
.home-schedule button.tap-row{display:flex;min-height:45px}
.home-tasks button.tap-row{padding:7px 0}
.tap-row:active{background-color:var(--blue2)}
.tap-row[aria-pressed=true],.tap-row[aria-pressed=true] *,.is-finished,.is-finished *{color:var(--muted)!important;text-decoration:line-through;text-decoration-thickness:1px}
.tap-row[aria-pressed=true] .schedule-name{border-color:var(--outline)!important}
.is-finished .timed-block{background:var(--panel2)!important;border-color:var(--outline)!important}
.task-row:before,.home-tasks .task-title:before{display:none!important}
.tap-row:focus-visible,.prayer-row:focus-visible,.faith-week button:focus-visible{outline:2px solid var(--outline);outline-offset:-2px}
.tap-row.saving{opacity:.7}
.faith-options .segments,.faith-choice .segments{flex-wrap:wrap}
.faith-inputs{display:flex;flex-wrap:wrap;gap:12px;margin:16px 0}
.faith-inputs label{color:var(--muted);flex:1;min-width:105px}
.faith-inputs input{width:100%;color-scheme:dark;padding:8px;margin-top:7px;background:var(--panel);color:var(--text);border-radius:10px;font:inherit;border:1px solid var(--line);min-height:44px}
.faith-view{height:100%;display:grid;grid-template-rows:auto minmax(303px,1fr) auto auto;gap:clamp(8px,1.7vh,18px);font-variant-numeric:tabular-nums}
.faith-heading,.faith-now,.faith-list-head,.faith-foot{display:flex;justify-content:space-between;align-items:center;gap:8px}
.faith-heading{padding:1px 4px}
.faith-heading h2{font-size:clamp(21px,3.9vh,32px);margin:0 0 3px;letter-spacing:-.3px}
.faith-muted,.faith-foot,.faith-event{color:var(--muted);font-size:14px}
.faith-right{text-align:right}
.faith-right b{display:block;font-size:17px;margin-bottom:3px;color:var(--text)}
.faith-board{display:grid;grid-template-columns:minmax(0,1.46fr) minmax(280px,1fr);gap:13px;min-height:0}
.faith-hero,.faith-list,.faith-week{border:1px solid var(--line);border-radius:20px;overflow:hidden;min-width:0}
.faith-hero{background:var(--blue2);display:flex;flex-direction:column}
.faith-now{padding:clamp(13px,2.6vh,30px) 21px 0}
.faith-now small{font-size:12px;letter-spacing:1.7px;font-weight:700;color:var(--blue)}
.faith-now strong{display:block;font-size:clamp(25px,3.35vw,46px);line-height:1.14;letter-spacing:-.7px;margin-top:4px}
.faith-now .faith-right strong{color:var(--warn)}
.faith-sky,.faith-empty{min-height:95px;flex:1;position:relative}
.faith-empty{display:flex;align-items:center;justify-content:center;text-align:center;padding:14px;color:var(--muted)}
.horizon{position:absolute;inset:0;width:100%;height:100%}
.faith-desc{background:var(--panel);padding:13px 20px 17px;color:var(--muted);line-height:1.45;overflow:auto;max-height:39%;font-size:16px}
.faith-desc>b{display:block;font-size:14px;color:var(--danger);margin-bottom:4px}
.faith-extra{display:grid;grid-template-columns:auto 1fr auto auto;align-items:center;gap:10px}
.faith-extra span{color:var(--muted);font-size:14px}
.faith-extra b{font-size:18px;color:var(--text)}
.faith-event{margin-top:6px}
.faith-list{display:flex;flex-direction:column;padding:clamp(13px,2.8vh,24px);gap:4px;background:var(--panel)}
.faith-list-head strong{font-size:clamp(17px,2vw,22px)}
.faith-list-head b{color:var(--good);font-size:17px}
.faith-bar{background:var(--line);height:4px;border-radius:3px;margin:8px 0 6px;flex:none}
.faith-bar>div{height:100%;background:var(--blue);border-radius:3px}
.prayer-row{min-height:40px;cursor:pointer;display:flex;flex:1;min-width:0;align-items:center;gap:10px;padding:3px 11px;text-align:left;font:inherit;font-weight:600;font-size:clamp(16px,1.85vw,22px);background:transparent;color:var(--text);border-radius:12px;border:1px solid transparent}
.prayer-row b{margin-left:auto;font-weight:600;white-space:nowrap}
.prayer-row .prayer-icon{display:flex;color:var(--blue)}
.prayer-row.next{background:var(--blue2);border-color:var(--outline)}
.prayer-row.next b{color:var(--danger)}
.prayer-row.recorded{color:var(--muted);background:var(--tile);border-color:var(--line)}
.prayer-row.recorded .prayer-icon{color:var(--blue)}
.prayer-row small{color:var(--muted);font-size:12px;display:block;margin-top:3px;font-weight:400}
.faith-week{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));background:var(--panel);padding:6px;gap:4px;border-radius:16px}
.faith-week button{background:transparent;color:var(--muted);border:1px solid transparent;font:inherit;font-weight:600;font-size:15px;min-width:0;padding:10px 0;cursor:pointer;border-radius:11px}
.faith-week button.selected{background:var(--blue2);color:var(--text);border-color:var(--outline)}
.faith-dots{display:flex;justify-content:center;gap:4px;margin-top:9px}
.faith-dots i{width:9px;height:5px;background:var(--blue2);border-radius:3px}
.faith-dots i.marked{background:var(--blue)}
.faith-foot{padding:0 5px;font-size:13px}
@media(max-height:560px),(max-width:850px){
.faith-view{grid-template-rows:auto minmax(258px,1fr) auto auto;gap:7px}
.faith-heading h2{font-size:20px}
.faith-muted,.faith-foot{font-size:12px}
.faith-list{gap:1px;padding:10px}
.faith-board{gap:8px;grid-template-columns:minmax(0,1.4fr) minmax(235px,1fr)}
.faith-now{padding:10px 13px 0}
.faith-now small{font-size:10px}
.faith-now strong{font-size:23px}
.faith-desc{font-size:14px;padding:7px 12px 10px}
.faith-extra{gap:6px}
.faith-extra span{font-size:12px}
.faith-extra b{font-size:15px}
.faith-week{padding:4px}
.faith-week button{padding:6px 0;font-size:13px}
.faith-dots{margin-top:5px;gap:3px}
.faith-dots i{height:4px;width:7px}
.prayer-row{padding:3px 6px;gap:6px;font-size:16px}
.faith-bar{margin:5px 0}
.faith-right b{font-size:15px}
}
@media(max-width:680px),(orientation:portrait){
.faith-view{height:auto;min-height:100%;grid-template-rows:auto auto auto auto}
.faith-board{display:flex;flex-direction:column}
.faith-hero{min-height:273px}
.faith-sky{min-height:140px}
.faith-list{min-height:302px}
.faith-foot{flex-wrap:wrap}
.faith-week button{font-size:12px}
.faith-dots i{width:5px}
.faith-dots{gap:2px}
.faith-now strong{font-size:23px}
.faith-week{gap:1px}
.faith-desc{max-height:170px}
.faith-heading h2{font-size:18px}
}
.faith-view{grid-template-rows:auto minmax(274px,1fr) auto auto auto;gap:clamp(6px,1.35vh,14px)}
.faith-board{min-height:0}
.faith-heading .faith-right{max-width:48%;overflow:hidden}
.faith-heading .faith-right b,.faith-heading .faith-right div{white-space:nowrap;text-overflow:ellipsis;overflow:hidden}
.faith-list{padding:clamp(9px,2vh,20px);gap:3px}
.faith-week{grid-template-columns:repeat(14,minmax(46px,1fr));overflow-x:auto;gap:3px;position:relative;padding:4px;scrollbar-width:none}
.faith-week::-webkit-scrollbar,.holy-bar::-webkit-scrollbar{display:none}
.faith-week button{position:relative;padding:5px 0;min-height:52px;font-size:12px}
.faith-week button b{display:block;font-size:17px;margin-top:2px}
.faith-week button.future:not(.selected){color:var(--blue)}
.faith-week button.future .faith-dots{visibility:hidden}
.faith-dots{gap:3px;margin-top:4px}
.faith-dots i{width:6px;height:4px}
.faith-week .feast:after,.faith-week .minor-feast:after,.calendar-full .day.feast:after,.calendar-full .day.minor-feast:after{position:absolute;top:6px;left:4px;width:5px;height:5px;border-radius:50%;background:var(--danger);content:""}
.faith-week .minor-feast:after,.calendar-full .day.minor-feast:after{background:var(--blue)}
.holy-bar{display:flex;align-items:center;gap:10px;white-space:nowrap;overflow-x:auto;min-width:0;padding:0 4px;min-height:35px;font-size:14px;scrollbar-width:none}
.holy-bar strong{color:var(--muted);font-size:13px}
.holy-tag{font:inherit;display:block;padding:7px 12px;border:1px solid var(--line);border-radius:11px;background:var(--tile);color:var(--danger);font-weight:600}
button.holy-tag{cursor:pointer}
.holy-tag.secondary{background:var(--panel);border-color:var(--line);color:var(--muted)}
.agenda-event.other-rite *{color:var(--muted)!important}
.agenda-event.main-rite *{color:var(--danger)!important}
.agenda-event.main-rite .agenda-time,.agenda-event.other-rite .agenda-time{font-size:12px;min-width:73px}
.prayer-row:disabled{opacity:1;cursor:default}
.faith-place{margin:8px 0 16px}
.feed-inputs{display:grid;gap:8px;align-items:center;grid-template-columns:minmax(80px,1fr) auto auto}
.feed-inputs{grid-template-columns:1fr 1.65fr}
.feed-inputs>div{min-width:0}
.feed-inputs input,.task-connect input{background:var(--panel);color:var(--text);border:1px solid var(--line);border-radius:10px;padding:10px 12px;font:inherit;min-width:0;width:100%;height:44px}
.place-matches{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:6px}
.place-matches button{margin-top:5px;white-space:normal;text-align:left}
.place-matches small{display:block;color:var(--muted);font-weight:400}
.task-connect{margin:14px 0;padding:13px;border-radius:13px;background:var(--panel);border:1px solid var(--line)}
.task-connect summary{cursor:pointer;font-weight:600;padding:5px}
.task-connect code{display:block;padding:8px 0;overflow-wrap:anywhere;user-select:text;-webkit-user-select:text}
.task-connect .btn{margin:8px 6px 0 0}
.setting-pane .segments{flex-wrap:wrap}
@media(max-height:560px),(max-width:850px){
.faith-view{grid-template-rows:auto minmax(244px,1fr) auto auto auto;gap:5px}
.faith-heading h2{font-size:18px}
.faith-heading .faith-right div{font-size:11px}
.faith-week{grid-template-columns:repeat(14,minmax(42px,1fr));gap:1px;padding:3px}
.faith-week button{min-height:44px;font-size:11px;padding:2px 0}
.faith-week button b{font-size:15px}
.faith-list{padding:6px 9px;gap:1px}
.prayer-row{min-height:39px}
.faith-desc{padding:6px 10px}
.holy-bar{min-height:31px}
.holy-tag{font-size:13px;padding:5px 9px}
.faith-week .feast:after,.faith-week .minor-feast:after{top:3px;left:2px;width:4px;height:4px}
.faith-now strong{font-size:21px}
.faith-foot{font-size:11px}
.faith-foot button{min-height:30px;padding:4px 9px}
}
@media(max-width:680px),(orientation:portrait){
.faith-view{grid-template-rows:auto auto auto auto auto;grid-template-columns:minmax(0,1fr)}
.feed-inputs{grid-template-columns:1fr}
}
.faith-view{grid-template-columns:minmax(0,1fr)}
.faith-now strong{overflow-wrap:normal}

.faith-week{grid-template-columns:repeat(7,minmax(0,1fr));gap:5px}
.faith-week button{display:flex;flex-direction:column;align-items:center;justify-content:center;min-width:0}
.faith-week button span:first-child{font-size:14px}
.faith-week .faith-dots{gap:4px}
.faith-week .faith-dots i{width:9px}
.faith-week button[data-offset="0"]:not(.selected){border-color:var(--outline)}
.faith-week .feast:after,.faith-week .minor-feast:after{top:8px;left:9px}
.setting-menu .locked-pane i{margin-left:auto;display:flex;color:var(--blue)}
.place-head,.notice-help{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
.quick-place{margin:14px 0 8px}
.place-head{font-size:15px;margin:0 0 10px}
.place-head span{color:var(--blue);font-size:14px}
.city-picker{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:9px}
.city-picker select,.city-picker input{color-scheme:dark;background:var(--panel);color:var(--text);min-width:0;border:1px solid var(--outline);border-radius:11px;font:inherit;font-weight:600;font-size:17px;width:100%;padding:10px 12px;min-height:48px}
.city-picker button{min-height:48px}
.city-picker select option{background:var(--panel);color:var(--text)}
.world-search summary{font-size:14px;color:var(--blue);padding:13px 0;cursor:pointer;font-weight:600}
.city-hint{color:var(--good);font-size:13px;overflow-wrap:anywhere}
.notice-help{margin:7px 0}
.notice-help .note{flex:1;min-width:135px}
.prayer-notice{position:fixed;z-index:5000;display:flex;align-items:center;justify-content:center;color:var(--text);background:var(--blue2);isolation:isolate;overflow:auto;font-variant-numeric:tabular-nums}
.notice-full{inset:0;top:0;left:0;right:0;bottom:0;background:radial-gradient(ellipse at 50% 102%,var(--blue) 0%,var(--blue2) 39%,var(--blue2) 73%,var(--blue2) 100%);text-align:center}
.notice-full:before,.notice-full:after{content:'';position:absolute;z-index:-1;left:50%;transform:translateX(-50%);width:141vw;height:73vh;top:78%;border:1px solid rgba(var(--glowRgb),0.259);border-radius:50%;pointer-events:none;background:rgba(var(--glowRgb),0.047)}
.notice-full:after{width:132vw;top:83%;background:rgba(var(--glowRgb),0.063)}
.notice-inner{padding:26px 20px;display:flex;flex-direction:column;align-items:center;max-width:100%;max-height:100%;justify-content:center}
.notice-intro,.notice-times,.notice-actions{display:flex;align-items:center;justify-content:center;gap:12px}
.notice-intro{font-size:clamp(16px,2.2vw,26px);font-weight:600;color:var(--text);letter-spacing:.25px}
.notice-intro svg{width:1.5em;height:1.5em;display:block}
.notice-inner h2{font-size:clamp(44px,8.7vw,116px);line-height:1.05;letter-spacing:-.045em;margin:3vh 0 6vh;color:var(--text);font-weight:700}
.notice-times{gap:clamp(16px,4vw,68px)}
.notice-times small,.notice-times b{display:block}
.notice-times small{color:var(--muted);font-weight:500;font-size:clamp(15px,1.85vw,24px);margin-bottom:6px}
.notice-times b{font-size:clamp(24px,4.2vw,61px);letter-spacing:-.035em;white-space:nowrap}
.notice-times>span{color:var(--blue);font-size:clamp(24px,4vw,54px)}
.notice-actions{margin-top:8vh;gap:14px}
.notice-actions button{font:inherit;cursor:pointer;padding:13px 27px;font-size:clamp(16px,1.9vw,24px);font-weight:600;min-height:50px;border-radius:15px}
.notice-close{background:rgba(var(--accentRgb),0.459);border:1px solid rgba(var(--textRgb),0.451);color:var(--text)}
.notice-done{background:var(--muted);color:var(--blue);border:1px solid var(--outline)}
.notice-actions button:focus-visible{outline-offset:4px;outline:2px solid var(--outline)}
.notice-popup{right:14px;top:72px;width:min(354px,calc(100vw - 28px));background:linear-gradient(140deg,var(--blue2),var(--blue2) 80%);border:1px solid var(--outline);border-radius:20px;box-shadow:0 15px 40px rgba(var(--shadowRgb),0.467)}
.notice-popup .notice-inner{width:100%;padding:17px 19px;text-align:left;align-items:stretch}
.notice-popup .notice-intro{justify-content:flex-start;font-size:14px;gap:8px;color:var(--blue)}
.notice-popup h2{font-size:28px;margin:10px 0 15px;letter-spacing:-.03em}
.notice-popup .notice-times{gap:9px;justify-content:space-between}
.notice-popup .notice-times div:last-child{text-align:right}
.notice-popup .notice-times small{font-size:13px;margin-bottom:4px}
.notice-popup .notice-times b{font-size:20px}
.notice-popup .notice-times span{font-size:21px}
.notice-popup .notice-actions{gap:9px;margin-top:18px}
.notice-popup button{font-size:15px;padding:8px;flex:1;min-height:44px;border-radius:11px}
@media(max-width:850px){
 .faith-week button span:first-child{font-size:12px}
.faith-week .faith-dots i{width:6px}
.setting-menu .locked-pane i{margin-left:1px}
 .city-picker select,.city-picker input{font-size:16px}
.city-picker button{font-size:14px;padding:6px 10px}
 .faith-week .feast:after,.faith-week .minor-feast:after{top:5px;left:5px}
}
@media(max-width:540px){
 .faith-week{gap:2px}
.faith-week button span:first-child{font-size:11px}
.faith-week .faith-dots{gap:2px}
.faith-week .faith-dots i{width:4px}
 .notice-actions button{padding:10px 15px}
.notice-full .notice-times{gap:10px}
.notice-full .notice-times b{font-size:21px}
 .setting-menu .locked-pane i{display:none}
}
.setting-menu .locked-pane{gap:7px;padding-left:8px;padding-right:8px}
.setting-menu .locked-pane i{flex:none}
@media(max-width:1024px){.setting-menu .locked-pane{font-size:14px;gap:6px;padding-left:6px;padding-right:5px}}
@media(max-width:760px){.setting-menu .locked-pane{font-size:13px;gap:3px;padding:8px 3px}
.setting-menu .locked-pane i{margin:0}}
@media(max-width:580px){.setting-menu .locked-pane i{display:none}}
.panel-controls{display:flex;flex-direction:column;gap:12px}
.panel-header,.panel-guide{display:flex;align-items:center;flex-wrap:wrap;gap:13px;padding:16px;background:var(--blue2);border:1px solid var(--line);border-radius:16px}
.panel-header>div:nth-child(2),.panel-guide>div{flex:1;min-width:160px}
.panel-header strong,.panel-header span{display:block}
.panel-header strong{font-size:21px;letter-spacing:-.5px}
.panel-header span{color:var(--blue);font-size:14px;margin-top:5px}
.panel-mark{width:46px;height:46px;display:grid;place-items:center;border-radius:13px;background:var(--blue2);color:var(--text)}
.panel-mark svg{width:29px;height:29px}
.panel-controls .btn{min-height:45px;font-size:15px;font-weight:600}
.panel-rows .option{border:0;border-top:1px solid var(--line)}
.panel-flag{color:var(--blue);font-size:15px}
.panel-controls .note,.panel-controls .panel-hint{margin:0;font-size:14px;line-height:1.42}
.panel-guide{background:var(--panel);border-color:var(--line)}
.panel-guide strong{font-size:17px}
.panel-guide .note{margin-top:3px}
.panel-hint{color:var(--muted)}
.panel-inline summary{cursor:pointer;padding:10px 0;color:var(--blue)}
.panel-inline pre{white-space:pre-wrap;overflow-wrap:anywhere;user-select:text;-webkit-user-select:text;padding:10px;border-radius:10px;background:var(--panel)}
@media(min-width:761px) and (max-height:640px){
 .setting-menu{gap:3px}
.setting-menu button{min-height:44px;padding-top:9px;padding-bottom:9px}
 .panel-controls{gap:9px}
.panel-header,.panel-guide{padding:13px}
.panel-rows .option{padding:8px 0}
}
@media(max-width:760px),(max-height:500px){
 .panel-controls{gap:8px}
.panel-controls .note,.panel-controls .panel-hint{font-size:13px}
 .panel-header,.panel-guide{padding:11px;gap:9px}
.panel-header strong{font-size:18px}
 .panel-mark{width:38px;height:38px}
.panel-controls .btn{font-size:14px;padding:8px 10px}
 .panel-rows .option{padding:7px 0}
}
@media(max-width:760px){.setting-menu{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:3px}
.setting-menu button{font-size:13px;padding:9px 2px;min-height:42px}
.setting-menu .locked-pane i{display:none}}
@media(max-width:510px){.setting-menu{grid-template-columns:repeat(2,minmax(0,1fr))}
.panel-header .btn,.panel-guide .btn{width:100%}}
body.panel-integrated .nav-rail{padding-bottom:0}
body.panel-integrated .nav-rail:after{bottom:0;height:15px}
.panel-rows .option>div{flex:1;min-width:180px}
.panel-rows .option .note{margin:4px 0 0;color:var(--muted)}
.panel-controls .panel-rows .option{padding:13px 0}
@media(max-height:500px){
 .panel-controls .panel-rows .option{padding:7px 0}
 .panel-controls .panel-header,.panel-controls .panel-guide{padding:8px 10px}
 .panel-controls .panel-rows .option .note{margin-top:2px}
 .panel-controls .panel-hint{font-size:12px}
}
.power-links{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
.power-link.btn{display:flex;align-items:center;text-align:left;gap:10px;padding:12px;background:var(--blue2);border:1px solid var(--line);color:var(--text)}
.power-link.btn:active{background:var(--blue2)}
.power-link b,.power-link small{display:block}
.power-link small{font-weight:400;color:var(--muted);font-size:13px;margin-top:4px}
.power-icon{color:var(--blue);display:flex}
.power-link:last-child .power-icon{color:var(--blue)}
.power-next{color:var(--muted);margin-left:auto;font-size:22px}
.power-cover{position:fixed;inset:0;z-index:9100;background:rgba(var(--shadeRgb),.55);display:flex;align-items:flex-start;justify-content:flex-end;padding:14px}
.power-sheet{padding:21px;background:var(--panel);border:1px solid var(--line);border-radius:20px;width:430px;max-width:100%;box-shadow:0 16px 45px rgba(var(--shadowRgb),0.4)}
.power-top,.power-readout{display:flex;align-items:center;gap:19px;font-size:19px}
.power-top{justify-content:space-between}
.power-readout{margin:18px 0}
.power-sheet .note{font-size:14px;line-height:1.5;margin:5px 0 0;color:var(--muted)}
.power-circle,.power-circle strong{width:94px;height:94px;border-radius:50%;display:grid;place-items:center;flex-shrink:0}
.power-circle strong{width:80px;height:80px;background:var(--panel);font-size:24px}
@media(max-height:520px){.power-link.btn{padding:9px}
.power-link small{font-size:12px}}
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
.theme-preview{display:flex;gap:4px}
.theme-preview i{width:16px;height:16px;border-radius:50%;border:1px solid var(--line)}
.panel-local{display:flex;gap:8px;flex-wrap:wrap}
.panel-local button{flex:1}
@media(max-width:555px){.notice-full .notice-inner{width:94vw}
.notice-full .notice-actions button{padding:10px;flex:1}
.notice-full .notice-times b{font-size:clamp(18px,5vw,25px)}
.pin-pad{max-height:475px}}
@media(max-height:440px){.pin-top{min-height:46px;margin-bottom:1.5vh}
.pin-grid{padding-bottom:0}
.pin-pad{padding:8px}
.pin-key{font-size:24px}
.pin-note{margin-top:2vh}
.notice-full .notice-inner{padding:13px 3vw}}

''' + DEVICE_CSS + r'''

.fp-library{background:var(--panel);padding:0 0 12px;margin:8px 0 18px}
.fp-methods{display:grid;grid-template-columns:repeat(auto-fit,minmax(128px,1fr));gap:7px;margin:10px 0 14px}
.fp-methods .btn{font-size:15px;min-height:46px;white-space:normal;padding:8px}
.fp-desk{padding:18px;border-radius:18px;border:1px solid var(--line);background:var(--tile);margin-top:13px}
.fp-desk h3{font-size:21px;margin:0 0 10px}
.fp-desk .pair-url{font-weight:650;font-size:clamp(18px,2.6vw,29px);color:var(--blue);overflow-wrap:anywhere;user-select:text}
.fp-desk .pair-code{font-size:31px;letter-spacing:4px;font-variant-numeric:tabular-nums;font-weight:bold;margin-bottom:14px}
.fp-desk details{font-size:15px;color:var(--muted);margin:14px 0;line-height:1.55;overflow-wrap:anywhere}
.fp-desk summary{cursor:pointer;color:var(--blue);padding:7px 0}
.fp-desk button{min-height:46px}
.fp-desk .desk-stop{float:right;min-height:38px;color:var(--danger);margin:-4px 0 0 12px}
.fp-desk .fp-count{padding-top:5px}
.fp-desk h3+p{clear:both}
.fp-desk .pair-code{margin-bottom:0}
.fp-desk .fp-count{float:right;color:var(--good);font-variant-numeric:tabular-nums}
.fp-live{color:var(--muted);font-size:15px;line-height:1.5;min-height:22px}
.fp-live.fail{color:var(--danger)}
.panel-controls .fp-library .note{line-height:1.5;margin:10px 0}
#folderButton{margin:6px}
@media(max-width:760px){.setting-menu{grid-template-columns:repeat(3,minmax(0,1fr))}
.fp-desk{padding:12px}}

h3.subhead.fp-heading{display:flex;align-items:center;gap:10px;margin:20px 0 5px;color:var(--text);font-size:17px;letter-spacing:0;text-transform:none}
.fp-heading i{display:grid;place-items:center;flex:none;background:var(--blue2);border-radius:11px;width:34px;height:34px;color:var(--blue)}
.fp-heading svg{width:20px;height:20px}
[data-theme="Pure Black"] .home-grid>.card,[data-theme="Pure Black"] .setting-pane,[data-theme="Pure Black"] .notice-full .notice-inner{background:var(--bg);box-shadow:none}
[data-tone] input,[data-tone] select{color-scheme:inherit}
[data-tone] .progress-svg circle:first-child{stroke:var(--ringTrack)}
[data-tone] #dayArc{stroke:var(--dayRing)}
[data-tone] #monthArc{stroke:var(--monthRing)}
[data-tone] .progress-svg text{fill:var(--muted)}
[data-tone] .progress-svg text[id]{fill:var(--text)}
[data-tone] .year-track{background:var(--line)}
[data-tone] .year-fill,[data-tone] .year-check{background:var(--yearBar)}
[data-tone] .mini-day.current span,[data-tone] .faith-week button.selected{background:var(--blue2);color:var(--text);outline-color:var(--outline)}
[data-tone] .mini-day.elapsed:not(.current){color:var(--muted);opacity:.83}
[data-tone] .calendar-full .day.habit-blue,[data-tone] .journal .log-day.blue{background:var(--avoidCell);color:var(--avoidText);border-color:var(--avoidText)}
[data-tone] .calendar-full .day.habit-red,[data-tone] .journal .log-day.red{background:var(--slipCell);color:var(--slipText);border-color:var(--slipText)}
[data-tone] .day-dash.blue,[data-tone] .journal .blue:not(.log-day){background:var(--trackBlue)}
[data-tone] .day-dash.red,[data-tone] .journal .red:not(.log-day){background:var(--trackRed)}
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
@media(max-height:480px){.notice-full .notice-inner h2{margin:2vh 0 3vh}
.notice-full .notice-actions{margin-top:2.5vh}
.notice-full .notice-times{padding:2vh 0}}
@media(max-width:620px){.theme-preview{display:none}
.theme-select{min-width:0;max-width:100%}
.theme-picker{min-width:0}}
/* The map keeps the dark base underneath its colored meteorological layers. */
[data-tone] .atlas{background:radial-gradient(ellipse at 48% 50%,var(--mapCenter),var(--mapEdge) 74%)}
[data-tone] .atlas .map-label{background:var(--mapLabel);color:var(--onMap);border-color:var(--mapOutline)}
[data-tone] .atlas .picked .map-label{background:var(--mapFocus);border-color:var(--mapFocusLine)}
[data-tone] .atlas .map-name,[data-tone] .atlas .compass,[data-tone] .atlas .map-scale{color:var(--mapText)}
[data-tone] .map-blank{color:var(--text);background:var(--panel);border-color:var(--line)}

[data-tone="light"] .home-weather .sky{filter:drop-shadow(0 2px 3px rgba(var(--shadowRgb),.22))}
[data-tone="light"] .calendar-full .day .hijri-day{color:var(--muted)}
[data-tone="light"] .calendar-full .month-card .month-grid .day.with-hijri .hijri-day{color:var(--warn)}
[data-tone="light"] .calendar-full .month-card .month-grid .day.with-hijri .month-start{background:var(--panel2);color:var(--warn)}
[data-tone] .theme-select{color:var(--text);background:var(--panel2)}
.fp-desk .fp-stage{font-size:15px;color:var(--good);font-weight:600;margin:9px 0}
.fp-desk .pair-url{font-size:clamp(19px,2.8vw,30px)}
.fp-desk .option{flex-wrap:wrap}
.fp-desk .fp-live{min-height:0}
.fp-desk .btn{min-height:45px}

.tabicon,.setting-menu button>span:first-child{color:var(--navIcon)}
.active .tabicon,.setting-menu .current>span:first-child{color:var(--activeIcon)}
.fp-heading i,.top-actions svg,.settings-shortcut svg{color:var(--icon)}
.pin-icon{color:var(--pinIcon)}
.notice-intro svg{color:var(--prayerIcon)}

/* V18 • primary destinations and the nested calendar rail */
.nav-rail .sidebar {padding:6px 5px 9px;gap:5px}
.nav-rail .tabbtn {position:relative;min-height:46px;flex:1 0 46px;padding:3px 1px}
.nav-rail .tabbtn[aria-expanded].active:after {content:'';position:absolute;right:6px;top:29%;width:5px;height:5px;border:solid currentColor;border-width:2px 2px 0 0;transform:rotate(45deg)}
.nav-rail .tabbtn[aria-expanded=true].active:after {transform:rotate(225deg)}
.view-dock {flex:0 0 85px;background:var(--rail);border-right:1px solid var(--line);padding:6px;overflow:auto}
.view-key {background:var(--tile);color:var(--muted);font:inherit;display:flex;flex-direction:column;gap:5px;justify-content:center;align-items:center;
 width:100%;border:1px solid var(--line);border-radius:14px;margin-bottom:6px;min-height:63px;font-size:13px;font-weight:650}
.view-key i,.settings-link i,.faith-start i {display:flex;color:var(--navIcon)}
.view-key[aria-pressed=true],.week-day.is-today .week-date {color:var(--text);background:var(--blue2);border-color:var(--outline)}
.view-key[aria-pressed=true] i {color:var(--activeIcon)}
.faith-start {min-height:80%;display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;gap:10px}
.faith-start svg {width:42px;height:42px}
.range-head,.range-steps,.settings-heading {display:flex;align-items:center;gap:9px;flex-shrink:0}
.range-head {justify-content:space-between;margin-bottom:14px}
.range-title small {display:block;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);font-size:12px;font-weight:bold;margin-bottom:4px}
.range-title h2,.timeline-full .range-title h2,.control-room .settings-heading h2 {margin:0}
.range-steps .btn {min-height:44px;padding:5px 15px}
.range-steps .step {font-size:26px;min-width:56px}
.week-page {height:100%;min-height:280px;display:flex;flex-direction:column;overflow:hidden}
.week-status {display:block;color:var(--muted);padding-bottom:8px}
.week-scroll {min-height:0;flex:1;overflow:auto}
.week-columns {display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:7px;min-height:100%}
.week-day {background:var(--panel2);border-radius:15px;min-width:0;padding:4px;border:1px solid var(--line)}
.week-day.is-focus,.week-day.is-today {border-color:var(--outline)}
.week-date {position:sticky;top:0;z-index:1;background:var(--tile);color:var(--text);border-radius:11px;display:flex;align-items:center;justify-content:center;flex-direction:column;gap:3px;width:100%;padding:10px 2px;border:1px solid var(--line);font-size:14px;font-weight:600}
.week-date b {font-size:24px}
.week-date small {font-size:12px;color:var(--warn)}
.week-space {text-align:center;color:var(--muted);margin-top:18px}
.week-day .week-item {display:block;width:100%;margin-top:7px;background:var(--event-bg);color:var(--text);border:0;border-left:3px solid var(--event-color);border-radius:8px;padding:9px 6px;text-align:left;font-size:14px;line-height:1.32;font-weight:600;overflow-wrap:anywhere}
.week-item small,.week-item span {display:block}
.week-item small {font-size:12px;margin-bottom:4px;color:var(--muted)}
.week-item.muted-rite {opacity:.68}
.settings-heading {margin:1px 0 13px;flex-wrap:wrap}
.settings-heading .btn {min-height:40px}
.settings-links {display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin:6px 0 12px}
.settings-link {background:var(--tile);color:var(--text);border:1px solid var(--line);padding:15px 12px;display:flex;align-items:center;gap:12px;border-radius:16px;font:inherit;text-align:left;min-height:84px}
.settings-link i {padding:9px;border-radius:12px;background:var(--panel)}
.settings-link b {font-size:16px;line-height:1.2}
.settings-link small {color:var(--muted);display:block;font-size:13px;line-height:1.35;margin-top:4px}
.settings-link em {margin-left:auto;color:var(--muted);font-size:19px;font-style:normal}
.settings-link:active,.week-item:active {border-color:var(--outline);background:var(--blue2)}
.setting-menu .locked-pane i svg {width:15px;height:15px}
.settings-heading + .fp-library {margin-top:0}
@media(max-height:610px) {
 .control-room .control-head {margin-bottom:8px}
 .settings-links {gap:8px}
 .settings-link {min-height:72px;padding:10px}
 .nav-rail .tabbtn {font-size:13px}
}
@media(max-width:930px) {
 .settings-link {padding:10px 8px;gap:7px}
 .settings-link b {font-size:15px}
 .settings-link small {font-size:12px}
 .settings-link i {padding:4px}
 .settings-link em {display:none}
 .view-dock {flex-basis:73px;padding-inline:4px}
 .view-key {font-size:12px}
 .week-columns {gap:3px}
 .week-day {padding:2px}
 .week-day .week-item {font-size:13px;padding:8px 4px}
 .range-title h2 {font-size:19px}
 .range-steps {gap:4px}
 .range-steps .btn {padding:4px 10px;min-width:44px}
}
@media(max-width:760px) {
 .settings-links {grid-template-columns:1fr}
 .range-head {flex-wrap:wrap}
 .week-columns {display:flex;flex-direction:column;gap:6px}
 .week-day {padding:6px 6px 6px 88px;position:relative;min-height:84px}
 .week-date {position:absolute;left:4px;top:4px;bottom:4px;width:76px}
 .week-day .week-item {margin:2px 0 4px;min-height:48px}
 .week-space {text-align:left;margin:22px}
 .settings-link {min-height:64px}
}

@media(max-width:1090px) {
 .time-axis span:not(.major) {top:18px;font-size:10px}
 .time-axis .major {top:0}
}
@media(max-width:930px) {
 .time-axis span:nth-child(even) {display:none}
}
@media(max-height:520px) and (min-width:761px) {
 .settings-links {gap:6px}
 .settings-link {padding:8px;min-height:62px}
 .settings-heading {margin-bottom:8px}
 .settings-link small {line-height:1.2}
}
</style></head><body><div class="topbar"><div class="header-left"><button class="btn settings-shortcut" id="settingsBtn" aria-label="Settings" title="Settings">⚙</button><div class="timebox"><div class="clock" id="clock">--:--</div><div class="date" id="date"></div></div></div><div class="top-actions"><button class="btn small update-badge" id="updateBadge" hidden aria-label="Dashboard update available"></button><div class="battery" id="battery" aria-label="Battery"><span class="battery-shell"><span class="battery-fill" id="batteryFill"></span></span><span id="batteryText">—%</span></div><div class="sync-note" id="syncNote">Syncing…</div><div class="bar-pair"><button class="btn small" id="refreshBtn" aria-label="Refresh" title="Refresh"><span class="refresh-icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 10a8 8 0 1 0-1 6M20 4v6h-6"/></svg></span><span id="refreshLabel" class="bar-word" aria-live="polite">Refresh</span></button><button class="btn" id="moon" title="Bedtime" aria-label="Bedtime"><svg width="23" height="23" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><path d="M20.6 14.3A9 9 0 0 1 9.7 3.4a9 9 0 1 0 10.9 10.9Z"/></svg><span class="bar-word">Sleep</span></button></div></div></div><div class="workspace"><div class="nav-rail"><aside class="sidebar" id="tabs"></aside></div><main class="content" id="content"></main></div><div id="bed" hidden><section role="dialog" aria-modal="true" aria-labelledby="bedTitle">
<h2 id="bedTitle">Ready for sleep?</h2>
<p>Double tap the black screen to wake. When charging resumes, a dim wake button can appear for 45 seconds.</p>
<p>If the display is off, use the power button first. Fire Panel pauses camera and motion detection during Bedtime.</p>
<div id="bedMessage" role="status"></div><div class="bedActions"><button class="btn" id="bedCancel">Cancel</button><button class="btn primary" id="bedStart">Sleep now</button></div>
</section></div><script>(function () {
var tabs = ['Home', 'Calendar', 'Trello', 'Weather', 'Faith', 'Tracker', 'AI'];
var viewMemory = /*PROFILE_DATA*/{},
viewNonce = /*PROFILE_TOKEN*/'';
var profileStore = function () {
var allowed = ['fire_theme', 'fire_display_v7', 'fire_cities_v1', 'fire_prayers_v1', 'fire_done_v1', 'fire_notice_v1'];
var queue = [],
sending = false;
function persist(values, migration) {
queue.push({
nonce: viewNonce,
values: values,
migration: migration
});
pump();
}
function pump() {
if (sending || !queue.length) return;
sending = true;
var item = queue[0];
saveJson('/api/profile', item, function (r) {
sending = false;
if (!r.ok) {
var note = document.getElementById('prefNote');
if (note) {
note.textContent = 'Waiting to save encrypted preferences.';
note.className = 'error';
}
setTimeout(pump, 4000);
return;
}
if (item.migration) {
allowed.forEach(function (k) {
try {
window.localStorage.removeItem(k);
} catch (e) {}
});
if (window.FirePanel && window.FirePanel.displaySaved) window.FirePanel.displaySaved();
}
queue.shift();
pump();
});
}
var legacy = {},
copied = {},
needed = false;
try {
if (location.port === '8787' && window.FirePanel && window.FirePanel.takeDisplay) copied = JSON.parse(window.FirePanel.takeDisplay() || '{}');
} catch (e) {}
allowed.forEach(function (k) {
var v = null;
try {
v = window.localStorage.getItem(k);
} catch (e) {}
if (copied[k]) v = copied[k];
if (typeof v !== 'string') return;
needed = true;
if (viewMemory[k] !== undefined) return;
try {
if (k !== 'fire_theme') JSON.parse(v);
legacy[k] = v;
viewMemory[k] = v;
} catch (e) {}
});
if (needed) persist(legacy, true);
return {
getItem: function (k) {
return viewMemory[k] || null;
},
setItem: function (k, v) {
if (allowed.indexOf(k) < 0) return;
viewMemory[k] = String(v);
var update = {};
update[k] = String(v);
persist(update, false);
}
};
}();
var dashboardThemes = /*THEME_OPTIONS*/{};
function rgbParts(color) {
return [1, 3, 5].map(function (i) {
return parseInt(color.slice(i, i + 2), 16);
});
}
var palette;
function applyTheme(name) {
if (!Object.prototype.hasOwnProperty.call(dashboardThemes, name)) name = 'Graphite';
var colors = palette = Object.assign({}, dashboardThemes.Graphite, dashboardThemes[name]);
Object.keys(colors).forEach(function (k) {
document.documentElement.style.setProperty('--' + k, colors[k]);
});
var root = document.documentElement;
["accent", "danger", "glow", "mapGrid", "mapGridText", "mapLabel", "mapPath", "shade", "shadow", "text"].forEach(function (key) {
root.style.setProperty('--' + key + 'Rgb', rgbParts(colors[key]).join(','));
});
root.setAttribute('data-theme', name);
var light = parseInt(colors.bg.slice(1, 3), 16) * .2126 + parseInt(colors.bg.slice(3, 5), 16) * .7152 + parseInt(colors.bg.slice(5), 16) * .0722 > 140;
root.setAttribute('data-tone', light ? 'light' : 'dark');
root.style.colorScheme = light ? 'light' : 'dark';
}
function themePicker(box) {
var row = add(box, 'div', undefined, 'option');
var label = add(row, 'strong', 'Theme');
var wrap = add(row, 'div', undefined, 'theme-picker');
var icons = add(wrap, 'div', undefined, 'theme-preview');
['panel2', 'blue', 'good'].forEach(function (k) {
add(icons, 'i').style.background = 'var(--' + k + ')';
});
var menu = add(wrap, 'select', undefined, 'theme-select');
menu.setAttribute('aria-label', 'Theme');
Object.keys(dashboardThemes).forEach(function (name) {
var o = add(menu, 'option', name);
o.value = name;
});
menu.value = document.documentElement.getAttribute('data-theme') || 'Graphite';
menu.onchange = function () {
applyTheme(this.value);
try {
profileStore.setItem('fire_theme', this.value);
} catch (e) {}
};
}
try {
applyTheme(profileStore.getItem('fire_theme'));
} catch (e) {
applyTheme('Graphite');
}
var tab = 'Home';
var data = {};
var bed = document.getElementById('bed'),
moon = document.getElementById('moon'),
startSleep = document.getElementById('bedStart');
moon.onclick = function () {
hideReminder(false);
document.getElementById('bedMessage').textContent = '';
bed.hidden = false;
document.getElementById('bedCancel').focus();
};
document.getElementById('bedCancel').onclick = function () {
bed.hidden = true;
moon.focus();
};
startSleep.onclick = function () {
var msg = document.getElementById('bedMessage');
if (updateBusy || habitBusy) {
msg.textContent = 'Wait for the current save or update to finish.';
return;
}
startSleep.disabled = true;
document.getElementById('bedCancel').disabled = true;
var x = new XMLHttpRequest();
x.open('POST', '/api/bedtime');
x.timeout = 6000;
x.setRequestHeader('Content-Type', 'application/json');
function fail() {
startSleep.disabled = false;
document.getElementById('bedCancel').disabled = false;
msg.textContent = 'Unable to pause. Try again.';
}
x.onload = function () {
if (x.status === 200) location.replace('/');else fail();
};
x.onerror = x.ontimeout = fail;
x.send('{"sleep":true}');
};
if (window.FirePanel) {
window.FirePanel.bedtime(false);
document.querySelectorAll('#bed p')[1].textContent = 'Fire Panel will release the camera and let the display turn off. Use the power button if the screen stays off.';
}
var settingsUnlocked = false,
lockScope = 'all',
lastPublic = 'Display';
function advanced(t) {
return ['Display','Calendar','Weather','Faith'].indexOf(t) < 0;
}
function needPin() {
return !settingsUnlocked && (!pinSet || lockScope !== 'advanced' || advanced(section));
}
function scopePicker(pane) {
var box = add(pane, 'div', undefined, 'option'),
note = add(pane, 'p', '', 'note');
function draw() {
clear(box);
add(box, 'strong', 'Require PIN for');
var picker = segments(box, [['all', 'All settings'], ['advanced', 'Advanced only']], lockScope, function (v) {
if (v === lockScope) return;
Array.prototype.forEach.call(picker.children, function (b) {
b.disabled = true;
});
saveJson('/api/settings/access', {
token: settingsToken,
scope: v
}, function (r) {
if (r.ok) lockScope = r.scope;
draw();
if (!r.ok) note.textContent = r.error || 'Unlock settings and try again.';
});
}, 'Require PIN for');
note.textContent = 'Advanced only protects Device and Advanced, including linked services, updates, PIN and tracker data. Display, Calendar, Weather and Faith remain open.';
}
draw();
}
var settingsToken = '';
var unlockTimer,
lockDeadline = 0;
function lockSettings(redraw) {
if (closeComputer) closeComputer();
updateConfirm = '';
if (settingsToken) saveJson('/api/settings/lock', {
token: settingsToken
}, function () {});
settingsUnlocked = false;
settingsToken = '';
clearTimeout(unlockTimer);
if (lockScope === 'advanced') section = lastPublic;
if (redraw) render();
}
function opened(r) {
if (tab !== 'Settings') {
saveJson('/api/settings/lock', {
token: r.token
}, function () {});
return;
}
settingsUnlocked = true;
settingsToken = r.token || '';
lockDeadline = Date.now() + 1000 * Math.min(300, Number(pref.lockAfter) || 300);
clearTimeout(unlockTimer);
unlockTimer = setTimeout(function () {
lockSettings(tab === 'Settings');
}, Math.min(300, Number(pref.lockAfter) || 300) * 1000);
render();
}
var pinSet = false,
pinLength = 0;
var content = document.getElementById('content');
var nav = document.getElementById('tabs');
function el(tag, text, cls) {
var x = document.createElement(tag);
if (text !== undefined) x.textContent = text;
if (cls) x.className = cls;
return x;
}
function add(parent, tag, text, cls) {
var x = el(tag, text, cls);
if (cls === 'subhead' && tag === 'h3') {
x.className += ' fp-heading';
x.textContent = '';
var mark = el('i');
mark.innerHTML = symbol(text === 'Today’s tasks' ? 'Tracker' : text === 'Google Calendars' ? 'Calendar' : text === 'Add photos' ? 'Photos' : 'Settings');
x.appendChild(mark);
x.appendChild(el('span', text));
}
parent.appendChild(x);
return x;
}
function clear(node) {
while (node.firstChild) node.removeChild(node.firstChild);
}
function card(parent, title, cls) {
var c = add(parent, 'section', undefined, 'card ' + (cls || ''));
if (title) add(c, 'h2', title);
return c;
}
function syncText() {
var note = document.getElementById('syncNote');
var c = data.calendar || {};
var t = data.trello || {};
var stamp = t.updated || c.updated || '';
note.textContent = stamp ? 'Updated ' + stamp : '';
}
function statusMessage(container, d, type) {
var s = (d || {}).state;
var map = {
unconfigured: 'Not connected yet.',
loading: 'Checking…',
dependency: 'Calendar packages are missing.',
error: 'Could not refresh right now.',
stale: 'Showing cached information.'
};
if (map[s]) add(container, 'p', map[s], 'empty');
return s === 'ok' || s === 'stale';
}
function symbol(name) {
var shapes = {
Photos: '<rect x="3" y="4" width="18" height="16" rx="3"/><circle cx="8" cy="9" r="1.5"/><path d="m4 17 4-4 3 3 4-5 6 6"/>',
Thermometer: '<path d="M9 14V5a3 3 0 0 1 6 0v9a5 5 0 1 1-6 0M12 9v9M18 5h3m-3 4h2"/><circle cx="12" cy="18" r="1"/>',
Advanced: '<rect x="2" y="3" width="20" height="14" rx="3"/><path d="M8 21h8m-4-4v4M7 10h10m-3-3 3 3-3 3"/>',
App: '<rect x="2" y="4" width="20" height="16" rx="3"/><path d="M6 8h7v5H6zM16 8h2m-2 4h2M6 16h12"/>',
Home: '<path d="M3 10 12 3l9 7v11h-6v-7H9v7H3Z"/>',
Calendar: '<rect x="3" y="5" width="18" height="16" rx="3"/><path d="M7 3v4m10-4v4M3 10h18M7 14h2m3 0h2m3 0h1M7 17h2m3 0h2"/>',
Weather: '<path d="M6 20a4 4 0 1 1 1-8 6 6 0 0 1 11-1 4.5 4.5 0 0 1 0 9ZM4 9a4 4 0 0 1 7-3M7 2v1M2 4l1 1m-2 4h1m11-5-1 1"/>',
Faith: '<path d="M2 17h20M5 21h14M6 17a6 6 0 0 1 12 0M12 3v4m-8 1 2 2m14-2-2 2"/>',
Rise: '<path d="M2 17h20M4 21h16M6 17a6 6 0 0 1 12 0M12 3v4m-8 1 2 2m14-2-2 2"/>',
Sun: '<circle cx="12" cy="12" r="4.5"/><path d="M12 1v3M12 20v3M1 12h3M20 12h3M4 4l2 2m12 12 2 2M4 20l2-2M18 6l2-2"/>',
Night: '<path d="M21 14a9 9 0 1 1-11-11 9 9 0 0 0 11 11Z"/>',
Week: '<rect x="3" y="4" width="18" height="16" rx="3"/><path d="M3 9h18M9 9v11m6-11v11"/>',
Battery: '<rect x="2" y="6" width="18" height="12" rx="3"/><path d="M23 10v4M6 10v4m4-4v4"/>',
Device: '<rect x="5" y="2" width="14" height="20" rx="3"/><path d="M11 18h2"/>',
Timeline: '<circle cx="12" cy="12" r="9"/><path d="M12 6v6l4 2"/>',
Tracker: '<path d="m5 12 5 5 9-11"/><circle cx="12" cy="12" r="10"/>',
Trello: '<rect x="3" y="3" width="18" height="18" rx="3"/><path d="M8 8v8m4-8v4m4-4v6"/>',
AI: '<path d="M11 2Q10 11 2 12q8 1 9 10 1-9 9-10-8-1-9-10ZM19 2v5m-2.5-2.5h5"/>',
Connections: '<path d="M4 8h16l-5-5m5 13H4l5 5"/>',
Display: '<rect x="2" y="4" width="20" height="14" rx="3"/><path d="M12 18v3m-4 0h8"/>',
Updates: '<path d="M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4"/>',
PIN: '<rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3m-4 5v2"/>',
Settings: '<path d="m10 2-1 3-2 1-3-.5-2 3.4 2.2 2V13L2 15l2 3.5 3-.5 2 1 1 3h4l1-3 2-1 3 .5 2-3.5-2.2-2v-2L22 9l-2-3.5-3 .5-2-1-1-3Z"/><circle cx="12" cy="12" r="3.5"/>'
};
return '<svg width="22" height="22" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">' + shapes[name] + '</svg>';
}
document.getElementById('settingsBtn').innerHTML = symbol('Settings');
function renderTabs() {
var sb = document.getElementById('settingsBtn');
sb.className = 'btn settings-shortcut' + (tab === 'Settings' ? ' active' : '');
sb.setAttribute('aria-pressed', tab === 'Settings' ? 'true' : 'false');
var oldY = nav.scrollTop;
clear(nav);
tabs.forEach(function (t) {
var b = add(nav, 'button', undefined, 'tabbtn' + (t === tab ? ' active' : ''));
add(b, 'span', undefined, 'tabicon').innerHTML = symbol(t);
add(b, 'span', t);
b.title = t;
b.setAttribute('aria-label', t);
b.onclick = function () {
if (t === 'Calendar') {
if (tab === t) {
calendarMenu(!calendarMenuOpen);
return;
}
calendarView = 'Month';
}
if (tab === 'Settings' && t !== 'Settings') {
lockSettings(false);
}
tab = t;
if (t === 'Faith') faithOffset = 0;
if (t === 'Weather') enterWeather();
content.scrollTop = 0;
render();
};
});
nav.scrollTop = oldY;
if (nav.dataset.active !== tab) {
nav.dataset.active = tab;
var active = nav.querySelector('.active');
if (active && active.offsetTop + active.offsetHeight > nav.scrollTop + nav.clientHeight - 16) nav.scrollTop = active.offsetTop + active.offsetHeight - nav.clientHeight + 20;
if (active && active.offsetTop < nav.scrollTop) nav.scrollTop = active.offsetTop;
}
calendarMenu(calendarMenuOpen);
}
var miniMonth = new Date();
miniMonth = new Date(miniMonth.getFullYear(), miniMonth.getMonth(), 1);
function todayEntries(d) {
var now = new Date(),
ds = new Date(now.getFullYear(), now.getMonth(), now.getDate()),
de = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1),
today = dateKey(now);
return (d.agenda || []).filter(function (e) {
if (e.all_day) return e.day === today || e.start <= today && e.end && e.end > today;
if (!e.start) return false;
var a = new Date(e.start),
b = new Date(e.end || e.start);
return a < de && (b > ds || a >= ds);
});
}
function eventColor(e, i) {
// Project incoming calendar labels onto stable slots in the selected palette.
var slot = 1 + (e.color && /^#[0-9a-f]{6}$/i.test(e.color) ? parseInt(e.color.slice(1), 16) : i) % 6;
return [palette['event' + slot], palette['eventBg' + slot]];
}
// Preferences stay in this browser. The PIN and all connections stay on the server.
var defaults = {
weekStart: 'sun',
reminder: 'off',
noticeClose: 'auto',
noticeSeconds: '45',
reminderMinutes: '30',
ishaEnd: 'middle',
autoPIN: 'on',
taskSource: 'both',
trelloToday: 'show',
church: 'catholic',
orthoDate: 'modern',
jewish: 'orthodox',
region: 'diaspora',
otherFaith: 'hide',
barStyle: 'both',
faith: 'off',
faithCity: 'Muscat',
asr: 'standard',
method: '3',
shema: '',
nightfall: 'tzeit85deg',
testament: 'both',
bible: 'web',
prayer0: '07:00',
prayer1: '12:00',
prayer2: '19:00',
clock: 'auto',
layout: 'wide',
motion: 'on',
temp: 'C',
wind: 'km/h',
radius: '500',
layer: 'rain',
hours: 'show',
battery: 'show',
startup: 'Home',
dateStyle: 'long',
navStyle: 'full',
marks: 'show',
agenda: 'relaxed',
forecast: '0',
values: 'hide',
intensity: 'normal',
lockAfter: '300'
};
var pref = {},
section = 'Display';
try {
pref = JSON.parse(profileStore.getItem('fire_display_v7') || '{}') || {};
} catch (e) {}
Object.keys(defaults).forEach(function (k) {
if (typeof pref[k] !== 'string') pref[k] = defaults[k];
});
var faithLabels = {
islam: 'Islam',
christianity: 'Christianity',
judaism: 'Judaism'
};
var faithRows = {
islam: ['Fajr', 'Dhuhr', 'Asr', 'Maghrib', 'Isha'],
christianity: ['Morning prayer', 'Midday prayer', 'Evening prayer'],
judaism: ['Shacharit', 'Mincha', 'Maariv']
};
var faithOffset = 0,
faithStore = {},
faithPending = {},
prayerLog = {},
doneLog = {},
taskPending = {};
try {
prayerLog = JSON.parse(profileStore.getItem('fire_prayers_v1') || '{}') || {};
doneLog = JSON.parse(profileStore.getItem('fire_done_v1') || '{}') || {};
} catch (e) {}
var schools = {
standard: 'Standard',
hanafi: 'Hanafi',
shafii: 'Shafi‘i',
maliki: 'Maliki',
hanbali: 'Hanbali'
};
var churches = {
catholic: 'Catholic',
protestant: 'Protestant',
anglican: 'Anglican',
orthodox: 'Eastern Orthodox'
};
var movements = {
orthodox: 'Orthodox',
conservative: 'Conservative',
reform: 'Reform',
reconstructionist: 'Reconstructionist'
};
var hebYears = {},
holyPending = {},
holyRetry = {},
zoneClocks = {};
function pairs(obj) {
return Object.keys(obj).map(function (k) {
return [k, obj[k]];
});
}
function locationZone() {
return pref.place ? pref.place.zone : 'Asia/Muscat';
}
function partsAt(d, zone) {
if (!zoneClocks[zone]) zoneClocks[zone] = new Intl.DateTimeFormat('en-GB', {
timeZone: zone,
year: 'numeric',
month: '2-digit',
day: '2-digit',
hour: '2-digit',
minute: '2-digit',
hour12: false
});
var a = {};
zoneClocks[zone].formatToParts(d).forEach(function (p) {
a[p.type] = Number(p.value);
});
return Date.UTC(a.year, a.month - 1, a.day, a.hour % 24, a.minute);
}
function faithNow() {
try {
return new Date(partsAt(new Date(), locationZone()));
} catch (e) {
return new Date(Date.now() + 240 * 60000);
}
}
function minutesUntil(day, minutes) {
var start = new Date(),
zone = locationZone(),
target = Date.parse(day + 'T00:00:00Z') + minutes * 60000;
var now = Math.floor(start.getTime() / 60000) * 60000,
instant = target + now - partsAt(start, zone);
for (var i = 0; i < 2; i++) instant += target - partsAt(new Date(instant), zone);
return Math.round((instant - now) / 60000);
}
function locationPicker(box) {
var area = add(box, 'section', undefined, 'quick-place'),
title = add(area, 'div', undefined, 'place-head');
add(title, 'strong', 'Prayer location');
var zoneText = add(title, 'span');
var row = add(area, 'div', undefined, 'city-picker'),
select = add(row, 'select');
select.setAttribute('aria-label', 'Prayer location');
var places = [],
recent = [];
try {
recent = JSON.parse(profileStore.getItem('fire_cities_v1') || '[]');
} catch (e) {}
var gps = button(row, 'Use device', 'btn', function () {
if (!navigator.geolocation) {
fallback();
return;
}
gps.disabled = true;
hint.textContent = 'Waiting for location permission…';
var timer = setTimeout(fallback, 10000);
navigator.geolocation.getCurrentPosition(function (r) {
clearTimeout(timer);
if (!gps.disabled) return;
gps.disabled = false;
choose({
name: 'My location',
lat: +r.coords.latitude.toFixed(2),
lon: +r.coords.longitude.toFixed(2),
zone: Intl.DateTimeFormat().resolvedOptions().timeZone
});
}, function () {
clearTimeout(timer);
fallback();
}, {
enableHighAccuracy: false,
timeout: 8500,
maximumAge: 180000
});
});
function fallback() {
gps.disabled = false;
hint.textContent = 'Choose a city from the list or search below.';
}
var other = add(area, 'details', undefined, 'world-search');
add(other, 'summary', 'Find another city');
var line = add(other, 'div', undefined, 'city-picker');
var q = add(line, 'input');
q.type = 'search';
q.placeholder = 'City or town';
q.setAttribute('aria-label', 'Find a city');
var find = button(line, 'Search', 'btn primary', search);
var matches = add(other, 'div', undefined, 'place-matches');
add(other, 'p', 'City search by Open-Meteo and GeoNames. Device location uses the tablet’s time zone.', 'note');
var hint = add(area, 'div', '', 'city-hint');
hint.setAttribute('role', 'status');
function draw() {
clear(select);
places = [];
function group(name, rows) {
if (!rows.length) return;
var g = add(select, 'optgroup');
g.label = name;
rows.forEach(function (v) {
var val = typeof v.name === 'string' ? v : {
name: v[0],
lat: v[1],
lon: v[2],
zone: v[3] || 'Asia/Muscat'
};
var o = add(g, 'option', val.name + (val.area ? ' · ' + val.area : ''));
o.value = String(places.length);
if (val.name === pref.faithCity && (!pref.place || val.zone === pref.place.zone && Math.abs(val.lat - pref.place.lat) < 0.001)) o.selected = true;
places.push(val);
});
}
var om = [['Muscat', 23.59, 58.41], ['Duqm', 19.67, 57.70], ['Fahud', 22.35, 56.48], ['Haima', 19.96, 56.28], ['Ibri', 23.23, 56.52], ['Khasab', 26.18, 56.25], ['Masirah', 20.66, 58.89], ['Nizwa', 22.93, 57.53], ['Salalah', 17.02, 54.09], ['Sohar', 24.35, 56.73], ['Sur', 22.57, 59.53]];
var near = [['Abu Dhabi', 24.45, 54.38, 'Asia/Dubai'], ['Dubai', 25.2, 55.27, 'Asia/Dubai'], ['Karachi', 24.86, 67.01, 'Asia/Karachi'], ['Mumbai', 19.08, 72.88, 'Asia/Kolkata'], ['Riyadh', 24.71, 46.68, 'Asia/Riyadh']];
function preset(p) {
return om.concat(near).some(function (v) {
return v[0] === p.name && v[1] === p.lat && v[2] === p.lon;
});
}
var history = (pref.place && !preset(pref.place) ? [pref.place] : []).concat(recent.filter(function (v) {
return v.name !== pref.faithCity && !preset(v);
}));
group('Recent', history);
group('Oman', om);
group('Nearby', near);
zoneText.textContent = locationZone().replace(/_/g, ' ');
}
function choose(v) {
if (!document.body.contains(area)) return;
try {
partsAt(new Date(), v.zone);
} catch (e) {
hint.textContent = 'Time zone unavailable. Choose a nearby city.';
draw();
return;
}
pref.place = v;
pref.faithCity = v.name;
faithOffset = 0;
saveView();
clear(matches);
q.value = '';
other.open = false;
if (v.area) {
recent = [v].concat(recent.filter(function (p) {
return p.name !== v.name || p.zone !== v.zone;
})).slice(0, 5);
try {
profileStore.setItem('fire_cities_v1', JSON.stringify(recent));
} catch (e) {}
}
draw();
hint.textContent = 'Saved · ' + v.name;
}
select.onchange = function () {
choose(places[Number(select.value)]);
};
function search() {
if (q.value.trim().length < 2) {
hint.textContent = 'Enter at least two letters.';
return;
}
find.disabled = true;
clear(matches);
hint.textContent = 'Searching…';
saveJson('/api/search-place', {
token: settingsToken,
query: q.value.trim()
}, function (r) {
find.disabled = false;
if (!r.ok) {
hint.textContent = r.error || 'Check your connection.';
return;
}
hint.textContent = r.places.length ? '' : 'No matches. Try a nearby town.';
r.places.forEach(function (v) {
var b = button(matches, undefined, 'btn', function () {
choose(v);
});
add(b, 'b', v.name);
add(b, 'small', v.area || v.zone);
});
});
}
q.onkeydown = function (e) {
if (e.key === 'Enter') {
e.preventDefault();
search();
}
};
draw();
}
function holyYear(y) {
var key = y + pref.region;
if (!hebYears[key] && !holyPending[key] && !(holyRetry[key] > Date.now())) {
holyPending[key] = true;
saveJson('/api/jewish-year', {
year: y,
israel: pref.region === 'israel'
}, function (r) {
delete holyPending[key];
if (r.ok) hebYears[key] = r.events;else holyRetry[key] = Date.now() + 180000;
if (tab === 'Calendar' || tab === 'Faith') renderQuiet();
});
}
return hebYears[key] || {};
}
function easterDay(y, east) {
var f = Math.floor,
a = y % 19;
if (east) {
var d = (19 * a + 15) % 30,
e = (2 * (y % 4) + 4 * (y % 7) - d + 34) % 7;
return new Date(y, 2, 22 + d + e + f(y / 100) - f(y / 400) - 2);
}
var b = f(y / 100),
c = y % 100,
h = (19 * a + b - f(b / 4) - f((b - f((b + 8) / 25) + 1) / 3) + 15) % 30;
var l = (32 + 2 * (b % 4) + 2 * f(c / 4) - h - c % 4) % 7;
return new Date(y, 2, 22 + h + l - 7 * f((a + 11 * h + 22 * l) / 451));
}
function churchEvents(d) {
var y = d.getFullYear(),
branch = pref.church,
east = branch === 'orthodox',
out = [];
var fixed = east && pref.orthoDate === 'julian' ? shift(d, -(Math.floor(y / 100) - Math.floor(y / 400) - 2)) : d;
var md = fixed.getMonth() + 1 + '-' + fixed.getDate();
var holiday = {
'12-25': 'Christmas',
'1-6': east ? 'Theophany' : 'Epiphany',
'3-25': 'Annunciation'
}[md];
if (holiday) out.push(holiday);
if (branch === 'catholic' && md === '8-15') out.push('Assumption of Mary');
if (branch === 'catholic' && md === '11-1') out.push('All Saints’ Day');
if (branch === 'anglican' && md === '12-28') out.push('Holy Innocents');
if (branch === 'protestant' && md === '10-31') out.push('Reformation Day');
if (east && md === '8-15') out.push('Dormition');
var delta = Math.round((d - easterDay(y, east)) / 86400000);
var name = {
'-7': 'Palm Sunday',
'-3': 'Holy Thursday',
'-2': 'Good Friday',
0: east ? 'Pascha' : 'Easter Sunday',
39: 'Ascension',
49: 'Pentecost'
}[delta];
if (name) out.push(name);
if (east && delta === -48) out.push('Clean Monday');
if (!east && delta === -46) out.push('Ash Wednesday');
if (!out.length && d.getDay() === 0) out.push(branch === 'catholic' ? 'Sunday Mass' : east ? 'Divine Liturgy' : 'Sunday worship');
return out;
}
var lunarDays = {
'1 Muh': '1-1',
'10 Muh': '1-10',
'12 Rab I': '3-12',
'27 Raj': '7-27',
'1 Ram': '9-1',
'27 Ram': '9-27',
'1 Shaw': '10-1',
'9 Dhu H': '12-9',
'10 Dhu H': '12-10'
};
function ceremonies(day, live) {
if (!faithRows[pref.faith]) return [];
var d = parseDay(day),
all = [];
[pref.faith].concat(pref.otherFaith === 'show' ? Object.keys(faithLabels).filter(function (k) {
return k !== pref.faith;
}) : []).forEach(function (k) {
var list = [];
if (k === 'christianity') list = churchEvents(d);
if (k === 'judaism') {
list = (holyYear(d.getFullYear())[day] || []).slice();
if (d.getDay() === 6) list.push('Shabbat');
if (d.getDay() === 5) list.push('Shabbat begins at sunset');
}
if (k === 'islam') {
var h = live && live.hijri || lunarDays[hijriText(d, false)];
var special = {
'1-1': 'Islamic New Year',
'1-10': 'Ashura',
'3-12': 'Mawlid',
'7-27': 'Isra and Mi‘raj',
'9-1': 'Ramadan begins',
'9-27': 'Laylat al-Qadr · commonly observed',
'10-1': 'Eid al-Fitr',
'12-9': 'Day of Arafah',
'12-10': 'Eid al-Adha'
}[h];
if (special) list.push(special);
if (d.getDay() === 5) list.push('Jumu‘ah');
}
list.forEach(function (name) {
all.push({
day: day,
start: day,
all_day: true,
ceremony: k,
name: name,
muted: k !== pref.faith
});
});
});
return all;
}
function ceremonyBar(wrap, day, live) {
var bar = add(wrap, 'div', undefined, 'holy-bar'),
items = ceremonies(day, live),
next = false;
if (!items.length) {
for (var j = 1; j <= 7; j++) {
var future = dateKey(shift(parseDay(day), j));
if (future > faithDate(3)) break;
var coming = ceremonies(future).filter(function (e) {
return !e.muted;
});
if (coming.length) {
items = coming;
next = true;
break;
}
}
}
add(bar, 'strong', next ? 'Coming up' : 'Observances');
if (!items.length) add(bar, 'span', 'No observances listed for this day.', 'faith-muted');
items.forEach(function (e) {
var dayOffset = Math.round((parseDay(e.day) - parseDay(faithDate(0))) / 86400000);
var label = (next ? shortDate(e.day) + ' · ' : '') + e.name + ' · ' + faithLabels[e.ceremony];
if (next) button(bar, label, 'holy-tag', function () {
faithOffset = dayOffset;
renderQuiet();
});else add(bar, 'span', label, 'holy-tag' + (e.muted ? ' secondary' : ''));
});
if ((pref.faith === 'judaism' || pref.otherFaith === 'show') && holyRetry[day.slice(0, 4) + pref.region] > Date.now()) add(bar, 'span', 'Hebcal holidays unavailable', 'faith-muted');
}
function faithDate(offset) {
return new Date(faithNow().getTime() + offset * 86400000).toISOString().slice(0, 10);
}
function faithTime(t) {
return t == null ? '—' : headerTime(new Date(2000, 0, 1, 0, t));
}
function faithParams(day) {
var k = pref.faith;
return {
kind: k,
date: day,
city: pref.faithCity,
place: pref.place || null,
variant: k === 'islam' ? pref.asr : k === 'judaism' ? pref.shema : pref.testament,
method: k === 'islam' ? pref.method : k === 'judaism' ? pref.nightfall : pref.bible
};
}
function faithRead(day, force) {
var request = faithParams(day),
key = JSON.stringify(request),
old = faithStore[key];
if (!faithPending[key] && (force || !old || Date.now() - old.seen > (old.ok ? 6 * 3600000 : 120000))) {
faithPending[key] = true;
request.refresh = !!force;
var x = new XMLHttpRequest();
x.open('POST', '/api/faith');
x.timeout = 21000;
x.setRequestHeader('Content-Type', 'application/json');
function got(r) {
delete faithPending[key];
if (!r.ok && old && old.ok) {
r = old;
r.stale = true;
}
r.seen = Date.now();
faithStore[key] = r;
queueReminder();
if (tab === 'Faith' && JSON.stringify(faithParams(day)) === key) renderQuiet();
}
x.onload = function () {
var r = {};
try {
r = JSON.parse(x.responseText);
} catch (e) {}
got(r);
};
x.onerror = x.ontimeout = function () {
got({
ok: false
});
};
x.send(JSON.stringify(request));
}
return old;
}
function saveView() {
var note = document.getElementById('prefNote');
try {
profileStore.setItem('fire_display_v7', JSON.stringify(pref));
if (note) {
note.textContent = 'Saved on this device';
note.className = 'success';
}
} catch (e) {
if (note) {
note.textContent = 'Storage unavailable · Changes last until reload';
note.className = 'error';
}
}
}
function faithProfile(box, title, key, options, fields, draw) {
var row = add(box, 'div', undefined, 'option');
add(row, 'strong', title);
segments(row, pairs(options), pref[key], function (v) {
if (v === pref[key]) return;
var saved = pref.profiles || {};
var record = {};
fields.forEach(function (field) {
record[field] = pref[field];
});
saved[key + '-' + pref[key]] = record;
pref.profiles = saved;
pref[key] = v;
var dest = saved[key + '-' + v] || {};
fields.forEach(function (field) {
pref[field] = dest[field] !== undefined ? dest[field] : defaults[field];
});
saveView();
draw();
}, title);
}
function cityLabel(day) {
var zone = locationZone(),
label = pref.faithCity;
if (zone === 'Asia/Muscat') return label + ' · GST';
try {
var stamp = Date.parse(day + 'T12:00:00Z'),
gap = (partsAt(new Date(stamp), zone) - stamp) / 60000;
return label + ' · UTC' + (gap >= 0 ? '+' : '−') + Math.floor(Math.abs(gap) / 60) + (gap % 60 ? ':' + ('0' + Math.abs(gap % 60)).slice(-2) : '');
} catch (e) {
return label;
}
}
function faithSettings(pane) {
var opts = add(pane, 'div', undefined, 'option faith-choice');
add(opts, 'strong', 'Faith tab');
var extra = add(pane, 'div', undefined, 'faith-options');
function draw() {
clear(extra);
var k = pref.faith;
if (!faithRows[k]) {
add(extra, 'p', 'Choose a tradition to see daily times and observances. Turning it off keeps your check-ins and stops requests.', 'note');
return;
}
locationPicker(extra);
option(extra, 'Other faiths’ observances', 'otherFaith', [['hide', 'Hide'], ['show', 'Show in grey']]);
if (k === 'islam') {
option(extra, 'Asr school', 'asr', pairs(schools));
option(extra, 'Calculation', 'method', [['3', 'MWL'], ['4', 'Umm al-Qura'], ['1', 'Karachi'], ['8', 'Gulf']]);
add(extra, 'p', 'Standard uses the Shafi‘i, Maliki and Hanbali Asr calculation. MWL is the Muslim World League. AlAdhan times and Hijri dates can differ from local mosque times and moon sightings.', 'note');
} else if (k === 'judaism') {
faithProfile(extra, 'Movement', 'jewish', movements, ['region', 'shema', 'nightfall'], draw);
option(extra, 'Festival calendar', 'region', [['diaspora', 'Diaspora'], ['israel', 'Israel']]);
option(extra, 'Latest Shema', 'shema', [['', 'Gra'], ['MGA', 'Magen Avraham']]);
option(extra, 'Nightfall', 'nightfall', [['tzeit85deg', '8.5°'], ['tzeit42min', '+42 min'], ['tzeit72min', '+72 min']]);
add(extra, 'p', 'Each movement saves its own festival calendar and timing choices. Choose the settings used in your community. Hebcal shows sunrise for Shacharit, earliest Mincha and your chosen nightfall for Maariv. These are reference times. Check local practice with your community.', 'note');
} else {
faithProfile(extra, 'Tradition', 'church', churches, ['testament', 'bible', 'prayer0', 'prayer1', 'prayer2', 'orthoDate'], draw);
if (pref.church === 'orthodox') option(extra, 'Orthodox fixed feasts', 'orthoDate', [['modern', 'New calendar'], ['julian', 'Julian']]);
option(extra, 'Reading plan', 'testament', [['old', 'Old Testament'], ['new', 'New Testament'], ['both', 'Alternate']]);
option(extra, 'Translation', 'bible', [['web', 'World English'], ['kjv', 'King James']]);
var line = add(extra, 'div', undefined, 'faith-inputs'),
warn = add(extra, 'div', '', 'note');
warn.setAttribute('role', 'status');
var inputs = ['Morning', 'Midday', 'Evening'].map(function (title, i) {
var label = add(line, 'label', title),
field = add(label, 'input');
field.type = 'time';
field.value = pref['prayer' + i];
field.onchange = function () {
var a = inputs.map(function (x) {
return x.value;
});
if (!a[0] || !a[1] || !a[2] || a[0] >= a[1] || a[1] >= a[2]) {
warn.textContent = 'Enter three times in order to save.';
return;
}
warn.textContent = '';
a.forEach(function (t, j) {
pref['prayer' + j] = t;
});
saveView();
};
return field;
});
add(extra, 'p', 'Choose personal prayer times in the selected time zone. Each tradition saves its own times and readings. The daily reading rotates through a short selection from Bible API.', 'note');
}
reminderSettings(extra, k);
add(extra, 'p', 'Today is in the middle, with three days on either side. Check-ins stay on this device. Calendar observances are a selection and may differ by community. Islamic calendar estimates can differ from moon sightings. Jewish festivals use Hebcal.com (CC BY 4.0).', 'note');
}
segments(opts, [['off', 'Off'], ['islam', 'Islam'], ['christianity', 'Christianity'], ['judaism', 'Judaism']], pref.faith, function (k) {
pref.faith = k;
faithOffset = 0;
saveView();
renderTabs();
draw();
}, 'Faith tab');
draw();
}
function prayerKey(day) {
return pref.faith + '|' + day;
}
function prayerCount(day) {
var a = prayerLog[prayerKey(day)] || {};
return faithRows[pref.faith].filter(function (t) {
return a[t];
}).length;
}
function faithArt(times, min, next, history) {
function pos(t) {
var u = t / 1440;
return [22 + 516 * u, 150 - 109 * Math.sin(Math.PI * u)];
}
var path = '';
for (var i = 0; i <= 72; i++) path += (i ? ' L' : 'M') + pos(i * 20).join(' ');
var p = pos(min),
night = min < 355 || min >= 1110;
var svg = '<svg class="horizon" viewBox="0 0 560 196" preserveAspectRatio="none" aria-hidden="true"><defs>' + '<linearGradient id="sky" x1="0" y1="0" x2="0" y2="1"><stop stop-color="var(--faithSky)"/><stop offset=".55" stop-color="' + (night ? 'var(--faithDark)' : 'var(--faithNight)') + '"/><stop offset="1" stop-color="' + (night ? 'var(--faithTwilight)' : 'var(--faithDusk)') + '"/></linearGradient>' + '<radialGradient id="halo"><stop stop-color="var(--faithHalo)" stop-opacity=".48"/><stop offset="1" stop-color="var(--faithHalo)" stop-opacity="0"/></radialGradient>' + '<linearGradient id="edge"><stop stop-color="var(--faithRise)"/><stop offset=".5" stop-color="var(--faithNoon)"/><stop offset="1" stop-color="var(--faithSet)"/></linearGradient></defs>' + '<rect width="560" height="196" fill="url(#sky)"/>';
for (var j = 1; j < 45; j++) svg += '<circle cx="' + j * 119 % 559 + '" cy="' + j * j * 17 % 123 + '" r="' + (j % 3 === 1 ? 1 : .55) + '" fill="var(--faithStar)" opacity="' + (night ? .54 : .24) + '"/>';
svg += '<path d="M0 144L47 119L81 130L135 105L173 116L216 137L251 130L322 143L377 126L425 133L489 107L533 128L560 118V196H0Z" fill="var(--faithPeak)" opacity=".62"/>' + '<path d="M0 156Q57 139 133 155T289 156T417 151T560 159V196H0Z" fill="var(--faithHill)"/>' + '<path d="M0 171Q96 181 178 168T346 173T560 163V196H0Z" fill="var(--faithLand)"/>' + '<path d="' + path + '" fill="none" stroke="url(#edge)" stroke-width="2" stroke-dasharray="4 5"/>';
if (!history) svg += '<circle cx="' + p[0] + '" cy="' + p[1] + '" r="39" fill="url(#halo)"/><circle cx="' + p[0] + '" cy="' + p[1] + '" r="7" fill="var(--faithSun)"/>';
times.forEach(function (t, i) {
var a = pos(t),
f = i === next ? 'var(--faithNext)' : 'var(--faithPoint)';
var lx = a[0],
ly = a[1] - 17;
if (pref.faith === 'islam') {
if (i === 2) lx -= 17;
if (i === 3) ly -= 27;
if (i === 4) lx += 17;
} else if (i > 0 && t - times[i - 1] < 235) ly = a[1] + 28;
lx = Math.max(43, Math.min(516, lx));
if (pref.faith === 'islam' && i === 3) svg += '<path d="M' + lx + ' ' + (ly + 6) + 'V' + (a[1] - 10) + '" stroke="' + f + '" opacity=".55"/>';
svg += '<path d="M' + a.join(' ') + 'V163" stroke="' + f + '" opacity=".28" stroke-dasharray="3 4"/><circle cx="' + a[0] + '" cy="' + a[1] + '" r="' + (i === next ? 7 : 5) + '" fill="var(--faithLabel)" stroke="' + f + '" stroke-width="3"/>' + '<text x="' + lx + '" y="' + ly + '" text-anchor="middle" font-size="15" font-weight="600" fill="' + f + '">' + faithRows[pref.faith][i].split(' ')[0] + '</text>';
});
return svg + '<g fill="var(--faithHour)" font-size="14" text-anchor="middle"><text x="25" y="187">00</text><text x="151" y="187">06</text><text x="280" y="187">12</text><text x="409" y="187">18</text><text x="534" y="187">24</text></g></svg>';
}
function renderFaith(force) {
var key = pref.faith,
names = faithRows[key];
if (!names) {
var empty=card(content,null,'faith-start');
add(empty,'i').innerHTML=symbol('Faith');
add(empty,'h2','Faith');
add(empty,'p','Choose a tradition to see daily times, readings and observances.','note');
button(empty,'Set up Faith','btn primary',function(){
fromTab=tab;
tab='Settings';
goSettings('Faith');
});
return;
}
var isC = key === 'christianity',
isJ = key === 'judaism',
past = faithOffset !== 0,
future = faithOffset > 0;
var day = faithDate(faithOffset),
dt = parseDay(day),
now = faithNow(),
minute = now.getUTCHours() * 60 + now.getUTCMinutes();
var load = faithRead(day, force),
a = load && load.data || {},
times = a.times || [];
if (isC) times = [0, 1, 2].map(function (i) {
var v = pref['prayer' + i].split(':');
return +v[0] * 60 + Number(v[1]);
});
var next = past ? -1 : times.findIndex(function (t) {
return t > minute;
}),
tomorrow = !past && times.length && next < 0;
var after = !past && a.sunset != null && minute >= a.sunset;
var following = !isC && (tomorrow || after) ? faithRead(faithDate(1), force) : null;
var other = following && following.data,
at = tomorrow ? isC ? times[0] : other && other.times[0] : times[next];
var wrap = add(content, 'div', undefined, 'faith-view'),
top = add(wrap, 'div', undefined, 'faith-heading');
var dateBox = add(top, 'div'),
cal = after ? other ? other.calendar : null : a.calendar;
add(dateBox, 'h2', isC ? 'Daily prayer' : cal || faithLabels[key]);
add(dateBox, 'div', dt.toLocaleDateString('en-GB', {
weekday: 'long',
day: 'numeric',
month: 'long',
year: 'numeric'
}) + (after && other ? ' · after sunset' : ''), 'faith-muted');
var meta = isC ? churches[pref.church] : isJ ? movements[pref.jewish] + ' · ' + (pref.shema || 'Gra') + ' · ' + {
'tzeit85deg': '8.5°',
'tzeit42min': '+42 min',
'tzeit72min': '+72 min'
}[pref.nightfall] : schools[pref.asr] + ' · ' + {
'3': 'MWL',
'4': 'Umm al-Qura',
'1': 'Karachi',
'8': 'Gulf'
}[pref.method];
var loc = add(top, 'div', undefined, 'faith-right');
add(loc, 'b', cityLabel(day));
add(loc, 'div', meta, 'faith-muted');
var board = add(wrap, 'div', undefined, 'faith-board'),
main = add(board, 'section', undefined, 'faith-hero'),
details = add(main, 'div', undefined, 'faith-now');
var left = add(details, 'div'),
eta = add(details, 'div', undefined, 'faith-right');
var diff = at == null ? null : at - minute + (tomorrow ? 1440 : 0);
if (at != null) try {
diff = minutesUntil(faithDate(tomorrow ? 1 : 0), at);
} catch (e) {}
add(left, 'small', past ? future ? 'UPCOMING' : 'DAILY RECORD' : tomorrow ? 'TOMORROW' : 'NEXT PRAYER');
add(left, 'strong', past ? shortDate(day) : tomorrow ? names[0] : names[next] || '—');
if (past) {
button(eta, 'Today', 'btn small', function () {
faithOffset = 0;
renderQuiet();
});
} else {
add(eta, 'small', diff == null ? tomorrow ? following ? 'TIMES UNAVAILABLE' : 'LOADING…' : 'LOCAL TIME' : 'IN ' + (diff >= 60 ? Math.floor(diff / 60) + ' H ' : '') + diff % 60 + ' MIN');
add(eta, 'strong', faithTime(at));
}
if (times.length) add(main, 'div', undefined, 'faith-sky').innerHTML = faithArt(times, minute, next, past);else add(main, 'div', load ? 'Times unavailable. Check your connection.' : 'Getting local times…', 'faith-empty');
var desc = add(main, 'div', undefined, 'faith-desc');
if (isC) {
add(desc, 'b', a.reference ? a.reference + ' · ' + pref.bible.toUpperCase() : 'Daily reading');
add(desc, 'div', a.verse || (load ? 'Reading unavailable. Your personal prayer times still work.' : 'Loading the reading…'));
} else if (times.length) {
var info = add(desc, 'div', undefined, 'faith-extra');
add(info, 'span', isJ ? 'Latest Shema' : 'Sunrise');
add(info, 'b', faithTime(isJ ? a.shema : a.rise));
add(info, 'span', 'Sunset');
add(info, 'b', faithTime(a.sunset));
if (isJ && a.event) add(desc, 'div', a.event, 'faith-event');
}
var list = add(board, 'section', undefined, 'faith-list'),
head = add(list, 'div', undefined, 'faith-list-head'),
count = prayerCount(day);
add(head, 'strong', future ? 'Prayer times' : past ? 'Prayers' : 'Today’s prayers');
add(head, 'b', future ? 'Preview' : count + ' / ' + names.length);
var bar = add(list, 'div', undefined, 'faith-bar');
add(bar, 'div').style.width = 100 * count / names.length + '%';
var checked = prayerLog[prayerKey(day)] || {};
names.forEach(function (name, i) {
var marked = !!checked[name];
var row = button(list, undefined, 'prayer-row' + (i === next ? ' next' : '') + (marked ? ' recorded' : ''), function () {
if (future || day > faithDate(0)) return;
if (checked[name]) delete checked[name];else checked[name] = true;
prayerLog[prayerKey(day)] = checked;
try {
profileStore.setItem('fire_prayers_v1', JSON.stringify(prayerLog));
} catch (e) {
alert('Check-in saved in memory only. Browser storage is unavailable.');
}
renderQuiet();
});
row.disabled = future;
row.setAttribute('aria-pressed', String(marked));
var ico = add(row, 'span', undefined, 'prayer-icon');
ico.innerHTML = marked ? symbol('Tracker') : symbol(i === 0 ? 'Rise' : i === names.length - 1 ? 'Night' : 'Sun');
var text = add(row, 'span', name);
if (isJ) add(text, 'small', ['Sunrise', 'Earliest', 'Nightfall'][i]);
add(row, 'b', faithTime(times[i]));
});
ceremonyBar(wrap, day, a);
var week = add(wrap, 'div', undefined, 'faith-week');
for (var n = -3; n <= 3; n++) (function (offset) {
var k = faithDate(offset),
value = prayerCount(k),
d = parseDay(k);
var b = button(week, undefined, offset === faithOffset ? 'selected' : '', function () {
faithOffset = offset;
renderQuiet();
});
b.dataset.offset = offset;
b.setAttribute('aria-pressed', String(offset === faithOffset));
b.setAttribute('aria-label', shortDate(k) + (offset > 0 ? ' · Preview' : ' · ' + value + ' of ' + names.length + ' prayers'));
if (offset > 0) b.classList.add('future');
add(b, 'span', offset === 0 ? 'Today' : d.toLocaleDateString('en-GB', {
weekday: 'short'
}));
add(b, 'b', String(d.getDate()));
var events = ceremonies(k, k === day ? a : null);
if (events.length) {
b.title = events.map(function (e) {
return e.name;
}).join(' · ');
b.classList.add(events[0].muted ? 'minor-feast' : 'feast');
}
var dots = add(b, 'span', undefined, 'faith-dots');
names.forEach(function (name) {
add(dots, 'i', undefined, (prayerLog[prayerKey(k)] || {})[name] ? 'marked' : '');
});
})(n);
var sel = week.querySelector('.selected');
if (sel) week.scrollLeft = sel.offsetLeft - (week.clientWidth - sel.clientWidth) / 2;
var bottom = add(wrap, 'div', undefined, 'faith-foot');
var source = isC ? 'Bible API · ' + (a.testament === 'old' ? 'Old Testament' : a.testament === 'new' ? 'New Testament' : 'Reading plan') : isJ ? 'Hebcal.com · Zmanim & Hebrew date' : 'AlAdhan · Local mosque times and dates may vary';
if (following && !following.ok) source = 'Tomorrow’s times and date are unavailable';
add(bottom, 'span', source + (load && load.stale ? ' · Offline copy' : load && load.cached ? ' · Cached' : ''));
if (load && !load.ok || following && !following.ok || load && load.stale) button(bottom, 'Retry', 'btn small', function () {
clear(content);
renderFaith(true);
});else add(bottom, 'span', future ? 'Check-ins open on the day' : 'Tap a prayer to mark or undo');
}
function completionID(type, item, day) {
var text = JSON.stringify([type, item.id || item.name || item.title, type === 'schedule' ? item.start : '', type === 'trello' && !item.id ? item.list : '']);
var a = 5381,
b = 0;
for (var i = 0; i < text.length; i++) {
a = a * 33 ^ text.charCodeAt(i);
b = b * 31 + text.charCodeAt(i) | 0;
}
return day + '|' + type + '|' + a + '|' + b;
}
function isComplete(type, item, day) {
var id = completionID(type, item, day);
if (taskPending[id] !== undefined) return taskPending[id];
return type === 'ms' && data.todo && data.todo.sync_done ? !!item.done : !!doneLog[id];
}
function tapRow(parent, cls, type, item, day) {
var id = completionID(type, item, day),
row = button(parent, undefined, cls + ' tap-row', function () {
if (taskPending[id] !== undefined) return;
var value = !isComplete(type, item, day);
if (type === 'ms' && data.todo && data.todo.sync_done) {
taskPending[id] = value;
paint();
todoPost({
action: 'complete',
id: item.id,
date: day,
done: value
}, function (r) {
delete taskPending[id];
if (r.ok) data.todo = r.todo;else alert(r.error || 'Could not save completion. Check Microsoft To Do.');
if (tab === 'Home' || tab === 'Calendar') renderQuiet();
});
} else {
if (value) doneLog[id] = true;else delete doneLog[id];
var cutoff = dateKey(shift(new Date(), -120));
Object.keys(doneLog).forEach(function (k) {
if (k.slice(0, 10) < cutoff) delete doneLog[k];
});
try {
profileStore.setItem('fire_done_v1', JSON.stringify(doneLog));
} catch (e) {
alert('Saved in memory only. Browser storage is unavailable.');
}
paint();
if (type === 'schedule' && tab === 'Home') renderQuiet();
}
});
function paint() {
var on = isComplete(type, item, day);
row.setAttribute('aria-pressed', String(on));
row.title = on ? 'Tap to undo' : 'Tap to complete';
row.classList.toggle('saving', taskPending[id] !== undefined);
row.disabled = taskPending[id] !== undefined;
}
paint();
return row;
}
function completionSettings(box) {
var r = add(box, 'div', undefined, 'option');
add(r, 'strong', 'Microsoft To Do check-offs');
var message = add(box, 'p', 'Schedule and Trello marks stay on this tablet. Sync also completes or reopens tasks in Microsoft To Do.', 'note');
var picker = add(r, 'div');
function draw(value) {
clear(picker);
segments(picker, [['local', 'Local'], ['sync', 'Sync']], value ? 'sync' : 'local', function (v) {
var after = v === 'sync';
if (after === value) return;
picker.querySelectorAll('button').forEach(function (b) {
b.disabled = true;
});
todoPost({
token: settingsToken,
action: 'sync_done',
enabled: after
}, function (res) {
if (!res.ok) {
message.textContent = res.error || 'Could not save.';
draw(value);
return;
}
data.todo = res.todo;
draw(after);
message.textContent = after ? 'Microsoft To Do will update when you tap a task. Schedule and Trello stay local.' : 'Tap to complete on this tablet only.';
});
}, 'Microsoft check-offs');
}
draw(data.todo && data.todo.sync_done);
}
// Reminders run only in the live page. The separate bedtime page has no scheduler.
var notice = null,
noticeTimer = 0,
noticeQueue = 0,
lastInput = Date.now(),
lastNotice = {},
lastNoticeMinute = '';
try {
lastNotice = JSON.parse(profileStore.getItem('fire_notice_v1') || '{}') || {};
} catch (e) {}
function reminderSettings(parent, k) {
var box = add(parent, 'div', undefined, 'reminder-settings'),
line = add(box, 'div', undefined, 'option');
add(line, 'strong', 'Prayer reminders');
var more = add(box, 'div');
function details() {
clear(more);
if (pref.reminder === 'off') return;
if (k === 'islam') {
option(more, 'Isha reminder ends', 'ishaEnd', [['middle', 'Midpoint of night'], ['fajr', 'Next Fajr']]);
} else {
option(more, 'Reminder window', 'reminderMinutes', [['15', '15 min'], ['30', '30 min'], ['60', '1 hour']]);
}
var full = pref.reminder === 'full';
if (full) {
var row = add(more, 'div', undefined, 'option');
add(row, 'strong', 'Close reminder');
segments(row, [['auto', 'Auto-close'], ['tap', 'Tap anywhere'], ['button', 'Dismiss button']], pref.noticeClose, function (v) {
pref.noticeClose = v;
saveView();
details();
}, 'Close reminder');
if (pref.noticeClose === 'auto') option(more, 'Close after', 'noticeSeconds', [['10', '10 sec'], ['30', '30 sec'], ['45', '45 sec'], ['60', '1 min'], ['120', '2 min']]);
}
var help = add(more, 'div', undefined, 'notice-help');
var info = !full ? 'Pop-ups close after 45 seconds.' : pref.noticeClose === 'tap' ? 'Tap anywhere to close without recording a prayer.' : pref.noticeClose === 'button' ? 'Choose Dismiss or Mark prayed. No automatic timer.' : 'The countdown starts when the reminder appears.';
add(help, 'span', info + ' Reminders wait for activity when the screen is idle.', 'note');
button(help, 'Preview', 'btn small', function () {
showReminder({
name: faithRows[k][0],
start: 326,
end: k === 'islam' ? 407 : 326 + Number(pref.reminderMinutes),
day: faithDate(0),
preview: true
});
});
}
segments(line, [['off', 'Off'], ['popup', 'Top right'], ['full', 'Full screen']], pref.reminder, function (v) {
pref.reminder = v;
saveView();
details();
}, 'Prayer reminders');
details();
}
function awake() {
if (document.hidden || !bed.hidden || document.getElementById('addTodo')) return false;
if (window.FirePanel && window.FirePanel.dashboardActive) {
try {
return !!window.FirePanel.dashboardActive();
} catch (e) {
return false;
}
}
return Date.now() - lastInput < 60000;
}
function activePrayer() {
var kind = pref.faith,
now = faithNow(),
minute = now.getUTCHours() * 60 + now.getUTCMinutes(),
day = faithDate(0);
function read(offset) {
if (kind === 'christianity') return {
times: [0, 1, 2].map(function (i) {
var hm = pref['prayer' + i].split(':');
return 60 * Number(hm[0]) + Number(hm[1]);
})
};
var res = faithRead(faithDate(offset));
return res && res.ok ? res.data : null;
}
var a = read(0);
if (!a || !a.times) return null;
var next = null;
if (minute < a.times[0]) {
if (kind !== 'islam' && minute >= Number(pref.reminderMinutes)) return null;
next = a;
a = read(-1);
day = faithDate(-1);
minute += 1440;
if (!a || !a.times) return null;
}
var t = a.times.slice(),
ends = [];
if (kind === 'islam') {
if (t[4] < t[3]) t[4] += 1440;
ends = [a.rise, t[2], a.sunset, t[4]];
if (minute >= t[4]) {
next = next || read(1);
if (!next || !next.times) return null;
var sunriseLimit = 1440 + next.times[0];
ends[4] = pref.ishaEnd === 'fajr' ? sunriseLimit : Math.floor((a.sunset + sunriseLimit) / 2);
}
} else {
ends = t.map(function (start, i) {
return Math.min(start + Number(pref.reminderMinutes), t[i + 1] || 1440 + (next || a).times[0]);
});
}
for (var i = t.length - 1; i >= 0; i--) {
if (minute >= t[i] && minute < ends[i]) {
var name = faithRows[kind][i],
id = kind + '|' + day + '|' + name;
if (lastNotice[id] || (prayerLog[prayerKey(day)] || {})[name]) return null;
return {
id: id,
name: name,
day: day,
start: t[i] % 1440,
end: ends[i] % 1440,
overnight: ends[i] >= 1440 && t[i] < 1440
};
}
}
return null;
}
function hideReminder(seen) {
if (!notice) return;
var n = notice;
notice = null;
clearTimeout(noticeTimer);
clearInterval(n.countdown);
if (n.node.parentNode) n.node.parentNode.removeChild(n.node);
if (seen && !n.preview) {
lastNotice[n.id] = Date.now();
Object.keys(lastNotice).forEach(function (id) {
if (Date.now() - lastNotice[id] > 4 * 86400000) delete lastNotice[id];
});
try {
profileStore.setItem('fire_notice_v1', JSON.stringify(lastNotice));
} catch (e) {}
}
if (n.focus && document.body.contains(n.focus) && n.focus !== document.body) n.focus.focus();
}
function showReminder(n) {
hideReminder(false);
var full = pref.reminder === 'full';
n.mode = full && ['tap', 'button'].indexOf(pref.noticeClose) >= 0 ? pref.noticeClose : 'auto';
var seconds = full && ['10', '30', '45', '60', '120'].indexOf(pref.noticeSeconds) >= 0 ? Number(pref.noticeSeconds) : 45;
var root = add(document.body, 'section', undefined, 'prayer-notice ' + (full ? 'notice-full' : 'notice-popup'));
n.node = root;
n.focus = document.activeElement;
notice = n;
root.setAttribute('role', full ? 'dialog' : 'status');
root.setAttribute('aria-label', 'Prayer reminder');
if (full) root.setAttribute('aria-modal', 'true');
var inner = add(root, 'div', undefined, 'notice-inner');
var intro = add(inner, 'div', undefined, 'notice-intro');
add(intro, 'span').innerHTML = symbol('Faith');
add(intro, 'span', (n.preview ? 'Sample reminder' : pref.faithCity) + ' · ' + shortDate(n.day));
add(inner, 'h2', pref.faith === 'islam' ? 'It’s ' + n.name + ' time' : n.name);
var times = add(inner, 'div', undefined, 'notice-times');
function label(title, time) {
var b = add(times, 'div');
add(b, 'small', title);
add(b, 'b', faithTime(time));
}
label('Starts', n.start);
add(times, 'span', '→');
label((pref.faith === 'islam' && n.name !== 'Isha' ? 'Ends' : 'Reminder ends') + (n.overnight ? ' tomorrow' : ''), n.end);
var actions = add(inner, 'div', undefined, 'notice-actions');
var dismiss = button(actions, n.preview ? 'Close preview' : 'Dismiss', 'notice-close', function () {
hideReminder(true);
});
if (!n.preview) button(actions, 'Mark prayed', 'notice-done', function () {
var key = prayerKey(n.day);
if (!prayerLog[key]) prayerLog[key] = {};
prayerLog[key][n.name] = true;
try {
profileStore.setItem('fire_prayers_v1', JSON.stringify(prayerLog));
} catch (e) {
alert('Saved only until reload. Browser storage is unavailable.');
}
hideReminder(true);
if (tab === 'Faith') renderQuiet();
});
if (full) {
if (n.mode === 'tap') {
root.classList.add('tap-close');
add(inner, 'div', 'Tap anywhere to close', 'notice-how');
root.addEventListener('click', function (e) {
if (notice === n && !actions.contains(e.target)) hideReminder(true);
});
} else if (n.mode === 'auto') {
root.classList.add('auto-close');
var hint = add(inner, 'div', undefined, 'notice-how');
add(hint, 'span').innerHTML = symbol('Timeline');
var counter = add(hint, 'span', 'Closes in ' + seconds + 's'),
left = seconds;
n.countdown = setInterval(function () {
if (notice === n) counter.textContent = 'Closes in ' + Math.max(0, --left) + 's';
}, 1000);
}
dismiss.focus();
root.onkeydown = function (e) {
if (e.key === 'Tab') {
e.preventDefault();
(document.activeElement === dismiss ? actions.lastChild : dismiss).focus();
}
};
}
if (n.mode === 'auto') noticeTimer = setTimeout(function () {
if (notice === n) hideReminder(awake());
}, seconds * 1000);
}
function checkReminder() {
if (notice && notice.preview) {
if (tab !== 'Settings' || !awake()) hideReminder(false);
return;
}
if (pref.reminder === 'off' || !faithRows[pref.faith] || tab === 'Settings' || !awake()) {
hideReminder(false);
return;
}
var next = activePrayer();
if (notice && (!next || notice.id !== next.id)) hideReminder(false);
if (next && !notice) showReminder(next);
}
function queueReminder() {
if (noticeQueue) return;
noticeQueue = setTimeout(function () {
noticeQueue = 0;
checkReminder();
}, 150);
}
function beginReminders() {
function input() {
var inactive = Date.now() - lastInput >= 60000;
lastInput = Date.now();
if (inactive) queueReminder();
}
function resume() {
lastInput = Date.now();
queueReminder();
}
window.fireActivityChanged = function () {
displayStateChanged();
if (!awake()) hideReminder(false);else queueReminder();
};
document.addEventListener('visibilitychange', function () {
if (document.hidden) hideReminder(false);else resume();
});
window.addEventListener('focus', resume);
window.addEventListener('pageshow', resume);
['touchstart', 'pointerdown', 'keydown', 'wheel'].forEach(function (k) {
document.addEventListener(k, input, true);
});
document.addEventListener('keydown', function (e) {
if (notice && e.key === 'Escape') {
e.preventDefault();
if (notice.mode !== 'button') hideReminder(true);
}
});
setInterval(function () {
if (displayPaused || document.hidden || !notice && pref.reminder === 'off') return;
var now = Math.floor(Date.now() / 60000);
if (lastNoticeMinute !== now) {
lastNoticeMinute = now;
checkReminder();
} else if (notice && !awake()) hideReminder(false);
}, 1000);
queueReminder();
}
function enterWeather() {
layer = pref.layer;
radius = pref.radius;
hour = Number(pref.forecast);
city = 'Muscat';
showReadings = pref.values === 'show';
}
function applyPrefs() {
document.body.classList.toggle('bar-icons', pref.barStyle === 'icons');
document.body.classList.toggle('no-date', pref.dateStyle === 'off');
document.body.classList.toggle('icons-only', pref.navStyle === 'icons');
document.body.classList.toggle('compact-agenda', pref.agenda === 'compact');
document.body.classList.toggle('no-dash', pref.marks === 'hide');
document.body.classList.toggle('still', pref.motion === 'off');
document.body.classList.toggle('balanced', pref.layout === 'even');
document.getElementById('battery').style.display = pref.battery === 'show' ? '' : 'none';
}
function headerTime(d) {
if (pref.clock === '24') return localTime(d);
var opt = {
hour: '2-digit',
minute: '2-digit'
};
if (pref.clock === '12') opt.hour12 = true;
return d.toLocaleTimeString([], opt);
}
function button(parent, label, cls, run) {
var b = add(parent, 'button', label, cls);
b.type = 'button';
b.onclick = run;
return b;
}
function segments(parent, options, value, action, label) {
var group = add(parent, 'div', undefined, 'segments');
group.setAttribute('role', 'group');
group.setAttribute('aria-label', label);
options.forEach(function (pair) {
var b = button(group, pair[1], value === pair[0] ? 'chosen' : '', function () {
for (var i = 0; i < group.children.length; i++) {
var s = group.children[i];
s.className = s === b ? 'chosen' : '';
s.setAttribute('aria-pressed', s === b ? 'true' : 'false');
}
action(pair[0]);
});
b.setAttribute('aria-pressed', value === pair[0] ? 'true' : 'false');
});
return group;
}
var scales = [['500', '500 km'], ['5000', '5,000 km']],
layers = [['rain', 'Rain'], ['chance', 'Precip. %'], ['wind', 'Wind'], ['temp', 'Temp']];
var radius = pref.radius,
layer = pref.layer,
hour = 0,
city = 'Muscat',
batches = {},
pending = {},
requestAt = {},
mapStatus = {};
var units = {
chance: '%',
rain: 'mm',
temp: '°',
wind: 'km/h'
};
function temperature(v) {
return v == null ? '—' : Math.round(pref.temp === 'F' ? v * 1.8 + 32 : v) + '°';
}
function speed(v) {
return v == null ? '—' : String(Math.round(v * (pref.wind === 'mph' ? 0.621371 : pref.wind === 'm/s' ? 1 / 3.6 : 1)));
}
function percent(v) {
return v == null ? '—' : Math.round(v) + '%';
}
function amount(v) {
return v == null ? '—' : v > 0 && v < 0.1 ? '<0.1' : String(Math.round(v * 10) / 10);
}
function windFrom(v) {
return v == null ? '' : ['N', 'NE', 'E', 'SE', 'S', 'SW', 'W', 'NW'][Math.round(v / 45) % 8];
}
function condition(d) {
var c = d.code;
if (c == null) return ['Unknown', 'cloud'];
if (c === 0) return ['Clear', d.day ? 'sun' : 'moon'];
if (c === 1 || c === 2) return [c === 1 ? 'Mostly clear' : 'Partly cloudy', d.day ? 'part' : 'night'];
if (c === 3) return ['Overcast', 'cloud'];
if (c === 45 || c === 48) return ['Fog', 'fog'];
if (c >= 95) return ['Thunderstorms', 'storm'];
if (c >= 71 && c <= 77 || c === 85 || c === 86) return ['Snow', 'snow'];
return [c < 60 ? 'Drizzle' : c >= 80 ? 'Showers' : 'Rain', 'rain'];
}
function sky(parent, d, cls) {
var state = condition(d),
kind = state[1],
wrap = add(parent, 'span', undefined, cls || 'sky');
var sun = '<g stroke="var(--sun)" stroke-width="3" stroke-linecap="round"><path d="M32 4v6m0 44v6M4 32h6m44 0h6M12 12l4 4m32 32 4 4M12 52l4-4m32-32 4-4"/><circle fill="var(--sunCore)" cx="32" cy="32" r="15"/></g>';
var moon = '<path d="M40 6a25 25 0 1 0 17 37A24 24 0 0 1 40 6" fill="var(--moon)"/><path d="M50 8v14m-7-7h14" stroke="var(--star)" stroke-width="3" stroke-linecap="round"/>';
var cloud = '<path fill="var(--cloud)" d="M15 49a12 12 0 0 1-1-24 17 17 0 0 1 33-1A12.5 12.5 0 0 1 49 49Z"/><path fill="var(--cloudShade)" d="M7 46q19 0 26-12 9-15 23-7 13 12-4 22H16q-7 0-9-3"/>';
var extra = {
rain: '<path d="M19 49l-4 9m18-9-4 9m18-9-4 9" stroke="var(--rain)" stroke-width="4" stroke-linecap="round"/>',
storm: '<path fill="var(--storm)" d="M30 34 20 51h11l-3 12 16-20H34l5-9Z"/>',
fog: '<path d="M8 49h42M16 57h38" stroke="var(--fog)" stroke-width="4" stroke-linecap="round"/>',
snow: '<g fill="var(--snow)"><circle cx="17" cy="54" r="3"/><circle cx="32" cy="54" r="3"/><circle cx="47" cy="54" r="3"/></g>'
};
var art = kind === 'sun' ? sun : kind === 'moon' ? moon : kind === 'part' || kind === 'night' ? '<g transform="translate(20 0) scale(.67)">' + (kind === 'part' ? sun : moon) + '</g><g transform="translate(0 11) scale(.88)">' + cloud + '</g>' : extra[kind] ? '<g transform="translate(0 -6)">' + cloud + '</g>' + extra[kind] : cloud;
wrap.innerHTML = '<svg aria-hidden="true" viewBox="0 0 64 64">' + art + '</svg>';
wrap.title = state[0];
}
function metric(p, name, value) {
var a = add(p, 'div');
add(a, 'small', name);
add(a, 'strong', value);
return a;
}
function tileLink(c, label, run) {
c.tabIndex = 0;
c.setAttribute('role', 'link');
c.setAttribute('aria-label', label);
c.onclick = function (e) {
if (!e.target.closest('button')) run(e.target);
};
c.onkeydown = function (e) {
if (e.target === c && (e.key === 'Enter' || e.key === ' ')) {
e.preventDefault();
run(c);
}
};
}
function renderWeather(w) {
var d = data.weather || {
state: 'loading'
};
tileLink(w, 'Open Muscat weather', function () {
tab = 'Weather';
enterWeather();
content.scrollTop = 0;
render();
});
var head = add(w, 'div', undefined, 'conditions-title');
add(head, 'strong', 'Muscat');
if (!d.hours) {
add(w, 'div', d.state === 'loading' ? 'Checking weather…' : 'Weather unavailable. Tap Refresh to retry.', 'empty');
return;
}
add(head, 'span', d.state === 'stale' ? 'Cached · ' + d.updated : d.time.slice(11, 16) + ' GST', d.state === 'stale' ? 'cached' : '');
var hero = add(w, 'div', undefined, 'conditions');
sky(hero, d);
var info = add(hero, 'div');
add(info, 'b', temperature(d.temp));
add(info, 'span', condition(d)[0]);
var metrics = add(w, 'div', undefined, 'current-stats');
metric(metrics, 'Humidity', percent(d.humidity));
metric(metrics, 'Wind ' + windFrom(d.direction), speed(d.wind) + ' ' + pref.wind);
metric(metrics, 'Rain · ' + d.interval + ' min', amount(d.rain) + ' mm');
}
function loadMap(force) {
var r = radius,
now = Date.now();
if (pending[r] || !force && requestAt[r] && now - requestAt[r] < (mapStatus[r] === 'ok' ? 300000 : 60000)) return;
requestAt[r] = now;
pending[r] = true;
var xhr = new XMLHttpRequest();
xhr.open('GET', '/api/weather/' + r + (force ? '?refresh=1' : ''));
xhr.timeout = 25000;
function finish(resp) {
pending[r] = false;
if (resp && resp.points && resp.points.length) {
batches[r] = resp;
mapStatus[r] = resp.state;
} else mapStatus[r] = 'error';
if (!displayPaused && !document.hidden && tab === 'Weather' && radius === r) renderQuiet();
}
xhr.onload = function () {
var d;
try {
d = JSON.parse(xhr.responseText);
} catch (e) {}
finish(d);
};
xhr.onerror = xhr.ontimeout = function () {
finish(null);
};
xhr.send();
}
function frame(p) {
return hour === 0 ? p : p.hours[hour - 1];
}
function ink(d) {
var v = d[layer];
if (v == null) return palette.wxUnknown;
if (layer === 'chance') return v >= 60 ? palette.wxHeavy : v >= 20 ? palette.wxRain : palette.wxDry;
if (layer === 'wind') return v >= 40 ? palette.wxGale : v >= 20 ? palette.wxBreeze : palette.wxCalm;
if (layer === 'temp') return v >= 35 ? palette.wxHot : v >= 23 ? palette.wxWarm : palette.wxCold;
return v >= 2 ? palette.wxHeavy : v > 0 ? palette.wxRain : palette.wxDry;
}
function reading(d) {
return layer === 'chance' ? percent(d.chance) : layer === 'temp' ? temperature(d.temp) : layer === 'wind' ? speed(d.wind) : amount(d.rain);
}
function paintValue(p, d) {
if (layer === 'wind' && d.direction != null && d.wind > 0) {
var a = add(p, 'span', '↑', 'arrow');
a.style.transform = 'rotate(' + (d.direction + 180) + 'deg)';
a.title = 'From ' + windFrom(d.direction);
}
add(p, 'b', reading(d));
p.style.color = ink(d);
}
function chooseCity(p) {
city = p.name;
renderQuiet();
}
var showReadings = false;
''' + FIELD_JS + r'''
var mapScaleStops = {
temp: [-10, 5, 15, 23, 29, 36, 44],
wind: [0, 8, 15, 23, 35, 50, 75],
chance: [0, 10, 25, 40, 60, 80, 100],
rain: [0, .1, .3, .8, 2, 5, 10]
};
function mapScale(key) {
var stops = mapScaleStops[key];
return {
stops: stops,
colors: stops.map(function (_, i) {
return rgbParts(palette[key + 'Stop' + i]);
})
};
}
// Hold only the latest screen's raster. City selection and label changes reuse it.
var mapWorker = null,
workerFailed = false,
lastRaster = null,
paintId = 0;
function releaseMap() {
paintId++;
lastRaster = null;
if (mapWorker) {
mapWorker.terminate();
mapWorker = null;
}
}
function renderField(job, put) {
var id = ++paintId;
function fallback() {
if (id !== paintId) return;
workerFailed = true;
if (mapWorker) {
mapWorker.terminate();
mapWorker = null;
}
put(fieldPixels(job));
}
if (!workerFailed && window.Worker) {
try {
if (!mapWorker) mapWorker = new Worker('/weather-worker.js');
mapWorker.onmessage = function (e) {
if (e.data.id === paintId && id === paintId) put(e.data.pixels);
};
mapWorker.onerror = function (e) {
e.preventDefault();
fallback();
};
mapWorker.postMessage({
id: id,
job: job
});
return;
} catch (error) {
fallback();
return;
}
}
fallback();
}
function fieldMap(area, points) {
var canvas = add(area, 'canvas', undefined, 'field-map'),
ctx = canvas.getContext('2d');
var batch = batches[radius],
scaleData = mapScale(layer);
var values = points.concat((batch || {}).samples || []).map(function (p) {
var d = frame(p),
angle = (d.direction + 180) * Math.PI / 180;
return {
x: p.x / radius,
y: p.y / radius,
v: d[layer],
u: d.wind * Math.sin(angle),
w: -d.wind * Math.cos(angle)
};
}).filter(function (s) {
return s.v != null;
});
var key = [radius, layer, hour, pref.intensity, document.documentElement.getAttribute('data-theme')].join('/');
var wind = layer === 'temp' ? null : add(area, 'canvas', undefined, 'flow-map');
var oldWidth = 0,
oldHeight = 0;
function draw() {
var width = area.clientWidth,
height = area.clientHeight;
if (!width || !height || !values.length || width === oldWidth && height === oldHeight) return;
oldWidth = width;
oldHeight = height;
var scale = Math.min(width, height) / 2.208;
var size = 120;
canvas.width = canvas.height = size;
canvas.style.width = canvas.style.height = 2 * scale + 'px';
function put(pixels) {
if (!document.body.contains(area)) return;
var img = ctx.createImageData(size, size);
img.data.set(pixels);
ctx.putImageData(img, 0, 0);
lastRaster = {
batch: batch,
key: key,
pixels: pixels
};
}
if (lastRaster && lastRaster.key === key && lastRaster.batch === batch) put(lastRaster.pixels);else renderField({
size: size,
layer: layer,
values: values,
scale: scaleData,
intensity: pref.intensity === 'soft' ? .65 : pref.intensity === 'bold' ? 1.28 : 1
}, put);
if (!wind) return;
wind.width = width;
wind.height = height;
var g = wind.getContext('2d');
if (layer === 'wind') {
g.lineCap = 'round';
var windRGB = rgbParts(palette.windLine).join(',');
var lineCount = Math.min(180, Math.floor(scale * .77));
for (var j = 0; j < lineCount; j++) {
var a = 2.399963 * j,
m = .96 * Math.sqrt((j + .5) / lineCount),
px = m * Math.cos(a),
py = m * Math.sin(a);
var f = sampleAt(values, px, py, true);
if (f.v < 1 || f.dist > .52) continue;
var len = 8 + Math.min(26, f.v * .8),
steps = 7;
for (var k = 0; k < steps; k++) {
f = sampleAt(values, px, py, true);
var dir = Math.atan2(f.w, f.u);
var xx = width / 2 + px * scale,
yy = height / 2 + py * scale;
px += Math.cos(dir) * len / steps / scale;
py += Math.sin(dir) * len / steps / scale;
if (px * px + py * py > 1) break;
g.strokeStyle = 'rgba(' + windRGB + ',' + (.13 + .107 * k) + ')';
g.lineWidth = .65 + k * .15;
g.beginPath();
g.moveTo(xx, yy);
g.lineTo(width / 2 + px * scale, height / 2 + py * scale);
g.stroke();
if (k === steps - 1) {
g.beginPath();
g.arc(width / 2 + px * scale, height / 2 + py * scale, 1.5, 0, Math.PI * 2);
g.fillStyle = palette.windTip;
g.fill();
}
}
}
}
if (layer === 'rain' || layer === 'chance') {
var placed = [];
values.slice().sort(function (a, b) {
return b.v - a.v;
}).forEach(function (v) {
if (v.v < (layer === 'chance' ? 30 : .05)) return;
var x = width / 2 + v.x * scale,
y = height / 2 + v.y * scale;
if (placed.some(function (a) {
return Math.abs(a[0] - x) < 42 && Math.abs(a[1] - y) < 36;
})) return;
placed.push([x, y]);
g.save();
g.translate(x, y - 9);
g.fillStyle = palette.rainCloud;
g.shadowColor = palette.mapShadow;
g.shadowBlur = 4;
g.beginPath();
g.arc(-6, -4, 4, 0, Math.PI * 2);
g.arc(0, -7, 6, 0, Math.PI * 2);
g.arc(6, -4, 4, 0, Math.PI * 2);
g.fill();
g.lineWidth = 2;
g.strokeStyle = palette.rainDrop;
g.lineCap = 'round';
for (var n = -5; n <= 6; n += 5) {
g.beginPath();
g.moveTo(n, 2);
g.lineTo(n - 2, 6);
g.stroke();
}
g.restore();
});
}
}
return draw;
}
function renderMap(parent, points) {
var area = add(parent, 'div', undefined, 'atlas');
requestOutline(radius);
var paths = geography[radius] || ['', ''];
area.innerHTML = '<svg class="basemap" preserveAspectRatio="xMidYMid meet" viewBox="-552 -552 1104 1104" aria-hidden="true">' + '<path data-base="land" fill="var(--mapLand)" fill-rule="evenodd" stroke="var(--mapCoast)" stroke-width="1.8" d="' + paths[0] + '"/><path data-base="border" fill="none" stroke="var(--mapBorder)" stroke-width="1.6" d="' + paths[1] + '"/>' + '<g fill="none" stroke="var(--mapRadius)"><circle r="500" stroke-width="2.4" stroke-opacity=".62"/><circle r="250" stroke-width="2" stroke-opacity=".42" stroke-dasharray="8 10"/><path d="M0 -500V500M-500 0H500" stroke-width="1.5" opacity=".32" stroke-dasharray="5 9"/></g></svg>';
var paint = fieldMap(area, points);
var compass = add(area, 'div', 'N', 'compass');
add(compass, 'span', '▲');
add(area, 'div', radius === '500' ? '250 / 500 km' : '2,500 / 5,000 km', 'map-scale');
var ordered = points.slice().sort(function (a, b) {
return a.name === city ? -1 : b.name === city ? 1 : a.km - b.km;
});
var markers = ordered.map(function (p) {
var d = frame(p),
picked = p.name === city;
var pin = button(area, undefined, 'pin' + (picked ? ' picked' : ''), function () {
chooseCity(p);
});
pin.setAttribute('aria-label', p.name + ' ' + reading(d) + ' ' + (layer === 'chance' ? '' : layer === 'temp' ? pref.temp : units[layer]));
pin.setAttribute('aria-pressed', String(picked));
pin.style.setProperty('--ink', ink(d));
var line = add(pin, 'i'),
label = add(pin, 'span', undefined, 'map-label');
add(label, 'span', p.name, 'map-name');
paintValue(label, d);
return {
p: p,
pin: pin,
label: label,
line: line
};
});
// Fit labels around their projected city dots without moving the dots.
function arrange() {
if (displayPaused || document.hidden || !area.parentNode || !document.body.contains(area)) return;
paint();
var w = area.clientWidth,
h = area.clientHeight,
scale = Math.min(w, h) / 2.208 / Number(radius);
// Measure labels in one layout pass before writing any marker positions.
var sizes = markers.map(function (m) {
return [m.label.offsetWidth, m.label.offsetHeight];
});
var boxes = [],
dots = markers.map(function (m) {
return [w / 2 + scale * m.p.x, h / 2 + scale * m.p.y];
});
markers.forEach(function (m, i) {
var x = dots[i][0],
y = dots[i][1],
dx,
dy,
hit,
l,
t;
if (!showReadings && m.p.name !== city) {
m.pin.style.left = x + 'px';
m.pin.style.top = y + 'px';
m.label.style.visibility = m.line.style.visibility = 'hidden';
return;
}
m.pin.style.left = x + 'px';
m.pin.style.top = y + 'px';
var width = sizes[i][0],
height = sizes[i][1];
var side = x > w / 2 ? 1 : -1;
var tests = [[side, 0], [-side, 0], [0, -1], [0, 1], [side, -1], [side, 1], [-side, -1], [-side, 1]];
for (var j = 0; j < 24; j++) {
var v = tests[j % 8],
pad = 8 + Math.floor(j / 8) * 18;
dx = v[0] * (width / 2 + pad);
dy = v[1] * (height / 2 + pad);
l = x + dx - width / 2;
t = y + dy - height / 2;
hit = l < 3 || t < 3 || l + width > w - 3 || t + height > h - 3 || l < 76 && t + height > h - 20 || boxes.some(function (b) {
return l < b[2] + 3 && l + width > b[0] - 3 && t < b[3] + 3 && t + height > b[1] - 3;
}) || dots.some(function (b) {
return b[0] > l - 6 && b[0] < l + width + 6 && b[1] > t - 6 && b[1] < t + height + 6;
});
if (!hit && j >= 8 && i > 0) {
hit = boxes.some(function (b) {
for (var step = 1; step < 8; step++) {
var mx = x + dx * step / 8,
my = y + dy * step / 8;
if (mx > b[0] && mx < b[2] && my > b[1] && my < b[3]) return true;
}
return false;
});
}
if (!hit) break;
}
m.label.style.visibility = m.line.style.visibility = hit ? 'hidden' : 'visible';
if (!hit) {
boxes.push([l, t, l + width, t + height]);
m.label.style.left = l - x + 'px';
m.label.style.top = t - y + 'px';
m.line.style.width = Math.sqrt(dx * dx + dy * dy) + 'px';
m.line.style.transform = 'rotate(' + Math.atan2(dy, dx) + 'rad)';
}
});
}
requestAnimationFrame(arrange);
relayout = arrange;
}
var relayout;
window.addEventListener('resize', function () {
if (tab === 'Weather' && relayout) requestAnimationFrame(relayout);
});
function renderDetail(side, p, points) {
var d = frame(p),
head = add(side, 'div', undefined, 'wx-head');
var name = add(head, 'div');
add(name, 'strong', p.name);
add(name, 'small', p.km ? p.km.toLocaleString('en-US') + ' km from Muscat' : 'Map centre');
sky(head, d);
add(head, 'b', temperature(d.temp), 'detail-temp');
var conditionText = condition(d)[0] + ' · ' + percent(d.humidity) + ' humidity';
add(side, 'div', conditionText, 'wx-description');
var stats = add(side, 'div', undefined, 'detail-stats');
metric(stats, 'Rain · ' + (hour ? '1 h' : p.interval + ' min'), amount(d.rain) + ' mm');
metric(stats, hour ? 'Precip. chance' : 'Precip. by ' + p.hours[0].time.slice(11, 16), percent(hour ? d.chance : p.hours[0].chance));
metric(stats, 'Wind ' + windFrom(d.direction), speed(d.wind) + ' ' + pref.wind);
metric(stats, 'Gusts', speed(d.gust) + ' ' + pref.wind);
var chances = p.hours.filter(function (h) {
return h.chance != null;
});
if (chances.length) {
var peak = chances.reduce(function (a, b) {
return b.chance > a.chance ? b : a;
});
add(side, 'div', '12 h peak precip. ' + percent(peak.chance) + (peak.chance ? ' at ' + peak.time.slice(11, 16) : ''), 'peak');
}
var sorted = points.slice().sort(function (a, b) {
var av = frame(a)[layer],
bv = frame(b)[layer];
return (bv == null ? -Infinity : bv) - (av == null ? -Infinity : av) || a.km - b.km;
});
var cap = add(side, 'div', 'Locations · ' + points.length, 'wx-caption');
add(cap, 'span', layer === 'temp' ? '°' + pref.temp : units[layer]);
var list = add(side, 'div', undefined, 'place-list');
sorted.forEach(function (place) {
var b = button(list, undefined, 'place' + (place.name === city ? ' selected' : ''), function () {
chooseCity(place);
});
add(b, 'span', place.name);
var num = add(b, 'span');
paintValue(num, frame(place));
});
}
function renderAtlas() {
if (layer === 'chance' && !hour) hour = 1;
loadMap(false);
units.wind = pref.wind;
var page = add(content, 'section', undefined, 'weather-page');
var bar = add(page, 'div', undefined, 'wx-toolbar');
var labels = button(bar, 'Values', 'values-button', function () {
showReadings = !showReadings;
renderQuiet();
});
labels.setAttribute('aria-pressed', String(showReadings));
segments(bar, layers.filter(function (x) {
return x[0] === pref.layer;
}).concat(layers.filter(function (x) {
return x[0] !== pref.layer;
})), layer, function (k) {
layer = k;
renderQuiet();
}, 'Weather layer');
segments(bar, scales, radius, function (k) {
radius = k;
city = 'Muscat';
render();
}, 'Radius around Muscat');
var body = add(page, 'div', undefined, 'wx-body'),
left = card(body, null, 'map-card'),
side = card(body, null, 'location-card');
var batch = batches[radius],
points = batch ? batch.points : [],
main = points[0],
state = mapStatus[radius];
if (!points.length) {
renderMap(left, []);
var blank = add(left, 'div', undefined, 'map-blank');
add(blank, 'b', pending[radius] ? 'Loading regional forecasts…' : 'Regional weather unavailable');
if (!pending[radius]) button(blank, 'Try again', 'btn small', function () {
loadMap(true);
render();
});
var home = data.weather;
if (home && home.hours) {
if (home.state === 'stale') add(side, 'div', 'Cached · ' + home.updated, 'stamp cached');
renderDetail(side, home, [home]);
} else add(side, 'p', 'Waiting for Muscat weather…', 'note');
} else {
var selected = points.filter(function (p) {
return p.name === city;
})[0] || main;
var legend = add(left, 'div', undefined, 'legend');
var unit = layer === 'chance' ? 'Precipitation · 1 h' : layer === 'rain' ? 'Rain · mm / ' + (hour ? '1 h' : main.interval + ' min') : layer === 'wind' ? 'Wind · ' + pref.wind : 'Temperature · °' + pref.temp;
add(legend, 'b', unit);
var limits = [mapScaleStops[layer][0], mapScaleStops[layer][6]];
function scaleLabel(v) {
return layer === 'temp' ? temperature(v) : layer === 'wind' ? speed(v) : v + (layer === 'chance' ? '%' : '');
}
add(legend, 'span', scaleLabel(limits[0]));
var ramp = add(legend, 'i', undefined, 'ramp'),
colors = [];
var legendScale = mapScale(layer);
for (var index = 0; index <= 20; index++) {
var v = limits[0] + (limits[1] - limits[0]) * index / 20;
colors.push('rgb(' + scaleRGB(legendScale, v).map(Math.round).join(',') + ')');
}
ramp.style.background = 'linear-gradient(90deg,' + colors.join(',') + ')';
add(legend, 'span', scaleLabel(limits[1]));
renderMap(left, points);
var hours = add(left, 'div', undefined, 'time-strip');
[0, 1, 3, 6, 12].forEach(function (n) {
var h = n ? main.hours[n - 1] : main;
var b = button(hours, undefined, n === hour ? 'chosen' : '', function () {
hour = n;
renderQuiet();
});
b.disabled = layer === 'chance' && !n;
add(b, 'b', n ? h.time.slice(11, 16) : state === 'ok' ? 'Now' : 'Cached');
if (n) {
var target = selected.hours[n - 1],
read = add(b, 'small', undefined, 'hour-read');
sky(read, target, 'tiny-sky');
add(read, 'span', temperature(target.temp));
} else add(b, 'small', h.time.slice(11, 16));
b.setAttribute('aria-pressed', String(n === hour));
});
renderDetail(side, selected, points);
}
var foot = add(page, 'div', undefined, 'wx-foot');
var status = pending[radius] ? 'Updating…' : batch ? (state === 'ok' ? '' : 'Cached · ') + batch.updated + ' GST' : 'Offline';
add(foot, 'span', status, state !== 'ok' ? 'cached' : '');
if (main && hour) add(foot, 'span', (frame(main).time.slice(0, 10) === main.time.slice(0, 10) ? 'Forecast' : 'Next day') + ' · ' + frame(main).time.slice(11, 16) + ' GST');
var credit = add(foot, 'span', 'Interpolated estimates · ');
var link = add(credit, 'a', 'Open-Meteo');
link.href = 'https://open-meteo.com/';
link.target = '_blank';
link.rel = 'noopener noreferrer';
add(credit, 'span', ' · Natural Earth');
}
// Simplified Natural Earth 1:50m outlines, projected and clipped offline.
var geography = {},
outlineLoading = {};
function requestOutline(r) {
if (geography[r] || outlineLoading[r]) return;
outlineLoading[r] = true;
var xhr = new XMLHttpRequest();
xhr.open('GET', '/api/outline/' + r);
xhr.timeout = 12000;
xhr.onloadend = function () {
outlineLoading[r] = false;
if (xhr.status !== 200) return;
try {
geography[r] = JSON.parse(xhr.responseText);
} catch (e) {
return;
}
if (tab === 'Weather' && radius === r) {
var lines = document.querySelectorAll('.basemap path[data-base]');
for (var i = 0; i < lines.length; i++) lines[i].setAttribute('d', geography[r][i]);
}
};
xhr.send();
}
function updateProgress() {
var d = new Date(),
ds = new Date(d.getFullYear(), d.getMonth(), d.getDate()),
de = new Date(d.getFullYear(), d.getMonth(), d.getDate() + 1),
ms = new Date(d.getFullYear(), d.getMonth(), 1),
me = new Date(d.getFullYear(), d.getMonth() + 1, 1),
ys = new Date(d.getFullYear(), 0, 1),
ye = new Date(d.getFullYear() + 1, 0, 1);
[['day', (d - ds) / (de - ds) * 100], ['month', (d - ms) / (me - ms) * 100]].forEach(function (v) {
var id = v[0],
p = v[1],
arc = document.getElementById(id + 'Arc');
if (!arc) return;
arc.setAttribute('stroke-dasharray', 2 * Math.PI * 48 * p / 100 + ' ' + 2 * Math.PI * 48);
document.getElementById(id + 'Pct').textContent = p.toFixed(1) + '%';
document.getElementById(id + 'Left').textContent = (100 - p).toFixed(1) + '% left';
});
var yf = document.getElementById('yearFill');
if (yf) {
var y = (d - ys) / (ye - ys) * 100;
yf.style.width = y + '%';
document.getElementById('yearCheck').style.left = y + '%';
document.getElementById('yearPct').textContent = d.getFullYear() + ' · ' + y.toFixed(1) + '% elapsed';
document.getElementById('yearLeft').textContent = (100 - y).toFixed(1) + '% left';
document.getElementById('yearEnd').textContent = '1 Jan ' + (d.getFullYear() + 1);
}
var n = document.querySelector('.current-line');
if (n) n.style.left = (d - ds) / (de - ds) * 100 + '%';
}
var habitState = {
start: '',
marks: {},
hijri: false
},
habitBusy = false,
trackerDirty = false;
var calendarMonth = new Date();
calendarMonth = new Date(calendarMonth.getFullYear(), calendarMonth.getMonth(), 1);
var selectedDay = '',
monthViews = {},
monthPending = {},
monthGeneration = 0;
function monthKey(d) {
return dateKey(d).slice(0, 7);
}
function parseDay(s) {
var p = s.split('-');
return new Date(+p[0], +p[1] - 1, +p[2]);
}
function monthDays(d) {
return new Date(d.getFullYear(), d.getMonth() + 1, 0).getDate();
}
function weekCount(d) {
return Math.ceil((d.getDay() + monthDays(d)) / 7);
}
function dayStatus(key) {
var explicit = (habitState.marks || {})[key];
if (explicit) return explicit;
return key && habitState.start && key >= habitState.start && key <= dateKey(new Date()) ? 'blue' : '';
}
function hijriText(d, full) {
// Civil/tabular Islamic calendar, independent of network and WebView Intl support.
var jd = Math.floor(Date.UTC(d.getFullYear(), d.getMonth(), d.getDate()) / 86400000) + 2440587.5;
var epoch = 1948439.5,
year = Math.floor((30 * (jd - epoch) + 10646) / 10631);
function first(y, m) {
return 1 + Math.ceil(29.5 * (m - 1)) + (y - 1) * 354 + Math.floor((3 + 11 * y) / 30) + epoch - 1;
}
var m = Math.max(1, Math.min(12, Math.ceil((jd - 29 - first(year, 1)) / 29.5) + 1));
var day = Math.floor(jd - first(year, m) + 1);
var names = ['Muh', 'Saf', 'Rab I', 'Rab II', 'Jum I', 'Jum II', 'Raj', 'Sha', 'Ram', 'Shaw', 'Dhu Q', 'Dhu H'];
if (full) names = ['Muharram', 'Safar', 'Rabi I', 'Rabi II', 'Jumada I', 'Jumada II', 'Rajab', 'Sha’ban', 'Ramadan', 'Shawwal', 'Dhu’l-Qidah', 'Dhu’l-Hijjah'];
return day + ' ' + names[m - 1] + (full ? ' ' + year + ' AH' : '');
}
function renderMini(mini) {
var h = add(mini, 'div', undefined, 'mini-head');
var prev = add(h, 'button', '‹', 'btn small');
prev.setAttribute('aria-label', 'Previous mini calendar month');
var title = add(h, 'h2');
var next = add(h, 'button', '›', 'btn small');
next.setAttribute('aria-label', 'Next mini calendar month');
var mg = add(mini, 'div', undefined, 'mini-grid');
function draw() {
clear(mg);
title.textContent = miniMonth.toLocaleDateString('en-GB', {
month: 'long',
year: 'numeric'
});
['S', 'M', 'T', 'W', 'T', 'F', 'S'].forEach(function (w) {
add(mg, 'div', w, 'mini-weekday');
});
var now = dateKey(new Date()),
weeks = weekCount(miniMonth);
mg.style.gridTemplateRows = 'repeat(' + (weeks + 1) + ',minmax(0,1fr))';
for (var j = 0; j < weeks * 7; j++) {
var d = new Date(miniMonth.getFullYear(), miniMonth.getMonth(), j - miniMonth.getDay() + 1),
out = d.getMonth() !== miniMonth.getMonth(),
key = dateKey(d),
current = key === now;
var cell = add(mg, 'div', undefined, 'mini-day' + (out ? ' out' : current ? ' current' : key < now ? ' elapsed' : ''));
if (!out) {
cell.dataset.key = key;
var mark = dayStatus(key);
if (mark) add(cell, 'i', undefined, 'day-dash ' + mark);
}
add(cell, 'span', String(d.getDate()));
}
}
prev.onclick = function () {
miniMonth.setMonth(miniMonth.getMonth() - 1);
draw();
};
next.onclick = function () {
miniMonth.setMonth(miniMonth.getMonth() + 1);
draw();
};
draw();
tileLink(mini, 'Open calendar', function (node) {
calendarMonth = new Date(miniMonth);
var day = node.closest('.mini-day');
selectedDay = day && day.dataset.key || '';
calendarView = 'Month';
tab = 'Calendar';
content.scrollTop = 0;
render();
});
}
function todoPost(payload, done) {
var x = new XMLHttpRequest();
x.open('POST', '/api/todo');
x.timeout = 45000;
x.setRequestHeader('Content-Type', 'application/json');
function fail() {
done({
ok: false,
error: payload.action === 'add' ? 'Check Microsoft To Do before retrying. The task may have been saved.' : 'Could not reach the dashboard. Try again.'
});
}
x.onerror = x.ontimeout = fail;
x.onload = function () {
var result;
try {
result = JSON.parse(x.responseText);
} catch (e) {
fail();
return;
}
done(result);
};
x.send(JSON.stringify(payload));
}
function todoSetup(parent) {
var box = add(parent, 'section', undefined, 'todo-setup');
var body = add(box, 'div'),
msg = add(box, 'div', '', 'note');
msg.setAttribute('role', 'status');
var generation = 0,
timer,
session = settingsToken;
function active() {
return document.body.contains(box) && settingsUnlocked && settingsToken === session;
}
function send(action, args, callback) {
if (!active()) return;
var rev = ++generation;
clearTimeout(timer);
args.action = action;
args.token = session;
msg.textContent = action === 'poll' ? 'Waiting for Microsoft…' : 'Checking…';
msg.className = 'note';
todoPost(args, function (r) {
if (!active() || rev !== generation) return;
msg.textContent = '';
if (!r.ok) {
msg.className = 'error';
msg.textContent = r.error || 'Could not connect.';
if (action === 'poll') {
clear(body);
button(body, 'Back', 'btn small', function () {
send('status', {}, display);
});
}
return;
}
callback(r);
});
}
function display(r) {
clear(body);
if (!r.connected) {
var form = add(body, 'div', undefined, 'todo-form');
var client = field(form, 'Application (client) ID', 'text', 'todoClient', 'Microsoft app ID');
var connect = button(form, 'Connect', 'btn primary', function () {
if (!client.value.trim()) {
client.focus();
msg.textContent = 'Enter your app ID. See the setup steps below.';
return;
}
send('start', {
client: client.value.trim(),
tenant: tenant.value.trim()
}, showCode);
});
var help = add(body, 'details', undefined, 'todo-help');
add(help, 'summary', 'One-time Microsoft setup');
var steps = add(help, 'ol');
add(steps, 'li', 'On your PC, open entra.microsoft.com → App registrations → New registration. Use a name you recognise, such as Fire Dashboard.');
add(steps, 'li', 'Choose accounts in any organizational directory and personal Microsoft accounts. Leave Redirect URI blank and register.');
add(steps, 'li', 'Under Authentication, turn on Allow public client flows and save.');
add(steps, 'li', 'Under API permissions, add Microsoft Graph → Delegated permissions → Tasks.ReadWrite. You may need approval from your organisation.');
add(steps, 'li', 'Copy the Application (client) ID from Overview. Enter it above and tap Connect. No client secret is needed.');
var tenant = field(help, 'Optional directory ID for single-tenant apps', 'text', 'todoTenant', 'Blank for common, or consumers for personal only');
add(help, 'p', 'This dashboard requests task access and offline access. A refresh token stays in the private Termux folder. Anyone who can use Home can add tasks to your selected list.', 'note');
return;
}
var line = add(body, 'div', undefined, 'todo-connected');
add(line, 'span', 'Connected', 'success');
button(line, 'Disconnect', 'btn small', function () {
var b = this;
if (b.textContent === 'Disconnect') {
b.textContent = 'Confirm disconnect';
return;
}
send('disconnect', {}, function (s) {
delete data.todo;
display(s);
sync(true);
});
});
var row = add(body, 'div', undefined, 'todo-form');
if (r.lists && r.lists.length) {
var sel = add(row, 'select');
sel.setAttribute('aria-label', 'Daily Microsoft To Do list');
if (!r.lists.some(function (l) {
return l.id === r.selected;
})) {
var empty = add(sel, 'option', 'Choose a list');
empty.value = '';
empty.disabled = true;
empty.selected = true;
}
r.lists.forEach(function (l) {
var o = add(sel, 'option', l.name);
o.value = l.id;
o.selected = l.id === r.selected;
});
sel.onchange = function () {
send('select', {
list: sel.value
}, function (s) {
display(s);
sync(true);
setTimeout(function () {
sync(false);
}, 1800);
});
};
} else add(row, 'b', r.name || 'Select a list');
button(row, 'Refresh lists', 'btn small', function () {
send('lists', {}, display);
});
add(body, 'p', 'Open tasks due today appear on Home alongside Trello. Tap + on Home to add a task to this list.', 'note');
}
function showCode(r) {
clear(body);
add(body, 'p', 'On your phone or PC, go to microsoft.com/devicelogin and enter this code. Approve only the app you registered.', 'note');
add(body, 'div', r.code, 'todo-code');
button(body, 'Cancel', 'btn small', function () {
send('cancel', {}, display);
});
function again(info) {
if (info.connected) {
display(info);
sync(true);
setTimeout(function () {
sync(false);
}, 1800);
return;
}
timer = setTimeout(function () {
send('poll', {}, again);
}, Math.max(5, info.delay || 5) * 1000);
}
again(r);
}
send('status', {}, display);
}
function taskDialog(list) {
if (document.getElementById('addTodo')) return;
var modal = add(document.body, 'div', undefined, 'todo-overlay');
modal.id = 'addTodo';
var pane = card(modal, 'Add a task', 'todo-dialog');
pane.setAttribute('role', 'dialog');
pane.setAttribute('aria-modal', 'true');
pane.setAttribute('aria-label', 'Add a task');
add(pane, 'div', 'Microsoft To Do · ' + list + ' · Due today', 'note');
var form = add(pane, 'form'),
entry = field(form, 'Task name', 'text', 'newTodo', 'What needs doing?');
entry.maxLength = 255;
entry.required = true;
var msg = add(form, 'div', '', 'note');
msg.setAttribute('role', 'status');
var row = add(form, 'div', undefined, 'todo-actions');
function close() {
if (!submit.disabled && modal.parentNode) modal.parentNode.removeChild(modal);
}
var cancel = button(row, 'Cancel', 'btn', close);
var submit = add(row, 'button', 'Add task', 'btn primary');
submit.type = 'submit';
form.onsubmit = function (e) {
e.preventDefault();
if (submit.disabled || !entry.value.trim()) return;
submit.disabled = cancel.disabled = entry.disabled = true;
submit.textContent = 'Adding…';
todoPost({
action: 'add',
title: entry.value.trim(),
name: list,
date: dateKey(new Date())
}, function (r) {
submit.disabled = cancel.disabled = entry.disabled = false;
submit.textContent = 'Add task';
if (!r.ok) {
msg.textContent = r.error;
msg.className = 'error';
return;
}
data.todo = r.todo;
close();
if (tab === 'Home') renderQuiet();
var panel = document.querySelector('.home-tasks');
if (panel) panel.scrollTop = 0;
});
};
modal.onkeydown = function (e) {
if (e.key === 'Escape') close();
};
modal.onclick = function (e) {
if (e.target === modal) close();
};
entry.focus();
}
function taskSources(parent) {
add(parent, 'h3', 'Today’s tasks', 'subhead');
option(parent, 'Task sources', 'taskSource', [['both', 'Both'], ['ms', 'Microsoft'], ['google', 'Google Tasks']]);
option(parent, 'Trello cards', 'trelloToday', [['show', 'Show'], ['hide', 'Hide']]);
add(parent, 'p', 'Only dated tasks appear here. Google Calendar events stay in Schedule and the calendar. Google Tasks check-offs are local.', 'note');
}
function calendarFeeds(parent) {
var list = add(parent, 'div'),
inputs = add(parent, 'div', undefined, 'feed-inputs');
var name = field(inputs, 'Calendar name', 'text', 'feedName', 'School or family');
var url = field(inputs, 'Secret iCal address', 'password', 'feedUrl', 'https://calendar.google.com/…ics');
var msg = add(parent, 'p', '', 'note');
var connect = button(parent, 'Connect calendar', 'btn primary', function () {
send({
action: 'add',
address: url.value.trim(),
name: name.value.trim()
});
});
function send(req) {
req.token = settingsToken;
connect.disabled = true;
saveJson('/api/calendars', req, function (r) {
connect.disabled = false;
if (!r.ok) {
msg.textContent = r.error || 'Could not load calendars.';
return;
}
clear(list);
r.calendars.forEach(function (x) {
var line = add(list, 'div', undefined, 'option');
add(line, 'strong', x.name);
button(line, 'Remove', 'btn small', function () {
if (confirm('Disconnect ' + x.name + ' from this dashboard?')) send({
action: 'remove',
id: x.id
});
});
});
msg.textContent = r.calendars.length + ' of 10 connected · Use the secret iCal address from each Google Calendar’s integration settings.';
if (req.action !== 'list') {
if (req.action === 'add') {
url.value = '';
name.value = '';
}
monthGeneration++;
monthViews = {};
monthPending = {};
delete data.calendar;
sync(true);
}
});
}
send({
action: 'list'
});
}
function googleTasks(parent) {
var info = add(parent,'div');
function load() {
saveJson('/api/google', {
token: settingsToken,
action: 'status'
}, function (r) {
clear(info);
if (!r.ok) {
add(info, 'p', 'Unlock Settings again to continue.', 'note');
return;
}
if (r.connected) {
add(info, 'p', 'Connected · Open tasks with due dates appear automatically. Check-offs are local.', 'success');
button(info, 'Disconnect Google Tasks', 'btn', function () {
if (confirm('Remove Google Tasks access from this dashboard?')) saveJson('/api/google', {
token: settingsToken,
action: 'disconnect'
}, function (r) {
if (r.ok) {
load();
sync(true);
}
});
});
return;
}
add(info, 'p', 'For tasks created with the Task option in Google Calendar, enable the Google Tasks API in Google Cloud. Create a Web application OAuth client. Register this exact redirect URI.', 'note');
add(info, 'code', 'http://127.0.0.1:' + (location.port || '8080') + '/google/callback');
var client = field(info, 'Client ID', 'text', 'googleClient', '…apps.googleusercontent.com');
var secret = field(info, 'Client secret', 'password', 'googleSecret', 'Saved on this device only');
var status = add(info, 'div', undefined, 'note');
button(info, 'Prepare Google sign-in', 'btn', function () {
saveJson('/api/google', {
token: settingsToken,
action: 'start',
client: client.value,
secret: secret.value
}, function (res) {
if (!res.ok) {
status.textContent = res.error || 'Unable to start sign-in.';
return;
}
secret.value = '';
status.textContent = 'Open this one-time address in Silk on this tablet before Settings locks. After signing in, return and check the connection.';
var address = add(status, 'code', res.url);
button(status, 'Copy address', 'btn small', function () {
if (navigator.clipboard) navigator.clipboard.writeText(res.url).then(function () {
address.textContent = 'Copied · ' + res.url;
}, function () {
address.textContent = res.url;
});
});
button(status, 'Check connection', 'btn small', load);
});
});
});
}
load();
}
function renderTasks(panel) {
var t = data.todo || {},
ms = pref.taskSource !== 'google',
google = pref.taskSource !== 'ms',
today = dateKey(new Date()),
items = [];
function info(text) {
add(panel, 'div', text, 'note');
}
if (ms && t.state && t.state !== 'unconfigured') {
var h = panel.querySelector('h2');
h.classList.add('task-heading');
if (t.name) button(h, '+', 'task-plus', function () {
taskDialog(t.name);
}).setAttribute('aria-label', 'Add Microsoft To Do task');
if (t.state === 'loading') info('Checking To Do…');
if (t.message) info(t.message);
(t.tasks || []).forEach(function (v) {
if (v.date === today) items.push({
name: v.title,
id: v.id,
done: v.done,
kind: 'ms',
list: 'To Do · ' + t.name
});
});
}
if (google) {
var g = data.google || {};
if (g.state === 'error' || g.state === 'stale') info('Google Tasks could not refresh.');
(g.tasks || []).forEach(function (x) {
if (x.day === today) items.push(Object.assign({}, x, {
kind: 'google',
list: 'Google · ' + x.list
}));
});
}
if (pref.trelloToday === 'show') {
var cards = [];
((data.trello || {}).lists || []).forEach(function (l) {
(l.cards || []).forEach(function (c) {
if (c.due && !c.done) {
var due = new Date(c.due);
if (!isNaN(due.getTime()) && dateKey(due) === today) cards.push({
name: c.name,
id: c.id,
list: headerTime(due) + ' · ' + l.name,
due: due,
kind: 'trello'
});
}
});
});
cards.sort(function (a, b) {
return a.due - b.due;
});
items = items.concat(cards);
}
if (!items.length) add(panel, 'p', 'No tasks due today.', 'empty');
items.forEach(function (c) {
var row = tapRow(panel, 'list-item task-row', c.kind, c, today);
add(row, 'div', c.name, 'task-title');
add(row, 'div', c.list, 'muted');
});
}
function monthRequest(force, requested) {
var key = requested || monthKey(calendarMonth),
old = monthViews[key],
generation = monthGeneration;
if (monthPending[key] || !force && old && Date.now() - old.at < 300000) return;
monthPending[key] = true;
var x = new XMLHttpRequest();
x.open('GET', '/api/month?month=' + key);
x.timeout = 25000;
function finish(result) {
if (generation !== monthGeneration) return;
delete monthPending[key];
monthViews[key] = {
data: result,
at: Date.now()
};
var keys = Object.keys(monthViews);
if (keys.length > 12) delete monthViews[keys[0]];
if (tab === 'Calendar' && visibleMonths().indexOf(key) >= 0) renderQuiet();
}
;
x.onload = function () {
try {
finish(JSON.parse(x.responseText));
} catch (e) {
finish({
state: 'error'
});
}
};
x.onerror = x.ontimeout = function () {
finish({
state: 'error'
});
};
x.send();
}
function dayEvents(items, key) {
var d = parseDay(key),
end = new Date(d.getFullYear(), d.getMonth(), d.getDate() + 1),
next = dateKey(end);
return items.filter(function (e) {
if (e.all_day) return (e.start || e.day) < next && (e.end ? e.end > key : e.day === key);
if (!e.start) return e.day === key;
var a = new Date(e.start),
b = new Date(e.end || e.start);
return a < end && (b > d || a >= d);
});
}
function trackerWrite(path, payload, msg, after) {
if (habitBusy) return;
habitBusy = true;
msg.textContent = 'Saving…';
saveJson(path, payload, function (r) {
habitBusy = false;
if (r.ok) {
habitState = r.habits;
after();
} else {
msg.textContent = r.error || 'Could not save.';
msg.className = 'error';
}
});
}
var dateObserver;
function sizeDates(grid) {
var cell = grid.querySelector('.day.with-hijri');
function measure() {
if (!cell || !cell.clientWidth || !cell.clientHeight) return;
var w = cell.clientWidth,
h = cell.clientHeight;
var tight = h < 54 || w < 56;
grid.classList.toggle('tight', tight);
var big = Math.floor(Math.min(37, w * .42, h * .45)),
small = Math.floor(Math.min(19, w * .25, h * .30));
grid.style.setProperty('--civil-size', Math.max(16, big) + 'px');
grid.style.setProperty('--lunar-size', Math.max(11, small) + 'px');
grid.style.setProperty('--start-size', Math.max(9, Math.min(14, Math.floor(w * .196), Math.floor(h * .212))) + 'px');
grid.style.setProperty('--start-civil', Math.max(15, big - 1) + 'px');
Array.prototype.forEach.call(grid.querySelectorAll('.month-start'), function (tag) {
tag.textContent = tag.title;
if (tag.offsetWidth > w * .91) tag.textContent = tag.dataset.short;
});
}
measure();
if (window.ResizeObserver) {
dateObserver = new ResizeObserver(measure);
dateObserver.observe(cell);
}
}
function calendarItems(d) {
var items=(d.agenda || []).slice();
((data.trello || {}).lists || []).forEach(function (l) {
(l.cards || []).forEach(function (c) {
if (c.due && !c.done && !isNaN(Date.parse(c.due))) {
items.push({
name: c.name,
id: c.id,
list: l.name,
day: dateKey(new Date(c.due)),
start: c.due,
task: true
});
}
});
});
items = items.concat((data.google || {}).tasks || []);
((data.todo || {}).tasks || []).forEach(function (t) {
items.push({
name: t.title,
id: t.id,
done: t.done,
day: t.date,
start: t.date,
all_day: true,
microsoft: true
});
});
items.sort(function (a, b) {
return (b.all_day ? 1 : 0) - (a.all_day ? 1 : 0) || Date.parse(a.start) - Date.parse(b.start);
});
return items;
}
function renderCalendar() {
var wrap = add(content, 'div', undefined, 'calendar-wrap calendar-full');
var monthCard = card(wrap, null, 'month-card');
var head = add(monthCard, 'div', undefined, 'month-toolbar');
var label = add(head, 'div', calendarMonth.toLocaleDateString('en-GB', {
month: 'long',
year: 'numeric'
}), 'section-title');
var arrows = add(head, 'div', undefined, 'month-arrows');
var prev = add(arrows, 'button', '‹', 'btn small');
prev.setAttribute('aria-label', 'Previous month');
var next = add(arrows, 'button', '›', 'btn small');
next.setAttribute('aria-label', 'Next month');
function move(n) {
var d = new Date(calendarMonth.getFullYear(), calendarMonth.getMonth() + n, 1);
if (d.getFullYear() < 1900 || d.getFullYear() > 2100) return;
calendarMonth = d;
selectedDay = '';
render();
}
;
prev.onclick = function () {
move(-1);
};
next.onclick = function () {
move(1);
};
head.insertBefore(prev, label);
head.appendChild(next);
head.removeChild(arrows);
var today = dateKey(new Date()),
key = monthKey(calendarMonth),
target = selectedDay || (today.slice(0, 7) === key ? today : '');
if (habitState.hijri) {
var start = hijriText(calendarMonth, true).replace(/^\d+ /, ''),
end = hijriText(shift(calendarMonth, monthDays(calendarMonth) - 1), true).replace(/^\d+ /, '');
var range = add(label, 'small', start === end ? start : start.replace(/ \d+ AH$/, '') + ' – ' + end, 'hijri-range');
range.title = 'Civil Hijri dates may differ from local moon sightings';
}
var controls = add(monthCard, 'div', undefined, 'calendar-tools');
var hij = button(controls, 'Hijri', 'btn small hijri-toggle', function () {
trackerWrite('/api/habits/calendar-option', {
hijri: !habitState.hijri
}, controls.querySelector('.habit-message'), renderQuiet);
});
hij.setAttribute('aria-pressed', String(!!habitState.hijri));
add(controls, 'span', !target ? 'Pick a day' : target === today ? 'Today' : shortDate(target), 'calendar-target');
markControls(controls, target);
var view = monthViews[key],
d = view ? view.data : {
state: 'loading'
},
items = calendarItems(d),
weeks = weekCount(calendarMonth);
var mg = add(monthCard, 'div', undefined, 'month-grid');
mg.style.setProperty('--weeks', weeks);
['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'].forEach(function (w) {
add(mg, 'div', w, 'day-head');
});
var offset = calendarMonth.getDay(),
byDate = {};
for (var i = 0; i < weeks * 7; i++) {
var day = i - offset + 1;
if (day < 1 || day > monthDays(calendarMonth)) {
add(mg, 'div', undefined, 'day blank');
continue;
}
var date = shift(calendarMonth, day - 1),
iso = dateKey(date),
color = dayStatus(iso);
var c = add(mg, 'button', undefined, 'day' + (iso === today ? ' today' : '') + (iso === selectedDay ? ' selected' : '') + (color ? ' habit-' + color : iso < today ? ' habit-untracked' : ''));
c.setAttribute('aria-label', iso + ' ' + (color || 'unmarked') + (habitState.hijri ? ' ' + hijriText(date, true) : ''));
c.dataset.date = iso;
add(c, 'div', String(day), 'day-num');
if (habitState.hijri) {
var hd = hijriText(date, false),
parts = hd.split(' ');
c.classList.add('with-hijri');
var firstDay = parts[0] === '1';
if (firstDay) c.classList.add('new-lunar');
var tag = add(c, 'small', firstDay ? hd : parts[0], 'hijri-day' + (firstDay ? ' month-start' : ''));
tag.dataset.short = hd;
tag.title = hijriText(date, true).replace(/ [0-9]+ AH$/, '');
}
var rites = ceremonies(iso),
es = rites.concat(dayEvents(items, iso));
byDate[iso] = es;
if (rites.length) c.classList.add(rites[0].muted ? 'minor-feast' : 'feast');
if (es.length) {
var dots = add(c, 'div', undefined, 'dots');
for (var j = 0; j < Math.min(es.length, 3); j++) add(dots, 'span', undefined, 'dot');
}
c.onclick = function () {
var k = this.dataset.date;
selectedDay = selectedDay === k ? '' : k;
render();
};
}
if (habitState.hijri) sizeDates(mg);
var agenda = card(wrap, null, 'agenda-card'),
ah = add(agenda, 'div', undefined, 'agenda-head');
add(ah, 'h2', selectedDay ? parseDay(selectedDay).toLocaleDateString('en-GB', {
weekday: 'short',
day: 'numeric',
month: 'short'
}) : 'Agenda');
if (selectedDay) button(ah, 'All days', 'btn small', function () {
selectedDay = '';
render();
});else if (key !== today.slice(0, 7)) button(ah, 'Today', 'btn small', function () {
calendarMonth = parseDay(today.slice(0, 7) + '-01');
selectedDay = today;
render();
});
if (habitState.hijri && selectedDay) add(agenda, 'div', hijriText(parseDay(selectedDay), true), 'note');
if (d.partial && d.partial.length) add(agenda, 'p', 'Unavailable · ' + d.partial.join(', '), 'note');
var available = d.state === 'unconfigured' && faithRows[pref.faith] ? true : statusMessage(agenda, d);
var scroll = add(agenda, 'div', undefined, 'agenda-scroll'),
count = 0;
(selectedDay ? [selectedDay] : Object.keys(byDate).filter(function (k) {
return k >= today;
})).forEach(function (k) {
var es = byDate[k] || [];
if (!es.length) return;
count += es.length;
var group = add(scroll, 'section', undefined, 'agenda-group');
group.dataset.date = k;
var datebutton = button(group, parseDay(k).toLocaleDateString('en-GB', {
weekday: 'long',
day: 'numeric',
month: 'short'
}), 'agenda-date', function () {
selectedDay = selectedDay ? '' : k;
render();
});
add(datebutton, 'small', k === today ? 'Today' : String(es.length));
es.forEach(function (e) {
var row = add(group, 'div', undefined, 'agenda-event'),
start = new Date(e.start),
end = e.end ? new Date(e.end) : null;
if (e.ceremony) {
row.classList.add(e.muted ? 'other-rite' : 'main-rite');
add(row, 'div', faithLabels[e.ceremony], 'agenda-time');
add(row, 'div', e.name, 'agenda-name');
return;
}
var time = e.all_day ? 'All day' : e.day < k ? '00:00' : localTime(start);
var label = add(row, 'div', time, 'agenda-time');
if (e.google) label.textContent = 'Google';else if (e.microsoft) label.textContent = 'To Do';else if (e.task) add(label, 'small', 'Trello');else if (!e.all_day && end) add(label, 'small', dateKey(end) > k ? '24:00' : localTime(end));
add(row, 'div', e.name, 'agenda-name');
row.classList.toggle('is-finished', isComplete(eventKind(e), e, k));
});
});
if (!count && (available || d.state === 'unconfigured')) add(scroll, 'p', selectedDay ? 'No events on this day.' : key < today.slice(0, 7) ? 'Select a date to view past events.' : 'Nothing else scheduled this month.', 'empty');
monthRequest(false);
}
var focusDay = '',
historySpan = 28;
function shift(d, n) {
return new Date(d.getFullYear(), d.getMonth(), d.getDate() + n);
}
function shortDate(key) {
return parseDay(key).toLocaleDateString('en-GB', {
day: 'numeric',
month: 'short'
});
}
function score(keys) {
var b = 0,
r = 0;
keys.forEach(function (k) {
if (dayStatus(k) === 'blue') b++;else if (dayStatus(k) === 'red') r++;
});
return {
blue: b,
red: r,
missing: keys.length - b - r,
rate: b + r ? Math.round(100 * b / (b + r)) : null
};
}
function runStats(today) {
var keys = Object.keys(habitState.marks || {}).filter(function (k) {
return k <= today && k < habitState.start && dayStatus(k) === 'blue';
}).sort();
if (habitState.start) {
for (var cursor = parseDay(habitState.start); dateKey(cursor) <= today; cursor = shift(cursor, 1)) {
var iso = dateKey(cursor);
if (dayStatus(iso) === 'blue') keys.push(iso);
}
}
var prev = '',
best = 0,
run = 0;
keys.forEach(function (k) {
run = prev === dateKey(shift(parseDay(k), -1)) ? run + 1 : 1;
prev = k;
best = Math.max(best, run);
});
var end = dayStatus(today) ? today : dateKey(shift(parseDay(today), -1));
return [prev === end ? run : 0, best];
}
function markControls(host, key, full) {
var group = add(host, 'div', undefined, 'mark-group'),
status = dayStatus(key);
var msg = add(host, 'span', '', 'habit-message');
msg.setAttribute('role', 'status');
[['blue', 'Avoided', '✓'], ['red', 'Did it', '×'], ['clear', 'Clear', '↶']].forEach(function (v) {
var clear = v[0] === 'clear',
active = status === v[0];
var b = button(group, clear ? 'Clear' : v[2] + ' ' + v[1], 'mark-' + v[0] + (active ? ' checked' : ''), function () {
trackerWrite('/api/habits/mark', {
date: key,
color: v[0]
}, msg, renderQuiet);
});
if (!clear) b.setAttribute('aria-pressed', String(active));
b.disabled = !key || key > dateKey(new Date()) || clear && !(habitState.marks || {})[key];
b.title = clear ? 'Restore the automatic value' : v[1];
});
}
function renderTracker() {
var now = new Date(),
today = dateKey(now),
runs = runStats(today),
days = [];
for (var n = historySpan - 1; n >= 0; n--) days.push(dateKey(shift(now, -n)));
if (days.indexOf(focusDay) < 0) focusDay = '';
var key = focusDay || today,
st = score(days),
wrap = add(content, 'div', undefined, 'journal');
var toolbar = card(wrap, null, 'checkin');
var selected = add(toolbar, 'div', undefined, 'selected-date');
add(selected, 'strong', key === today ? 'Today' : shortDate(key));
add(selected, 'small', dayStatus(key) === 'blue' ? (habitState.marks || {})[key] ? 'Avoided' : 'Auto · Avoided' : dayStatus(key) === 'red' ? 'Did it' : Object.keys(habitState.marks || {}).length ? 'Unmarked' : 'Log your first day');
if (key !== today) button(toolbar, 'Today', 'return-now', function () {
focusDay = '';
renderQuiet();
});
markControls(toolbar, key, true);
var top = card(wrap, null, 'run-card');
var streak = add(top, 'div', undefined, 'run-pair');
[['Current streak', runs[0]], ['Best streak', runs[1]]].forEach(function (v) {
var box = add(streak, 'div');
add(box, 'small', v[0]);
var a = add(box, 'strong', v[1] + '');
add(a, 'span', v[1] === 1 ? ' day' : ' days');
});
var result = add(top, 'div', undefined, 'period-results'),
ring = add(result, 'div', undefined, 'score-ring');
var total = st.blue + st.red,
portion = total ? 100 * st.blue / total : 0;
if (total) ring.style.background = 'conic-gradient(var(--trackBlue) ' + portion + '%,var(--trackRed) 0)';
add(ring, 'strong', total ? st.rate + '%' : '—');
var breakdown = add(result, 'div', undefined, 'breakdown');
add(breakdown, 'b', 'Last ' + historySpan + ' days');
[['Avoided', st.blue, 'blue'], ['Did it', st.red, 'red'], ['Unmarked', st.missing, 'neutral']].forEach(function (v) {
var line = add(breakdown, 'div', undefined, v[2]);
add(line, 'i');
add(line, 'span', v[0]);
add(line, 'b', String(v[1]));
});
var history = card(wrap, null, 'history');
var hh = add(history, 'div', undefined, 'history-head');
add(hh, 'h2', 'Daily log');
segments(hh, [[14, '14 days'], [28, '28 days']], historySpan, function (n) {
historySpan = n;
renderQuiet();
}, 'Log length');
var cells = add(history, 'div', undefined, 'history-cells');
days.slice(0, 7).forEach(function (k) {
add(cells, 'small', parseDay(k).toLocaleDateString('en-GB', {
weekday: 'short'
}));
});
days.forEach(function (k) {
var status = dayStatus(k),
b = button(cells, parseDay(k).getDate(), 'log-day ' + status + (k === key ? ' picked-day' : ''), function () {
focusDay = k === today ? '' : k;
renderQuiet();
});
b.setAttribute('aria-label', k + ' ' + (status || 'unmarked'));
b.title = shortDate(k);
b.setAttribute('aria-pressed', String(k === key));
});
var trend = card(wrap, 'Monthly progress', 'journal-trend');
var bars = add(trend, 'div', undefined, 'month-bars');
for (var i = 5; i >= 0; i--) {
var d = new Date(now.getFullYear(), now.getMonth() - i, 1),
list = [];
for (var j = 0; j < monthDays(d) && dateKey(shift(d, j)) <= today; j++) list.push(dateKey(shift(d, j)));
var t = score(list),
row = add(bars, 'div', undefined, 'journal-row');
add(row, 'span', d.toLocaleDateString('en-GB', {
month: 'short'
}));
var track = add(row, 'div', undefined, 'split-bar');
['blue', 'red'].forEach(function (color) {
var fill = add(track, 'div', undefined, color);
fill.style.width = 100 * t[color] / list.length + '%';
});
add(row, 'b', t.rate === null ? '—' : t.rate + '%');
row.title = t.blue + ' avoided · ' + t.red + ' did it · ' + t.missing + ' unmarked';
}
var pattern = card(wrap, null, 'week-card'),
wh = add(pattern, 'div', undefined, 'history-head');
add(wh, 'h2', 'By weekday');
add(wh, 'small', 'Last 90 days');
var columns = add(pattern, 'div', undefined, 'week-bars'),
week = [[], [], [], [], [], [], []];
for (var a = 0; a < 90; a++) {
var date = shift(now, -a);
week[date.getDay()].push(dateKey(date));
}
week.forEach(function (keys, index) {
var stat = score(keys),
col = add(columns, 'div'),
count = stat.blue + stat.red;
add(col, 'b', count ? stat.blue + '/' + count : '—');
var bar = add(col, 'div', undefined, 'weekday-bar');
['red', 'blue'].forEach(function (c) {
var fill = add(bar, 'div', undefined, c);
fill.style.height = (count ? 100 * stat[c] / count : 0) + '%';
});
add(col, 'small', ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'][index]);
});
add(pattern, 'div', 'Avoided / tracked days', 'record-note');
}
function renderCSV(box) {
var info = add(box, 'div', undefined, 'csv-info');
var actions = add(box, 'div', undefined, 'csv-actions');
var file = add(box, 'input');
file.type = 'file';
file.accept = '.csv,text/csv,text/plain';
file.hidden = true;
var preview = add(box, 'div', undefined, 'csv-review'),
msg = add(box, 'p', '', 'note');
msg.setAttribute('role', 'status');
var picked = null,
busy = false;
function request(action, extras, done) {
if (busy) return;
busy = true;
var payload = {
action: action,
token: settingsToken
};
if (picked !== null && (action === 'preview' || action === 'apply')) payload.text = picked;
Object.keys(extras).forEach(function (k) {
payload[k] = extras[k];
});
saveJson('/api/tracker/csv', payload, function (r) {
busy = false;
if (!document.body.contains(box)) return;
if (!r.ok) {
msg.textContent = r.error || 'Could not read CSV.';
msg.className = 'error';
return;
}
if (r.habits) habitState = r.habits;
done(r);
});
}
function scan() {
request('status', {}, function (r) {
info.textContent = location.port === '8787' ? 'Choose a CSV file to preview its dates and marks.' : r.name ? 'Downloads · ' + r.name : 'Place tracker.csv in Downloads or choose a file.';
undo.hidden = !r.undo;
});
}
function review(text) {
if (busy) return;
picked = text;
clear(preview);
msg.textContent = 'Checking dates…';
msg.className = 'note';
request('preview', {}, function (r) {
msg.textContent = '';
add(preview, 'b', r.name + ' · ' + r.first + ' — ' + r.last);
add(preview, 'p', r.blue + ' avoided · ' + r.red + ' did it · ' + r.new + ' new · ' + r.conflicts + (r.conflicts === 1 ? ' conflict' : ' conflicts'));
var check = null;
if (r.conflicts) {
var label = add(preview, 'label');
check = add(label, 'input');
check.type = 'checkbox';
add(label, 'span', 'Replace ' + r.conflicts + (r.conflicts === 1 ? ' existing mark (' : ' existing marks (') + r.examples.join(', ') + (r.conflicts > 4 ? '…' : '') + ')');
}
var confirm = button(preview, 'Import new dates', 'btn primary', function () {
request('apply', {
stamp: r.stamp,
replace: !!(check && check.checked)
}, function () {
clear(preview);
msg.textContent = 'Tracker updated.';
msg.className = 'success';
scan();
});
});
confirm.disabled = !r.new;
if (check) check.onchange = function () {
confirm.disabled = !r.new && !check.checked;
confirm.textContent = check.checked ? 'Import and replace' : 'Import new dates';
};
if (!r.new && !r.conflicts) msg.textContent = 'All records already match.';
});
}
if (location.port !== '8787') button(actions, 'Preview latest CSV', 'btn primary', function () {
review(null);
});
button(actions, 'Choose file', 'btn', function () {
file.value = '';
file.click();
});
var undo = button(actions, 'Undo last import', 'btn', function () {
if (undo.textContent !== 'Confirm undo') {
undo.textContent = 'Confirm undo';
return;
}
request('undo', {}, function () {
clear(preview);
msg.textContent = 'Previous marks restored.';
msg.className = 'success';
undo.textContent = 'Undo last import';
scan();
});
});
undo.hidden = true;
file.onchange = function () {
var f = file.files[0];
if (!f) return;
clear(preview);
if (f.size > 262144) {
msg.textContent = 'Choose a file under 256 KB.';
return;
}
var reader = new FileReader();
reader.onload = function () {
review(reader.result);
};
reader.onerror = function () {
msg.textContent = 'Could not open this file.';
};
reader.readAsText(f);
};
add(box, 'p', 'UTF-8 CSV · Use the header date,status. Enter dates as YYYY-MM-DD and mark each day blue (avoided) or red (did it). Other dates stay untouched.', 'note');
scan();
}
// Calendar is one destination. Only its view changes.
var calendarView = 'Month', calendarMenuOpen = false;
function calendarFocus() {
if (selectedDay) return parseDay(selectedDay);
var now = new Date();
return monthKey(now) === monthKey(calendarMonth) ? now : new Date(calendarMonth);
}
function calendarGo(date, view) {
if (date.getFullYear() < 1900 || date.getFullYear() > 2100) return;
calendarMonth = new Date(date.getFullYear(), date.getMonth(), 1);
selectedDay = dateKey(date);
calendarView = view;
content.scrollTop = 0;
render();
}
function calendarMenu(open) {
var rail = nav.parentNode;
var old = document.getElementById('calendarViews');
if (old) old.remove();
var trigger = nav.querySelector('[aria-label="Calendar"]');
calendarMenuOpen = !!(open && tab === 'Calendar' && trigger);
rail.parentNode.classList.toggle('with-views', calendarMenuOpen);
if (!trigger) return;
trigger.setAttribute('aria-expanded', String(calendarMenuOpen));
trigger.setAttribute('aria-controls','calendarViews');
trigger.title = tab === 'Calendar' ? 'Calendar · tap for views' : 'Calendar';
if (!calendarMenuOpen) return;
var group = el('nav', undefined, 'view-dock');
group.id = 'calendarViews';
group.setAttribute('aria-label','Calendar views');
rail.parentNode.insertBefore(group,content);
['Month','Week','Timeline'].forEach(function (v) {
var b=button(group,undefined,'view-key',function () {
if (calendarView === v) return;
calendarView = v;
content.scrollTop=0;
render();
var next=document.querySelector('.view-key[aria-pressed=true]');
if (next) next.focus({preventScroll:true});
});
b.setAttribute('aria-pressed',String(calendarView===v));
add(b,'i').innerHTML=symbol(v==='Month'?'Calendar':v);
add(b,'span',v);
});
var top=trigger.getBoundingClientRect().top-rail.getBoundingClientRect().top;
group.style.paddingTop=Math.max(6,Math.min(top,rail.clientHeight-217))+'px';
}
document.addEventListener('click',function(e){
if (calendarMenuOpen && e.clientX >= window.innerWidth*.80 && content.contains(e.target)) {
calendarMenu(false);
}
},true);
document.addEventListener('keydown',function(e){
if (calendarMenuOpen && e.key==='Escape') {
calendarMenu(false);
nav.querySelector('[aria-label="Calendar"]').focus();
}
});
function weekDates() {
var focus=calendarFocus(), first=pref.weekStart==='mon'?1:0;
var start=shift(focus,-((focus.getDay()-first+7)%7));
return [0,1,2,3,4,5,6].map(function(i){return shift(start,i)});
}
function visibleMonths() {
var days=calendarView==='Week'?weekDates():[calendarView==="Month"?calendarMonth:calendarFocus()];
return days.map(monthKey).filter(function(k,i,all){return all.indexOf(k)===i && +k.slice(0,4)>=1900 && +k.slice(0,4)<=2100});
}
function requestVisibleMonths(force) {
visibleMonths().forEach(function(key){monthRequest(force,key)});
}
function viewHeader(parent,day,days) {
var header=add(parent,'div',undefined,'range-head'),week=!!days;
var title=add(header,'div',undefined,'range-title');
add(title,'small',week?'Week':'Timeline');
var text;
if (week) {
var a=days[0],b=days[6];
text=(monthKey(a)===monthKey(b)?a.getDate():a.toLocaleDateString('en-GB',{day:'numeric',month:'short'}))+
(a.getFullYear()===b.getFullYear()?'':' '+a.getFullYear())+' – '+
b.toLocaleDateString('en-GB',{day:'numeric',month:'short',year:'numeric'});
} else text=day.toLocaleDateString('en-GB',{weekday:'short',day:'numeric',month:'short',year:'numeric'});
add(title,'h2',text);
var controls=add(header,'div',undefined,'range-steps');
function step(n) {
var dest=shift(day,n*(week?7:1));
var b=button(controls,n<0?'‹':'›','btn step',function(){calendarGo(dest,calendarView)});
b.setAttribute('aria-label',(n<0?'Previous ':'Next ')+(week?'week':'day'));
b.disabled=dest.getFullYear()<1900||dest.getFullYear()>2100;
}
step(-1);
button(controls,'Today','btn',function(){calendarGo(new Date(),calendarView)});
step(1);
}
function calendarSource(key) {
var found=monthViews[key];
return found ? found.data : key===monthKey(new Date())&&data.calendar || {state:'loading'};
}
function eventKind(e) {
return e.google?'google':e.microsoft?'ms':e.task?'trello':'schedule';
}
function renderWeek() {
var dates=weekDates(),today=dateKey(new Date());
var page=card(content,null,'week-page');
viewHeader(page,calendarFocus(),dates);
var store={},unavailable=false,loading=false;
visibleMonths().forEach(function(k){
var d=calendarSource(k);
store[k]=calendarItems(d);
if(d.state==='loading')loading=true;
if(d.state==='error'||d.state==='stale'||(d.partial||[]).length)unavailable=true;
});
if (loading||unavailable) add(page,'small',loading?'Loading calendars…':'Some calendars could not refresh.','week-status');
var scroller=add(page,'div',undefined,'week-scroll');
var grid=add(scroller,'div',undefined,'week-columns');
dates.forEach(function(date){
var key=dateKey(date),active=key===today;
var stack=add(grid,'section',undefined,'week-day'+(active?' is-today':'')+(key===selectedDay?' is-focus':''));
stack.dataset.date=key;
var head=button(stack,undefined,'week-date',function(){calendarGo(date,'Month')});
head.setAttribute('aria-label','Open '+key+' in Month');
head.disabled=date.getFullYear()<1900||date.getFullYear()>2100;
if(active)head.setAttribute('aria-current','date');
add(head,'span',active?'Today':date.toLocaleDateString('en-GB',{weekday:'short'}));
add(head,'b',String(date.getDate()));
if(habitState.hijri)add(head,'small',hijriText(date,false));
var items=ceremonies(key).concat(dayEvents(store[monthKey(date)]||[],key));
if(!items.length)add(stack,'div','—','week-space');
items.forEach(function(e,i){
var kind=eventKind(e),tone=eventColor(e,i);
var row=e.ceremony?add(stack,'div',undefined,'week-item rite'+(e.muted?' muted-rite':'')):tapRow(stack,'week-item',kind,e,key);
var time=e.ceremony?faithLabels[e.ceremony]:e.google?'Google':e.microsoft?'To Do':e.task?'Trello':e.all_day?'All day':e.day<key?'Continues':localTime(new Date(e.start));
row.style.setProperty('--event-color',e.ceremony?'var(--warn)':tone[0]);
row.style.setProperty('--event-bg',e.ceremony?'var(--panel2)':tone[1]);
add(row,'small',time);add(row,'span',e.name);
});
});
requestVisibleMonths(false);
}
function renderHome() {
var grid = add(content, 'div', undefined, 'home-grid');
var left = card(grid, null, 'home-progress');
var rings = add(left, 'div', undefined, 'rings');
['day', 'month'].forEach(function (id, i) {
var unit = add(rings, 'div', undefined, 'ring-unit');
var svg = add(unit, 'div', undefined, 'ring-graphic');
svg.innerHTML = '<svg class="progress-svg" viewBox="6 6 108 108"><circle cx="60" cy="60" r="48" fill="none" stroke="var(--ringTrack)" stroke-width="9"/><circle id="' + id + 'Arc" cx="60" cy="60" r="48" fill="none" stroke="' + (i ? 'var(--monthRing)' : 'var(--dayRing)') + '" stroke-width="9" stroke-linecap="round" transform="rotate(-90 60 60)"/><text id="' + id + 'Pct" x="60" y="60" fill="var(--text)" text-anchor="middle" font-size="21" font-weight="700">—</text><text x="60" y="77" fill="var(--muted)" text-anchor="middle" font-size="11">elapsed</text></svg>';
var words = add(unit, 'div', undefined, 'ring-words');
add(words, 'div', i ? 'Month' : 'Day', 'ring-name');
var leftText = add(words, 'div', '—', 'ring-caption');
leftText.id = id + 'Left';
});
var year = add(left, 'div', undefined, 'year-progress');
year.innerHTML = '<div class="year-labels"><span id="yearPct"></span><span id="yearLeft"></span></div><div class="year-track"><div id="yearFill" class="year-fill"></div><div id="yearCheck" class="year-check"></div></div><div class="year-ends"><span>1 Jan</span><span id="yearEnd"></span></div>';
var mini = card(grid, null, 'home-mini');
renderMini(mini);
var right = card(grid, 'Today’s schedule', 'home-schedule');
var cd = data.calendar || {
state: 'loading'
};
if (statusMessage(right, cd)) {
if (cd.partial && cd.partial.length) add(right, 'div', 'Unavailable · ' + cd.partial.join(', '), 'note');
var events = todayEntries(cd);
if (!events.length) add(right, 'p', 'No events today.', 'empty');
events.forEach(function (e, i) {
var row = tapRow(right, 'list-item', 'schedule', e, dateKey(new Date()));
var time = add(row, 'div', e.all_day ? 'All day' : localTime(new Date(e.start)), 'schedule-time');
if (!e.all_day && e.end) add(time, 'small', localTime(new Date(e.end)));
var name = add(row, 'div', e.name, 'schedule-name');
name.style.borderLeftColor = eventColor(e, i)[0];
});
}
var tasks = card(grid, 'Today’s tasks', 'home-tasks');
renderTasks(tasks);
var w = card(grid, null, 'home-weather');
renderWeather(w);
updateProgress();
}
function dateKey(d) {
return d.getFullYear() + '-' + ('0' + (d.getMonth() + 1)).slice(-2) + '-' + ('0' + d.getDate()).slice(-2);
}
function localTime(d) {
return ('0' + d.getHours()).slice(-2) + ':' + ('0' + d.getMinutes()).slice(-2);
}
function renderTimeline() {
var p = card(content,null,'timeline-full'), day=calendarFocus(),key=dateKey(day);
viewHeader(p,day);
var cd=calendarSource(monthKey(day));
requestVisibleMonths(false);
if (!statusMessage(p,cd)) return;
var entries=dayEvents(cd.agenda || [],key);
if (!entries.length) {
add(p,'p','No events on this day.','empty');
return;
}
var subtitle=add(p,'div','Tap a bar for event times.','timeline-summary');
var wrap = add(p, 'div', undefined, 'timeline-chart');
var inner = add(wrap, 'div', undefined, 'timeline-chart-inner');
var axis = add(inner, 'div', undefined, 'time-axis');
var lanes = add(inner, 'div', undefined, 'timeline-lanes');
var grid = add(lanes, 'div', undefined, 'time-grid');
for (var i = 0; i <= 24; i++) {
var major = i % 6 === 0;
var t = add(axis, 'span', ('0' + i).slice(-2) + (major ? ':00' : ''), major ? 'major' : '');
t.style.left = i / 24 * 100 + '%';
var line = add(grid, 'i', undefined, major ? 'major' : '');
line.style.left = i / 24 * 100 + '%';
}
var now = new Date(), ds = new Date(day.getFullYear(), day.getMonth(), day.getDate()), de=shift(ds,1);
if (key===dateKey(now)) add(grid,'div',undefined,'current-line');
entries.forEach(function (e, j) {
var a = new Date(e.start),
b = new Date(e.end || e.start),
start = e.all_day ? 0 : Math.max(0, Math.min(100, (a - ds) / (de - ds) * 100)),
end = e.all_day ? 100 : Math.max(start, Math.min(100, (b - ds) / (de - ds) * 100));
var c = eventColor(e, j);
var lane = add(lanes, 'div', undefined, 'event-lane');
lane.classList.toggle('is-finished', isComplete('schedule', e, key));
var label = add(lane, 'div', e.name, 'lane-caption');
var duration = e.all_day ? 'All day' : (a<ds?'00:00':localTime(a)) + ' – ' + (b >= de ? '24:00' : localTime(b));
add(label, 'small', duration);
var plot = add(lane, 'div', undefined, 'lane-plot');
var block = add(plot, 'button', undefined, 'timed-block' + (!e.all_day && b < now ? ' passed' : '') + (end === start ? ' instant' : ''));
block.style.left = start + '%';
block.style.width = end - start + '%';
block.style.setProperty('--event-color', c[0]);
block.style.setProperty('--event-bg', c[1]);
block.title = e.name + ' · ' + duration;
block.onclick = function () {
subtitle.textContent = block.title;
};
add(block, 'span', e.name);
});
lanes.style.minHeight = Math.max(210, entries.length * 58) + 'px';
updateProgress();
}
function renderTrelloLists(parent) {
var d = data.trello || {
state: 'loading'
};
if (!statusMessage(parent, d)) return;
var lists = d.lists || [];
if (!lists.length) {
add(parent, 'p', 'No open lists.', 'empty');
return;
}
var board = add(parent, 'div', undefined, 'trello-board');
lists.slice(0, 100).forEach(function (l) {
var col = add(board, 'section', undefined, 'card trello-list');
add(col, 'h3', l.name + ' (' + l.cards.length + ')');
(l.cards || []).slice(0, 200).forEach(function (c) {
var row = add(col, 'div', undefined, 'trello-card' + (c.done ? ' done' : ''));
add(row, 'div', c.name);
if (c.due && !isNaN(Date.parse(c.due)) && isComplete('trello', {
id: c.id,
name: c.name,
list: l.name
}, dateKey(new Date(c.due)))) row.classList.add('is-finished');
if (c.due) {
add(row, 'div', (c.done ? 'Completed · ' : 'Due · ') + new Date(c.due).toLocaleString(), 'muted');
}
});
if (!(l.cards || []).length) add(col, 'p', 'No cards.', 'empty');
});
}
function renderTrello() {
var grid = add(content, 'div', undefined, 'cards');
var board = card(grid, 'Trello board', 'span-12');
renderTrelloLists(board);
}
function renderAI() {
var grid = add(content, 'div', undefined, 'cards');
var c = card(grid, 'AI assistant', 'span-12');
add(c, 'p', 'AI integrations not connected.', 'note');
}
function field(parent, label, type, id, placeholder) {
var wrap = add(parent, 'div');
add(wrap, 'label', label, 'label').htmlFor = id;
var inp = document.createElement(type === 'textarea' ? 'textarea' : 'input');
if (type !== 'textarea') inp.type = type || 'text';
inp.autocomplete = 'off';
inp.spellcheck = false;
if (/pin/i.test(id)) inp.inputMode = 'numeric';
inp.id = id;
if (placeholder) inp.placeholder = placeholder;
wrap.appendChild(inp);
return inp;
}
function saveJson(url, obj, cb) {
var xhr = new XMLHttpRequest();
xhr.open('POST', url);
if (url === '/api/computer') {
xhr.timeout = obj.action === 'start' ? 30000 : 9000;
xhr.ontimeout = function () {
cb({
ok: false,
error: 'Tablet did not respond. Check the built-in dashboard and try again.'
}, 0);
};
}
xhr.setRequestHeader('Content-Type', 'application/json');
xhr.onload = function () {
try {
cb(JSON.parse(xhr.responseText || '{}'), xhr.status);
} catch (e) {
cb({
ok: false,
error: 'Bad response'
}, xhr.status);
}
};
xhr.onerror = function () {
cb({
ok: false,
error: 'Network error'
}, 0);
};
xhr.send(JSON.stringify(obj));
}
function option(box, label, key, options) {
var row = add(box, 'div', undefined, 'option');
add(row, 'strong', label);
segments(row, options, pref[key], function (v) {
pref[key] = v;
if (key === 'radius') {
radius = v;
city = 'Muscat';
}
if (key === 'layer') layer = v;
applyPrefs();
tick();
var note = document.getElementById('prefNote');
try {
profileStore.setItem('fire_display_v7', JSON.stringify(pref));
note.textContent = 'Saved on this device';
note.className = 'success';
} catch (e) {
note.textContent = 'Storage unavailable · Changes last until reload';
note.className = 'error';
}
}, label);
}
var updateState = null,
updateBusy = false,
updateConfirm = '',
updateChecking = false;
function updateRequest(cb) {
var x = new XMLHttpRequest();
x.open('GET', '/api/update/status');
x.timeout = 5000;
x.onload = function () {
try {
cb(x.status === 200 ? JSON.parse(x.responseText) : null);
} catch (e) {
cb(null);
}
};
x.onerror = x.ontimeout = function () {
cb(null);
};
x.send();
}
function paintUpdate() {
var s = updateState || {},
c = s.candidate,
result = s.result || {};
var badge = document.getElementById('updateBadge');
var installed = installedPanel(),
appReady = s.panel_build > (installed || 14);
badge.hidden = !c && !s.remote && !appReady && !updateBusy;
badge.textContent = updateBusy ? 'Updating…' : c ? '↑ Update v' + c.version : s.remote ? '↑ GitHub' : appReady ? '↑ Fire Panel' : '';
badge.disabled = updateBusy;
var current = document.getElementById('updateCurrent');
if (!current) return;
current.textContent = s.version ? 'Version ' + s.version : 'Checking…';
var detail = document.getElementById('updateDetail'),
install = document.getElementById('updateInstall'),
cancel = document.getElementById('updateCancel'),
check = document.getElementById('updateCheck');
var valid = !!c && s.stable_install && !updateBusy;
if (c && updateConfirm && updateConfirm !== c.id) updateConfirm = '';
if (!c) updateConfirm = '';
if (updateBusy) {
detail.textContent = 'Installing the update and checking the server. Please wait…';
} else if (!s.version) {
detail.textContent = 'Checking Downloads for new releases…';
} else if (!s.stable_install) {
detail.textContent = 'One-time setup needed: run the dashboard as fire_dashboard.py in Termux.';
} else if (!s.downloads_access) {
detail.textContent = 'Downloads is not accessible. Grant Termux storage access first.';
} else if (c) {
detail.textContent = 'Version ' + c.version + ' available · ' + c.name + ' (' + Math.ceil(c.size / 1024) + ' KB)' + (updateConfirm ? '\nConfirm that you trust this file. It will run with Termux permissions.' : '');
} else {
detail.textContent = 'No newer dashboard file found in Downloads.';
}
var msg = document.getElementById('updateResult');
if (!updateBusy) {
msg.textContent = result.message || '';
msg.className = result.state === 'installed' ? 'success' : ['failed', 'rolled_back', 'interrupted'].indexOf(result.state) >= 0 ? 'error' : 'note';
}
install.hidden = !c || !s.stable_install;
install.disabled = !valid;
install.textContent = updateConfirm ? 'Confirm installation' : c ? 'Install v' + c.version : 'Install update';
cancel.hidden = !updateConfirm || updateBusy;
check.disabled = updateChecking || updateBusy;
check.textContent = updateChecking ? 'Checking…' : 'Check Downloads';
}
function installedPanel() {
try {
if (window.FirePanel && window.FirePanel.panelBuild) return Number(window.FirePanel.panelBuild()) || 0;
} catch (e) {}
return 0;
}
var runningBuild = '';
function checkUpdate() {
if (updateBusy || updateChecking) return;
updateChecking = true;
paintUpdate();
updateRequest(function (r) {
updateChecking = false;
if (r) {
if (runningBuild && r.build && r.build !== runningBuild && !habitBusy && !trackerDirty && !settingsUnlocked) {
location.reload();
return;
}
if (!runningBuild) runningBuild = r.build;
updateState = r;
}
paintUpdate();
});
}
function openUpdates() {
if (tab !== 'Settings') fromTab = tab;
tab = 'Settings';
section = 'Updates';
updatePage = updateState && updateState.candidate ? 'local' : 'github';
content.scrollTop = 0;
render();
checkUpdate();
}
function waitForUpdate(target, attempt) {
updateRequest(function (r) {
if (r && r.version === target && r.result && r.result.state === 'installed') {
location.reload();
return;
}
if (r && r.result && r.result.target === target && ['rolled_back', 'failed'].indexOf(r.result.state) >= 0) {
updateBusy = false;
updateState = r;
paintUpdate();
return;
}
if (attempt >= 40) {
updateBusy = false;
if (r) updateState = r;
paintUpdate();
var msg = document.getElementById('updateResult');
if (msg) {
msg.textContent = 'Could not confirm the restart. Reopen Fire Panel or check dashboard.log in Termux.';
msg.className = 'error';
}
return;
}
setTimeout(function () {
waitForUpdate(target, attempt + 1);
}, 1500);
});
}
function installUpdate() {
var c = updateState && updateState.candidate;
if (!c || updateBusy || !settingsUnlocked) return;
if (updateConfirm !== c.id) {
updateConfirm = c.id;
paintUpdate();
return;
}
updateConfirm = '';
updateBusy = true;
paintUpdate();
saveJson('/api/update/install', {
token: settingsToken,
id: c.id
}, function (r, status) {
if (r.ok || status === 0) {
setTimeout(function () {
waitForUpdate(c.version, 0);
}, 1200);
return;
}
updateBusy = false;
paintUpdate();
var msg = document.getElementById('updateResult');
if (msg) {
msg.textContent = r.error || 'Update could not start.';
msg.className = 'error';
}
});
}
var panelBridge = window.FirePanel || null;
if (!panelBridge || (panelBridge.appSettings && panelBridge.userGuide)) document.body.classList.add('panel-integrated');
function showFire(pane) {
var wrap = add(pane, 'section', undefined, 'fire-settings');
var heading = add(wrap, 'div', undefined, 'fire-title');
add(heading, 'h3', 'Amazon Fire OS');
var state = add(heading, 'span', 'Fire OS', 'fire-badge');
var line = add(wrap, 'div', undefined, 'fire-form');
var model = add(line, 'select');
model.setAttribute('aria-label', 'Fire tablet model');
var version = add(line, 'input');
version.placeholder = 'Fire OS version';
version.inputMode = 'decimal';
version.setAttribute('aria-label', 'Installed Fire OS version');
var msg = add(wrap, 'p', 'Find the model under Device Options → About Fire Tablet. Use the version shown in System Updates.', 'note');
var check = button(wrap, 'Check Amazon releases', 'btn small', function () {
query(true);
});
var notes = add(wrap, 'div', undefined, 'fire-notes');
function query(force) {
if (!settingsUnlocked || !wrap.parentNode) return;
check.disabled = true;
check.textContent = 'Checking…';
saveJson('/api/fire/releases', {
token: settingsToken,
check: force,
model: model.value,
version: version.value
}, function (r) {
if (!document.body.contains(wrap)) return;
check.disabled = false;
check.textContent = 'Check Amazon releases';
if (!r.ok) {
state.textContent = 'Check needed';
notes.textContent = r.error || 'Unable to check.';
return;
}
clear(model);
var first = add(model, 'option', 'Select tablet model');
first.value = '';
r.models.forEach(function (m) {
var opt = add(model, 'option', m);
opt.value = m;
});
model.value = r.model;
version.value = r.current;
clear(notes);
state.className = 'fire-badge';
state.textContent = 'Fire OS';
if (!r.model) return;
var v = r.latest,
prefix = r.stale ? 'Cached · ' : '';
if (r.comparison === 'newer') {
state.textContent = prefix + 'Update available';
state.className += ' available';
check.textContent = 'New Fire OS ' + v + ' · Details';
var disclosure = add(notes, 'details');
disclosure.open = force;
add(disclosure, 'summary', 'Installed ' + r.current + '   →   Amazon lists ' + v);
add(disclosure, 'p', 'Amazon describes these releases as general improvements and performance enhancements. Its tablet list provides no change log for this version.', 'note');
check.onclick = function () {
disclosure.open = !disclosure.open;
};
button(notes, 'Check again', 'btn small', function () {
query(true);
});
} else {
check.onclick = function () {
query(true);
};
state.textContent = prefix + (r.comparison === 'current' ? 'No newer listing' : 'Unknown');
add(notes, 'p', v ? 'Amazon lists Fire OS ' + v + ' for this model.' : 'No matching release could be verified for this model.', 'note');
}
if (r.checked) add(notes, 'p', 'Amazon device list · ' + r.checked, 'note');
if (r.stale) add(notes, 'p', 'The live check failed. The listing may be out of date.', 'error');
if (!r.detected) add(notes, 'p', 'Installed version entered manually. Update it here after installing Fire OS.', 'note');
});
}
function edit() {
check.onclick = function () {
query(true);
};
check.textContent = 'Check Amazon releases';
clear(notes);
state.className = 'fire-badge';
state.textContent = 'Fire OS';
}
version.oninput = model.onchange = edit;
var controls = add(wrap, 'div', undefined, 'guard-tools');
if (panelBridge) {
var badge = add(controls, 'p', '', 'note');
var guard = button(controls, 'Manage update blocking', 'btn small', function () {
panelBridge.manageUpdates();
});
var states = add(controls, 'div', undefined, 'ota-states');
function refresh() {
if (!document.body.contains(wrap)) return;
badge.textContent = panelBridge.guardStatus();
clear(states);
if (panelBridge.updaterStates) {
var values = panelBridge.updaterStates().split('|');
['Fire OS updater', 'OTA override', 'Amazon Appstore'].forEach(function (t, i) {
var row = add(states, 'div', undefined, 'ota-row');
add(row, 'b', t);
add(row, 'span', values[i] || 'Unknown', /^(Disabled|Local filter active)/.test(values[i]) ? 'filtered' : '');
});
} else add(states, 'span', 'Install Fire Panel V2 to see individual package states.', 'note');
}
window.displayGuard = refresh;
refresh();
button(controls, 'Refresh status', 'btn small', refresh);
button(controls, 'Open device settings', 'btn small', function () {
panelBridge.deviceSettings();
});
} else add(controls, 'p', 'Open the dashboard in Fire Panel to manage update blocking. A browser cannot control Fire OS.', 'note');
wrap.insertBefore(controls, line);
add(wrap, 'p', 'This checks the public version list only. Blocking future downloads cannot cancel an update already on the tablet. Pausing updates can delay security fixes.', 'note');
add(wrap, 'p', 'The optional Windows helper Fire_Updates.cmd can request a pause for this tablet profile. Protected components may refuse.', 'note');
add(wrap, 'p', 'For Appstore apps, turn off Automatic Updates in Amazon Appstore settings.', 'note');
query(false);
}
// The two-finger recovery menu routes through the dashboard's normal PIN gate.
window.openPanelSection = function () {
if (!bed.hidden || document.getElementById('addTodo')) return false;
hideReminder(false);
if (tab !== 'Settings') fromTab = tab;
section = 'Advanced';
tab = 'Settings';
content.scrollTop = 0;
render();
return true;
};
function nativePower() {
try {
return panelBridge && panelBridge.powerInfo ? JSON.parse(panelBridge.powerInfo()) : null;
} catch (e) {
return null;
}
}
function batteryDetails() {
var info = nativePower();
if (!info || typeof info.level !== 'number') return;
var old = document.getElementById('powerDetails');
if (old) {
old.remove();
return;
}
var cover = add(document.body, 'div', undefined, 'power-cover');
cover.id = 'powerDetails';
var card = add(cover, 'section', undefined, 'power-sheet');
card.setAttribute('role', 'dialog');
card.setAttribute('aria-label', 'Battery');
var top = add(card, 'div', undefined, 'power-top');
add(top, 'b', 'Battery');
function done() {
cover.remove();
clearTimeout(timeout);
}
var timeout = setTimeout(done, 15000);
button(top, 'Close', 'btn small', done);
cover.onclick = function (e) {
if (e.target === cover) done();
};
var row = add(card, 'div', undefined, 'power-readout');
var gauge = add(row, 'div', undefined, 'power-circle');
var level = Math.max(0, Math.min(100, info.level));
gauge.style.background = 'conic-gradient(' + (level <= 20 ? palette.batteryWeak : palette.batteryGauge) + ' ' + level + '%,var(--batteryTrack) 0)';
add(gauge, 'strong', info.level < 0 ? '—' : level + '%');
var text = add(row, 'div');
add(text, 'b', info.estimate === 'Learning' ? 'Estimating time left' : info.estimate);
add(text, 'p', info.temperature > 0 ? 'Battery temperature · ' + (info.temperature / 10).toFixed(1) + ' °C' : 'Temperature unavailable', 'note');
add(card, 'p', info.estimate === 'Learning' ? 'Allow at least 10 minutes and a 2% drop on battery.' : 'Manage reminders in Settings → Device → Battery.', 'note');
}
if (panelBridge && panelBridge.powerInfo) {
var indicator = document.getElementById('battery');
indicator.setAttribute('role', 'button');
indicator.setAttribute('tabindex', '0');
indicator.setAttribute('aria-label', 'Battery details');
indicator.onclick = batteryDetails;
indicator.onkeydown = function (e) {
if (e.key === 'Enter' || e.key === ' ') {
e.preventDefault();
batteryDetails();
}
};
document.addEventListener('visibilitychange', function () {
var c = document.getElementById('powerDetails');
if (c && document.hidden) c.remove();
});
}
''' + DEVICE_FORM + r'''
var closeComputer = null;
function desktopSettings(box) {
var token = settingsToken,
interval,
misses = 0,
ack = 0,
tracker = 0,
links = 0,
busy = false,
stamp = 0,
gen = 0;
var card = add(box, 'div', undefined, 'fp-desk'),
running = false,
transport = 'wifi',
lastPulse = 0;
var support = add(box, 'div', undefined, 'fp-desk');
add(support, 'h3', 'Control this tablet');
add(support, 'p', 'Use your computer’s keyboard and mouse across the whole tablet. Authorize full control separately from web pairing.', 'note');
var method = add(support, 'div', undefined, 'fp-methods');
if (panelBridge && panelBridge.tabletSupport) {
button(method, 'Open AnyDesk', 'btn', function () {
if (!present()) return;
if (running || busy) stop();
lockSettings(true);
panelBridge.tabletSupport();
});
}
var instructions = add(support, 'details');
add(instructions, 'summary', 'Wireless and USB instructions');
add(instructions, 'p', 'Wireless · Open AnyDesk on both devices and type the tablet ID on your computer. Approve only your request and the Android screen-sharing prompt. Use the suggested input plugin if supported. End the session inside AnyDesk.');
add(instructions, 'p', 'USB · Connect a data cable. On Windows put FirePanel_Connect.cmd in the official scrcpy folder, run it and choose 2. Approve this computer on the tablet. Close the mirror and disconnect USB when done.');
add(support, 'p', 'AnyDesk manages its own session. The dashboard timer and Stop access apply only to the browser.', 'note');
var status = add(box, 'div', '', 'fp-live');
status.setAttribute('role', 'status');
function present() {
return token === settingsToken && settingsUnlocked && document.body.contains(box) && section === 'Computer' && tab === 'Settings' && !document.hidden;
}
function rest(text) {
clearInterval(interval);
clear(card);
running = false;
busy = false;
gen++;
add(card, 'h3', 'Connect a computer');
add(card, 'p', 'Use the browser to link accounts and calendars, send photos, manage tracker CSVs or change settings.', 'note');
add(card, 'p', 'Access ends when you leave this page, lock Settings or enter Bedtime. The maximum time is five minutes.', 'note');
var methodRow = add(card, 'div', undefined, 'option');
add(methodRow, 'strong', 'Browser connection');
var hint = add(card, 'p', '', 'note');
function select(v) {
transport = v;
hint.textContent = v === 'usb' ? 'Plug the tablet into the PC. Run FirePanel_Connect.cmd and select 1 after starting access.' : 'Connect both devices to the same private network.';
}
segments(methodRow, [['wifi', 'Wi-Fi'], ['usb', 'USB cable']], transport, select, 'Browser connection');
select(transport);
var start = button(card, text ? 'Restart computer access' : 'Start computer access', 'btn primary', function () {
if (!present() || busy) return;
methodRow.style.display = 'none';
busy = true;
start.disabled = true;
start.textContent = 'Checking HTTPS…';
status.textContent = '';
var n = ++gen;
var view = {
theme: document.documentElement.getAttribute('data-theme') || 'Graphite'
};
['noticeClose', 'noticeSeconds', 'clock', 'dateStyle', 'navStyle', 'barStyle', 'layout', 'marks', 'battery', 'layer', 'radius', 'temp', 'wind', 'startup', 'agenda', 'taskSource', 'trelloToday', 'weekStart'].forEach(function (k) {
view[k] = pref[k];
});
saveJson('/api/computer', {
action: 'start',
transport: transport,
token: token,
view: view,
left: Math.ceil((lockDeadline - Date.now()) / 1000)
}, function (r) {
if (n !== gen || !present()) {
stop();
return;
}
busy = false;
if (!r.ok || r.closed) {
rest(r.error || 'Could not open the connection.');
return;
}
ack = 0;
tracker = links = 0;
misses = 0;
running = true;
renderConnection(r);
});
});
status.textContent = text || 'Computer access is off.';
card.appendChild(status);
}
function receive(res) {
if (res.links > links) {
links=res.links;
monthGeneration++;
monthViews={};monthPending={};
delete data.calendar;delete data.trello;delete data.google;delete data.todo;
sync(true);
status.textContent='Connections updated.';
}
if (res.tracker > tracker) {
tracker = res.tracker;
sync(true);
status.textContent = 'Tracker updated.';
}
if (res.rev > ack && res.changes) {
if (res.changes.theme && dashboardThemes[res.changes.theme]) {
applyTheme(res.changes.theme);
profileStore.setItem('fire_theme', res.changes.theme);
var menu = document.querySelector('.theme-select');
if (menu) menu.value = res.changes.theme;
}
Object.keys(res.changes).forEach(function (k) {
if (Object.prototype.hasOwnProperty.call(defaults, k)) pref[k] = res.changes[k];
});
applyPrefs();
tick();
saveView();
enterWeather();
ack = res.rev;
status.textContent = 'Display settings received.';
}
}
function stop() {
if (running || busy) saveJson('/api/computer', {
action: 'stop',
token: token
}, function (r) {
if (r.ok) receive(r);
});
rest('Computer access is off.');
}
function renderConnection(r) {
clear(card);
card.appendChild(status);
var timer = add(card, 'strong', '', 'fp-count');
add(card, 'h3', 'Computer access');
add(card, 'p', r.usb ? '1   Run the Windows USB helper and select 1' : '1   Enter this entire address in your computer browser', 'note');
add(card, 'div', r.url, 'pair-url');
card.scrollIntoView({
block: 'start'
});
var state = add(card, 'p', '', 'fp-stage');
var details = add(card, 'details');
add(details, 'summary', 'Compare the certificate fingerprint');
add(details, 'p', 'Your browser may warn about this local certificate. Compare its SHA-256 fingerprint with the one below before continuing. Stop if they differ.');
add(details, 'code', r.fingerprint);
var trouble = add(card, 'details');
add(trouble, 'summary', 'Page won’t open?');
add(trouble, 'p', r.usb ? 'Use a data cable, approve USB debugging on the tablet and keep the helper window open.' : 'Keep this screen open. Use the entire HTTPS address including the port. Both devices must be on the same private Wi-Fi. Guest isolation or a VPN can block the connection. If Wi-Fi changed, stop and start a new session.');
var note = add(card, 'p', '', 'note'),
code = add(card, 'div', '', 'pair-code');
var end = button(card, 'Stop access', 'btn desk-stop', stop);
card.insertBefore(end, timer);
var fresh=button(card,'New code','btn small',function(){
if(!running||!present()||fresh.disabled)return;
fresh.disabled=true;
var n=++gen;
busy=true;
saveJson('/api/computer',{action:'renew',token:token,ack:ack},function(res){
if(n!==gen||!running)return;
busy=false;
fresh.disabled=false;
update(res);
});
});
card.insertBefore(fresh,details);
card.appendChild(status);
var pending = '',
review = button(card, 'Review photo source', 'btn primary', function () {
if (present() && pending && panelBridge && panelBridge.reviewAlbum) {
var link = pending;
stop();
panelBridge.reviewAlbum(link);
}
});
review.style.display = 'none';
function update(res) {
if (!res.paired) {
pending='';
review.style.display='none';
if (code.hidden) status.textContent='New code ready. Enter it on your computer.';
}
if (res.album && panelBridge && panelBridge.reviewAlbum) {
pending = res.album;
review.style.display = '';
review.textContent = 'Review link from ' + new URL(pending).hostname + ' · ends access';
}
if (res.ok) receive(res);
if (!res.ok || res.closed) {
rest(res.error || 'Connection closed.');
return;
}
stamp = Date.now() + 1000 * res.left;
state.textContent = res.paired ? 'Paired · Browser active' : res.opened ? 'Browser reached · Enter the code' : res.reached ? 'Computer reached tablet · Check the certificate' : 'HTTPS test passed · Waiting for browser';
if (panelBridge && panelBridge.pairingVisible && Date.now() - lastPulse > 8000) {
panelBridge.pairingVisible();
lastPulse = Date.now();
}
note.textContent = res.paired ? 'Connected  ·  One computer with access to Connections' : '2   Enter this one-time code';
code.textContent = res.paired ? '' : res.code.slice(0, 3) + ' ' + res.code.slice(3);
code.hidden = res.paired;
if (!status.textContent) status.textContent = res.paired ? 'Changes apply on this tablet.' : 'Waiting for a computer…';
if (res.paired && (status.textContent === 'Waiting for a computer…' || status.textContent.indexOf('New code ready')===0)) status.textContent = 'Connected. Changes apply on this tablet.';
}
function tickTime() {
var left = Math.max(0, Math.ceil((stamp - Date.now()) / 1000));
timer.textContent = Math.floor(left / 60) + ':' + ('0' + left % 60).slice(-2);
if (!present() || left === 0) {
stop();
return;
}
}
update(r);
tickTime();
if (!running) return;
interval = setInterval(function () {
tickTime();
if (!running || busy) return;
busy = true;
var n = gen;
saveJson('/api/computer', {
action: 'poll',
token: token,
ack: ack
}, function (res) {
if (gen !== n || !running) return;
busy = false;
if (!res.ok && !res.closed && ++misses < 3) {
status.textContent = 'Checking the connection…';
return;
}
if (res.ok && misses) status.textContent = res.paired ? 'Connected. Changes apply on this tablet.' : 'Waiting for a computer…';
misses = 0;
update(res);
});
}, 1300);
}
rest();
closeComputer = function () {
if (running || busy) stop();
};
}
document.addEventListener('visibilitychange', function () {
if (document.hidden && closeComputer) closeComputer();
});
window.addEventListener('pagehide', function () {
if (closeComputer) closeComputer();
});
function inlineDevice(wrap, sectionName) {
if (location.port !== '8787' || !panelBridge || !panelBridge.photoSource) {
var photos = sectionName === 'photos';
if (panelBridge && panelBridge.powerPhotos && (photos || sectionName==='battery')) {
button(wrap,photos?'Open photo memories':'Open battery settings','btn primary',function(){
if(settingsUnlocked && document.body.contains(wrap)) panelBridge.powerPhotos(photos);
});
} else add(wrap,'p','Use the built-in dashboard in Fire Panel to manage this device.','note');
return;
}
var box = add(wrap, 'div', undefined, 'fp-library'),
last = null,
session = settingsToken;
var actions = add(box, 'div'),
body = add(box, 'div'),
msg = add(box, 'div', '', 'fp-live');
msg.setAttribute('role', 'status');
function alive() {
return document.body.contains(box) && settingsUnlocked && session === settingsToken;
}
function refresh(change, done) {
saveJson('/api/computer', {
action: 'device',
token: session,
change: change || null
}, function (r) {
if (!alive()) return;
if (!r.ok || !r.device) {
msg.textContent = r.error || 'Use Fire Panel V7 to edit these options.';
msg.className = 'fp-live fail';
if (done) done(false);
return;
}
last = r.device;
if (done) done(true);
msg.textContent = change ? 'Saved on this tablet.' : '';
msg.className = 'fp-live';
paint();
});
}
function paint() {
clear(actions);
if (!last) return;
deviceForm(body, last, function (k, v, done) {
refresh({
key: k,
value: v
}, done);
}, sectionName);
if (sectionName === 'photos') {
var main = add(actions,'div',undefined,'fp-methods');
button(main,'Manage album','btn primary',function(){
if (alive()) panelBridge.powerPhotos(true);
});
button(main,'Screensaver timing','btn',function(){if(alive())goSettings('Screensaver')});
function sources(title,icon,items) {
sub(actions,title,icon);
var list=add(actions,'div',undefined,'fp-methods');
items.forEach(function(item){
button(list,item[1],'btn',function(){
if (!alive()) return;
if (item[0]==='computer') goSettings('Computer');
else panelBridge.photoSource(item[0]);
});
});
}
sources('On this tablet','Photos',[['gallery','Choose photos'],['files','Choose files'],['zip','ZIP album']]);
sources('QR codes & links','Connections',[['scan','Scan QR'],['qrfile','QR image'],['link','Link / ZIP / API']]);
sources('Albums & transfers','Advanced',[['share','Immich Share'],['immich','Immich'],['google','Google Photos'],['nas','NAS folder'],['computer','Computer']]);
sub(body,'Playback','Timeline');
body.insertBefore(body.lastChild,body.firstChild);
} else if (sectionName === 'saver') {
button(body,'Photo memories','btn',function(){if(alive())goSettings('Photos')});
} else if (sectionName === 'battery') {
add(actions, 'p', 'Low alerts appear on battery, high alerts on power. Temperature depends on Fire OS. The estimate uses recent discharge.', 'note');
}
}
window.refreshPowerCards = function () {
if (alive() && settingsRoot(section) === 'Device') refresh();
};
refresh();
}
function fileSettings(box) {
var inPanel = !!panelBridge,
ready = !!(inPanel && panelBridge.appSettings && panelBridge.userGuide);
var wrap = add(box, 'div', undefined, 'panel-controls');
var hero = add(wrap, 'div', undefined, 'panel-header');
var mark = add(hero, 'div', undefined, 'panel-mark');
mark.innerHTML = symbol('App');
var identity = add(hero, 'div');
var version = '';
try {
version = inPanel && panelBridge.panelVersion ? ' ' + panelBridge.panelVersion() : '';
} catch (e) {}
add(identity, 'strong', 'Fire Panel' + version);
add(identity, 'span', ready ? 'Connected to this tablet' : inPanel ? 'Update to Fire Panel 7' : 'Browser preview');
var tip = add(wrap, 'p', '', 'note');
function command(name) {
if (!settingsUnlocked || tab !== 'Settings' || section !== 'Files') return;
try {
panelBridge[name]();
} catch (e) {
tip.textContent = 'Could not open Fire Panel. Reopen the app and try again.';
}
}
if (!ready) tip.textContent = 'Use Fire Panel on the tablet to open dashboard files.';
if (ready && panelBridge.dashboardFiles) {
var actions = add(wrap, 'div', undefined, 'panel-local');
button(actions, 'Dashboard files', 'btn', function () {
command('dashboardFiles');
});
if (location.port === '8080' && panelBridge.moveDashboard) {
button(actions, 'Copy to Fire Panel', 'btn', function () {
if (!settingsUnlocked || tab !== 'Settings' || section !== 'Files') return;
var values = {};
['fire_theme', 'fire_display_v7', 'fire_cities_v1', 'fire_prayers_v1', 'fire_done_v1', 'fire_notice_v1'].forEach(function (k) {
var v = profileStore.getItem(k);
if (v) values[k] = v;
});
panelBridge.moveDashboard(settingsToken, JSON.stringify(values));
});
}
add(wrap, 'p', location.port === '8080' ? 'External server · Copy settings and history to start inside Fire Panel.' : 'Built-in server · Import a theme or your own dashboard in Dashboard files.', 'note');
}
var guide = add(wrap, 'div', undefined, 'panel-guide');
var copy = add(guide, 'div');
add(copy, 'strong', 'Use your own dashboard');
add(copy, 'p', 'Add Fire Panel links to your web app.', 'note');
if (ready) button(guide, 'User guide', 'btn', function () {
command('userGuide');
});else {
var fallback = add(wrap, 'details', undefined, 'panel-inline');
add(fallback, 'summary', 'Integration instructions');
add(fallback, 'p', 'Set Dashboard URL in Fire Panel to your site. Place these links in its settings menu, then test them in Fire Panel 7.', 'note');
add(fallback, 'pre', '<a href="firepanel://settings">App settings</a>\n<a href="firepanel://guide">User guide</a>');
add(fallback, 'p', 'To hide the floating gear, add this tag to the page head.', 'note');
add(fallback, 'pre', '<meta name="firepanel-settings" content="integrated">');
}
if (ready) add(wrap, 'p', 'Hold two fingers still for two seconds to open the Fire Panel menu.', 'panel-hint');
}
function motionSettings(box) {
if (!panelBridge) return;
var panel = add(box, 'div', undefined, 'option');
var info = add(panel, 'div');
add(info, 'strong', 'Daytime motion wake');
var b = button(panel, '', 'btn small', function () {
panelBridge.motionSettings();
});
window.displayMotion = function () {
b.textContent = panelBridge.motionEnabled() ? 'On' : 'Off';
};
window.displayMotion();
add(info, 'p', 'Wake on motion or touch. Bedtime stops the camera.', 'note');
}
function gitSettings(pane) {
var wrap = add(pane, 'section', undefined, 'github');
var header = add(wrap, 'div', undefined, 'repo-line');
var left = add(header, 'div'),
name = add(left, 'b', 'GitHub'),
stamp = add(left, 'small', 'Loading…');
var check = button(header, 'Check for updates now', 'btn primary', function () {
request(dirty ? 'savecheck' : 'check');
});
var releases = add(wrap, 'div', undefined, 'release-pair');
var dash = add(releases, 'div', undefined, 'release-line'),
dashText = add(dash, 'div');
add(dashText, 'strong', 'Dashboard · v18.1');
var status = add(dashText, 'div', '', 'gh-status');
status.setAttribute('role', 'status');
var install = button(dash, 'Review', 'btn', function () {
if (install.textContent === 'Confirm install') request('install');else {
install.textContent = 'Confirm install';
status.textContent = 'Install ' + stage.label + '? This file will run with Termux permissions.';
}
});
var mode = 'notify',
channel = 'releases',
minutes = 720,
stage = null,
token = settingsToken,
dirty = false,
timer,
loaded = false;
var panel = null,
panelIssue = '',
appRunning = false,
appMessage = '',
build = installedPanel();
var nativeInstall = !!(build && panelBridge && panelBridge.installPanel);
var app = add(releases, 'div', undefined, 'release-line');
var appText = add(app, 'div'),
appTitle = add(appText, 'strong', 'Fire Panel');
var info = add(appText, 'div', '', 'panel-status');
info.setAttribute('role', 'status');
var actions = add(app, 'div', undefined, 'panel-buttons');
var appButton = button(actions, 'Update app', 'btn primary', function () {
appAction(nativeInstall ? 'panel_install' : 'panel_save');
});
var fallback = button(actions, 'Save to Downloads', 'btn', function () {
appAction('panel_save');
});
function showPanel(waiting) {
var label = build ? ' · v' + panelBridge.panelVersion() : '';
appTitle.textContent = 'Fire Panel' + label;
var ready = panel && (!build ? panel.build >= 14 : panel.build > build);
var enabled = ready && !dirty && (nativeInstall || panel.bootstrap);
appButton.hidden = !enabled;
appButton.disabled = waiting || updateBusy;
fallback.hidden = !enabled || !nativeInstall || !panel.bootstrap;
fallback.disabled = appButton.disabled;
appButton.textContent = appRunning ? 'Preparing…' : nativeInstall ? 'Update app' : 'Save to Downloads';
var note = panelIssue || 'Check GitHub to find an app update.';
if (panel) {
var size = (panel.size / 1048576).toFixed(1) + ' MB';
note = ready ? 'v' + panel.version + ' · ' + panel.label + ' · ' + size : 'Up to date · build ' + build;
if (!build && panel.build < 14) note = 'Earlier build on GitHub. Upload FirePanel_V7.1.apk to enable app updates.';
if (ready && !nativeInstall) note += panel.bootstrap ? ' · Open the saved APK once to enable in-app updates.' : ' · Open the signed Fire Panel APK from Downloads to update this viewer.';
if (panelIssue) note += ' · ' + panelIssue;
}
info.textContent = dirty ? 'Save and check the new source.' : appMessage || (waiting ? 'Checking…' : note);
}
function appAction(action) {
if (!panel || dirty || appRunning || token !== settingsToken || !settingsUnlocked) return;
var id = panel.id;
appRunning = true;
appMessage = action === 'panel_save' ? 'Saving to Downloads…' : 'Preparing the installer…';
enable(false);
saveJson('/api/github', {
token: token,
action: action,
id: id
}, function (r) {
appRunning = false;
if (token !== settingsToken || !document.body.contains(wrap)) return;
if (!r.ok) appMessage = r.error || 'Could not prepare the APK. Try again.';else if (r.file) appMessage = 'Saved · Open ' + r.file + ' in Downloads and confirm Update.';else {
try {
panelBridge.installPanel(r.ticket, id);
appMessage = 'Confirm Update in Fire OS. If cancelled, tap Update app again.';
} catch (e) {
appMessage = 'Reopen Fire Panel to retry.';
}
}
enable(false);
});
}
var choices = add(wrap, 'div', undefined, 'gh-options');
var confirm = add(wrap, 'label', undefined, 'trust');
var trust = add(confirm, 'input');
trust.type = 'checkbox';
add(confirm, 'span', 'I trust this repository. Selected updates may run with Termux permissions and access dashboard data.');
var access = add(wrap, 'details', undefined, 'gh-access');
add(access, 'summary', 'Repository & access');
var fields = add(access, 'div', undefined, 'gh-fields');
var repo = field(fields, 'Repository URL', 'text', 'gitRepo', 'https://github.com/owner/repo.git');
var branch = field(fields, 'Branch', 'text', 'gitBranch', 'Auto');
var path = field(fields, 'Dashboard file', 'text', 'gitPath', 'Auto · fire_dashboard.py');
var credential = field(fields, 'Private repository token (optional)', 'password', 'gitCredential', 'Read-only access to this repository');
credential.autocomplete = 'new-password';
credential.setAttribute('autocapitalize', 'none');
var forgetLine = add(access, 'label', undefined, 'trust');
var forget = add(forgetLine, 'input');
forget.type = 'checkbox';
add(forgetLine, 'span', 'Remove saved token');
var resolved = add(access, 'p', '', 'note');
add(access, 'p', 'Attach FirePanel.apk or FirePanel_V7.1.apk to a published release. For commit checks, put the APK in the repository root. Use one APK per release or branch. Cleanup keeps the two newest verified downloads per product in Downloads and FileTransfer.', 'note');
add(access, 'p', 'For private repositories, use a fine-grained token limited to this repository with Contents set to Read-only. It stays in private Termux storage.', 'note');
var row = add(wrap, 'div', undefined, 'gh-end');
var hint = add(row, 'div', undefined, 'note');
var save = button(row, 'Save settings', 'btn', function () {
request('save');
});
function edit() {
dirty = true;
trust.checked = false;
enable(false);
}
function enable(busy) {
var waiting = busy || !loaded || appRunning;
showPanel(waiting);
confirm.hidden = mode !== 'auto';
var confirmNeeded = mode === 'auto' && !trust.checked;
save.disabled = waiting || confirmNeeded || !dirty;
check.disabled = waiting || confirmNeeded || updateBusy;
check.textContent = busy ? 'Checking…' : dirty ? 'Save & check now' : 'Check for updates now';
install.hidden = !stage || dirty;
install.disabled = waiting || updateBusy;
install.textContent = stage ? 'Install v' + stage.version : 'Install';
fields.querySelectorAll('input').forEach(function (e) {
e.disabled = waiting;
});
choices.querySelectorAll('button').forEach(function (e) {
e.disabled = waiting;
});
trust.disabled = forget.disabled = waiting;
hint.textContent = dirty ? 'Unsaved changes' : mode === 'auto' ? 'Dashboard installs after Settings locks. Fire Panel needs your approval.' : mode === 'notify' ? 'New updates need your confirmation.' : 'Use the button above to check manually.';
}
trust.onchange = function () {
enable(false);
};
repo.oninput = branch.oninput = path.oninput = edit;
credential.oninput = function () {
if (credential.value) forget.checked = false;
edit();
};
forget.onchange = function () {
if (forget.checked) credential.value = '';
edit();
};
function draw(c) {
name.textContent = c.repo;
repo.value = 'https://github.com/' + c.repo + '.git';
branch.value = c.branch;
path.value = c.path;
credential.value = '';
credential.placeholder = c.has_token ? 'Saved · leave blank to keep' : 'Read-only token';
forgetLine.hidden = !c.has_token;
forget.checked = false;
mode = c.mode;
minutes = c.minutes;
channel = c.channel;
clear(choices);
function pick(title, opts, value, fn) {
var r = add(choices, 'div', undefined, 'option');
add(r, 'strong', title);
segments(r, opts, value, fn, title);
}
pick('Track', [['releases', 'Releases only'], ['both', 'Releases + commits']], channel, function (v) {
channel = v;
edit();
});
pick('Dashboard', [['off', 'Manual'], ['notify', 'Notify'], ['auto', 'Auto-install']], mode, function (m) {
mode = m;
edit();
});
pick('Check every', [['15', '15 min'], ['30', '30 min'], ['60', '1 h'], ['360', '6 h'], ['720', '12 h'], ['1440', '24 h']], String(minutes), function (n) {
minutes = Number(n);
dirty = true;
enable(false);
});
trust.checked = c.mode === 'auto';
dirty = false;
loaded = true;
}
function request(action) {
clearTimeout(timer);
if (token !== settingsToken || tab !== 'Settings') return;
enable(true);
if (action !== 'get') status.textContent = 'Working…';
var obj = {
token: token,
action: action,
id: stage && stage.id
};
if (action === 'save' || action === 'savecheck') {
Object.assign(obj, {
mode: mode,
channel: channel,
repo: repo.value,
branch: branch.value,
path: path.value,
minutes: minutes,
trust: trust.checked,
credential: credential.value,
forget: forget.checked
});
}
if (action === 'install') updateBusy = true;
saveJson('/api/github', obj, function (c) {
if (action === 'install') {
if (c.ok) {
setTimeout(function () {
waitForUpdate(c.target, 0);
}, 1200);
return;
}
updateBusy = false;
}
if (!document.body.contains(wrap)) return;
if (!c.ok) {
status.textContent = c.error || 'Could not check GitHub.';
enable(false);
return;
}
if (action === 'save' || action === 'savecheck' || !loaded) draw(c);
stage = c.pending;
panel = c.panel;
panelIssue = c.panel_message;
appMessage = '';
resolved.textContent = c.resolved ? 'Following ' + c.resolved : 'Leave both fields blank to detect the default branch and dashboard file.';
status.textContent = c.busy ? c.channel === 'releases' ? 'Checking published releases…' : 'Checking releases and commits…' : c.message;
stamp.textContent = (c.checked ? 'Last check · ' + c.checked : 'No checks yet') + (c.next_check ? '   /   Next · ' + c.next_check : '');
enable(c.busy);
if (c.busy) timer = setTimeout(function () {
if (document.body.contains(wrap) && !dirty) request('get');
}, 950);else checkUpdate();
});
}
enable(true);
request('get');
}
var updatePage = 'github';
function renderUpdatePane(pane) {
var tabs = add(pane, 'div', undefined, 'update-tabs');
var pages = {
github: add(pane, 'div'),
local: add(pane, 'div'),
fire: add(pane, 'div')
};
function show(k) {
updatePage = k;
Object.keys(pages).forEach(function (id) {
pages[id].hidden = id !== k;
});
if (k === 'fire' && window.displayGuard) window.displayGuard();
if (k === 'local') checkUpdate();
}
segments(tabs, location.port === '8787' ? [['github', 'GitHub'], ['fire', 'Fire OS']] : [['github', 'GitHub'], ['local', 'Downloads'], ['fire', 'Fire OS']], updatePage, show, 'Update source');
gitSettings(pages.github);
var local = pages.local;
var line = add(local, 'div', undefined, 'update-version');
add(line, 'strong', 'Installed dashboard');
add(line, 'span', 'Checking…').id = 'updateCurrent';
add(local, 'p', '', 'update-detail').id = 'updateDetail';
add(local, 'p', 'Save fire_dashboard_vNN.py in the Fire tablet’s Download folder. Local files always require your approval.', 'note');
var row = add(local, 'div', undefined, 'row wrap update-controls');
button(row, 'Check Downloads', 'btn', checkUpdate).id = 'updateCheck';
button(row, 'Install update', 'btn primary', installUpdate).id = 'updateInstall';
button(row, 'Cancel', 'btn', function () {
updateConfirm = '';
paintUpdate();
}).id = 'updateCancel';
add(pane, 'p', '', 'note').id = 'updateResult';
paintUpdate();
showFire(pages.fire);
show(updatePage);
}
var handlePin = null,
fromTab = 'Home';
function showGate() {
var root = add(content, 'section', undefined, 'pin-screen');
root.setAttribute('aria-label', 'Dashboard settings');
var top = add(root, 'div', undefined, 'pin-top');
var back = button(top, undefined, 'pin-back', close);
back.innerHTML = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 5l-7 7 7 7"/></svg>Back';
var clock = add(top, 'span', headerTime(new Date()), 'pin-clock');
var grid = add(root, 'div', undefined, 'pin-grid'),
left = add(grid, 'div', undefined, 'pin-info');
var emblem = add(left, 'div', undefined, 'pin-icon');
emblem.innerHTML = symbol('PIN');
var label = add(left, 'div', 'Dashboard settings', 'pin-label');
var title = add(left, 'h1');
var dots = add(left, 'div', undefined, 'pin-dots');
dots.setAttribute('role', 'status');
var note = add(left, 'div', '', 'pin-note');
note.setAttribute('aria-live', 'polite');
var right = add(grid, 'div', undefined, 'pin-pad');
var digits = '',
first = '',
message = '',
sending = false;
function close() {
if (sending) return;
if (first) {
first = '';
digits = '';
message = '';
paint();
return;
}
if (lockScope === 'advanced' && pinSet) {
section = lastPublic;
render();
return;
}
tab = fromTab;
lockSettings(false);
render();
}
function paint() {
title.textContent = pinSet ? 'Enter PIN' : first ? 'Confirm PIN' : 'Create PIN';
clear(dots);
for (var i = 0; i < Math.max(pinSet && pref.autoPIN === 'on' ? pinLength : 0, 6, digits.length); i++) add(dots, 'i', undefined, i < digits.length ? 'filled' : '');
dots.setAttribute('aria-label', digits.length + ' digits entered');
note.textContent = message || (first ? 'Enter the same PIN again.' : pinSet ? 'Enter your settings PIN to continue.' : 'Choose a PIN with 6 to 12 digits.');
note.className = 'pin-note' + (message ? ' pin-error' : '');
submit.disabled = digits.length < 6 || sending;
submit.firstChild.textContent = sending ? 'Checking…' : pinSet ? 'Unlock settings' : first ? 'Save PIN' : 'Continue';
}
function key(k) {
if (sending) return;
message = '';
if (k === 'Backspace') digits = digits.slice(0, -1);else if (k === 'Clear') digits = '';else if (k === 'Enter') {
if (digits.length < 6) {
message = 'Enter at least 6 digits.';
paint();
return;
}
if (!pinSet && !first) {
first = digits;
digits = '';
paint();
return;
}
if (!pinSet && first !== digits) {
message = 'PINs differ. Repeat the first PIN or go back.';
digits = '';
paint();
return;
}
sending = true;
paint();
saveJson('/api/settings/' + (pinSet ? 'unlock' : 'set-pin'), pinSet ? {
pin: digits
} : {
new_pin: digits
}, function (r) {
if (r.ok) pinLength = digits.length;
digits = '';
sending = false;
if (!document.body.contains(root)) {
if (r.token) saveJson('/api/settings/lock', {
token: r.token
}, function () {});
return;
}
if (r.ok) {
first = '';
pinSet = true;
opened(r);
return;
}
message = r.error || 'Try again.';
paint();
});
return;
} else if (digits.length < 12 && /^[0-9]$/.test(k)) {
digits += k;
if (pinSet && pref.autoPIN === 'on' && pinLength >= 6 && digits.length === pinLength) {
key('Enter');
return;
}
}
paint();
}
['1', '2', '3', '4', '5', '6', '7', '8', '9', 'Clear', '0', 'Backspace'].forEach(function (k) {
var b = button(right, k, 'pin-key' + (k.length > 1 ? ' pin-fn' : ''), function () {
key(k);
});
if (k === 'Backspace') {
b.setAttribute('aria-label', 'Backspace');
b.innerHTML = '<svg width="30" height="26" viewBox="0 0 28 24" fill="none" stroke="currentColor" stroke-linejoin="round" stroke-linecap="round" stroke-width="1.7"><path d="M11 4h13a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H11L2 12Z M14 9l6 6m-6 0 6-6"/></svg>';
}
});
var submit = button(right, undefined, 'pin-submit', function () {
key('Enter');
});
add(submit, 'span');
add(submit, 'span', '→', 'pin-arr').setAttribute('aria-hidden', 'true');
paint();
handlePin = function (e) {
if (e.ctrlKey || e.metaKey || e.altKey) return;
if (e.key === 'Escape') {
e.preventDefault();
close();
return;
}
if (e.key === 'Enter' && e.target.tagName === 'BUTTON' && !digits) return;
if (/^[0-9]$/.test(e.key) || e.key === 'Enter' || e.key === 'Backspace' || e.key === 'Delete') {
e.preventDefault();
if (!e.repeat) key(e.key === 'Delete' ? 'Clear' : e.key);
}
};
}
document.addEventListener('keydown', function (e) {
if (handlePin) handlePin(e);
});
// Each route has one parent. Only the active page mounts or reads account state.
var settingsGroups = {
Device: [
['Screensaver','Timeline','Screensaver','Idle clock and slideshow timing'],
['Photos','Photos','Photos','Albums, QR codes and playback'],
['Bedtime','Night','Bedtime','Sleep and power return'],
['Battery','Battery','Battery','Charge and temperature alerts']
],
Advanced: [
['Native','App','Open app settings','Fire Panel, camera and startup'],
['PIN','PIN','PIN & lock','Access, timeout and security'],
['Computer','Advanced','Connect a computer','Link services, transfer files and edit settings'],
['Connections','Connections','Connections','Calendars, tasks and Trello'],
['Updates','Updates','Updates','Dashboard, app and Fire OS'],
['Tracker','Tracker','Tracker data','Preview and import CSV files'],
['Files','Display','Dashboard files & guide','Local files and custom dashboards']
],
Connections: [
['Sources','Tracker','Task sources','Choose what appears on Home'],
['Feeds','Calendar','Google Calendars','Add and remove calendar feeds'],
['Google','Connections','Google Tasks','Link a task account'],
['Microsoft','App','Microsoft To Do','Lists and synced check-offs'],
['Board','Trello','Trello','Board and read-only credentials']
]
};
var settingsPages={};
Object.keys(settingsGroups).forEach(function(parent){
settingsGroups[parent].forEach(function(item){
settingsPages[item[0]]={parent:parent,icon:item[1],name:item[2],description:item[3]};
});
});
function settingsRoot(dest) {
while (settingsPages[dest]) dest=settingsPages[dest].parent;
return dest;
}
function goSettings(dest) {
section=dest;
if(!advanced(dest)) lastPublic=dest;
content.scrollTop=0;
render();
}
function settingsLinks(parent,rows) {
var links=add(parent,'div',undefined,'settings-links');
rows.forEach(function(item){
var dest=item[0],page=settingsPages[dest];
var link=button(links,undefined,'settings-link',function(){
if (!document.body.contains(links)) return;
if (dest==='Native') {
if (!settingsUnlocked || tab!=='Settings' || section!=='Advanced') return;
try {
if (panelBridge && panelBridge.appSettings) { panelBridge.appSettings(); return; }
} catch (e) {}
info.textContent='Open this dashboard inside Fire Panel on the tablet.';
return;
}
goSettings(dest);
});
link.dataset.page=dest;
link.setAttribute('aria-label',page.name);
add(link,'i').innerHTML=symbol(page.icon);
var words=add(link,'span');
add(words,'b',page.name);
var info=add(words,'small',dest==='Native' && !(panelBridge && panelBridge.appSettings)?'Available inside Fire Panel':page.description);
add(link,'em',!settingsUnlocked && advanced(dest)?'PIN':'›');
});
}
function renderSettings() {
if (closeComputer) {closeComputer();closeComputer=null;}
window.refreshPowerCards=window.displayMotion=null;
if (needPin()) {showGate();return;}
var wrap=add(content,'div',undefined,'control-room');
var head=add(wrap,'div',undefined,'control-head');
add(head,'h2','Settings');
if(settingsUnlocked) button(head,'Lock settings','btn small',function(){lockSettings(true)});
else button(head,'Unlock advanced','btn small',function(){goSettings('Advanced')});
var grid=add(wrap,'div',undefined,'controls-grid');
var menu=add(grid,'nav',undefined,'setting-menu'),box=card(grid,null,'setting-pane');
menu.setAttribute('aria-label','Settings sections');
var root=settingsRoot(section);
['Display','Calendar','Weather','Faith','Device','Advanced'].forEach(function(t){
var b=button(menu,undefined,root===t?'current':'',function(){if(section!==t) goSettings(t)});
b.dataset.tab=t;
if(root===t)b.setAttribute('aria-current','page');
add(b,'span').innerHTML=symbol(t);
add(b,'b',t);
if(!settingsUnlocked && advanced(t)){
b.classList.add('locked-pane');
b.setAttribute('aria-label',t+' · PIN required');
add(b,'i').innerHTML=symbol('PIN');
}
});
var pane=add(box,'div',undefined,'subpane'),page=settingsPages[section];
var heading=add(pane,'div',undefined,'settings-heading');
if(page) button(heading,'‹ '+page.parent,'btn small',function(){goSettings(page.parent)});
add(heading,'h2',page?page.name:section);
var note=add(wrap,'div','','note');
note.id='prefNote';
note.setAttribute('role','status');
if(settingsGroups[section]){
settingsLinks(pane,settingsGroups[section]);
if(section==='Device' && panelBridge && panelBridge.motionSettings && panelBridge.motionEnabled) motionSettings(pane);
return;
}
if(root==='Device') return inlineDevice(pane,section==='Screensaver'?'saver':section.toLowerCase());
switch(section){
case 'Display': return displaySettings(pane);
case 'Calendar':
sub(pane,'Month & week','Calendar');
option(pane,'Week view starts on','weekStart',[['sun','Sunday'],['mon','Monday']]);
option(pane,'Agenda spacing','agenda',[['relaxed','Relaxed'],['compact','Compact']]);
option(pane,'Home habit marks','marks',toggle);
sub(pane,'Calendars & tasks','Connections');
settingsLinks(pane,settingsGroups.Connections.slice(0,2));
return;
case 'Faith': return faithSettings(pane);
case 'Weather': return weatherSettings(pane);
case 'Computer': return desktopSettings(pane);
case 'Files': return fileSettings(pane);
case 'PIN': return pinSettings(pane);
case 'Updates': return renderUpdatePane(pane);
case 'Tracker':
renderCSV(pane);
button(pane,'Export via computer','btn small',function(){goSettings('Computer')});
return;
case 'Feeds': return calendarFeeds(pane);
case 'Google': return googleTasks(pane);
case 'Microsoft': todoSetup(pane);return completionSettings(pane);
case 'Board': return boardSettings(pane);
case 'Sources': return taskSources(pane);
}
}
var toggle=[['show','Show'],['hide','Hide']];
function sub(p,t,icon) {
var h=add(p,'h3',undefined,'subhead fp-heading');
add(h,'i').innerHTML=symbol(icon);
add(h,'span',t);
}
function displaySettings(disp) {
themePicker(disp);
sub(disp, 'Startup & navigation','Display');
option(disp, 'Open on', 'startup', [['Home', 'Home'], ['Calendar', 'Calendar'], ['Weather', 'Weather'], ['Tracker', 'Tracker']]);
option(disp, 'Sidebar', 'navStyle', [['full', 'Icons + labels'], ['icons', 'Icons only']]);
sub(disp, 'Status bar','Timeline');
option(disp, 'Date', 'dateStyle', [['long', 'Full'], ['short', 'Short'], ['off', 'Hide']]);
option(disp, 'Clock format', 'clock', [['auto', 'Device'], ['12', '12 h'], ['24', '24 h']]);
option(disp, 'Refresh & sleep', 'barStyle', [['both', 'Icons + text'], ['icons', 'Icons only']]);
option(disp, 'Battery indicator', 'battery', toggle);
option(disp, 'Refresh animation', 'motion', [['on', 'On'], ['off', 'Off']]);
sub(disp, 'Home','Home');
option(disp, 'Home layout', 'layout', [['wide', 'Wider progress'], ['even', 'Equal tiles']]);
}
function weatherSettings(weather) {
add(weather,'p','Centred on Muscat · Gulf Standard Time','note');
sub(weather, 'When Weather opens','Weather');
option(weather, 'Starting layer', 'layer', [['rain', 'Rain'], ['chance', 'Precip. %'], ['wind', 'Wind'], ['temp', 'Temperature']]);
option(weather, 'Map radius', 'radius', scales);
option(weather, 'Forecast time', 'forecast', [['0', 'Now'], ['1', '+1 h'], ['3', '+3 h'], ['6', '+6 h'], ['12', '+12 h']]);
add(weather, 'p', 'Precipitation probability starts at the next hour when Now is selected.', 'note');
option(weather, 'City values', 'values', toggle);
option(weather, 'Map colours', 'intensity', [['soft', 'Soft'], ['normal', 'Normal'], ['bold', 'Bold']]);
sub(weather, 'Units','Thermometer');
option(weather, 'Temperature', 'temp', [['C', '°C'], ['F', '°F']]);
option(weather, 'Wind speed', 'wind', [['km/h', 'km/h'], ['m/s', 'm/s'], ['mph', 'mph']]);
}
function boardSettings(integrations) {
var forms = add(integrations, 'div', undefined, 'settings-grid');
var left = add(forms, 'div', undefined, 'stack');
var right = add(forms, 'div', undefined, 'stack');
field(left, 'Trello board ID / short link', 'text', 'cfgBoard', 'Leave blank to keep current value');
field(right, 'Trello API key', 'password', 'cfgKey', 'Leave blank to keep current value');
field(right, 'Trello read-only token', 'password', 'cfgToken', 'Leave blank to keep current value');
var msg = add(integrations, 'div', '');
var row = add(integrations, 'div', undefined, 'row wrap');
var saveBtn = add(row, 'button', 'Save Trello', 'btn primary');
saveBtn.onclick = function () {
saveJson('/api/settings/update', {
token: settingsToken,
trello_board: document.getElementById('cfgBoard').value,
trello_key: document.getElementById('cfgKey').value,
trello_token: document.getElementById('cfgToken').value
}, function (r) {
if (r.ok) {
msg.textContent = 'Saved. Refreshing data…';
msg.className = 'success';
monthGeneration++;
monthViews = {};
monthPending = {};
sync(true);
if(!document.body.contains(forms)) return;
document.getElementById('cfgBoard').value = '';
document.getElementById('cfgKey').value = '';
document.getElementById('cfgToken').value = '';
} else {
msg.textContent = r.error || 'Save failed.';
msg.className = 'error';
}
});
};
}
function pinSettings(pinCard) {
scopePicker(pinCard);
option(pinCard, 'Auto-submit PIN', 'autoPIN', [['on', 'On'], ['off', 'Off']]);
add(pinCard, 'p', 'Automatically check the PIN after the last digit. The PIN length is learned on the first successful unlock.', 'note');
option(pinCard, 'Lock after', 'lockAfter', [['60', '1 min'], ['120', '2 min'], ['300', '5 min']]);
sub(pinCard, 'Change PIN','PIN');
field(pinCard, 'Current PIN', 'password', 'oldPin', 'Required');
field(pinCard, 'New PIN', 'password', 'nextPin', '6–12 digits');
field(pinCard, 'Confirm new PIN', 'password', 'nextPin2', 'Repeat new PIN');
var msg2 = add(pinCard, 'div', '');
var pinBtn = add(pinCard, 'button', 'Change PIN', 'btn wide');
pinBtn.onclick = function () {
var oldp = document.getElementById('oldPin').value;
var n1 = document.getElementById('nextPin').value;
var n2 = document.getElementById('nextPin2').value;
if (!/^\d{6,12}$/.test(n1)) {
msg2.textContent = 'New PIN must contain 6–12 digits.';
msg2.className = 'error';
return;
}
if (n1 !== n2) {
msg2.textContent = 'New PINs do not match.';
msg2.className = 'error';
return;
}
saveJson('/api/settings/change-pin', {
token: settingsToken,
pin: oldp,
new_pin: n1
}, function (r) {
if (r.ok) {
pinLength = n1.length;
lockSettings(true);
} else {
msg2.textContent = r.error || 'PIN change failed.';
msg2.className = 'error';
}
});
};
}
function render() {
if (tab !== 'Weather' && (mapWorker || lastRaster)) releaseMap();
if (closeComputer && tab !== 'Settings') {
closeComputer();
closeComputer = null;
}
handlePin = null;
queueReminder();
document.body.classList.toggle('pin-active', tab === 'Settings' && needPin());
if (dateObserver) {
dateObserver.disconnect();
dateObserver = null;
}
relayout = null;
renderTabs();
clear(content);
syncText();
switch (tab) {
case 'Home': return renderHome();
case 'Faith': return renderFaith(false);
case 'Calendar': return calendarView==='Week' ? renderWeek() : calendarView==='Timeline' ? renderTimeline() : renderCalendar();
case 'Weather': return renderAtlas();
case 'Trello': return renderTrello();
case 'Tracker': return renderTracker();
case 'AI': return renderAI();
default: return renderSettings();
}
}
function renderQuiet() {
var top = content.scrollTop;
var panels = content.querySelectorAll('.home-grid>.card,.trello-board,.agenda-scroll,.month-card,.place-list,.week-scroll,.timeline-chart');
var offsets = [];
for (var i = 0; i < panels.length; i++) offsets.push([panels[i].scrollTop, panels[i].scrollLeft]);
render();
content.scrollTop = top;
panels = content.querySelectorAll('.home-grid>.card,.trello-board,.agenda-scroll,.month-card,.place-list,.week-scroll,.timeline-chart');
for (var j = 0; j < panels.length && j < offsets.length; j++) {
panels[j].scrollTop = offsets[j][0];
panels[j].scrollLeft = offsets[j][1];
}
}
var minuteKey = '',
clockStyle = '',
displayPaused = false,
clockTimer;
function screenActive() {
if (document.hidden) return false;
try {
return !window.FirePanel || !window.FirePanel.dashboardActive || window.FirePanel.dashboardActive();
} catch (e) {
return true;
}
}
function scheduleClock() {
clearTimeout(clockTimer);
if (displayPaused || document.hidden) return;
clockTimer = setTimeout(function () {
tick();
scheduleClock();
}, 60030 - Date.now() % 60000);
}
function displayStateChanged() {
if (!screenActive()) {
displayPaused = true;
clearTimeout(clockTimer);
releaseMap();
return;
}
if (!displayPaused) return;
displayPaused = false;
tick();
scheduleClock();
sync(false);
checkUpdate();
batteryPoll();
if (tab === 'Weather') {
loadMap(false);
renderQuiet();
}
}
function tick() {
var d = new Date();
var m = dateKey(d) + ' ' + localTime(d);
var style = pref.clock + '|' + pref.dateStyle;
if (m === minuteKey && style === clockStyle) return;
clockStyle = style;
// Keep the existing Home, Calendar and Timeline nodes, including scroll and focus.
var rollover = minuteKey && minuteKey.slice(0,10) !== m.slice(0,10);
if (minuteKey && minuteKey !== m && (tab === 'Faith' ||
(rollover && (['Home','Calendar'].indexOf(tab) >= 0 ||
(tab === 'Tracker' && !trackerDirty))))) renderQuiet();
minuteKey = m;
document.getElementById('clock').textContent = headerTime(d);
var pc = document.querySelector('.pin-clock');
if (pc) pc.textContent = headerTime(d);
document.getElementById('date').textContent = d.toLocaleDateString([], pref.dateStyle === 'short' ? {
weekday: 'short',
day: 'numeric',
month: 'short'
} : {
weekday: 'long',
day: 'numeric',
month: 'long',
year: 'numeric'
});
if (!rollover && (tab === 'Home' || tab === 'Calendar' && calendarView === 'Timeline')) updateProgress();
}
var stateTag = '',
manualBusy = false,
stateRequest = null;
window.addEventListener('pageshow', function (e) {
if (e.persisted) location.reload();
});
document.addEventListener('visibilitychange', displayStateChanged);
function sync(force, done) {
if (manualBusy && !done) return;
if (stateRequest) {
if (!force) return;
stateRequest.abort();
}
var xhr = stateRequest = new XMLHttpRequest();
xhr.onloadend = function () {
if (stateRequest === xhr) stateRequest = null;
};
xhr.open('GET', '/api/state' + (done ? '?refresh=1&t=' + Date.now() : force ? '?t=' + Date.now() : ''));
xhr.timeout = 45000;
if (!force && stateTag) xhr.setRequestHeader('If-None-Match', stateTag);
xhr.onload = function () {
if (stateRequest !== xhr || xhr.status === 304) return;
if (xhr.status === 423) {
location.replace('/');
return;
}
if (xhr.status === 200) {
try {
var payload = JSON.parse(xhr.responseText);
var tag = xhr.getResponseHeader('ETag');
if (force || !tag || tag !== stateTag) {
stateTag = tag || '';
data = payload.data || {};
var scope = payload.meta.lock_scope === 'advanced' ? 'advanced' : 'all';
var changed = pinSet !== !!payload.meta.pin_set || !settingsUnlocked && scope !== lockScope;
if (!settingsUnlocked) lockScope = scope;
var firstHabits = !habitState.start;
var habitsChanged = JSON.stringify(habitState) !== JSON.stringify(payload.meta.habits || habitState);
if (!habitBusy) habitState = payload.meta.habits || habitState;
pinSet = !!payload.meta.pin_set;
pinLength = payload.meta.pin_length || 0;
syncText();
if (tab !== 'Settings' && tab !== 'Tracker' && tab !== 'Weather' || tab === 'Weather' && !batches[radius] && !displayPaused || changed || tab === 'Tracker' && firstHabits || tab === 'Tracker' && habitsChanged && !habitBusy && !trackerDirty && document.activeElement.tagName !== 'INPUT' && document.activeElement.tagName !== 'TEXTAREA') renderQuiet();
}
if (done) done(!payload.meta.refresh_pending && Object.keys(payload.data || {}).every(function (k) {
return ['ok', 'unconfigured', 'not_configured', 'missing'].indexOf(payload.data[k].state) >= 0;
}));
} catch (e) {
if (done) done(false);
}
} else if (done) done(false);
};
xhr.onerror = xhr.ontimeout = function () {
if (done) done(false);
};
xhr.send();
}
var browserBattery = false;
function showBattery(level, charging) {
var known = typeof level === 'number' && isFinite(level) && level >= 0 && level <= 100;
var fill = document.getElementById('batteryFill');
fill.style.width = (known ? level : 0) + '%';
fill.style.background = known && level <= 15 ? 'var(--batteryLow)' : 'var(--batteryOk)';
var reading = document.getElementById('batteryText');
reading.textContent = known ? Math.round(level) + '%' : '—%';
if (charging === true) reading.insertAdjacentHTML('beforeend', '<svg aria-hidden="true" style="vertical-align:middle;margin-left:3px" height="16" width="11" viewBox="0 0 12 18" fill="var(--batteryOk)"><path d="M7 0 0 10h5l-1 8 8-11H7Z"/></svg>');
document.getElementById('battery').title = known ? charging === true ? 'Charging' : 'Battery level' : 'Battery reading unavailable';
}
function batteryPoll() {
var panel = nativePower();
if (panel && panel.level >= 0) {
browserBattery = true;
showBattery(panel.level, panel.plugged);
if (window.refreshPowerCards) window.refreshPowerCards();
return;
}
if (browserBattery) return;
var x = new XMLHttpRequest();
x.open('GET', '/api/battery');
x.onload = function () {
try {
var b = JSON.parse(x.responseText);
if (!browserBattery) showBattery(b.level, b.charging);
} catch (e) {}
};
x.send();
}
if (!(panelBridge && panelBridge.powerInfo) && navigator.getBattery) {
try {
navigator.getBattery().then(function (b) {
function read() {
if (typeof b.level === 'number' && isFinite(b.level)) {
browserBattery = true;
showBattery(b.level * 100, b.charging);
}
}
read();
b.addEventListener('levelchange', read);
b.addEventListener('chargingchange', read);
}, batteryPoll);
} catch (e) {
batteryPoll();
}
}
batteryPoll();
document.getElementById('settingsBtn').onclick = function () {
if (tab === 'Settings') {
lockSettings(false);
tab = 'Home';
} else {
fromTab = tab;
tab = 'Settings';
section = lastPublic = 'Display';
}
content.scrollTop = 0;
render();
};
var refreshTimer;
document.getElementById('refreshBtn').onclick = function () {
if (manualBusy) return;
if (tab === 'Faith') {
clear(content);
renderFaith(true);
}
manualBusy = true;
clearTimeout(refreshTimer);
var b = this,
l = document.getElementById('refreshLabel');
b.disabled = true;
b.className = 'btn small refreshing';
l.textContent = 'Syncing…';
var started = Date.now();
if (tab === 'Calendar') requestVisibleMonths(true);
if (tab === 'Weather') {
loadMap(true);
renderQuiet();
}
batteryPoll();
sync(true, function (ok) {
setTimeout(function () {
manualBusy = false;
b.disabled = false;
b.className = 'btn small ' + (ok ? 'refresh-ok' : 'refresh-error');
l.textContent = ok ? 'Updated' : 'Check sync';
refreshTimer = setTimeout(function () {
b.className = 'btn small';
l.textContent = 'Refresh';
}, 2500);
}, Math.max(0, 500 - (Date.now() - started)));
});
};
document.getElementById('updateBadge').onclick = openUpdates;
if (tabs.indexOf(pref.startup) >= 0) tab = pref.startup;
if (tab === 'Weather') enterWeather();
applyPrefs();
tick();
render();
checkUpdate();
sync(true);
beginReminders();
scheduleClock();
setTimeout(function () {
if (!document.hidden && !displayPaused) sync(false);
}, 2000);
// One scheduler for nonessential background work. Keep PIN expiry and pairing independent.
var pollStep = 0;
setInterval(function () {
if (displayPaused || document.hidden) return;
sync(false);
if (++pollStep % 3 === 0) checkUpdate();
if (pollStep % 6 === 0) {
batteryPoll();
if (tab === 'Weather') loadMap(false);
}
}, 10000);
})();</script></body></html>'''


# Themes are data only. Never insert user CSS, markup or JavaScript.
# Theme defaults are generated from the six editable JSON packs.
BASE_COLORS = {'bg': '#0b0c10', 'panel': '#17191f', 'panel2': '#242832', 'line': '#3a414d', 'text': '#ffffff', 'muted': '#c0c8d4', 'blue': '#9bc3ff', 'blue2': '#234c83', 'good': '#82e4b3', 'warn': '#ffcf70', 'danger': '#ff9299', 'header': '#101217', 'rail': '#111318', 'tile': '#1b1e25', 'accent': '#305681', 'outline': '#658bb8', 'icon': '#9bc3ff', 'navIcon': '#ffffff', 'activeIcon': '#ffffff', 'pinIcon': '#9bc3ff', 'prayerIcon': '#9bc3ff', 'dayRing': '#9bc3ff', 'monthRing': '#82e4b3', 'yearBar': '#c6afff', 'ringTrack': '#3a414d', 'batteryOk': '#82e4b3', 'batteryLow': '#ff9299', 'batteryGauge': '#82e4b3', 'batteryWeak': '#ffcf70', 'batteryTrack': '#3a414d', 'trackBlue': '#92bafa', 'trackRed': '#ec979f', 'avoidCell': '#1c304a', 'slipCell': '#372228', 'avoidText': '#a7caf5', 'slipText': '#f4abb4', 'redwash': '#40222d', 'shadow': '#000000', 'shade': '#05070b', 'glow': '#9bc3ff', 'onMap': '#ffffff', 'mapText': '#e3f3ff', 'mapCenter': '#123750', 'mapEdge': '#0b2034', 'mapLand': '#263c49', 'mapCoast': '#4c7081', 'mapBorder': '#55717d', 'mapRadius': '#74d9ea', 'mapLabel': '#122337', 'mapOutline': '#65829b', 'mapFocus': '#22486c', 'mapFocusLine': '#98cafa', 'mapGrid': '#82cfff', 'mapGridText': '#b1e8ff', 'mapPath': '#9cbcca', 'mapShadow': '#15364e', 'windLine': '#e5fbff', 'windTip': '#edffff', 'rainCloud': '#e0f4ff', 'rainDrop': '#bceaff', 'sun': '#ffd17c', 'sunCore': '#ffc26b', 'moon': '#ffe4a0', 'star': '#fff3bc', 'cloud': '#c9e6ff', 'cloudShade': '#94bfe9', 'rain': '#64d6ff', 'storm': '#ffcf70', 'fog': '#bce2fc', 'snow': '#e1f6ff', 'wxUnknown': '#c0c8d4', 'wxDry': '#aabeca', 'wxRain': '#65d4ff', 'wxHeavy': '#d3a2ff', 'wxCalm': '#7ce3c2', 'wxBreeze': '#ffce77', 'wxGale': '#ff9d8e', 'wxCold': '#87d7ff', 'wxWarm': '#ffcf83', 'wxHot': '#ff977e', 'sleepBg': '#000000', 'wakeText': '#8193ac', 'wakePanel': '#090e14', 'wakeLine': '#243142', 'photoMat': '#111111', 'tempStop0': '#7357cf', 'tempStop1': '#4684f0', 'tempStop2': '#2bc2ce', 'tempStop3': '#55c597', 'tempStop4': '#f0cf5b', 'tempStop5': '#f68244', 'tempStop6': '#e8455b', 'windStop0': '#194a77', 'windStop1': '#1783ae', 'windStop2': '#3bb7a3', 'windStop3': '#84d377', 'windStop4': '#eec850', 'windStop5': '#f87160', 'windStop6': '#e064ca', 'rainStop0': '#1e4975', 'rainStop1': '#3a81f2', 'rainStop2': '#41c7ff', 'rainStop3': '#5be8b1', 'rainStop4': '#fed251', 'rainStop5': '#ea8194', 'rainStop6': '#b565f7', 'chanceStop0': '#1e4975', 'chanceStop1': '#3a81f2', 'chanceStop2': '#41c7ff', 'chanceStop3': '#5be8b1', 'chanceStop4': '#fed251', 'chanceStop5': '#ea8194', 'chanceStop6': '#b565f7', 'event1': '#9bc3ff', 'eventBg1': '#333d4e', 'event2': '#82e4b3', 'eventBg2': '#2d443e', 'event3': '#ffbc79', 'eventBg3': '#483b32', 'event4': '#c7a5ff', 'eventBg4': '#3c364e', 'event5': '#ff9299', 'eventBg5': '#483239', 'event6': '#7bd8df', 'eventBg6': '#2c4147', 'faithSky': '#19283e', 'faithNight': '#345887', 'faithDusk': '#cf9371', 'faithHalo': '#ffdd9a', 'faithRise': '#c4d7f1', 'faithNoon': '#ffdc9d', 'faithSet': '#a4c8ff', 'faithPeak': '#1c304b', 'faithHill': '#1c2c42', 'faithLand': '#151e2d', 'faithSun': '#ffe2aa', 'faithNext': '#ffe6ad', 'faithPoint': '#b7d7ff', 'faithLabel': '#162336', 'faithHour': '#b8c7db', 'faithDark': '#24395f', 'faithTwilight': '#536590', 'faithStar': '#ffffff'}
BUNDLED_THEMES = {k:dict(BASE_COLORS,**v) for k,v in {'Glacier': {'bg': '#eaf1f8', 'panel': '#ffffff', 'panel2': '#e1edf9', 'line': '#c5d5e6', 'text': '#142c43', 'muted': '#476079', 'blue': '#145eb5', 'blue2': '#cce4ff', 'good': '#0b786a', 'warn': '#8e5406', 'danger': '#ad3049', 'header': '#f7fbff', 'rail': '#f5faff', 'tile': '#f2f7fd', 'accent': '#c0dcf9', 'outline': '#6e9acb', 'icon': '#145eb5', 'navIcon': '#142c43', 'activeIcon': '#142c43', 'pinIcon': '#145eb5', 'prayerIcon': '#145eb5', 'dayRing': '#145eb5', 'monthRing': '#0b786a', 'yearBar': '#6e9acb', 'ringTrack': '#c5d5e6', 'batteryOk': '#0b786a', 'batteryLow': '#ad3049', 'batteryGauge': '#0b786a', 'batteryWeak': '#8e5406', 'batteryTrack': '#c5d5e6', 'trackBlue': '#3069ab', 'trackRed': '#b64055', 'avoidCell': '#e1eaf7', 'slipCell': '#fae5e6', 'avoidText': '#345a89', 'slipText': '#8e3543', 'redwash': '#ffe2df', 'glow': '#145eb5', 'sun': '#cd6a09', 'sunCore': '#ed971b', 'moon': '#987030', 'star': '#a47124', 'cloud': '#6097cd', 'cloudShade': '#386d9a', 'rain': '#147bb5', 'storm': '#8e5406', 'fog': '#627f9a', 'snow': '#5285b2', 'wxUnknown': '#476079', 'wxDry': '#516e86', 'wxRain': '#036b9b', 'wxHeavy': '#8349ae', 'wxCalm': '#07745b', 'wxBreeze': '#8d5810', 'wxGale': '#a0392f', 'wxCold': '#0c6d9a', 'wxWarm': '#85550d', 'wxHot': '#a42f17', 'event1': '#145eb5', 'eventBg1': '#dee8f5', 'event2': '#0b786a', 'eventBg2': '#ddecea', 'event3': '#964c0d', 'eventBg3': '#f0e6dd', 'event4': '#7148b0', 'eventBg4': '#ebe5f4', 'event5': '#ad3049', 'eventBg5': '#f4e2e6', 'event6': '#10717a', 'eventBg6': '#deebec'}, 'Linen': {'bg': '#f4efe5', 'panel': '#fffdf7', 'panel2': '#f5ecdc', 'line': '#ded1be', 'text': '#352a28', 'muted': '#68564e', 'blue': '#9d4326', 'blue2': '#ffdfc8', 'good': '#286e55', 'warn': '#8a5304', 'danger': '#a73343', 'header': '#fffaf0', 'rail': '#faf5eb', 'tile': '#f8f2e7', 'accent': '#f5d3b5', 'outline': '#c48360', 'icon': '#9d4326', 'navIcon': '#352a28', 'activeIcon': '#352a28', 'pinIcon': '#9d4326', 'prayerIcon': '#9d4326', 'dayRing': '#9d4326', 'monthRing': '#286e55', 'yearBar': '#c48360', 'ringTrack': '#ded1be', 'batteryOk': '#286e55', 'batteryLow': '#a73343', 'batteryGauge': '#286e55', 'batteryWeak': '#8a5304', 'batteryTrack': '#ded1be', 'trackBlue': '#3069ab', 'trackRed': '#b64055', 'avoidCell': '#e1eaf7', 'slipCell': '#fae5e6', 'avoidText': '#345a89', 'slipText': '#8e3543', 'redwash': '#ffe2df', 'glow': '#9d4326', 'sun': '#cd6a09', 'sunCore': '#ed971b', 'moon': '#987030', 'star': '#a47124', 'cloud': '#6097cd', 'cloudShade': '#386d9a', 'rain': '#147bb5', 'storm': '#8a5304', 'fog': '#627f9a', 'snow': '#5285b2', 'wxUnknown': '#68564e', 'wxDry': '#516e86', 'wxRain': '#036b9b', 'wxHeavy': '#8349ae', 'wxCalm': '#07745b', 'wxBreeze': '#8d5810', 'wxGale': '#a0392f', 'wxCold': '#0c6d9a', 'wxWarm': '#85550d', 'wxHot': '#a42f17', 'event1': '#9d4326', 'eventBg1': '#f1e3da', 'event2': '#286e55', 'eventBg2': '#e1e9e0', 'event3': '#964c0d', 'eventBg3': '#f0e4d6', 'event4': '#7148b0', 'eventBg4': '#ebe4ed', 'event5': '#a73343', 'eventBg5': '#f3e1de', 'event6': '#10717a', 'eventBg6': '#dee9e6'}, 'Evergreen': {'bg': '#081410', 'panel': '#10231d', 'panel2': '#1b342a', 'line': '#325046', 'text': '#effbf3', 'muted': '#aacbbb', 'blue': '#80e4ae', 'blue2': '#21563f', 'good': '#74d7d2', 'warn': '#f2c981', 'danger': '#ff9b9e', 'header': '#0c1c16', 'rail': '#0b1914', 'tile': '#152b23', 'accent': '#246047', 'outline': '#488b6b', 'icon': '#80e4ae', 'navIcon': '#effbf3', 'activeIcon': '#effbf3', 'pinIcon': '#80e4ae', 'prayerIcon': '#80e4ae', 'dayRing': '#80e4ae', 'monthRing': '#74d7d2', 'yearBar': '#488b6b', 'ringTrack': '#325046', 'batteryOk': '#74d7d2', 'batteryLow': '#ff9b9e', 'batteryGauge': '#74d7d2', 'batteryWeak': '#f2c981', 'batteryTrack': '#325046', 'glow': '#80e4ae', 'mapCenter': '#134340', 'mapEdge': '#082b2c', 'mapLand': '#21443c', 'mapRadius': '#79e6c4', 'mapLabel': '#103733', 'mapFocus': '#22534a', 'storm': '#f2c981', 'wxUnknown': '#aacbbb', 'event1': '#80e4ae', 'eventBg1': '#284c3b', 'event2': '#74d7d2', 'eventBg2': '#254943', 'eventBg3': '#424330', 'eventBg4': '#363e4c', 'event5': '#ff9b9e', 'eventBg5': '#423c38', 'eventBg6': '#264946', 'faithSky': '#103035', 'faithNight': '#286059', 'faithPeak': '#21534b', 'faithHill': '#173e39', 'faithLand': '#0e2727'}, 'Midnight': {'bg': '#0d0b1a', 'panel': '#19162a', 'panel2': '#282341', 'line': '#3e3859', 'text': '#f5f2ff', 'muted': '#c0bada', 'blue': '#c2a4ff', 'blue2': '#493578', 'good': '#75dcd7', 'warn': '#f7cc92', 'danger': '#ff9fb2', 'header': '#120f21', 'rail': '#130f23', 'tile': '#201c34', 'accent': '#573f88', 'outline': '#8875c9', 'icon': '#c2a4ff', 'navIcon': '#f5f2ff', 'activeIcon': '#f5f2ff', 'pinIcon': '#c2a4ff', 'prayerIcon': '#c2a4ff', 'dayRing': '#c2a4ff', 'monthRing': '#75dcd7', 'yearBar': '#8875c9', 'ringTrack': '#3e3859', 'batteryOk': '#75dcd7', 'batteryLow': '#ff9fb2', 'batteryGauge': '#75dcd7', 'batteryWeak': '#f7cc92', 'batteryTrack': '#3e3859', 'glow': '#c2a4ff', 'mapCenter': '#252c55', 'mapEdge': '#11142c', 'mapLand': '#353950', 'mapRadius': '#a6adff', 'mapLabel': '#1b1c3d', 'mapFocus': '#38366c', 'storm': '#f7cc92', 'wxUnknown': '#c0bada', 'event1': '#c2a4ff', 'eventBg1': '#3c3457', 'event2': '#75dcd7', 'eventBg2': '#2c404e', 'eventBg3': '#49393b', 'eventBg4': '#3e3457', 'event5': '#ff9fb2', 'eventBg5': '#493347', 'eventBg6': '#2e3f50', 'faithSky': '#171735', 'faithNight': '#454885'}, 'Pure Black': {'bg': '#000000', 'panel': '#000000', 'panel2': '#101010', 'line': '#303030', 'muted': '#bcbcbc', 'blue': '#eaeaea', 'blue2': '#242424', 'good': '#a3e6c2', 'warn': '#ffd684', 'danger': '#ff9b9b', 'header': '#000000', 'rail': '#000000', 'tile': '#000000', 'accent': '#303030', 'outline': '#818181', 'icon': '#eaeaea', 'pinIcon': '#eaeaea', 'prayerIcon': '#eaeaea', 'dayRing': '#eaeaea', 'monthRing': '#a3e6c2', 'yearBar': '#818181', 'ringTrack': '#303030', 'batteryOk': '#a3e6c2', 'batteryLow': '#ff9b9b', 'batteryGauge': '#a3e6c2', 'batteryWeak': '#ffd684', 'batteryTrack': '#303030', 'glow': '#eaeaea', 'mapCenter': '#0d1823', 'mapEdge': '#000000', 'mapLand': '#1c232c', 'mapLabel': '#070b0f', 'storm': '#ffd684', 'wxUnknown': '#bcbcbc', 'event1': '#eaeaea', 'eventBg1': '#313131', 'event2': '#a3e6c2', 'eventBg2': '#223029', 'eventBg3': '#362719', 'eventBg4': '#2a2336', 'event5': '#ff9b9b', 'eventBg5': '#362121', 'eventBg6': '#1a2d2f', 'faithSky': '#060910', 'faithLand': '#000000'}}.items()}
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
                options[name]=dict(options.get(name,options['Graphite']),**colors)
            except (OSError,ValueError,KeyError,TypeError,RecursionError):continue
    return options

def dashboard_page():
    options=theme_options()
    palette=json.dumps({n:({k:v for k,v in c.items() if options['Graphite'][k]!=v} if n!='Graphite' else c)
                        for n,c in options.items()},separators=(',',':'))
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
        record_data=vault.read(file.name)
        if record_data is not None and len(str(record_data))<=2*1024*1024:
            data=read_json(file)
            if file==GH_FILE:
                data=dict(data,pending=None,panel=None,seen={},mode='notify' if data.get('mode')=='auto' else data.get('mode','off'))
            items[file.name]=data
    return dict(ok=True,items=items)


def themed_page(template, name=None):
    choices = theme_options()
    if name is None:
        name = read_json(VIEW_FILE).get('fire_theme')
    if not isinstance(name,str):name='Graphite'
    colors = choices.get(name, choices['Graphite'])
    declarations = ''.join('--'+key+':'+value+';' for key,value in colors.items() if '--'+key in template)
    light = sum(bytes.fromhex(colors['bg'][1:])) > 420
    style = ':root{'+declarations+'color-scheme:'+('light' if light else 'dark')+'}'
    if '/*PAIR_THEMES*/' in template:
        compact = {label:{k:v for k,v in values.items() if '--'+k in template}
                   for label, values in choices.items()}
        template = template.replace('/*PAIR_THEMES*/{}',json.dumps(compact,separators=(',',':')))
    return template.replace('</style>', style+'</style>', 1)

COMPUTER_PAGE = r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Fire Panel · Computer access</title><style>
:root{color-scheme:light dark}
*{box-sizing:border-box}body{margin:0;color:var(--text);background:var(--bg);font:16px/1.5 system-ui,sans-serif}
main{max-width:1060px;padding:0 26px 42px;margin:auto}
header,nav,.line{display:flex;align-items:center;gap:12px;flex-wrap:wrap}header{padding:25px 0;border-bottom:1px solid var(--line);font-size:21px}
.grow{flex:1}svg{color:var(--blue);flex:none;vertical-align:middle}
button,.pick,select,input{border-radius:12px;padding:11px 17px;font:inherit;color:inherit;border:1px solid var(--line);background:var(--panel2);font-weight:550;cursor:pointer}
button:hover,.pick:hover{border-color:var(--blue)}button:disabled{opacity:.45;cursor:default}.primary,.active{background:var(--blue2);border-color:var(--outline)}
#pair{margin:clamp(26px,11vh,130px) auto 0;max-width:470px;text-align:center;padding:33px}
section,.card{background:var(--panel);border:1px solid var(--line);padding:24px;border-radius:22px}
h1,h2,h3,p{margin:0}h1{letter-spacing:-.04em;font-size:32px;line-height:1.18;margin:12px 0}
h2{letter-spacing:-.035em;font-size:24px}p{color:var(--muted);margin:8px 0 16px}small{color:var(--blue);font-weight:650;letter-spacing:.13em}
#code{display:block;width:100%;font-size:32px;letter-spacing:.3em;text-align:center;padding:12px 4px 12px 14px;font-variant-numeric:tabular-nums;cursor:text}
#pair button{display:block;width:100%;margin-top:14px}
#message{font-size:15px;min-height:26px;color:var(--good);padding:6px 0;overflow-wrap:anywhere}
#time{color:var(--good);font-size:15px;font-variant-numeric:tabular-nums}nav{margin:23px 0 0;gap:8px}
nav button{background:transparent;border-color:transparent;color:var(--muted)}nav .active{color:var(--text)}
.columns{display:grid;grid-template-columns:minmax(0,1.2fr) minmax(0,1fr);gap:18px;align-items:start}
#drop{border:2px dashed var(--outline);background:var(--panel);text-align:center;padding:46px 10px;border-radius:17px;margin-top:24px}
#drop.over{background:var(--blue2);border-color:var(--blue)}
#progress{width:100%;accent-color:var(--blue);margin-top:15px}
#log{font-size:15px;color:var(--muted);margin:12px 0 0}
#csv,#images{max-width:100%;font-size:14px}
#review{background:var(--panel2);padding:18px;border-radius:15px;margin-top:15px}
#review label{display:block;margin-bottom:12px}
#review input{width:19px;height:19px;vertical-align:middle;accent-color:var(--blue)}
#expired{text-align:center;max-width:510px;margin:12vh auto}
#expired summary{cursor:pointer;color:var(--blue);margin-top:22px}
#newAddress{width:100%;margin-bottom:12px;cursor:text}
#reconnect{min-width:190px}
[hidden]{display:none!important}
@media(max-width:780px){.columns{grid-template-columns:1fr}main{padding:0 12px}section,.card{padding:17px}header{font-size:17px}nav button{padding:10px}h1{font-size:26px}}
''' + DEVICE_CSS + r'''
.link-grid{display:grid;grid-template-columns:minmax(258px,1fr) minmax(0,2fr);gap:18px;align-items:start}
.services{padding:20px 15px}
.services h2,.services p{padding:0 7px}
.services p,.privacy{font-size:14px}
#services{display:grid;gap:6px}
#services button{background:transparent;display:flex;align-items:center;gap:12px;text-align:left;border-color:transparent;padding:12px 10px}
#services button[aria-pressed=true]{background:var(--blue2);border-color:var(--outline)}
#services button:hover{border-color:var(--outline)}
#services svg{color:var(--navIcon)}
#services [aria-pressed=true] svg{color:var(--activeIcon)}
#services b,#services span{display:block;overflow-wrap:anywhere}
#services b{font-size:15px}
#services span span{font-size:13px;font-weight:500;color:var(--muted)}
#connections section{min-width:0}
.editor label:not(.fp-row){display:block;font-size:14px;font-weight:600;margin:16px 0}
.editor input:not([type=checkbox]),.editor select{display:block;width:100%;min-width:0;margin-top:6px;font-size:16px;cursor:text}
.editor select{cursor:pointer}
.editor a,.editor summary{color:var(--blue);cursor:pointer;text-underline-offset:3px}
.editor details{margin:18px 0}
.editor .line{margin:16px 0;justify-content:space-between}
.editor .pick{color:var(--text);text-decoration:none}
.editor button{font-size:15px}
.editor .fp-row{margin:16px 0}
.editor code,#msCode{display:block;padding:10px 12px;background:var(--panel2);border-radius:9px;overflow-wrap:anywhere;user-select:all}
#msCode{letter-spacing:.15em;font-size:24px;text-align:center}
#serviceNotice{padding:10px 14px;border-radius:10px;background:var(--panel2);color:var(--good);margin-bottom:20px}
#serviceNotice[data-error=true]{color:var(--danger)}
#feeds .line{padding:8px 0;margin:0;border-bottom:1px solid var(--line)}
#feeds b{overflow-wrap:anywhere}
#feeds button{padding:7px 12px}
.privacy{margin:16px 4px}
@media(max-width:780px){.link-grid{grid-template-columns:minmax(0,1fr)}#services{grid-template-columns:repeat(2,minmax(0,1fr))}#services button{padding:9px;gap:7px}#services svg{width:18px}.services p{margin-bottom:10px}}
@media(max-width:440px){#services svg{display:none}#services b{font-size:14px}#services button{padding:6px}.editor code{font-size:13px}}

</style></head><body><main>
<header><svg width="33" height="33" viewBox="0 0 32 32" stroke="currentColor" fill="none" stroke-width="2"><rect x="2" y="5" width="28" height="22" rx="5"/><path d="M8 11h9v10H8zM21 12h4m-4 4h4m-4 4h4"/></svg><b class="grow">Fire Panel</b><span id="time">Local connection</span><button id="stop" hidden>Disconnect</button></header>
<section id="pair"><small>COMPUTER ACCESS</small><h1>Connect to your tablet</h1><p>Enter the six digits shown in Connect a computer. Keep that screen open.</p>
<input id="code" aria-label="One-time code" inputmode="numeric" maxlength="6" autocomplete="off" placeholder="000000" autofocus><button class="primary" id="connect">Connect</button><p id="error" role="alert"></p><button id="retryPair" hidden>Reconnect</button></section>
<section hidden id="expired">
<small>COMPUTER ACCESS</small><h1 id="closedTitle">Connection closed</h1>
<p id="retryHint" role="status">If the tablet is still sharing, reconnect for a fresh code. Otherwise tap Restart computer access on the tablet first.</p>
<button class="primary" id="reconnect">Reconnect</button>
<details><summary>Address changed or certificate renewed?</summary>
<p>Use the exact HTTPS address shown on the tablet. Check the new certificate fingerprint before entering the code.</p>
<input id="newAddress" type="url" autocomplete="off" aria-label="Tablet URL">
<button id="openAddress">Open tablet URL</button></details>
</section>
<div hidden id="work">
<nav><button data-page="photos" class="active">Photos</button><button data-page="tracker">Tracker</button><button data-page="connections">Connections</button><button data-page="settings">Settings</button></nav>
<div id="message" role="status"></div>
<div id="photos" class="columns">
<section><small>PHOTO MEMORIES</small><h1>Send to the slideshow</h1><p>Choose several photos at once. The browser makes smaller copies before sending them to the tablet.</p>
<div id="drop"><svg width="52" height="52" viewBox="0 0 48 48" stroke="currentColor" fill="none" stroke-width="2"><rect x="5" y="5" width="38" height="38" rx="9"/><circle cx="16" cy="16" r="4"/><path d="m6 35 11-11 7 7 7-11 11 14"/></svg><h2>Drop photos here</h2><p>JPEG, PNG or WebP</p><button class="primary" id="pick">Choose photos</button><button id="folderButton">Choose folder</button><input hidden type="file" id="folder" webkitdirectory multiple><input hidden id="images" type="file" accept="image/jpeg,image/png,image/webp" multiple></div>
<h2>Send a photo source</h2><p>Paste a photo, ZIP, Google Photos, Immich, WebDAV or JSON API link. Review it on the tablet. Enter passwords and tokens only there. Localhost links require Wi-Fi mode.</p>
<input id="albumURL" type="url" autocomplete="off" aria-label="Album link" placeholder="https://photos.example/share/…" style="width:100%;margin-bottom:10px"><button id="sendAlbum">Send link to tablet</button>
<progress id="progress" hidden></progress><div id="log" role="status"></div>
</section>
<section><h2>Slideshow</h2><div id="slide"></div><div id="stages"></div></section>
</div>
<div id="tracker" class="columns" hidden>
<section><small>HABIT TRACKER</small><h1>Import CSV</h1><p>Choose a CSV to preview the dates and any conflicts. Blue means avoided and red means did it.</p>
<input type="file" id="csv" accept=".csv,text/csv"><div id="review" hidden><strong id="period"></strong><p id="totals"></p><label><input id="replace" type="checkbox"> Replace conflicting dates</label><button class="primary" id="apply">Import dates</button></div></section>
<section><h2>Export your history</h2><p>Save explicitly recorded dates as a CSV. Unmarked days stay unmarked.</p><button id="export">Download tracker.csv</button><p>Use the same format for your next import.</p><pre>date,status
2026-01-01,blue
2026-01-02,red</pre></section>
</div>
<div id="connections" hidden>
 <div class="link-grid">
  <section class="services">
   <h2>Connections</h2>
   <p>Manage what appears on your tablet.</p>
   <div id="services"></div>
  </section>
  <section class="editor">
   <div id="serviceNotice" role="status" hidden></div>
   <div id="calendarPane">
    <small>CALENDAR &amp; SCHEDULE</small><h1>Google Calendars</h1>
    <p>Combine up to ten calendars. Events appear in your schedule, Month, Week and Timeline.</p>
    <div id="feeds"></div>
    <form id="newCalendar" autocomplete="off">
     <label>Calendar name<input id="feedName" maxlength="40" placeholder="Family, school or work"></label>
     <label>Secret iCal address<input id="feedAddress" type="password" required maxlength="3000" placeholder="https://calendar.google.com/…/basic.ics"></label>
     <details><summary>Where do I find this address?</summary><p>In Google Calendar on your computer, open Settings, select your calendar and choose Integrate calendar. Copy the secret address in iCal format. A public iCal address also works.</p></details>
     <button class="primary">Add calendar</button>
    </form>
   </div>
   <div id="boardPane" hidden>
    <small>BOARD &amp; CARDS</small><h1>Trello</h1>
    <p id="boardHint">Show your open lists and cards. Choose whether dated cards appear in Today’s tasks under Task sources.</p>
    <form id="newBoard" autocomplete="off">
     <label>Board link or ID<input id="boardRef" maxlength="1024" required placeholder="https://trello.com/b/…"></label>
     <label>API key<input id="boardKey" type="password" maxlength="512"></label>
     <label>Read-only token<input id="boardToken" type="password" maxlength="512"></label>
     <details><summary>Where do I get a key and token?</summary><p>Open the <a href="https://trello.com/power-ups/admin" target="_blank" rel="noopener noreferrer">Trello Power-Up admin page</a> and select your Power-Up’s API key. Use a token with read access to this board. Your Trello password is never needed.</p><a id="authorizeTrello" hidden target="_blank" rel="noopener noreferrer">Request a read-only token from Trello</a></details>
     <div class="line"><button class="primary" id="verifyBoard">Check and connect</button><button type="button" id="removeBoard" hidden>Disconnect Trello</button></div>
    </form>
   </div>
   <div id="msPane" hidden>
    <small>TODAY’S TASKS</small><h1>Microsoft To Do</h1>
    <form id="newMS" autocomplete="off">
     <p>Sign in through Microsoft and choose the list for your dashboard.</p>
     <label>Application (client) ID<input id="msID" required maxlength="36" placeholder="Your Microsoft app registration ID"></label>
     <details><summary>One-time setup and directory</summary><p>Register an app in <a href="https://entra.microsoft.com/" target="_blank" rel="noopener noreferrer">Microsoft Entra</a>. Enable public client flows and add delegated Microsoft Graph Tasks.ReadWrite. Copy the application ID from Overview. No secret is needed.</p>
      <label>Directory ID (optional)<input id="msTenant" maxlength="36" placeholder="common"></label></details>
     <button class="primary">Start Microsoft sign-in</button>
    </form>
    <div id="msWait" hidden>
     <p>Enter this code on Microsoft’s sign-in page. Only approve a request you started here.</p>
     <strong id="msCode"></strong>
     <div class="line"><a class="pick" href="https://microsoft.com/devicelogin" target="_blank" rel="noopener noreferrer">Open Microsoft</a><button id="cancelMS">Cancel sign-in</button></div>
    </div>
    <div id="msLinked" hidden>
     <label>Task list<select id="msLists"></select></label>
     <div class="line"><button class="primary" id="useList">Use this list</button><button id="reloadLists">Refresh lists</button></div>
     <label class="fp-row">Sync check-offs to Microsoft<input id="syncDone" type="checkbox"></label>
     <p>When enabled, checking or reopening a task on the tablet also changes Microsoft To Do.</p>
     <button id="removeMS">Disconnect Microsoft</button>
    </div>
   </div>
   <div id="googlePane" hidden>
    <small>TODAY’S TASKS</small><h1>Google Tasks</h1>
    <p>Show dated Google tasks. Check-offs stay on the dashboard.</p>
    <form id="newGoogle" autocomplete="off">
     <p>Enable Google Tasks API in Google Cloud. Create a Web application OAuth client with this exact redirect URI.</p>
     <code>http://127.0.0.1:8765/google/callback</code>
     <label>Google client ID<input id="googleID" required maxlength="190" placeholder="…apps.googleusercontent.com"></label>
     <label>Google client secret<input id="googleSecret" type="password" required maxlength="300"></label>
     <p>The one-time helper uses Python 3 on this computer to receive the Google sign-in result. It closes after sign-in.</p>
     <button class="primary">Download sign-in helper</button>
    </form>
    <div id="googleWait" hidden><p>Run FirePanel_Google.py with Python 3, then approve Google Tasks access in your browser. Keep this page and the tablet’s pairing page open.</p>
     <p>Waiting for Google…</p><button id="cancelGoogle">Cancel Google sign-in</button></div>
    <button id="removeGoogle" hidden>Disconnect Google Tasks</button>
   </div>
   <div id="tasksPane" hidden>
    <small>HOME</small><h1>Task sources</h1>
    <p>Choose which dated tasks to show on Home. Calendar events stay in Today’s schedule.</p>
    <form id="sourceForm">
     <label>Show tasks from<select id="sourceChoice"><option value="both">Microsoft and Google</option><option value="ms">Microsoft To Do</option><option value="google">Google Tasks</option></select></label>
     <label class="fp-row">Include dated Trello cards<input type="checkbox" id="showTrello"></label>
     <button class="primary">Save task sources</button>
    </form>
   </div>
  </section>
 </div>
 <p class="privacy">Use a trusted computer. Your browser cannot retrieve saved keys, tokens or private calendar links. Disconnect when finished.</p>
</div>

<div id="settings" class="columns" hidden><section><h2>Dashboard</h2><p>Changes sync while Connect a computer stays open.</p><div id="display"></div></section><section><h2>Battery and idle display</h2><div id="power"></div></section></div>
</div></main><script>
'use strict';
''' + DEVICE_FORM + r'''

const $=id=>document.getElementById(id);
let token='',dead=false,deadline=0,task=null,pendingCSV=null,connected=false;
function note(msg,bad=false){$('message').textContent=msg;$('message').style.color=bad?'var(--danger)':'var(--good)'}
let renewal='';
function expire(failed=false){
 if(dead)return;
 clearTimeout(probe);clearSecrets();links=null;dead=true;token='';pendingCSV=null;clearInterval(task);
 $('time').textContent='Offline';$('pair').remove();$('stop').hidden=true;$('work').remove();
 if(failed)$('closedTitle').textContent='Connection interrupted';
 $('newAddress').value=location.origin;
 $('expired').hidden=false;$('reconnect').focus()
}
async function reconnect(){
 if(!dead)expire(true);
 const btn=$('reconnect'),hint=$('retryHint');
 btn.disabled=true;hint.textContent='Checking the tablet…';
 const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),6000);
 const opts={cache:'no-store',credentials:'omit',redirect:'error',signal:controller.signal};
 try{
  if(renewal){
   const reset=await fetch('/renew',{...opts,method:'POST',headers:{Authorization:renewal}});
   if(reset.ok||reset.status===403)renewal='';
   else throw Error();
  }
  const health=await fetch('/health',opts);
  if(!health.ok||await health.text()!=='fire-panel-ready')throw Error();
  location.reload();
 }catch(e){
  hint.textContent='Tablet unavailable. Open Advanced → Connect a computer and start or restart access. Use Open tablet URL below if the address or certificate changed.';
  $('expired').querySelector('details').open=true;
 }finally{clearTimeout(timer);btn.disabled=false}
}
$('reconnect').onclick=$('retryPair').onclick=reconnect;
$('openAddress').onclick=()=>{
 try{
  const u=new URL($('newAddress').value.trim());
  if(u.protocol!=='https:'||u.username||u.password||u.pathname!=='/'||u.search||u.hash||
     !/^(?:127\.0\.0\.1|10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+)$/.test(u.hostname))throw Error();
  location.assign(u.origin+'/');
 }catch(e){$('retryHint').textContent='Enter the private HTTPS address and port exactly as shown on your tablet.'}
};
async function send(path,obj){
 if(dead)throw Error('Closed');
 const headers={'Content-Type':path==='/photo'?'application/octet-stream':'application/json'};
 if(token)headers.Authorization=token;
 const ctrl=new AbortController(),timer=setTimeout(()=>ctrl.abort(),obj.action==='ping'||path==='/pair'?4500:45000);
 let res;
 try{res=await fetch(path,{method:'POST',headers,body:path==='/photo'?obj:JSON.stringify(obj),cache:'no-store',credentials:'omit',redirect:'error',signal:ctrl.signal})}
 finally{clearTimeout(timer)}
 if(dead)throw Error('Closed');
 if(res.status===403){expire();throw Error('Closed')}
 const data=await res.json();
 if(!res.ok||!data.ok)throw Error(data.error||'Try again.');
 return data
}
$('sendAlbum').onclick=async()=>{
 try{await action('album',{url:$('albumURL').value.trim()});$('albumURL').value='';note('Review the link in Advanced on your tablet to finish importing.')}
 catch(e){error(e)}
};
function action(action,body={}){return send('/action',{...body,action})}
function error(e){if(!dead)note(e.message||'Connection interrupted.',true)}
const pairedThemes=/*PAIR_THEMES*/{};
function pairedTheme(name){
 const c=pairedThemes[name];
 if(!c)return;
 for(const [key,value] of Object.entries(c))document.documentElement.style.setProperty('--'+key,value);
 document.documentElement.style.colorScheme=[1,3,5].reduce((sum,i)=>sum+parseInt(c.bg.slice(i,i+2),16),0)>420?'light':'dark'
}
const displayRows=[
 ['theme','Theme',Object.keys(pairedThemes)],
 ['noticeClose','Full-screen prayer reminders','auto tap button','Auto-close|Tap anywhere|Dismiss button'],
 ['noticeSeconds','Auto-close after','10 30 45 60 120','10 sec|30 sec|45 sec|1 min|2 min'],
 ['startup','Open on','Home Calendar Weather Tracker'],['clock','Clock format','auto 12 24','Device|12 hour|24 hour'],
 ['dateStyle','Date','long short off','Long|Short|Hide'],['barStyle','Refresh and sleep','both icons','Icons + labels|Icons only'],
 ['navStyle','Sidebar','full icons','Icons + labels|Icons only'],['layout','Home layout','wide even','Wider progress|Equal tiles'],
 ['marks','Home habit marks','show hide','Show|Hide'],['battery','Battery indicator','show hide','Show|Hide'],['agenda','Agenda','relaxed compact','Relaxed|Compact'],
 ['layer','Weather layer','rain chance temp wind','Rain|Precipitation|Temperature|Wind'],['radius','Radius','500 5000','500 km|5,000 km'],
 ['temp','Temperature','C F','°C|°F'],['wind','Wind speed','km/h m/s mph']];
function drawDevice(device){
 if(!device){
  $('power').textContent='Use the built-in dashboard for battery controls.';$('photos').hidden=true;
  document.querySelector('[data-page=photos]').hidden=true;
  document.querySelector('[data-page=tracker]').click();return
 }
 function change(key,value,done){
  action('device',{key,value}).then(r=>{done(true);drawDevice(r.device);note('Saved on the tablet.')}).catch(e=>{done(false);error(e)})
 }
 deviceForm($('slide'),device,change,'photos');
 deviceForm($('stages'),device,change,'desktop');
 deviceForm($('power'),device,change,'battery')
}
function draw(state){
 $('sourceChoice').value=state.view.taskSource||'both';
 $('showTrello').checked=state.view.trelloToday!=='hide';
 drawDevice(state.device);
 for(const [key,label,values,labels] of displayRows){
  const row=document.createElement('label'),select=document.createElement('select');
  row.className='fp-row';row.textContent=label;select.setAttribute('aria-label',label);
  (Array.isArray(values)?values:values.split(' ')).forEach((v,i)=>select.add(new Option(labels?labels.split('|')[i]:v,v)));
  select.value=state.view[key];row.append(select);$('display').append(row);
  select.onchange=async()=>{
   select.disabled=true;
   try{await action('view',{values:{[key]:select.value}});state.view[key]=select.value;if(key==='theme')pairedTheme(select.value);note('Sent to the tablet.')}
   catch(e){select.value=state.view[key];error(e)}finally{select.disabled=false}
  }
 }
}
// Keep provider state in the paired page only. No credentials go in browser storage.
const services=[
 ['calendar','Google Calendars','M3 6h18v15H3z M3 11h18 M8 3v5 M16 3v5 M8 15h2 M14 15h2'],
 ['board','Trello','M3 3h18v18H3z M8 8v8 M15 8v4'],
 ['ms','Microsoft To Do','M3 12l6 6L21 5'],
 ['google','Google Tasks','M21 12a9 9 0 1 1-6-8 M8 11l4 4 9-11'],
 ['tasks','Task sources','M3 6h18 M3 12h18 M3 18h18 M8 4v4 M16 10v4 M10 16v4']
];
let currentService='calendar',links=null,editing=false,waiting='',probe;
function selectService(id){
 if(editing||waiting&&id!==waiting)return;
 if(currentService!==id)clearSecrets();
 currentService=id;
 for(const [k] of services){
  $(k+'Pane').hidden=k!==id;
  $('service-'+k).setAttribute('aria-pressed',String(k===id));
 }
 if(!waiting)report('');
}
function clearSecrets(){
 for(const field of document.querySelectorAll('#connections input[type=password]'))field.value='';
 $('authorizeTrello').removeAttribute('href');
 $('authorizeTrello').hidden=true;
}
function report(message,bad=false){
 if(dead)return;
 const banner=$('serviceNotice');
 banner.hidden=!message;banner.textContent=message;banner.dataset.error=String(bad);
}
for(const [id,title,path] of services){
 const b=document.createElement('button');
 b.id='service-'+id;
 b.setAttribute('aria-label',title);
 b.innerHTML='<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="'+path+'"/></svg>';
 const copy=document.createElement('span'),name=document.createElement('b'),state=document.createElement('span');
 name.textContent=title;state.id='status-'+id;copy.append(name,state);b.append(copy);
 b.onclick=()=>selectService(id);
 $('services').append(b);
}
function drawLinks(info){
 links=info;
 const ms=info.microsoft,feeds=info.calendars;
 const values={calendar:feeds.length+' of 10 linked',board:info.trello?'Linked':'Set up board',
  ms:ms.connected?'Linked':'Sign in',google:info.google?'Linked':'Sign in',tasks:'Home preferences'};
 for(const [id] of services)$('status-'+id).textContent=values[id];
 $('feeds').replaceChildren();
 for(const entry of feeds){
  const row=document.createElement('div'),name=document.createElement('b'),remove=document.createElement('button');
  row.className='line';name.textContent=entry.name;remove.textContent='Remove';
  remove.onclick=()=>{if(confirm('Remove '+entry.name+' from the dashboard?'))saveLink('calendar-remove',{id:entry.id},'Calendar removed.')};
  row.append(name,remove);$('feeds').append(row);
 }
 $('newCalendar').hidden=feeds.length>=10;
 $('boardRef').value=info.board||'';
 for(const id of ['boardKey','boardToken']){
  $(id).required=!info.trello;
  $(id).placeholder=info.trello?'Leave blank to keep the saved value':'Required';
 }
 $('verifyBoard').textContent=info.trello?'Check and save':'Check and connect';
 $('removeBoard').hidden=!info.trello;
 $('newMS').hidden=ms.connected||waiting==='ms';
 $('msLinked').hidden=!ms.connected;
 $('msWait').hidden=waiting!=='ms';
 $('msLists').replaceChildren();
 for(const item of ms.lists)$('msLists').add(new Option(item.name,item.id,false,item.id===ms.selected));
 if(!ms.lists.length&&ms.name)$('msLists').add(new Option(ms.name,ms.selected));
 $('syncDone').checked=info.syncDone;
 $('newGoogle').hidden=info.google||waiting==='google';
 $('googleWait').hidden=waiting!=='google';
 $('removeGoogle').hidden=!info.google;
}
function enableLinks(){
 for(const el of document.querySelectorAll('#connections input,#connections select,#connections button')){
  el.disabled=editing||(!links&&!el.id.startsWith('service-'))||!!waiting&&el.id.startsWith('service-');
 }
 if(!editing&&!dead)$('useList').disabled=!$('msLists').value;
}
function waitFor(kind,delay){
 waiting=kind;
 drawLinks(links);enableLinks();
 clearTimeout(probe);
 probe=setTimeout(()=>{if(!dead&&waiting===kind)saveLink(kind+'-poll',{},'Account linked.')},delay*1000);
}
async function saveLink(operation,values={},message=''){
 if(dead||editing)return;
 editing=true;enableLinks();
 if(!operation.endsWith('-poll'))report(operation==='status'?'Loading connections…':'Checking…');
 try{
  const res=await action('connections',{operation,...values});
  if(dead)return;
  if(res.delay){
   if(res.code)$('msCode').textContent=res.code;
   report('Waiting for approval in Microsoft.');
   waitFor('ms',Math.max(5,res.delay));return;
  }
  if(res.helper||res.waiting){
   if(res.helper){
    const url=URL.createObjectURL(new Blob([res.helper],{type:'application/octet-stream'}));
    const a=document.createElement('a');a.download='FirePanel_Google.py';a.href=url;a.click();
    setTimeout(()=>URL.revokeObjectURL(url),3000);
    $('newGoogle').reset();
   }
   report('Finish sign-in on this computer before the session ends.');
   waitFor('google',2);return;
  }
  clearTimeout(probe);waiting='';$('msCode').textContent='';
  if(operation==='calendar-add')$('newCalendar').reset();
  if(operation==='trello-save'||operation==='trello-remove')$('newBoard').reset();
  clearSecrets();drawLinks(res);report(message);
 }catch(e){
  if(dead)return;
  if(waiting){waiting='';clearTimeout(probe);$('msCode').textContent='';drawLinks(links)}
  if(links)$('syncDone').checked=links.syncDone;
  report(e.message,true);
 }finally{editing=false;if(!dead)enableLinks()}
}
function openConnections(){
 selectService(currentService);
 if(!waiting&&!editing)saveLink('status');
}
function onSubmit(id,fn){$(id).onsubmit=e=>{e.preventDefault();fn()}}
onSubmit('newCalendar',()=>saveLink('calendar-add',{name:$('feedName').value,address:$('feedAddress').value},'Calendar added. The tablet will refresh your schedule.'));
onSubmit('newBoard',()=>saveLink('trello-save',{trello_board:$('boardRef').value,trello_key:$('boardKey').value,trello_token:$('boardToken').value},'Board verified and linked.'));
$('boardKey').oninput=()=>{
 const key=$('boardKey').value.trim(),a=$('authorizeTrello');
 a.hidden=!/^[a-zA-Z0-9_-]{8,512}$/.test(key);
 if(!a.hidden)a.href='https://trello.com/1/authorize?expiration=never&scope=read&response_type=token&name=Fire%20Dashboard&key='+encodeURIComponent(key);
 else a.removeAttribute('href');
};
onSubmit('newMS',()=>saveLink('ms-start',{client:$('msID').value,tenant:$('msTenant').value}));
$('useList').onclick=()=>saveLink('ms-select',{list:$('msLists').value},'List selected.');
$('reloadLists').onclick=()=>saveLink('ms-lists',{},'Lists refreshed.');
$('syncDone').onchange=()=>saveLink('ms-sync_done',{enabled:$('syncDone').checked},'Check-off preference saved.');
onSubmit('newGoogle',()=>saveLink('google-start',{client:$('googleID').value,secret:$('googleSecret').value}));
for(const [id,op] of [['removeGoogle','google-disconnect'],['removeMS','ms-disconnect'],['removeBoard','trello-remove']]){
 $(id).onclick=()=>{if(confirm('Remove this connection and its saved credentials from your tablet?'))saveLink(op,{},'Disconnected from the dashboard.')};
}
$('cancelMS').onclick=()=>saveLink('ms-cancel',{},'Microsoft sign-in cancelled.');
$('cancelGoogle').onclick=()=>saveLink('google-cancel',{},'Google sign-in cancelled.');
onSubmit('sourceForm',async()=>{
 const values={taskSource:$('sourceChoice').value,trelloToday:$('showTrello').checked?'show':'hide'};
 try{await action('view',{values});report('Task sources sent to the tablet.')}
 catch(e){report(e.message,true)}
});


function clock(){
 const remaining=Math.ceil((deadline-Date.now())/1000);
 if(remaining<=0){expire();return}
 $('time').textContent='●  Connected   '+Math.floor(remaining/60)+':'+String(remaining%60).padStart(2,'0')
}
$('code').addEventListener('keydown',e=>{if(e.key==='Enter')$('connect').click()});
$('connect').onclick=async()=>{
 const code=$('code').value.trim();if(!/^\d{6}$/.test(code)){$('error').textContent='Enter all six digits.';return}
 $('connect').disabled=true;
 try{
  const res=await send('/pair',{code});token=res.token;renewal=res.renewal;$('code').value='';
  const state=await action('state');
  deadline=Date.now()+state.left*1000;draw(state);connected=true;
  $('pair').hidden=true;$('stop').hidden=false;$('work').hidden=false;
  clock();if(dead)return;let n=0,misses=0,pinging=false;
  task=setInterval(async()=>{clock();if(dead||++n%3||pinging)return;pinging=true;
    try{const check=await action('ping');deadline=Date.now()+check.left*1000;if(misses)note('Reconnected.');misses=0}
    catch(e){if(dead||++misses>=3)expire(true);else note('Wi-Fi interrupted. Reconnecting…',true)}finally{pinging=false}
  },1000)
 }catch(e){if(token||e instanceof TypeError||e.name==='AbortError'){expire(true)}else if(!dead){$('retryPair').hidden=false;$('error').textContent=e.message;$('connect').disabled=false;$('code').select()}}
};

$('stop').onclick=async()=>{try{await action('close');renewal=''}catch(e){}finally{expire()}};
window.addEventListener('pagehide',()=>{if(token&&!dead)fetch('/action',{method:'POST',headers:{'Content-Type':'application/json',Authorization:token},body:'{"action":"close"}',keepalive:true}).catch(()=>{})});
for(const b of document.querySelectorAll('[data-page]'))b.onclick=()=>{
 for(const tab of document.querySelectorAll('[data-page]')){
  $(tab.dataset.page).hidden=tab!==b;tab.classList.toggle('active',tab===b)
 }note('');
 if(b.dataset.page==='connections')openConnections();else clearSecrets();
};
$('export').onclick=async()=>{
 try{
  const {csv}=await action('export');
  const href=URL.createObjectURL(new Blob([csv],{type:'text/csv;charset=utf-8'}));
  const a=document.createElement('a');a.download='tracker.csv';a.href=href;a.click();setTimeout(()=>URL.revokeObjectURL(href),5000);
  note('CSV prepared.')
 }catch(e){error(e)}
};
$('csv').onchange=async()=>{
 const file=$('csv').files[0];pendingCSV=null;$('review').hidden=true;
 if(!file)return;if(file.size>262144)return note('Choose a file under 256 KB.',true);
 try{
  const text=await file.text(),r=await action('preview',{text});
  if($('csv').files[0]!==file)return;
  pendingCSV={text,stamp:r.stamp};$('replace').checked=false;
  $('period').textContent=r.first+' — '+r.last;
  $('totals').textContent=r.blue+' avoided · '+r.red+' did it · '+r.new+' new · '+r.conflicts+' conflicts';
  $('review').hidden=false;note('Preview ready. No dates changed.')
 }catch(e){error(e)}
};
$('apply').onclick=async()=>{
 if(!pendingCSV)return;$('apply').disabled=true;
 try{await action('apply',{...pendingCSV,replace:$('replace').checked});$('review').hidden=true;pendingCSV=null;$('csv').value='';note('Tracker saved. Undo is available on the tablet until the next change.')}
 catch(e){error(e)}finally{if(!dead)$('apply').disabled=false}
};
async function resize(file){
 if(!/^image\/(jpeg|png|webp)$/.test(file.type)||file.size>32*1024*1024)throw Error('Unsupported photo');
 const img=await createImageBitmap(file);
 try{
  const factor=Math.min(1,1280/Math.max(img.width,img.height)),cv=document.createElement('canvas');
  cv.width=Math.max(1,Math.round(img.width*factor));cv.height=Math.max(1,Math.round(img.height*factor));
  const ct=cv.getContext('2d');ct.fillStyle=getComputedStyle(document.documentElement).getPropertyValue('--photoMat').trim();ct.fillRect(0,0,cv.width,cv.height);ct.drawImage(img,0,0,cv.width,cv.height);
  const out=await new Promise(resolve=>cv.toBlob(resolve,'image/jpeg',.9));if(!out)throw Error('Image unavailable');return out
 }finally{img.close()}
}
let sending=false;
async function upload(list){
 if(sending||!list.length)return;
 const files=Array.from(list);sending=true;$('pick').disabled=$('folderButton').disabled=true;let added=0,skipped=0,count=0;
 const bar=$('progress');bar.hidden=false;bar.value=0;bar.max=files.length;
 try{
  for(const file of files){
   if(dead)return;
   $('log').textContent='Preparing '+(count+1)+' of '+files.length+'…';
   let blob;try{blob=await resize(file)}catch(e){skipped++;bar.value=++count;continue}
   const r=await send('/photo',blob);if(dead)return;
   drawDevice(r.device);bar.value=++count;
   if(r.status==='full'){note('The album is full. Manage photos on your tablet.',true);break}
   if(r.status==='added')added++;else skipped++
  }
  if(!dead)$('log').textContent=added+' added · '+skipped+' skipped · '+(files.length-count)+' remaining'
 }catch(e){error(e)}finally{sending=false;if(!dead){$('images').value='';$('pick').disabled=$('folderButton').disabled=false}}
}
if(!('webkitdirectory' in $('folder')))$('folderButton').hidden=true;
$('folderButton').onclick=()=>$('folder').click();
$('folder').onchange=()=>{
 const all=Array.from($('folder').files).filter(f=>/^image\/(jpeg|png|webp)$/.test(f.type));
 $('folder').value='';
 if(!all.length)return note('No supported images found in this folder.',true);
 if(confirm('Send up to '+Math.min(all.length,40)+' photos from this folder and its subfolders?'))upload(all.slice(0,40))
};
$('pick').onclick=()=>$('images').click();
$('images').onchange=()=>upload($('images').files);
$('drop').ondragover=e=>{e.preventDefault();$('drop').classList.add('over')};
$('drop').ondragleave=()=>$('drop').classList.remove('over');
$('drop').ondrop=e=>{e.preventDefault();$('drop').classList.remove('over');upload(e.dataTransfer.files)};
</script></body></html>
'''
# Shared validation and storage for the tablet and its paired computer.
def validate_calendar(address):
    try:
        u=urlsplit(address)
        if (len(address)<=3000 and u.scheme=='https' and u.netloc=='calendar.google.com'
                and u.path.endswith('.ics') and not u.fragment and not any(c.isspace() for c in address)):
            return
    except ValueError:
        pass
    raise ValueError('Use a Google Calendar iCal address ending in .ics.')


TRELLO_FIELDS=('trello_board','trello_key','trello_token')

def trello_fields(values):
    updates={k:values[k].strip() for k in TRELLO_FIELDS if isinstance(values.get(k),str) and values[k].strip()}
    if 'trello_board' in updates:
        ref=updates['trello_board']
        match=re.fullmatch(r'https://trello\.com/b/([A-Za-z0-9]+)(?:[/?#].*)?',ref)
        if match:ref=match[1]
        if not re.fullmatch('[A-Za-z0-9]{1,128}',ref):
            raise ValueError('Use a Trello board ID or a trello.com/b/ link.')
        updates['trello_board']=ref
    if any(k in updates and not re.fullmatch('[A-Za-z0-9_-]{8,512}',updates[k]) for k in TRELLO_FIELDS[1:]):
        raise ValueError('Check the format of the Trello key and token.')
    return updates


def save_integrations(payload,disconnect=False):
    # Caller holds the configuration lock. Persist before publishing changes.
    changes=trello_fields(payload)
    if payload.get('calendar'):
        address=str(payload['calendar']).strip()
        validate_calendar(address)
        changes['calendar']=address
    new=dict(config,**changes)
    if disconnect:
        for key in TRELLO_FIELDS:new.pop(key,None)
    save_json(CONFIG,new)
    config.clear()
    config.update(new)
    if 'calendar' in changes:
        month_cache.clear()
        save_json(MONTH_CACHE,month_cache)
    for source,changed in [('trello', disconnect or any(k in changes for k in TRELLO_FIELDS)),
                           ('calendar','calendar' in changes)]:
        if changed:
            last[source]=-1e12
            results.pop(source,None)
            cache.pop(source,None)
    save_json(CACHE,cache)


def connection_status():
    # Deliberate allowlist. Never serialize an account, feed URL or credential.
    with lock:
        out=dict(ok=True,calendars=calendar_control({'action':'list'})['calendars'],
                 trello=all(trello_snapshot()),board=config.get('trello_board',''),
                 syncDone=bool(config.get('sync_done')))
    with ms_lock:
        info=ms_info()
        out['microsoft']={k:info[k] for k in ('connected','selected','name','lists')}
    with google_lock:
        out['google']=bool(google_account.get('refresh'))
    return out


def verify_board(keys):
    board=keys.get('trello_board')
    if not all(keys.get(k) for k in TRELLO_FIELDS):
        raise ValueError('Enter a board, API key and read-only token.')
    if not re.fullmatch('[A-Za-z0-9]{1,128}',board):raise ValueError('Check your board ID.')
    url='https://api.trello.com/1/boards/'+board+'?'+urlencode(
        dict(fields='name',key=keys['trello_key'],token=keys['trello_token']))
    try:
        with build_opener(MSNoRedirect()).open(Request(url),timeout=8) as response:
            result=json.loads(response.read(65536))
        if not result.get('id'):raise ValueError()
    except Exception:
        raise ValueError('Could not open this board. Check the link, token, access and network.') from None


def verify_feed(address):
    validate_calendar(address)
    try:
        from icalendar import Calendar
        with build_opener(MSNoRedirect()).open(Request(address),timeout=8) as response:
            raw=response.read(12_000_001)
        if len(raw)>12_000_000 or Calendar.from_ical(raw).name!='VCALENDAR':
            raise ValueError()
    except ImportError:
        raise ValueError('Install the calendar dependencies or use the built-in dashboard.') from None
    except Exception:
        raise ValueError('Could not read this calendar. Copy its secret iCal address and check your connection.') from None


DESK_CALLBACK='http://127.0.0.1:8765/google/callback'
CALLBACK_HELPER=r'''"""Fire Dashboard. One-use Google Tasks sign-in for this pairing only. Python 3, standard library."""
import base64
import hmac
import json
import ssl
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlsplit, parse_qs
from urllib.request import Request, build_opener, HTTPRedirectHandler, HTTPSHandler, ProxyHandler

pair=json.loads(base64.b64decode("PAIRING_DATA"))

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None

def deliver(code):
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=pair['cert'])
    opener=build_opener(ProxyHandler({}),NoRedirect(),HTTPSHandler(context=context))
    req=Request(pair['origin']+'/google-return',
                data=json.dumps(dict(state=pair['state'],code=code)).encode(),
                headers={'Content-Type':'application/json','Authorization':pair['key'],'Origin':pair['origin']})
    with opener.open(req,timeout=7) as r:
        return json.loads(r.read(512)).get('ok')

class Callback(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def setup(self):
        super().setup()
        self.connection.settimeout(5)
    def do_GET(self):
        url=urlsplit(self.path)
        q=parse_qs(url.query)
        if (self.headers.get('Host')!='127.0.0.1:8765' or url.path!='/google/callback'
            or not hmac.compare_digest(q.get('state',[''])[0].encode(),pair['state'].encode())):
            self.send_error(404)
            return
        self.server.done=True
        try:
            success=deliver(q.get('code',[''])[0]) and 'code' in q
        except Exception:
            success=False
        msg='Return to Connections in your paired browser to check the result.' if success else 'Sign-in incomplete. Return to the computer page and start again.'
        self.send_response(200)
        self.send_header('Cache-Control','no-store')
        self.send_header('Content-Type','text/plain; charset=utf-8')
        self.send_header('Referrer-Policy','no-referrer')
        self.end_headers()
        self.wfile.write(msg.encode())

if __name__=='__main__':
    try:
        with HTTPServer(('127.0.0.1',8765),Callback) as server:
            server.timeout=1
            server.done=False
            until=time.monotonic()+min(300,pair['seconds'])
            print('Leave this window open until you finish Google sign-in.')
            webbrowser.open(pair['authorize'])
            while not server.done and time.monotonic()<until:
                server.handle_request()
    except OSError:
        print('Port 8765 is busy. Close any previous sign-in helper and try again.')

'''

def desk_google(s,p,op,active):
    if op=='google-start':
        flow=google_begin(dict(client=p.get('client',''),secret=p.get('secret',''),token=s.owner))
        flow['return_key']='Callback '+secrets.token_urlsafe(32)
        payload=dict(origin=s.url,cert=s.certificate,authorize=google_authorize(flow,DESK_CALLBACK),
                     state=flow['state'],key=flow['return_key'],seconds=max(1,int(s.deadline-time.monotonic())))
        with s.mutex:
            if not active():raise ValueError('Session closed.')
            s.google=flow
        # Static code, data only. This credential can submit a single callback and nothing else.
        encoded=base64.b64encode(json.dumps(payload).encode()).decode()
        return dict(ok=True,helper=CALLBACK_HELPER.replace('PAIRING_DATA',encoded))
    with s.mutex:
        if not active():raise ValueError('Session closed.')
        flow=s.google
        if op=='google-poll':
            if not flow:raise ValueError('Start Google sign-in again.')
            if 'code' not in flow:return dict(ok=True,waiting=True)
        s.google=None
    if op=='google-poll':
        if not flow['code']:raise ValueError('Google sign-in was cancelled.')
        try:
            google_exchange(flow,flow['code'],DESK_CALLBACK,active)
        except Exception:
            raise ValueError('Google did not complete sign-in. Check the web client, redirect URI and consent.') from None
    elif op=='google-disconnect':
        if not active():raise ValueError('Access closed.')
        google_settings({'action':'disconnect'})
    elif op!='google-cancel':raise ValueError('Unsupported operation.')


def receive_google(s,key,payload):
    with s.mutex:
        flow=s.google
        if (not s.active() or not s.bearer or not flow or 'code' in flow
                or not hmac.compare_digest(key,flow['return_key'])
                or not hmac.compare_digest(str(payload.get('state','')),flow['state'])):
            return False
        code=payload.get('code')
        if not isinstance(code,str) or len(code)>4096:return False
        flow['code']=code
        flow.pop('return_key')
        return True


def desk_connections(s,p,active):
    op=p.get('operation')
    if op=='status':return connection_status()
    try:
        if op in ('trello-save','trello-remove'):
            with lock:
                before=trello_snapshot()
                changes=trello_fields(p)
                current={k:config.get(k,'') for k in TRELLO_FIELDS}
            if op=='trello-save':
                verify_board(dict(current,**changes))
            with lock:
                if not active() or before!=trello_snapshot():raise ValueError('Refresh before saving.')
                save_integrations(changes,op=='trello-remove')
        elif op in ('calendar-add','calendar-remove'):
            address=str(p.get('address','')).strip()
            if op=='calendar-add':
                with lock:
                    feeds=calendars()
                    if any(x['url']==address for x in feeds):raise ValueError('Calendar already linked.')
                    if len(feeds)>=10:raise ValueError('You can connect up to ten calendars.')
                verify_feed(address)
            with lock:
                if not active():raise ValueError('Session closed.')
                calendar_control(dict(action=op.split('-')[1],id=p.get('id'),address=address,name=p.get('name','')))
        elif op in ('ms-start','ms-poll','ms-lists','ms-select','ms-disconnect','ms-cancel','ms-sync_done'):
            args={k:p.get(k,'') for k in ('tenant','client','list','enabled')}
            result,_=ms_request(dict(args,action=op[3:],token=s.owner),active,s.ms)
            if not result.get('ok'):return dict(ok=False,error=result.get('error','Microsoft unavailable.'))
            if 'delay' in result:
                return dict(ok=True,delay=result['delay'],code=result.get('code',''))
        elif op in ('google-start','google-poll','google-disconnect','google-cancel'):
            result=desk_google(s,p,op,active)
            if result:return result
        else:return dict(ok=False,error='Unknown connection action.')
    except ValueError as exc:
        return dict(ok=False,error=str(exc)[:160])
    if op not in ('google-cancel','ms-cancel','ms-lists'):
        with s.mutex:s.links+=1
    return connection_status()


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
 'taskSource':['both','ms','google'],'trelloToday':['show','hide'],'weekStart':['sun','mon'],
 'startup':['Home','Calendar','Weather','Tracker'],'agenda':['relaxed','compact'],
 'theme':['Graphite',*BUNDLED_THEMES],'noticeClose':['auto','tap','button'],'noticeSeconds':['10','30','45','60','120']}
def clean_view(data):
    if not isinstance(data,dict):return {}
    valid={k:v for k,v in data.items() if k in DESK_OPTIONS and v in DESK_OPTIONS[k]}
    name=data.get('theme')
    if isinstance(name,str) and 'theme' not in valid and name in theme_options():
        valid['theme']=name
    return valid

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
            self.end()
            self.server_close()
    def end(self):
        self.halt.set()
        self.google=None
        self.ms={}
        self.renewal=None
        self.bearer=None
        self.code=None
    def rekey(self):
        # Caller holds mutex. Keep the original time limit and failed-attempt budget.
        old=self.last_code
        self.bearer=None
        self.renewal=None
        self.google=None
        self.ms={}
        self.album=''
        while True:
            value='%06d'%secrets.randbelow(1000000)
            if value!=old:break
        self.code=self.last_code=value
    def allowed(self,token):
        return self.active() and self.bearer and hmac.compare_digest(token,self.bearer)
    def status(self,ack):
        with self.mutex:
            self.heartbeat=time.monotonic()
            if ack==self.rev:self.changes={}
            return dict(ok=True,url=self.url,code=self.code,paired=bool(self.bearer),fingerprint=self.fp,
                        usb=self.usb,reached=self.reached,opened=self.page_open,verified=self.verified,
                        left=max(0,math.ceil(self.deadline-time.monotonic())),rev=self.rev,changes=self.changes.copy(),
                        links=self.links,tracker=self.tracker,album=getattr(self,'album',''))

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
        self.respond(themed_page(COMPUTER_PAGE,self.server.view.get('theme','Graphite')).encode(),mime='text/html')
    def do_POST(self):
        s=self.server
        if not self.ready() or self.headers.get('Origin')!=s.url or self.headers.get('Transfer-Encoding'):return self.deny()
        try:
            if self.path=='/renew':
                with s.mutex:
                    if (not s.active() or not s.bearer or not s.renewal
                            or not hmac.compare_digest(self.headers.get('Authorization',''),s.renewal)):
                        return self.deny()
                    s.rekey()
                return self.respond(dict(ok=True))
            if self.path=='/google-return':
                size=int(self.headers.get('Content-Length','0'))
                if not 0<size<=8192 or self.headers.get_content_type()!='application/json':return self.deny()
                payload=json.loads(self.rfile.read(size))
                if not isinstance(payload,dict) or not receive_google(s,self.headers.get('Authorization',''),payload):return self.deny()
                return self.respond(dict(ok=True))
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
                    s.renewal='Renew '+secrets.token_urlsafe(32)
                    reply=dict(ok=True,token=s.bearer,renewal=s.renewal)
            elif data.get('action')=='connections':
                if length>16384 or not s.allowed(token):return self.deny()
                # Provider round trips never block the heartbeat or the stop button.
                if not s.link_lock.acquire(False):return self.deny('Another connection is being checked. Try again shortly.',409)
                try:
                    reply=desk_connections(s,data,lambda:bool(s.allowed(token)))
                finally:
                    s.link_lock.release()
                if not s.allowed(token):return self.deny()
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
                s.links=0;s.google=None;s.ms={};s.link_lock=threading.Lock()
                s.certificate=cert
                s.deadline=min(sessions[token],time.monotonic()+min(300,max(1,int(payload.get('left',300)))))
                s.heartbeat=time.monotonic()
                s.url='https://'+ip+':'+str(s.server_port)
                s.halt=threading.Event();s.mutex=threading.Lock()
                s.upload=threading.Lock();s.slots=threading.BoundedSemaphore(5)
                s.last_code=None;s.tries=0;s.rekey()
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
                final=dict(ok=True,closed=True,changes=dict(desk.changes),rev=desk.rev,tracker=desk.tracker,links=desk.links)
                close_desk(token)
                return final
            if command=='stop':
                final=dict(ok=True,closed=True,changes=dict(desk.changes),rev=desk.rev,tracker=desk.tracker,links=desk.links)
                close_desk(token)
                return final
            if command=='renew':
                with desk.mutex:desk.rekey()
            elif command not in ('start','poll'):raise ValueError('Unknown action.')
            return desk.status(payload.get('ack'))
    except ValueError as err:return dict(ok=False,error=str(err)[:140])
    except (ssl.SSLError,ImportError):return dict(ok=False,error='Could not set up the temporary certificate. Check the tablet clock and reopen Fire Panel.')
    except OSError:return dict(ok=False,error='Wi-Fi address unavailable. Reconnect to your private Wi-Fi and start a new session.')
    except Exception:return dict(ok=False,error='Could not start computer access. Check Wi-Fi and reopen Fire Panel.')


class Handler(BaseHTTPRequestHandler):
    def _check_host(self):
        host = self.headers.get('Host', '')
        return host in ('127.0.0.1:'+str(PORT), 'localhost:'+str(PORT))

    def _send_asset(self, body, mime):
        self.send_response(200)
        self.send_header('Content-Type',mime+'; charset=utf-8')
        self.send_header('Content-Length',str(len(body)))
        self.send_header('Cache-Control','private, max-age=0, must-revalidate')
        self.send_header('X-Content-Type-Options','nosniff')
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, payload, status=200, conditional=False):
        body = json.dumps(payload, ensure_ascii=False,separators=(',',':')).encode()
        if conditional:
            tag = '"'+hashlib.sha256(body).hexdigest()+'"'
            if self.headers.get('If-None-Match') == tag:
                self.send_response(304)
                self.send_header('ETag',tag)
                self.send_header('Cache-Control','no-store')
                self.end_headers()
                return
        self.send_response(status)
        if conditional:self.send_header('ETag',tag)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'unsafe-inline'; worker-src 'self'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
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
            body = (themed_page(SLEEP_HTML) if sleeping.is_set() else dashboard_page()).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'unsafe-inline'; worker-src 'self'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)
        elif sleeping.is_set() and self.path!='/api/update/health':
            self._send_json({'sleeping':True},423)
        elif self.path == '/weather-worker.js':
            self._send_asset(WEATHER_WORKER, 'application/javascript')
        elif self.path in ('/api/outline/500','/api/outline/5000'):
            self._send_asset(outline(self.path.rsplit('/',1)[1]), 'application/json')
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
            with lock:
                due = [name for name in sources if source_due(name, force)]
            for name in due:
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
                state = {n: results[n] if n in results else
                         dict(cache[n], state='stale') if n in cache else {'state':'loading'}
                         for n in sources}
                state['google']=google_view
                state['todo']=dict(ms_view,sync_done=bool(config.get('sync_done')))
                meta = {'pin_set': pin_configured(config), 'pin_length':config.get('pin_length',0), 'lock_scope':config.get('lock_scope','all'), 'habits': dict(habits,marks=habits.get('marks',{}).copy()), 'refresh_pending': bool(busy)}
            self._send_json({'data': state, 'meta': meta}, conditional=not force)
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
                try:
                    save_integrations(payload)
                    response={'ok':True}
                except ValueError as e: status=400;response={'ok':False,'error':str(e)}
                except OSError: status=500;response={'ok':False,'error':'Unable to save connection.'}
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
