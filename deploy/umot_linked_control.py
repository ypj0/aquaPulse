from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen
import json
import signal
import threading
import time

FAN, FEEDER, CW, CCW = 39, 40, 503, 502
CYCLE = (CW, CW, CCW, CCW, CCW, CCW, CW, CW)
lock = threading.Lock()
state = dict(mode='idle', step=0, cycles=0, message='就绪')
owned = set()
outputs = Path('/sys/class/gpio')

def gpio(n):
    return outputs / f'gpio{n}' / 'value'

def ensure_gpio(n):
    value = gpio(n)
    created = False
    if not value.exists():
        try:
            (outputs / 'export').write_text(str(n))
        except OSError:
            if not value.exists():
                raise
        for _ in range(50):
            if value.exists():
                break
            time.sleep(.1)
        if not value.exists():
            raise RuntimeError(f'GPIO{n} 导出失败')
        created = True
    (outputs / f'gpio{n}' / 'direction').write_text('out')
    if created:
        value.write_text('0')

def write(n, value):
    gpio(n).write_text(str(value))
    if gpio(n).read_text().strip() != str(value):
        raise RuntimeError(f'GPIO{n} 输出读回失败')

def release_all():
    errors = []
    for n in sorted(owned):
        try:
            write(n, 0)
            owned.remove(n)
        except Exception as exc:
            errors.append(f'GPIO{n}: {exc}')
    return '、'.join(errors)

def run_cycle():
    try:
        while True:
            for step, n in enumerate(CYCLE, 1):
                with lock:
                    state['step'] = step
                try:
                    write(n, 1)
                    time.sleep(.3)
                finally:
                    write(n, 0)
                time.sleep(1)
            with lock:
                state['cycles'] += 1
                if state['mode'] != 'running':
                    state['step'] = 0
                    if state['mode'] == 'stopping':
                        state.update(mode='idle', message='风机和下料已停止，转台已发完回中脉冲')
                    return
    except Exception as exc:
        with lock:
            error = release_all()
            state.update(mode='fault', message=f'摆头中断，请检查转台位置：{exc} {error}')

def start():
    with lock:
        if state['mode'] != 'idle':
            return 409, {'error': '当前无法启动，请先确认状态'}
        try:
            with urlopen('http://127.0.0.1:8080/api/feed', timeout=2) as response:
                if json.load(response)['enabled']:
                    return 409, {'error': '请先停止原下料页面上的任务'}
            for n in (FAN, FEEDER, CW, CCW):
                ensure_gpio(n)
            if any(gpio(n).read_text().strip() != '0' for n in (FAN, FEEDER, CW, CCW)):
                return 409, {'error': '继电器未全部释放，未启动'}
            for n in (FAN, FEEDER):
                owned.add(n)
                write(n, 1)
            state.update(mode='running', step=0, cycles=0, message='联动运行中')
            threading.Thread(target=run_cycle, daemon=True).start()
            return 200, dict(state)
        except Exception as exc:
            error = release_all()
            state.update(mode='fault' if error else 'idle', message=f'启动失败：{exc} {error}')
            return 503, {'error': state['message']}

def stop():
    with lock:
        if state['mode'] == 'running':
            error = release_all()
            state.update(mode='stopping' if not error else 'fault',
                         message='风机和下料已停止，转台正在走完本轮' if not error else f'电机输出释放失败：{error}')
        elif state['mode'] == 'fault' and owned:
            error = release_all()
            if not error:
                state['message'] = '电机输出已释放，请检查转台位置'
        return 200, dict(state)

PAGE = '''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>设备联动控制</title><style>
body{background:#f4f6f8;color:#142030;font:17px system-ui;margin:0;padding:32px}
main{background:white;padding:28px;margin:40px auto;max-width:520px;border-radius:16px}
button{font:inherit;font-weight:650;padding:14px 30px;border:0;border-radius:8px;color:white;cursor:pointer}
#start{background:#167548}#stop{background:#ad2c27}button:disabled{opacity:.5;cursor:default}
.actions{display:flex;gap:12px}#status{min-height:2em}
</style><main><h1>设备联动控制</h1><div class="actions"><button id="start" disabled>启动</button><button id="stop" disabled>停止</button></div>
<p id="status" role="status">正在读取设备状态…</p></main><script>
const startButton=document.getElementById('start'),stopButton=document.getElementById('stop');
const statusLine=document.getElementById('status');
let pending=false;
async function refresh(){
 if(pending)return;
 try{
  const s=await (await fetch('/status',{cache:'no-store'})).json();
  if(pending)return;
  startButton.disabled=s.mode!=='idle';stopButton.disabled=!['running','fault'].includes(s.mode);
  statusLine.textContent=s.message+(['running','stopping'].includes(s.mode)?' · 本轮 '+s.step+'/8':'');
 }catch(e){statusLine.textContent='连接中断，请检查网页转发';startButton.disabled=true;}
}
async function send(action){
 if(pending)return;
 pending=true;startButton.disabled=stopButton.disabled=true;
 try{
  const r=await fetch('/'+action,{method:'POST'});
  const s=await r.json();statusLine.textContent=s.error||s.message;
 }catch(e){statusLine.textContent='请求未确认，请检查设备状态';}
 finally{pending=false;await refresh();}
}
startButton.onclick=()=>send('start');stopButton.onclick=()=>send('stop');
refresh();setInterval(refresh,700);
</script></html>'''

class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def reply(self, code, data, html=False):
        body=(data if html else json.dumps(data, ensure_ascii=False)).encode()
        self.send_response(code)
        self.send_header('Content-Type', ('text/html' if html else 'application/json')+'; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control','no-store')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == '/':
            return self.reply(200, PAGE, html=True)
        if self.path in ('/status','/swing/status'):
            with lock:
                snapshot = dict(state)
            return self.reply(200, snapshot)
        self.reply(404, {'error':'未知地址'})

    def do_POST(self):
        if self.headers.get('Origin') not in ('http://127.0.0.1:18081','http://localhost:18081'):
            return self.reply(403, {'error':'请从本地转发页面打开'})
        if self.path == '/start':
            return self.reply(*start())
        if self.path == '/stop':
            return self.reply(*stop())
        self.reply(404, {'error':'未知操作'})

if __name__ == '__main__':
    for gpio_number in (FAN, FEEDER, CW, CCW):
        ensure_gpio(gpio_number)
    def terminate(*_):
        raise SystemExit()
    signal.signal(signal.SIGTERM, terminate)
    try:
        ThreadingHTTPServer(('127.0.0.1',8081), Handler).serve_forever()
    finally:
        release_all()
