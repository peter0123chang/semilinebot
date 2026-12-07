# Web Subdirectory Crawler (Python GUI)

Downloads every file under a website subdirectory, such as `https://example.com/files/reports/`. It needs a user name, a password and the web URL.

- Follows links in HTML pages and directory listings (Apache, nginx, IIS).
- Stays inside the starting subdirectory and skips links that point anywhere else.
- Saves files in the same folder layout they have on the server.
- Supports HTTP Basic or Digest login.
- Options: maximum link depth, a list of file extensions to keep, saving HTML pages (on by default), and checking the SSL certificate.
- The window stays usable while it runs. It shows a log, file counts and a Stop button.
- Files are saved to a `web_tree_backup` folder by default. You can choose another folder with Browse.
- A tree panel shows the backup's folders and files, with each item's size and full local path. It fills in live as files download.
  - **Show backup tree** re-reads the backup folder from disk.
  - Click an item to see its full path. Double-click to open its folder.
  - **Open folder** opens the backup folder in your file manager.

## Sites with a login web page

User and Password only work for HTTP Basic or Digest login, the browser's own pop-up box. Many sites use a sign-in web page instead. For those:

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
