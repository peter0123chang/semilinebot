# Web Subdirectory Crawler (Python GUI)

There are two programs:

| Program | Window | Needs |
|---|---|---|
| `web_crawler_browser.py` | **Crawler and a built-in web browser in one window** (recommended) | `pip install PySide6 requests` |
| `web_crawler_gui.py` | Crawler only (Tkinter) | `pip install requests` |

Both share the same crawler and the same `web_crawler.ini`.

## web_crawler_browser.py: crawler and web browser in one window

The settings, the web_tree_backup tree and the log are on the left. A real web browser (Chromium) is on the right.

1. Enter **Web URL**, **User** and **Password**, then click **1. Open in browser**.
2. The browser opens the site. On a login page the bar turns orange. With **Auto-fill login** on, your user name and password are typed in and submitted for you. You can also log in by hand, which works for company or Microsoft logins with phone confirmation.
3. When the browser shows the page you want, the bar turns **green**: "✔ Logged in - this page can be backed up". A **red** bar means the page did not load (network, proxy or address problem).
4. Click **2. Back up from this page**. The crawler takes over the browser's login (its cookies) and fetches the same page. A window shows what the crawler received next to what the browser shows ("Same page? ✔ Yes"), with the folder to back up and the page text.
5. Click **Correct page – start crawl**. Files appear in the web_tree_backup tree. Double-click a file to view the backup copy in the browser.

You can browse to another topic first. In the Eclipse help viewer (`index.jsp#topic/...`), the topic shown is the one that gets backed up.

The browser keeps nothing on disk. Each time you start the program it logs in again, which auto-fill does for you.

Install: `pip install PySide6 requests truststore`. `truststore` is optional: it makes Python trust the same certificates as your browser, which fixes "certificate verify failed" on company networks.

---

## web_crawler_gui.py (Tkinter)

Downloads every file under a website subdirectory, such as `https://example.com/files/reports/`. It needs a user name, a password and the web URL.

- Follows links in HTML pages and directory listings (Apache, nginx, IIS).
- Stays inside the starting subdirectory and skips links that point anywhere else.
- Saves files in the same folder layout they have on the server.
- Logs in automatically (**Auth: auto**, the default):
  - It answers the browser's pop-up login (HTTP Basic or Digest).
  - It signs in on Auth0 login pages, such as `login.advantest.com`, and on plain HTML login forms.
- Follows a site that moves to another host name, such as `www.advantest.com` to `ai.advantest.com`.
- Follows a start page that only forwards to another folder, such as `...ui.latest/` to `...ui.7.10.11/`.
- Options: maximum link depth, a list of file extensions to keep, saving HTML pages (on by default), and checking the SSL certificate.
- The window stays usable while it runs. It shows a log, file counts and a Stop button.
- Files are saved to a `web_tree_backup` folder by default. You can choose another folder with Browse.
- A tree panel shows the backup's folders and files, with each item's size and full local path. It fills in live as files download.
  - **Show backup tree** re-reads the backup folder from disk.
  - Click an item to see its full path. Double-click to open its folder.
  - **Open folder** opens the backup folder in your file manager.

## Confirming the login and the start page

- **Check login** signs in and fetches the start page without downloading anything. A window then shows:
  - whether login worked (green ✔ or red ✘), with an explanation;
  - the page title, its final address, the HTTP status and the folder that will be backed up;
  - how many links lead into that folder, and the start of the page text.
- **Open in web browser** in that window shows the exact page the crawler received in your normal browser, with a banner at the top. Images and styles may be missing, because the site serves them only to a logged-in browser.
- Click **Correct page – start crawl** to start backing up. The crawl reuses the same login.
- With **Confirm start page before crawling** on (the default), **Start crawl** always shows this window first.
- **Log in with browser…** opens Microsoft Edge or Google Chrome. Log in there yourself (company or Microsoft logins work too), open the page you want, then click **Use this page**. The crawler takes over the browser's login and that page's address, then shows the confirmation window. An Eclipse help address such as `index.jsp?topic=/plugin/page.htm` is turned into the topic page automatically. This needs `pip install playwright`. If neither Edge nor Chrome is installed, also run `python -m playwright install chromium`.

### Advantest V93000 help

Start at the documentation page `.../com.verigy.itee.help.smartest.ui.latest/9561.htm`. The crawler follows it from `www` to `ai.advantest.com` and from `...ui.latest` to the current version folder, such as `...ui.7.10.11`.

`index.htm` on this site is **not a real page**:
- `...ui.latest/index.htm` only forwards to a site search.
- `...ui.7.10.11/index.htm` answers "Topic not found".

So it has nothing to back up, and the confirmation window says so.

## Eclipse help sites (`.../index.jsp`)

Many online manuals, such as `https://onlinetdc.advantest.com/t6k-r300_01/index.jsp` and the V93000 help, are **Eclipse help sites** (InfoCenter). Their `index.jsp` is a JavaScript program with almost no normal links, so a plain crawl of it finds nothing to download.

When the start page is such an `index.jsp`, the crawler detects it (`[INFO] Eclipse help site found` in the log):
- It reads the site's table of contents through the pages it offers for browsers without JavaScript: `nav/…` (HTML) and `advanced/tocfragment` (XML, opened book by book). These show as `[TOC]` in the log. They are read for links but not saved, and they don't use up "Max depth".
- It saves every topic page under `topic/<book>/…`, with its images, PDFs and other files.
- It turns topic links such as `index.jsp?topic=/x`, `nftopic/x` or `x.htm?cp=1_2` into the plain topic file, so each topic is downloaded once.
- It does not follow the help system's own pages (search, print, `basic/…`, other `.jsp` pages). They hold no content of their own, and following them could download the same pages endlessly.
- A topic link ending in `?cp=0_0_3` names its place in the table of contents. The crawler also reads `nav/0_0_3` for it, which lists that book's chapters. This is how it walks the whole tree: `nav/0` → `nav/0_0` → `nav/0_0_0` → ….
- A redirect to the help system's `page_not_found.html` counts as a missing page, not an error. Some servers send this redirect as plain `http://`; the crawler stays on `https://` for the same host.

You can start from any address the help viewer shows:

| Web URL | What is backed up |
|---|---|
| `.../index.jsp` or `.../index.jsp#nav` | the whole help site, all books |
| `.../index.jsp#nav/0_0` or `.../nav/0_0` | only that section of the table of contents, such as `OAI_T6KOS_x64` |
| `.../index.jsp#topic/oai_t6k_user_e/contents/pr01.htm?cp=0_0_0_1` | only that book (`topic/oai_t6k_user_e/`) |

Files are always saved as `topic/<book>/…` inside the backup folder, whichever address you start from, so several runs into the same folder fit together.

In the browser window, **Back up from this page** on a page inside the help viewer (`index.jsp#topic/…` or `index.jsp#nav/…`) asks whether to back up the **whole help site** (Yes) or **only that book or section** (No).

## Resume after a stop or crash

With **Resume** on (the default), you can stop the crawl, close the program or lose the connection, then start the crawl again later:

- **Completed files are not downloaded again.** The backup folder holds a hidden progress record, `.crawl_state.json`, listing every completed file and its size. On the next run these files are skipped (`[HAVE]` in the log). Saved pages are read from disk to follow their links, so the crawl still reaches files it had not downloaded yet.
- **Interrupted downloads continue.** A file that was cut off stays as `name.part`, with a small `name.part.json` note. The next run asks the server for only the missing bytes (`[RESUMED]`). If the connection breaks during a run, the file is retried later in the same run, up to twice. If the file changed on the server in the meantime (different ETag or date), the whole new file is downloaded instead.
- **Files from before the progress record existed** (or if it was deleted) are skipped when the server reports the same size as the local copy (`[HAVE] ... (same size on disk)`).
- Some servers can't send only part of a file. The Advantest help server is one: it builds its PDFs and zip files on the fly. A half-finished file then starts over (`[RESTART]` in the log), but completed files are still skipped.
- Turn **Resume** off to download everything again.

The progress record and `.part` files are hidden in the web_tree_backup tree.

## Saved settings: web_crawler.ini

The URL, user, password and options are saved to `web_crawler.ini`, next to the program. This happens when you click **Start crawl** or **Save settings**, or close the window. They load again the next time you start it.

- Turn off **Remember** to keep the password out of the file.
- The password is only base64-encoded, **not encrypted**. Keep the file private. On Linux and macOS it is made readable by you only.
- `web_crawler.ini.example` shows the format. `web_crawler.ini` is in `.gitignore`, so it is never committed.

## Sites that need a browser login

Automatic sign-in can't get past company single sign-on with phone confirmation, such as Microsoft accounts for `@advantest.com` emails. It also fails on pages with a CAPTCHA. For those:

1. Log in to the site in your browser.
2. Open the developer tools (F12), go to **Network**, and reload the page.
3. Click the page's request, find the **Cookie** request header, and copy its value.
4. Paste it into the **Cookie** field and start the crawl.

The log shows a `[LOGIN?]` message when the start page redirects to a login page or contains a password box.

## Install and run

```bash
pip install -r requirements.txt
python web_crawler_gui.py
```

Tkinter comes with most Python installs. On Debian or Ubuntu, install it with `sudo apt install python3-tk`.

## Using the crawler in code

```python
from web_crawler_gui import SubdirCrawler
SubdirCrawler("https://example.com/files/", "downloads",
              username="user", password="secret").run()
```
