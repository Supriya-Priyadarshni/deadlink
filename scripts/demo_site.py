"""A tiny website with deliberately broken links, to try DeadLink end to end.

    python scripts/demo_site.py            # serves http://127.0.0.1:9001/
    # DeadLink must be started with ALLOW_PRIVATE_HOSTS=true to monitor it (the SSRF guard blocks 127.0.0.1 otherwise).

Break or fix a page while DeadLink is watching:
    curl -X POST 'http://127.0.0.1:9001/__control?break=/pricing&status=500'
    curl -X POST 'http://127.0.0.1:9001/__control?fix=/pricing'
"""
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

PAGES = {
    "/": ["/about", "/pricing", "/blog", "/old", "/missing", "/server-error", "/slow", "https://example.org/external"],
    "/about": ["/", "/team", "/contact"],
    "/pricing": ["/", "/about"],
    "/blog": ["/blog/post-1", "/blog/post-2", "/blog/deleted-post"],
    "/blog/post-1": ["/blog"], "/blog/post-2": ["/blog", "/pricing"], "/team": ["/about"], "/contact": ["/"],
}
REDIRECTS = {"/old": "/pricing"}
FORCED: dict[str, int] = {}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # quiet
        pass

    def _send(self, status, body=b"", headers=None):
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        u = urlsplit(self.path)
        if u.path == "/__control":
            q = parse_qs(u.query)
            if "break" in q:
                FORCED[q["break"][0]] = int(q.get("status", ["500"])[0])
            if "fix" in q:
                FORCED.pop(q["fix"][0], None)
            return self._send(200, f"forced={FORCED}".encode())
        self._send(404)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path in FORCED:
            return self._send(FORCED[path], b"forced error")
        if path in REDIRECTS:
            return self._send(301, b"", {"Location": REDIRECTS[path]})
        if path == "/server-error":
            return self._send(500, b"boom")
        if path == "/slow":
            time.sleep(4)
            return self._send(200, b"<html>slow</html>", {"Content-Type": "text/html"})
        if path in PAGES:
            links = "".join(f'<li><a href="{h}">{h}</a></li>' for h in PAGES[path])
            body = f"<html><head><title>{path}</title></head><body><h1>{path}</h1><ul>{links}</ul></body></html>".encode()
            return self._send(200, body, {"Content-Type": "text/html; charset=utf-8"})
        self._send(404, b"not found")


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 9001
    print(f"demo site on http://127.0.0.1:{port}/")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
