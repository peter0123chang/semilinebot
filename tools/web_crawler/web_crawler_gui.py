#!/usr/bin/env python3
"""
Web Subdirectory Crawler (GUI)

Downloads every file found under a website subdirectory, e.g.
    https://example.com/files/reports/
It follows links in HTML pages (including Apache/nginx/IIS directory
listings) but never leaves the starting subdirectory, and recreates the
remote folder structure on disk.

Authentication: HTTP Basic, HTTP Digest, or none.

Requirements:  Python 3.8+, tkinter (bundled with most Python installs),
               requests  (pip install requests)
Run:           python web_crawler_gui.py
"""

import os
import queue
import re
import threading
import time
from collections import deque
from html.parser import HTMLParser
from urllib.parse import unquote, urldefrag, urljoin, urlparse

import requests
from requests.auth import HTTPBasicAuth, HTTPDigestAuth

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
CHUNK_SIZE = 64 * 1024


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


class SubdirCrawler:
    """
    Breadth-first crawler restricted to one URL prefix.

    `log`      - callable(str) for status messages
    `progress` - callable(downloaded_files, bytes, queued) for counters
    `on_file`  - callable(local_path, url, size) after each file is saved
    """

    def __init__(self, base_url, out_dir, username="", password="",
                 auth_type="basic", max_depth=10, save_html=True,
                 extensions=None, verify_ssl=True, delay=0.0,
                 log=print, progress=None, on_file=None, cookie=""):
        if not base_url.lower().startswith(("http://", "https://")):
            raise ValueError("URL must start with http:// or https://")
        # Make sure the base ends with '/' so it acts as a directory prefix.
        base_url = urldefrag(base_url)[0]
        if not base_url.endswith("/"):
            # https://host/dir  -> treat as directory https://host/dir/
            last = urlparse(base_url).path.rsplit("/", 1)[-1]
            if "." not in last:
                base_url += "/"
        self.start_url = base_url
        self.prefix = base_url if base_url.endswith("/") else base_url.rsplit("/", 1)[0] + "/"
        self.out_dir = out_dir
        self.max_depth = max_depth
        self.save_html = save_html
        self.extensions = {e.lower().lstrip(".") for e in (extensions or []) if e}
        self.delay = delay
        self.log = log
        self.progress = progress or (lambda *a: None)
        self.on_file = on_file or (lambda *a: None)
        self.stop_event = threading.Event()

        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self.session.verify = verify_ssl
        if cookie.strip():
            # Session cookie copied from a browser, for sites with a login web page.
            self.session.headers["Cookie"] = cookie.strip()
        if username:
            if auth_type == "digest":
                self.session.auth = HTTPDigestAuth(username, password)
            else:
                self.session.auth = HTTPBasicAuth(username, password)

        self.files_saved = 0
        self.bytes_saved = 0
        self.errors = 0

    # -- helpers -----------------------------------------------------------
    def stop(self):
        self.stop_event.set()

    def _normalize(self, link, page_url):
        if link.startswith(("mailto:", "javascript:", "tel:", "data:", "#")):
            return None
        url = urldefrag(urljoin(page_url, link))[0]
        # Skip directory-listing sort links such as "?C=N;O=D".
        parsed = urlparse(url)
        if parsed.query and re.fullmatch(r"C=[A-Z];O=[AD]", parsed.query):
            return None
        return url

    def _in_scope(self, url):
        return url.startswith(self.prefix) or url == self.prefix.rstrip("/")

    def _wanted_ext(self, url):
        if not self.extensions:
            return True
        name = urlparse(url).path.rsplit("/", 1)[-1]
        return "." in name and name.rsplit(".", 1)[-1].lower() in self.extensions

    def _local_path(self, url, is_html):
        rel = url[len(self.prefix):] if url.startswith(self.prefix) else ""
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

    def _save_stream(self, resp, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".part"
        size = 0
        with open(tmp, "wb") as fh:
            for chunk in resp.iter_content(CHUNK_SIZE):
                if self.stop_event.is_set():
                    break
                fh.write(chunk)
                size += len(chunk)
        if self.stop_event.is_set():
            os.remove(tmp)
            return 0
        os.replace(tmp, path)
        return size

    # -- main loop ---------------------------------------------------------
    def run(self):
        os.makedirs(self.out_dir, exist_ok=True)
        self.log(f"Start URL : {self.start_url}")
        self.log(f"Scope     : {self.prefix}")
        self.log(f"Saving to : {os.path.abspath(self.out_dir)}")

        todo = deque([(self.start_url, 0)])
        seen = {self.start_url}

        while todo and not self.stop_event.is_set():
            url, depth = todo.popleft()
            self.progress(self.files_saved, self.bytes_saved, len(todo))
            try:
                resp = self.session.get(url, stream=True, timeout=30)
            except requests.TooManyRedirects:
                self.errors += 1
                self.log(f"[ERROR] {url}: endless redirects.")
                if depth == 0:
                    self.log("[LOGIN?] Endless redirects on the start page usually mean the site "
                             "wants a login web page or a cookie. Log in with your browser and "
                             "paste its Cookie header into the Cookie field.")
                    break
                continue
            except requests.RequestException as exc:
                self.errors += 1
                self.log(f"[ERROR] {url}: {exc}")
                continue

            with resp:
                if resp.status_code == 401:
                    self.log("[AUTH] 401 Unauthorized - check user name / password / auth type.")
                    self.errors += 1
                    if depth == 0:
                        break
                    continue
                if resp.status_code >= 400:
                    self.errors += 1
                    self.log(f"[HTTP {resp.status_code}] {url}")
                    if depth == 0 and resp.status_code == 403:
                        self.log("[HINT] The server refused the start page (403). It may need a "
                                 "login web page (use the Cookie field) or block automated tools.")
                    continue

                final_url = resp.url
                if not self._in_scope(final_url):
                    self.log(f"[SKIP] redirected out of scope: {final_url}")
                    if depth == 0:
                        self.log("[LOGIN?] The start page redirected away from the folder, usually "
                                 "to a login page. This site likely uses a login web page, which "
                                 "User/Password (HTTP Basic/Digest) cannot fill in. Log in with "
                                 "your browser, copy its Cookie header into the Cookie field, "
                                 "and start again.")
                    continue

                ctype = resp.headers.get("Content-Type", "").lower()
                is_html = "text/html" in ctype or "application/xhtml" in ctype

                try:
                    if is_html:
                        body = resp.content
                        if depth == 0 and re.search(rb'type\s*=\s*["\']?password', body, re.I):
                            self.log("[LOGIN?] The start page contains a password box, so it is "
                                     "probably a login page, not the content. Log in with your "
                                     "browser and paste its Cookie header into the Cookie field.")
                        if depth < self.max_depth:
                            parser = LinkExtractor()
                            try:
                                parser.feed(body.decode(resp.encoding or "utf-8", "replace"))
                            except Exception as exc:  # malformed HTML
                                self.log(f"[WARN] parse error on {url}: {exc}")
                            for link in parser.links:
                                nxt = self._normalize(link, final_url)
                                if nxt and nxt not in seen and self._in_scope(nxt):
                                    seen.add(nxt)
                                    todo.append((nxt, depth + 1))
                        if self.save_html and self._wanted_ext(final_url):
                            path = self._local_path(final_url, True)
                            os.makedirs(os.path.dirname(path), exist_ok=True)
                            with open(path, "wb") as fh:
                                fh.write(body)
                            self.files_saved += 1
                            self.bytes_saved += len(body)
                            self.on_file(path, final_url, len(body))
                            self.log(f"[PAGE] {url}")
                        else:
                            self.log(f"[SCAN] {url}  (page not saved: 'Save HTML pages' is off "
                                     f"or its type is not in the extension list)")
                    else:
                        if not self._wanted_ext(final_url):
                            self.log(f"[SKIP] extension filter: {url}")
                            continue
                        path = self._local_path(final_url, False)
                        size = self._save_stream(resp, path)
                        if self.stop_event.is_set():
                            break
                        self.files_saved += 1
                        self.bytes_saved += size
                        self.on_file(path, final_url, size)
                        self.log(f"[FILE] {url}  ({human_size(size)})")
                except (OSError, ValueError, requests.RequestException) as exc:
                    self.errors += 1
                    self.log(f"[ERROR] {url}: {exc}")

            if self.delay:
                time.sleep(self.delay)

        self.progress(self.files_saved, self.bytes_saved, len(todo))
        if self.files_saved == 0 and not self.stop_event.is_set():
            self.log("[HINT] Nothing was saved. Check the messages above: a login page, "
                     "a 401/403 error, 'Save HTML pages' turned off, or an extension "
                     "list that matches no files (add htm,html for web pages).")
        status = "Stopped by user" if self.stop_event.is_set() else "Finished"
        self.log(f"{status}: {self.files_saved} file(s), "
                 f"{human_size(self.bytes_saved)}, {self.errors} error(s).")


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
    import subprocess
    import sys
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from tkinter.scrolledtext import ScrolledText

    DEFAULT_BACKUP = os.path.join(os.getcwd(), "web_tree_backup")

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
            self.auth = tk.StringVar(value="basic")
            self.depth = tk.IntVar(value=10)
            self.exts = tk.StringVar()
            self.save_html = tk.BooleanVar(value=True)
            self.cookie = tk.StringVar()
            self.verify = tk.BooleanVar(value=True)

            r = 0
            ttk.Label(frm, text="Web URL:").grid(row=r, column=0, sticky="w", pady=3)
            ttk.Entry(frm, textvariable=self.url).grid(row=r, column=1, columnspan=2, sticky="ew")
            r += 1
            ttk.Label(frm, text="User:").grid(row=r, column=0, sticky="w", pady=3)
            ttk.Entry(frm, textvariable=self.user).grid(row=r, column=1, columnspan=2, sticky="ew")
            r += 1
            ttk.Label(frm, text="Password:").grid(row=r, column=0, sticky="w", pady=3)
            ttk.Entry(frm, textvariable=self.pw, show="•").grid(row=r, column=1, columnspan=2, sticky="ew")
            r += 1
            ttk.Label(frm, text="Backup folder:").grid(row=r, column=0, sticky="w", pady=3)
            ttk.Entry(frm, textvariable=self.out).grid(row=r, column=1, sticky="ew")
            ttk.Button(frm, text="Browse…", command=self._browse).grid(row=r, column=2, padx=(5, 0))
            r += 1

            opts = ttk.LabelFrame(frm, text="Options", padding=6)
            opts.grid(row=r, column=0, columnspan=3, sticky="ew", pady=6)
            ttk.Label(opts, text="Auth:").grid(row=0, column=0, sticky="w")
            ttk.Combobox(opts, textvariable=self.auth, values=("basic", "digest"),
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
                            variable=self.verify).grid(row=1, column=3, columnspan=3, sticky="w", pady=(4, 0))
            r += 1

            btns = ttk.Frame(frm)
            btns.grid(row=r, column=0, columnspan=3, sticky="ew")
            self.start_btn = ttk.Button(btns, text="Start crawl", command=self._start)
            self.start_btn.pack(side="left")
            self.stop_btn = ttk.Button(btns, text="Stop", command=self._stop, state="disabled")
            self.stop_btn.pack(side="left", padx=6)
            ttk.Button(btns, text="Show backup tree", command=self._load_tree).pack(side="left")
            ttk.Button(btns, text="Open folder", command=self._open_folder).pack(side="left", padx=6)
            self.status = ttk.Label(btns, text="Idle")
            self.status.pack(side="right")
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

            self._reset_tree()
            self._load_tree()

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
                    if fn.endswith(".part"):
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

        def _start(self):
            url = self.url.get().strip()
            if not url:
                messagebox.showerror("Missing URL", "Please enter the web URL.")
                return
            if (not self.user.get().strip() or not self.pw.get()) and not self.cookie.get().strip():
                if not messagebox.askyesno("No login",
                                           "User or password is empty. Continue without login?"):
                    return
            exts = [e.strip() for e in self.exts.get().split(",") if e.strip()]
            try:
                self.crawler = SubdirCrawler(
                    url, self._backup_root(),
                    username=self.user.get().strip(), password=self.pw.get(),
                    auth_type=self.auth.get(), max_depth=int(self.depth.get()),
                    save_html=self.save_html.get(), extensions=exts,
                    verify_ssl=self.verify.get(),
                    log=lambda m: self.msgs.put(("log", m)),
                    progress=lambda f, b, q: self.msgs.put(("prog", (f, b, q))),
                    on_file=lambda p, u, s: self.msgs.put(("file", (p, u, s))),
                    cookie=self.cookie.get(),
                )
            except (ValueError, tk.TclError) as exc:
                messagebox.showerror("Invalid input", str(exc))
                return
            self._load_tree()  # show what is already in the backup
            self.start_btn["state"] = "disabled"
            self.stop_btn["state"] = "normal"
            self.bar.start(12)
            self.worker = threading.Thread(target=self._run, daemon=True)
            self.worker.start()

        def _run(self):
            try:
                self.crawler.run()
            except Exception as exc:  # report anything unexpected
                self.msgs.put(("log", f"[FATAL] {exc}"))
            self.msgs.put(("done", None))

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
                    elif kind == "done":
                        self.bar.stop()
                        self.start_btn["state"] = "normal"
                        self.stop_btn["state"] = "disabled"
                        self._load_tree()  # final, sorted view of the backup
            except queue.Empty:
                pass
            self.after(100, self._poll)

        def _on_close(self):
            if self.crawler:
                self.crawler.stop()
            self.destroy()

    App().mainloop()


if __name__ == "__main__":
    main()
