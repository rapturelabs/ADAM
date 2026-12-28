"""Document creation and validation.

PPTX is generated with the standard library only (minimal OOXML package).
Word, Excel and PDF reuse assistant_tools. Every generated file is validated
by reopening it before success is reported.
"""
import os
import re
import tempfile
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

import assistant_tools as AT

XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
OFFREL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
CONTENT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
PPTX_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
NSDECL = f'xmlns:a="{A_NS}" xmlns:r="{R_NS}" xmlns:p="{P_NS}"'


def _t(s):
    return escape(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]", "", str(s)))


def _slide_size():
    return 12192000, 6858000  # 16:9


def _plain_text_to_slides(title, body):
    """Split markdown-ish body into simple slides using # headings or paragraphs."""
    slides = []
    cur = None
    for raw in (body or "").splitlines():
        line = raw.rstrip()
        m = re.match(r"^#{1,3}\s+(.*)$", line)
        if m:
            cur = {"title": m.group(1).strip(), "bullets": []}
            slides.append(cur)
        elif not line.strip():
            continue
        else:
            if cur is None:
                cur = {"title": title or "Presentation", "bullets": []}
                slides.append(cur)
            cur["bullets"].append(re.sub(r"^[-*+]\s+", "", line.strip()))
    if not slides:
        slides.append({"title": title or "Presentation", "bullets": [(body or "").strip()] if (body or "").strip() else ["(empty)"]})
    elif cur and cur.get("title") == title and slides and len(slides) == 1 and False:
        pass
    return slides


def _normalize_slides(title, slides_or_body):
    if isinstance(slides_or_body, str) or slides_or_body is None:
        slides = _plain_text_to_slides(title, slides_or_body or "")
    else:
        slides = []
        for s in slides_or_body:
            if isinstance(s, str):
                slides.append({"title": s, "bullets": []})
            elif isinstance(s, dict):
                bullets = s.get("bullets", [])
                if isinstance(bullets, str):
                    bullets = bullets.splitlines()
                slides.append({"title": str(s.get("title", title or "Slide")),
                               "bullets": [str(b) for b in bullets if str(b).strip()],
                               "table": s.get("table"),
                               "notes": str(s.get("notes", "") or ""),
                               "image": s.get("image")})
    if not slides:
        slides = [{"title": title or "Presentation", "bullets": []}]
    return slides[:100]


def _group_tree(extra=""):
    return ('<p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
            '<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/>'
            '<a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>' + extra + '</p:spTree>')


def _text_box(shape_id, name, x, y, cx, cy, paragraphs, *, size=1800, bold=False, bullet=False, color="1F1F1F"):
    paras = []
    for text in (paragraphs or [""]):
        ppr = (f'<a:pPr marL="342900" indent="-228600"><a:buChar char="•"/></a:pPr>'
               if bullet else '<a:pPr/>')
        runs = []
        for i, line in enumerate(str(text).split("\n")):
            if i:
                runs.append("<a:br/>")
            runs.append(f'<a:r><a:rPr lang="en-US" sz="{size}" b="{1 if bold else 0}" dirty="0">'
                        f'<a:solidFill><a:srgbClr val="{color}"/></a:solidFill>'
                        f'<a:latin typeface="Calibri"/></a:rPr><a:t>{_t(line)}</a:t></a:r>')
        paras.append(f"<a:p>{ppr}{''.join(runs)}</a:p>")
    return (f'<p:sp><p:nvSpPr><p:cNvPr id="{shape_id}" name="{_t(name)}"/><p:cNvSpPr txBox="1"/>'
            f'<p:nvPr/></p:nvSpPr><p:spPr><a:xfrm><a:off x="{x}" y="{y}"/>'
            f'<a:ext cx="{cx}" cy="{cy}"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
            f'<a:noFill/></p:spPr><p:txBody><a:bodyPr wrap="square" anchor="t"><a:normAutofit/></a:bodyPr>'
            f'<a:lstStyle/>{"".join(paras)}</p:txBody></p:sp>')


def _table_shape(shape_id, rows, x, y, cx, cy):
    ncols = max(len(r) for r in rows)
    col_w = max(1, cx // ncols)
    row_h = max(280000, min(600000, cy // max(1, len(rows))))
    grid = "".join(f'<a:gridCol w="{col_w}"/>' for _ in range(ncols))
    trs = []
    for ri, row in enumerate(rows):
        cells = []
        vals = list(row) + [""] * (ncols - len(row))
        for ci, val in enumerate(vals):
            bold = ri == 0
            cells.append(f'<a:tc><a:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r>'
                         f'<a:rPr lang="en-US" sz="1400" b="{1 if bold else 0}"/>'
                         f'<a:t>{_t(val)}</a:t></a:r></a:p></a:txBody>'
                         f'<a:tcPr marL="45720" marR="45720" marT="27432" marB="27432">'
                         f'<a:solidFill><a:srgbClr val="{"E8E8F0" if bold else "FFFFFF"}"/></a:solidFill>'
                         f'<a:lnL w="6350"><a:solidFill><a:srgbClr val="C8C8D0"/></a:solidFill></a:lnL>'
                         f'<a:lnR w="6350"><a:solidFill><a:srgbClr val="C8C8D0"/></a:solidFill></a:lnR>'
                         f'<a:lnT w="6350"><a:solidFill><a:srgbClr val="C8C8D0"/></a:solidFill></a:lnT>'
                         f'<a:lnB w="6350"><a:solidFill><a:srgbClr val="C8C8D0"/></a:solidFill></a:lnB>'
                         f'</a:tcPr></a:tc>')
        trs.append(f'<a:tr h="{row_h}">{"".join(cells)}</a:tr>')
    return (f'<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="{shape_id}" name="Table {shape_id}"/>'
            f'<p:cNvGraphicFramePr><a:graphicFrameLocks noGrp="1"/></p:cNvGraphicFramePr><p:nvPr/>'
            f'</p:nvGraphicFramePr><p:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{cx}" cy="{cy}"/></p:xfrm>'
            f'<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/table">'
            f'<a:tbl><a:tblPr firstRow="1" bandRow="1"/><a:tblGrid>{grid}</a:tblGrid>{"".join(trs)}</a:tbl>'
            f'</a:graphicData></a:graphic></p:graphicFrame>')


def _image_size(path):
    """Return (width_px, height_px, ext) for PNG/JPEG without external libraries."""
    data = Path(path).read_bytes()
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        w = int.from_bytes(data[16:20], "big")
        h = int.from_bytes(data[20:24], "big")
        return w, h, "png"
    if data[:2] == b"\xff\xd8":
        i = 2
        while i < len(data) - 9:
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                h = int.from_bytes(data[i + 5:i + 7], "big")
                w = int.from_bytes(data[i + 7:i + 9], "big")
                return w, h, "jpeg"
            seg_len = int.from_bytes(data[i + 2:i + 4], "big")
            i += 2 + max(2, seg_len)
    raise ValueError("PPTX image must be a PNG or JPEG file.")


def _pic_shape(shape_id, rel_id, x, y, cx, cy, name):
    return (f'<p:pic><p:nvPicPr><p:cNvPr id="{shape_id}" name="{_t(name)}"/><p:cNvPicPr>'
            f'<a:picLocks noChangeAspect="1"/></p:cNvPicPr><p:nvPr/></p:nvPicPr>'
            f'<p:blipFill><a:blip r:embed="{rel_id}"/><a:stretch><a:fillRect/></a:stretch></p:blipFill>'
            f'<p:spPr><a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
            f'<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr></p:pic>')


THEME = XML + f'''<a:theme xmlns:a="{A_NS}" name="ADAM Theme"><a:themeElements>
<a:clrScheme name="ADAM"><a:dk1><a:srgbClr val="1B1320"/></a:dk1><a:lt1><a:srgbClr val="FFFFFF"/></a:lt1>
<a:dk2><a:srgbClr val="33213D"/></a:dk2><a:lt2><a:srgbClr val="F3ECF7"/></a:lt2>
<a:accent1><a:srgbClr val="E65D91"/></a:accent1><a:accent2><a:srgbClr val="9865D9"/></a:accent2>
<a:accent3><a:srgbClr val="58E4BB"/></a:accent3><a:accent4><a:srgbClr val="65C7D5"/></a:accent4>
<a:accent5><a:srgbClr val="F2C46B"/></a:accent5><a:accent6><a:srgbClr val="65E0A0"/></a:accent6>
<a:hlink><a:srgbClr val="0563C1"/></a:hlink><a:folHlink><a:srgbClr val="954F72"/></a:folHlink></a:clrScheme>
<a:fontScheme name="ADAM"><a:majorFont><a:latin typeface="Calibri"/><a:ea typeface=""/><a:cs typeface=""/></a:majorFont>
<a:minorFont><a:latin typeface="Calibri"/><a:ea typeface=""/><a:cs typeface=""/></a:minorFont></a:fontScheme>
<a:fmtScheme name="ADAM">
<a:fillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:fillStyleLst>
<a:lnStyleLst><a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln><a:ln w="25400"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln><a:ln w="38100"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln></a:lnStyleLst>
<a:effectStyleLst><a:effectStyle><a:effectLst/></a:effectStyle><a:effectStyle><a:effectLst/></a:effectStyle><a:effectStyle><a:effectLst/></a:effectStyle></a:effectStyleLst>
<a:bgFillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:bgFillStyleLst>
</a:fmtScheme></a:themeElements></a:theme>'''

SLIDE_MASTER = XML + f'''<p:sldMaster {NSDECL}><p:cSld><p:bg><p:bgRef idx="1001"><a:schemeClr val="bg1"/></p:bgRef></p:bg>{_group_tree()}</p:cSld>
<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/>
<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst></p:sldMaster>'''

SLIDE_LAYOUT = XML + f'''<p:sldLayout {NSDECL} type="blank" preserve="1"><p:cSld name="Blank">{_group_tree()}</p:cSld>
<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sldLayout>'''

NOTES_MASTER = XML + f'''<p:notesMaster {NSDECL}><p:cSld><p:bg><p:bgRef idx="1001"><a:schemeClr val="bg1"/></p:bgRef></p:bg>{_group_tree()}</p:cSld>
<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/>
<p:notesStyle><a:lvl1pPr marL="0" algn="l"><a:defRPr sz="1200"/></a:lvl1pPr></p:notesStyle></p:notesMaster>'''


def _notes_slide(notes):
    paras = "".join(f'<a:p><a:r><a:rPr lang="en-US"/><a:t>{_t(line)}</a:t></a:r></a:p>'
                    for line in (str(notes).splitlines() or [""]))
    shape = (f'<p:sp><p:nvSpPr><p:cNvPr id="2" name="Notes Placeholder"/><p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr>'
             f'<p:nvPr><p:ph type="body" idx="1"/></p:nvPr></p:nvSpPr><p:spPr/>'
             f'<p:txBody><a:bodyPr/><a:lstStyle/>{paras}</p:txBody></p:sp>')
    return XML + f'<p:notes {NSDECL}><p:cSld>{_group_tree(shape)}</p:cSld><p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:notes>'


def pptx_export(path, title, slides_or_body, *, overwrite=False):
    """Create a PPTX file. Returns a validation dict. Raises ValueError on bad input.

    slides_or_body may be markdown text (split by headings) or a list of dicts:
      {"title": str, "bullets": [str], "table": [[...]], "notes": str, "image": path}
    """
    path = Path(path)
    if path.exists() and not overwrite:
        raise FileExistsError(f"{path.name} already exists. Choose a new name or confirm overwrite.")
    slides = _normalize_slides(title, slides_or_body)
    entries = {}
    W, H = _slide_size()
    n = len(slides)
    overrides = [
        ("/ppt/presentation.xml", PPTX_MIME),
        ("/ppt/slides/slide1.xml", "application/vnd.openxmlformats-officedocument.presentationml.slide+xml"),
        ("/ppt/slideMasters/slideMaster1.xml", "application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"),
        ("/ppt/slideLayouts/slideLayout1.xml", "application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"),
        ("/ppt/theme/theme1.xml", "application/vnd.openxmlformats-officedocument.theme+xml"),
        ("/ppt/presProps.xml", "application/vnd.openxmlformats-officedocument.presentationml.presProps+xml"),
        ("/ppt/viewProps.xml", "application/vnd.openxmlformats-officedocument.presentationml.viewProps+xml"),
        ("/ppt/tableStyles.xml", "application/vnd.openxmlformats-officedocument.presentationml.tableStyles+xml"),
        ("/docProps/core.xml", "application/vnd.openxmlformats-package.core-properties+xml"),
        ("/docProps/app.xml", "application/vnd.openxmlformats-officedocument.extended-properties+xml"),
    ]
    media = {}
    media_counter = [0]

    pres_rels = [f'<Relationship Id="rId1" Type="{OFFREL}/slideMaster" Target="slideMasters/slideMaster1.xml"/>']
    sld_ids = []
    for idx, sl in enumerate(slides, 1):
        rel_entries = [("rId1", f"{OFFREL}/slideLayout", "../slideLayouts/slideLayout1.xml")]
        shapes = []
        sid = 2
        shapes.append(_text_box(sid, "Title", 685800, 342900, W - 1371600, 900000,
                                [sl.get("title") or " "], size=3000, bold=True, color="2A1B30"))
        sid += 1
        y = 1371600
        bullets = sl.get("bullets") or []
        table = sl.get("table")
        image = sl.get("image")
        body_h = 3657600
        if image and Path(image).is_file():
            try:
                iw, ih, ext = _image_size(image)
                media_counter[0] += 1
                mname = f"image{media_counter[0]}.{ext}"
                media[mname] = Path(image).read_bytes()
                rid = f"rId{len(rel_entries) + 1}"
                rel_entries.append((rid, f"{OFFREL}/image", f"../media/{mname}"))
                max_w = 4200000 if (bullets or table) else 9000000
                max_h = 4400000
                scale = min(max_w / max(1, iw), max_h / max(1, ih), 1.0)
                cx, cy = int(iw * scale), int(ih * scale)
                ix = W - cx - 685800 if (bullets or table) else (W - cx) // 2
                shapes.append(_pic_shape(sid, rid, ix, 1600000, cx, cy, f"Image {sid}"))
                sid += 1
                if bullets:
                    body_h = 1800000
            except Exception:
                pass  # ignore unusable images; text still exports
        if bullets:
            shapes.append(_text_box(sid, "Content", 685800, y, W - 1371600 - (4300000 if image else 0),
                                    body_h if image else (3200000 if table else 4300000),
                                    bullets, size=1800, bullet=True))
            sid += 1
            y += (1900000 if (image and table) else (3200000 if image or table else 4000000))
        if table:
            rows = [[str(c) for c in r] for r in table if isinstance(r, (list, tuple))] or [[""]]
            if len(rows) > 12:
                rows = rows[:12]
            shapes.append(_table_shape(sid, rows, 685800, y, W - 1371600, min(2600000, 350000 * len(rows))))
            sid += 1
        notes = sl.get("notes") or ""
        if notes:
            ns_num = len([e for e in entries if e.startswith("ppt/notesSlides/notesSlide")]) + 1
            rid = f"rId{len(rel_entries) + 1}"
            rel_entries.append((rid, f"{OFFREL}/notesSlide", f"../notesSlides/notesSlide{ns_num}.xml"))
            entries[f"ppt/notesSlides/notesSlide{ns_num}.xml"] = _notes_slide(notes)
            entries[f"ppt/notesSlides/_rels/notesSlide{ns_num}.xml.rels"] = XML + (
                f'<Relationships xmlns="{REL_NS}">'
                f'<Relationship Id="rId1" Type="{OFFREL}/notesMaster" Target="../notesMasters/notesMaster1.xml"/>'
                f'<Relationship Id="rId2" Type="{OFFREL}/slide" Target="../slides/slide{idx}.xml"/>'
                f'</Relationships>')
            overrides.append((f"/ppt/notesSlides/notesSlide{ns_num}.xml",
                              "application/vnd.openxmlformats-officedocument.presentationml.notesSlide+xml"))
        slide_xml = (XML + f'<p:sld {NSDECL}><p:cSld>{_group_tree("".join(shapes))}</p:cSld>'
                     f'<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sld>')
        entries[f"ppt/slides/slide{idx}.xml"] = slide_xml
        entries[f"ppt/slides/_rels/slide{idx}.xml.rels"] = XML + (
            f'<Relationships xmlns="{REL_NS}">' +
            "".join(f'<Relationship Id="{rid}" Type="{typ}" Target="{target}"/>' for rid, typ, target in rel_entries) +
            '</Relationships>')
        if idx > 1:
            overrides.append((f"/ppt/slides/slide{idx}.xml",
                              "application/vnd.openxmlformats-officedocument.presentationml.slide+xml"))
        pres_rels.append(f'<Relationship Id="rId{idx + 1}" Type="{OFFREL}/slide" Target="slides/slide{idx}.xml"/>')
        sld_ids.append(f'<p:sldId id="{255 + idx}" r:id="rId{idx + 1}"/>')
        entries[f"ppt/slides/slide{idx}.xml"] = slide_xml

    # content types
    defaults = ['<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
                '<Default Extension="xml" ContentType="application/xml"/>']
    exts = set(m.rsplit(".", 1)[-1] for m in media)
    if "png" in exts:
        defaults.append('<Default Extension="png" ContentType="image/png"/>')
    if "jpeg" in exts:
        defaults.append('<Default Extension="jpeg" ContentType="image/jpeg"/>')
    # notes master only when notes exist
    has_notes = "ppt/notesSlides/notesSlide1.xml" in entries
    if has_notes:
        entries["ppt/notesMasters/notesMaster1.xml"] = NOTES_MASTER
        entries["ppt/notesMasters/_rels/notesMaster1.xml.rels"] = XML + (
            f'<Relationships xmlns="{REL_NS}">'
            f'<Relationship Id="rId1" Type="{OFFREL}/theme" Target="../theme/theme1.xml"/></Relationships>')
        overrides.append(("/ppt/notesMasters/notesMaster1.xml",
                          "application/vnd.openxmlformats-officedocument.presentationml.notesMaster+xml"))
    entries["[Content_Types].xml"] = XML + f'<Types xmlns="{CONTENT_NS}">' + "".join(defaults) + "".join(
        f'<Override PartName="{name}" ContentType="{ctype}"/>' for name, ctype in dict.fromkeys(overrides)) + "</Types>"
    entries["_rels/.rels"] = XML + (f'<Relationships xmlns="{REL_NS}">'
                                    f'<Relationship Id="rId1" Type="{OFFREL}/officeDocument" Target="ppt/presentation.xml"/>'
                                    f'<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
                                    f'<Relationship Id="rId3" Type="{OFFREL}/extended-properties" Target="docProps/app.xml"/>'
                                    f'</Relationships>')
    next_rid = len(pres_rels) + 1
    pres_rels += [
        f'<Relationship Id="rId{next_rid}" Type="{OFFREL}/presProps" Target="presProps.xml"/>',
        f'<Relationship Id="rId{next_rid + 1}" Type="{OFFREL}/viewProps" Target="viewProps.xml"/>',
        f'<Relationship Id="rId{next_rid + 2}" Type="{OFFREL}/theme" Target="theme/theme1.xml"/>',
        f'<Relationship Id="rId{next_rid + 3}" Type="{OFFREL}/tableStyles" Target="tableStyles.xml"/>',
    ]
    notes_master_id = ""
    if has_notes:
        nm_rid = f"rId{next_rid + 4}"
        pres_rels.append(f'<Relationship Id="{nm_rid}" Type="{OFFREL}/notesMaster" Target="notesMasters/notesMaster1.xml"/>')
        notes_master_id = f'<p:notesMasterIdLst><p:notesMasterId r:id="{nm_rid}"/></p:notesMasterIdLst>'
    entries["ppt/presentation.xml"] = XML + (
        f'<p:presentation {NSDECL} saveSubsetFonts="1">'
        f'<p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>'
        f'{notes_master_id}<p:sldIdLst>{"".join(sld_ids)}</p:sldIdLst>'
        f'<p:sldSz cx="{W}" cy="{H}"/><p:notesSz cx="{H}" cy="{W}"/></p:presentation>')
    entries["ppt/_rels/presentation.xml.rels"] = XML + f'<Relationships xmlns="{REL_NS}">' + "".join(pres_rels) + "</Relationships>"
    entries["ppt/slideMasters/slideMaster1.xml"] = SLIDE_MASTER
    entries["ppt/slideMasters/_rels/slideMaster1.xml.rels"] = XML + (
        f'<Relationships xmlns="{REL_NS}">'
        f'<Relationship Id="rId1" Type="{OFFREL}/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>'
        f'<Relationship Id="rId2" Type="{OFFREL}/theme" Target="../theme/theme1.xml"/></Relationships>')
    entries["ppt/slideLayouts/slideLayout1.xml"] = SLIDE_LAYOUT
    entries["ppt/slideLayouts/_rels/slideLayout1.xml.rels"] = XML + (
        f'<Relationships xmlns="{REL_NS}"><Relationship Id="rId1" Type="{OFFREL}/slideMaster" Target="../slideMasters/slideMaster1.xml"/></Relationships>')
    entries["ppt/theme/theme1.xml"] = THEME
    entries["ppt/presProps.xml"] = XML + f'<p:presentationPr {NSDECL}/>'
    entries["ppt/viewProps.xml"] = XML + f'<p:viewPr {NSDECL}><p:normalViewPr><p:restoredLeft sz="15620"/><p:restoredTop sz="94660"/></p:normalViewPr><p:slideViewPr><p:cSldViewPr><p:cViewPr><p:scale><a:sx n="100" d="100"/><a:sy n="100" d="100"/></p:scale><p:origin x="0" y="0"/></p:cViewPr></p:cSldViewPr></p:slideViewPr></p:viewPr>'
    entries["ppt/tableStyles.xml"] = XML + f'<a:tblStyleLst xmlns:a="{A_NS}" def="{{5C22544A-7EE6-4342-B048-85BDC9FD1C3A}}"/>'
    entries["docProps/core.xml"] = XML + (
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
        'xmlns:dcmitype="http://purl.org/dc/dcmitype/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        f'<dc:title>{_t(title or "Presentation")}</dc:title><dc:creator>ADAM / ORACLE</dc:creator></cp:coreProperties>')
    entries["docProps/app.xml"] = XML + (
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" '
        'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">'
        f'<Application>ADAM ORACLE</Application><Slides>{len(slides)}</Slides></Properties>')
    for name, data in media.items():
        entries[f"ppt/media/{name}"] = data

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".pptx-", suffix=".tmp")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            for name, data in entries.items():
                z.writestr(name, data)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    result = validate_pptx(path)
    if not result["ok"]:
        path.unlink(missing_ok=True)
        raise ValueError("PowerPoint validation failed: " + result.get("error", "invalid file"))
    return result


def validate_pptx(path):
    """Reopen and parse the generated package. No scripts are executed."""
    path = Path(path)
    try:
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            for required in ("[Content_Types].xml", "_rels/.rels", "ppt/presentation.xml"):
                if required not in names:
                    return {"ok": False, "error": f"missing {required}"}
            pres = ET.fromstring(z.read("ppt/presentation.xml"))
            slides = sorted(n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n))
            if not slides:
                return {"ok": False, "error": "no slides"}
            for n in slides:
                ET.fromstring(z.read(n))
            notes = sorted(n for n in names if re.fullmatch(r"ppt/notesSlides/notesSlide\d+\.xml", n))
            for n in notes:
                ET.fromstring(z.read(n))
            media = sorted(n for n in names if n.startswith("ppt/media/"))
            # Verify relationship targets exist
            for rels_name in [n for n in names if n.endswith(".rels")]:
                base = rels_name.replace("_rels/", "").rsplit("/", 1)[0]
                root = ET.fromstring(z.read(rels_name))
                for rel in root:
                    target = rel.get("Target", "")
                    if target.startswith(("http://", "https://")) or target.startswith("/"):
                        continue
                    resolved = os.path.normpath(os.path.join(base, target)).replace("\\", "/")
                    if rels_name == "_rels/.rels":
                        resolved = os.path.normpath(target).replace("\\", "/")
                    if resolved not in names:
                        return {"ok": False, "error": f"broken relationship {rels_name} -> {target}"}
            return {"ok": True, "slides": len(slides), "notes": len(notes), "images": len(media),
                    "media": media, "bytes": path.stat().st_size}
    except (zipfile.BadZipFile, ET.ParseError, OSError, KeyError) as exc:
        return {"ok": False, "error": str(exc)}


def validate_document(path, fmt=None):
    path = Path(path)
    fmt = (fmt or path.suffix.lstrip(".")).lower()
    if fmt == "pptx":
        return validate_pptx(path)
    if fmt in ("docx", "xlsx", "odt", "zip"):
        try:
            with zipfile.ZipFile(path) as z:
                bad = z.testzip()
                if bad:
                    return {"ok": False, "error": f"corrupt member {bad}"}
                if fmt == "docx" and "word/document.xml" not in z.namelist():
                    return {"ok": False, "error": "missing word/document.xml"}
                if fmt == "xlsx" and "xl/workbook.xml" not in z.namelist():
                    return {"ok": False, "error": "missing xl/workbook.xml"}
                return {"ok": True, "format": fmt, "bytes": path.stat().st_size}
        except (zipfile.BadZipFile, OSError) as exc:
            return {"ok": False, "error": str(exc)}
    if fmt == "pdf":
        try:
            data = path.read_bytes()
            ok = data[:5] == b"%PDF-" and b"%%EOF" in data[-2048:] and len(data) > 400
            return {"ok": ok, "format": "pdf", "bytes": len(data),
                    "error": "" if ok else "PDF header or end marker missing"}
        except OSError as exc:
            return {"ok": False, "error": str(exc)}
    if fmt in ("md", "txt", "csv", "json"):
        try:
            text = path.read_text(encoding="utf-8")
            if fmt == "json":
                import json
                json.loads(text)
            return {"ok": True, "format": fmt, "bytes": path.stat().st_size, "chars": len(text)}
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}
    return {"ok": path.exists() and path.stat().st_size > 0, "format": fmt}


def export_document(path, fmt, title, body, *, slides=None, overwrite=False):
    """Create a document in the requested format and validate it by reopening.

    Returns {"ok": True, "path":..., "format":..., ...}. Raises ValueError or
    FileExistsError on failure. Never leaves an invalid file in place.
    """
    path = Path(path)
    fmt = (fmt or path.suffix.lstrip(".")).lower()
    if path.exists() and not overwrite:
        raise FileExistsError(f"{path.name} already exists. Choose a new name or confirm overwrite.")
    path.parent.mkdir(parents=True, exist_ok=True)
    if fmt == "pptx":
        info = pptx_export(path, title, slides if slides is not None else body, overwrite=overwrite)
        info.update({"path": str(path), "format": "pptx"})
        return info
    if fmt == "docx":
        AT.word_export(path, title, body)
    elif fmt == "xlsx":
        AT.sheet_export(path, body)
    elif fmt == "pdf":
        AT.pdf_export(path, title, body)
    elif fmt in ("md", "txt"):
        path.write_text(body if fmt == "txt" else f"# {title}\n\n{body}\n", encoding="utf-8")
    elif fmt == "json":
        import json
        path.write_text(json.dumps({"title": title, "body": body}, ensure_ascii=False, indent=2), encoding="utf-8")
    elif fmt == "csv":
        path.write_text(body, encoding="utf-8")
    else:
        raise ValueError(f"Unsupported document format: {fmt}")
    info = validate_document(path, fmt)
    if not info.get("ok"):
        path.unlink(missing_ok=True)
        raise ValueError(f"{fmt.upper()} validation failed: {info.get('error', 'invalid file')}")
    info.update({"path": str(path), "format": fmt})
    return info
