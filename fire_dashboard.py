#!/usr/bin/env python3
"""Local Fire tablet dashboard v6. Habit tracking, month navigation,
secondary civil Hijri calendar, Home task tile and V4 integrations.
"""
import calendar as pycal
import datetime as dt
import getpass
import hashlib
import hmac
import json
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
from urllib.request import Request, urlopen

ROOT = Path.home() / '.fire_dashboard'
ROOT.mkdir(mode=0o700, exist_ok=True)
CONFIG = ROOT / 'config.json'
CACHE = ROOT / 'cache.json'
HABITS = ROOT / 'habits.json'
MONTH_CACHE = ROOT / 'calendar_months.json'


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def save_json(path, data):
    tmp = path.with_suffix('.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def pin_configured(cfg):
    return bool(cfg.get('pin_hash') and cfg.get('pin_salt'))


def set_pin(cfg, pin):
    salt = os.urandom(16).hex()
    h = hashlib.pbkdf2_hmac('sha256', pin.encode(), bytes.fromhex(salt), 200000).hex()
    cfg['pin_salt'] = salt
    cfg['pin_hash'] = h


def verify_pin(cfg, pin):
    salt = cfg.get('pin_salt', '')
    expected = cfg.get('pin_hash', '')
    if not salt or not expected or not re.fullmatch(r'[0-9]{6,12}',pin):
        return False
    return hmac.compare_digest(hashlib.pbkdf2_hmac('sha256', pin.encode(), bytes.fromhex(salt), 200000).hex(), expected)


if '--configure' in sys.argv:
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
lock = threading.Lock()
feed_lock = threading.Lock()
feed_snapshot = {'url': None, 'at': 0, 'body': None}
month_cache = read_json(MONTH_CACHE)
habits = read_json(HABITS)
if not habits.get('start'):
    habits = {'start': dt.date.today().replace(day=1).isoformat(), 'marks': {}, 'hijri': False}
    save_json(HABITS, habits)

def get_calendar_feed(url):
    with feed_lock:
        if feed_snapshot['url'] == url and time.monotonic() - feed_snapshot['at'] < 300:
            return feed_snapshot['body']
        body = fetch(url)
        feed_snapshot.update(url=url, at=time.monotonic(), body=body)
        return body

def habit_change(payload, importing=False):
    today = dt.date.today()
    marks = dict(habits.get('marks', {}))
    if importing:
        month = payload.get('month', '')
        if not isinstance(month, str) or not re.fullmatch(r'\d{4}-\d{2}', month):
            raise ValueError('Enter a month as YYYY-MM.')
        first = dt.date.fromisoformat(month+'-01')
        if first.year < 1900 or first > today.replace(day=1):
            raise ValueError('Choose a past or current month.')
        count = min(pycal.monthrange(first.year, first.month)[1], today.day if first == today.replace(day=1) else 31)
        missed = payload.get('missed', [])
        if not isinstance(missed, list) or any(type(n) is not int or not 1 <= n <= count for n in missed):
            raise ValueError('Missed days must be valid elapsed dates in that month.')
        for n in range(1, count+1):
            marks[first.replace(day=n).isoformat()] = 'red' if n in missed else 'blue'
    else:
        raw = payload.get('date', '')
        if not isinstance(raw, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',raw): raise ValueError('Invalid date')
        day = dt.date.fromisoformat(raw)
        color = payload.get('color')
        if day.year < 1900 or day > today or color not in ('red','blue'):
            raise ValueError('Choose today or a past day, and red or blue.')
        marks[day.isoformat()] = color
    new = dict(habits, marks=marks)
    save_json(HABITS, new)
    habits.update(new)
    return {'ok': True, 'habits': habits}



def fetch(url):
    with urlopen(Request(url, headers={'User-Agent': 'FireDashboard/5.0'}), timeout=8) as r:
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


def calendar_data(month=None, url=None):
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
                    {'name': c['name'], 'due': c.get('due'), 'done': c.get('dueComplete', False)}
                    for c in sorted(cards, key=lambda c: c.get('pos', 0)) if c['idList'] == l['id']
                ]
            }
            for l in sorted(lists, key=lambda l: l.get('pos', 0))
        ]
    }


def weather_data():
    # Fixed city-level coordinates; no location permission or account credentials.
    q = urlencode({'latitude': 23.59, 'longitude': 58.41, 'timezone': 'Asia/Muscat', 'forecast_days': 1,
        'current': 'temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m,is_day',
        'daily': 'temperature_2m_max,temperature_2m_min'})
    d = json.loads(fetch('https://api.open-meteo.com/v1/forecast?' + q))
    c, daily = d['current'], d['daily']
    code = int(c['weather_code'])
    if code == 0: desc, icon = 'Clear skies', '☀' if c.get('is_day') else '☾'
    elif code in (1, 2): desc, icon = 'Partly cloudy', '⛅'
    elif code == 3: desc, icon = 'Cloudy', '☁'
    elif code in (45, 48): desc, icon = 'Fog', '≋'
    elif code in (71, 73, 75, 77, 85, 86): desc, icon = 'Snow', '❄'
    elif code >= 95: desc, icon = 'Thunderstorms', '⚡'
    elif code in (51,53,55,56,57,61,63,65,66,67,80,81,82): desc, icon = 'Rain', '☂'
    else: desc, icon = 'Conditions unavailable', '☁'
    return {'state':'ok','temp':c.get('temperature_2m'),'humidity':c.get('relative_humidity_2m'),'wind':c.get('wind_speed_10m'), 'high':daily['temperature_2m_max'][0],'low':daily['temperature_2m_min'][0],'desc':desc,'icon':icon}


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


def update(name, force=False):
    fn, interval = sources[name]
    with lock:
        if name in busy or (not force and time.monotonic() - last.get(name, -1e9) < interval):
            return
        busy.add(name)
        last[name] = time.monotonic()
    try:
        result = fn()
        with lock:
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
        if result['level'] is None and shutil.which('termux-battery-status'):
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


HTML = r'''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Fire Dashboard</title><style>
:root{--bg:#09111c;--panel:#111d2b;--panel2:#162638;--line:#24384d;--text:#edf3fb;--muted:#9eb0c5;--blue:#4e7fd8;--blue2:#2e548f;--good:#82d8b0;--warn:#e7bf62;--danger:#e88f8f}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}html,body{margin:0;height:100%;overflow:hidden;background:var(--bg);color:var(--text);font-family:Arial,sans-serif}body{display:flex;flex-direction:column}
.topbar{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 14px;border-bottom:1px solid var(--line);background:linear-gradient(180deg,#0d1725,#0a1320)}
.timebox{display:flex;align-items:baseline;gap:10px;min-width:0}.clock{font-size:40px;font-weight:800;letter-spacing:.5px;line-height:1}.date{font-size:16px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.top-actions{display:flex;align-items:center;gap:10px}.sync-note{font-size:13px;color:var(--muted)}
.btn{border:1px solid var(--line);background:var(--panel2);color:var(--text);border-radius:14px;padding:14px 16px;font-size:17px;min-height:52px;cursor:pointer}.btn.primary{background:var(--blue2);border-color:#426db2}.btn.small{min-height:44px;padding:10px 14px;font-size:15px}.btn.wide{width:100%}
.workspace{display:flex;min-height:0;flex:1}
.sidebar{width:106px;flex:0 0 106px;border-right:1px solid var(--line);padding:6px;background:#0c1623;overflow:auto}.tabbtn{width:100%;text-align:left;margin:0 0 10px 0;font-size:15px;font-weight:700;padding:16px 6px;border-radius:18px;border:1px solid var(--line);background:var(--panel);color:var(--text)}.tabbtn.active{background:linear-gradient(180deg,#3868bd,#294f8f);border-color:#4e7fd8}
.content{flex:1;min-width:0;padding:12px;overflow:auto}
.cards{display:grid;grid-template-columns:repeat(12,1fr);gap:12px}.card{background:linear-gradient(180deg,#132131,#101b29);border:1px solid var(--line);border-radius:18px;padding:14px;min-width:0}.card h2,.card h3{margin:0 0 12px 0}.span-12{grid-column:span 12}.span-8{grid-column:span 8}.span-7{grid-column:span 7}.span-6{grid-column:span 6}.span-5{grid-column:span 5}.span-4{grid-column:span 4}
.list-item{padding:10px 0;border-bottom:1px solid var(--line)}.list-item:last-child{border-bottom:0}.muted{color:var(--muted)}.empty{padding:8px 0;color:var(--muted)}
.section-title{font-size:24px;margin:0 0 10px 0}.big-value{font-size:28px;font-weight:800}.row{display:flex;gap:12px;align-items:center}.row.wrap{flex-wrap:wrap}.stack{display:flex;flex-direction:column;gap:10px}.pill{display:inline-flex;align-items:center;padding:5px 9px;border-radius:999px;background:#1c3048;color:#cfe0fb;font-size:12px;font-weight:700}
.calendar-wrap{display:grid;grid-template-columns:1.35fr .95fr;gap:12px}.month-grid{display:grid;grid-template-columns:repeat(7,1fr);gap:8px}.day-head{font-size:13px;text-align:center;color:var(--muted);padding:4px 0 6px}.day{position:relative;min-height:48px;padding:8px;border-radius:14px;border:1px solid var(--line);background:#0d1825}.day.blank{visibility:hidden}.day.today{outline:2px solid var(--blue)}.day.past::before,.day.past::after{content:'';position:absolute;left:8px;right:8px;top:50%;height:2px;background:rgba(232,143,143,.6);transform:rotate(-12deg)}.day.past::before{transform:rotate(12deg)}.day-num{font-size:18px;font-weight:800}.dots{display:flex;gap:4px;flex-wrap:wrap;margin-top:6px}.dot{width:8px;height:8px;border-radius:50%;background:var(--good)}.day.past .dot{background:var(--warn)}.day-sub{margin-top:5px;font-size:11px;color:var(--muted);line-height:1.2;max-height:30px;overflow:hidden}
.trello-board{display:flex;gap:12px;overflow:auto;align-items:flex-start;padding-bottom:4px}.trello-list{min-width:250px;max-width:290px}.trello-card{padding:10px;border:1px solid var(--line);border-radius:12px;background:#0d1825;margin-bottom:10px}.done{opacity:.7;text-decoration:line-through}
input,textarea{width:100%;background:#0c1623;border:1px solid var(--line);color:var(--text);border-radius:14px;padding:14px;font-size:16px;min-height:52px}textarea{min-height:88px;resize:vertical}.label{font-size:14px;font-weight:700;color:#cad7e7;margin-bottom:6px}.settings-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}.note{font-size:13px;color:var(--muted);line-height:1.45}.success{color:var(--good)}.error{color:var(--danger)}
@media (max-width:650px){.calendar-wrap{grid-template-columns:1fr}.cards .span-8,.cards .span-7,.cards .span-6,.cards .span-5,.cards .span-4{grid-column:span 12}.settings-grid{grid-template-columns:1fr}}

:root{--bg:#0b0c10;--panel:#17191f;--panel2:#242832;--line:#3a414d;--text:#ffffff;--muted:#c0c8d4;--blue:#9bc3ff;--blue2:#234c83;--good:#82e4b3;--warn:#ffcf70;--danger:#ff9299}
body{font-size:16px}.topbar{padding:8px 12px;background:#101217;min-height:62px;flex-shrink:0}.timebox{gap:12px;align-items:center}.clock{font-size:40px;font-variant-numeric:tabular-nums}.date{font-size:15px;color:var(--text);white-space:normal;line-height:1.2}.top-actions{gap:8px}.sync-note{display:none}.btn,.tabbtn{display:flex;align-items:center;justify-content:center;text-align:center;line-height:1.15;white-space:normal;font-weight:700}.btn{background:#262b35;border-color:#454d5c;border-radius:12px;min-height:48px}.btn.primary{background:#28528d;border-color:#94b9ef}.btn.small{min-height:44px;padding:8px 12px}.sidebar{width:88px;flex:0 0 88px;background:#111318;padding:6px;border-color:#30343e}.tabbtn{min-height:58px;padding:8px 2px;margin:0 0 7px 0;font-size:15px;border-radius:12px;background:#1c2028;border-color:#3b414c;flex-direction:column}.tabbtn.active{background:#294a72;border-color:#91c3ff;color:#fff}.tabicon{font-size:20px;line-height:1.15;margin-bottom:3px}.content{padding:9px;overscroll-behavior:contain}.card{background:#171a21;border:1px solid #393f4b;border-radius:14px;padding:12px}.card h2{font-size:20px;margin-bottom:10px}.card h3{font-size:17px}.cards{gap:9px}.muted,.note,.empty{color:#c0c8d4}.list-item{padding:9px 0;border-color:#383e4a;font-size:16px}.list-item .muted{font-size:14px;margin-top:4px}.home-grid{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.2fr);gap:9px;align-items:stretch}.home-timeline{grid-column:1/-1}.rings{display:flex;flex-wrap:wrap;justify-content:space-evenly;align-items:center;gap:8px;padding:6px 0}.ring-unit{flex:1 1 90px;text-align:center;min-width:0}.ring{width:90px;height:90px;border:9px solid #434953;border-radius:50%;margin:0 auto 9px;display:flex;align-items:center;justify-content:center;font-weight:800;font-size:25px;color:#f4f6fb}.ring-name{font-weight:700;font-size:16px}.ring-caption{font-size:12px;color:var(--muted);margin-top:4px}.battery{display:flex;align-items:center;gap:6px;font-size:16px;font-weight:700;white-space:nowrap}.battery-shell{position:relative;width:27px;height:15px;border:2px solid #e4eaf3;border-radius:4px;padding:2px;display:inline-block;margin-right:2px}.battery-shell:after{content:'';position:absolute;right:-5px;top:3px;width:3px;height:5px;background:#e4eaf3;border-radius:1px}.battery-fill{display:block;height:100%;width:0;background:#82e4b3;border-radius:1px}.timeline-row{display:grid;grid-template-columns:94px minmax(0,1fr);align-items:center;gap:9px;border-bottom:1px solid #373d48;padding:9px 0}.timeline-row:last-child{border-bottom:0}.timeline-time{font-size:14px;color:#d7dfeb;font-weight:700;line-height:1.35}.timeline-event{min-width:0;background:#252a34;border-radius:9px;border-left:5px solid #9cc5ff;padding:9px 10px;font-size:17px;font-weight:700;overflow-wrap:break-word}.timeline-event.live{border-color:#82e4b3;background:#1b382d}.timeline-event.past{border-color:#8491a4;color:#c1cad7}.timeline-track{height:5px;background:#444b57;border-radius:5px;margin-top:8px;position:relative}.timeline-bar{height:5px;position:absolute;background:#9cc5ff;border-radius:5px;min-width:2px}.timeline-event.live .timeline-bar{background:#82e4b3}.timeline-event.past .timeline-bar{background:#8491a4}.timeline-scale{display:flex;justify-content:space-between;color:#c0c8d4;font-size:11px;padding-left:103px}.timeline-tag{font-size:11px;color:#9deac0;margin-left:8px}.timeline-summary{color:var(--muted);font-size:14px;margin-bottom:8px}.calendar-wrap{grid-template-columns:minmax(0,1.3fr) minmax(0,1fr);gap:9px}.month-grid{gap:4px}.day{min-height:46px;background:#232831;border-color:#424955;border-radius:8px;padding:5px;text-align:center}.day-num{font-size:18px}.day.today{outline:2px solid #9bc3ff;background:#294a72}.day.past{background:#15171d;color:#b1bac9}.day.past::before,.day.past::after{background:#c58b90;left:6px;right:6px;opacity:.75}.dots{justify-content:center;gap:3px;margin-top:4px}.day-sub{display:none}.trello-list{min-width:200px;max-width:260px;background:#1d2027}.trello-card{background:#252a33;border-color:#414957;border-left:4px solid #9bc3ff;font-size:16px}.trello-list:nth-child(4n+2) .trello-card{border-left-color:#ffbc79}.trello-list:nth-child(4n+3) .trello-card{border-left-color:#82e4b3}.trello-list:nth-child(4n+4) .trello-card{border-left-color:#c7a5ff}input,textarea{background:#101217;border-color:#535d6d;color:#fff;font-size:17px}.label{color:#e2e8f3}.settings-grid{gap:10px}
@media(max-width:740px){.clock{font-size:34px}.date{font-size:13px}.sidebar{width:76px;flex-basis:76px}.tabbtn{font-size:13px;min-height:49px;margin-bottom:5px}.tabicon{font-size:17px}.topbar{min-height:54px;padding:6px 8px}.btn.small{font-size:13px;min-height:40px;padding:6px 9px}.content{padding:6px}.card{padding:9px}.card h2{font-size:18px}.ring{width:72px;height:72px;border-width:7px;font-size:22px}.ring-name{font-size:14px}.home-grid{grid-template-columns:minmax(0,1fr) minmax(0,1.2fr)}.calendar-wrap{grid-template-columns:minmax(0,1.3fr) minmax(0,1fr)}.day-head{font-size:11px}.day{min-height:36px;padding:3px}.day-num{font-size:15px}.timeline-row{grid-template-columns:78px minmax(0,1fr)}.timeline-scale{padding-left:87px}.timeline-event{font-size:15px}.timeline-time{font-size:12px}.list-item{font-size:15px}.list-item .muted{font-size:12px}.battery{font-size:14px}}
@media(max-width:480px){.home-grid,.calendar-wrap{grid-template-columns:1fr}.date{max-width:110px}.battery-shell{width:22px}.sidebar{width:68px;flex-basis:68px}.tabbtn{font-size:12px}}

.home-grid{height:100%;grid-template-rows:minmax(0,47%) minmax(0,1fr)}.home-grid>.card{overflow:auto;min-height:0}.home-grid>.card h2{position:sticky;top:0;background:#171a21;z-index:1}.home-grid .list-item{padding:6px 0}.home-grid .list-item .muted{margin-top:3px}.timeline-row:nth-of-type(4n+2) .timeline-event:not(.live):not(.past){border-left-color:#c7a5ff}.timeline-row:nth-of-type(4n+2) .timeline-event:not(.live):not(.past) .timeline-bar{background:#c7a5ff}.timeline-row:nth-of-type(4n+3) .timeline-event:not(.live):not(.past){border-left-color:#ffbc79}.timeline-row:nth-of-type(4n+3) .timeline-event:not(.live):not(.past) .timeline-bar{background:#ffbc79}.timeline-row:nth-of-type(4n+4) .timeline-event:not(.live):not(.past){border-left-color:#82e4b3}.timeline-row:nth-of-type(4n+4) .timeline-event:not(.live):not(.past) .timeline-bar{background:#82e4b3}
@media(max-height:420px) and (min-width:481px){.home-grid{grid-template-rows:minmax(0,52%) minmax(0,1fr);gap:6px}.home-grid .card h2{margin-bottom:5px}.home-grid .ring{width:58px;height:58px;border-width:6px;margin-bottom:5px;font-size:20px}.home-grid .ring-unit{flex-basis:72px}.home-grid .rings{padding:2px 0;gap:4px}.home-grid .ring-caption{font-size:11px;margin-top:2px}.home-grid .list-item{padding:5px 0}.home-grid .timeline-row{padding:4px 0}.home-grid .timeline-event{padding:6px 8px}.home-grid .timeline-track{margin-top:4px}.tabbtn{min-height:44px;margin-bottom:4px;padding:4px 2px}.tabicon{font-size:16px;margin-bottom:1px}}
@media(max-width:480px){.home-grid{height:auto;grid-template-rows:auto;}.home-grid>.card{overflow:visible}}

/* Additions scoped to new Home, Calendar and Timeline views. Original V3 theme stays intact. */
.home-grid{grid-template-columns:minmax(0,1.25fr) minmax(0,1fr);grid-template-rows:minmax(0,1fr) minmax(0,1fr)}
.home-grid>.card{min-height:0;overflow:auto}.home-progress{display:flex;flex-direction:column;justify-content:center}.home-progress .rings{flex:1;min-height:0;flex-wrap:nowrap;padding:0}.home-progress .ring-unit{flex:1 1 0}.progress-svg{display:block;width:100%;height:clamp(65px,19vh,128px);margin:0 auto 2px}.home-progress .ring-caption{margin-top:2px}.year-progress{padding-top:8px;margin-top:8px;border-top:1px solid var(--line)}.year-labels,.year-ends{display:flex;justify-content:space-between;gap:6px;font-size:13px}.year-labels{font-weight:700}.year-ends{color:var(--muted);font-size:11px;margin-top:4px}.year-track{position:relative;height:8px;background:#434953;border-radius:8px;margin:9px 4px 3px}.year-fill{height:100%;background:var(--good);border-radius:8px}.year-check{position:absolute;top:50%;width:13px;height:13px;border:2px solid #171a21;border-radius:50%;background:var(--good);transform:translate(-50%,-50%)}
.home-schedule .list-item{display:flex;align-items:center;gap:8px;padding:7px 0}.schedule-time{flex:0 0 48px;font-weight:700;font-size:14px;line-height:1.2}.schedule-time small{display:block;color:var(--muted);font-size:12px;font-weight:400}.schedule-name{border-left:3px solid var(--good);padding-left:8px;font-weight:700;font-size:15px;overflow-wrap:anywhere;min-width:0}.home-mini{display:flex;flex-direction:column}.mini-head{display:flex;align-items:center;justify-content:space-between;gap:4px;flex-shrink:0;margin-bottom:3px}.mini-head h2{margin:0!important;font-size:18px;text-align:center}.mini-head .btn{padding:0 10px;min-height:40px;min-width:40px;font-size:22px}.mini-grid{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));grid-template-rows:repeat(7,minmax(0,1fr));flex:1;min-height:130px;align-items:center;text-align:center;gap:1px}.mini-weekday{color:var(--muted);font-size:12px}.mini-day{font-size:17px;font-weight:700;display:flex;justify-content:center;align-items:center;height:100%}.mini-day span{display:flex;align-items:center;justify-content:center;width:26px;height:26px;border-radius:50%}.mini-day.out{color:#626e80}.mini-day.elapsed{color:#8994a6}.mini-day.current span{background:#294a72;outline:1px solid #91c3ff;color:white}.home-weather{display:flex;flex-direction:column}.weather-main{display:flex;align-items:center;gap:12px;flex:1;min-height:60px}.weather-sun{font-size:52px;color:#ffcf70;line-height:1}.weather-temp{font-size:44px;font-weight:800;line-height:1}.weather-desc{color:var(--muted);font-size:16px;margin-top:4px}.weather-stats{display:flex;justify-content:space-between;gap:8px;padding-top:10px;border-top:1px solid var(--line);font-weight:700;font-size:15px}.weather-stats small{display:block;font-weight:400;color:var(--muted);font-size:11px;margin-top:4px}.weather-preview{font-size:11px;font-weight:400;color:var(--muted)}
.calendar-full{height:100%;min-height:300px;grid-template-columns:minmax(0,1.45fr) minmax(0,.85fr)}.calendar-full>.card{min-height:0;overflow:auto}.calendar-full .month-card{display:flex;flex-direction:column}.calendar-full .month-grid{flex:1;grid-template-rows:26px repeat(var(--weeks,6),minmax(34px,1fr));min-height:0}.calendar-full .day{min-height:0;display:flex;flex-direction:column;align-items:center;justify-content:center;aspect-ratio:auto}.calendar-full .day-num{font-size:23px}.calendar-full .day.past{background:#38242b;border-color:#55313a;color:#b8969f;opacity:.72}.calendar-full .day.past::before,.calendar-full .day.past::after{display:none;content:none}.calendar-full .day.past .dot{background:#b77b85}.calendar-full .section-title{font-size:20px}.calendar-full .month-card h2{margin-bottom:6px}
.timeline-full{height:100%;min-height:300px;display:flex;flex-direction:column;overflow:hidden}.timeline-full h2{margin-bottom:6px}.timeline-full .timeline-summary{margin-bottom:6px}.timeline-chart{flex:1;min-height:0;overflow:auto;padding:0 14px 0 0}.timeline-chart-inner{min-height:100%;height:100%;display:flex;flex-direction:column;--label-width:135px;min-width:460px}.time-axis{height:32px;flex:0 0 32px;position:relative;margin-left:var(--label-width)}.time-axis span{position:absolute;transform:translateX(-50%);font-size:10px;color:#8994a6;top:6px;white-space:nowrap}.time-axis .major{font-size:13px;font-weight:800;color:#fff;top:2px}.time-axis span:first-child{transform:none}.time-axis span:last-child{transform:translateX(-100%)}.timeline-lanes{flex:1;min-height:210px;position:relative;display:flex;flex-direction:column}.time-grid{position:absolute;top:0;bottom:0;left:var(--label-width);right:0;pointer-events:none}.time-grid i{position:absolute;height:100%;border-left:1px dotted #555d6b}.time-grid i.major{border-left-color:#9ba5b5}.time-grid .current-line{position:absolute;top:0;bottom:0;width:2px;background:var(--good);z-index:3}.event-lane{display:flex;align-items:stretch;flex:1 1 0;min-height:38px;position:relative}.lane-caption{width:var(--label-width);flex:0 0 var(--label-width);display:flex;flex-direction:column;justify-content:center;padding-right:8px;font-size:14px;font-weight:700;overflow:hidden}.lane-caption small{color:var(--muted);font-weight:400;font-size:12px;margin-top:3px}.lane-plot{flex:1;position:relative;min-width:0}.timed-block{position:absolute;top:12%;bottom:12%;border:1px solid var(--event-color);border-left-width:4px;border-radius:10px;background:var(--event-bg);color:white;box-shadow:inset 0 1px 0 #ffffff29;display:flex;align-items:center;overflow:hidden;white-space:nowrap;padding:4px;font-size:13px;font-weight:700;cursor:pointer}.timed-block span{overflow:hidden;text-overflow:ellipsis}.timed-block.passed{opacity:.66}
@media(max-width:740px){.calendar-full .day-num{font-size:18px}.home-schedule .schedule-name{font-size:13px}.home-schedule .schedule-time{flex-basis:39px;font-size:12px}.schedule-time small{font-size:10px}.mini-day{font-size:14px}.mini-head h2{font-size:15px}.mini-head .btn{min-height:34px;min-width:34px}.mini-day span{width:20px;height:20px}.weather-temp{font-size:34px}.weather-sun{font-size:40px}.weather-desc{font-size:13px}.weather-stats{font-size:12px}.year-labels{font-size:11px}.timeline-chart-inner{--label-width:100px}.lane-caption{font-size:12px}.lane-caption small{font-size:10px}.time-axis span:not(.major){font-size:8px}}
@media(max-height:420px){.home-grid{height:auto;grid-template-rows:repeat(2,minmax(170px,auto))}.home-grid .card{min-height:170px}.calendar-full{min-height:290px}.timeline-full{min-height:290px}.year-progress{padding-top:4px;margin-top:4px}.weather-stats{padding-top:6px}}
/* Compact schedule and aligned time-axis labels. */
.home-schedule .list-item{padding:4px 0;min-height:0}.home-schedule .schedule-time{line-height:1.02}.home-schedule .schedule-time small{line-height:1.05}.home-schedule h2{margin-bottom:5px}.time-axis span:first-child,.time-axis span:last-child{transform:translateX(-50%)}.timeline-chart{padding-right:20px}

.progress-svg{height:110px;height:clamp(65px,19vh,128px)} .timeline-lanes{min-height:210px} .timed-block{min-width:0}.timed-block.instant{width:2px!important;padding:0;border:0;background:var(--event-color)}
/* V5: new features only; retain V4 palette, navigation, Trello and settings. */
.home-grid{grid-template-columns:repeat(6,minmax(0,1fr));grid-template-rows:minmax(0,1.08fr) minmax(0,1fr)}
.home-grid>.home-progress,.home-grid>.home-mini{grid-column:span 3}.home-grid>.home-schedule,.home-grid>.home-tasks,.home-grid>.home-weather{grid-column:span 2}
.home-progress{justify-content:space-between}.home-tile-clock{font-size:32px;line-height:1;font-weight:800;text-align:center;font-variant-numeric:tabular-nums;flex-shrink:0;color:var(--text)}.home-progress .progress-svg{height:clamp(48px,14vh,100px)}.home-progress .rings{min-height:88px}.home-progress .year-progress{margin-top:4px;padding-top:5px}.home-progress .ring-caption{margin-top:0}.home-progress .ring-name{font-size:15px}.mini-day.current span{border-radius:6px}.mini-day.elapsed{color:#9bc3ff}.mini-day.out{color:#505965}.mini-day{min-height:0}.mini-day span{width:25px;height:25px}.mini-grid{min-height:0}.home-grid .home-mini{overflow:hidden}.home-tasks .task-title{font-weight:700;font-size:15px;overflow-wrap:break-word}.home-tasks .muted{font-size:12px}.home-weather .weather-main{gap:6px}.home-weather .weather-temp{font-size:36px}.home-weather .weather-sun{font-size:38px}.home-weather .weather-stats{flex-wrap:wrap;font-size:13px}.home-weather .weather-stats small{font-size:10px}.home-grid>.card h2{font-size:18px}
.month-toolbar{display:flex;align-items:center;justify-content:space-between;gap:4px;flex-shrink:0}.month-toolbar .section-title{margin:0;font-size:21px;font-weight:700}.month-arrows{display:flex;gap:5px}.month-arrows .btn{min-width:42px;padding:5px 10px;font-size:23px}.habit-controls{display:flex;gap:5px;align-items:center;flex-wrap:wrap;margin:5px 0}.habit-controls .btn{font-size:13px;min-height:40px;padding:5px 8px}.habit-target{font-size:13px;color:var(--muted);flex:1;min-width:40px}.mark-blue{background:#294a72;border-color:#91c3ff}.mark-red{background:#582c36;border-color:#e88f8f}.habit-controls button:disabled{opacity:.45}.habit-message:empty{display:none}.habit-message{font-size:12px;color:var(--danger)}.calendar-full .day{color:var(--text);font-family:inherit;cursor:pointer;overflow:hidden;min-width:0}.calendar-full .day.habit-blue{background:#294a72;border-color:#5b86bb;color:#e8f1ff}.calendar-full .day.habit-red{background:#582c36;border-color:#ab5966;color:#ffe0e4}.calendar-full .day.habit-untracked{background:#1c293a;border-color:#354960;color:#9cacc2}.calendar-full .day.selected{outline:2px solid #fff;outline-offset:-2px}.calendar-full .day.today:not(.selected){outline:2px solid var(--blue);outline-offset:-2px}.calendar-full .day.today:not(.habit-red):not(.habit-blue){background:#232831}.hijri-day{font-size:10px;color:#d5c3a0;white-space:nowrap;line-height:1.1;margin-top:3px}.calendar-legend{font-size:11px;color:var(--muted);padding-top:5px;flex-shrink:0}.agenda-card{display:flex;flex-direction:column}.agenda-head{display:flex;align-items:center;justify-content:space-between;gap:5px;flex-shrink:0}.agenda-head h2{margin:0 0 6px}.agenda-head .btn{font-size:12px;padding:5px 8px}.agenda-scroll{flex:1;min-height:0;overflow:auto}.agenda-group{border-left:3px solid #9bc3ff;padding:3px 0 4px 9px;margin:8px 0 13px}.agenda-group:nth-child(3n+2){border-color:#82e4b3}.agenda-group:nth-child(3n+3){border-color:#ffbc79}.agenda-date{font-weight:800;color:#9bc3ff;font-size:14px;margin:0 0 5px}.agenda-event{padding:6px 0;border-bottom:1px solid var(--line);overflow-wrap:break-word}.agenda-event:last-child{border:0}.agenda-name{font-size:15px;font-weight:700}.agenda-event small{font-size:12px;display:block;margin-top:3px}.tracker-grid{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:9px;align-items:start}.tracker-metrics{display:flex;gap:8px}.tracker-metric{flex:1;padding:9px;border:1px solid var(--line);border-radius:10px;background:var(--panel2)}.tracker-metric .big-value{margin:5px 0;color:var(--blue)}.tracker-delta{font-size:18px;font-weight:700;margin-top:10px}.trend-row{display:grid;grid-template-columns:60px 1fr 58px;align-items:center;gap:7px;margin:12px 0;font-size:14px}.trend-track{height:13px;background:#434953;border-radius:6px;overflow:hidden}.trend-fill{display:block;height:100%;background:#9bc3ff;border-radius:6px}.trend-pct{text-align:right}.pattern-row{display:flex;justify-content:space-between;gap:8px;font-size:14px;padding:6px 0;border-bottom:1px solid var(--line)}.tracker-import .label{margin-top:10px}.import-confirm{display:flex;align-items:center;gap:8px;margin:10px 0;font-size:14px}.import-confirm input{width:25px;height:25px;min-height:0;flex-shrink:0}.tracker-import textarea{min-height:65px}.tracker-import .btn{margin-top:8px}
@media(max-height:450px){.home-grid{height:auto;grid-template-rows:minmax(205px,auto) minmax(180px,auto)}.home-grid>.card{min-height:0}.home-progress .progress-svg{height:75px}.home-tile-clock{font-size:25px}.calendar-full{min-height:390px}}@media(max-width:740px){.home-grid .home-weather h2,.home-grid .home-tasks h2,.home-grid .home-schedule h2{font-size:15px}.home-weather .weather-temp{font-size:28px}.home-weather .weather-sun{font-size:28px}.home-weather .weather-stats{font-size:11px;gap:5px}.home-weather .weather-desc{font-size:12px}.home-tasks .task-title{font-size:13px}.home-progress .ring-name{font-size:13px}.home-progress .ring-caption{font-size:11px}.month-toolbar .section-title{font-size:17px}.habit-controls .btn{font-size:11px}.hijri-day{font-size:9px}.calendar-full .day-num{font-size:17px}.calendar-full .month-grid{gap:3px}.agenda-name{font-size:13px}}@media(max-width:480px){.home-grid{height:auto;grid-template-columns:1fr;grid-template-rows:auto}.home-grid>.card{grid-column:1;min-height:180px}.tracker-grid{grid-template-columns:1fr}}


.header-left{display:flex;align-items:center;gap:12px;min-width:0}.settings-shortcut{width:48px;min-width:48px;height:48px;padding:0;font-size:26px;flex-shrink:0}.settings-shortcut.active{background:#294a72;border-color:#91c3ff}.refresh-icon{display:inline-block;margin-right:6px;font-size:20px;line-height:1}.refreshing .refresh-icon{animation:refresh-spin .8s linear infinite}.refreshing{opacity:.85}.refresh-ok{border-color:#82e4b3!important}.refresh-error{border-color:#ff9299!important}@keyframes refresh-spin{to{transform:rotate(360deg)}}.event-lane{flex:0 0 58px;min-height:58px;max-height:58px}.timed-block{top:50%;bottom:auto;height:42px;min-height:42px;max-height:42px;transform:translateY(-50%)}.timeline-chart-inner{height:auto;min-height:100%}.timeline-lanes{flex:1 0 auto}.lane-caption{overflow:hidden}.lane-caption small{flex-shrink:0}.timeline-chart{overflow:auto}@media(max-width:740px){.header-left{gap:7px}.settings-shortcut{width:42px;min-width:42px;height:42px;min-height:42px}.event-lane{flex-basis:52px;min-height:52px;max-height:52px}.timed-block{height:38px;min-height:38px;max-height:38px}}@media(max-width:480px){.header-left .date{font-size:11px}.header-left .timebox{gap:5px}.refresh-icon{margin-right:3px}}
</style></head><body><div class="topbar"><div class="header-left"><button class="btn settings-shortcut" id="settingsBtn" aria-label="Settings" title="Settings">⚙</button><div class="timebox"><div class="clock" id="clock">--:--</div><div class="date" id="date"></div></div></div><div class="top-actions"><div class="battery" id="battery" aria-label="Battery"><span class="battery-shell"><span class="battery-fill" id="batteryFill"></span></span><span id="batteryText">—%</span></div><div class="sync-note" id="syncNote">Syncing…</div><button class="btn small" id="refreshBtn"><span class="refresh-icon" aria-hidden="true">↻</span><span id="refreshLabel" aria-live="polite">Refresh</span></button></div></div><div class="workspace"><aside class="sidebar" id="tabs"></aside><main class="content" id="content"></main></div><script>
(function(){
var tabs=['Home','Calendar','Timeline','Trello','Tracker','AI'];
var tab='Home';
var data={};
var settingsUnlocked=false;
var settingsToken='';
var unlockTimer;
function lockSettings(redraw){if(settingsToken)saveJson('/api/settings/lock',{token:settingsToken},function(){});settingsUnlocked=false;settingsToken='';clearTimeout(unlockTimer);if(redraw)render()}
function opened(r){settingsUnlocked=true;settingsToken=r.token||'';clearTimeout(unlockTimer);unlockTimer=setTimeout(function(){lockSettings(tab==='Settings')},300000);render()}
var pinSet=false;
var content=document.getElementById('content');
var nav=document.getElementById('tabs');
function el(tag,text,cls){var x=document.createElement(tag);if(text!==undefined)x.textContent=text;if(cls)x.className=cls;return x}
function add(parent,tag,text,cls){var x=el(tag,text,cls);parent.appendChild(x);return x}
function clear(node){while(node.firstChild)node.removeChild(node.firstChild)}
function card(parent,title,cls){var c=add(parent,'section',undefined,'card '+(cls||'')); if(title)add(c,'h2',title); return c}
function syncText(){var note=document.getElementById('syncNote');var c=data.calendar||{};var t=data.trello||{};var stamp=t.updated||c.updated||'';note.textContent=stamp?('Updated '+stamp):'';}
function statusMessage(container,d,type){var s=(d||{}).state;var map={unconfigured:'Not connected yet.',loading:'Checking…',dependency:'Calendar packages are missing.',error:'Could not refresh right now.',stale:'Showing cached information.'};if(map[s])add(container,'p',map[s],'empty');return s==='ok'||s==='stale'}
function renderTabs(){var sb=document.getElementById('settingsBtn');sb.className='btn settings-shortcut'+(tab==='Settings'?' active':'');sb.setAttribute('aria-pressed',tab==='Settings'?'true':'false');clear(nav);tabs.forEach(function(t){var b=add(nav,'button',undefined,'tabbtn'+(t===tab?' active':''));var icons={Home:'⌂',Calendar:'▦',Timeline:'◷',Trello:'▤',Tracker:'✓',AI:'✦',Settings:'⚙'};add(b,'span',icons[t],'tabicon');add(b,'span',t);b.onclick=function(){if(tab==='Settings'&&t!=='Settings'){lockSettings(false)}tab=t;render()}})}
var miniMonth=new Date();miniMonth=new Date(miniMonth.getFullYear(),miniMonth.getMonth(),1);
function todayEntries(d){var now=new Date(),ds=new Date(now.getFullYear(),now.getMonth(),now.getDate()),de=new Date(now.getFullYear(),now.getMonth(),now.getDate()+1),today=dateKey(now);return (d.agenda||[]).filter(function(e){if(e.all_day)return e.day===today||(e.start<=today&&e.end&&e.end>today);if(!e.start)return false;var a=new Date(e.start),b=new Date(e.end||e.start);return a<de&&(b>ds||a>=ds)});}
function eventColor(e,i){var colors=[['#9bc3ff','#294a72'],['#82e4b3','#28513f'],['#ffbc79','#69462b'],['#c7a5ff','#4e3869'],['#ff9299','#67333e'],['#7bd8df','#254f57']];if(e.color&&/^#[0-9a-f]{6}$/i.test(e.color))return [e.color,'#252a34'];return colors[i%colors.length];}
function renderWeather(w){var d=data.weather||{state:'loading'};if(d.state!=='ok'&&d.state!=='stale'){add(w,'p',d.state==='loading'?'Loading weather…':'Weather unavailable.','empty');return;}var wm=add(w,'div',undefined,'weather-main');add(wm,'div',d.icon||'☁','weather-sun');var info=add(wm,'div');add(info,'div',d.temp==null?'—':Math.round(d.temp)+'°','weather-temp');add(info,'div',d.desc||'Conditions unavailable','weather-desc');var stats=add(w,'div',undefined,'weather-stats');[[d.high==null||d.low==null?'—':Math.round(d.high)+'° / '+Math.round(d.low)+'°','High / Low'],[d.humidity==null?'—':d.humidity+'%','Humidity'],[d.wind==null?'—':Math.round(d.wind)+' km/h','Wind']].forEach(function(v){var item=add(stats,'div',v[0]);add(item,'small',v[1])});add(w,'div','Open-Meteo'+(d.state==='stale'?' · Cached '+(d.updated||''):' · '+(d.updated||'')),'weather-preview');}
function updateProgress(){var d=new Date(),ds=new Date(d.getFullYear(),d.getMonth(),d.getDate()),de=new Date(d.getFullYear(),d.getMonth(),d.getDate()+1),ms=new Date(d.getFullYear(),d.getMonth(),1),me=new Date(d.getFullYear(),d.getMonth()+1,1),ys=new Date(d.getFullYear(),0,1),ye=new Date(d.getFullYear()+1,0,1);[['day',(d-ds)/(de-ds)*100],['month',(d-ms)/(me-ms)*100]].forEach(function(v){var id=v[0],p=v[1],arc=document.getElementById(id+'Arc');if(!arc)return;arc.setAttribute('stroke-dasharray',(2*Math.PI*48*p/100)+' '+(2*Math.PI*48));document.getElementById(id+'Pct').textContent=p.toFixed(1)+'%';document.getElementById(id+'Left').textContent=(100-p).toFixed(1)+'% left'});var yf=document.getElementById('yearFill');if(yf){var y=(d-ys)/(ye-ys)*100;yf.style.width=y+'%';document.getElementById('yearCheck').style.left=y+'%';document.getElementById('yearPct').textContent=d.getFullYear()+' · '+y.toFixed(1)+'% elapsed';document.getElementById('yearLeft').textContent=(100-y).toFixed(1)+'% left';document.getElementById('yearEnd').textContent='1 Jan '+(d.getFullYear()+1)}var n=document.querySelector('.current-line');if(n)n.style.left=(d-ds)/(de-ds)*100+'%';}
var habitState={start:'',marks:{},hijri:false}, habitBusy=false, trackerDirty=false;
var calendarMonth=new Date();calendarMonth=new Date(calendarMonth.getFullYear(),calendarMonth.getMonth(),1);
var selectedDay='', monthViews={}, monthPending={}, monthGeneration=0;
function monthKey(d){return dateKey(d).slice(0,7)}
function parseDay(s){var p=s.split('-');return new Date(+p[0],+p[1]-1,+p[2])}
function monthDays(d){return new Date(d.getFullYear(),d.getMonth()+1,0).getDate()}
function weekCount(d){return Math.ceil((d.getDay()+monthDays(d))/7)}
function dayStatus(key){var marks=habitState.marks||{};if(marks[key])return marks[key];var today=dateKey(new Date());return habitState.start&&key>=habitState.start&&key<today?'blue':''}
function hijriText(d,full){ // Civil/tabular Islamic calendar, independent of network and WebView Intl support.
 var jd=Math.floor(Date.UTC(d.getFullYear(),d.getMonth(),d.getDate())/86400000)+2440587.5;
 var epoch=1948439.5, year=Math.floor((30*(jd-epoch)+10646)/10631);
 function first(y,m){return 1+Math.ceil(29.5*(m-1))+(y-1)*354+Math.floor((3+11*y)/30)+epoch-1}
 var m=Math.max(1,Math.min(12,Math.ceil((jd-29-first(year,1))/29.5)+1));
 var day=Math.floor(jd-first(year,m)+1);
 var names=['Muh','Saf','Rab I','Rab II','Jum I','Jum II','Raj','Sha','Ram','Shaw','Dhu Q','Dhu H'];
 return day+' '+names[m-1]+(full?' '+year+' AH':'');
}
function renderMini(mini){var h=add(mini,'div',undefined,'mini-head');var prev=add(h,'button','‹','btn small');prev.setAttribute('aria-label','Previous mini calendar month');var title=add(h,'h2');var next=add(h,'button','›','btn small');next.setAttribute('aria-label','Next mini calendar month');var mg=add(mini,'div',undefined,'mini-grid');function draw(){clear(mg);title.textContent=miniMonth.toLocaleDateString('en-GB',{month:'long',year:'numeric'});['S','M','T','W','T','F','S'].forEach(function(w){add(mg,'div',w,'mini-weekday')});var now=dateKey(new Date()),weeks=weekCount(miniMonth);mg.style.gridTemplateRows='repeat('+(weeks+1)+',minmax(0,1fr))';for(var j=0;j<weeks*7;j++){var d=new Date(miniMonth.getFullYear(),miniMonth.getMonth(),j-miniMonth.getDay()+1),out=d.getMonth()!==miniMonth.getMonth(),key=dateKey(d),current=key===now;var cell=add(mg,'div',undefined,'mini-day'+(out?' out':current?' current':key<now?' elapsed':''));add(cell,'span',String(d.getDate()))}}prev.onclick=function(){miniMonth.setMonth(miniMonth.getMonth()-1);draw()};next.onclick=function(){miniMonth.setMonth(miniMonth.getMonth()+1);draw()};draw()}
function renderTasks(panel){var d=data.trello||{state:'loading'};if(!statusMessage(panel,d))return;var today=dateKey(new Date()),items=[];(d.lists||[]).forEach(function(l){(l.cards||[]).forEach(function(c){if(c.due&&!c.done){var due=new Date(c.due);if(!isNaN(due.getTime())&&dateKey(due)===today)items.push({name:c.name,list:l.name,due:due})}})});items.sort(function(a,b){return a.due-b.due});if(!items.length)add(panel,'p','No open cards due today.','empty');items.forEach(function(c){var row=add(panel,'div',undefined,'list-item task-row');add(row,'div',c.name,'task-title');add(row,'div',localTime(c.due)+' · '+c.list,'muted')});}
function monthRequest(force){var key=monthKey(calendarMonth),old=monthViews[key],generation=monthGeneration;if(monthPending[key]||(!force&&old&&Date.now()-old.at<300000))return;monthPending[key]=true;var x=new XMLHttpRequest();x.open('GET','/api/month?month='+key);x.timeout=25000;function finish(result){if(generation!==monthGeneration)return;delete monthPending[key];monthViews[key]={data:result,at:Date.now()};var keys=Object.keys(monthViews);if(keys.length>12)delete monthViews[keys[0]];if(tab==='Calendar'&&monthKey(calendarMonth)===key)renderQuiet()};x.onload=function(){try{finish(JSON.parse(x.responseText))}catch(e){finish({state:'error'})}};x.onerror=x.ontimeout=function(){finish({state:'error'})};x.send()}
function dayEvents(items,key){var d=parseDay(key),end=new Date(d.getFullYear(),d.getMonth(),d.getDate()+1),next=dateKey(end);return items.filter(function(e){if(e.all_day)return (e.start||e.day)<next&&(e.end?e.end>key:e.day===key);if(!e.start)return e.day===key;var a=new Date(e.start),b=new Date(e.end||e.start);return a<end&&(b>d||a>=d)})}
function trackerWrite(path,payload,msg,after){if(habitBusy)return;habitBusy=true;msg.textContent='Saving…';saveJson(path,payload,function(r){habitBusy=false;if(r.ok){habitState=r.habits;after()}else{msg.textContent=r.error||'Could not save.';msg.className='error'}})}
function renderCalendar(){var wrap=add(content,'div',undefined,'calendar-wrap calendar-full');var monthCard=card(wrap,null,'month-card');var head=add(monthCard,'div',undefined,'month-toolbar');var label=add(head,'div',calendarMonth.toLocaleDateString('en-GB',{month:'long',year:'numeric'}),'section-title');var arrows=add(head,'div',undefined,'month-arrows');var prev=add(arrows,'button','‹','btn small');prev.setAttribute('aria-label','Previous month');var next=add(arrows,'button','›','btn small');next.setAttribute('aria-label','Next month');function move(n){var d=new Date(calendarMonth.getFullYear(),calendarMonth.getMonth()+n,1);if(d.getFullYear()<1900||d.getFullYear()>2100)return;calendarMonth=d;selectedDay='';render()};prev.onclick=function(){move(-1)};next.onclick=function(){move(1)};
 var controls=add(monthCard,'div',undefined,'habit-controls');var target=selectedDay||dateKey(new Date());var targetLabel=add(controls,'div',selectedDay?parseDay(selectedDay).toLocaleDateString('en-GB',{day:'numeric',month:'short'})+' selected':'Today','habit-target');var blue=add(controls,'button','Blue ✓','btn small mark-blue');var red=add(controls,'button','Red ×','btn small mark-red');var hij=add(controls,'button',habitState.hijri?'Hijri: on':'Hijri: off','btn small hijri-toggle');hij.setAttribute('aria-pressed',String(!!habitState.hijri));var msg=add(monthCard,'div','','habit-message');blue.disabled=red.disabled=target>dateKey(new Date());function setColor(c){trackerWrite('/api/habits/mark',{date:target,color:c},msg,renderQuiet)};blue.onclick=function(){setColor('blue')};red.onclick=function(){setColor('red')};hij.onclick=function(){trackerWrite('/api/habits/calendar-option',{hijri:!habitState.hijri},msg,renderQuiet)};
 var key=monthKey(calendarMonth),view=monthViews[key],d=view?view.data:{state:'loading'},items=d.agenda||[],today=dateKey(new Date()),weeks=weekCount(calendarMonth);var mg=add(monthCard,'div',undefined,'month-grid');mg.style.setProperty('--weeks',weeks);['Sun','Mon','Tue','Wed','Thu','Fri','Sat'].forEach(function(w){add(mg,'div',w,'day-head')});var offset=calendarMonth.getDay();for(var i=0;i<weeks*7;i++){var day=i-offset+1;if(day<1||day>monthDays(calendarMonth)){add(mg,'div',undefined,'day blank');continue}var date=new Date(calendarMonth.getFullYear(),calendarMonth.getMonth(),day),iso=dateKey(date),color=dayStatus(iso),implicit=iso<today&&!color;var c=add(mg,'button',undefined,'day'+(iso===today?' today':'')+(iso===selectedDay?' selected':'')+(color?' habit-'+color:implicit?' habit-untracked':''));c.setAttribute('aria-label',iso+(color?' '+color:implicit?' untracked':''));c.setAttribute('data-date',iso);add(c,'div',String(day),'day-num');if(habitState.hijri)add(c,'small',hijriText(date,false),'hijri-day');var es=dayEvents(items,iso);if(es.length){var dots=add(c,'div',undefined,'dots');for(var j=0;j<Math.min(es.length,3);j++)add(dots,'span',undefined,'dot')};c.onclick=(function(k){return function(){selectedDay=selectedDay===k?'':k;render()}})(iso)}
 var footer=add(monthCard,'div','Blue = target met · Red = missed · Dim blue = untracked','calendar-legend');if(habitState.hijri)add(footer,'div','Hijri civil dates · local moon sighting may differ.');
 var agenda=card(wrap,null,'agenda-card');var ah=add(agenda,'div',undefined,'agenda-head');add(ah,'h2',selectedDay?parseDay(selectedDay).toLocaleDateString('en-GB',{weekday:'short',day:'numeric',month:'short'}):'Agenda');if(selectedDay){var reset=add(ah,'button','All days','btn small');reset.onclick=function(){selectedDay='';render()}};if(habitState.hijri&&selectedDay)add(agenda,'div',hijriText(parseDay(selectedDay),true),'note');if(statusMessage(agenda,d)){var scroll=add(agenda,'div',undefined,'agenda-scroll');var keys=selectedDay?[selectedDay]:[];if(!selectedDay){for(var a=1;a<=monthDays(calendarMonth);a++)keys.push(dateKey(new Date(calendarMonth.getFullYear(),calendarMonth.getMonth(),a)))}var count=0;keys.forEach(function(k){var es=dayEvents(items,k);if(!es.length)return;count+=es.length;var group=add(scroll,'section',undefined,'agenda-group');group.setAttribute('data-date',k);add(group,'div',parseDay(k).toLocaleDateString('en-GB',{weekday:'short',day:'numeric',month:'short'}),'agenda-date');es.forEach(function(e){var row=add(group,'div',undefined,'agenda-event');add(row,'div',e.name,'agenda-name');var start=new Date(e.start),end=e.end?new Date(e.end):null;var time=e.all_day?'All day':(e.day<k?'00:00':localTime(start))+(end?' – '+(dateKey(end)>k?'24:00':localTime(end)):'');add(row,'small',time,'muted')})});if(!count)add(scroll,'p',selectedDay?'No events on this day.':'No events this month.','empty');}
 monthRequest(false);
}

function monthStats(d){var blue=0,red=0,assumed=0;for(var i=1;i<=monthDays(d);i++){var key=dateKey(new Date(d.getFullYear(),d.getMonth(),i)),v=dayStatus(key);if(v==='blue'){blue++;if(!(habitState.marks||{})[key])assumed++}else if(v==='red')red++}return {blue:blue,red:red,total:blue+red,assumed:assumed,rate:blue+red?100*blue/(blue+red):null}}
function pct(v){return v===null?'—':v.toFixed(1)+'%'}
function renderTracker(){trackerDirty=false;var g=add(content,'div',undefined,'tracker-grid');var now=new Date(),current=new Date(now.getFullYear(),now.getMonth(),1),last=new Date(now.getFullYear(),now.getMonth()-1,1),a=monthStats(current),b=monthStats(last);var summary=card(g,'Habit tracker','tracker-summary');var metrics=add(summary,'div',undefined,'tracker-metrics');[[current.toLocaleDateString('en-GB',{month:'short',year:'numeric'}),a],[last.toLocaleDateString('en-GB',{month:'short',year:'numeric'}),b]].forEach(function(v){var m=add(metrics,'div',undefined,'tracker-metric');add(m,'div',v[0],'muted');add(m,'div',pct(v[1].rate),'big-value');add(m,'div',v[1].blue+' met · '+v[1].red+' missed','note');add(m,'div',v[1].total+' counted'+(v[1].assumed?' · '+v[1].assumed+' default blue':''),'note')});var delta=a.rate===null||b.rate===null?null:a.rate-b.rate;add(summary,'div',delta===null?'Import last month to compare.':(delta>0?'+':'')+delta.toFixed(1)+' percentage points vs last month',delta===null?'note':delta>=0?'success tracker-delta':'error tracker-delta');add(summary,'p','Current month to date vs recorded days last month. Past days from your tracking start default to blue; today counts only after you mark it.','note');var trend=card(g,'Six-month progress','tracker-trend');for(var i=5;i>=0;i--){var d=new Date(current.getFullYear(),current.getMonth()-i,1),st=monthStats(d),row=add(trend,'div',undefined,'trend-row');add(row,'div',d.toLocaleDateString('en-GB',{month:'short',year:'2-digit'}));var tr=add(row,'div',undefined,'trend-track');if(st.rate!==null){var fill=add(tr,'span',undefined,'trend-fill');fill.style.width=st.rate+'%'}add(row,'div',pct(st.rate),'trend-pct');}var patterns=card(g,'Missed-day patterns','tracker-pattern');var counts=[0,0,0,0,0,0,0],misses=[0,0,0,0,0,0,0],cut=new Date(now.getFullYear(),now.getMonth(),now.getDate()-89),marks=habitState.marks||{};Object.keys(marks).forEach(function(k){var d=parseDay(k);if(d>=cut&&k<=dateKey(now)){counts[d.getDay()]++;if(marks[k]==='red')misses[d.getDay()]++}});var names=['Sun','Mon','Tue','Wed','Thu','Fri','Sat'],risk=[];names.forEach(function(n,i){var r=add(patterns,'div',undefined,'pattern-row');add(r,'span',n);add(r,'span',counts[i]?misses[i]+'/'+counts[i]+' missed · '+Math.round(misses[i]/counts[i]*100)+'%':'No recorded days','muted');if(counts[i]>=3&&misses[i]>=2)risk.push({name:n,rate:misses[i]/counts[i],n:counts[i]})});risk.sort(function(x,y){return y.rate-x.rate});add(patterns,'p',risk.length?'Watch '+risk[0].name+': highest observed missed rate among weekdays with ≥3 records and ≥2 misses.':'Not enough repeated misses to identify a reliable weekday pattern.','note');add(patterns,'p','Last 90 days, explicit or imported records only. Observations, not predictions.','note');var imp=card(g,'Import previous month','tracker-import');add(imp,'p','Enter a month and all missed day numbers. Every other elapsed date in that month will be recorded blue. This replaces existing marks for that month.','note');var m=field(imp,'Month (YYYY-MM)','text','importMonth',monthKey(last));m.value=monthKey(last);var missed=field(imp,'Missed day numbers','textarea','importMissed','Example: 3, 8, 21 (blank = none)');var check=add(imp,'label',undefined,'import-confirm');var cb=add(check,'input');cb.type='checkbox';m.oninput=missed.oninput=cb.onchange=function(){trackerDirty=true};add(check,'span','Replace records for this month');var msg=add(imp,'div','','note');var btn=add(imp,'button','Import month','btn wide primary');btn.onclick=function(){if(!cb.checked){msg.textContent='Confirm replacement first.';return}var raw=missed.value.trim();if(raw&&!/^\d+(?:[\s,]+\d+)*$/.test(raw)){msg.textContent='Use day numbers separated by commas or spaces.';return}var days=raw?raw.split(/[\s,]+/).map(Number):[];trackerWrite('/api/habits/import',{month:m.value.trim(),missed:days},msg,function(){render();var n=content.querySelector('.tracker-import');if(n)add(n,'p','Month imported successfully.','success')})};}

function renderHome(){var grid=add(content,'div',undefined,'home-grid');var left=card(grid,null,'home-progress');var hc=add(left,'div',new Date().toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'}),'home-tile-clock');hc.id='homeClock';var rings=add(left,'div',undefined,'rings');['day','month'].forEach(function(id,i){var unit=add(rings,'div',undefined,'ring-unit');var svg=add(unit,'div');svg.innerHTML='<svg class="progress-svg" viewBox="0 0 120 120"><circle cx="60" cy="60" r="48" fill="none" stroke="#434953" stroke-width="9"/><circle id="'+id+'Arc" cx="60" cy="60" r="48" fill="none" stroke="'+(i?'#82e4b3':'#9bc3ff')+'" stroke-width="9" stroke-linecap="round" transform="rotate(-90 60 60)"/><text id="'+id+'Pct" x="60" y="60" fill="#ffffff" text-anchor="middle" font-size="24" font-weight="700">—</text><text x="60" y="77" fill="#c0c8d4" text-anchor="middle" font-size="11">elapsed</text></svg>';add(unit,'div',i?'Month':'Day','ring-name');var leftText=add(unit,'div','—','ring-caption');leftText.id=id+'Left';});var year=add(left,'div',undefined,'year-progress');year.innerHTML='<div class="year-labels"><span id="yearPct"></span><span id="yearLeft"></span></div><div class="year-track"><div id="yearFill" class="year-fill"></div><div id="yearCheck" class="year-check"></div></div><div class="year-ends"><span>1 Jan</span><span id="yearEnd"></span></div>';var mini=card(grid,null,'home-mini');renderMini(mini);var right=card(grid,'Today’s schedule','home-schedule');var cd=data.calendar||{state:'loading'};if(statusMessage(right,cd)){var events=todayEntries(cd);if(!events.length)add(right,'p','No events today.','empty');events.forEach(function(e,i){var row=add(right,'div',undefined,'list-item');var time=add(row,'div',e.all_day?'All day':localTime(new Date(e.start)),'schedule-time');if(!e.all_day&&e.end)add(time,'small',localTime(new Date(e.end)));var name=add(row,'div',e.name,'schedule-name');name.style.borderLeftColor=eventColor(e,i)[0]});}var tasks=card(grid,'Today’s tasks','home-tasks');renderTasks(tasks);var w=card(grid,'Weather · Muscat','home-weather');renderWeather(w);updateProgress();}
function dateKey(d){return d.getFullYear()+'-'+('0'+(d.getMonth()+1)).slice(-2)+'-'+('0'+d.getDate()).slice(-2)}
function localTime(d){return ('0'+d.getHours()).slice(-2)+':'+('0'+d.getMinutes()).slice(-2)}
function upcoming(items){var now=Date.now();return items.filter(function(e){if(e.all_day)return e.day>=dateKey(new Date());if(!e.start)return true;var finish=new Date(e.end||e.start).getTime();return isNaN(finish)||finish>=now})}
function renderTimelineInto(panel,limit){var d=data.calendar||{state:'loading'};if(!statusMessage(panel,d))return;var now=new Date(),today=dateKey(now),startDay=new Date(now.getFullYear(),now.getMonth(),now.getDate()),endDay=new Date(now.getFullYear(),now.getMonth(),now.getDate()+1);var entries=(d.agenda||[]).filter(function(e){if(e.all_day)return e.day===today||(e.start&&e.start<=today&&e.end&&e.end>today);if(!e.start)return e.day===today;var a=new Date(e.start),b=new Date(e.end||e.start);return a<endDay&&(b>startDay||a>=startDay)});if(!entries.length){add(panel,'p','No events today.','empty');return}var scale=add(panel,'div',undefined,'timeline-scale');['00','06','12','18','24'].forEach(function(h){add(scale,'span',h)});entries.slice(0,limit).forEach(function(e,i){var row=add(panel,'div',undefined,'timeline-row');var a=e.start&&!e.all_day?new Date(e.start):null,b=e.end&&!e.all_day?new Date(e.end):null;var valid=a&&!isNaN(a.getTime()),endValid=b&&!isNaN(b.getTime());var t=e.all_day?'All day':valid?localTime(a)+(endValid?' – '+localTime(b):''):e.when||'';add(row,'div',t,'timeline-time');var state=valid&&endValid&&a<=now&&b>now?' live':valid&&(endValid?b:a)<now?' past':'';var ev=add(row,'div',e.name,'timeline-event'+state);if(state===' live')add(ev,'span','NOW','timeline-tag');if(valid&&endValid&&b>a){var left=Math.max(0,Math.min(100,(a-startDay)/(endDay-startDay)*100));var right=Math.max(left,Math.min(100,(b-startDay)/(endDay-startDay)*100));var tr=add(ev,'div',undefined,'timeline-track');var bar=add(tr,'div',undefined,'timeline-bar');bar.style.left=left+'%';bar.style.width=(right-left)+'%'}});if(entries.length>limit)add(panel,'p','Open Timeline for all '+entries.length+' events.','note')}
function renderTimeline(){var p=card(content,'Today’s timeline','timeline-full');var subtitle=add(p,'div',new Date().toLocaleDateString([],{weekday:'long',day:'numeric',month:'long'}),'timeline-summary');var cd=data.calendar||{state:'loading'};if(!statusMessage(p,cd))return;var entries=todayEntries(cd);if(!entries.length){add(p,'p','No events today.','empty');return;}var wrap=add(p,'div',undefined,'timeline-chart');var inner=add(wrap,'div',undefined,'timeline-chart-inner');var axis=add(inner,'div',undefined,'time-axis');var lanes=add(inner,'div',undefined,'timeline-lanes');var grid=add(lanes,'div',undefined,'time-grid');for(var i=0;i<=24;i++){var major=i%6===0;var t=add(axis,'span',('0'+i).slice(-2)+(major?':00':''),major?'major':'');t.style.left=i/24*100+'%';var line=add(grid,'i',undefined,major?'major':'');line.style.left=i/24*100+'%'}add(grid,'div',undefined,'current-line');var now=new Date(),ds=new Date(now.getFullYear(),now.getMonth(),now.getDate()),de=new Date(now.getFullYear(),now.getMonth(),now.getDate()+1);entries.forEach(function(e,j){var a=new Date(e.start),b=new Date(e.end||e.start),start=e.all_day?0:Math.max(0,Math.min(100,(a-ds)/(de-ds)*100)),end=e.all_day?100:Math.max(start,Math.min(100,(b-ds)/(de-ds)*100));var c=eventColor(e,j);var lane=add(lanes,'div',undefined,'event-lane');var label=add(lane,'div',e.name,'lane-caption');add(label,'small',e.all_day?'All day':localTime(a)+' – '+(b>=de?'24:00':localTime(b)));var plot=add(lane,'div',undefined,'lane-plot');var block=add(plot,'button',undefined,'timed-block'+(!e.all_day&&b<now?' passed':'')+(end===start?' instant':''));block.style.left=start+'%';block.style.width=(end-start)+'%';block.style.setProperty('--event-color',c[0]);block.style.setProperty('--event-bg',c[1]);block.title=e.name+' · '+(e.all_day?'All day':localTime(a)+' – '+(b>=de?'24:00':localTime(b)));block.onclick=function(){subtitle.textContent=block.title};add(block,'span',e.name)});lanes.style.minHeight=Math.max(210,entries.length*58)+'px';updateProgress();}
function renderAgenda(panel,limit){var d=data.calendar||{state:'loading'}; if(!statusMessage(panel,d)) return; var items=upcoming(d.agenda||d.items||[]); if(!items.length){add(panel,'p','No upcoming events.','empty'); return;} items.slice(0,limit).forEach(function(e){var row=add(panel,'div',undefined,'list-item'); add(row,'div',e.name); add(row,'div',e.when,'muted');});}
function renderTrelloLists(parent,small){var d=data.trello||{state:'loading'}; if(!statusMessage(parent,d)) return; var lists=d.lists||[]; if(!lists.length){add(parent,'p','No open lists.','empty'); return;} var board=add(parent,'div',undefined,'trello-board'); lists.slice(0,small?2:100).forEach(function(l){var col=add(board,'section',undefined,'card trello-list'); add(col,'h3',l.name+' ('+l.cards.length+')'); (l.cards||[]).slice(0,small?4:200).forEach(function(c){var row=add(col,'div',undefined,'trello-card'+(c.done?' done':'')); add(row,'div',c.name); if(c.due){add(row,'div',(c.done?'Completed · ':'Due · ')+new Date(c.due).toLocaleString(),'muted');}}); if(!(l.cards||[]).length) add(col,'p','No cards.','empty');});}
function renderTrello(){var grid=add(content,'div',undefined,'cards'); var board=card(grid,'Trello board','span-12'); renderTrelloLists(board,false);}
function renderAI(){var grid=add(content,'div',undefined,'cards'); var c=card(grid,'AI assistant','span-12'); add(c,'p','AI integrations not connected.','note');}
function field(parent,label,type,id,placeholder){var wrap=add(parent,'div'); add(wrap,'div',label,'label'); var inp=document.createElement(type==='textarea'?'textarea':'input'); if(type!=='textarea') inp.type=type||'text'; inp.autocomplete='off'; inp.spellcheck=false; if(/pin/i.test(id))inp.inputMode='numeric'; inp.id=id; if(placeholder) inp.placeholder=placeholder; wrap.appendChild(inp); return inp;}
function saveJson(url,obj,cb){var xhr=new XMLHttpRequest(); xhr.open('POST',url); xhr.setRequestHeader('Content-Type','application/json'); xhr.onload=function(){try{cb(JSON.parse(xhr.responseText||'{}'),xhr.status)}catch(e){cb({ok:false,error:'Bad response'},xhr.status)}}; xhr.onerror=function(){cb({ok:false,error:'Network error'},0)}; xhr.send(JSON.stringify(obj));}
function renderSettings(){var grid=add(content,'div',undefined,'cards'); var box=card(grid,'Settings','span-12'); add(box,'p','Change your private calendar and Trello credentials here. Secrets are not displayed back to the screen.','note'); if(!pinSet && !settingsUnlocked){ var setWrap=add(box,'div',undefined,'stack'); add(setWrap,'p','Create a PIN first to protect changes.','note'); field(setWrap,'New PIN','password','newPin','6–12 digits'); field(setWrap,'Confirm PIN','password','confirmPin','Repeat the PIN'); var status=add(setWrap,'div',''); var btn=add(setWrap,'button','Create PIN','btn wide primary'); btn.onclick=function(){var a=document.getElementById('newPin').value; var b=document.getElementById('confirmPin').value; if(!/^\d{6,12}$/.test(a)){status.textContent='PIN must contain 6–12 digits.';status.className='error';return} if(a!==b){status.textContent='PINs do not match.';status.className='error';return} saveJson('/api/settings/set-pin',{new_pin:a},function(r){if(r.ok){status.textContent='PIN saved.';status.className='success'; pinSet=true; opened(r);}else{status.textContent=r.error||'Could not save PIN.';status.className='error';}})}; return; }
 if(pinSet && !settingsUnlocked){ var unlock=add(box,'div',undefined,'stack'); field(unlock,'Enter PIN','password','unlockPin','PIN'); var status2=add(unlock,'div',''); var btn2=add(unlock,'button','Unlock settings','btn wide primary'); btn2.onclick=function(){var pin=document.getElementById('unlockPin').value; saveJson('/api/settings/unlock',{pin:pin},function(r){if(r.ok){opened(r)}else{status2.textContent=r.error||'Wrong PIN.';status2.className='error';}})}; return; }
 var forms=add(box,'div',undefined,'settings-grid'); var left=add(forms,'div',undefined,'stack'); var right=add(forms,'div',undefined,'stack'); field(left,'Google Calendar secret iCal URL','password','cfgCalendar','Leave blank to keep current value'); field(left,'Trello board ID / short link','text','cfgBoard','Leave blank to keep current value'); field(right,'Trello API key','password','cfgKey','Leave blank to keep current value'); field(right,'Trello read-only token','password','cfgToken','Leave blank to keep current value'); var msg=add(box,'div',''); var row=add(box,'div',undefined,'row wrap'); var saveBtn=add(row,'button','Save integrations','btn primary'); var lockBtn=add(row,'button','Lock settings','btn'); saveBtn.onclick=function(){saveJson('/api/settings/update',{token:settingsToken,calendar:document.getElementById('cfgCalendar').value,trello_board:document.getElementById('cfgBoard').value,trello_key:document.getElementById('cfgKey').value,trello_token:document.getElementById('cfgToken').value},function(r){if(r.ok){msg.textContent='Saved. Refreshing data…';msg.className='success';monthGeneration++;monthViews={};monthPending={}; sync(true); document.getElementById('cfgCalendar').value=''; document.getElementById('cfgBoard').value=''; document.getElementById('cfgKey').value=''; document.getElementById('cfgToken').value='';} else {msg.textContent=r.error||'Save failed.';msg.className='error';}})}; lockBtn.onclick=function(){lockSettings(true)};
 var pinCard=card(box,'Change PIN'); field(pinCard,'Current PIN','password','oldPin','Required'); field(pinCard,'New PIN','password','nextPin','6–12 digits'); field(pinCard,'Confirm new PIN','password','nextPin2','Repeat new PIN'); var msg2=add(pinCard,'div',''); var pinBtn=add(pinCard,'button','Change PIN','btn wide'); pinBtn.onclick=function(){var oldp=document.getElementById('oldPin').value; var n1=document.getElementById('nextPin').value; var n2=document.getElementById('nextPin2').value; if(!/^\d{6,12}$/.test(n1)){msg2.textContent='New PIN must contain 6–12 digits.';msg2.className='error';return} if(n1!==n2){msg2.textContent='New PINs do not match.';msg2.className='error';return} saveJson('/api/settings/change-pin',{token:settingsToken,pin:oldp,new_pin:n1},function(r){if(r.ok){lockSettings(true);}else{msg2.textContent=r.error||'PIN change failed.';msg2.className='error';}})};
 }
 function render(){renderTabs(); clear(content); syncText(); if(tab==='Home') renderHome(); else if(tab==='Calendar') renderCalendar(); else if(tab==='Timeline') renderTimeline(); else if(tab==='Trello') renderTrello(); else if(tab==='Tracker') renderTracker(); else if(tab==='AI') renderAI(); else renderSettings();}
 function renderQuiet(){var top=content.scrollTop;var panels=content.querySelectorAll('.home-grid>.card,.trello-board,.agenda-scroll,.month-card');var offsets=[];for(var i=0;i<panels.length;i++)offsets.push([panels[i].scrollTop,panels[i].scrollLeft]);render();content.scrollTop=top;panels=content.querySelectorAll('.home-grid>.card,.trello-board,.agenda-scroll,.month-card');for(var j=0;j<panels.length&&j<offsets.length;j++){panels[j].scrollTop=offsets[j][0];panels[j].scrollLeft=offsets[j][1]}}
 var minuteKey=''; function tick(){var d=new Date();var m=dateKey(d)+' '+localTime(d);if(minuteKey&&minuteKey!==m&&(tab==='Home'||tab==='Timeline'||tab==='Calendar'||(tab==='Tracker'&&!trackerDirty&&minuteKey.slice(0,10)!==m.slice(0,10))))renderQuiet();minuteKey=m; var homeClock=document.getElementById('homeClock');if(homeClock)homeClock.textContent=d.toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'}); document.getElementById('clock').textContent=d.toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'}); document.getElementById('date').textContent=d.toLocaleDateString([],{weekday:'long',day:'numeric',month:'long',year:'numeric'}); updateProgress(); }
 var previous='',manualBusy=false; function sync(force,done){if(manualBusy&&!done)return;var xhr=new XMLHttpRequest(); xhr.open('GET','/api/state'+(done?'?refresh=1&t='+Date.now():force?('?t='+(Date.now())):''));xhr.timeout=45000; xhr.onload=function(){ if(xhr.status===200){ try{ var payload=JSON.parse(xhr.responseText); var text=JSON.stringify(payload); if(text!==previous || force){ previous=text; data=payload.data||{}; var changed=pinSet!==!!payload.meta.pin_set; var firstHabits=!habitState.start;var habitsChanged=JSON.stringify(habitState)!==JSON.stringify(payload.meta.habits||habitState);if(!habitBusy)habitState=payload.meta.habits||habitState; pinSet=!!payload.meta.pin_set; syncText(); if((tab!=='Settings'&&tab!=='Tracker')||changed||(tab==='Tracker'&&firstHabits)||(tab==='Tracker'&&habitsChanged&&!habitBusy&&!trackerDirty&&document.activeElement.tagName!=='INPUT'&&document.activeElement.tagName!=='TEXTAREA'))renderQuiet(); } if(done)done(!payload.meta.refresh_pending&&Object.keys(payload.data||{}).every(function(k){return ['ok','unconfigured','not_configured','missing'].indexOf(payload.data[k].state)>=0;})); }catch(e){if(done)done(false)} }else if(done)done(false); };xhr.onerror=xhr.ontimeout=function(){if(done)done(false)}; xhr.send() }
 var browserBattery=false;function showBattery(level,charging){var known=typeof level==='number'&&isFinite(level)&&level>=0&&level<=100;var fill=document.getElementById('batteryFill');fill.style.width=(known?level:0)+'%';fill.style.background=known&&level<=15?'#ff9299':'#82e4b3';document.getElementById('batteryText').textContent=(known?Math.round(level)+'%':'—%')+(charging===true?' ⚡':'');document.getElementById('battery').title=known?(charging===true?'Charging':'Battery level'):'Battery reading unavailable'}function batteryPoll(){if(browserBattery)return;var x=new XMLHttpRequest();x.open('GET','/api/battery');x.onload=function(){try{var b=JSON.parse(x.responseText);if(!browserBattery)showBattery(b.level,b.charging)}catch(e){}};x.send()}if(navigator.getBattery){try{navigator.getBattery().then(function(b){function read(){if(typeof b.level==='number'&&isFinite(b.level)){browserBattery=true;showBattery(b.level*100,b.charging)}}read();b.addEventListener('levelchange',read);b.addEventListener('chargingchange',read)},batteryPoll)}catch(e){batteryPoll()}}batteryPoll();setInterval(batteryPoll,60000);document.getElementById('settingsBtn').onclick=function(){if(tab==='Settings'){lockSettings(false);tab='Home'}else{tab='Settings'}render()};var refreshTimer;document.getElementById('refreshBtn').onclick=function(){if(manualBusy)return;manualBusy=true;clearTimeout(refreshTimer);var b=this,l=document.getElementById('refreshLabel');b.disabled=true;b.className='btn small refreshing';l.textContent='Syncing…';var started=Date.now();if(tab==='Calendar')monthRequest(true);batteryPoll();sync(true,function(ok){setTimeout(function(){manualBusy=false;b.disabled=false;b.className='btn small '+(ok?'refresh-ok':'refresh-error');l.textContent=ok?'Updated':'Check sync';refreshTimer=setTimeout(function(){b.className='btn small';l.textContent='Refresh'},2500)},Math.max(0,500-(Date.now()-started)))})}; tick(); render(); sync(true); setInterval(tick,1000); setInterval(function(){sync(false)},10000);
})();</script></body></html>'''


class Handler(BaseHTTPRequestHandler):
    def _check_host(self):
        host = self.headers.get('Host', '')
        return host in ('127.0.0.1:8080', 'localhost:8080')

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
        if self.path == '/':
            body = HTML.encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)
        elif self.path.startswith('/api/month?month='):
            raw = self.path.split('=',1)[1]
            if not re.fullmatch(r'\d{4}-\d{2}', raw):
                self._send_json({'state':'error'},400); return
            try:
                month = dt.date.fromisoformat(raw+'-01')
                if not 1900 <= month.year <= 2100: raise ValueError()
            except ValueError:
                self._send_json({'state':'error'},400); return
            url = config.get('calendar','')
            key = hashlib.sha256(url.encode()).hexdigest() + ':' + raw
            try:
                result = calendar_data(month, url)
                if result.get('state') == 'ok':
                    result['updated'] = dt.datetime.now().astimezone().strftime('%d %b %H:%M')
                    with lock:
                        if config.get('calendar','') == url:
                            month_cache.pop(key,None)
                            month_cache[key] = result
                            while len(month_cache)>12: month_cache.pop(next(iter(month_cache)))
                            save_json(MONTH_CACHE,month_cache)
            except Exception:
                with lock:
                    result = dict(month_cache[key],state='stale') if key in month_cache else {'state':'error'}
            self._send_json(result)
        elif self.path == '/api/battery':
            self._send_json(battery_data())
        elif self.path.startswith('/api/state'):
            force = 'refresh=1' in self.path.split('?', 1)[-1].split('&')
            workers = []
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
                meta = {'pin_set': pin_configured(config), 'habits': json.loads(json.dumps(habits)), 'refresh_pending': bool(busy)}
            self._send_json({'data': state, 'meta': meta})
        else:
            self.send_error(404)

    def do_POST(self):
        if not self._check_host():
            self.send_error(403)
            return
        if self.headers.get('Origin') not in ('http://127.0.0.1:8080','http://localhost:8080') or self.headers.get('Content-Type','').split(';')[0] != 'application/json':
            self._send_json({'ok':False,'error':'Forbidden'},403); return
        try: length = int(self.headers.get('Content-Length', '0') or '0')
        except ValueError: length = 0
        if not 0 < length <= 16384:
            self._send_json({'ok':False,'error':'Invalid request'},400); return
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode() or '{}')
        except Exception:
            self._send_json({'ok': False, 'error': 'Invalid JSON'}, 400)
            return
        if not isinstance(payload, dict):
            self._send_json({'ok':False,'error':'Invalid request'},400); return
        status = 200
        response = {'ok':False,'error':'Unlock settings first'}
        with lock:
            now = time.monotonic()
            for t in list(sessions):
                if not valid_session(t): sessions.pop(t, None)
            token = str(payload.get('token',''))
            if self.path in ('/api/habits/mark','/api/habits/import'):
                try:
                    response = habit_change(payload, self.path.endswith('/import'))
                except (ValueError, TypeError, OverflowError):
                    status=400; response={'ok':False,'error':'Invalid date or missed-day list. Use elapsed dates only.'}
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
                    failed_attempts.clear(); response={'ok':True,'token':new_session()}
                else:
                    failed_attempts.append(now); status=403; response={'ok':False,'error':'Wrong PIN'}
            elif self.path == '/api/settings/lock':
                sessions.pop(token,None); response={'ok':True}
            elif not valid_session(token): status=403
            elif self.path == '/api/settings/change-pin':
                new_pin=str(payload.get('new_pin',''))
                if not verify_pin(config,str(payload.get('pin',''))): status=403; response={'ok':False,'error':'Wrong PIN'}
                elif not re.fullmatch(r'[0-9]{6,12}',new_pin): status=400; response={'ok':False,'error':'Use 6–12 digits'}
                else:
                    set_pin(config,new_pin); save_json(CONFIG,config); sessions.clear(); response={'ok':True}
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
        self._send_json(response,status)
        return
        self.send_error(404)

    def log_message(self, *args):
        pass


if __name__ == '__main__':
    server = ThreadingHTTPServer(('127.0.0.1', 8080), Handler)
    print('Fire Dashboard v6 running at http://127.0.0.1:8080', flush=True)
    server.serve_forever()
