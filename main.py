"""
My Library v2 - wooden-shelf library + book reader. Pure Python (Flet + SQLite + PyMuPDF).

Run on computer :  pip install -r requirements.txt && flet run main.py
Build Android   :  flet build apk

What's new in v2
  * Pages always FIT the screen (any phone / tablet / desktop, portrait or landscape).
  * Zoom range = fit-to-screen (100%) ... 250% (no extra zoom). Text books reflow when zoomed.
  * Settings panel slides in from the LEFT (menu button in library and reader).
  * Add / delete your own categories (shelves).
  * Single-page mode turns exactly ONE page; two-page mode turns a spread.
  * Tap left/right edge = turn page, tap centre = show/hide toolbars (like ReadEra).
  * Stability: DB lock, error guard on every handler (errors go to app.log), debounced resize,
    missing/encrypted/corrupt file handling, bounded caches.
"""
import os
import re
import time
import base64
import shutil
import sqlite3
import zipfile
import functools
import posixpath
import threading
import traceback
from html.parser import HTMLParser
from urllib.parse import unquote
import xml.etree.ElementTree as ET

import flet as ft

# This app targets Flet 0.28.x. Flet 1.x renamed/removed many APIs (ft.app, page.open, FilePicker...).
try:
    from importlib.metadata import version as _pkg_version
    _FLET_VER = _pkg_version("flet")
    if int(_FLET_VER.split(".")[0]) >= 1:
        raise SystemExit(
            f"\nThis app needs Flet 0.28.3 but Flet {_FLET_VER} is installed.\n"
            "Fix (Windows):\n"
            "  py -3.12 -m venv venv\n"
            "  venv\\Scripts\\activate\n"
            "  pip install -r requirements.txt\n"
            "  flet run main.py\n")
except SystemExit:
    raise
except Exception:
    pass

try:
    import pymupdf as fitz  # PyMuPDF (new name)
except Exception:
    try:
        import fitz  # PyMuPDF (old name)
    except Exception:  # TXT / EPUB / demo books still work
        fitz = None

# ----------------------------------------------------------------------------
# Paths + constants
# ----------------------------------------------------------------------------
APP_DIR = os.getenv("FLET_APP_STORAGE_DATA") or os.path.join(os.path.expanduser("~"), ".my_library_app")
BOOKS_DIR = os.path.join(APP_DIR, "books")
COVERS_DIR = os.path.join(APP_DIR, "covers")
DB_PATH = os.path.join(APP_DIR, "library.db")
LOG_PATH = os.path.join(APP_DIR, "app.log")
for _d in (APP_DIR, BOOKS_DIR, COVERS_DIR):
    os.makedirs(_d, exist_ok=True)

GOLD, CREAM = "#E8B64C", "#FFF3D6"
WOOD_DARK, WOOD_MID, WOOD_LIGHT = "#2B170A", "#4A2A14", "#7A4A25"
PANEL_BG = "#24150A"

DEFAULT_SHELVES = ["Self-Help", "Psychology", "Business", "Fiction", "Communication", "My Writings"]
BASE_FILTERS = ["All Books", "Currently Reading", "Finished", "Favorites", "Want To Read"]
PALETTE = [("#7A1F2B", "#C0392B"), ("#1D3557", "#457B9D"), ("#2D6A4F", "#52B788"),
           ("#5A189A", "#9D4EDD"), ("#9C4A1A", "#E08E45"), ("#264653", "#2A9D8F")]
THEMES = {"Day": ("#FBF8F1", "#2B2118"), "Night": ("#17130F", "#D9CFBF"), "Sepia": ("#F1E4C8", "#4A3721")}
FONT_PX = {"Small": 14, "Medium": 17, "Large": 21}
DEFAULTS = {"theme": "Day", "font": "Medium", "brightness": "1.0",
            "pages": "auto", "orient": "Auto", "mode": "swipe"}
ZOOM_MIN, ZOOM_MAX, ZOOM_STEP = 1.0, 2.5, 0.25   # 1.0 = fit to screen
MAX_TXT_BYTES = 30 * 1024 * 1024


def log_error(ex):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + "".join(traceback.format_exception(ex)) + "\n")
    except Exception:
        pass


def safe(fn):
    """Event-handler guard: never let one bad tap crash the app."""
    @functools.wraps(fn)
    def wrapper(self, *a, **k):
        try:
            return fn(self, *a, **k)
        except Exception as ex:
            log_error(ex)
            try:
                getattr(self, "app", self).snack("Something went wrong - please try again.")
            except Exception:
                pass
    return wrapper


# ----------------------------------------------------------------------------
# SQLite (one lock, short-lived connections)
# ----------------------------------------------------------------------------
_LOCK = threading.RLock()


def rows(sql, args=()):
    with _LOCK:
        con = sqlite3.connect(DB_PATH, timeout=10)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql, args).fetchall()]
        finally:
            con.close()


def exe(sql, args=()):
    with _LOCK:
        con = sqlite3.connect(DB_PATH, timeout=10)
        try:
            cur = con.execute(sql, args)
            con.commit()
            return cur.lastrowid
        finally:
            con.close()


def get_setting(key, default=None):
    r = rows("SELECT value FROM settings WHERE key=?", (key,))
    return r[0]["value"] if r else default


def set_setting(key, value):
    exe("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, str(value)))


def get_shelves():
    return [r["name"] for r in rows("SELECT name FROM shelves ORDER BY pos, rowid")]


def add_shelf(name):
    name = re.sub(r"\s+", " ", (name or "").strip())[:28]
    if not name or name.lower() in ("favorites", "all books"):
        return None
    for s in get_shelves():
        if s.lower() == name.lower():
            return s
    exe("INSERT INTO shelves(name,pos) VALUES(?,?)", (name, len(get_shelves()) + 1))
    return name


def init_db():
    exe("""CREATE TABLE IF NOT EXISTS books(
        id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, author TEXT, file_path TEXT,
        cover_path TEXT, shelf TEXT, progress REAL DEFAULT 0, last_page INTEGER DEFAULT 0,
        total_pages INTEGER DEFAULT 0, status TEXT DEFAULT 'want', favorite INTEGER DEFAULT 0,
        c1 TEXT, c2 TEXT, added REAL)""")
    exe("""CREATE TABLE IF NOT EXISTS notes(
        id INTEGER PRIMARY KEY AUTOINCREMENT, book_id INTEGER, page INTEGER,
        kind TEXT, text TEXT, created REAL)""")
    exe("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")
    exe("CREATE TABLE IF NOT EXISTS shelves(name TEXT PRIMARY KEY, pos INTEGER DEFAULT 0)")
    if not get_shelves():
        for i, s in enumerate(DEFAULT_SHELVES):
            exe("INSERT OR IGNORE INTO shelves(name,pos) VALUES(?,?)", (s, i))
    for r in rows("SELECT DISTINCT shelf FROM books WHERE shelf IS NOT NULL"):
        add_shelf(r["shelf"])
    if get_setting("seeded") is None:
        for key, t, a, shelf, c1, c2, *_ in DEMO:
            exe("""INSERT INTO books(title,author,file_path,cover_path,shelf,status,c1,c2,added)
                   VALUES(?,?,?,?,?,?,?,?,?)""", (t, a, "demo:" + key, None, shelf, "want", c1, c2, time.time()))
        set_setting("seeded", "1")


def insert_book(title, author, path, cover, shelf, total):
    c1, c2 = PALETTE[len(rows("SELECT id FROM books")) % len(PALETTE)]
    return exe("""INSERT INTO books(title,author,file_path,cover_path,shelf,total_pages,status,c1,c2,added)
                  VALUES(?,?,?,?,?,?,?,?,?,?)""",
               (title, author, path, cover, shelf, total, "want", c1, c2, time.time()))


# ----------------------------------------------------------------------------
# Demo books (short original placeholder notes - NOT the books' real text)
# ----------------------------------------------------------------------------
DEMO = [
    ("scc", "Speak With Confidence", "Anurag Raut", "Communication", "#7A1F2B", "#C0392B",
     "Demo placeholder for your own book. Add the real PDF, EPUB or TXT with the + Add Book button.",
     ["Open with one clear sentence.", "Slow down - let pauses do the work.",
      "Use one point, one reason, one example.", "Practise in small, safe settings first."]),
    ("mind", "Can You Trust Your Mind?", "Anurag Raut", "Psychology", "#1D3557", "#457B9D",
     "Demo placeholder for your own book. Add your real file with + Add Book.",
     ["Memory rebuilds the past each time it is recalled.", "First impressions are shaped by bias.",
      "Feeling certain is not the same as being right.", "Look for evidence that could prove you wrong."]),
    ("atomic", "Atomic Habits", "James Clear", "Self-Help", "#F4A300", "#E85D04",
     "Short original notes on the book's themes. Add your own copy to read the full text.",
     ["Tiny changes compound over time.", "Make the cue obvious, the habit attractive, easy and satisfying.",
      "Build habits around the person you want to become."]),
    ("now", "The Power of Now", "Eckhart Tolle", "Self-Help", "#2A9D8F", "#264653",
     "Short original notes on the book's themes. Add your own copy to read the full text.",
     ["Attention rests in the present moment.", "You can observe thoughts without becoming them.",
      "Worry lives in the future, regret in the past."]),
    ("rdpd", "Rich Dad Poor Dad", "Robert T. Kiyosaki", "Business", "#2D6A4F", "#1B4332",
     "Short original notes on the book's themes. Add your own copy to read the full text.",
     ["Financial education matters as much as schooling.", "Assets put money in your pocket; liabilities take it out.",
      "Let your money work for you."]),
    ("tagr", "Think and Grow Rich", "Napoleon Hill", "Business", "#3D2C8D", "#916BBF",
     "Short original notes on the book's themes. Add your own copy to read the full text.",
     ["Start with a definite purpose.", "Persistence outlasts talent that quits.",
      "Surround yourself with people who sharpen you."]),
]

GUIDE = ("Swipe left/right, or tap the left/right edge of the page, to turn pages.\n\n"
         "Tap the centre of the page to show or hide the toolbars.\n\n"
         "Pinch, use the + / - buttons, or double-tap to zoom. 100% always fits the whole page on your screen; "
         "the maximum is 250%.\n\n"
         "Use the slider, the Go box or Chapters to jump anywhere. Open the menu (top corner) for settings "
         "and to add your own categories.")


def demo_chapters(key):
    for k, t, a, s, c1, c2, about, ideas in DEMO:
        if k == key:
            return [("About", f"{t}\nby {a}\n\n{about}"),
                    ("Key ideas", "Key ideas (sample notes)\n\n" + "\n\n".join(f"{i + 1}. {x}" for i, x in enumerate(ideas))),
                    ("Using the reader", "Using the reader\n\n" + GUIDE)]
    return [("Empty", "")]


# ----------------------------------------------------------------------------
# Book sources: PDF / EPUB / TXT / demo
# ----------------------------------------------------------------------------
class _Html(HTMLParser):
    BLOCK = {"p", "div", "br", "h1", "h2", "h3", "h4", "li", "tr", "section"}

    def __init__(self):
        super().__init__()
        self.out, self.skip, self.title, self._h = [], 0, None, False

    def handle_starttag(self, t, a):
        if t in ("script", "style"):
            self.skip += 1
        if t in self.BLOCK:
            self.out.append("\n\n")
        if t in ("h1", "h2", "h3") and self.title is None:
            self._h = True

    def handle_endtag(self, t):
        if t in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        if t in self.BLOCK:
            self.out.append("\n\n")
        if t in ("h1", "h2", "h3"):
            self._h = False

    def handle_data(self, d):
        if self.skip:
            return
        d = re.sub(r"\s+", " ", d)
        self.out.append(d)
        if self._h and d.strip() and not self.title:
            self.title = d.strip()


def html_to_text(html):
    p = _Html()
    p.feed(html)
    return p.title, "".join(p.out)


def read_epub(path):
    z = zipfile.ZipFile(path)
    local = lambda e: e.tag.split("}")[-1]
    cont = ET.fromstring(z.read("META-INF/container.xml"))
    rootfile = next(e for e in cont.iter() if local(e) == "rootfile").get("full-path")
    opf = ET.fromstring(z.read(rootfile))
    base = posixpath.dirname(rootfile)
    manifest, spine = {}, []
    for e in opf.iter():
        if local(e) == "item":
            manifest[e.get("id")] = e.get("href")
        elif local(e) == "itemref":
            spine.append(e.get("idref"))
    chapters = []
    for n, idref in enumerate(spine, 1):
        href = manifest.get(idref)
        if not href:
            continue
        full = posixpath.normpath(posixpath.join(base, unquote(href)))
        try:
            title, text = html_to_text(z.read(full).decode("utf-8", "replace"))
        except Exception:
            continue
        if len(text.strip()) > 40:
            chapters.append((title or f"Section {n}", text))
    return chapters or [("Empty", "This EPUB has no readable text.")]


def split_long(p, size):
    out = []
    while len(p) > size:
        cut = p.rfind(" ", 0, size)
        if cut <= 0:
            cut = size
        out.append(p[:cut])
        p = p[cut:].lstrip()
    out.append(p)
    return out


def paginate(chapters, size):
    pages, marks = [], []
    for title, text in chapters:
        marks.append((title, len(pages)))
        pieces = []
        for para in [x.strip() for x in re.split(r"\n\s*\n", text) if x.strip()]:
            pieces += split_long(para, size)
        buf = ""
        for piece in pieces:
            if buf and len(buf) + len(piece) + 2 > size:
                pages.append(buf)
                buf = ""
            buf = (buf + "\n\n" + piece) if buf else piece
        if buf:
            pages.append(buf)
    return pages or ["(empty)"], marks


def fit_chars(pw, ph, size):
    """How many characters fit on one page of pw x ph pixels at font size `size`."""
    tw, th = max(120.0, pw - 36), max(120.0, ph - 62)
    cpl = max(8.0, tw / (size * 0.52))
    lines = max(4.0, th / (size * 1.5))
    return max(250, int(cpl * lines * 0.75))


class Source:
    def __init__(self, book):
        self.kind, self.doc, self.pages, self.chapters = "text", None, [], []
        self.cache, self.sizes, self.chap = {}, {}, []
        path = book.get("file_path") or ""
        try:
            if path.startswith("demo:"):
                self.chap = demo_chapters(path[5:])
            elif not os.path.exists(path):
                raise FileNotFoundError("The book file is missing from this device.")
            elif path.lower().endswith(".pdf"):
                if fitz is None:
                    raise RuntimeError("PyMuPDF is not available, so PDFs cannot be opened.")
                self.doc = fitz.open(path)
                if self.doc.needs_pass:
                    raise RuntimeError("This PDF is password protected.")
                if self.doc.page_count < 1:
                    raise RuntimeError("This PDF has no pages.")
                self.kind = "pdf"
            elif path.lower().endswith(".epub"):
                self.chap = read_epub(path)
            else:
                with open(path, "rb") as f:
                    raw = f.read(MAX_TXT_BYTES)
                try:
                    txt = raw.decode("utf-8")
                except UnicodeDecodeError:
                    txt = raw.decode("latin-1")
                self.chap = [("Start", txt)]
        except Exception as ex:
            log_error(ex)
            self.kind, self.doc = "text", None
            self.chap = [("Error", f"Could not open this book.\n\n{ex}")]
        if self.kind == "pdf":
            n = self.doc.page_count
            try:
                self.chapters = [(t, max(0, p - 1)) for _, t, p in self.doc.get_toc() if p > 0]
            except Exception:
                self.chapters = []
            if not self.chapters:
                self.chapters = [(f"Pages {a + 1}-{min(a + 10, n)}", a) for a in range(0, n, 10)]

    def repaginate(self, size):
        if self.kind == "pdf":
            return
        self.pages, marks = paginate(self.chap, size)
        self.chapters = marks
        if len(marks) == 1 and len(self.pages) > 12:
            n = len(self.pages)
            self.chapters = [(f"Pages {a + 1}-{min(a + 10, n)}", a) for a in range(0, n, 10)]

    @property
    def total(self):
        return self.doc.page_count if self.kind == "pdf" else len(self.pages)

    def page_size(self, i):
        if i not in self.sizes:
            r = self.doc[i].rect
            self.sizes[i] = (max(1.0, r.width), max(1.0, r.height))
        return self.sizes[i]

    def render_pdf(self, i, target_px, theme, hls):
        pg = self.doc[i]
        scale = max(0.3, min(target_px, 2600) / pg.rect.width)
        key = (i, round(scale, 2), theme, tuple(hls))
        if key in self.cache:
            return self.cache[key]
        added = []
        for h in hls:
            try:
                for r in pg.search_for(h):
                    added.append(pg.add_highlight_annot(r))
            except Exception:
                pass
        pix = pg.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
        for a in added:
            try:
                pg.delete_annot(a)
            except Exception:
                pass
        if theme == "Night":
            pix.invert_irect(pix.irect)
        b64 = base64.b64encode(pix.tobytes("png")).decode()
        if len(self.cache) > 8:
            self.cache.pop(next(iter(self.cache)))
        self.cache[key] = b64
        return b64

    def close(self):
        try:
            if self.doc:
                self.doc.close()
        except Exception:
            pass


def hl_spans(text, hls):
    marks = sorted((text.find(h), text.find(h) + len(h)) for h in hls if h and h in text)
    spans, pos = [], 0
    for a, b in marks:
        if a < pos:
            continue
        spans.append(ft.TextSpan(text[pos:a]))
        spans.append(ft.TextSpan(text[a:b], ft.TextStyle(bgcolor="#FFE066", color="#000000")))
        pos = b
    spans.append(ft.TextSpan(text[pos:]))
    return spans


def wood_gradient(a="#6B3E1E", b="#3A1F0E"):
    return ft.LinearGradient(begin=ft.alignment.top_center, end=ft.alignment.bottom_center, colors=[a, b])


# ----------------------------------------------------------------------------
# Reader
# ----------------------------------------------------------------------------
class Reader:
    def __init__(self, app, book):
        self.app, self.p, self.book = app, app.page, dict(book)
        self.src = Source(book)
        self.zoom, self.busy, self.last_turn = 1.0, False, 0.0
        self.g_active, self.g_base, self.g_scale, self.g0, self.g1, self.tap_x = False, 1.0, 1.0, None, None, None
        self.land = (self.p.width or 400) > (self.p.height or 800)
        self.bars = not self.land
        self.lv = None
        self.src.repaginate(self.chars())
        self.total = max(1, self.src.total)
        last, saved_total = int(book.get("last_page") or 0), int(book.get("total_pages") or 0)
        if self.src.kind != "pdf" and saved_total > 0:
            last = int(last / saved_total * self.total)
        self.cur = max(0, min(last, self.total - 1))
        self.build()

    # ---- helpers -----------------------------------------------------------
    @property
    def cfg(self):
        return self.app.cfg

    def colors(self):
        return THEMES.get(self.cfg["theme"], THEMES["Day"])

    def two(self):
        pref = self.cfg["pages"]
        if pref in ("1", "2"):
            return pref == "2"
        o = self.cfg["orient"]
        if o == "Landscape":
            return True
        if o == "Portrait":
            return False
        return (self.p.width or 400) > (self.p.height or 800)

    def spread(self):
        return self.two() and self.cfg["mode"] == "swipe"

    def view_w(self):
        return max(200.0, (self.p.width or 400) - 16)

    def avail(self):
        """Size of ONE page slot so that a whole page fits the screen."""
        w = self.view_w()
        h = max(160.0, (self.p.height or 800) - (250 if self.bars else 46))
        return ((w - 10) / 2 if self.spread() else w), h

    def font_px(self):
        return FONT_PX.get(self.cfg["font"], 17) * self.zoom

    def chars(self):
        pw, ph = self.avail()
        return fit_chars(pw, ph, self.font_px())

    def marks(self, kind=None, page=None):
        sql, args = "SELECT * FROM notes WHERE book_id=?", [self.book["id"]]
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        if page is not None:
            sql += " AND page=?"
            args.append(page)
        return rows(sql + " ORDER BY page, id", tuple(args))

    # ---- UI skeleton ----------------------------------------------------------
    def build(self):
        self.title_t = ft.Text(self.book["title"], size=15, weight=ft.FontWeight.BOLD, color=CREAM,
                               max_lines=1, overflow=ft.TextOverflow.ELLIPSIS)
        self.author_t = ft.Text(self.book["author"] or "", size=11, color=GOLD, max_lines=1)
        self.page_t = ft.Text("", size=12, color=CREAM, weight=ft.FontWeight.W_600)
        self.prog = ft.ProgressBar(value=0, color=GOLD, bgcolor="#44FFFFFF", height=4)
        self.top = ft.Container(
            padding=ft.padding.only(left=4, right=4, top=4, bottom=6), gradient=wood_gradient(WOOD_LIGHT, WOOD_DARK),
            content=ft.Column([
                ft.Row([ft.IconButton(ft.Icons.ARROW_BACK, icon_color=CREAM, on_click=self.close),
                        ft.Column([self.title_t, self.author_t], spacing=0, expand=True), self.page_t,
                        ft.IconButton(ft.Icons.MENU, icon_color=CREAM, tooltip="Settings",
                                      on_click=lambda e: self.app.open_panel())],
                       vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ft.Container(self.prog, padding=ft.padding.symmetric(horizontal=12))], spacing=0))
        self.stage = ft.Container(expand=True, offset=ft.Offset(0, 0), bgcolor="#1A110A",
                                  padding=ft.padding.symmetric(horizontal=8, vertical=6))
        gesture = ft.GestureDetector(content=self.stage, expand=True, on_tap_down=self.tap_down, on_tap=self.tap,
                                     on_double_tap=self.double_tap, on_scale_start=self.sc_start,
                                     on_scale_update=self.sc_update, on_scale_end=self.sc_end)
        self.slider = ft.Slider(min=1, max=max(2, self.total), divisions=self.slider_div(), value=self.cur + 1,
                                active_color=GOLD, expand=True, on_change_end=self.slider_end)
        self.goto = ft.TextField(hint_text="Go", width=64, height=38, text_size=13, dense=True, color=CREAM,
                                 keyboard_type=ft.KeyboardType.NUMBER, border_color=GOLD,
                                 content_padding=ft.padding.symmetric(horizontal=8), on_submit=self.goto_submit)
        self.zoom_t = ft.Text("100%", size=11, color=CREAM)
        self.bm_icon = ft.Icon(ft.Icons.BOOKMARK_BORDER, color=CREAM, size=22)

        def tool(icon, label, fn):
            ic = icon if isinstance(icon, ft.Control) else ft.Icon(icon, color=CREAM, size=22)
            return ft.Container(ft.Column([ic, ft.Text(label, size=10, color=CREAM)], spacing=1,
                                          horizontal_alignment=ft.CrossAxisAlignment.CENTER),
                                on_click=fn, padding=ft.padding.symmetric(horizontal=9, vertical=4), ink=True,
                                border_radius=8)

        tools = ft.Row([
            tool(ft.Icons.LIST, "Chapters", self.chapters_dlg),
            tool(ft.Icons.ZOOM_OUT, "Zoom -", lambda e: self.set_zoom(self.zoom - ZOOM_STEP)),
            ft.Container(self.zoom_t, padding=4),
            tool(ft.Icons.ZOOM_IN, "Zoom +", lambda e: self.set_zoom(self.zoom + ZOOM_STEP)),
            tool(ft.Icons.FIT_SCREEN, "Fit", lambda e: self.set_zoom(1.0)),
            tool(ft.Icons.AUTO_STORIES, "1/2 Pages", self.toggle_pages),
            tool(ft.Icons.SCREEN_ROTATION, "Rotate", self.cycle_orient),
            tool(self.bm_icon, "Bookmark", self.toggle_bookmark),
            tool(ft.Icons.HIGHLIGHT, "Highlight", self.highlight_dlg),
            tool(ft.Icons.NOTE_ADD, "Note", self.note_dlg),
            tool(ft.Icons.BOOKMARKS, "Marks", self.marks_dlg),
            tool(ft.Icons.SETTINGS, "Settings", lambda e: self.app.open_panel()),
        ], scroll=ft.ScrollMode.AUTO, spacing=0)
        self.bottom = ft.Container(
            padding=ft.padding.only(left=8, right=8, top=2, bottom=4), gradient=wood_gradient(WOOD_DARK, "#1B0F07"),
            content=ft.Column([ft.Row([self.slider, self.goto,
                                       ft.IconButton(ft.Icons.ARROW_FORWARD, icon_color=GOLD, on_click=self.goto_submit)],
                                      spacing=4), tools], spacing=0))
        self.shell = ft.Container(ft.Column([self.top, gesture, self.bottom], spacing=0, expand=True),
                                  expand=True, bgcolor="#120C07", opacity=float(self.cfg["brightness"]))
        self.root = self.shell
        self.apply_bars(update=False)

    def slider_div(self):
        return self.total - 1 if 1 < self.total <= 300 else None

    def apply_bars(self, update=True):
        self.top.visible = self.bottom.visible = self.bars
        if update:
            try:
                self.p.update()
            except Exception:
                pass

    def show(self):
        self.p.floating_action_button = None
        self.p.bgcolor = "#120C07"
        self.p.clean()
        self.p.add(ft.SafeArea(self.root, expand=True))
        self.refresh()

    @safe
    def close(self, e=None):
        self.save()
        self.src.close()
        self.app.reader = None
        self.app.library()

    # ---- rendering ------------------------------------------------------------
    def page_content(self, i, pw, ph, fit_h=True):
        """One page. fit_h=True -> whole page fits pw x ph (zoom 1). False -> fit width (scroll mode)."""
        bg, fg = self.colors()
        try:
            hls = [h["text"] for h in self.marks("highlight", i)]
            if self.src.kind == "pdf":
                rw, rh = self.src.page_size(i)
                s = min(pw / rw, ph / rh) if fit_h else pw / rw
                fw, fh = rw * s * self.zoom, rh * s * self.zoom
                dpr = getattr(self.p, "pixel_ratio", None) or 2
                b64 = self.src.render_pdf(i, fw * dpr, self.cfg["theme"], hls)
                kw = ({"color": "#F1E4C8", "color_blend_mode": ft.BlendMode.MULTIPLY}
                      if self.cfg["theme"] == "Sepia" else {})
                return ft.Image(src_base64=b64, width=fw, height=fh, fit=ft.ImageFit.CONTAIN, **kw)
            size = self.font_px()
            body = [ft.Text(spans=hl_spans(self.src.pages[i], hls), size=size, color=fg, selectable=True),
                    ft.Text(f"- {i + 1} -", size=11, color=ft.Colors.with_opacity(0.6, fg),
                            text_align=ft.TextAlign.CENTER, width=max(50, pw - 36))]
            col = ft.Column(body, spacing=16, scroll=ft.ScrollMode.HIDDEN if fit_h else None)
            return ft.Container(col, width=pw, height=ph if fit_h else None,
                                padding=ft.padding.symmetric(horizontal=18, vertical=16))
        except Exception as ex:
            log_error(ex)
            return ft.Container(ft.Text("This page could not be displayed.", color=fg), padding=20, width=pw)

    def page_box(self, i, pw, ph, fit_h=True):
        bg, fg = self.colors()
        content = self.page_content(i, pw, ph, fit_h)
        if self.zoom > 1.0 and self.src.kind == "pdf":
            content = ft.Column([ft.Row([content], scroll=ft.ScrollMode.AUTO)], scroll=ft.ScrollMode.AUTO)
            paper = ft.Container(content, bgcolor=bg, width=pw, height=ph if fit_h else None)
        else:
            paper = ft.Container(content, bgcolor=bg if self.src.kind != "pdf" else None, border_radius=3,
                                 shadow=ft.BoxShadow(blur_radius=14, color="#99000000", offset=ft.Offset(0, 4)))
        return ft.Container(paper, alignment=ft.alignment.center, expand=True if fit_h else None)

    def build_spread(self):
        pw, ph = self.avail()
        parts = [self.page_box(self.cur, pw, ph)]
        if self.spread():
            spine = ft.Container(width=10, gradient=ft.LinearGradient(
                begin=ft.alignment.center_left, end=ft.alignment.center_right,
                colors=["#33000000", "#00000000", "#33000000"]))
            nxt = self.page_box(self.cur + 1, pw, ph) if self.cur + 1 < self.total else ft.Container(expand=True)
            parts = [parts[0], spine, nxt]
        return ft.Row(parts, spacing=0, expand=True, vertical_alignment=ft.CrossAxisAlignment.STRETCH)

    def build_scroll(self):
        w = self.view_w()
        self.s_start, self.s_end = self.cur, min(self.total, self.cur + 3)
        self.lv = ft.ListView([self.page_box(i, w, 0, False) for i in range(self.s_start, self.s_end)],
                              spacing=10, expand=True, on_scroll=self.on_scroll)
        return self.lv

    def build_content(self):
        return self.build_scroll() if self.cfg["mode"] == "scroll" else self.build_spread()

    @safe
    def on_scroll(self, e):
        n = max(1, self.s_end - self.s_start)
        if e.max_scroll_extent > 0:
            self.cur = min(self.total - 1, self.s_start + int(e.pixels / (e.max_scroll_extent + (e.viewport_dimension or 0)) * n))
        if e.pixels >= e.max_scroll_extent - 80 and self.s_end < self.total and not self.busy:
            self.busy = True
            try:
                w = self.view_w()
                for i in range(self.s_end, min(self.total, self.s_end + 2)):
                    self.lv.controls.append(self.page_box(i, w, 0, False))
                self.s_end = min(self.total, self.s_end + 2)
                self.lv.update()
            finally:
                self.busy = False
        self.sync_ui(save=True)

    def refresh(self):
        self.stage.content = self.build_content()
        self.sync_ui(save=True)

    def sync_ui(self, save=False):
        two = self.spread() and self.cur + 1 < self.total
        self.page_t.value = (f"Pages {self.cur + 1}-{self.cur + 2} / {self.total}" if two
                             else f"Page {self.cur + 1} / {self.total}")
        self.prog.value = min(1.0, (self.cur + (2 if two else 1)) / self.total)
        self.slider.value = min(self.cur + 1, self.slider.max)
        self.zoom_t.value = f"{int(round(self.zoom * 100))}%"
        marked = bool(self.marks("bookmark", self.cur))
        self.bm_icon.name = ft.Icons.BOOKMARK if marked else ft.Icons.BOOKMARK_BORDER
        self.bm_icon.color = GOLD if marked else CREAM
        if save:
            self.save()
        try:
            self.p.update()
        except Exception:
            pass

    def save(self):
        seen = min(self.total, self.cur + (2 if self.spread() else 1))
        status = self.book.get("status", "want")
        if seen >= self.total and self.total > 1:
            status = "finished"
        elif status == "want":
            status = "reading"
        self.book["status"] = status
        exe("UPDATE books SET last_page=?, total_pages=?, progress=?, status=? WHERE id=?",
            (self.cur, self.total, seen / self.total, status, self.book["id"]))

    def relayout(self):
        """Text books: re-flow pages so every page fits the screen at the current size/zoom."""
        if self.src.kind == "pdf":
            return
        ratio = self.cur / max(1, self.total)
        self.src.repaginate(self.chars())
        self.total = max(1, self.src.total)
        self.cur = max(0, min(int(ratio * self.total), self.total - 1))
        self.slider.max = max(2, self.total)
        self.slider.divisions = self.slider_div()

    def on_cfg(self, key):
        if key == "brightness":
            self.shell.opacity = float(self.cfg["brightness"])
            self.shell.update()
            return
        if key in ("font", "pages", "orient", "mode"):
            self.relayout()
        self.refresh()

    def on_resize(self):
        if self.busy:
            return
        land = (self.p.width or 400) > (self.p.height or 800)
        if land != self.land:
            self.land, self.bars = land, not land
            self.apply_bars(update=False)
        self.relayout()
        self.refresh()

    # ---- navigation -----------------------------------------------------------
    def jump(self, idx):
        self.cur = max(0, min(int(idx), self.total - 1))
        self.refresh()

    @safe
    def turn(self, d):
        now = time.monotonic()
        if self.busy or self.cfg["mode"] != "swipe" or now - self.last_turn < 0.30:
            return
        step = 2 if self.spread() else 1          # single page = exactly ONE page
        new = max(0, min(self.cur + d * step, self.total - 1))
        if new == self.cur:
            return
        self.busy = True
        try:
            st = self.stage
            st.animate_offset = ft.Animation(150, ft.AnimationCurve.EASE_IN)
            st.offset = ft.Offset(-d, 0)               # old page slides away
            st.update()
            time.sleep(0.16)
            self.cur = new
            st.animate_offset = None
            st.offset = ft.Offset(d, 0)                # new page waits on the other side
            st.content = self.build_content()
            st.update()
            time.sleep(0.04)
            st.animate_offset = ft.Animation(190, ft.AnimationCurve.EASE_OUT)
            st.offset = ft.Offset(0, 0)                # ...and slides in
            st.update()
            self.sync_ui(save=True)
            time.sleep(0.19)
        finally:
            self.busy = False
            self.last_turn = time.monotonic()

    @safe
    def slider_end(self, e):
        self.jump(round(e.control.value) - 1)

    @safe
    def goto_submit(self, e):
        try:
            n = int(self.goto.value)
        except Exception:
            self.app.snack("Type a page number")
            return
        self.jump(n - 1)
        self.goto.value = ""
        self.goto.update()

    # ---- zoom / gestures ---------------------------------------------------------
    @safe
    def set_zoom(self, z):
        z = max(ZOOM_MIN, min(ZOOM_MAX, round(z * 20) / 20))
        if abs(z - self.zoom) < 0.01:
            self.zoom_t.value = f"{int(round(self.zoom * 100))}%"
            self.zoom_t.update()
            return
        self.zoom = z
        self.relayout()
        self.refresh()

    @safe
    def double_tap(self, e):
        self.set_zoom(2.0 if self.zoom < 1.5 else 1.0)

    def tap_down(self, e):
        self.tap_x = getattr(e, "local_x", None)

    @safe
    def tap(self, e):
        w, x = (self.p.width or 400), self.tap_x
        if x is not None and self.cfg["mode"] == "swipe":
            if x < w * 0.22:
                return self.turn(-1)
            if x > w * 0.78:
                return self.turn(1)
        self.bars = not self.bars
        self.apply_bars(update=False)
        self.relayout()
        self.refresh()

    def sc_start(self, e):
        self.g_active, self.g_base, self.g_scale = True, self.zoom, 1.0
        self.g0 = self.g1 = (getattr(e, "focal_point_x", None), getattr(e, "focal_point_y", None))

    def sc_update(self, e):
        self.g_scale = getattr(e, "scale", 1.0) or 1.0
        self.g1 = (getattr(e, "focal_point_x", None), getattr(e, "focal_point_y", None))

    @safe
    def sc_end(self, e):
        if not self.g_active:
            return
        self.g_active = False
        if abs(self.g_scale - 1) > 0.08:              # pinch
            self.set_zoom(self.g_base * self.g_scale)
            return
        if self.zoom > 1.0 and self.src.kind == "pdf":  # zoomed PDF: dragging pans, doesn't turn
            return
        try:
            dx, dy = self.g1[0] - self.g0[0], self.g1[1] - self.g0[1]
        except Exception:
            return
        if abs(dx) > max(60, (self.p.width or 400) * 0.16) and abs(dx) > 1.6 * abs(dy):
            self.turn(-1 if dx > 0 else 1)

    # ---- layout buttons -----------------------------------------------------------
    @safe
    def toggle_pages(self, e):
        self.app.apply("pages", "1" if self.two() else "2")
        self.app.snack("2-page view" if self.two() else "1-page view")

    @safe
    def cycle_orient(self, e):
        order = ["Auto", "Portrait", "Landscape"]
        o = order[(order.index(self.cfg["orient"]) + 1) % 3]
        self.app.apply("orient", o)
        self.app.snack({"Auto": "Auto-rotate: 2 pages in landscape, 1 in portrait",
                        "Portrait": "Portrait: 1 page", "Landscape": "Landscape: 2 pages"}[o])

    @safe
    def toggle_bookmark(self, e):
        m = self.marks("bookmark", self.cur)
        if m:
            exe("DELETE FROM notes WHERE id=?", (m[0]["id"],))
            self.app.snack("Bookmark removed")
        else:
            exe("INSERT INTO notes(book_id,page,kind,text,created) VALUES(?,?,?,?,?)",
                (self.book["id"], self.cur, "bookmark", f"Page {self.cur + 1}", time.time()))
            self.app.snack("Bookmarked")
        self.sync_ui()

    # ---- dialogs ---------------------------------------------------------------------
    def dialog(self, title, content, ok=None, ok_text="Save"):
        dlg = ft.AlertDialog(title=ft.Text(title), content=content, bgcolor="#2B1A0E")
        acts = [ft.TextButton("Close", on_click=lambda e: self.p.close(dlg))]
        if ok:
            acts.insert(0, ft.ElevatedButton(ok_text, bgcolor=GOLD, color=WOOD_DARK,
                                             on_click=lambda e: (self.p.close(dlg), ok())))
        dlg.actions = acts
        self.p.open(dlg)
        return dlg

    @safe
    def chapters_dlg(self, e):
        def go(pg):
            return lambda e: (self.p.close(dlg), self.jump(pg))
        items = [ft.ListTile(title=ft.Text(t, max_lines=2), subtitle=ft.Text(f"Page {pg + 1}"), on_click=go(pg))
                 for t, pg in self.src.chapters]
        dlg = self.dialog("Chapters", ft.Column(items, scroll=ft.ScrollMode.AUTO, height=360, width=320))

    def locate(self, text):
        for i in (self.cur, self.cur + 1):
            if i >= self.total:
                continue
            if self.src.kind == "pdf":
                try:
                    if self.src.doc[i].search_for(text):
                        return i
                except Exception:
                    pass
            elif text in self.src.pages[i]:
                return i
        return self.cur

    @safe
    def highlight_dlg(self, e):
        tf = ft.TextField(label="Words to highlight", multiline=True, min_lines=2, max_lines=4,
                          hint_text="Long-press text on the page > Copy, then paste here")

        def ok():
            t = (tf.value or "").strip()
            if t:
                exe("INSERT INTO notes(book_id,page,kind,text,created) VALUES(?,?,?,?,?)",
                    (self.book["id"], self.locate(t), "highlight", t, time.time()))
                self.refresh()
        self.dialog("Highlight text", ft.Column([tf], tight=True, width=320), ok)

    @safe
    def note_dlg(self, e):
        tf = ft.TextField(label=f"Note for page {self.cur + 1}", multiline=True, min_lines=3, max_lines=6)

        def ok():
            t = (tf.value or "").strip()
            if t:
                exe("INSERT INTO notes(book_id,page,kind,text,created) VALUES(?,?,?,?,?)",
                    (self.book["id"], self.cur, "note", t, time.time()))
                self.app.snack("Note saved")
        self.dialog("Add note", ft.Column([tf], tight=True, width=320), ok)

    @safe
    def marks_dlg(self, e):
        items = ft.Column(scroll=ft.ScrollMode.AUTO, height=360, width=320)
        icons = {"bookmark": ft.Icons.BOOKMARK, "highlight": ft.Icons.HIGHLIGHT, "note": ft.Icons.NOTE}

        def fill():
            items.controls.clear()
            for m in self.marks():
                items.controls.append(ft.ListTile(
                    leading=ft.Icon(icons[m["kind"]], color=GOLD), title=ft.Text(m["text"], max_lines=3),
                    subtitle=ft.Text(f"Page {m['page'] + 1}"),
                    trailing=ft.IconButton(ft.Icons.DELETE_OUTLINE, on_click=lambda e, i=m["id"]: rm(i)),
                    on_click=lambda e, pg=m["page"]: (self.p.close(dlg), self.jump(pg))))
            if not items.controls:
                items.controls.append(ft.Text("No bookmarks, highlights or notes yet."))

        def rm(i):
            exe("DELETE FROM notes WHERE id=?", (i,))
            fill()
            items.update()
            self.refresh()
        fill()
        dlg = self.dialog("Bookmarks, highlights & notes", items)


# ----------------------------------------------------------------------------
# App: library room + left settings panel
# ----------------------------------------------------------------------------
class App:
    def __init__(self, page):
        self.page = page
        self.filter, self.query, self.reader = "All Books", "", None
        self.cfg = {k: get_setting(k, d) for k, d in DEFAULTS.items()}
        self.cache, self.pending_cover, self.cover_text = {}, None, None
        self._rt, self._last_size = None, (None, None)
        self.picker = ft.FilePicker(on_result=self.on_file)
        self.cover_picker = ft.FilePicker(on_result=self.on_cover)
        page.overlay.extend([self.picker, self.cover_picker])
        self.build_panel()
        page.on_resize = self.on_resize
        self.library()

    def setcfg(self, k, v):
        self.cfg[k] = str(v)
        set_setting(k, v)

    def snack(self, msg):
        try:
            self.page.open(ft.SnackBar(ft.Text(msg), duration=1800))
        except Exception:
            pass

    def apply(self, key, value):
        """Change a setting everywhere (library + open reader)."""
        self.setcfg(key, value)
        if key == "orient":
            self.setcfg("pages", "auto")
        if self.reader:
            self.reader.on_cfg(key)
        if key == "orient" and self.panel.visible:
            self.fill_panel()

    # ---- resize (debounced) -----------------------------------------------------------
    def on_resize(self, e):
        if self._rt:
            self._rt.cancel()
        self._rt = threading.Timer(0.35, self._do_resize)
        self._rt.daemon = True
        self._rt.start()

    def _do_resize(self):
        try:
            size = (self.page.width, self.page.height)
            if size == self._last_size:
                return
            self._last_size = size
            if self.reader:
                self.reader.on_resize()
            else:
                self.rebuild_shelves()
            if self.panel.visible:
                self.drawer.width = self.panel_width()
                self.page.update()
        except Exception as ex:
            log_error(ex)

    # ---- left settings panel ------------------------------------------------------------
    def panel_width(self):
        return min(340.0, (self.page.width or 400) * 0.86)

    def build_panel(self):
        self.panel_col = ft.Column(scroll=ft.ScrollMode.AUTO, spacing=10, expand=True)
        scrim = ft.Container(left=0, top=0, right=0, bottom=0, bgcolor=ft.Colors.with_opacity(0.55, "#000000"),
                             on_click=lambda e: self.close_panel())
        self.drawer = ft.Container(
            width=self.panel_width(), left=0, top=0, bottom=0, bgcolor=PANEL_BG,
            offset=ft.Offset(-1, 0), animate_offset=ft.Animation(260, ft.AnimationCurve.EASE_OUT),
            border=ft.border.only(right=ft.BorderSide(2, GOLD)),
            shadow=ft.BoxShadow(blur_radius=24, color="#CC000000"),
            content=ft.SafeArea(ft.Container(self.panel_col, padding=ft.padding.only(left=16, right=12, top=6, bottom=6)),
                                expand=True))
        self.panel = ft.Container(ft.Stack([scrim, self.drawer], expand=True), left=0, top=0, right=0, bottom=0,
                                  visible=False)
        self.page.overlay.append(self.panel)

    def seg(self, key, options):
        return ft.SegmentedButton(
            selected={self.cfg[key]}, allow_multiple_selection=False, show_selected_icon=False,
            on_change=lambda e, k=key: self.apply(k, list(e.control.selected)[0]),
            segments=[ft.Segment(value=v, label=ft.Text(t, size=11)) for v, t in options])

    def fill_panel(self):
        def head(t):
            return ft.Text(t, size=12, weight=ft.FontWeight.BOLD, color=GOLD)

        def row(label, ctl):
            return ft.Column([ft.Text(label, size=13, color=CREAM), ctl], spacing=4)

        total = len(rows("SELECT id FROM books"))
        cats = []
        for s in get_shelves():
            n = len(rows("SELECT id FROM books WHERE shelf=?", (s,)))
            cats.append(ft.Row([ft.Text(s, expand=True, color=CREAM), ft.Text(str(n), color=GOLD),
                                ft.IconButton(ft.Icons.DELETE_OUTLINE, icon_color="#C98A8A", icon_size=20,
                                              tooltip="Delete empty category",
                                              on_click=lambda e, s=s: self.del_category(s))], spacing=4))
        self.new_cat = ft.TextField(hint_text="New category name", height=42, text_size=13, dense=True,
                                    border_color=GOLD, color=CREAM, expand=True, on_submit=self.add_category)
        self.panel_col.controls = [
            ft.Row([ft.Text("Settings", size=22, weight=ft.FontWeight.BOLD, color=CREAM, expand=True),
                    ft.IconButton(ft.Icons.CLOSE, icon_color=CREAM, on_click=lambda e: self.close_panel())]),
            head("READING"),
            row("Mode", self.seg("theme", [("Day", "Day"), ("Night", "Night"), ("Sepia", "Sepia")])),
            row("Font size (text books)", self.seg("font", [("Small", "Small"), ("Medium", "Medium"), ("Large", "Large")])),
            row("Page layout", self.seg("pages", [("auto", "Auto"), ("1", "1 Page"), ("2", "2 Pages")])),
            row("Orientation", self.seg("orient", [("Auto", "Auto"), ("Portrait", "Portrait"), ("Landscape", "Landscape")])),
            row("Page turning", self.seg("mode", [("swipe", "Swipe"), ("scroll", "Scroll")])),
            row("Brightness", ft.Slider(min=0.3, max=1.0, value=float(self.cfg["brightness"]), active_color=GOLD,
                                        on_change=lambda e: self.apply("brightness", round(e.control.value, 2)))),
            ft.Divider(color="#44E8B64C"),
            head("CATEGORIES"), *cats,
            ft.Row([self.new_cat, ft.IconButton(ft.Icons.ADD_CIRCLE, icon_color=GOLD, icon_size=30,
                                                tooltip="Add category", on_click=self.add_category)]),
            ft.Divider(color="#44E8B64C"),
            head("ABOUT"),
            ft.Text(f"{total} books in your library.\nZoom: 100% fits the screen, maximum 250%.\n"
                    "Tip: tap the page centre to hide toolbars.", size=12, color="#CCFFF3D6"),
        ]

    @safe
    def open_panel(self, e=None):
        self.fill_panel()
        self.drawer.width = self.panel_width()
        self.drawer.offset = ft.Offset(-1, 0)
        self.panel.visible = True
        self.page.update()
        time.sleep(0.03)
        self.drawer.offset = ft.Offset(0, 0)      # slides in from the left
        self.page.update()

    @safe
    def close_panel(self, e=None):
        self.drawer.offset = ft.Offset(-1, 0)
        self.page.update()
        time.sleep(0.28)
        self.panel.visible = False
        self.page.update()
        if not self.reader:
            self.rebuild_chips()
            self.rebuild_shelves()

    @safe
    def add_category(self, e=None):
        name = add_shelf(self.new_cat.value)
        if not name:
            self.snack("Type a category name")
            return
        self.snack(f"Category '{name}' ready")
        self.fill_panel()
        self.page.update()

    @safe
    def del_category(self, name):
        if name == "My Writings":
            self.snack("'My Writings' is built in")
        elif rows("SELECT id FROM books WHERE shelf=?", (name,)):
            self.snack("Move or delete the books on this shelf first")
        else:
            exe("DELETE FROM shelves WHERE name=?", (name,))
            if self.filter == name:
                self.filter = "All Books"
            self.fill_panel()
            self.page.update()

    # ---- home screen -------------------------------------------------------------
    def layout(self):
        """Book size that fits ANY screen: 3+ books per shelf row."""
        w = (self.page.width or 400)
        usable = w - 16 - 28
        per = max(3, min(8, int(usable // 112)))
        bw = int(max(80, min(132, (usable - 12 * (per - 1)) / per)))
        return per, bw, int(bw * 1.48)

    @safe
    def library(self, e=None):
        p = self.page
        self.reader = None
        p.bgcolor = "#1B120B"
        p.floating_action_button = ft.FloatingActionButton(
            icon=ft.Icons.ADD, text="Add Book", bgcolor=GOLD, foreground_color=WOOD_DARK, on_click=self.add_click)
        self.stat = {k: ft.Text("0", size=20, weight=ft.FontWeight.BOLD, color=GOLD) for k in ("Total Books", "Reading", "Finished")}
        stats = ft.Row([ft.Container(ft.Column([self.stat[k], ft.Text(k, size=11, color=CREAM)], spacing=0,
                                              horizontal_alignment=ft.CrossAxisAlignment.CENTER),
                                     expand=True, padding=8, border_radius=12, bgcolor="#33FFFFFF",
                                     border=ft.border.all(1, "#44E8B64C")) for k in self.stat], spacing=8)
        self.search = ft.TextField(hint_text="Search by title or author", prefix_icon=ft.Icons.SEARCH, filled=True,
                                   bgcolor="#3A2412", border_radius=24, border_color="transparent", height=44,
                                   text_size=14, content_padding=ft.padding.symmetric(horizontal=12),
                                   value=self.query, on_change=self.on_search)
        self.chips = ft.Row(scroll=ft.ScrollMode.AUTO, spacing=6)
        self.shelf_list = ft.ListView(expand=True, spacing=14, padding=ft.padding.only(bottom=100, top=4))
        lamps = [ft.Container(width=240, height=240, left=x, top=-130, border_radius=120,
                              gradient=ft.RadialGradient(colors=["#66FFD27A", "#00FFD27A"]))
                 for x in (-60, 120, 300, 480, 660)]
        head = ft.Container(padding=ft.padding.symmetric(horizontal=12, vertical=6), content=ft.Column([
            ft.Row([ft.IconButton(ft.Icons.MENU, icon_color=CREAM, tooltip="Settings & categories",
                                  on_click=self.open_panel),
                    ft.Text("My Library", size=26, weight=ft.FontWeight.BOLD, color=CREAM)]),
            stats, self.search, self.chips], spacing=8))
        body = ft.Container(expand=True, gradient=wood_gradient("#2A180C", "#120A05"), content=ft.Stack(
            lamps + [ft.Container(ft.Column([head, ft.Container(self.shelf_list, expand=True,
                                                                 padding=ft.padding.symmetric(horizontal=8))],
                                            spacing=0, expand=True), left=0, top=0, right=0, bottom=0)], expand=True))
        p.clean()
        p.add(ft.SafeArea(body, expand=True))
        self.rebuild_chips()
        self.rebuild_shelves()

    def filters(self):
        return BASE_FILTERS + get_shelves()

    def rebuild_chips(self):
        if self.filter not in self.filters():
            self.filter = "All Books"
        self.chips.controls = [
            ft.Container(ft.Text(f, size=12, color=WOOD_DARK if f == self.filter else CREAM,
                                 weight=ft.FontWeight.W_600), padding=ft.padding.symmetric(horizontal=12, vertical=7),
                         border_radius=16, bgcolor=GOLD if f == self.filter else "#44FFFFFF",
                         on_click=lambda e, f=f: self.set_filter(f)) for f in self.filters()]
        try:
            self.chips.update()
        except Exception:
            pass

    @safe
    def set_filter(self, f):
        self.filter = f
        self.rebuild_chips()
        self.rebuild_shelves()

    @safe
    def on_search(self, e):
        self.query = e.control.value or ""
        self.rebuild_shelves()

    @staticmethod
    def in_shelf(b, label):
        if label == "Favorites":
            return bool(b["favorite"])
        if label == "My Writings":
            return b["shelf"] == label or "anurag raut" in (b["author"] or "").lower()
        return b["shelf"] == label

    def match(self, b, f):
        if f == "All Books":
            return True
        if f == "Currently Reading":
            return b["status"] == "reading"
        if f == "Finished":
            return b["status"] == "finished"
        if f == "Want To Read":
            return b["status"] == "want"
        return self.in_shelf(b, f)

    def rebuild_shelves(self):
        allb = rows("SELECT * FROM books ORDER BY title COLLATE NOCASE")
        self.stat["Total Books"].value = str(len(allb))
        self.stat["Reading"].value = str(sum(b["status"] == "reading" for b in allb))
        self.stat["Finished"].value = str(sum(b["status"] == "finished" for b in allb))
        q = self.query.lower().strip()
        books = [b for b in allb if not q or q in b["title"].lower() or q in (b["author"] or "").lower()]
        out = []
        if self.filter == "All Books":
            for label in get_shelves() + ["Favorites"]:
                out += self.shelf_block(label, [b for b in books if self.in_shelf(b, label)])
        else:
            out += self.shelf_block(self.filter, [b for b in books if self.match(b, self.filter)])
        self.shelf_list.controls = out
        try:
            self.page.update()
        except Exception:
            pass

    def shelf_block(self, label, books):
        per, bw, bh = self.layout()
        title = "MY WRITINGS - ANURAG RAUT" if label == "My Writings" else label.upper()
        plaque = ft.Container(ft.Text(title, size=12, weight=ft.FontWeight.BOLD, color=WOOD_DARK),
                              padding=ft.padding.symmetric(horizontal=14, vertical=4), border_radius=6,
                              gradient=ft.LinearGradient(colors=["#F2CB6B", "#B8862B"]),
                              shadow=ft.BoxShadow(blur_radius=6, color="#88000000", offset=ft.Offset(0, 2)))
        blocks = [ft.Row([plaque], alignment=ft.MainAxisAlignment.START)]
        chunks = [books[i:i + per] for i in range(0, len(books), per)] or [[]]
        for chunk in chunks:
            inner = (ft.Row([self.cover_widget(b, bw, bh + (b["id"] * 5) % int(bw * 0.14), True) for b in chunk],
                            spacing=12, vertical_alignment=ft.CrossAxisAlignment.END)
                     if chunk else ft.Text("Empty shelf", italic=True, size=12, color="#88FFF3D6"))
            back = ft.Container(inner, height=bh + 34, padding=ft.padding.only(left=14, right=14, bottom=0, top=8),
                                alignment=ft.alignment.bottom_left,
                                gradient=ft.LinearGradient(begin=ft.alignment.top_center, end=ft.alignment.bottom_center,
                                                           colors=["#1A0E06", "#3A2110"]),
                                border_radius=ft.border_radius.only(top_left=6, top_right=6))
            plank = ft.Container(height=16, gradient=wood_gradient("#8A5528", "#4A2812"),
                                 shadow=ft.BoxShadow(blur_radius=10, color="#AA000000", offset=ft.Offset(0, 6)),
                                 border_radius=ft.border_radius.only(bottom_left=4, bottom_right=4))
            blocks.append(ft.Column([back, plank], spacing=0))
        return blocks

    def b64(self, path):
        if path not in self.cache:
            with open(path, "rb") as f:
                self.cache[path] = base64.b64encode(f.read()).decode()
            if len(self.cache) > 60:
                self.cache.pop(next(iter(self.cache)))
        return self.cache[path]

    def cover_widget(self, b, w, h, interactive=False):
        c1, c2 = b.get("c1") or PALETTE[0][0], b.get("c2") or PALETTE[0][1]
        k = w / 96.0
        face = None
        if b.get("cover_path") and os.path.exists(b["cover_path"]):
            try:
                face = ft.Image(src_base64=self.b64(b["cover_path"]), fit=ft.ImageFit.COVER, width=w, height=h)
            except Exception as ex:
                log_error(ex)
        if face is None:
            face = ft.Container(gradient=ft.LinearGradient(begin=ft.alignment.top_left, end=ft.alignment.bottom_right,
                                                           colors=[c2, c1]), padding=10 * k, width=w, height=h, content=ft.Container(
                border=ft.border.all(1, "#77E8B64C"), padding=6 * k, alignment=ft.alignment.center, content=ft.Column(
                    [ft.Text(b["title"], size=12 * k, weight=ft.FontWeight.BOLD, color=CREAM, text_align=ft.TextAlign.CENTER,
                             max_lines=4, overflow=ft.TextOverflow.ELLIPSIS),
                     ft.Container(height=1, width=w * 0.45, bgcolor=GOLD),
                     ft.Text(b["author"] or "", size=9 * k, color=GOLD, text_align=ft.TextAlign.CENTER, max_lines=2)],
                    alignment=ft.MainAxisAlignment.CENTER, horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=6)))
        spine = ft.Container(width=8, left=0, top=0, bottom=0, gradient=ft.LinearGradient(
            begin=ft.alignment.center_left, end=ft.alignment.center_right, colors=["#88000000", "#00000000"]))
        layers = [face, spine, ft.Container(width=2, left=9, top=0, bottom=0, bgcolor="#22FFFFFF")]
        if (b.get("progress") or 0) > 0:
            layers.append(ft.Container(height=3, width=max(3, w * b["progress"]), left=0, bottom=0, bgcolor=GOLD))
        if b.get("favorite"):
            layers.append(ft.Icon(ft.Icons.FAVORITE, size=14, color="#FF6B6B", right=3, top=3))
        return ft.Container(
            ft.Stack(layers), width=w, height=h, ink=interactive,
            border_radius=ft.border_radius.only(top_left=2, bottom_left=2, top_right=5, bottom_right=5),
            clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
            shadow=ft.BoxShadow(blur_radius=10, color="#AA000000", offset=ft.Offset(4, 4)),
            on_click=(lambda e, b=b: self.open_book(b)) if interactive else None,
            on_long_press=(lambda e, b=b: self.book_menu(b)) if interactive else None)

    # ---- opening a book ----------------------------------------------------------------
    @safe
    def open_book(self, b):
        p = self.page
        path = b.get("file_path") or ""
        if not path.startswith("demo:") and not os.path.exists(path):
            self.snack("This book's file is missing. Edit or delete the book.")
            return
        _, bw, bh = self.layout()
        big = self.cover_widget(b, bw, bh)
        big.animate_scale = ft.Animation(550, ft.AnimationCurve.EASE_OUT_BACK)
        big.scale = 1.0
        ring = ft.ProgressRing(width=26, height=26, color=GOLD, stroke_width=3)
        ov = ft.Container(left=0, top=0, right=0, bottom=0, alignment=ft.alignment.center,
                          bgcolor=ft.Colors.with_opacity(0, "#000000"), animate=ft.Animation(350, ft.AnimationCurve.EASE_OUT),
                          content=ft.Column([big, ft.Container(height=70), ring], alignment=ft.MainAxisAlignment.CENTER,
                                            horizontal_alignment=ft.CrossAxisAlignment.CENTER))
        p.overlay.append(ov)
        try:
            p.update()
            big.scale = 2.4
            ov.bgcolor = ft.Colors.with_opacity(0.92, "#1B0F07")
            p.update()
            time.sleep(0.6)
            row = rows("SELECT * FROM books WHERE id=?", (b["id"],))[0]
            self.reader = Reader(self, row)
            self.reader.show()
        except Exception as ex:
            log_error(ex)
            self.reader = None
            self.snack("Could not open this book.")
        finally:
            try:
                p.overlay.remove(ov)
                p.update()
            except Exception:
                pass

    # ---- long-press menu -------------------------------------------------------------
    @safe
    def book_menu(self, b):
        p = self.page

        def tile(icon, text, fn):
            return ft.ListTile(leading=ft.Icon(icon, color=GOLD), title=ft.Text(text),
                               on_click=lambda e: (p.close(dlg), fn()))
        dlg = ft.AlertDialog(title=ft.Text(b["title"], max_lines=2), bgcolor="#2B1A0E", content=ft.Column([
            tile(ft.Icons.DRIVE_FILE_MOVE, "Move to Shelf", lambda: self.move_dlg(b)),
            tile(ft.Icons.FAVORITE_BORDER if not b["favorite"] else ft.Icons.HEART_BROKEN,
                 "Add to Favorites" if not b["favorite"] else "Remove from Favorites",
                 lambda: self.update_book(b, favorite=1 - b["favorite"])),
            tile(ft.Icons.CHECK_CIRCLE_OUTLINE, "Mark as Finished", lambda: self.update_book(b, status="finished", progress=1.0)),
            tile(ft.Icons.EDIT, "Edit Details", lambda: self.details_dlg(b)),
            tile(ft.Icons.DELETE_OUTLINE, "Delete Book", lambda: self.delete_dlg(b))], tight=True, width=300),
            actions=[ft.TextButton("Close", on_click=lambda e: p.close(dlg))])
        p.open(dlg)

    def update_book(self, b, **kw):
        exe(f"UPDATE books SET {', '.join(k + '=?' for k in kw)} WHERE id=?", (*kw.values(), b["id"]))
        self.rebuild_chips()
        self.rebuild_shelves()

    def shelf_picker(self, current):
        shelves = get_shelves()
        dd = ft.Dropdown(label="Category / Shelf", options=[ft.dropdown.Option(s) for s in shelves],
                         value=current if current in shelves else shelves[0])
        new = ft.TextField(label="...or create a new category", text_size=14)
        return dd, new, (lambda: add_shelf(new.value) or dd.value)

    @safe
    def move_dlg(self, b):
        dd, new, get = self.shelf_picker(b["shelf"])
        dlg = ft.AlertDialog(title=ft.Text("Move to shelf"), content=ft.Column([dd, new], tight=True, width=300),
                             bgcolor="#2B1A0E", actions=[
            ft.ElevatedButton("Move", bgcolor=GOLD, color=WOOD_DARK,
                              on_click=lambda e: (self.page.close(dlg), self.update_book(b, shelf=get()))),
            ft.TextButton("Cancel", on_click=lambda e: self.page.close(dlg))])
        self.page.open(dlg)

    @safe
    def delete_dlg(self, b):
        def do(e):
            self.page.close(dlg)
            for pth in (b["file_path"], b["cover_path"]):
                if pth and pth.startswith(APP_DIR):
                    try:
                        os.remove(pth)
                    except Exception:
                        pass
            exe("DELETE FROM notes WHERE book_id=?", (b["id"],))
            exe("DELETE FROM books WHERE id=?", (b["id"],))
            self.rebuild_shelves()
        dlg = ft.AlertDialog(title=ft.Text("Delete this book?"), bgcolor="#2B1A0E",
                             content=ft.Text(f"'{b['title']}' and its notes will be removed from your library."),
                             actions=[ft.ElevatedButton("Delete", bgcolor="#B23A3A", color="white", on_click=do),
                                      ft.TextButton("Cancel", on_click=lambda e: self.page.close(dlg))])
        self.page.open(dlg)

    # ---- adding books -------------------------------------------------------------------
    def error_dialog(self, title, ex):
        dlg = ft.AlertDialog(title=ft.Text(title), bgcolor="#2B1A0E", content=ft.Text(
            f"{type(ex).__name__}: {ex}\n\nStorage folder:\n{APP_DIR}", selectable=True, size=13),
            actions=[ft.TextButton("Close", on_click=lambda e: self.page.close(dlg))])
        self.page.open(dlg)

    @safe
    def add_click(self, e):
        self.picker.pick_files(dialog_title="Choose a book (PDF, EPUB, TXT)", allow_multiple=False,
                               file_type=ft.FilePickerFileType.CUSTOM, allowed_extensions=["pdf", "epub", "txt"])

    @safe
    def on_file(self, e):
        if not e.files:
            return
        f = e.files[0]
        if not f.path:
            self.error_dialog("No file path", Exception("The file picker returned no path for " + str(f.name)))
            return
        self.details_dlg(None, f.path, os.path.splitext(f.name)[0].replace("_", " ").replace("-", " "))

    def on_cover(self, e):
        if e.files:
            self.pending_cover = e.files[0].path
            if self.cover_text:
                self.cover_text.value = "Cover: " + e.files[0].name
                self.cover_text.update()

    @safe
    def details_dlg(self, book=None, file_path=None, default_title=""):
        p, editing = self.page, book is not None
        self.pending_cover = None
        title = ft.TextField(label="Book title", value=book["title"] if editing else default_title)
        author = ft.TextField(label="Author name", value=(book["author"] or "") if editing else "")
        dd, new, get_shelf = self.shelf_picker(book["shelf"] if editing else None)
        self.cover_text = ft.Text("Cover: keep current" if editing else
                                  "Cover: auto (first page of PDF) or upload your own", size=12)
        pick = ft.OutlinedButton("Upload cover image", icon=ft.Icons.IMAGE, on_click=lambda e: self.cover_picker.pick_files(
            file_type=ft.FilePickerFileType.IMAGE))

        def save(e):
            try:
                if not (title.value or "").strip():
                    title.error_text = "Title is required"
                    title.update()
                    return
                shelf = get_shelf()
                cover = None
                if self.pending_cover:
                    cover = os.path.join(COVERS_DIR, f"c{int(time.time())}{os.path.splitext(self.pending_cover)[1]}")
                    shutil.copy(self.pending_cover, cover)
                if editing:
                    kw = dict(title=title.value.strip(), author=author.value.strip(), shelf=shelf)
                    if cover:
                        kw["cover_path"] = cover
                    p.close(dlg)
                    self.update_book(book, **kw)
                    return
                dest = os.path.join(BOOKS_DIR, f"{int(time.time())}_{os.path.basename(file_path)}")
                try:
                    shutil.copy(file_path, dest)
                except Exception as ex:      # could not copy into app storage: keep using the original file
                    log_error(ex)
                    dest = file_path
                total = 0
                if dest.lower().endswith(".pdf") and fitz:
                    try:
                        d = fitz.open(dest)
                        total = d.page_count
                        if not cover:
                            pg = d[0]
                            k = 320 / pg.rect.width
                            cover = os.path.join(COVERS_DIR, f"p{int(time.time())}.png")
                            pg.get_pixmap(matrix=fitz.Matrix(k, k), alpha=False).save(cover)
                        d.close()
                    except Exception as ex:
                        log_error(ex)
                insert_book(title.value.strip(), author.value.strip(), dest, cover, shelf, total)
                p.close(dlg)
                self.rebuild_chips()
                self.rebuild_shelves()
                self.snack("Book added to your shelf")
            except Exception as ex:
                log_error(ex)
                self.error_dialog("Could not save the book", ex)
        dlg = ft.AlertDialog(
            title=ft.Text("Edit details" if editing else "Add book"), bgcolor="#2B1A0E",
            content=ft.Column([title, author, dd, new, self.cover_text, pick], tight=True,
                              scroll=ft.ScrollMode.AUTO, width=320),
            actions=[ft.ElevatedButton("Save", bgcolor=GOLD, color=WOOD_DARK, on_click=save),
                     ft.TextButton("Cancel", on_click=lambda e: p.close(dlg))])
        p.open(dlg)


def main(page: ft.Page):
    page.title = "My Library"
    page.padding = 0
    page.theme_mode = ft.ThemeMode.DARK
    page.theme = ft.Theme(color_scheme_seed=GOLD)
    try:
        if page.platform in (ft.PagePlatform.WINDOWS, ft.PagePlatform.MACOS, ft.PagePlatform.LINUX):
            page.window.width, page.window.height = 430, 860
    except Exception:
        pass
    init_db()
    App(page)


if __name__ == "__main__":
    ft.app(main)
