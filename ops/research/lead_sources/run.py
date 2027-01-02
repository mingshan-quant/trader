"""单个本机入口。只读公开行情，不加载任何账户配置。"""
import fcntl, os, signal, subprocess, sys, time
if __package__:
    from .archive import ROOT,universe
else:
    from archive import ROOT,universe
SCHEDULE = (('stream.py',25),('collect.py',300))
STOP=False
def stop(*_):
    global STOP
    STOP=True

def main():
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
                time.sleep(3)
        finally:
            for p in children.values():
                if p.poll() is None:p.terminate()
            for p in children.values():
                try:p.wait(timeout=10)
                except subprocess.TimeoutExpired:p.kill();p.wait()
if __name__=='__main__':
    main()
