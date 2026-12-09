"""A real browser must accept a hydrated composer while a resource is pending."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import MuseEngine

release_resource = threading.Event()


class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        if self.path == '/pending.svg':
            release_resource.wait(20)
            body = b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>'
            content_type = 'image/svg+xml'
        else:
            body = b'''<!doctype html><html><body>
                <main data-hatch-shell-hydration-state="hydrated">
                    <textarea></textarea><p id="connection"></p>
                </main><img src="/pending.svg"></body></html>'''
            content_type = 'text/html'
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


server = ThreadingHTTPServer(('127.0.0.1', 0), FixtureHandler)
server_thread = threading.Thread(target=server.serve_forever, daemon=True)
server_thread.start()
try:
    with tempfile.TemporaryDirectory(prefix='muse-readiness-') as home:
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        engine = MuseEngine(SimpleNamespace(
            chromium=shutil.which('chromium') or shutil.which('google-chrome'),
            cdp_port=port, home_dir=home, extra_path='', profile_dir=home + '/profile',
            data_dir=home, download_dir=home + '/downloads'))
        try:
            engine.start()
            engine.page = engine._open_page()
            page = engine.page
            page.send('Page.navigate', {'url': f'http://127.0.0.1:{server.server_port}/'})
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if page.js("document.readyState === 'interactive' && !!document.querySelector('textarea')") is True:
                    break
                time.sleep(.05)
            else:
                raise AssertionError('Fixture did not reach interactive with a pending resource')
            assert engine._wait_ws_ready(page, timeout=1), 'Hydrated input was blocked by an unrelated resource'
            assert page.js('document.readyState') == 'interactive', 'Fixture resource finished too soon'
            assert engine._ensure_local().page_ready_state == 'ready'

            page.js("document.querySelector('main').setAttribute('data-hatch-shell-hydration-state','server')")
            assert not engine._wait_ws_ready(page, timeout=.25)
            assert engine._ensure_local().page_ready_state == 'hydrating'
            page.js("document.querySelector('main').setAttribute('data-hatch-shell-hydration-state','hydrated');document.querySelector('textarea').disabled=true")
            assert not engine._wait_ws_ready(page, timeout=.25)
            assert engine._ensure_local().page_ready_state == 'input-disabled'
            page.js("document.querySelector('textarea').disabled=false;document.getElementById('connection').textContent='Connecting...'")
            assert not engine._wait_ws_ready(page, timeout=.25)
            assert engine._ensure_local().page_ready_state == 'connecting'
            page.js("document.getElementById('connection').textContent='';document.querySelector('main').removeAttribute('data-hatch-shell-hydration-state')")
            assert not engine._wait_ws_ready(page, timeout=.25)
            assert engine._ensure_local().page_ready_state == 'loading'

            release_resource.set()
            assert engine._wait_ws_ready(page, timeout=5), 'Legacy page should become ready after load'
            assert page.js('document.readyState') == 'complete'
            print('PASS: hydrated composer does not wait for pending resources; hydration, connection and disabled-input guards remain active')
        finally:
            release_resource.set()
            engine.stop()
finally:
    release_resource.set()
    server.shutdown()
    server.server_close()
    server_thread.join(timeout=2)
