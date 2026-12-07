#!/usr/bin/env python3
import argparse
import html
import os
import posixpath
import re
import struct
import sys
import uuid
import zipfile
from datetime import datetime, timezone
from urllib.parse import unquote
from xml.etree import ElementTree as ET

NS = {
    "c": "urn:oasis:names:tc:opendocument:xmlns:container",
    "opf": "http://www.idpf.org/2007/opf",
    "dc": "http://purl.org/dc/elements/1.1/",
    "ncx": "http://www.daisy.org/z3986/2005/ncx/",
    "x": "http://www.w3.org/1999/xhtml",
}
XLINK = "{http://www.w3.org/1999/xlink}href"


# --------------------------------------------------------------------------
# image helpers (stdlib only; Pillow as fallback)
# --------------------------------------------------------------------------
def image_info(data):
    """Return (width, height, ext, media_type) or None if unrecognised."""
    if data[:3] == b"\xff\xd8\xff":  # JPEG: walk markers to the SOF segment
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            m = data[i + 1]
            if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7:
                i += 2
                continue
            if m == 0xFF:
                i += 1
                continue
            (seglen,) = struct.unpack(">H", data[i + 2:i + 4])
            if 0xC0 <= m <= 0xCF and m not in (0xC4, 0xC8, 0xCC):
                h, w = struct.unpack(">HH", data[i + 5:i + 9])
                return w, h, "jpg", "image/jpeg"
            i += 2 + seglen
        return None
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", data[16:24])
        return w, h, "png", "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        w, h = struct.unpack("<HH", data[6:10])
        return w, h, "gif", "image/gif"
    return None


def normalise_image(data):
    """Return (bytes, w, h, ext, mime). Converts odd formats if Pillow exists."""
    info = image_info(data)
    if info:
        w, h, ext, mime = info
        return data, w, h, ext, mime
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, "white")
            bg.paste(im, mask=im.split()[-1])
            im = bg
        else:
            im = im.convert("RGB")
        out = io.BytesIO()
        im.save(out, "JPEG", quality=95)
        return out.getvalue(), im.width, im.height, "jpg", "image/jpeg"
    except Exception:
        return None


# --------------------------------------------------------------------------
# rreading the source EPUB
# --------------------------------------------------------------------------
def resolve(base_file, href):
    href = unquote(href.split("#")[0])
    return posixpath.normpath(posixpath.join(posixpath.dirname(base_file), href))


def read_source(path):
    z = zipfile.ZipFile(path)
    names = set(z.namelist())

    container = ET.fromstring(z.read("META-INF/container.xml"))
    opf_path = container.find(".//c:rootfile", NS).get("full-path")
    opf = ET.fromstring(z.read(opf_path))

    manifest = {}
    for it in opf.findall(".//opf:manifest/opf:item", NS):
        manifest[it.get("id")] = {
            "href": resolve(opf_path, it.get("href")),
            "type": it.get("media-type", ""),
            "props": it.get("properties", ""),
        }

    spine_el = opf.find("opf:spine", NS)
    spine = [manifest[r.get("idref")]["href"]
             for r in spine_el.findall("opf:itemref", NS)
             if r.get("idref") in manifest]
    src_rtl = spine_el.get("page-progression-direction") == "rtl"

    # ---- metadata
    def texts(tag):
        return [(e.text or "").strip() for e in opf.findall(f".//dc:{tag}", NS)
                if (e.text or "").strip()]

    md = {
        "title": (texts("title") or [os.path.splitext(os.path.basename(path))[0]])[0],
        "creators": texts("creator"),
        "publisher": (texts("publisher") or [""])[0],
        "date": (texts("date") or [""])[0][:10],
        "language": (texts("language") or ["en"])[0],
        "subjects": texts("subject"),
        "description": clean_description((texts("description") or [""])[0]),
        "isbn": "",
    }
    for e in opf.findall(".//dc:identifier", NS):
        scheme = (e.get("{http://www.idpf.org/2007/opf}scheme") or "").upper()
        val = (e.text or "").strip()
        digits = re.sub(r"[^0-9Xx]", "", val)
        if scheme == "ISBN" or (len(digits) in (10, 13) and val.lower().startswith(("urn:isbn", "978", "979"))):
            md["isbn"] = digits
            break

    # ---- cover (declared in metadata, manifest props, or guide)
    cover = None
    for m in opf.findall(".//opf:meta[@name='cover']", NS):
        if m.get("content") in manifest:
            cover = manifest[m.get("content")]["href"]
    for it in manifest.values():
        if "cover-image" in it["props"]:
            cover = it["href"]
    if cover and not cover.lower().endswith((".jpg", ".jpeg", ".png", ".gif", ".webp")):
        cover = None

    # ---- pages: every image, in spine order
    pages = []  # (image_path_in_zip, source_xhtml_path)
    skipped = []
    img_re = re.compile(
        r"<img\b[^>]*?\bsrc\s*=\s*[\"']([^\"']+)[\"']"
        r"|<image\b[^>]*?href\s*=\s*[\"']([^\"']+)[\"']", re.I | re.S)
    for xh in spine:
        if xh not in names:
            continue
        txt = z.read(xh).decode("utf-8", "replace")
        found = [resolve(xh, a or b) for a, b in img_re.findall(txt)]
        found = [f for f in found if f in names]
        if not found:
            skipped.append(xh)
        for f in found:
            pages.append((f, xh))

    # ---- table of contents -> first page index of each target
    first_page_of = {}
    for idx, (_, xh) in enumerate(pages):
        first_page_of.setdefault(xh, idx)
    toc = read_toc(z, opf_path, manifest, first_page_of, names)

    return z, md, cover, pages, toc, skipped, src_rtl


def clean_description(s):
    s = html.unescape(s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"--\s*This text refers to.*$", "", s, flags=re.S)
    return re.sub(r"\s+", " ", s).strip()


def read_toc(z, opf_path, manifest, first_page_of, names):
    toc = []

    def add(label, href, base):
        label = re.sub(r"\s+", " ", label or "").strip()
        if not label or not href:
            return
        target = resolve(base, href)
        if target in first_page_of:
            toc.append((label, first_page_of[target]))

    nav = next((it for it in manifest.values() if "nav" in it["props"].split()), None)
    ncx = next((it for it in manifest.values() if it["type"] == "application/x-dtbncx+xml"), None)
    try:
        if nav and nav["href"] in names:
            root = ET.fromstring(z.read(nav["href"]))
            for navel in root.iter("{%s}nav" % NS["x"]):
                if "toc" in (navel.get("{http://www.idpf.org/2007/ops}type") or ""):
                    for a in navel.iter("{%s}a" % NS["x"]):
                        add("".join(a.itertext()), a.get("href"), nav["href"])
                    break
        if not toc and ncx and ncx["href"] in names:
            root = ET.fromstring(z.read(ncx["href"]))
            for np_ in root.iter("{%s}navPoint" % NS["ncx"]):
                lab = np_.find("ncx:navLabel/ncx:text", NS)
                con = np_.find("ncx:content", NS)
                if lab is not None and con is not None:
                    add(lab.text, con.get("src"), ncx["href"])
    except ET.ParseError:
        pass
    # de-duplicate while keeping order
    seen, out = set(), []
    for lab, idx in toc:
        if (lab, idx) not in seen:
            seen.add((lab, idx))
            out.append((lab, idx))
    return out


# --------------------------------------------------------------------------
# building da new EPUb
# --------------------------------------------------------------------------
CSS = """html, body { margin: 0; padding: 0; background: #000; }
img { display: block; margin: 0; padding: 0; border: 0; }
"""

CONTAINER = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""


def esc(s):
    return html.escape(s, quote=True)


def page_xhtml(n, w, h, img_name, lang):
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="{esc(lang)}" xml:lang="{esc(lang)}">
<head>
<meta charset="utf-8"/>
<title>Page {n}</title>
<meta name="viewport" content="width={w}, height={h}"/>
<link rel="stylesheet" type="text/css" href="../style.css"/>
</head>
<body style="width:{w}px;height:{h}px;">
<img src="../images/{img_name}" alt="Page {n}" width="{w}" height="{h}" style="position:absolute;top:0;left:0;width:{w}px;height:{h}px;"/>
</body>
</html>
"""


def build(src_path, out_path, rtl=True, spreads=True, cover_page=True, title=None):
    z, md, cover, pages, toc, skipped, src_rtl = read_source(src_path)
    if title:
        md["title"] = title

    # Page list: optional cover page first, then the book's own pages.
    entries = []  # (zip image path, is_cover)
    cover_already_first = bool(cover and pages and pages[0][0] == cover)
    n_cover_prefix = 1 if (cover and cover_page and not cover_already_first) else 0
    if n_cover_prefix:
        entries.append((cover, True))
    cover_bytes = None
    for img, _ in pages:
        entries.append((img, False))
    cover_is_first = bool(n_cover_prefix or cover_already_first)

    images, dims = [], []
    for img, _ in entries:
        res = normalise_image(z.read(img))
        if not res:
            raise SystemExit(f"  ! Unsupported image: {img}")
        images.append(res)
    if not images:
        raise SystemExit("  ! No page images found in this EPUB (is it a text book?)")

    # Cover metadata image: prefer declared cover, else first page.
    if cover:
        cres = normalise_image(z.read(cover))
        cover_bytes = cres
    else:
        cover_bytes = images[0]

    # Spread placement (first page of a RTL book sits on the right).
    first_side, second_side = ("right", "left") if rtl else ("left", "right")
    props, side = [], first_side
    for i, (data, w, h, ext, mime) in enumerate(images):
        if not spreads:
            props.append("")
            continue
        if i == 0 and cover_is_first:
            props.append("page-spread-center")  # cover alone
            continue
        if w > h * 1.1:  # a double-page spread image
            props.append("page-spread-center")
            side = first_side
            continue
        props.append(f"page-spread-{side}")
        side = second_side if side == first_side else first_side

    uid = f"urn:uuid:{uuid.uuid4()}"
    modified = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    width_digits = max(4, len(str(len(images))))

    manifest, spine = [], []
    files = {}
    for i, (data, w, h, ext, mime) in enumerate(images):
        n = i + 1
        stem = f"p{n:0{width_digits}d}"
        files[f"OEBPS/images/{stem}.{ext}"] = data
        files[f"OEBPS/pages/{stem}.xhtml"] = page_xhtml(n, w, h, f"{stem}.{ext}", md["language"]).encode()
        manifest.append(f'<item id="img{n}" href="images/{stem}.{ext}" media-type="{mime}"/>')
        manifest.append(f'<item id="pg{n}" href="pages/{stem}.xhtml" media-type="application/xhtml+xml"/>')
        p = f' properties="{props[i]}"' if props[i] else ""
        spine.append(f'<itemref idref="pg{n}"{p}/>')

    # Separate cover-image item (kept as its own file so Books shows it in the library)
    cdata, cw, ch, cext, cmime = cover_bytes
    files[f"OEBPS/images/cover.{cext}"] = cdata
    manifest.append(f'<item id="cover-image" href="images/cover.{cext}" media-type="{cmime}" properties="cover-image"/>')

    # Table of contents
    toc_entries = list(toc)
    if not toc_entries:
        toc_entries = [("Start", n_cover_prefix)]
    # shift TOC targets: first_page_of indices are relative to `pages`, not `entries`
    toc_entries = [(lab, idx + n_cover_prefix) for lab, idx in toc_entries] if toc else toc_entries
    if cover_is_first and not any(i == 0 for _, i in toc_entries):
        toc_entries.insert(0, ("Cover", 0))
    toc_entries = [(l, min(i, len(images) - 1)) for l, i in toc_entries]

    def page_href(i):
        n = i + 1
        ext = images[i][3]
        return f"pages/p{n:0{width_digits}d}.xhtml"

    nav_items = "\n".join(f'      <li><a href="{page_href(i)}">{esc(l)}</a></li>' for l, i in toc_entries)
    nav = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="{esc(md['language'])}" xml:lang="{esc(md['language'])}">
<head><meta charset="utf-8"/><title>{esc(md['title'])}</title></head>
<body>
  <nav epub:type="toc" id="toc"><h1>Contents</h1>
    <ol>
{nav_items}
    </ol>
  </nav>
  <nav epub:type="landmarks" hidden="hidden"><ol>
    <li><a epub:type="cover" href="{page_href(0)}">Cover</a></li>
    <li><a epub:type="bodymatter" href="{page_href(min(n_cover_prefix, len(images) - 1))}">Start of book</a></li>
  </ol></nav>
</body>
</html>
"""
    files["OEBPS/nav.xhtml"] = nav.encode()

    ncx_points = "\n".join(
        f'    <navPoint id="np{k}" playOrder="{k}"><navLabel><text>{esc(l)}</text></navLabel>'
        f'<content src="{page_href(i)}"/></navPoint>'
        for k, (l, i) in enumerate(toc_entries, 1))
    files["OEBPS/toc.ncx"] = f"""<?xml version="1.0" encoding="UTF-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="{uid}"/><meta name="dtb:depth" content="1"/>
  <meta name="dtb:totalPageCount" content="0"/><meta name="dtb:maxPageNumber" content="0"/></head>
  <docTitle><text>{esc(md['title'])}</text></docTitle>
  <navMap>
{ncx_points}
  </navMap>
</ncx>
""".encode()
    files["OEBPS/style.css"] = CSS.encode()

    # content.opf
    meta = [f'<dc:identifier id="bookid">{uid}</dc:identifier>',
            f'<dc:title>{esc(md["title"])}</dc:title>',
            f'<dc:language>{esc(md["language"])}</dc:language>']
    if md["isbn"]:
        meta.append(f'<dc:identifier>urn:isbn:{md["isbn"]}</dc:identifier>')
    for k, c in enumerate(md["creators"], 1):
        meta.append(f'<dc:creator id="creator{k}">{esc(c)}</dc:creator>')
        meta.append(f'<meta refines="#creator{k}" property="role" scheme="marc:relators">aut</meta>')
    if md["publisher"]:
        meta.append(f'<dc:publisher>{esc(md["publisher"])}</dc:publisher>')
    if md["date"]:
        meta.append(f'<dc:date>{esc(md["date"])}</dc:date>')
    if md["description"]:
        meta.append(f'<dc:description>{esc(md["description"])}</dc:description>')
    for s in md["subjects"]:
        meta.append(f'<dc:subject>{esc(s)}</dc:subject>')
    meta += [f'<meta property="dcterms:modified">{modified}</meta>',
             '<meta name="cover" content="cover-image"/>',
             '<meta property="rendition:layout">pre-paginated</meta>',
             '<meta property="rendition:orientation">auto</meta>',
             f'<meta property="rendition:spread">{"auto" if spreads else "none"}</meta>']

    ppd = "rtl" if rtl else "ltr"
    opf = f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid" xml:lang="{esc(md['language'])}" prefix="rendition: http://www.idpf.org/vocab/rendition/#">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    {chr(10).join("    " + m for m in meta).strip()}
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
    <item id="css" href="style.css" media-type="text/css"/>
    {chr(10).join("    " + m for m in manifest).strip()}
  </manifest>
  <spine page-progression-direction="{ppd}" toc="ncx">
    {chr(10).join("    " + s for s in spine).strip()}
  </spine>
</package>
"""
    files["OEBPS/content.opf"] = opf.encode()
    files["META-INF/container.xml"] = CONTAINER.encode()

    # Write zip: mimetype first and uncompressed (EPUB requirement).
    with zipfile.ZipFile(out_path, "w") as out:
        out.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip",
                     compress_type=zipfile.ZIP_STORED)
        for name, data in files.items():
            comp = zipfile.ZIP_STORED if name.endswith(("jpg", "png", "gif")) else zipfile.ZIP_DEFLATED
            out.writestr(name, data, compress_type=comp)

    return {"pages": len(images), "toc": len(toc_entries), "skipped": skipped,
            "title": md["title"], "spreads": sum(1 for p in props if p == "page-spread-center")}


# --------------------------------------------------------------------------
def collect(paths):
    for p in paths:
        if os.path.isdir(p):
            for root, _, fs in os.walk(p):
                for f in sorted(fs):
                    if f.lower().endswith(".epub") and not f.endswith("(fixed).epub"):
                        yield os.path.join(root, f)
        else:
            yield p


def main():
    ap = argparse.ArgumentParser(description="Rebuild manga/comic EPUBs as proper fixed-layout EPUB 3.")
    ap.add_argument("inputs", nargs="+", help=".epub files and/or folders")
    ap.add_argument("-o", "--outdir", help="output folder (default: next to each input)")
    ap.add_argument("--ltr", action="store_true", help="left-to-right reading (western comics)")
    ap.add_argument("--single", action="store_true", help="never pair pages into 2-page spreads")
    ap.add_argument("--no-cover-page", action="store_true",
                    help="don't add a separate cover page if the book has none in its page list")
    ap.add_argument("--title", help="override the book title (single input only)")
    a = ap.parse_args()

    files = list(collect(a.inputs))
    if not files:
        sys.exit("No .epub files found.")
    if a.outdir:
        os.makedirs(a.outdir, exist_ok=True)

    ok = 0
    for f in files:
        stem = os.path.splitext(os.path.basename(f))[0]
        out = os.path.join(a.outdir or os.path.dirname(os.path.abspath(f)), f"{stem} (fixed).epub")
        print(f"→ {os.path.basename(f)}")
        try:
            r = build(f, out, rtl=not a.ltr, spreads=not a.single,
                      cover_page=not a.no_cover_page,
                      title=a.title if len(files) == 1 else None)
        except (SystemExit, Exception) as e:  # keep going on batch jobs
            print(f"  ✗ failed: {e}")
            continue
        ok += 1
        print(f"  ✓ {r['pages']} pages, {r['toc']} TOC entries → {out}")
        if r["skipped"]:
            print(f"  note: {len(r['skipped'])} spine item(s) had no image and were skipped")
    print(f"Done: {ok}/{len(files)} converted.")


if __name__ == "__main__":
    main()
