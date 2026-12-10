import json
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import unquote, urlsplit

_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json",
    ".map": "application/json",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".txt": "text/plain; charset=utf-8",
}

_BOOTSTRAP = r"""<script>
(function () {
  var token = __TOKEN__;
  var auth = "Bearer " + token;
  var nativeFetch = window.fetch.bind(window);
  window.fetch = function (input, init) {
    var headers = new Headers(init && init.headers);
    if (!headers.has("Authorization")) headers.set("Authorization", auth);
    return nativeFetch(input, Object.assign({}, init, {headers: headers}));
  };
  function Source(url) {
    var source = this;
    source.readyState = 0;
    source.onopen = null;
    source.onerror = null;
    source.listeners = {};
    var controller = new AbortController();
    source.close = function () {
      source.readyState = 2;
      controller.abort();
    };
    function fail() {
      if (source.readyState === 2) return;
      source.readyState = 2;
      if (source.onerror) source.onerror();
    }
    function dispatch(frame) {
      var name = "message";
      var data = [];
      frame.split("\n").forEach(function (line) {
        if (!line || line.charAt(0) === ":") return;
        var cut = line.indexOf(":");
        var field = cut < 0 ? line : line.slice(0, cut);
        var value = cut < 0 ? "" : line.slice(cut + 1);
        if (value.charAt(0) === " ") value = value.slice(1);
        if (field === "event") name = value;
        else if (field === "data") data.push(value);
      });
      if (!data.length) return;
      var event = {data: data.join("\n")};
      (source.listeners[name] || []).forEach(function (listener) { listener(event); });
    }
    nativeFetch(url, {
      headers: {Authorization: auth, Accept: "text/event-stream"},
      cache: "no-store",
      signal: controller.signal
    }).then(function (response) {
      if (!response.ok || !response.body) { fail(); return; }
      source.readyState = 1;
      if (source.onopen) source.onopen();
      var reader = response.body.getReader();
      var decoder = new TextDecoder();
      var buffer = "";
      function pump() {
        return reader.read().then(function (step) {
          if (source.readyState === 2) return;
          if (step.done) { fail(); return; }
          buffer += decoder.decode(step.value, {stream: true});
          var parts = buffer.split("\n\n");
          buffer = parts.pop();
          parts.forEach(dispatch);
          return pump();
        }).catch(fail);
      }
      return pump();
    }).catch(fail);
  }
  Source.prototype.addEventListener = function (name, listener) {
    (this.listeners[name] = this.listeners[name] || []).push(listener);
  };
  window.EventSource = Source;
})();
</script>
"""


def is_api(path):
    for value in (path, unquote(path)):
        if value == "/api" or value.startswith("/api/"):
            return True
    return False


def resolve_page(dist, raw_path):
    root = Path(dist).resolve()
    name = unquote(raw_path)
    if name in ("", "/"):
        name = "/index.html"
    if "\x00" in name or "\\" in name:
        return None
    relative = name[1:] if name.startswith("/") else name
    if not relative or relative.startswith("/") or Path(relative).is_absolute():
        return None
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    if not candidate.is_file():
        return None
    return candidate


def content_type(path):
    return _TYPES.get(Path(path).suffix.lower(), "application/octet-stream")


def page_token_for(client, token):
    try:
        return token if ip_address(client).is_loopback else None
    except ValueError:
        return None


def index_with_token(body, token):
    if not token:
        return body
    literal = json.dumps(token).replace("<", "\\u003c")
    script = _BOOTSTRAP.replace("__TOKEN__", literal, 1).encode()
    head = body.find(b"<head>")
    if head == -1:
        return script + body
    end = body.find(b">", head)
    if end == -1:
        return script + body
    return body[:end + 1] + script + body[end + 1:]


def serve_static(handler, dist, token):
    if dist is None:
        return False
    try:
        target = urlsplit(handler.path)
    except ValueError:
        return False
    if target.scheme or target.netloc or is_api(target.path):
        return False
    file = resolve_page(dist, target.path)
    if file is None:
        _send(handler, 404, b'{"error": "Not found"}', "application/json")
        return True
    try:
        data = file.read_bytes()
    except OSError:
        _send(handler, 404, b'{"error": "Not found"}', "application/json")
        return True
    if file.resolve() == Path(dist).resolve() / "index.html":
        data = index_with_token(data, token)
    _send(handler, 200, data, content_type(file))
    return True


def _send(handler, status, data, kind):
    handler.send_response(status)
    handler.send_header("Content-Type", kind)
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    try:
        handler.wfile.write(data)
    except (ConnectionError, TimeoutError):
        pass
