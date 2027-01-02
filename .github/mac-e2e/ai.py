"""Stand-in AI + local copy of the release page. usage: ai.py FEED_DIR [port]. No sign-in, nothing public."""
import json,re,sys,time
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
F=Path(sys.argv[1]); P=int(sys.argv[2]) if len(sys.argv)>2 else 19457; B=f'http://127.0.0.1:{P}'
def txt(m):
    c=m.get('content')
    return c if isinstance(c,str) else ' '.join(p.get('text','') for p in c or [] if isinstance(p,dict))
class H(BaseHTTPRequestHandler):
    def log_message(s,f,*a): print(time.strftime('%T'),f%a,flush=True)
    def js(s,d):
        b=json.dumps(d).encode(); s.send_response(200); s.send_header('Content-Type','application/json'); s.send_header('Content-Length',str(len(b))); s.end_headers(); s.wfile.write(b)
    def do_GET(s):
        names={p.name:p for p in F.iterdir()}
        if '/releases' in s.path and not s.path.startswith('/a/'):
            v=json.loads((F/'desktop-manifest.json').read_text())['version']
            r={'tag_name':'v'+v,'assets':[{'name':n,'url':f'{B}/a/{n}'} for n in names]}
            return s.js([r] if s.path.split('?')[0].endswith('/releases') else r)
        n=s.path.split('/')[-1]
        if s.path.startswith('/a/') and n in names:
            s.send_response(200); s.send_header('Content-Length',str(names[n].stat().st_size)); s.end_headers()
            with names[n].open('rb') as f:
                while c:=f.read(1<<20): s.wfile.write(c)
            return
        if s.path.endswith('/models'): return s.js({'object':'list','data':[{'id':'stand-in','object':'model','context_length':200000}]})
        s.send_error(404)
    def do_POST(s):
        r=json.loads(s.rfile.read(int(s.headers['Content-Length'])))
        ms=r.get('messages',[]); names=[t['function']['name'] for t in r.get('tools',[])]
        users=[txt(m) for m in ms if m['role']=='user']; last=users[-1] if users else ''
        first=users[0] if users else ''
        call=None; text='ok'
        if names and 'HELPER-SLOW' in first and 'START-SUB' not in first:
            print('helper sleeping',flush=True); time.sleep(1500); text='helper done'
        elif names and 'START-SUB' in last and ms[-1]['role']=='user':
            call=('delegate_task',{'tasks':[{'title':'Slow count','goal':'HELPER-SLOW: count slowly'}]})
        elif names and 'START-SUB' in last: text='A helper is running.'
        else:
            w=re.findall(r'Work for (\d+) seconds',last); m=re.findall(r'Reply with exactly: ([^\n"<]+)',last)
            if names and w: time.sleep(int(w[-1])); text='Long job finished.'
            elif m: text=m[-1].strip()
        if call and call[0] not in names and 'tool_call' in names: call=('tool_call',{'name':call[0],'arguments':call[1]})
        msg={'role':'assistant','content':None if call else text}
        if call: msg['tool_calls']=[{'index':0,'id':f'call_{time.time_ns()}','type':'function','function':{'name':call[0],'arguments':json.dumps(call[1])}}]
        fin='tool_calls' if call else 'stop'
        base={'id':'x','created':int(time.time()),'model':'stand-in'}; us={'prompt_tokens':9,'completion_tokens':5,'total_tokens':14}
        try:
            if not r.get('stream'): return s.js({**base,'object':'chat.completion','choices':[{'index':0,'message':msg,'finish_reason':fin}],'usage':us})
            s.send_response(200); s.send_header('Content-Type','text/event-stream'); s.end_headers()
            for c in ({'choices':[{'index':0,'delta':msg,'finish_reason':None}]},{'choices':[{'index':0,'delta':{},'finish_reason':fin}],'usage':us}):
                s.wfile.write(('data: '+json.dumps({**base,'object':'chat.completion.chunk',**c})+'\n\n').encode())
            s.wfile.write(b'data: [DONE]\n\n')
        except OSError: pass
ThreadingHTTPServer(('127.0.0.1',P),H).serve_forever()
