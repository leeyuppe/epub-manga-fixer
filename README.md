# epub-manga-fixer

A lightweight Python script that rebuilds image-only manga and comic EPUBs to clean fixed-layout EPUB 3 files that open properly in Apple Books.

What It Fixes:
* Screen Overflow: Fixes pages that overflow the screen, eliminating doubled page counts and blank pages
* Fixed-Layout Support: Adds the missing `pre-paginated` fixed-layout declaration
* Giant Margins: Assigns every page its own exact viewport with zero margins
* Reading Direction: Sets proper right-to-left (`rtl`) page progression for manga (with an option for left-to-right comics)
* Preserves Book Info: Keeps existing metadata (title, author, publisher, date, description, ISBN, etc.) and the original table of contents so nothing needs to be retyped

Requirements:
* Python 3.8+ (Uses only the standard library—no extra packages required)
* Pillow *(Optional)* — Only needed to convert unusual image formats (such as WebP) into JPEG

Usage:

Fix a single book:
```bash
python3 manga_epub_fix.py book.epub
```

Batch fix multiple files or an entire folder:
```bash
python3 manga_epub_fix.py book1.epub book2.epub some_folder/
```

Save fixed files to a specific folder:
```bash
python3 manga_epub_fix.py book.epub -o ~/Desktop/fixed
```

Convert a left-to-right western comic:
```bash
python3 manga_epub_fix.py western_comic.epub --ltr
```

Disable two-page spreads (single-page view only):
```bash
python3 manga_epub_fix.py book.epub --single
```
