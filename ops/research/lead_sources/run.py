"""单个本机入口。只读公开行情，不加载任何账户配置。"""
import argparse, fcntl, os, signal, subprocess, sys, time
if __package__:
    from .archive import ROOT, START, universe
else:
    from archive import ROOT, START, universe
SCHEDULE = (('stream.py',25),('collect.py',300))
STOP=False
def stop(*_):
    global STOP
    STOP=True

def archive(children, wall, remote=None):
    # 00:05 UTC 归档已收完的日期。子进程独立，不阻塞五分钟采集或 WebSocket。
    day = int(wall - 300) // 86400
    if day <= START // 86400000:
        return
    name = 'archive_daily.py'
    marker = ROOT/('.upload-started' if remote else '.archive-started')
    previous = children.get(name)
    if previous:
        rc = previous.poll()
        if rc is None:
            return
        del children[name]
        if rc:
            print('日档未完成，退出码',rc,flush=True)
    if marker.exists() and marker.read_text()==str(day):
        return
    args = [sys.executable, '-B', str(ROOT/name), '--db', str(ROOT/'public.sqlite'),
            '--out', str(ROOT/'archive'), '--expire']
    if remote:
        args.extend(['--remote',remote])
    children[name] = subprocess.Popen(args, cwd=ROOT, stdin=subprocess.DEVNULL)
    marker.write_text(str(day))


def main(remote=None):
    signal.signal(signal.SIGTERM,stop)
    signal.signal(signal.SIGINT,stop)
    os.umask(0o077)
    children={}
    due={}
    with (ROOT/'.run.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return
        try:
            while not STOP:
                universe()
                for file,delay in SCHEDULE:
                    p=children.get(file)
                    if p and p.poll() is None:continue
                    if time.monotonic()<due.get(file,0):continue
                    extra=['--seconds','82800'] if file=='stream.py' else []
                    children[file]=subprocess.Popen([sys.executable,'-B',str(ROOT/file),*extra],
                        cwd=ROOT,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL)
                    due[file]=time.monotonic()+delay
                archive(children,time.time(),remote)
                time.sleep(3)
        finally:
            for p in children.values():
                if p.poll() is None:p.terminate()
            for p in children.values():
                try:p.wait(timeout=10)
                except subprocess.TimeoutExpired:p.kill();p.wait()
if __name__=='__main__':
    cli = argparse.ArgumentParser()
    cli.add_argument('--remote',help='本机已配置的 rclone 远端。留空只在本地打包。')
    main(cli.parse_args().remote)
