# Web Subdirectory Crawler (Python GUI)

Downloads every file under a website subdirectory, such as `https://example.com/files/reports/`. It needs a user name, a password and the web URL.

- Follows links in HTML pages and directory listings (Apache, nginx, IIS).
- Stays inside the starting subdirectory and skips links that point anywhere else.
- Saves files in the same folder layout they have on the server.
- Supports HTTP Basic or Digest login.
- Options: maximum link depth, a list of file extensions to keep, saving the HTML pages too, and checking the SSL certificate.
- The window stays usable while it runs. It shows a log, file counts and a Stop button.
- Files are saved to a `web_tree_backup` folder by default. You can choose another folder with Browse.
- A tree panel shows the backup's folders and files, with each item's size and full local path. It fills in live as files download.
  - **Show backup tree** re-reads the backup folder from disk.
  - Click an item to see its full path. Double-click to open its folder.
  - **Open folder** opens the backup folder in your file manager.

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
