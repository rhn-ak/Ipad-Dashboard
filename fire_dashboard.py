#!/usr/bin/env python3
"""Local, read-only Fire tablet dashboard. No external JS or CSS."""
import datetime as dt
import getpass
import ipaddress
import json
import os
import re
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode, urlsplit, quote
from urllib.request import Request, urlopen

ROOT = Path.home() / '.fire_dashboard'
ROOT.mkdir(mode=0o700, exist_ok=True)
CONFIG = ROOT / 'config.json'
CACHE = ROOT / 'cache.json'

def read_json(path):
    try: return json.loads(path.read_text())
    except (OSError, ValueError): return {}

def save_json(path, data):
    tmp = path.with_suffix('.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f: json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)

if '--configure' in sys.argv:
    config = read_json(CONFIG)
    print('Press Enter to keep each existing value. Enter - to clear a value.')
    for key, label, secret in [('calendar','Google private iCal URL',True),('trello_key','Trello API key',True),('trello_token','Trello READ-only token',True),('trello_board','Trello board ID or short link',False),('pc','PC local IPv4 address (Libre Hardware Monitor on port 8085)',False)]:
        value = (getpass.getpass if secret else input)(label + ': ').strip()
        if value == '-': config.pop(key, None)
        elif value: config[key] = value
    save_json(CONFIG, config)
    print('Saved locally. Restart the dashboard server.')
    sys.exit(0)

config = read_json(CONFIG)
cache = read_json(CACHE)
lock = threading.Lock()

def fetch(url):
    with urlopen(Request(url, headers={'User-Agent':'FireDashboard/1.0'}), timeout=5) as r:
        b = r.read(12_000_001)
        if len(b)>12_000_000: raise ValueError('Response too large')
        return b

def calendar():
    url = config.get('calendar','')
    if not url: return {'state':'unconfigured'}
    p = urlsplit(url)
    if p.scheme != 'https' or p.hostname != 'calendar.google.com' or not p.path.endswith('.ics'):
        raise ValueError('Invalid Google Calendar feed')
    try:
        import icalendar
        import recurring_ical_events
    except ImportError:
        return {'state':'dependency'}
    cal = icalendar.Calendar.from_ical(fetch(url))
    now = dt.datetime.now().astimezone()
    today = now.date()
    events = recurring_ical_events.of(cal).between(today, today + dt.timedelta(days=14))
    items=[]
    for e in events:
        start=e.decoded('DTSTART'); end=e.get('DTEND')
        if isinstance(start,dt.datetime):
            if start.tzinfo: start=start.astimezone(now.tzinfo)
            label=start.strftime('%a %d %b · %H:%M'); key=start.isoformat()
        else: label=start.strftime('%a %d %b')+' · All day'; key=start.isoformat()
        items.append({'name':str(e.get('SUMMARY','Untitled event')), 'when':label, 'sort':key})
    return {'state':'ok','items':sorted(items,key=lambda x:x['sort'])[:150]}

def trello():
    key,token,board=(config.get(k,'') for k in ('trello_key','trello_token','trello_board'))
    if not all((key,token,board)): return {'state':'unconfigured'}
    if not re.fullmatch(r'[A-Za-z0-9]+',board): raise ValueError('Use board ID or short link')
    base='https://api.trello.com/1/boards/'+quote(board,safe='')
    auth={'key':key,'token':token}
    lists=json.loads(fetch(base+'/lists?'+urlencode(dict(auth,filter='open',fields='name,pos'))))
    cards=json.loads(fetch(base+'/cards/open?'+urlencode(dict(auth,fields='name,idList,due,dueComplete,pos'))))
    return {'state':'ok','lists':[{'name':l['name'],'cards':[{'name':c['name'],'due':c.get('due'),'done':c.get('dueComplete',False)} for c in sorted(cards,key=lambda c:c.get('pos',0)) if c['idList']==l['id']]} for l in sorted(lists,key=lambda l:l.get('pos',0))]}

def pc():
    host=config.get('pc','')
    if not host: return {'state':'unconfigured'}
    addr=ipaddress.IPv4Address(host)
    if not any(addr in ipaddress.ip_network(net) for net in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16')): raise ValueError('PC must have a private LAN IP')
    tree=json.loads(fetch('http://'+host+':8085/data.json'))
    items=[]
    def walk(node,path):
        if not isinstance(node,dict): return
        name=str(node.get('Text',''))
        current=path+[name] if name else path
        val=node.get('Value')
        if val not in (None,'') and not node.get('Children'):
            items.append({'name':' / '.join(current[-4:]),'value':str(val)})
        for child in node.get('Children',[]): walk(child,current)
    walk(tree,[])
    return {'state':'ok','items':items[:400]}

sources={'calendar':(calendar,300),'trello':(trello,180),'pc':(pc,10)}
results={}; last={}; busy=set()
def update(name):
    fn,interval=sources[name]
    with lock:
        if name in busy or time.monotonic()-last.get(name,-1e9)<interval: return
        busy.add(name); last[name]=time.monotonic()
    try:
        result=fn()
        with lock:
            if result['state']=='ok' and name!='pc':
                result['updated']=dt.datetime.now().astimezone().strftime('%d %b %H:%M')
                cache[name]=result; save_json(CACHE,cache)
            results[name]=result
    except Exception:
        with lock:
            results[name]=dict(cache[name],state='stale') if name!='pc' and name in cache else {'state':'offline' if name=='pc' else 'error'}
    finally:
        with lock: busy.discard(name)

HTML=r'''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Fire Dashboard</title><style>
*{box-sizing:border-box}body{margin:0;background:#0d1420;color:#e6edf6;font:16px Arial,sans-serif}header{display:flex;align-items:center;justify-content:space-between;padding:12px 18px;border-bottom:1px solid #29364b}#clock{font-size:30px;font-weight:bold}#date,#status,small{color:#a8b6cc}nav{display:flex;overflow:auto;padding:8px 10px;gap:6px;background:#111b2b}button{border:0;border-radius:7px;padding:11px 14px;background:#223249;color:#d8e4f6;font-size:15px;white-space:nowrap;cursor:pointer}button.active{background:#41659a;color:white}main{padding:12px}h2{font-size:19px;margin:0 0 10px}h3{font-size:16px;margin:6px 0 10px}.grid{display:flex;flex-wrap:wrap;gap:10px}.panel{background:#182539;border:1px solid #293950;border-radius:10px;padding:14px;flex:1 1 250px;min-width:0}.item{padding:8px 0;border-bottom:1px solid #2c3b51;overflow-wrap:break-word}.item small{display:block;margin-top:4px}.board{display:flex;overflow:auto;gap:10px;align-items:flex-start}.list{min-width:220px;max-width:300px;flex:1 0 220px}.muted{color:#a8b6cc}.good{color:#83d3af}a{color:#a9caff}p{line-height:1.5}.hidden{display:none}#refresh{padding:7px 12px;font-size:13px}footer{padding:10px;color:#8594ab;font-size:12px}@media(max-width:550px){button{padding:9px;font-size:13px}}
</style></head><body><header><div><div id="clock">--:--</div><small id="date"></small></div><div><span id="status">Local dashboard</span> <button id="refresh">Refresh view</button></div></header><nav id="tabs"></nav><main id="content"></main><footer>Local display • Read-only integrations • No cloud dashboard service</footer><script>
(function(){var tabs=['Home','Calendar','Trello','PC Monitor','AI','Gaming','Settings'],tab='Home',data={};var content=document.getElementById('content'),nav=document.getElementById('tabs');function el(tag,text,cls){var x=document.createElement(tag);if(text!==undefined)x.textContent=text;if(cls)x.className=cls;return x}function add(parent,tag,text,cls){var x=el(tag,text,cls);parent.appendChild(x);return x}function panel(parent,title){var p=add(parent,'section',undefined,'panel');add(p,'h2',title);return p}function message(p,d){var s=(d||{}).state;var m={unconfigured:'Not connected yet. Configure this integration in Termux.',loading:'Checking…',dependency:'Calendar parsing packages not installed yet.',offline:'Computer unavailable. The dashboard remains online.',error:'Could not refresh. Check the connection and configuration.',stale:'Showing cached data from '+(d.updated||'an earlier sync')};if(m[s])add(p,'p',m[s],'muted');return s==='ok'||s==='stale'}function calendar(p,limit){var d=data.calendar||{state:'loading'};if(!message(p,d))return;var items=d.items||[];if(!items.length)add(p,'p','No upcoming events.','muted');items.slice(0,limit).forEach(function(e){var row=add(p,'div',e.name,'item');add(row,'small',e.when)})}function trello(p,small){var d=data.trello||{state:'loading'};if(!message(p,d))return;var board=add(p,'div',undefined,small?'':'board');(d.lists||[]).slice(0,small?2:100).forEach(function(l){var col=add(board,'section',undefined,small?'':'panel list');add(col,'h3',l.name+' ('+l.cards.length+')');l.cards.slice(0,small?3:200).forEach(function(c){var row=add(col,'div',c.name,'item');if(c.due)add(row,'small',(c.done?'Completed · ':'Due · ')+new Date(c.due).toLocaleString())})})}function pc(p){var d=data.pc||{state:'loading'};if(!message(p,d))return;var grid=add(p,'div',undefined,'grid');(d.items||[]).forEach(function(s){var row=add(grid,'div',undefined,'panel');add(row,'small',s.name);add(row,'h3',s.value)})}function render(){nav.innerHTML='';tabs.forEach(function(t){var b=add(nav,'button',t,t===tab?'active':'');b.onclick=function(){tab=t;render()}});content.innerHTML='';if(tab==='Home'){var g=add(content,'div',undefined,'grid');calendar(panel(g,'Upcoming events'),5);trello(panel(g,'Trello'),true)}else if(tab==='Calendar'){calendar(panel(content,'Next 14 days'),150)}else if(tab==='Trello'){trello(panel(content,'Board'),false)}else if(tab==='PC Monitor'){pc(panel(content,'Hardware sensors'))}else if(tab==='AI'){add(panel(content,'Local assistant'),'p','Ollama integration is not enabled yet.')}else if(tab==='Gaming'){add(panel(content,'Gaming hub'),'p','Reserved for Steam and gaming features.')}else{var p=panel(content,'Settings');add(p,'p','This dashboard is served locally on 127.0.0.1:8080. Integrations are configured in Termux.');add(p,'p','Display wake and dimming are managed by WallPanel.')}var status=document.getElementById('status');status.textContent=data.pc&&data.pc.state==='ok'?'PC online':data.pc&&data.pc.state==='offline'?'PC offline':'Local dashboard';status.className=data.pc&&data.pc.state==='ok'?'good':''}function tick(){var d=new Date();document.getElementById('clock').textContent=d.toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'});document.getElementById('date').textContent=d.toLocaleDateString([],{weekday:'long',day:'numeric',month:'long',year:'numeric'})}var previous='';function sync(){var xhr=new XMLHttpRequest();xhr.open('GET','/api/state');xhr.onload=function(){if(xhr.status===200){try{if(previous!==xhr.responseText){previous=xhr.responseText;data=JSON.parse(previous);render()}}catch(e){}}};xhr.send()}document.getElementById('refresh').onclick=sync;tick();render();sync();setInterval(tick,1000);setInterval(sync,5000)})();</script></body></html>'''

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.headers.get('Host') not in ('127.0.0.1:8080','localhost:8080'):
            self.send_error(403); return
        if self.path=='/': body=HTML.encode(); kind='text/html; charset=utf-8'
        elif self.path=='/api/state':
            for name in sources:
                threading.Thread(target=update,args=(name,),daemon=True).start()
            with lock:
                state={n:results.get(n,dict(cache[n],state='stale') if n in cache and n!='pc' else {'state':'loading'}) for n in sources}
            body=json.dumps(state,ensure_ascii=False).encode();kind='application/json; charset=utf-8'
        else: self.send_error(404);return
        self.send_response(200);self.send_header('Content-Type',kind);self.send_header('Content-Length',str(len(body)));self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'");self.end_headers();self.wfile.write(body)
    def log_message(self,*args): pass

if __name__=='__main__':
    print('Fire Dashboard running at http://127.0.0.1:8080',flush=True)
    ThreadingHTTPServer(('127.0.0.1',8080),Handler).serve_forever()
