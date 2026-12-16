#!/usr/bin/env python3
"""PDF -> TXT converter with a Tkinter GUI.

Text-based PDFs are read directly from their text layer (pypdfium2).
Scanned/image-only pages (no text layer) are rendered and OCR'd with
Tesseract (pytesseract), e.g. language "chi_tra+eng" for Traditional
Chinese + English documents.

Usage:
    python pdf2txt_gui.py                      # open the GUI
    python pdf2txt_gui.py in.pdf [out.txt] [--lang chi_tra+eng] [--ocr auto|always|never]
"""
from __future__ import annotations

import argparse
import os
import queue
import sys
import threading
from pathlib import Path
from typing import Callable, Optional

import pypdfium2 as pdfium

try:
    import pytesseract
except ImportError:  # OCR is optional
    pytesseract = None

OCR_MODES = ("auto", "always", "never")
MIN_TEXT_CHARS = 10  # fewer real characters than this => treat page as scanned


def ocr_available() -> bool:
    if pytesseract is None:
        return False
    try:
        pytesseract.get_tesseract_version()
        return True
    except Exception:
        return False


def ocr_languages() -> list[str]:
    if not ocr_available():
        return []
    try:
        return sorted(l for l in pytesseract.get_languages(config="") if l != "osd")
    except Exception:
        return []


def _ocr_page(page, lang: str, dpi: int) -> str:
    image = page.render(scale=dpi / 72).to_pil()
    return pytesseract.image_to_string(image, lang=lang)


def convert_pdf(
    pdf_path: str | os.PathLike,
    out_path: str | os.PathLike,
    *,
    ocr_mode: str = "auto",
    lang: str = "chi_tra+eng",
    dpi: int = 300,
    password: Optional[str] = None,
    page_markers: bool = True,
    progress: Optional[Callable[[int, int, str], None]] = None,
    cancel: Optional[threading.Event] = None,
) -> dict:
    """Convert one PDF to a UTF-8 text file. Returns a small summary dict."""
    if ocr_mode not in OCR_MODES:
        raise ValueError(f"ocr_mode must be one of {OCR_MODES}")
    can_ocr = ocr_available()
    if ocr_mode == "always" and not can_ocr:
        raise RuntimeError("OCR requested but Tesseract/pytesseract is not installed.")

    pdf = pdfium.PdfDocument(str(pdf_path), password=password)
    total = len(pdf)
    parts: list[str] = []
    stats = {"pages": total, "text_pages": 0, "ocr_pages": 0, "empty_pages": 0}
    try:
        for i in range(total):
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Cancelled")
            page = pdf[i]
            text, how = "", "text"
            if ocr_mode != "always":
                textpage = page.get_textpage()
                text = textpage.get_text_range()
                textpage.close()
            needs_ocr = ocr_mode == "always" or (
                ocr_mode == "auto" and len("".join(text.split())) < MIN_TEXT_CHARS
            )
            if needs_ocr and can_ocr:
                text, how = _ocr_page(page, lang, dpi), "ocr"
            page.close()

            text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
            if not text:
                stats["empty_pages"] += 1
            elif how == "ocr":
                stats["ocr_pages"] += 1
            else:
                stats["text_pages"] += 1
            if page_markers:
                parts.append(f"===== Page {i + 1} / {total} =====\n{text}\n")
            else:
                parts.append(text + "\n")
            if progress:
                progress(i + 1, total, how)
    finally:
        pdf.close()

    Path(out_path).write_text("\n".join(parts), encoding="utf-8")
    stats["ocr_missing"] = stats["empty_pages"] > 0 and not can_ocr and ocr_mode != "never"
    return stats


def describe(stats: dict) -> str:
    msg = (f"{stats['pages']} page(s): {stats['text_pages']} from text layer, "
           f"{stats['ocr_pages']} via OCR, {stats['empty_pages']} empty.")
    if stats.get("ocr_missing"):
        msg += ("\nSome pages look scanned but OCR is unavailable. Install Tesseract "
                "and `pip install pytesseract` to extract them.")
    return msg


# --------------------------------------------------------------------------- GUI

def run_gui() -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title("PDF to TXT Converter")
    root.geometry("760x560")
    root.minsize(620, 460)

    files: list[str] = []
    events: "queue.Queue[tuple]" = queue.Queue()
    cancel_event = threading.Event()
    worker: dict = {"thread": None}

    out_dir = tk.StringVar(value="")
    ocr_mode = tk.StringVar(value="auto")
    langs = ocr_languages()
    default_lang = "chi_tra+eng" if {"chi_tra", "eng"} <= set(langs) else (
        "eng" if "eng" in langs else (langs[0] if langs else "eng"))
    lang = tk.StringVar(value=default_lang)
    dpi = tk.IntVar(value=300)
    markers = tk.BooleanVar(value=True)
    status = tk.StringVar(value="Add PDF files to begin.")

    pad = {"padx": 8, "pady": 4}

    # --- file list
    lf = ttk.LabelFrame(root, text="PDF files")
    lf.pack(fill="both", expand=False, **pad)
    listbox = tk.Listbox(lf, height=6, selectmode="extended")
    listbox.pack(side="left", fill="both", expand=True, padx=(6, 0), pady=6)
    sb = ttk.Scrollbar(lf, orient="vertical", command=listbox.yview)
    sb.pack(side="left", fill="y", pady=6)
    listbox.config(yscrollcommand=sb.set)
    btns = ttk.Frame(lf)
    btns.pack(side="left", fill="y", padx=6, pady=6)

    def add_files():
        for p in filedialog.askopenfilenames(
                title="Select PDF files", filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")]):
            if p not in files:
                files.append(p)
                listbox.insert("end", p)
        status.set(f"{len(files)} file(s) queued.")

    def remove_selected():
        for idx in reversed(listbox.curselection()):
            listbox.delete(idx)
            del files[idx]
        status.set(f"{len(files)} file(s) queued.")

    def clear_files():
        files.clear()
        listbox.delete(0, "end")
        status.set("Add PDF files to begin.")

    ttk.Button(btns, text="Add PDFs…", command=add_files).pack(fill="x", pady=2)
    ttk.Button(btns, text="Remove", command=remove_selected).pack(fill="x", pady=2)
    ttk.Button(btns, text="Clear", command=clear_files).pack(fill="x", pady=2)

    # --- options
    of = ttk.LabelFrame(root, text="Options")
    of.pack(fill="x", **pad)
    of.columnconfigure(1, weight=1)

    ttk.Label(of, text="Output folder:").grid(row=0, column=0, sticky="w", **pad)
    ttk.Entry(of, textvariable=out_dir).grid(row=0, column=1, columnspan=3, sticky="ew", **pad)

    def pick_dir():
        d = filedialog.askdirectory(title="Choose output folder")
        if d:
            out_dir.set(d)
    ttk.Button(of, text="Browse…", command=pick_dir).grid(row=0, column=4, **pad)
    ttk.Label(of, text="(blank = same folder as each PDF)", foreground="gray").grid(
        row=1, column=1, columnspan=3, sticky="w", padx=8)

    ttk.Label(of, text="OCR:").grid(row=2, column=0, sticky="w", **pad)
    ocr_box = ttk.Combobox(of, textvariable=ocr_mode, values=OCR_MODES, state="readonly", width=8)
    ocr_box.grid(row=2, column=1, sticky="w", **pad)
    ttk.Label(of, text="Language:").grid(row=2, column=2, sticky="e", **pad)
    lang_values = langs + (["chi_tra+eng"] if {"chi_tra", "eng"} <= set(langs) else [])
    ttk.Combobox(of, textvariable=lang, values=lang_values, width=14).grid(row=2, column=3, sticky="w", **pad)
    ttk.Label(of, text="DPI:").grid(row=3, column=0, sticky="w", **pad)
    ttk.Spinbox(of, from_=100, to=600, increment=50, textvariable=dpi, width=6).grid(
        row=3, column=1, sticky="w", **pad)
    ttk.Checkbutton(of, text="Insert page markers", variable=markers).grid(
        row=3, column=2, columnspan=2, sticky="w", **pad)

    ocr_note = ("OCR ready (Tesseract found)." if ocr_available() else
                "OCR unavailable: install Tesseract + `pip install pytesseract` for scanned PDFs.")
    ttk.Label(of, text=ocr_note, foreground="gray").grid(
        row=4, column=0, columnspan=5, sticky="w", padx=8, pady=(0, 6))

    # --- run controls
    rf = ttk.Frame(root)
    rf.pack(fill="x", **pad)
    convert_btn = ttk.Button(rf, text="Convert")
    convert_btn.pack(side="left")
    cancel_btn = ttk.Button(rf, text="Cancel", state="disabled",
                            command=lambda: cancel_event.set())
    cancel_btn.pack(side="left", padx=6)
    pbar = ttk.Progressbar(rf, mode="determinate")
    pbar.pack(side="left", fill="x", expand=True, padx=6)
    ttk.Label(root, textvariable=status).pack(fill="x", padx=10)

    # --- preview
    pf = ttk.LabelFrame(root, text="Preview (last converted file)")
    pf.pack(fill="both", expand=True, **pad)
    preview = tk.Text(pf, wrap="word", height=10)
    psb = ttk.Scrollbar(pf, orient="vertical", command=preview.yview)
    preview.config(yscrollcommand=psb.set)
    preview.pack(side="left", fill="both", expand=True, padx=(6, 0), pady=6)
    psb.pack(side="left", fill="y", pady=6)

    def worker_main(jobs, opts):
        for n, pdf in enumerate(jobs, 1):
            if cancel_event.is_set():
                break
            src = Path(pdf)
            dest_dir = Path(opts["out_dir"]) if opts["out_dir"] else src.parent
            dest = dest_dir / (src.stem + ".txt")
            events.put(("file", n, len(jobs), src.name))
            try:
                stats = convert_pdf(
                    src, dest, ocr_mode=opts["ocr"], lang=opts["lang"], dpi=opts["dpi"],
                    page_markers=opts["markers"], cancel=cancel_event,
                    progress=lambda d, t, how: events.put(("page", d, t, how)))
                events.put(("done_file", str(dest), stats))
            except InterruptedError:
                break
            except Exception as exc:  # report and continue with next file
                events.put(("error", src.name, str(exc)))
        events.put(("finished", cancel_event.is_set()))

    def start():
        if not files:
            messagebox.showwarning("No files", "Add at least one PDF file.")
            return
        if out_dir.get() and not Path(out_dir.get()).is_dir():
            messagebox.showerror("Output folder", "Output folder does not exist.")
            return
        cancel_event.clear()
        convert_btn.config(state="disabled")
        cancel_btn.config(state="normal")
        opts = {"out_dir": out_dir.get().strip(), "ocr": ocr_mode.get(),
                "lang": lang.get().strip() or "eng", "dpi": int(dpi.get()),
                "markers": markers.get()}
        t = threading.Thread(target=worker_main, args=(list(files), opts), daemon=True)
        worker["thread"] = t
        t.start()

    convert_btn.config(command=start)

    errors: list[str] = []
    summaries: list[str] = []

    def poll():
        try:
            while True:
                ev = events.get_nowait()
                kind = ev[0]
                if kind == "file":
                    _, n, total, name = ev
                    status.set(f"[{n}/{total}] {name}")
                    pbar.config(value=0)
                elif kind == "page":
                    _, done, total, how = ev
                    pbar.config(maximum=total, value=done)
                    status.set(status.get().split("  —")[0] + f"  — page {done}/{total} ({how})")
                elif kind == "done_file":
                    _, dest, stats = ev
                    summaries.append(f"{Path(dest).name}: {describe(stats)}")
                    preview.delete("1.0", "end")
                    preview.insert("1.0", Path(dest).read_text(encoding="utf-8")[:200_000])
                elif kind == "error":
                    errors.append(f"{ev[1]}: {ev[2]}")
                elif kind == "finished":
                    convert_btn.config(state="normal")
                    cancel_btn.config(state="disabled")
                    status.set("Cancelled." if ev[1] else "Done.")
                    report = "\n\n".join(summaries + [f"ERROR {e}" for e in errors])
                    if report:
                        (messagebox.showwarning if errors else messagebox.showinfo)(
                            "Conversion finished", report)
                    summaries.clear()
                    errors.clear()
        except queue.Empty:
            pass
        root.after(100, poll)

    poll()
    root.mainloop()


# --------------------------------------------------------------------------- CLI

def main(argv: list[str]) -> int:
    if not argv:
        run_gui()
        return 0
    ap = argparse.ArgumentParser(description="Convert PDF to TXT (GUI if no args).")
    ap.add_argument("pdf")
    ap.add_argument("out", nargs="?")
    ap.add_argument("--ocr", choices=OCR_MODES, default="auto")
    ap.add_argument("--lang", default="chi_tra+eng")
    ap.add_argument("--dpi", type=int, default=300)
    ap.add_argument("--password")
    ap.add_argument("--no-markers", action="store_true")
    a = ap.parse_args(argv)
    out = a.out or str(Path(a.pdf).with_suffix(".txt"))
    stats = convert_pdf(a.pdf, out, ocr_mode=a.ocr, lang=a.lang, dpi=a.dpi,
                        password=a.password, page_markers=not a.no_markers,
                        progress=lambda d, t, how: print(f"page {d}/{t} ({how})", file=sys.stderr))
    print(f"Wrote {out}\n{describe(stats)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
