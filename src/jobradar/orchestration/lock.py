"""Serialize dialogue turns across threads and local application processes."""
import os
import threading
import errno
import time
from pathlib import Path


class TurnLock:
    def __init__(self,path):
        self.path=Path(path)
        self.local=threading.RLock()
        self.depth=threading.local()
        self.stream=None

    def acquire(self,blocking=True):
        if not self.local.acquire(blocking=blocking):return False
        depth=getattr(self.depth,'value',0)
        if depth:
            self.depth.value=depth+1
            return True
        stream=None
        try:
            self.path.parent.mkdir(parents=True,exist_ok=True)
            stream=self.path.open('a+b')
            if os.name=='nt':
                import msvcrt
                if stream.seek(0,2)==0:
                    stream.write(b'0');stream.flush()
                stream.seek(0)
                while True:
                    try:
                        msvcrt.locking(stream.fileno(),msvcrt.LK_NBLCK,1)
                        break
                    except OSError as exc:
                        if not blocking or exc.errno not in (errno.EACCES,errno.EAGAIN,errno.EDEADLK):raise
                        time.sleep(.05)
            else:
                import fcntl
                fcntl.flock(stream,fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            self.stream=stream;self.depth.value=1
            return True
        except (OSError,BlockingIOError):
            if stream:stream.close()
            self.local.release()
            if blocking:raise
            return False

    def release(self):
        depth=getattr(self.depth,'value',0)
        if not depth:raise RuntimeError('Dialogue lock is not owned')
        self.depth.value=depth-1
        try:
            if depth==1:
                if os.name=='nt':
                    import msvcrt
                    self.stream.seek(0);msvcrt.locking(self.stream.fileno(),msvcrt.LK_UNLCK,1)
                else:
                    import fcntl
                    fcntl.flock(self.stream,fcntl.LOCK_UN)
                self.stream.close();self.stream=None
        finally:self.local.release()

    def __enter__(self):self.acquire();return self
    def __exit__(self,*args):self.release()
