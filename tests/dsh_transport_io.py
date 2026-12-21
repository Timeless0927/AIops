"""Owned byte connections and a selectable pipe: no network or HTTP substitutes."""
from collections import deque
import errno
import os
import socket
import threading
import time


class Channel:
    def __init__(self):
        self.condition = threading.Condition()
        self.parts = deque()
        self.history = bytearray()
        self.eof = self.reader_closed = False

    def write(self, data):
        data = bytes(data)
        with self.condition:
            if self.eof or self.reader_closed:
                raise BrokenPipeError(errno.EPIPE, 'closed byte channel')
            if data:
                self.parts.append(data)
                self.history.extend(data)
            self.condition.notify_all()

    def finish(self, *, reader=False):
        with self.condition:
            if reader:
                self.reader_closed = True
            else:
                self.eof = True
            self.condition.notify_all()

    def readinto(self, buffer, timeout, waiting):
        deadline = None if timeout is None else time.monotonic() + timeout
        with self.condition:
            while not self.parts and not (self.eof or self.reader_closed):
                waiting.set()
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise TimeoutError('controlled byte timeout')
                self.condition.wait(remaining)
            if not self.parts:
                return 0
            part = self.parts.popleft()
            size = min(len(buffer), len(part))
            buffer[:size] = part[:size]
            if size < len(part):
                self.parts.appendleft(part[size:])
            return size


class ByteSocket:
    """The exact socket operations consumed by TCPServer and socket.makefile."""
    def __init__(self, owner, *, incoming=None, outgoing=None):
        self.owner = owner
        self.incoming = incoming or Channel()
        self.outgoing = outgoing or Channel()
        self.timeout = None
        self._io_refs = 0
        self._closed = self.released = False
        self.address = None
        self.pipe = None
        self.queue = deque()
        self.listener_lock = threading.Lock()
        self.accepted = threading.Event()
        self.waiting = threading.Event()
        self.read_entered = threading.Event()
        self.closed = threading.Event()
        self.read_threads = set()
        owner.sockets.append(self)

    def settimeout(self, timeout):
        self.owner.observe_thread()
        if timeout is not None and timeout < 0:
            raise ValueError('negative timeout')
        self.timeout = timeout

    def gettimeout(self):
        return self.timeout

    def bind(self, address):
        assert address == ('127.0.0.1', 0) and self.address is None
        self.address = ('127.0.0.1', self.owner.port)
        self.pipe = os.pipe()
        self.owner.pipe_fds.extend(self.pipe)
        self.owner.events.append(('bind', address))

    def getsockname(self):
        return self.address

    def listen(self, backlog):
        assert self.pipe is not None and backlog == 5
        self.owner.events.append(('listen', backlog))
        self.owner.listener = self

    def fileno(self):
        if self.pipe is None or self.released:
            return -1
        return self.pipe[0]

    def accept(self):
        self.owner.observe_thread()
        with self.listener_lock:
            if self._closed or not self.queue:
                raise OSError(errno.EBADF, 'no accepted byte connection')
            connection = self.queue.popleft()
            if not self.queue:
                assert os.read(self.pipe[0], 1) == b'x'
            connection.accepted.set()
            return connection, ('127.0.0.1', 49000)

    def connect(self, address):
        self.owner.observe_thread()
        self.address = address
        self.owner.connections.append((self, address))
        assert self.owner.responses, 'unexpected upstream connection'
        response = self.owner.responses.popleft()
        response.attach(self)

    def sendall(self, data):
        self.owner.observe_thread()
        if self.released:
            raise OSError(errno.EBADF, 'released byte socket')
        self.outgoing.write(data)
        observer = self.owner.on_write
        if observer is not None:
            observer(self, bytes(data))

    def recv_into(self, buffer):
        self.owner.observe_thread()
        self.read_threads.add(threading.current_thread())
        self.read_entered.set()
        if self.released:
            raise OSError(errno.EBADF, 'released byte socket')
        if not len(buffer):
            return 0
        return self.incoming.readinto(buffer, self.timeout, self.waiting)

    def makefile(self, mode='r', buffering=None, **kwargs):
        assert mode == 'rb' and not kwargs
        return socket.socket.makefile(self, mode, buffering)

    def _decref_socketios(self):
        if self._io_refs > 0:
            self._io_refs -= 1
        if self._closed:
            self.close()

    def shutdown(self, how):
        self.owner.observe_thread()
        if self.pipe is not None:
            with self.listener_lock:
                if not self._closed and not self.queue:
                    os.write(self.pipe[1], b'x')
            return
        if how in (socket.SHUT_RD, socket.SHUT_RDWR):
            self.incoming.finish(reader=True)
        if how in (socket.SHUT_WR, socket.SHUT_RDWR):
            self.outgoing.finish()

    def close(self):
        self.owner.observe_thread()
        self._closed = True
        if self._io_refs or self.released:
            return
        self.released = True
        if self.pipe is not None:
            with self.listener_lock:
                for fd in self.pipe:
                    os.close(fd)
        else:
            self.incoming.finish(reader=True)
            self.outgoing.finish()
        self.closed.set()

    @property
    def output(self):
        with self.outgoing.condition:
            return bytes(self.outgoing.history)


class ResponseBytes:
    def __init__(self, initial, eof):
        self.initial, self.eof = initial, eof
        self.socket = None
        self.connected = threading.Event()

    def attach(self, connection):
        self.socket = connection
        self.feed(self.initial)
        if self.eof:
            self.finish()
        self.connected.set()

    def feed(self, data):
        self.socket.incoming.write(data)

    def finish(self):
        self.socket.incoming.finish()


class OwnedTransportIO:
    """Public fixture operations own only external I/O, never transport state."""
    def __init__(self, port=49151):
        self.port = port
        self.sockets, self.connections, self.pipe_fds, self.events = [], [], [], []
        self.responses = deque()
        self.listener = None
        self.on_write = None
        self.threads = set()
        self.threads_lock = threading.Lock()

    def observe_thread(self):
        with self.threads_lock:
            self.threads.add(threading.current_thread())

    def socket(self, family, kind):
        assert family in (socket.AF_INET, socket.AF_INET6) and kind == socket.SOCK_STREAM
        self.events.append(('socket', family, kind))
        return ByteSocket(self)

    def getfqdn(self, host):
        assert host == '127.0.0.1'
        self.events.append(('getfqdn', host))
        return 'owned.local'

    def plan(self, response, *, eof=True):
        plan = ResponseBytes(response, eof)
        self.responses.append(plan)
        return plan

    def pair(self):
        connection = ByteSocket(self)
        peer = ByteSocket(self, incoming=connection.outgoing, outgoing=connection.incoming)
        peer.accepted = connection.accepted
        peer.server_connection = connection
        return connection, peer

    def enqueue(self, request=b'', *, eof=True):
        connection, peer = self.pair()
        peer.sendall(request)
        if eof:
            peer.shutdown(socket.SHUT_WR)
        listener = self.listener
        assert listener is not None
        with listener.listener_lock:
            assert not listener._closed
            empty = not listener.queue
            listener.queue.append(connection)
            if empty:
                os.write(listener.pipe[1], b'x')
        return peer

    def close(self):
        for connection in self.sockets:
            if connection.pipe is None:
                connection.shutdown(socket.SHUT_RDWR)
            connection.close()

    def assert_released(self):
        assert all(connection.released for connection in self.sockets)
        for fd in self.pipe_fds:
            try:
                os.fstat(fd)
            except OSError as error:
                assert error.errno == errno.EBADF
            else:
                raise AssertionError('owned pipe descriptor still open')
