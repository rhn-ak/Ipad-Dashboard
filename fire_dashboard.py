#!/usr/bin/env python3
"""Local Fire tablet dashboard v2 with bigger UI, sidebar navigation, month calendar,
PIN-protected settings, and no gaming tab.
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
cache = read_json(CACHE)
lock = threading.Lock()


def fetch(url):
    with urlopen(Request(url, headers={'User-Agent': 'FireDashboard/2.0'}), timeout=8) as r:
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


def calendar_data():
    url = config.get('calendar', '')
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

    cal = icalendar.Calendar.from_ical(fetch(url))
    now = dt.datetime.now().astimezone()
    today = now.date()

    agenda_events = recurring_ical_events.of(cal).between(today, today + dt.timedelta(days=21))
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
        agenda.append({
            'name': str(e.get('SUMMARY', 'Untitled event')),
            'when': label,
            'sort': key,
            'day': day_value,
        })
    agenda = sorted(agenda, key=lambda x: x['sort'])[:150]

    month_start = today.replace(day=1)
    month_end = next_month_start(month_start)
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


sources = {'calendar': (calendar_data, 300), 'trello': (trello_data, 180)}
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


def update(name):
    fn, interval = sources[name]
    with lock:
        if name in busy or time.monotonic() - last.get(name, -1e9) < interval:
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
</style></head><body><div class="topbar"><div class="timebox"><div class="clock" id="clock">--:--</div><div class="date" id="date"></div></div><div class="top-actions"><div class="sync-note" id="syncNote">Syncing…</div><button class="btn small" id="refreshBtn">Refresh</button></div></div><div class="workspace"><aside class="sidebar" id="tabs"></aside><main class="content" id="content"></main></div><script>
(function(){
var tabs=['Home','Calendar','Trello','AI','Settings'];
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
function renderTabs(){clear(nav);tabs.forEach(function(t){var b=add(nav,'button',t,'tabbtn'+(t===tab?' active':''));b.onclick=function(){if(tab==='Settings'&&t!=='Settings'){lockSettings(false)}tab=t;render()}})}
function renderHome(){var grid=add(content,'div',undefined,'cards');var left=card(grid,'Upcoming events','span-7'); renderAgenda(left,6); var right=card(grid,'Trello snapshot','span-5'); renderTrelloLists(right,true); }
function renderAgenda(panel,limit){var d=data.calendar||{state:'loading'}; if(!statusMessage(panel,d)) return; var items=d.agenda||d.items||[]; if(!items.length){add(panel,'p','No upcoming events.','empty'); return;} items.slice(0,limit).forEach(function(e){var row=add(panel,'div',undefined,'list-item'); add(row,'div',e.name); add(row,'div',e.when,'muted');});}
function renderMonthGrid(parent){var d=data.calendar||{state:'loading'}; if(!statusMessage(parent,d)) return; var m=d.month; if(!m){add(parent,'p','Month view is not ready yet.','empty'); return;} var head=add(parent,'div',undefined,'row wrap'); add(head,'div',m.label,'section-title'); var weekdays=['Sun','Mon','Tue','Wed','Thu','Fri','Sat']; var grid=add(parent,'div',undefined,'month-grid'); weekdays.forEach(function(w){add(grid,'div',w,'day-head')}); m.cells.forEach(function(c){var cls='day'; if(c.blank) cls+=' blank'; if(c.is_today) cls+=' today'; if(c.is_past) cls+=' past'; var cell=add(grid,'div',undefined,cls); if(c.blank) return; add(cell,'div',String(c.day),'day-num'); if(c.has_events){var dots=add(cell,'div',undefined,'dots'); for(var i=0;i<Math.min(c.events.length,3);i++) add(dots,'span',undefined,'dot'); if(c.events[0]) add(cell,'div',c.events[0],'day-sub');}}); }
function renderCalendar(){var wrap=add(content,'div',undefined,'calendar-wrap'); var monthCard=card(wrap,'Calendar'); renderMonthGrid(monthCard); var agendaCard=card(wrap,'Agenda'); renderAgenda(agendaCard,20);}
function renderTrelloLists(parent,small){var d=data.trello||{state:'loading'}; if(!statusMessage(parent,d)) return; var lists=d.lists||[]; if(!lists.length){add(parent,'p','No open lists.','empty'); return;} var board=add(parent,'div',undefined,'trello-board'); lists.slice(0,small?2:100).forEach(function(l){var col=add(board,'section',undefined,'card trello-list'); add(col,'h3',l.name+' ('+l.cards.length+')'); (l.cards||[]).slice(0,small?4:200).forEach(function(c){var row=add(col,'div',undefined,'trello-card'+(c.done?' done':'')); add(row,'div',c.name); if(c.due){add(row,'div',(c.done?'Completed · ':'Due · ')+new Date(c.due).toLocaleString(),'muted');}}); if(!(l.cards||[]).length) add(col,'p','No cards.','empty');});}
function renderTrello(){var grid=add(content,'div',undefined,'cards'); var board=card(grid,'Trello board','span-12'); renderTrelloLists(board,false);}
function renderAI(){var grid=add(content,'div',undefined,'cards'); var c=card(grid,'AI assistant','span-12'); add(c,'p','Reserved for later Ollama integration. The tab is kept here so you can add local AI later without rebuilding the dashboard.','note');}
function field(parent,label,type,id,placeholder){var wrap=add(parent,'div'); add(wrap,'div',label,'label'); var inp=document.createElement(type==='textarea'?'textarea':'input'); if(type!=='textarea') inp.type=type||'text'; inp.autocomplete='off'; inp.spellcheck=false; if(/pin/i.test(id))inp.inputMode='numeric'; inp.id=id; if(placeholder) inp.placeholder=placeholder; wrap.appendChild(inp); return inp;}
function saveJson(url,obj,cb){var xhr=new XMLHttpRequest(); xhr.open('POST',url); xhr.setRequestHeader('Content-Type','application/json'); xhr.onload=function(){try{cb(JSON.parse(xhr.responseText||'{}'),xhr.status)}catch(e){cb({ok:false,error:'Bad response'},xhr.status)}}; xhr.onerror=function(){cb({ok:false,error:'Network error'},0)}; xhr.send(JSON.stringify(obj));}
function renderSettings(){var grid=add(content,'div',undefined,'cards'); var box=card(grid,'Settings','span-12'); add(box,'p','Change your private calendar and Trello credentials here. Secrets are not displayed back to the screen.','note'); if(!pinSet && !settingsUnlocked){ var setWrap=add(box,'div',undefined,'stack'); add(setWrap,'p','Create a PIN first to protect changes.','note'); field(setWrap,'New PIN','password','newPin','6–12 digits'); field(setWrap,'Confirm PIN','password','confirmPin','Repeat the PIN'); var status=add(setWrap,'div',''); var btn=add(setWrap,'button','Create PIN','btn wide primary'); btn.onclick=function(){var a=document.getElementById('newPin').value; var b=document.getElementById('confirmPin').value; if(!/^\d{6,12}$/.test(a)){status.textContent='PIN must contain 6–12 digits.';status.className='error';return} if(a!==b){status.textContent='PINs do not match.';status.className='error';return} saveJson('/api/settings/set-pin',{new_pin:a},function(r){if(r.ok){status.textContent='PIN saved.';status.className='success'; pinSet=true; opened(r);}else{status.textContent=r.error||'Could not save PIN.';status.className='error';}})}; return; }
 if(pinSet && !settingsUnlocked){ var unlock=add(box,'div',undefined,'stack'); field(unlock,'Enter PIN','password','unlockPin','PIN'); var status2=add(unlock,'div',''); var btn2=add(unlock,'button','Unlock settings','btn wide primary'); btn2.onclick=function(){var pin=document.getElementById('unlockPin').value; saveJson('/api/settings/unlock',{pin:pin},function(r){if(r.ok){opened(r)}else{status2.textContent=r.error||'Wrong PIN.';status2.className='error';}})}; return; }
 var forms=add(box,'div',undefined,'settings-grid'); var left=add(forms,'div',undefined,'stack'); var right=add(forms,'div',undefined,'stack'); field(left,'Google Calendar secret iCal URL','password','cfgCalendar','Leave blank to keep current value'); field(left,'Trello board ID / short link','text','cfgBoard','Leave blank to keep current value'); field(right,'Trello API key','password','cfgKey','Leave blank to keep current value'); field(right,'Trello read-only token','password','cfgToken','Leave blank to keep current value'); var msg=add(box,'div',''); var row=add(box,'div',undefined,'row wrap'); var saveBtn=add(row,'button','Save integrations','btn primary'); var lockBtn=add(row,'button','Lock settings','btn'); saveBtn.onclick=function(){saveJson('/api/settings/update',{token:settingsToken,calendar:document.getElementById('cfgCalendar').value,trello_board:document.getElementById('cfgBoard').value,trello_key:document.getElementById('cfgKey').value,trello_token:document.getElementById('cfgToken').value},function(r){if(r.ok){msg.textContent='Saved. Refreshing data…';msg.className='success'; sync(true); document.getElementById('cfgCalendar').value=''; document.getElementById('cfgBoard').value=''; document.getElementById('cfgKey').value=''; document.getElementById('cfgToken').value='';} else {msg.textContent=r.error||'Save failed.';msg.className='error';}})}; lockBtn.onclick=function(){lockSettings(true)};
 var pinCard=card(box,'Change PIN'); field(pinCard,'Current PIN','password','oldPin','Required'); field(pinCard,'New PIN','password','nextPin','6–12 digits'); field(pinCard,'Confirm new PIN','password','nextPin2','Repeat new PIN'); var msg2=add(pinCard,'div',''); var pinBtn=add(pinCard,'button','Change PIN','btn wide'); pinBtn.onclick=function(){var oldp=document.getElementById('oldPin').value; var n1=document.getElementById('nextPin').value; var n2=document.getElementById('nextPin2').value; if(!/^\d{6,12}$/.test(n1)){msg2.textContent='New PIN must contain 6–12 digits.';msg2.className='error';return} if(n1!==n2){msg2.textContent='New PINs do not match.';msg2.className='error';return} saveJson('/api/settings/change-pin',{token:settingsToken,pin:oldp,new_pin:n1},function(r){if(r.ok){lockSettings(true);}else{msg2.textContent=r.error||'PIN change failed.';msg2.className='error';}})};
 }
 function render(){renderTabs(); clear(content); syncText(); if(tab==='Home') renderHome(); else if(tab==='Calendar') renderCalendar(); else if(tab==='Trello') renderTrello(); else if(tab==='AI') renderAI(); else renderSettings();}
 function tick(){var d=new Date(); document.getElementById('clock').textContent=d.toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'}); document.getElementById('date').textContent=d.toLocaleDateString([],{weekday:'long',day:'numeric',month:'long',year:'numeric'});  }
 var previous=''; function sync(force){var xhr=new XMLHttpRequest(); xhr.open('GET','/api/state'+(force?('?t='+(Date.now())):'')); xhr.onload=function(){ if(xhr.status===200){ try{ var payload=JSON.parse(xhr.responseText); var text=JSON.stringify(payload); if(text!==previous || force){ previous=text; data=payload.data||{}; var changed=pinSet!==!!payload.meta.pin_set; pinSet=!!payload.meta.pin_set; syncText(); if(tab!=='Settings'||changed)render(); } }catch(e){} } }; xhr.send() }
 document.getElementById('refreshBtn').onclick=function(){sync(true)}; tick(); render(); sync(true); setInterval(tick,1000); setInterval(function(){sync(false)},10000);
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
        elif self.path.startswith('/api/state'):
            for name in sources:
                threading.Thread(target=update, args=(name,), daemon=True).start()
            with lock:
                state = {n: results.get(n, dict(cache[n], state='stale') if n in cache else {'state': 'loading'}) for n in sources}
                meta = {'pin_set': pin_configured(config)}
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
            if self.path == '/api/settings/set-pin':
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
    print('Fire Dashboard v2 running at http://127.0.0.1:8080', flush=True)
    ThreadingHTTPServer(('127.0.0.1', 8080), Handler).serve_forever()
