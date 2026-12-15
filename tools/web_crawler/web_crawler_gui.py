#!/usr/bin/env python3
"""
Web Subdirectory Crawler (GUI)

Downloads every file found under a website subdirectory, e.g.
    https://example.com/files/reports/
It follows links in HTML pages (including Apache/nginx/IIS directory
listings) but never leaves the starting subdirectory, and recreates the
remote folder structure on disk.

Login: automatic (HTTP Basic/Digest challenges, Auth0 and HTML login pages),
forced HTTP Basic/Digest, or a Cookie copied from a browser.
Settings, user and password are kept in web_crawler.ini next to this file.

Requirements:  Python 3.8+, tkinter (bundled with most Python installs),
               requests  (pip install requests)
Run:           python web_crawler_gui.py
"""

import base64
import html
import json
import os
import queue
import re
import threading
import time
from collections import deque
from html.parser import HTMLParser
from urllib.parse import quote, unquote, urldefrag, urljoin, urlparse

import requests
from requests.auth import HTTPBasicAuth, HTTPDigestAuth

try:
    # Use the operating system's certificate store (like a web browser does).
    # Fixes "certificate verify failed" on company networks that inspect HTTPS.
    import truststore
    truststore.inject_into_ssl()
except Exception:  # optional: pip install truststore
    pass

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
CHUNK_SIZE = 64 * 1024
# Progress record kept in the backup folder, so a new run can skip files that
# are already complete and continue interrupted downloads.
STATE_FILE = ".crawl_state.json"
LOGIN_HINT = ("Log in with your browser, copy the Cookie request header of a help page "
              "(F12 > Network) into the Cookie field, and start again.")


# --------------------------------------------------------------------------
# Crawler core (no GUI code here, so it can be reused or tested headless)
# --------------------------------------------------------------------------
class LinkExtractor(HTMLParser):
    """Collects href/src targets from an HTML document."""

    ATTRS = {"href", "src"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if name in self.ATTRS and value:
                self.links.append(value.strip())


class _Session(requests.Session):
    """requests.Session that keeps https when a server redirects to plain http
    on the same host (some help servers build absolute http:// redirects behind
    an https proxy; port 80 is often closed)."""

    def get_redirect_target(self, resp):
        target = super().get_redirect_target(resp)
        if target and resp.url.startswith("https://"):
            loc = urljoin(resp.url, target)
            if loc.startswith("http://") and \
                    urlparse(loc).netloc == urlparse(resp.url).netloc:
                return "https://" + loc[len("http://"):]
        return target


class FormExtractor(HTMLParser):
    """Collects <form> elements with their action, method and input fields."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self.forms.append({"action": a.get("action") or "",
                               "method": (a.get("method") or "get").lower(),
                               "inputs": []})
        elif tag == "input" and self.forms:
            self.forms[-1]["inputs"].append({"name": a.get("name") or "",
                                             "type": (a.get("type") or "text").lower(),
                                             "value": a.get("value") or ""})


class SubdirCrawler:
    """
    Breadth-first crawler restricted to one URL prefix.

    Login (auth_type):
      "auto"   - answers HTTP Basic/Digest challenges, and fills in web login
                 pages (Auth0 hosted login and plain HTML login forms).
      "basic" / "digest" - always send that HTTP login.
    `cookie`   - optional "name=value; name2=value2" copied from a browser.
    `log`      - callable(str) for status messages
    `progress` - callable(downloaded_files, bytes, queued) for counters
    `on_file`  - callable(local_path, url, size) after each file is saved
    """

    def __init__(self, base_url, out_dir, username="", password="",
                 auth_type="auto", max_depth=10, save_html=True,
                 extensions=None, verify_ssl=True, delay=0.0,
                 log=print, progress=None, on_file=None, cookie="", cookies=None,
                 resume=True):
        if not base_url.lower().startswith(("http://", "https://")):
            raise ValueError("URL must start with http:// or https://")
        # Eclipse help sites (InfoCenter, ".../index.jsp"): crawl their table of
        # contents instead of the JavaScript user interface.
        self.eclipse_root = None   # help root, e.g. https://host/t6k-r300_01/
        self.nav_subtree = None    # only this part of the table of contents, e.g. "0_0"
        self.eclipse_seeds = []    # extra start points (table-of-contents pages)
        self.eclipse_kind = None   # "root", "nav" or "topic" (see eclipse_start)
        self.optional = set()      # extra start points: a failure there is not an error
        info = eclipse_start(base_url)
        if info:
            # index.jsp, index.jsp#nav/0_0, index.jsp#topic/..., .../nav/0_0 ...
            self.eclipse_root = info["root"]
            self.nav_subtree = info["subtree"]
            self.eclipse_seeds = info["seeds"]
            self.eclipse_kind = info["kind"]
            self.start_url = info["start"]
            self.prefixes = [info["scope"]]
        else:
            # Make sure the base ends with '/' so it acts as a directory prefix.
            base_url = urldefrag(base_url)[0]
            if not base_url.endswith("/"):
                # https://host/dir  -> treat as directory https://host/dir/
                last = urlparse(base_url).path.rsplit("/", 1)[-1]
                if "." not in last:
                    base_url += "/"
            self.start_url = base_url
            prefix = base_url if base_url.endswith("/") else base_url.rsplit("/", 1)[0] + "/"
            self.prefixes = [prefix]  # grows if the site redirects to another host name
        self.out_dir = out_dir
        self.max_depth = max_depth
        self.save_html = save_html
        self.extensions = {e.lower().lstrip(".") for e in (extensions or []) if e}
        self.delay = delay
        self.log = log
        self.progress = progress or (lambda *a: None)
        self.on_file = on_file or (lambda *a: None)
        self.stop_event = threading.Event()
        self.username = username
        self.password = password
        self.auth_type = auth_type

        self.session = _Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self.session.verify = verify_ssl
        # Browser cookies go into the cookie jar (not a fixed header) so they
        # survive redirects to other host names.
        for part in cookie.split(";"):
            if "=" in part:
                name, value = part.split("=", 1)
                self.session.cookies.set(name.strip(), value.strip())
        for c in cookies or []:  # cookies taken from a real web browser
            self.session.cookies.set(c["name"], c["value"], domain=c.get("domain", ""),
                                     path=c.get("path", "/"))
        if username and auth_type == "digest":
            self.session.auth = HTTPDigestAuth(username, password)
        elif username and auth_type == "basic":
            self.session.auth = HTTPBasicAuth(username, password)

        self.files_saved = 0
        self.bytes_saved = 0
        self.errors = 0
        # Resume support (see STATE_FILE).
        self.resume = resume
        self.files_skipped = 0     # complete from an earlier run: not downloaded again
        self.bytes_skipped = 0
        self.files_resumed = 0     # interrupted downloads that were continued
        self.state = {"version": 1, "done": {}}
        self._state_changes = 0
        self._state_saved_at = 0.0

    @property
    def prefix(self):
        return self.prefixes[-1]

    # -- helpers -----------------------------------------------------------
    def stop(self):
        self.stop_event.set()

    def _normalize(self, link, page_url):
        if link.startswith(("mailto:", "javascript:", "tel:", "data:", "#")):
            return None
        url = urldefrag(urljoin(page_url, html.unescape(link)))[0]
        # Skip directory-listing sort links such as "?C=N;O=D".
        parsed = urlparse(url)
        if parsed.query and re.fullmatch(r"C=[A-Z];O=[AD]", parsed.query):
            return None
        if self.eclipse_root:
            return self._eclipse_normalize(url)
        return url

    # -- Eclipse help (InfoCenter) -----------------------------------------
    ECLIPSE_MARKERS = (b"org.eclipse.help", b"advanced/content.jsp", b"tocView.jsp",
                       b"helpview", b"basic/content.jsp")

    def _detect_eclipse(self, url, body):
        """Help root (".../") if `url` is the entry page of an Eclipse help site."""
        path = urlparse(url).path
        if path.endswith("/index.jsp") or (
                path.endswith("/") and any(m in body for m in self.ECLIPSE_MARKERS)):
            return url.split("?", 1)[0].rsplit("/", 1)[0] + "/"
        return None

    def _eclipse_normalize(self, url):
        """Keep only topic files and table-of-contents pages of the help site."""
        root = self.eclipse_root
        url = eclipse_topic_url(url)                      # index.jsp?topic=... -> topic
        if not url.startswith(root):
            return url                                    # other folders: normal rules
        rel = url[len(root):]
        for alias in ("nftopic/", "ntopic/", "rtopic/"):  # same files, other viewers
            if rel.startswith(alias):
                rel = "topic/" + rel[len(alias):]
        rel_path = rel.split("?", 1)[0]
        if rel_path.startswith("topic/"):
            return root + rel_path                        # drop ?cp=..., ?lang=... etc.
        if rel_path == "nav" or rel_path.startswith("nav/"):
            node = rel_path[4:]
            if self.nav_subtree and not (node == self.nav_subtree
                                         or node.startswith(self.nav_subtree + "_")):
                return None                               # outside the chosen section
            return root + rel_path
        if rel_path.startswith("advanced/tocfragment") and not self.nav_subtree \
                and self.eclipse_kind == "root":
            return root + rel
        return None   # search, print, index, basic/ ...: help-system pages, not content

    def _eclipse_cp_nav(self, link, page_url):
        """nav/<node> page for a help-site link carrying ?cp=<node>, or None."""
        if not self.eclipse_root or "cp=" not in link:
            return None
        url = urljoin(page_url, html.unescape(link))
        if not url.startswith(self.eclipse_root):
            return None
        m = re.search(r"[?&]cp=([\d_]+)", url.split("#", 1)[0])
        return self._eclipse_normalize(self.eclipse_root + "nav/" + m.group(1)) if m else None

    def _eclipse_nav(self, url):
        """True for table-of-contents / user-interface pages (read, not saved)."""
        if not self.eclipse_root or not url.startswith(self.eclipse_root):
            return False
        return not url[len(self.eclipse_root):].startswith("topic/")

    def _eclipse_toc_children(self, body, page_url):
        """Extra tocfragment requests that open the books / chapters listed in a
        tocfragment XML answer (the help viewer loads these with JavaScript)."""
        q = urlparse(page_url).query
        toc = re.search(r"(?:^|&)toc=([^&]+)", q)
        base = self.eclipse_root + "advanced/tocfragment"
        out = []
        for tag in re.findall(rb"<node\b[^>]*>", body):
            attrs = dict((k.decode(), html.unescape(v.decode("utf-8", "replace")))
                         for k, v in re.findall(rb'(\w+)="([^"]*)"', tag))
            node_id = attrs.get("id")
            if not node_id or attrs.get("is_leaf") == "true":
                continue
            if toc:
                out.append(f"{base}?toc={toc.group(1)}&path={quote(node_id)}")
            elif node_id.startswith("/"):
                out.append(f"{base}?toc={quote(node_id, safe='')}")
        return out

    def _match_prefix(self, url):
        for pre in self.prefixes:
            if url.startswith(pre) or url == pre.rstrip("/"):
                return pre
        return None

    def _in_scope(self, url):
        if self._match_prefix(url) is not None:
            return True
        # Table-of-contents pages of a help site are followed (not saved) even
        # when only one book is backed up.
        return bool(self.eclipse_root) and url.startswith(self.eclipse_root + "nav")

    def _wanted_ext(self, url):
        if not self.extensions:
            return True
        name = urlparse(url).path.rsplit("/", 1)[-1]
        return "." in name and name.rsplit(".", 1)[-1].lower() in self.extensions

    def _local_path(self, url, is_html):
        pre = self._match_prefix(url)
        if self.eclipse_root and url.startswith(self.eclipse_root):
            # Help sites: always "topic/<book>/...", whether the whole site, one
            # section or one book is backed up, so the backups fit together.
            pre = self.eclipse_root
        rel = url[len(pre):] if pre else ""
        rel = urlparse(rel).path  # drop query string
        parts = [unquote(p) for p in rel.split("/") if p not in ("", ".", "..")]
        # Sanitize characters illegal on Windows.
        parts = [re.sub(r'[<>:"\\|?*\x00-\x1f]', "_", p) for p in parts]
        if not parts or rel.endswith("/"):
            parts.append("index.html")
        elif is_html and not os.path.splitext(parts[-1])[1]:
            parts[-1] += ".html"
        path = os.path.join(self.out_dir, *parts)
        # Final safety check: never write outside the output directory.
        if not os.path.abspath(path).startswith(os.path.abspath(self.out_dir)):
            raise ValueError(f"Unsafe path for {url}")
        return path

    # -- resume support ----------------------------------------------------
    def _state_path(self):
        return os.path.join(self.out_dir, STATE_FILE)

    def _load_state(self):
        """Read the progress record of earlier runs (unless resume is off)."""
        if not self.resume:
            return
        try:
            with open(self._state_path(), encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and isinstance(data.get("done"), dict):
                self.state = data
        except (OSError, ValueError):
            pass  # no record yet (first run) or unreadable: start a new one

    def _save_state(self, force=False):
        """Write the progress record (every 20 changes / 5 seconds, or now)."""
        self._state_changes += 1
        if not force and self._state_changes < 20 and time.time() - self._state_saved_at < 5:
            return
        tmp = self._state_path() + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.state, fh, indent=0)
            os.replace(tmp, self._state_path())
        except OSError as exc:
            self.log(f"[WARN] Cannot write progress record: {exc}")
        self._state_changes = 0
        self._state_saved_at = time.time()

    def _mark_done(self, url, final_url, path, size, is_html):
        entry = {"final": final_url, "path": os.path.relpath(path, self.out_dir),
                 "size": size, "html": is_html, "time": int(time.time())}
        self.state["done"][url] = entry
        self.state["done"][final_url] = entry
        self._save_state()

    def _completed(self, url):
        """(entry, local path) if `url` was fully downloaded before and the file
        is still there with the same size; otherwise None."""
        entry = self.state["done"].get(url)
        if not entry:
            return None
        path = os.path.abspath(os.path.join(self.out_dir, entry.get("path", "")))
        if not path.startswith(os.path.abspath(self.out_dir) + os.sep):
            return None
        try:
            if os.path.getsize(path) == entry.get("size"):
                return entry, path
        except OSError:
            pass
        return None

    def _partial(self, url):
        """(part file, bytes already there, meta) of an interrupted download."""
        if not self._in_scope(url):
            return None
        try:
            part = self._local_path(url, False) + ".part"
            with open(part + ".json", encoding="utf-8") as fh:
                meta = json.load(fh)
            have = os.path.getsize(part)
        except (OSError, ValueError):
            return None
        if meta.get("url") != url or have <= 0:
            return None
        return part, have, meta

    def _save_stream(self, resp, path, url):
        """
        Download into `path`.part, then rename it to `path`.
        A 206 answer continues an earlier .part file. If the download is
        stopped or cut off, the .part file and its .part.json note are kept
        so the next run can continue from there.
        Returns (size, resumed); size is None when stopped by the user.
        """
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".part"
        meta_path = tmp + ".json"
        size, mode, resumed, total = 0, "wb", False, None
        if resp.status_code == 206 and os.path.isfile(tmp):
            m = re.match(r"bytes (\d+)-\d+/(\d+|\*)", resp.headers.get("Content-Range", ""))
            have = os.path.getsize(tmp)
            if not m or int(m.group(1)) != have:
                os.remove(tmp)
                raise ValueError("server sent the wrong part; the file starts over next time")
            size, mode, resumed = have, "ab", True
            total = int(m.group(2)) if m.group(2) != "*" else None
        elif resp.headers.get("Content-Length", "").isdigit():
            total = int(resp.headers["Content-Length"])
        with open(meta_path, "w", encoding="utf-8") as fh:
            json.dump({"url": url, "etag": resp.headers.get("ETag"),
                       "last_modified": resp.headers.get("Last-Modified"),
                       "total": total}, fh)
        with open(tmp, mode) as fh:
            for chunk in resp.iter_content(CHUNK_SIZE):
                fh.write(chunk)
                size += len(chunk)
                if self.stop_event.is_set():
                    return None, resumed           # keep .part for next time
        if total is not None and size < total:
            raise OSError(f"connection closed at {human_size(size)} of {human_size(total)}; "
                          "it will continue from there")
        os.replace(tmp, path)
        try:
            os.remove(meta_path)
        except OSError:
            pass
        return size, resumed

    def _queue_links(self, body, encoding, page_url, depth, todo, seen):
        parser = LinkExtractor()
        try:
            parser.feed(body.decode(encoding or "utf-8", "replace"))
        except Exception as exc:  # malformed HTML
            self.log(f"[WARN] parse error on {page_url}: {exc}")
        for link in parser.links:
            nxt = self._normalize(link, page_url)
            if nxt and nxt not in seen and self._in_scope(nxt):
                seen.add(nxt)
                # Table-of-contents pages of a help site do not use up the depth.
                todo.append((nxt, depth if self._eclipse_nav(nxt) else depth + 1))
            # Help site: a topic link "...?cp=0_0_3" names its table-of-contents
            # node; nav/0_0_3 lists that book's chapters.
            nav = self._eclipse_cp_nav(link, page_url)
            if nav and nav not in seen and self._in_scope(nav):
                seen.add(nav)
                self.optional.add(nav)
                todo.append((nav, depth))

    # -- login -------------------------------------------------------------
    def _http_auth_retry(self, resp, url):
        """On a 401 in auto mode, answer the server's Basic/Digest challenge."""
        challenge = resp.headers.get("WWW-Authenticate", "").lower()
        if not self.username or self.auth_type != "auto" or not challenge:
            return resp
        if challenge.startswith("digest"):
            self.session.auth = HTTPDigestAuth(self.username, self.password)
            self.log("[LOGIN] Server asks for HTTP Digest login; sending user/password.")
        else:
            self.session.auth = HTTPBasicAuth(self.username, self.password)
            self.log("[LOGIN] Server asks for HTTP Basic login; sending user/password.")
        resp.close()
        return self.session.get(url, stream=True, timeout=30)

    def _auth0_login(self, resp):
        """Log in through an Auth0 hosted login page (classic Lock widget)."""
        m = re.search(r"atob\('([A-Za-z0-9+/=]+)'\)", resp.text)
        if not m:
            return None
        cfg = json.loads(base64.b64decode(m.group(1)).decode("utf-8"))
        domain = cfg.get("auth0Domain") or urlparse(resp.url).netloc
        base = f"https://{domain}"
        params = dict(cfg.get("internalOptions") or cfg.get("extraParams") or {})

        # Which login connections does this site offer?
        connection = cfg.get("connection")
        if not connection:
            try:
                url = (cfg.get("clientConfigurationBaseUrl") or base + "/").rstrip("/") \
                    + f"/client/{cfg['clientID']}.js"
                js = self.session.get(url, timeout=30).text
                client = json.loads(re.search(r"setClient\((.*)\)", js, re.S).group(1))
            except Exception:  # config not reachable: assume the default database login
                client = {"strategies": []}
            email_domain = self.username.rsplit("@", 1)[-1].lower()
            for strategy in client.get("strategies", []):
                for conn in strategy.get("connections", []):
                    aliases = [d.lower() for d in (conn.get("domain_aliases") or [])]
                    if strategy["name"] != "auth0" and email_domain in aliases:
                        self.log(f"[LOGIN] '{email_domain}' accounts sign in through the company "
                                 f"login ({conn['name']}), which needs a browser. " + LOGIN_HINT)
                        return None
                    if strategy["name"] == "auth0" and not connection:
                        connection = conn["name"]
            connection = connection or "Username-Password-Authentication"

        self.log(f"[LOGIN] Signing in at {domain} as {self.username} ...")
        payload = dict(params)
        payload.update({
            "client_id": cfg["clientID"],
            "redirect_uri": cfg.get("callbackURL"),
            "tenant": cfg.get("auth0Tenant"),
            "connection": connection,
            "username": self.username,
            "password": self.password,
            "popup_options": {},
            "sso": True,
        })
        r = self.session.post(base + "/usernamepassword/login", json=payload, timeout=30,
                              headers={"Origin": base, "Referer": resp.url})
        if r.status_code != 200:
            try:
                err = r.json()
                msg = err.get("description") or err.get("message") or err.get("code") or r.text
            except ValueError:
                msg = r.text[:200]
            self.log(f"[LOGIN] Sign-in refused (HTTP {r.status_code}): {msg}")
            return None
        return self._submit_hidden_form(r)

    def _submit_hidden_form(self, resp):
        """Submit the auto-posting form a login server returns after sign-in."""
        fx = FormExtractor()
        fx.feed(resp.text)
        if not fx.forms:
            self.log("[LOGIN] Unexpected reply after sign-in (no form to continue).")
            return None
        form = fx.forms[0]
        data = {i["name"]: i["value"] for i in form["inputs"] if i["name"]}
        action = urljoin(resp.url, form["action"])
        return self.session.post(action, data=data, stream=True, timeout=60)

    def _html_form_login(self, resp):
        """Fill in a plain HTML login form (a form with a password box)."""
        fx = FormExtractor()
        fx.feed(resp.text)
        for form in fx.forms:
            types = [i["type"] for i in form["inputs"]]
            if "password" not in types:
                continue
            data = {}
            user_set = False
            for i in form["inputs"]:
                if not i["name"] or i["type"] in ("submit", "button", "image", "reset"):
                    continue
                if i["type"] == "password":
                    data[i["name"]] = self.password
                elif not user_set and i["type"] in ("text", "email"):
                    data[i["name"]] = self.username
                    user_set = True
                elif i["type"] in ("checkbox", "radio"):
                    continue
                else:
                    data[i["name"]] = i["value"]
            action = urljoin(resp.url, form["action"]) if form["action"] else resp.url
            self.log(f"[LOGIN] Submitting login form at {urlparse(action).netloc} ...")
            if form["method"] == "post":
                return self.session.post(action, data=data, stream=True, timeout=60)
            return self.session.get(action, params=data, stream=True, timeout=60)
        return None

    def _login_if_needed(self, resp):
        """If `resp` is a login page, sign in and return the page after login."""
        ctype = resp.headers.get("Content-Type", "").lower()
        if "html" not in ctype or self._in_scope(resp.url):
            return resp
        text = resp.text
        is_auth0 = "Auth0Lock" in text or "auth0" in text.lower() and "atob(" in text
        has_password = re.search(r'type\s*=\s*["\']?password', text, re.I)
        if not (is_auth0 or has_password):
            return resp
        if not self.username:
            self.log("[LOGIN] The site shows a login page. Enter User and Password "
                     "(or a Cookie) and start again.")
            return resp
        after = self._auth0_login(resp) if is_auth0 else self._html_form_login(resp)
        if after is None:
            return resp
        if after.status_code < 400 and self._is_content(after):
            self.log("[LOGIN] Signed in.")
        else:
            self.log(f"[LOGIN] Still not on the help pages after sign-in "
                     f"(ended at {after.url}). Check user and password. " + LOGIN_HINT)
        return after

    def _is_content(self, resp):
        """True if `resp` landed in (or next to) the folder we crawl."""
        return self._in_scope(resp.url) or self._same_path_other_host(resp.url)

    def _same_path_other_host(self, url):
        """True if `url` is the start folder on another host (e.g. www -> ai)."""
        start_path = urlparse(self.prefixes[0]).path
        return urlparse(url).path.startswith(start_path)

    @staticmethod
    def _forward_target(body, page_url):
        """URL of a <meta http-equiv="refresh"> forward in a small stub page."""
        if len(body) > 4000:
            return None
        m = re.search(rb'<meta[^>]+http-equiv\s*=\s*["\']?refresh[^>]*content\s*=\s*'
                      rb'["\']?\s*\d+\s*;\s*url\s*=\s*([^"\'>]+)', body, re.I)
        if not m:
            return None
        link = html.unescape(m.group(1).decode("utf-8", "replace").strip())
        target = urldefrag(urljoin(page_url, link))[0]
        return target if target != page_url else None

    @staticmethod
    def _parent(folder_url):
        return folder_url.rstrip("/").rsplit("/", 1)[0] + "/"

    # -- start page --------------------------------------------------------
    def open_start(self):
        """
        Log in and fetch the start page, following host moves and forwarding
        stubs. Returns a StartCheck. The session stays logged in, so run()
        can be called afterwards on the same crawler.
        """
        url = self.start_url
        outside_forward = None
        for _hop in range(6):
            try:
                resp = self.session.get(url, timeout=30)
                if resp.status_code == 401:
                    resp = self._http_auth_retry(resp, url)
                resp = self._login_if_needed(resp)
            except requests.TooManyRedirects:
                return StartCheck(False, url, message="Endless redirects. The site probably "
                                  "wants a login. " + LOGIN_HINT)
            except requests.RequestException as exc:
                return StartCheck(False, url, message=f"Cannot open the page: {exc}")
            with resp:
                body = resp.content
            final_url = urldefrag(resp.url)[0]
            if resp.status_code == 401:
                return StartCheck(False, final_url, resp.status_code,
                                  message="401 Unauthorized: wrong user/password or auth type.")
            if resp.status_code >= 400:
                return StartCheck(False, final_url, resp.status_code,
                                  message=f"The server answered HTTP {resp.status_code}.")
            if not self._in_scope(final_url) and self._same_path_other_host(final_url):
                p = urlparse(final_url)
                new_prefix = f"{p.scheme}://{p.netloc}{urlparse(self.prefixes[0]).path}"
                self.prefixes.append(new_prefix)
                self.log(f"[INFO] Site moved to {p.netloc}; scope now also {new_prefix}")
            if not self._in_scope(final_url):
                return StartCheck(False, final_url, resp.status_code, body=body,
                                  title=page_title(body),
                                  message="The start page ended outside the folder, usually on "
                                          "a login page. Login did not succeed. " + LOGIN_HINT)
            ctype = resp.headers.get("Content-Type", "").lower()
            is_html = "html" in ctype
            target = self._forward_target(body, final_url) if is_html else None
            if target:
                folder = target.split("?", 1)[0].rsplit("/", 1)[0] + "/"
                if self._parent(folder) == self._parent(self.prefix):
                    # Sibling folder (e.g. ".latest" -> ".7.10.11"): crawl that one.
                    if folder not in self.prefixes:
                        self.prefixes.append(folder)
                    self.log(f"[INFO] Start page forwards to {target}; scope now also {folder}")
                    url = target
                    continue
                self.log(f"[INFO] Start page forwards to {target}, outside this folder; "
                         "not followed.")
                outside_forward = target
            links = []
            root = None
            if is_html and not self.eclipse_root:
                root = self._detect_eclipse(final_url, body)
                if root:
                    self.eclipse_root = root
                    self.eclipse_kind = "root"
                    self.eclipse_seeds = [root + "advanced/tocfragment", root + "nav/0"]
                    if not self._in_scope(root):
                        self.prefixes.append(root)
            if self.eclipse_root and not getattr(self, "_eclipse_logged", False):
                self._eclipse_logged = True
                part = {"root": "the whole help site",
                        "nav": f"the section nav/{self.nav_subtree or ''} of the table of "
                               f"contents",
                        "topic": f"the book {self.prefixes[0]}"}[self.eclipse_kind]
                self.log(f"[INFO] Eclipse help site ({self.eclipse_root}): backing up "
                         f"{part}.")
            if is_html:
                parser = LinkExtractor()
                parser.feed(body.decode(resp.encoding or "utf-8", "replace"))
                links = sorted({u for u in (self._normalize(l, final_url) for l in parser.links)
                                if u and self._in_scope(u)})
            title = page_title(body) if is_html else ""
            check = StartCheck(True, final_url, resp.status_code, title=title, body=body,
                               links=links, is_html=is_html)
            if outside_forward:
                check.ok = False
                check.message = (f"This address is only a forwarding page to {outside_forward} "
                                 "(outside the folder), so it has nothing to back up. Use the "
                                 "documentation start page instead, e.g. .../9561.htm.")
            elif is_html and re.search(r"(page|topic) not found", title, re.I):
                check.ok = False
                check.message = (f"The server says '{title}'. This address is not a real page "
                                 "(it has nothing to back up). Use the documentation start "
                                 "page instead.")
            elif self.eclipse_root:
                check.message = {
                    "root": "Logged in. This is an Eclipse help site: its whole table of "
                            "contents (nav/ and advanced/tocfragment) will be followed to "
                            "every topic, instead of this JavaScript page.",
                    "nav": f"Logged in. Eclipse help site: only the table-of-contents section "
                           f"nav/{self.nav_subtree or ''} and the topics in it are backed up.",
                    "topic": f"Logged in. Eclipse help site: the book {self.prefixes[0]} is "
                             f"backed up" + (f", using its table of contents "
                                             f"nav/{self.nav_subtree}" if self.nav_subtree
                                             else "") + ".",
                }[self.eclipse_kind]
            elif is_html and not links:
                check.message = "Logged in, but this page has no links into the folder."
            else:
                check.message = "Logged in and the page was found."
            return check
        return StartCheck(False, url, message="Too many forwarding pages.")

    # -- main loop ---------------------------------------------------------
    def run(self, start=None):
        """Crawl. `start` is a StartCheck from open_start(), if already done."""
        os.makedirs(self.out_dir, exist_ok=True)
        self.log(f"Start URL : {self.start_url}")
        self.log(f"Saving to : {os.path.abspath(self.out_dir)}")
        if start is None:
            start = self.open_start()
        if not start.ok:
            self.log(f"[STOP] {start.message}")
            self.log("Finished: 0 file(s), 0 B, 1 error(s).")
            self.errors += 1
            return
        self.log(f"[START] {start.url}  -  {start.title or '(no title)'}")
        self.log(f"Scope     : {', '.join(self.prefixes[1:] or self.prefixes)}")
        self._load_state()
        if self.resume and self.state["done"]:
            self.log(f"[RESUME] Progress record found: files completed in an earlier run "
                     f"are skipped, interrupted downloads continue.")
        elif not self.resume:
            self.log("[RESUME] Off: every file is downloaded again.")

        todo = deque([(start.url, 0)])
        seen = {start.url}
        if self.eclipse_root:
            for u in self.eclipse_seeds:
                if u not in seen:
                    seen.add(u)
                    self.optional.add(u)
                    todo.append((u, 0))
        done = set()     # final URLs already processed (after redirects)
        retries = {}     # url -> times re-queued after a broken download

        try:
            while todo and not self.stop_event.is_set():
                url, depth = todo.popleft()
                self.progress(self.files_saved, self.bytes_saved, len(todo))

                # 1) Completed in an earlier run: do not download again.
                hit = self._completed(url) if self.resume else None
                if hit:
                    entry, path = hit
                    if entry["final"] in done:
                        continue
                    done.add(entry["final"])
                    self.files_skipped += 1
                    self.bytes_skipped += entry["size"]
                    self.log(f"[HAVE] {entry['final']}")
                    if entry.get("html") and depth < self.max_depth:
                        # Follow its links from the saved copy, without the network.
                        with open(path, "rb") as fh:
                            self._queue_links(fh.read(), "utf-8", entry["final"], depth,
                                              todo, seen)
                    continue

                # 2) Interrupted download: ask the server only for the rest.
                headers = {}
                part = self._partial(url) if self.resume else None
                if part:
                    _, have, meta = part
                    headers["Range"] = f"bytes={have}-"
                    validator = meta.get("etag") or meta.get("last_modified")
                    if validator:
                        headers["If-Range"] = validator  # file changed -> whole file
                try:
                    resp = self.session.get(url, stream=True, timeout=30, headers=headers)
                    if resp.status_code == 401:
                        resp = self._http_auth_retry(resp, url)
                    if resp.status_code == 416 and part:
                        # The saved part is not valid any more: start this file over.
                        resp.close()
                        for f in (part[0], part[0] + ".json"):
                            try:
                                os.remove(f)
                            except OSError:
                                pass
                        resp = self.session.get(url, stream=True, timeout=30)
                except requests.RequestException as exc:
                    self.errors += 1
                    self.log(f"[ERROR] {url}: {exc}")
                    continue

                with resp:
                    if resp.status_code >= 400:
                        if url in self.optional:
                            self.log(f"[INFO] {url}: not offered by this server "
                                     f"(HTTP {resp.status_code})")
                            continue
                        self.errors += 1
                        self.log(f"[HTTP {resp.status_code}] {url}")
                        continue
                    final_url = urldefrag(resp.url)[0]
                    if "page_not_found" in final_url:
                        if url in self.optional:
                            self.log(f"[INFO] {url}: not offered by this server")
                        else:
                            self.log(f"[MISSING] {url}  (server says the page does not "
                                     "exist; not saved)")
                        continue
                    if not self._in_scope(final_url):
                        self.log(f"[SKIP] redirected out of scope: {final_url}")
                        continue
                    if final_url in done:
                        continue
                    done.add(final_url)

                    ctype = resp.headers.get("Content-Type", "").lower()
                    is_html = "text/html" in ctype or "application/xhtml" in ctype

                    if self._eclipse_nav(final_url):
                        # Help-site navigation (index.jsp, nav/, tocfragment XML):
                        # follow its links, but do not save it.
                        try:
                            body = resp.content
                        except requests.RequestException as exc:
                            self.log(f"[ERROR] {url}: {exc}")
                            continue
                        if depth < self.max_depth:
                            self._queue_links(body, resp.encoding or "utf-8", final_url,
                                              depth, todo, seen)
                            if "tocfragment" in final_url:
                                for u in self._eclipse_toc_children(body, final_url):
                                    if u not in seen:
                                        seen.add(u)
                                        self.optional.add(u)
                                        todo.append((u, depth))
                        self.log(f"[TOC] {final_url}")
                        continue

                    try:
                        if is_html:
                            body = resp.content
                            if depth < self.max_depth:
                                self._queue_links(body, resp.encoding, final_url, depth,
                                                  todo, seen)
                            if re.search(r"(page|topic) not found", page_title(body), re.I):
                                self.log(f"[MISSING] {final_url}  (server says the page does "
                                         "not exist; not saved)")
                            elif self.save_html and self._wanted_ext(final_url):
                                path = self._local_path(final_url, True)
                                os.makedirs(os.path.dirname(path), exist_ok=True)
                                with open(path, "wb") as fh:
                                    fh.write(body)
                                self.files_saved += 1
                                self.bytes_saved += len(body)
                                self._mark_done(url, final_url, path, len(body), True)
                                self.on_file(path, final_url, len(body))
                                self.log(f"[PAGE] {final_url}")
                            else:
                                self.log(f"[SCAN] {final_url}  (page not saved: 'Save HTML "
                                         f"pages' is off or its type is not in the extension "
                                         f"list)")
                        else:
                            if not self._wanted_ext(final_url):
                                self.log(f"[SKIP] extension filter: {final_url}")
                                continue
                            path = self._local_path(final_url, False)
                            # 3) Already on disk (e.g. from a run without a progress
                            #    record) with the same size as on the server: keep it.
                            length = resp.headers.get("Content-Length", "")
                            if (self.resume and resp.status_code == 200 and length.isdigit()
                                    and os.path.isfile(path)
                                    and os.path.getsize(path) == int(length)):
                                self.files_skipped += 1
                                self.bytes_skipped += int(length)
                                self._mark_done(url, final_url, path, int(length), False)
                                self.log(f"[HAVE] {final_url}  (same size on disk)")
                                continue
                            if part and resp.status_code == 200:
                                self.log(f"[RESTART] {final_url}  (the server cannot continue a "
                                         "partial download of this file; it starts over)")
                            size, resumed = self._save_stream(resp, path, url)
                            if size is None:
                                self.log(f"[PAUSED] {final_url}  (partly downloaded; it "
                                         "continues on the next run)")
                                break
                            self.files_saved += 1
                            self.bytes_saved += size
                            self.files_resumed += resumed
                            self._mark_done(url, final_url, path, size, False)
                            self.on_file(path, final_url, size)
                            self.log(f"[{'RESUMED' if resumed else 'FILE'}] {final_url}  "
                                     f"({human_size(size)})")
                    except (OSError, ValueError, requests.RequestException) as exc:
                        self.errors += 1
                        self.log(f"[ERROR] {url}: {exc}")
                        # A broken file download continues from its .part file:
                        # try it again later in this run (at most twice).
                        if not is_html and retries.get(url, 0) < 2 and self._partial(url):
                            retries[url] = retries.get(url, 0) + 1
                            done.discard(final_url)
                            todo.append((url, depth))
                            self.log(f"[RETRY] {url} will continue later in this run.")

                if self.delay:
                    time.sleep(self.delay)
        finally:
            self._save_state(force=True)

        self.progress(self.files_saved, self.bytes_saved, len(todo))
        if self.files_saved == 0 and self.files_skipped == 0 and not self.stop_event.is_set():
            self.log("[HINT] Nothing was saved. Check the messages above: 'Save HTML pages' "
                     "turned off, or an extension list that matches no files "
                     "(add htm,html for web pages).")
        status = "Stopped by user" if self.stop_event.is_set() else "Finished"
        self.log(f"{status}: {self.files_saved} new file(s) ({human_size(self.bytes_saved)}), "
                 f"{self.files_skipped} already downloaded (skipped), "
                 f"{self.files_resumed} resumed, {self.errors} error(s).")
        if self.stop_event.is_set() or todo:
            self.log("[RESUME] Start the crawl again to continue where it stopped.")


class StartCheck:
    """Result of SubdirCrawler.open_start(): what the crawler sees as start page."""

    def __init__(self, ok, url, status=None, title="", body=b"", links=None,
                 is_html=True, message=""):
        self.ok = ok
        self.url = url
        self.status = status
        self.title = title
        self.body = body
        self.links = links or []
        self.is_html = is_html
        self.message = message

    def text_preview(self, limit=700):
        """Visible text of the page, for a quick look."""
        txt = re.sub(rb"(?is)<(script|style)[^>]*>.*?</\1>", b" ", self.body)
        txt = re.sub(rb"(?s)<[^>]+>", b" ", txt).decode("utf-8", "replace")
        txt = re.sub(r"\s+", " ", html.unescape(txt)).strip()
        return txt[:limit] + ("…" if len(txt) > limit else "")


def is_internal_file(name):
    """Progress record and unfinished downloads: not shown in the backup tree."""
    return name.startswith(STATE_FILE) or name.endswith((".part", ".part.json"))


def page_title(body):
    m = re.search(rb"(?is)<title[^>]*>(.*?)</title>", body or b"")
    return html.unescape(m.group(1).decode("utf-8", "replace")).strip() if m else ""


def write_preview(check, user=""):
    """Save the fetched start page as a local HTML file for a web browser."""
    import tempfile
    banner = (
        '<div style="position:sticky;top:0;z-index:99999;padding:8px 12px;'
        'font:14px Arial,sans-serif;background:%s;color:#fff">'
        '<b>Crawler preview</b> - this is the page the crawler received%s.<br>'
        'Address: %s<br>Status: %s</div>') % (
        "#2e7d32" if check.ok else "#c62828",
        f" while logged in as {html.escape(user)}" if user else "",
        html.escape(check.url), html.escape(check.message))
    body = check.body.decode("utf-8", "replace") if check.body else "<p>(empty page)</p>"
    base = f'<base href="{html.escape(check.url)}">'
    if re.search(r"(?i)<head[^>]*>", body):
        body = re.sub(r"(?i)(<head[^>]*>)", lambda m: m.group(1) + base, body, count=1)
    else:
        body = base + body
    if re.search(r"(?i)<body[^>]*>", body):
        body = re.sub(r"(?i)(<body[^>]*>)", lambda m: m.group(1) + banner, body, count=1)
    else:
        body = banner + body
    # Stop the page's own scripts from jumping to the online help frame.
    body = re.sub(r"(?is)<script\b.*?</script>", "", body)
    path = os.path.join(tempfile.gettempdir(), "web_crawler_start_page_preview.html")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    return path


def browser_login(url, done, cancel, verify_ssl=True):
    """
    Open a real browser (Edge, Chrome, or Playwright's Chromium) at `url` and
    wait until `done` is set. Returns ("ok", page_url, cookies),
    ("cancel",) or ("error", message). Needs: pip install playwright
    """
    from playwright.sync_api import Error as PwError, sync_playwright
    with sync_playwright() as pw:
        browser = None
        for channel in ("msedge", "chrome", None):
            try:
                browser = pw.chromium.launch(headless=False, channel=channel) if channel \
                    else pw.chromium.launch(headless=False)
                break
            except PwError:
                continue
        if browser is None:
            return ("error", "No browser found. Install Edge or Chrome, or run:\n"
                             "python -m playwright install chromium")
        context = browser.new_context(ignore_https_errors=not verify_ssl)
        page = context.new_page()
        try:
            page.goto(url, timeout=60000)
        except PwError:
            pass  # the user can still navigate by hand
        while not done.wait(0.3):
            if not browser.is_connected() or all(p.is_closed() for p in context.pages):
                cancel.set()
                break
        if cancel.is_set():
            browser.close()
            return ("cancel",)
        pages = [p for p in context.pages if not p.is_closed()]
        page_url = pages[-1].url if pages else url
        cookies = [{"name": c["name"], "value": c["value"], "domain": c["domain"],
                    "path": c.get("path", "/")} for c in context.cookies()]
        browser.close()
    return ("ok", eclipse_topic_url(page_url), cookies)


def eclipse_start(url):
    """
    Read an Eclipse help (InfoCenter) address. Returns None for other sites, or
    a dict: root (help root), kind, start (page to fetch first), scope (folder
    to back up), subtree (table-of-contents node, e.g. "0_0") and seeds.

      .../index.jsp                          kind "root":  the whole help site
      .../index.jsp#nav/0_0,  .../nav/0_0    kind "nav":   that section only
      .../index.jsp#topic/book/x.htm?cp=0_0_0,
      .../index.jsp?topic=/book/x.htm,
      .../topic/book/x.htm?cp=0_0_0          kind "topic": that book (folder topic/book/)
    """
    p = urlparse(url.strip())
    host = f"{p.scheme}://{p.netloc}"
    frag, path = p.fragment, p.path

    def nav(root, node):
        node = (node or "").split("?", 1)[0].strip("/")
        if not node:   # "nav" alone is not a page on most servers: whole site
            return {"root": root, "kind": "root", "start": root + "index.jsp",
                    "scope": root, "subtree": None,
                    "seeds": [root + "advanced/tocfragment", root + "nav/0"]}
        start = root + "nav" + (f"/{node}" if node else "")
        return {"root": root, "kind": "nav", "start": start, "scope": root,
                "subtree": node or None, "seeds": []}

    def topic(root, rel):
        rel, _, query = rel.lstrip("/").partition("?")
        book = rel.split("/", 1)[0]
        cp = re.search(r"(?:^|&)cp=([\d_]+)", query)
        subtree = cp.group(1) if cp else None
        return {"root": root, "kind": "topic", "start": root + "topic/" + rel,
                "scope": root + "topic/" + book + "/", "subtree": subtree,
                "seeds": [root + "nav/" + subtree] if subtree else []}

    if path.endswith("/index.jsp"):
        root = host + path.rsplit("/", 1)[0] + "/"
        if frag == "nav" or frag.startswith("nav/"):
            return nav(root, frag[4:])
        m = re.match(r"topic[=/]/?(.+)", frag)
        q = re.search(r"(?:^|&)topic=([^&]+)", p.query)
        if m:
            return topic(root, unquote(m.group(1)))
        if q:
            return topic(root, unquote(q.group(1)))
        return {"root": root, "kind": "root", "start": root + "index.jsp", "scope": root,
                "subtree": None, "seeds": [root + "advanced/tocfragment", root + "nav/0"]}
    m = re.match(r"(.*?/)nav(?:/([\d_]+))?/?$", path)
    if m:
        return nav(host + m.group(1), m.group(2))
    m = re.match(r"(.*?/)(?:topic|nftopic|ntopic)/([^/]+/.+)$", path)
    if m and re.search(r"(?:^|&)cp=[\d_]+", p.query):
        return topic(host + m.group(1), m.group(2) + "?" + p.query)
    return None


def eclipse_topic_url(url):
    """Eclipse help frame URL (index.jsp?topic=/plugin/page.htm) -> the topic page."""
    p = urlparse(url)
    # The topic is in the query (?topic=...) or, in newer help viewers, after '#'.
    m = re.search(r"(?:^|&)topic=([^&]+)", p.query) or \
        re.match(r"topic[=/]([^&]+)", p.fragment)   # "#topic=/x" or "#topic/x"
    if p.path.endswith("/index.jsp") and m:
        topic = unquote(m.group(1)).lstrip("/")
        return f"{p.scheme}://{p.netloc}{p.path.rsplit('/', 1)[0]}/topic/{topic}"
    return url


def _encode_pw(pw):
    """Obfuscate (not encrypt) a password for the ini file."""
    return "b64:" + base64.b64encode(pw.encode("utf-8")).decode("ascii") if pw else ""


def _decode_pw(value):
    if value.startswith("b64:"):
        try:
            return base64.b64decode(value[4:]).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return ""
    return value  # plain text typed in by hand


def human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------
def main():
    import configparser
    import subprocess
    import sys
    import tkinter as tk
    import webbrowser
    from pathlib import Path
    from tkinter import filedialog, messagebox, ttk
    from tkinter.scrolledtext import ScrolledText

    DEFAULT_BACKUP = os.path.join(os.getcwd(), "web_tree_backup")
    # Settings file, next to this program.
    INI_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web_crawler.ini")

    class App(tk.Tk):
        def __init__(self):
            super().__init__()
            self.title("Web Subdirectory Crawler - web_tree_backup")
            self.geometry("1000x720")
            self.minsize(760, 560)
            self.msgs = queue.Queue()
            self.worker = None
            self.crawler = None
            self.nodes = {}  # relative dir path -> tree item id
            self._build()
            self.after(100, self._poll)
            self.protocol("WM_DELETE_WINDOW", self._on_close)

        # ---------------------------------------------------------- layout
        def _build(self):
            frm = ttk.Frame(self, padding=10)
            frm.pack(fill="both", expand=True)
            frm.columnconfigure(1, weight=1)

            self.url = tk.StringVar()
            self.user = tk.StringVar()
            self.pw = tk.StringVar()
            self.out = tk.StringVar(value=DEFAULT_BACKUP)
            self.auth = tk.StringVar(value="auto")
            self.remember = tk.BooleanVar(value=True)
            self.depth = tk.IntVar(value=10)
            self.exts = tk.StringVar()
            self.save_html = tk.BooleanVar(value=True)
            self.cookie = tk.StringVar()
            self.verify = tk.BooleanVar(value=True)
            self.confirm = tk.BooleanVar(value=True)
            self.resume = tk.BooleanVar(value=True)
            self.browser_cookies = []  # login taken from a real web browser

            r = 0
            ttk.Label(frm, text="Web URL:").grid(row=r, column=0, sticky="w", pady=3)
            ttk.Entry(frm, textvariable=self.url).grid(row=r, column=1, columnspan=2, sticky="ew")
            r += 1
            ttk.Label(frm, text="User:").grid(row=r, column=0, sticky="w", pady=3)
            ttk.Entry(frm, textvariable=self.user).grid(row=r, column=1, columnspan=2, sticky="ew")
            r += 1
            ttk.Label(frm, text="Password:").grid(row=r, column=0, sticky="w", pady=3)
            ttk.Entry(frm, textvariable=self.pw, show="•").grid(row=r, column=1, sticky="ew")
            ttk.Checkbutton(frm, text="Remember", variable=self.remember).grid(
                row=r, column=2, padx=(5, 0), sticky="w")
            r += 1
            ttk.Label(frm, text="Backup folder:").grid(row=r, column=0, sticky="w", pady=3)
            ttk.Entry(frm, textvariable=self.out).grid(row=r, column=1, sticky="ew")
            ttk.Button(frm, text="Browse…", command=self._browse).grid(row=r, column=2, padx=(5, 0))
            r += 1

            opts = ttk.LabelFrame(frm, text="Options", padding=6)
            opts.grid(row=r, column=0, columnspan=3, sticky="ew", pady=6)
            ttk.Label(opts, text="Auth:").grid(row=0, column=0, sticky="w")
            ttk.Combobox(opts, textvariable=self.auth, values=("auto", "basic", "digest"),
                         width=8, state="readonly").grid(row=0, column=1, padx=(2, 12))
            ttk.Label(opts, text="Max depth:").grid(row=0, column=2, sticky="w")
            ttk.Spinbox(opts, from_=0, to=100, textvariable=self.depth,
                        width=5).grid(row=0, column=3, padx=(2, 12))
            ttk.Label(opts, text="Only extensions (e.g. pdf,zip):").grid(row=0, column=4, sticky="w")
            ttk.Entry(opts, textvariable=self.exts, width=16).grid(row=0, column=5, padx=2)
            ttk.Checkbutton(opts, text="Save HTML pages (.htm/.html)",
                            variable=self.save_html).grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))
            ttk.Label(opts, text="Cookie (optional, for sites with a login web page):").grid(
                row=2, column=0, columnspan=4, sticky="w", pady=(4, 0))
            ttk.Entry(opts, textvariable=self.cookie, show="•").grid(
                row=2, column=4, columnspan=2, sticky="ew", pady=(4, 0))
            ttk.Checkbutton(opts, text="Verify SSL certificate",
                            variable=self.verify).grid(row=1, column=3, columnspan=2, sticky="w", pady=(4, 0))
            ttk.Checkbutton(opts, text="Confirm start page before crawling",
                            variable=self.confirm).grid(row=1, column=5, sticky="w", pady=(4, 0))
            ttk.Checkbutton(opts, text="Resume: skip files already downloaded, continue "
                                       "interrupted downloads",
                            variable=self.resume).grid(row=3, column=0, columnspan=6,
                                                       sticky="w", pady=(4, 0))
            r += 1

            btns = ttk.Frame(frm)
            btns.grid(row=r, column=0, columnspan=3, sticky="ew")
            self.start_btn = ttk.Button(btns, text="Start crawl", command=self._start)
            self.start_btn.pack(side="left")
            self.check_btn = ttk.Button(btns, text="Check login", command=self._check)
            self.check_btn.pack(side="left", padx=(6, 0))
            self.browser_btn = ttk.Button(btns, text="Log in with browser…",
                                          command=self._browser_login)
            self.browser_btn.pack(side="left", padx=(6, 0))
            self.stop_btn = ttk.Button(btns, text="Stop", command=self._stop, state="disabled")
            self.stop_btn.pack(side="left", padx=6)
            ttk.Button(btns, text="Show backup tree", command=self._load_tree).pack(side="left")
            ttk.Button(btns, text="Open folder", command=self._open_folder).pack(side="left", padx=6)
            ttk.Button(btns, text="Save settings", command=self._save_ini).pack(side="left")
            r += 1
            self.status = ttk.Label(frm, text="Idle")
            self.status.grid(row=r, column=0, columnspan=3, sticky="w", pady=(4, 0))
            r += 1

            self.bar = ttk.Progressbar(frm, mode="indeterminate")
            self.bar.grid(row=r, column=0, columnspan=3, sticky="ew", pady=6)
            r += 1

            # Backup tree (top) and log (bottom), resizable.
            pane = ttk.PanedWindow(frm, orient="vertical")
            pane.grid(row=r, column=0, columnspan=3, sticky="nsew")
            frm.rowconfigure(r, weight=1)

            tree_box = ttk.LabelFrame(pane, text="web_tree_backup: paths and files", padding=4)
            tree_box.columnconfigure(0, weight=1)
            tree_box.rowconfigure(1, weight=1)
            self.root_lbl = ttk.Label(tree_box, text="", foreground="#555")
            self.root_lbl.grid(row=0, column=0, columnspan=2, sticky="w")
            self.tree = ttk.Treeview(tree_box, columns=("size", "path"), selectmode="browse")
            self.tree.heading("#0", text="Name")
            self.tree.heading("size", text="Size")
            self.tree.heading("path", text="Local path")
            self.tree.column("#0", width=260, stretch=False)
            self.tree.column("size", width=90, anchor="e", stretch=False)
            self.tree.column("path", width=500)
            ysb = ttk.Scrollbar(tree_box, orient="vertical", command=self.tree.yview)
            self.tree.configure(yscrollcommand=ysb.set)
            self.tree.grid(row=1, column=0, sticky="nsew")
            ysb.grid(row=1, column=1, sticky="ns")
            self.tree.bind("<<TreeviewSelect>>", self._on_select)
            self.tree.bind("<Double-1>", self._on_double)
            self.sel_lbl = ttk.Label(tree_box, text="Select an item to see its full path.")
            self.sel_lbl.grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))
            pane.add(tree_box, weight=3)

            log_box = ttk.LabelFrame(pane, text="Log", padding=4)
            self.log = ScrolledText(log_box, height=8, font=("Consolas", 9))
            self.log.pack(fill="both", expand=True)
            pane.add(log_box, weight=1)

            self._load_ini()
            self._reset_tree()
            self._load_tree()

        # ------------------------------------------------------ ini file
        def _load_ini(self):
            """Fill the form from web_crawler.ini (if it exists)."""
            cfg = configparser.ConfigParser(interpolation=None)
            if not cfg.read(INI_PATH, encoding="utf-8") or "login" not in cfg:
                return
            login = cfg["login"]
            self.url.set(login.get("url", ""))
            self.user.set(login.get("user", ""))
            self.pw.set(_decode_pw(login.get("password", "")))
            self.remember.set(login.getboolean("remember_password", True))
            opt = cfg["options"] if "options" in cfg else {}
            if opt:
                self.out.set(opt.get("backup_folder", DEFAULT_BACKUP) or DEFAULT_BACKUP)
                self.auth.set(opt.get("auth", "auto"))
                self.depth.set(opt.getint("max_depth", 10))
                self.exts.set(opt.get("extensions", ""))
                self.save_html.set(opt.getboolean("save_html", True))
                self.verify.set(opt.getboolean("verify_ssl", True))
                self.confirm.set(opt.getboolean("confirm_start_page", True))
                self.resume.set(opt.getboolean("resume", True))
            self.after(200, lambda: self.log.insert("end", f"Settings loaded from {INI_PATH}\n"))

        def _save_ini(self, quiet=False):
            """Write the form (URL, user, password, options) to web_crawler.ini."""
            cfg = configparser.ConfigParser(interpolation=None)
            remember = self.remember.get()
            try:
                depth = int(self.depth.get())
            except (tk.TclError, ValueError):
                depth = 10
            cfg["login"] = {
                "url": self.url.get().strip(),
                "user": self.user.get().strip(),
                "password": _encode_pw(self.pw.get()) if remember else "",
                "remember_password": str(remember).lower(),
            }
            cfg["options"] = {
                "backup_folder": self.out.get().strip(),
                "auth": self.auth.get(),
                "max_depth": str(depth),
                "extensions": self.exts.get().strip(),
                "save_html": str(self.save_html.get()).lower(),
                "verify_ssl": str(self.verify.get()).lower(),
                "confirm_start_page": str(self.confirm.get()).lower(),
                "resume": str(self.resume.get()).lower(),
            }
            try:
                # Create the file readable by the owner only (where supported).
                fd = os.open(INI_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write("; Web Subdirectory Crawler settings.\n"
                             "; The password is only base64-encoded, NOT encrypted:\n"
                             "; keep this file private.\n")
                    cfg.write(fh)
                if os.name == "posix":
                    os.chmod(INI_PATH, 0o600)
            except OSError as exc:
                if not quiet:
                    messagebox.showerror("Cannot save settings", str(exc))
                return
            if not quiet:
                self.log.insert("end", f"Settings saved to {INI_PATH}\n")
                self.log.see("end")

        # ---------------------------------------------------- backup tree
        def _backup_root(self):
            return os.path.abspath(self.out.get().strip() or DEFAULT_BACKUP)

        def _reset_tree(self):
            self.tree.delete(*self.tree.get_children())
            root = self._backup_root()
            self.nodes = {"": self.tree.insert(
                "", "end", text=os.path.basename(root) or root,
                values=("", root), open=True)}
            self.root_lbl["text"] = f"Root: {root}"

        def _dir_node(self, rel_dir):
            """Return (creating if needed) the tree item for a relative folder."""
            if rel_dir in self.nodes:
                return self.nodes[rel_dir]
            parent_rel, name = os.path.split(rel_dir)
            parent = self._dir_node(parent_rel)
            item = self.tree.insert(parent, "end", text=f"📁 {name}",
                                    values=("", os.path.join(self._backup_root(), rel_dir)),
                                    open=True)
            self.nodes[rel_dir] = item
            return item

        def _add_file(self, local_path, size, url=""):
            rel = os.path.relpath(os.path.abspath(local_path), self._backup_root())
            if rel.startswith(".."):
                return
            rel_dir, name = os.path.split(rel)
            parent = self._dir_node(rel_dir)
            ap = os.path.abspath(local_path)
            for child in self.tree.get_children(parent):  # update if re-downloaded
                if self.tree.set(child, "path") == ap:
                    self.tree.set(child, "size", human_size(size))
                    return
            item = self.tree.insert(parent, "end", text=f"📄 {name}",
                                    values=(human_size(size), ap))
            if url:
                self.tree.see(item)

        def _load_tree(self):
            """Scan the backup folder on disk and display every path and file."""
            self._reset_tree()
            root = self._backup_root()
            if not os.path.isdir(root):
                self.root_lbl["text"] = f"Root: {root}   (not created yet)"
                return
            count = total = 0
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames.sort()
                rel_dir = os.path.relpath(dirpath, root)
                self._dir_node("" if rel_dir == "." else rel_dir)
                for fn in sorted(filenames):
                    if is_internal_file(fn):
                        continue
                    fp = os.path.join(dirpath, fn)
                    try:
                        size = os.path.getsize(fp)
                    except OSError:
                        continue
                    self._add_file(fp, size)
                    count += 1
                    total += size
            self.root_lbl["text"] = f"Root: {root}   ({count} file(s), {human_size(total)})"

        def _on_select(self, _event):
            sel = self.tree.selection()
            if sel:
                self.sel_lbl["text"] = self.tree.set(sel[0], "path")

        def _on_double(self, _event):
            sel = self.tree.selection()
            if sel:
                path = self.tree.set(sel[0], "path")
                self._open_path(path if os.path.isdir(path) else os.path.dirname(path))

        def _open_folder(self):
            root = self._backup_root()
            if os.path.isdir(root):
                self._open_path(root)
            else:
                messagebox.showinfo("Not found", f"{root} does not exist yet.")

        @staticmethod
        def _open_path(path):
            try:
                if sys.platform.startswith("win"):
                    os.startfile(path)  # noqa: S606 (Windows only)
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", path])
                else:
                    subprocess.Popen(["xdg-open", path])
            except OSError as exc:
                messagebox.showerror("Cannot open", str(exc))

        # ---------------------------------------------------------- crawl
        def _browse(self):
            d = filedialog.askdirectory(initialdir=self.out.get() or os.getcwd())
            if d:
                self.out.set(d)
                self._load_tree()

        def _make_crawler(self):
            url = self.url.get().strip()
            if not url:
                messagebox.showerror("Missing URL", "Please enter the web URL.")
                return None
            if (not self.user.get().strip() or not self.pw.get()) \
                    and not self.cookie.get().strip() and not self.browser_cookies:
                if not messagebox.askyesno("No login",
                                           "User or password is empty. Continue without login?"):
                    return None
            exts = [e.strip() for e in self.exts.get().split(",") if e.strip()]
            try:
                return SubdirCrawler(
                    url, self._backup_root(),
                    username=self.user.get().strip(), password=self.pw.get(),
                    auth_type=self.auth.get(), max_depth=int(self.depth.get()),
                    save_html=self.save_html.get(), extensions=exts,
                    verify_ssl=self.verify.get(),
                    log=lambda m: self.msgs.put(("log", m)),
                    progress=lambda f, b, q: self.msgs.put(("prog", (f, b, q))),
                    on_file=lambda p, u, s: self.msgs.put(("file", (p, u, s))),
                    cookie=self.cookie.get(),
                    cookies=self.browser_cookies,
                    resume=self.resume.get(),
                )
            except (ValueError, tk.TclError) as exc:
                messagebox.showerror("Invalid input", str(exc))
                return None

        def _busy(self, busy, text=""):
            state = "disabled" if busy else "normal"
            for b in (self.start_btn, self.check_btn, self.browser_btn):
                b["state"] = state
            self.stop_btn["state"] = "normal" if busy else "disabled"
            if busy:
                self.bar.start(12)
            else:
                self.bar.stop()
            if text:
                self.status["text"] = text

        def _start(self):
            """Start crawl: first confirm the start page if that option is on."""
            if self.confirm.get():
                self._check(crawl=True)
                return
            self.crawler = self._make_crawler()
            if self.crawler:
                self._begin_crawl(None)

        def _check(self, crawl=False):
            """Log in and fetch the start page in the background, then confirm."""
            self.crawler = self._make_crawler()
            if not self.crawler:
                return
            self._save_ini(quiet=True)
            self._busy(True, "Checking login and start page…")
            crawler = self.crawler

            def work():
                try:
                    check = crawler.open_start()
                except Exception as exc:  # report anything unexpected
                    check = StartCheck(False, crawler.start_url, message=f"Error: {exc}")
                self.msgs.put(("check", (crawler, check, crawl)))
            threading.Thread(target=work, daemon=True).start()

        def _begin_crawl(self, check):
            self._save_ini(quiet=True)
            self._load_tree()  # show what is already in the backup
            self._busy(True, "Crawling…")
            crawler = self.crawler

            def work():
                try:
                    crawler.run(check)
                except Exception as exc:  # report anything unexpected
                    self.msgs.put(("log", f"[FATAL] {exc}"))
                self.msgs.put(("done", None))
            self.worker = threading.Thread(target=work, daemon=True)
            self.worker.start()

        # ------------------------------------------- start page confirmation
        def _show_check(self, crawler, check, crawl):
            self._busy(False, "Idle")
            self.msgs.put(("log", f"[CHECK] {'OK' if check.ok else 'PROBLEM'}: {check.message}"))
            win = tk.Toplevel(self)
            win.title("Confirm login and start page")
            win.transient(self)
            win.geometry("720x480")
            box = ttk.Frame(win, padding=12)
            box.pack(fill="both", expand=True)
            box.columnconfigure(1, weight=1)
            ok_color = "#2e7d32" if check.ok else "#c62828"
            tk.Label(box, text=("✔  Login OK - page found" if check.ok
                                else "✘  Problem - not ready to crawl"),
                     fg="white", bg=ok_color, font=("Arial", 13, "bold"),
                     anchor="w", padx=8, pady=6).grid(row=0, column=0, columnspan=2, sticky="ew")
            rows = [
                ("Message:", check.message),
                ("Page title:", check.title or "(no title)"),
                ("Address:", check.url),
                ("HTTP status:", str(check.status or "-")),
                ("Folder to back up:", crawler.prefix if check.ok else "-"),
                ("Links into folder:", str(len(check.links))),
            ]
            for i, (k, v) in enumerate(rows, start=1):
                ttk.Label(box, text=k, font=("Arial", 9, "bold")).grid(
                    row=i, column=0, sticky="nw", pady=2, padx=(0, 8))
                ttk.Label(box, text=v, wraplength=540, justify="left").grid(
                    row=i, column=1, sticky="w", pady=2)
            r = len(rows) + 1
            ttk.Label(box, text="Page text:", font=("Arial", 9, "bold")).grid(
                row=r, column=0, sticky="nw", padx=(0, 8))
            txt = ScrolledText(box, height=7, wrap="word", font=("Arial", 9))
            txt.insert("1.0", check.text_preview() or "(no text)")
            txt.configure(state="disabled")
            txt.grid(row=r, column=1, sticky="nsew")
            box.rowconfigure(r, weight=1)

            bar = ttk.Frame(box)
            bar.grid(row=r + 1, column=0, columnspan=2, sticky="ew", pady=(10, 0))

            def open_browser():
                path = write_preview(check, self.user.get().strip())
                webbrowser.open(Path(path).as_uri())

            def go():
                win.destroy()
                self.crawler = crawler
                self._begin_crawl(check)

            ttk.Button(bar, text="Open in web browser", command=open_browser).pack(side="left")
            ttk.Button(bar, text="Close", command=win.destroy).pack(side="right")
            go_btn = ttk.Button(bar, text="Correct page – start crawl", command=go)
            go_btn.pack(side="right", padx=6)
            if not check.ok:
                go_btn["state"] = "disabled"
            win.grab_set()

        # ------------------------------------------------- real web browser
        def _browser_login(self):
            """Open Edge/Chrome so the user can log in; then reuse its login."""
            url = self.url.get().strip()
            if not url.lower().startswith(("http://", "https://")):
                messagebox.showerror("Missing URL", "Please enter the web URL first.")
                return
            try:
                import playwright.sync_api  # noqa: F401
            except ImportError:
                messagebox.showinfo(
                    "Playwright needed",
                    "Logging in with a real web browser needs the Playwright package:\n\n"
                    "    pip install playwright\n\n"
                    "It uses Microsoft Edge or Google Chrome if installed. Otherwise also run:\n\n"
                    "    python -m playwright install chromium")
                return
            done = threading.Event()
            cancel = threading.Event()
            dlg = tk.Toplevel(self)
            dlg.title("Log in with web browser")
            dlg.transient(self)
            ttk.Label(dlg, padding=12, wraplength=420, justify="left", text=(
                "A browser window is opening.\n\n"
                "1. Log in there (this also works for company / Microsoft logins).\n"
                "2. Open the page you want to back up and check it is the right one.\n"
                "3. Click 'Use this page' below.")).pack()
            row = ttk.Frame(dlg, padding=(12, 0, 12, 12))
            row.pack(fill="x")
            ttk.Button(row, text="Use this page", command=lambda: (done.set(), dlg.destroy())
                       ).pack(side="right")
            ttk.Button(row, text="Cancel", command=lambda: (cancel.set(), done.set(),
                                                             dlg.destroy())).pack(side="right", padx=6)
            dlg.protocol("WM_DELETE_WINDOW", lambda: (cancel.set(), done.set(), dlg.destroy()))
            self.browser_dlg = dlg
            self._busy(True, "Waiting for browser login…")
            self.stop_btn["state"] = "disabled"

            def work():
                try:
                    result = browser_login(url, done, cancel, self.verify.get())
                except Exception as exc:
                    result = ("error", str(exc))
                self.msgs.put(("browser", result))
            threading.Thread(target=work, daemon=True).start()

        def _browser_result(self, result):
            if getattr(self, "browser_dlg", None) and self.browser_dlg.winfo_exists():
                self.browser_dlg.destroy()
            self._busy(False, "Idle")
            kind = result[0]
            if kind == "error":
                messagebox.showerror("Browser login failed", result[1])
                return
            if kind == "cancel":
                self.msgs.put(("log", "[BROWSER] Cancelled."))
                return
            _, page_url, cookies = result
            self.browser_cookies = cookies
            self.url.set(page_url)
            self.msgs.put(("log", f"[BROWSER] Using the browser login ({len(cookies)} cookies) "
                                  f"and page {page_url}"))
            self._check(crawl=False)  # confirm what the crawler now sees

        def _stop(self):
            if self.crawler:
                self.crawler.stop()
                self.status["text"] = "Stopping…"

        def _poll(self):
            try:
                while True:
                    kind, data = self.msgs.get_nowait()
                    if kind == "log":
                        self.log.insert("end", data + "\n")
                        self.log.see("end")
                    elif kind == "file":
                        path, url, size = data
                        self._add_file(path, size, url)
                    elif kind == "prog":
                        f, b, q = data
                        self.status["text"] = f"Files: {f}   Size: {human_size(b)}   Queued: {q}"
                    elif kind == "check":
                        self._show_check(*data)
                    elif kind == "browser":
                        self._browser_result(data)
                    elif kind == "done":
                        self._busy(False, self.status["text"])
                        self._load_tree()  # final, sorted view of the backup
            except queue.Empty:
                pass
            self.after(100, self._poll)

        def _on_close(self):
            self._save_ini(quiet=True)
            if self.crawler:
                self.crawler.stop()
            self.destroy()

    App().mainloop()


if __name__ == "__main__":
    main()
