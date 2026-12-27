"""Offline Markdown conversion over a local Unix socket. No URL input."""
import os
import socketserver
import subprocess
import tempfile

PATH = '/run/kyrex-blood/read.sock'


class Handler(socketserver.StreamRequestHandler):
    timeout = 5

    def handle(self):
        data = self.rfile.read(120001)
        if not data or len(data) > 120000 or b'\0' in data:
            return
        with tempfile.TemporaryDirectory() as home:
            output = subprocess.run(
                ['/usr/local/bin/blood-browser', 'markdown', '--no-js', '--timeout', '3000',
                 '--html', data.decode('utf-8')],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env={'HOME': home, 'PATH': '/usr/local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8'},
                cwd=home, timeout=4)
            if not output.returncode and len(output.stdout) <= 65536:
                self.wfile.write(output.stdout)


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # Never log document content, command arguments or raw exceptions.
        pass


if __name__ == '__main__':
    if os.path.exists(PATH):
        os.unlink(PATH)
    os.umask(0o077)
    with Server(PATH, Handler) as server:
        server.serve_forever()
