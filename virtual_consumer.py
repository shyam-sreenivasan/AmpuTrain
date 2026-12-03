"""Minimal Linux PTY receiver for testing EMG_STATE consumers (e.g. game)."""
import argparse, errno, os, pty, select, signal, tty
from pathlib import Path


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--path',default='/tmp/ampu_game')
    args=p.parse_args()
    master,slave=pty.openpty();tty.setraw(slave)
    target=os.ttyname(slave);link=Path(args.path)
    if link.is_symlink():link.unlink()
    elif link.exists():raise SystemExit('Refusing to replace '+str(link))
    link.symlink_to(target)
    print(f'Virtual consumer ready: {link} -> {target}',flush=True)
    running=True
    def stop(*_):nonlocal_running[0]=False
    nonlocal_running=[True]
    signal.signal(signal.SIGINT,stop);signal.signal(signal.SIGTERM,stop)
    buf=bytearray()
    try:
        while nonlocal_running[0]:
            r,_,_=select.select([master],[],[],.1)
            if not r:continue
            try:data=os.read(master,4096)
            except OSError as e:
                if e.errno==errno.EIO:continue
                raise
            buf.extend(data)
            while b'\n' in buf:
                line,_,remaining=buf.partition(b'\n');buf=bytearray(remaining)
                try:
                    parts=line.decode('ascii').split(',')
                    if len(parts)==5 and parts[0]=='EMG_STATE':print(line.decode('ascii'),flush=True)
                except UnicodeDecodeError:pass
    finally:
        os.close(master);os.close(slave)
        if link.is_symlink() and os.path.realpath(link)==target:link.unlink()
if __name__=='__main__':main()
