#!/usr/bin/env python3
"""
Web Subdirectory Crawler + built-in web browser (one window)

Left side : crawl settings, backup tree (web_tree_backup) and log.
Right side: a real web browser (Chromium, from Qt WebEngine).

How to use
  1. Enter the Web URL (and User / Password) and click "Open in browser".
  2. Log in inside the browser. With "Auto-fill login" on, the user name and
     password are typed in for you.
  3. When the browser shows the page you want, the green bar says so.
     Click "Back up from this page".
  4. The crawler takes over the browser's login, fetches the same page and
     shows what it received next to what the browser shows. Confirm, and it
     downloads every file under that folder.

Requirements:  pip install PySide6 requests        (truststore: optional)
Run:           python web_crawler_browser.py
Settings are kept in web_crawler.ini next to this file (shared with
web_crawler_gui.py, the Tkinter version without a built-in browser).
"""

import configparser
import json
import os
import queue
import sys
import threading
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from web_crawler_gui import (  # noqa: E402  (crawler core lives there)
    StartCheck, SubdirCrawler, _decode_pw, _encode_pw, eclipse_topic_url, human_size,
    is_internal_file)

from PySide6.QtCore import Qt, QTimer, QUrl  # noqa: E402
from PySide6.QtGui import QDesktopServices  # noqa: E402
from PySide6.QtNetwork import QNetworkProxyFactory  # noqa: E402
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile  # noqa: E402
from PySide6.QtWebEngineWidgets import QWebEngineView  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QCheckBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMessageBox,
    QPlainTextEdit, QProgressBar, QPushButton, QSpinBox, QSplitter, QTabWidget,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

HERE = os.path.dirname(os.path.abspath(__file__))
INI_PATH = os.path.join(HERE, "web_crawler.ini")
DEFAULT_BACKUP = os.path.join(os.getcwd(), "web_tree_backup")

# Fills in a login form (also React-based ones such as Auth0) and submits it.
# Retries for a few seconds because login widgets are drawn after page load.
AUTOFILL_JS = r"""
(function (user, pass) {
  function setValue(el, v) {
    var d = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
    d.set.call(el, v);
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
  }
  function visible(el) { return el && el.offsetParent !== null; }
  var tries = 0;
  function attempt() {
    var pw = Array.from(document.querySelectorAll('input[type=password]')).filter(visible)[0];
    var us = Array.from(document.querySelectorAll(
      'input[type=email],input[name=email],input[name=username],input[name=user],' +
      'input[autocomplete=username],input[name=login],input[id*=user],input[id*=email]'))
      .filter(visible)[0];
    if (us && pw) {
      setValue(us, user); setValue(pw, pass);
      var btn = document.querySelector(
        'button.auth0-lock-submit,button[type=submit],input[type=submit],button[name=submit]');
      setTimeout(function () { if (btn) btn.click(); else pw.form && pw.form.submit(); }, 400);
      return;
    }
    if (++tries < 30) setTimeout(attempt, 500);
  }
  attempt();
})(%s, %s);
"""


class CrawlerWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Web Subdirectory Crawler - with web browser")
        self.resize(1500, 900)
        self.msgs = queue.Queue()
        self.crawler = None
        self.cookies = {}          # browser cookies: (domain, path, name) -> dict
        self.autofill_tries = 0
        self.nodes = {}

        split = QSplitter(Qt.Horizontal)
        split.addWidget(self._build_left())
        split.addWidget(self._build_browser())
        split.setSizes([520, 980])
        self.setCentralWidget(split)

        self._load_ini()
        self._load_tree()
        self.timer = QTimer(self, interval=100, timeout=self._poll)
        self.timer.start()

    # ------------------------------------------------------------ layout
    def _build_left(self):
        w = QWidget()
        lay = QVBoxLayout(w)

        form = QFormLayout()
        self.url = QLineEdit(placeholderText="https://example.com/files/")
        self.user = QLineEdit()
        self.pw = QLineEdit(echoMode=QLineEdit.Password)
        self.remember = QCheckBox("Remember", checked=True)
        pw_row = QHBoxLayout()
        pw_row.addWidget(self.pw)
        pw_row.addWidget(self.remember)
        self.out = QLineEdit(DEFAULT_BACKUP)
        browse = QPushButton("Browse…", clicked=self._browse)
        out_row = QHBoxLayout()
        out_row.addWidget(self.out)
        out_row.addWidget(browse)
        form.addRow("Web URL:", self.url)
        form.addRow("User:", self.user)
        form.addRow("Password:", pw_row)
        form.addRow("Backup folder:", out_row)
        lay.addLayout(form)

        opts = QGroupBox("Options")
        g = QGridLayout(opts)
        self.depth = QSpinBox(minimum=0, maximum=100, value=10)
        self.exts = QLineEdit(placeholderText="e.g. htm,pdf  (empty = all)")
        self.save_html = QCheckBox("Save HTML pages", checked=True)
        self.verify = QCheckBox("Verify SSL certificate", checked=True)
        self.autofill = QCheckBox("Auto-fill login in browser", checked=True)
        self.resume = QCheckBox("Resume: skip files already downloaded, continue interrupted "
                                "downloads", checked=True)
        g.addWidget(QLabel("Max depth:"), 0, 0)
        g.addWidget(self.depth, 0, 1)
        g.addWidget(QLabel("Only extensions:"), 0, 2)
        g.addWidget(self.exts, 0, 3)
        g.addWidget(self.save_html, 1, 0, 1, 2)
        g.addWidget(self.verify, 1, 2, 1, 2)
        g.addWidget(self.autofill, 2, 0, 1, 4)
        g.addWidget(self.resume, 3, 0, 1, 4)
        lay.addWidget(opts)

        row1 = QHBoxLayout()
        self.open_btn = QPushButton("1. Open in browser", clicked=self._open_in_browser)
        self.fill_btn = QPushButton("Auto-fill login", clicked=lambda: self._autofill(True))
        row1.addWidget(self.open_btn)
        row1.addWidget(self.fill_btn)
        lay.addLayout(row1)
        row2 = QHBoxLayout()
        self.backup_btn = QPushButton("2. Back up from this page", clicked=self._backup_from_page)
        self.backup_btn.setStyleSheet("font-weight: bold")
        self.stop_btn = QPushButton("Stop", clicked=self._stop, enabled=False)
        row2.addWidget(self.backup_btn)
        row2.addWidget(self.stop_btn)
        lay.addLayout(row2)
        row3 = QHBoxLayout()
        row3.addWidget(QPushButton("Show backup tree", clicked=self._load_tree))
        row3.addWidget(QPushButton("Open folder", clicked=self._open_folder))
        row3.addWidget(QPushButton("Save settings", clicked=lambda: self._save_ini(False)))
        lay.addLayout(row3)

        self.status = QLabel("Idle")
        self.bar = QProgressBar(maximum=0, visible=False)
        lay.addWidget(self.status)
        lay.addWidget(self.bar)

        tabs = QTabWidget()
        tree_w = QWidget()
        tl = QVBoxLayout(tree_w)
        tl.setContentsMargins(0, 0, 0, 0)
        self.root_lbl = QLabel()
        self.root_lbl.setWordWrap(True)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Name", "Size", "Local path"])
        self.tree.setColumnWidth(0, 220)
        self.tree.setColumnWidth(1, 70)
        self.tree.itemDoubleClicked.connect(self._tree_double)
        self.tree.currentItemChanged.connect(
            lambda it, _p: self.sel_lbl.setText(it.text(2) if it else ""))
        self.sel_lbl = QLabel("Double-click a file to view it in the browser.")
        self.sel_lbl.setWordWrap(True)
        tl.addWidget(self.root_lbl)
        tl.addWidget(self.tree)
        tl.addWidget(self.sel_lbl)
        tabs.addTab(tree_w, "web_tree_backup")
        self.log = QPlainTextEdit(readOnly=True)
        self.log.setStyleSheet("font-family: Consolas, monospace; font-size: 9pt")
        tabs.addTab(self.log, "Log")
        self.tabs = tabs
        lay.addWidget(tabs, 1)
        return w

    def _build_browser(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        nav = QHBoxLayout()
        self.addr = QLineEdit()
        self.addr.returnPressed.connect(lambda: self.view.setUrl(QUrl.fromUserInput(self.addr.text())))
        back = QPushButton("◀", maximumWidth=34)
        fwd = QPushButton("▶", maximumWidth=34)
        reload_ = QPushButton("⟳", maximumWidth=34)
        nav.addWidget(back)
        nav.addWidget(fwd)
        nav.addWidget(reload_)
        nav.addWidget(self.addr)
        lay.addLayout(nav)

        self.banner = QLabel("Enter the Web URL on the left and click '1. Open in browser'.")
        self.banner.setWordWrap(True)
        self._set_banner("info", self.banner.text())
        lay.addWidget(self.banner)

        # Private (in-memory) browser profile: nothing is stored on disk, and every
        # cookie the site sets during login is reported here, so the crawler can
        # take over exactly this login. Parented to the application so it
        # outlives the page.
        self.profile = QWebEngineProfile(QApplication.instance())
        store = self.profile.cookieStore()
        store.cookieAdded.connect(self._cookie_added)
        store.cookieRemoved.connect(self._cookie_removed)
        self.view = QWebEngineView()
        self.view.setPage(QWebEnginePage(self.profile, self.view))
        self.view.urlChanged.connect(lambda u: (self.addr.setText(u.toString()),
                                                self._update_banner()))
        self.load_ok = True
        self.view.loadStarted.connect(self._load_started)
        self.view.loadFinished.connect(self._page_loaded)
        self.view.titleChanged.connect(lambda _t: self._update_banner())
        back.clicked.connect(self.view.back)
        fwd.clicked.connect(self.view.forward)
        reload_.clicked.connect(self.view.reload)
        lay.addWidget(self.view, 1)
        return w

    # ------------------------------------------------------------ browser
    def _cookie_added(self, c):
        name = bytes(c.name()).decode("utf-8", "replace")
        domain = c.domain() or ""
        self.cookies[(domain, c.path(), name)] = {
            "name": name, "value": bytes(c.value()).decode("utf-8", "replace"),
            "domain": domain, "path": c.path() or "/"}

    def _cookie_removed(self, c):
        self.cookies.pop((c.domain() or "", c.path(), bytes(c.name()).decode("utf-8", "replace")),
                         None)

    def _open_in_browser(self):
        url = self.url.text().strip()
        if not url.lower().startswith(("http://", "https://")):
            QMessageBox.warning(self, "Missing URL", "Please enter a Web URL starting with https://")
            return
        self.autofill_tries = 0
        self._save_ini(True)
        self.view.setUrl(QUrl(url))

    def _load_started(self):
        self.load_ok = True
        self._set_banner("info", "Loading…")

    def _page_loaded(self, ok):
        self.load_ok = ok
        self._update_banner()
        if not ok:
            return
        # Is this a login page? Then (optionally) fill it in.
        self.view.page().runJavaScript(
            "!!document.querySelector('input[type=password]') || "
            "/auth0|login\\./i.test(location.host)",
            0, self._login_page_result)

    def _login_page_result(self, is_login):
        self._update_banner(login_page=bool(is_login))
        if is_login and self.autofill.isChecked() and self.autofill_tries < 2:
            self._autofill(False)

    def _autofill(self, manual):
        user, pw = self.user.text().strip(), self.pw.text()
        if not user or not pw:
            if manual:
                QMessageBox.information(self, "Auto-fill login",
                                        "Enter User and Password on the left first.")
            return
        self.autofill_tries += 1
        self.view.page().runJavaScript(AUTOFILL_JS % (json.dumps(user), json.dumps(pw)))
        self._log(f"[BROWSER] Filled in the login form for {user}.")

    def _page_url(self):
        """Address of the page shown, as a crawlable URL (Eclipse frames resolved)."""
        return eclipse_topic_url(self.view.url().toString())

    def _in_target(self, url):
        """True if `url` is in (or next to) the folder of the Web URL field."""
        target = urlparse(self.url.text().strip())
        u = urlparse(url)
        if not target.path or not u.scheme.startswith("http"):
            return False
        folder = target.path.rsplit("/", 1)[0]          # .../plugin.latest
        parent = folder.rsplit("/", 1)[0] + "/"         # .../topic/
        return u.path.startswith(parent)

    def _set_banner(self, kind, text):
        colors = {"ok": "#2e7d32", "login": "#ef6c00", "info": "#546e7a", "bad": "#c62828"}
        self.banner.setText(text)
        self.banner.setStyleSheet(f"background:{colors[kind]}; color:white; padding:6px; "
                                  "font-weight:bold; border-radius:3px")

    def _update_banner(self, login_page=None):
        url = self.view.url().toString()
        if not url:
            return
        title = self.view.title()
        if not self.load_ok:
            self._set_banner("bad", "✘ The page could not be loaded (network, proxy or "
                                    "address problem). Check the address and your connection.")
        elif login_page or "login." in urlparse(url).netloc:
            self._set_banner("login", "🔑 Login page - log in here"
                             + (" (auto-fill is on)" if self.autofill.isChecked() else "")
                             + ". The crawler will use this browser's login.")
        elif self._in_target(self._page_url()):
            self._set_banner("ok", f"✔ Logged in - this page can be backed up: {title}\n"
                                   "Click '2. Back up from this page' on the left.")
        else:
            self._set_banner("info", f"Page: {title}")

    # ------------------------------------------------------------- crawl
    def _make_crawler(self, start_url):
        exts = [e.strip() for e in self.exts.text().split(",") if e.strip()]
        return SubdirCrawler(
            start_url, self._backup_root(),
            username=self.user.text().strip(), password=self.pw.text(),
            auth_type="auto", max_depth=self.depth.value(),
            save_html=self.save_html.isChecked(), extensions=exts,
            verify_ssl=self.verify.isChecked(),
            log=lambda m: self.msgs.put(("log", m)),
            progress=lambda f, b, q: self.msgs.put(("prog", (f, b, q))),
            on_file=lambda p, u, s: self.msgs.put(("file", (p, u, s))),
            cookies=list(self.cookies.values()),
            resume=self.resume.isChecked())

    def _busy(self, busy, text):
        for b in (self.open_btn, self.backup_btn, self.fill_btn):
            b.setEnabled(not busy)
        self.stop_btn.setEnabled(busy)
        self.bar.setVisible(busy)
        self.status.setText(text)

    def _backup_from_page(self):
        start = self._page_url() if self.view.url().isValid() and \
            self.view.url().scheme().startswith("http") else self.url.text().strip()
        if not start.lower().startswith(("http://", "https://")):
            QMessageBox.warning(self, "No page", "Open the page in the browser first.")
            return
        shown = self.view.url().toString()
        if urlparse(shown).path.endswith("/index.jsp") and urlparse(shown).fragment:
            # Eclipse help viewer showing one topic or section: the crawler reads
            # the address as shown (#topic/...?cp=..., #nav/...).
            root_index = shown.split("#", 1)[0].split("?", 1)[0]
            frag = urlparse(shown).fragment
            part = (f"only this section of the table of contents ({frag})"
                    if frag.startswith("nav") else
                    f"only this book ({start.split('/topic/', 1)[-1].split('/', 1)[0]})")
            answer = QMessageBox.question(
                self, "Eclipse help site",
                "The browser shows a page inside an Eclipse help site.\n\n"
                f"Yes = back up the WHOLE help site (all books):\n{root_index}\n\n"
                f"No = back up {part}",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel)
            if answer == QMessageBox.Cancel:
                return
            start = root_index if answer == QMessageBox.Yes else shown
        if self.view.url().scheme().startswith("http") and not self.load_ok:
            if QMessageBox.question(
                    self, "Page not loaded",
                    "The browser could not load this page, so its login cannot be used.\n"
                    "Try anyway with the User and Password only?") != QMessageBox.Yes:
                return
        if self.url.text().strip() and not self._in_target(start):
            answer = QMessageBox.question(
                self, "Page outside the folder",
                f"The browser shows:\n{start}\n\nThis is outside the folder of the Web URL:\n"
                f"{self.url.text().strip()}\n\nYes = back up from the browser page anyway\n"
                "No = back up from the Web URL instead",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel)
            if answer == QMessageBox.Cancel:
                return
            if answer == QMessageBox.No:
                start = self.url.text().strip()
        self._busy(True, "Taking over the browser login…")
        QTimer.singleShot(300, lambda: self._start_check(start))

    def _start_check(self, start):
        try:
            crawler = self._make_crawler(start)
        except ValueError as exc:
            self._busy(False, "Idle")
            QMessageBox.warning(self, "Invalid input", str(exc))
            return
        self.crawler = crawler
        self._save_ini(True)
        self._busy(True, "Checking that the crawler sees the same page as the browser…")
        self.tabs.setCurrentIndex(1)
        self._log(f"[CHECK] Start page: {start}  (browser cookies: {len(self.cookies)})")

        def work():
            try:
                check = crawler.open_start()
            except Exception as exc:  # report anything unexpected
                check = StartCheck(False, start, message=f"Error: {exc}")
            self.msgs.put(("check", (crawler, check)))
        threading.Thread(target=work, daemon=True).start()

    def _confirm(self, crawler, check):
        """Show what the crawler received next to what the browser shows."""
        self._busy(False, "Idle")
        browser_title = self.view.title()
        same_title = bool(check.title) and check.title.strip() == browser_title.strip()
        same_addr = urlparse(check.url).path == urlparse(self._page_url()).path
        same = same_title or same_addr
        dlg = QDialog(self)
        dlg.setWindowTitle("Confirm login and start page")
        dlg.resize(760, 520)
        lay = QVBoxLayout(dlg)
        head = QLabel("✔  Login OK - page found" if check.ok else "✘  Problem - not ready")
        head.setStyleSheet(f"background:{'#2e7d32' if check.ok else '#c62828'}; color:white; "
                           "font-size:15px; font-weight:bold; padding:8px")
        lay.addWidget(head)
        form = QFormLayout()

        def val(text):
            lab = QLabel(text)
            lab.setWordWrap(True)
            lab.setTextInteractionFlags(Qt.TextSelectableByMouse)
            return lab
        form.addRow("Message:", val(check.message))
        form.addRow("Crawler received:", val(check.title or "(no title)"))
        form.addRow("Browser shows:", val(browser_title or "(no title)"))
        form.addRow("Same page?", val(
            "✔ Yes (same address)" if same_addr else "✔ Yes (same title)" if same else
            "Not sure: address and title differ - check the page text below"))
        form.addRow("Address:", val(check.url))
        form.addRow("Folder to back up:", val(crawler.prefix if check.ok else "-"))
        form.addRow("Links into folder:", val(str(len(check.links))))
        form.addRow("Save to:", val(self._backup_root()))
        lay.addLayout(form)
        txt = QPlainTextEdit(check.text_preview(1500) or "(no text)", readOnly=True)
        lay.addWidget(QLabel("Page text the crawler received:"))
        lay.addWidget(txt, 1)
        buttons = QDialogButtonBox()
        go = buttons.addButton("Correct page – start crawl", QDialogButtonBox.AcceptRole)
        buttons.addButton("Cancel", QDialogButtonBox.RejectRole)
        go.setEnabled(check.ok)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        lay.addWidget(buttons)
        self.confirm_dialog = dlg
        self._log(f"[CHECK] {'OK' if check.ok else 'PROBLEM'}: {check.message}")
        if dlg.exec() == QDialog.Accepted:
            self._begin_crawl(crawler, check)

    def _begin_crawl(self, crawler, check):
        self._load_tree()
        self._busy(True, "Crawling…")

        def work():
            try:
                crawler.run(check)
            except Exception as exc:  # report anything unexpected
                self.msgs.put(("log", f"[FATAL] {exc}"))
            self.msgs.put(("done", None))
        threading.Thread(target=work, daemon=True).start()

    def _stop(self):
        if self.crawler:
            self.crawler.stop()
            self.status.setText("Stopping…")

    def _poll(self):
        try:
            while True:
                kind, data = self.msgs.get_nowait()
                if kind == "log":
                    self._log(data)
                elif kind == "file":
                    self._add_file(data[0], data[2])
                elif kind == "prog":
                    f, b, q = data
                    self.status.setText(f"Files: {f}   Size: {human_size(b)}   Queued: {q}")
                elif kind == "check":
                    self._confirm(*data)
                elif kind == "done":
                    c = self.crawler
                    self._busy(False, f"Done: {c.files_saved} new file(s) "
                                      f"({human_size(c.bytes_saved)}), {c.files_skipped} already "
                                      f"downloaded, {c.files_resumed} resumed, {c.errors} error(s)"
                                      if c else "Done")
                    self._load_tree()
                    self.tabs.setCurrentIndex(0)
        except queue.Empty:
            pass

    def _log(self, text):
        self.log.appendPlainText(text)

    # ------------------------------------------------------- backup tree
    def _backup_root(self):
        return os.path.abspath(self.out.text().strip() or DEFAULT_BACKUP)

    def _reset_tree(self):
        self.tree.clear()
        root = self._backup_root()
        item = QTreeWidgetItem([os.path.basename(root) or root, "", root])
        self.tree.addTopLevelItem(item)
        item.setExpanded(True)
        self.nodes = {"": item}

    def _dir_node(self, rel_dir):
        if rel_dir in self.nodes:
            return self.nodes[rel_dir]
        parent_rel, name = os.path.split(rel_dir)
        parent = self._dir_node(parent_rel)
        item = QTreeWidgetItem(parent, [f"📁 {name}", "", os.path.join(self._backup_root(), rel_dir)])
        item.setExpanded(True)
        self.nodes[rel_dir] = item
        return item

    def _add_file(self, path, size):
        ap = os.path.abspath(path)
        rel = os.path.relpath(ap, self._backup_root())
        if rel.startswith(".."):
            return
        rel_dir, name = os.path.split(rel)
        parent = self._dir_node(rel_dir)
        for i in range(parent.childCount()):
            if parent.child(i).text(2) == ap:
                parent.child(i).setText(1, human_size(size))
                return
        item = QTreeWidgetItem(parent, [f"📄 {name}", human_size(size), ap])
        item.setTextAlignment(1, Qt.AlignRight)
        self.tree.scrollToItem(item)

    def _load_tree(self):
        self._reset_tree()
        root = self._backup_root()
        if not os.path.isdir(root):
            self.root_lbl.setText(f"Root: {root}  (not created yet)")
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
        self.root_lbl.setText(f"Root: {root}   ({count} file(s), {human_size(total)})")

    def _tree_double(self, item, _col):
        path = item.text(2)
        if os.path.isfile(path):
            self.view.setUrl(QUrl.fromLocalFile(path))   # view the backup copy
        elif os.path.isdir(path):
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def _open_folder(self):
        root = self._backup_root()
        if os.path.isdir(root):
            QDesktopServices.openUrl(QUrl.fromLocalFile(root))
        else:
            QMessageBox.information(self, "Not found", f"{root} does not exist yet.")

    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, "Backup folder", self._backup_root())
        if d:
            self.out.setText(d)
            self._load_tree()

    # ---------------------------------------------------------- ini file
    def _load_ini(self):
        cfg = configparser.ConfigParser(interpolation=None)
        if not cfg.read(INI_PATH, encoding="utf-8") or "login" not in cfg:
            return
        login = cfg["login"]
        self.url.setText(login.get("url", ""))
        self.user.setText(login.get("user", ""))
        self.pw.setText(_decode_pw(login.get("password", "")))
        self.remember.setChecked(login.getboolean("remember_password", True))
        if "options" in cfg:
            opt = cfg["options"]
            self.out.setText(opt.get("backup_folder", DEFAULT_BACKUP) or DEFAULT_BACKUP)
            self.depth.setValue(opt.getint("max_depth", 10))
            self.exts.setText(opt.get("extensions", ""))
            self.save_html.setChecked(opt.getboolean("save_html", True))
            self.verify.setChecked(opt.getboolean("verify_ssl", True))
            self.autofill.setChecked(opt.getboolean("auto_fill_login", True))
            self.resume.setChecked(opt.getboolean("resume", True))
        self._log(f"Settings loaded from {INI_PATH}")

    def _save_ini(self, quiet):
        cfg = configparser.ConfigParser(interpolation=None)
        cfg.read(INI_PATH, encoding="utf-8")  # keep keys used by the Tk version
        for sec in ("login", "options"):
            if sec not in cfg:
                cfg[sec] = {}
        remember = self.remember.isChecked()
        cfg["login"].update({
            "url": self.url.text().strip(), "user": self.user.text().strip(),
            "password": _encode_pw(self.pw.text()) if remember else "",
            "remember_password": str(remember).lower()})
        cfg["options"].update({
            "backup_folder": self.out.text().strip(), "max_depth": str(self.depth.value()),
            "extensions": self.exts.text().strip(),
            "save_html": str(self.save_html.isChecked()).lower(),
            "verify_ssl": str(self.verify.isChecked()).lower(),
            "auto_fill_login": str(self.autofill.isChecked()).lower(),
            "resume": str(self.resume.isChecked()).lower()})
        try:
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
                QMessageBox.warning(self, "Cannot save settings", str(exc))
            return
        if not quiet:
            self._log(f"Settings saved to {INI_PATH}")

    def closeEvent(self, event):
        self._save_ini(True)
        if self.crawler:
            self.crawler.stop()
        super().closeEvent(event)


def main():
    QNetworkProxyFactory.setUseSystemConfiguration(True)  # company proxy, like a browser
    app = QApplication(sys.argv)
    win = CrawlerWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
