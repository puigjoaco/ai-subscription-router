"""Request bodies keep an absolute deadline; connections have a socket timeout and a bounded count."""
import io
import socket
import socketserver
import sys
import threading
import time
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dashboard'))
import server as app


class BodyDeadlineTests(TestCase):
    def test_all_body_reading_posts_close_slow_drip_connections(self):
        paths = ('/api/claude/accounts/routing', '/api/accounts/signin/start',
                 '/api/accounts/signin/cancel', '/api/accounts/routing', '/api/fast-mode',
                 '/api/claude/resets/consume', '/api/claude/resets/policy',
                 '/api/routing', '/api/claude-routing', '/api/routing-all', '/api/routing-link',
                  '/api/resets/policy', '/api/resets/consume')
        original = app.RequestDeadline
        for path in paths:
            with self.subTest(path=path):
                local, client = socket.socketpair()
                handler = object.__new__(app.Handler)
                handler.path = path
                handler.connection = local
                handler.rfile = local.makefile('rb')
                handler.headers = {'Host': '127.0.0.1:8320', 'X-Router-Request': '1',
                                   'Content-Type': 'application/json', 'Content-Length': '40'}
                handler.server = Mock()
                handler.send = Mock()
                done, stopped = threading.Event(), threading.Event()
                errors = []
                def request():
                    try: handler.do_POST()
                    except Exception as exc: errors.append(exc)
                    finally: done.set()
                def drip():
                    for _ in range(40):
                        if stopped.wait(.025): return
                        try: client.sendall(b' ')
                        except OSError: return
                workers = [threading.Thread(target=fn) for fn in (request, drip)]
                with patch.object(app, 'RequestDeadline', side_effect=lambda: original(seconds=.12)):
                    started = time.monotonic()
                    try:
                        for worker in workers: worker.start()
                        self.assertTrue(done.wait(.5), 'slow drip extended the absolute deadline')
                        self.assertLess(time.monotonic()-started, .5)
                        self.assertTrue(handler.close_connection)
                        client.settimeout(.1)
                        self.assertEqual(client.recv(1), b'')
                        self.assertEqual(handler.server.state.mock_calls, [])
                    finally:
                        stopped.set()
                        local.shutdown(socket.SHUT_RDWR)
                        client.close()
                        for worker in workers: worker.join(1)
                        handler.rfile.close()
                        local.close()
                self.assertEqual(errors, [])


class ConnectionTests(TestCase):
    def serve(self, limit=64, **members):
        """The real server on a free port; members replace the handler's."""
        members = {'do_GET': lambda handler: handler.send(200, b'ok'), **members}
        with patch.object(app, 'MAX_CONNECTIONS', limit):
            server = app.BoundedHTTPServer(('127.0.0.1', 0), type('Handler', (app.Handler,), members))
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        for cleanup in (thread.join, server.server_close, server.shutdown):
            self.addCleanup(cleanup)
        return server

    def connect(self, server, data=b''):
        client = socket.create_connection(server.server_address, timeout=5)
        self.addCleanup(client.close)
        client.sendall(data)
        return client

    def assert_serves(self, server):
        ends = time.monotonic() + 5
        while time.monotonic() < ends:
            try:
                if self.connect(server, b'GET / HTTP/1.1\r\n\r\n').recv(1):
                    return
            except ConnectionError:
                pass  # Still at the limit: closed with the request unread.
            time.sleep(.01)
        self.fail('No connection was served after a slot should be free')

    def test_silent_or_unfinished_requests_close_at_the_socket_timeout(self):
        self.assertEqual(app.Handler.timeout, 30)
        server = self.serve(timeout=.1)
        for data in (b'', b'GET / HTTP/1.1\r\nHost: local'):
            with self.subTest(data=data):
                self.assertEqual(self.connect(server, data).recv(1), b'')

    def test_slow_work_and_a_late_body_outlive_the_socket_timeout(self):
        def do_POST(handler):
            body = handler.read_body(2)
            time.sleep(.3)
            handler.send(200, body)
        client = self.connect(self.serve(timeout=.1, do_POST=do_POST), b'POST / HTTP/1.1\r\n\r\n')
        time.sleep(.3)
        client.sendall(b'ok')
        with client.makefile('rb') as reply:
            self.assertTrue(reply.read().endswith(b'\r\n\r\nok'))

    def test_a_write_that_cannot_finish_closes_without_logging(self):
        size, returned = 64 << 20, threading.Event()
        def do_GET(handler):
            handler.send(200, bytes(size))
            returned.set()
        with patch('sys.stderr', new_callable=io.StringIO) as log:
            client = self.connect(self.serve(timeout=.1, do_GET=do_GET), b'GET / HTTP/1.1\r\n\r\n')
            self.assertTrue(returned.wait(5))
            self.assertLess(sum(iter(lambda: len(client.recv(1 << 20)), 0)), size)
        self.assertEqual(log.getvalue(), '')

    def test_connections_past_the_limit_close_until_a_slot_is_free(self):
        self.assertEqual(app.MAX_CONNECTIONS, 64)
        server, start = self.serve(limit=2), socketserver.ThreadingMixIn.process_request
        with patch.object(socketserver.ThreadingMixIn, 'process_request', autospec=True, side_effect=start) as started:
            held = [self.connect(server) for _ in range(2)]
            self.assertEqual(self.connect(server).recv(1), b'')
            self.assertEqual(started.call_count, 2)
        held[0].close()
        self.assert_serves(server)

    def test_a_failed_connection_frees_its_slot(self):
        server = self.serve(limit=1)
        for owner, member in ((threading.Thread, 'start'), (app.Handler, 'handle')):
            with self.subTest(member), patch('sys.stderr', new_callable=io.StringIO):
                with patch.object(owner, member, side_effect=RuntimeError('fixture')):
                    self.assertEqual(self.connect(server).recv(1), b'')
                self.assert_serves(server)
