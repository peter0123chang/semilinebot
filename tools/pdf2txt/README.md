# PDF → TXT converter (GUI)

Tkinter desktop app that converts one or more PDFs to UTF-8 `.txt` files.

- **Text PDFs**: text is read straight from the PDF text layer.
- **Scanned PDFs** (image only, e.g. signed/stamped quotations): pages are rendered
  and OCR'd with Tesseract. Default language `chi_tra+eng` (Traditional Chinese + English).

## Install

```bash
pip install -r requirements.txt
```

For OCR, also install the Tesseract engine with the Chinese (Traditional) language pack:

- Windows: install from https://github.com/UB-Mannheim/tesseract/wiki and tick
  "Chinese (Traditional)" under additional languages; add `C:\Program Files\Tesseract-OCR` to PATH.
- Ubuntu/Debian: `sudo apt install tesseract-ocr tesseract-ocr-chi-tra`
- macOS: `brew install tesseract tesseract-lang`

## Use

```bash
python pdf2txt_gui.py
```

Add PDFs → (optional) choose output folder → Convert. Options:

| Option | Meaning |
|---|---|
| OCR `auto` | OCR only pages with no text layer (default) |
| OCR `always` / `never` | force / disable OCR |
| Language | Tesseract language(s), e.g. `chi_tra+eng`, `chi_sim`, `eng` |
| DPI | render resolution for OCR (300 is a good default) |
| Page markers | insert `===== Page n / N =====` lines |

Command line (no GUI):

```bash
python pdf2txt_gui.py input.pdf [output.txt] --ocr auto --lang chi_tra+eng
```
