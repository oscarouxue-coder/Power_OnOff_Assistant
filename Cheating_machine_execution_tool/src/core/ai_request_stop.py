"""Interruptible reads on a native chat turn's own HTTP connection."""
import io
import socket
from threading import Event
from time import monotonic


class _TurnReader(io.RawIOBase):
    """Read headers and body with the configured idle timeout, even on Windows."""

    def __init__(self, sock, owner, stop):
        self.sock, self.owner, self.stop = sock, owner, stop

    def readable(self):
        return True

    def readinto(self, buffer):
        timeout = self.sock.gettimeout()
        deadline = monotonic() + timeout if timeout is not None else None
        try:
            while not self.stop.is_set():
                remaining = deadline - monotonic() if deadline is not None else .2
                if remaining <= 0:
                    raise socket.timeout('model response read timed out')
                self.sock.settimeout(min(.2, remaining))
                try:
                    return self.sock.recv_into(buffer)
                except socket.timeout:
                    continue
            raise InterruptedError('模型请求已停止')
        finally:
            self.sock.settimeout(timeout)

    def close(self):
        try:
            self.owner.close()
        finally:
            super().close()


class ModelRequestStop(Event):
    """The worker that owns the model socket interrupts and closes its own read."""

    def connection_pool(self, pool):
        stop = self

        class TurnResponse(pool.ConnectionCls.response_class):
            def __init__(self, sock, *args, **kwargs):
                super().__init__(sock, *args, **kwargs)
                # Keep the original file alive until the replacement closes: HTTP/1.0
                # can release the connection's socket before the body has been read.
                self.fp = io.BufferedReader(_TurnReader(sock, self.fp, stop))

        class TurnConnection(pool.ConnectionCls):
            response_class = TurnResponse

            def connect(self):
                super().connect()
                if stop.is_set():
                    self.close()
                    raise InterruptedError('模型请求已停止')

        class TurnPool(pool):
            ConnectionCls = TurnConnection

        return TurnPool
