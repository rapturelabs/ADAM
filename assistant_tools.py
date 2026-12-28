"""Optional, local-only tools for the native AI desktop application."""
import ast
import csv
import io
import math
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape
from urllib.parse import urlencode

MAX_XML = 8_000_000
MAX_TEXT = 100_000
WORD = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
SHEET = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
DRAW = "http://schemas.openxmlformats.org/drawingml/2006/main"
REL = "http://schemas.openxmlformats.org/package/2006/relationships"
OFFREL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
CONTENT = "http://schemas.openxmlformats.org/package/2006/content-types"
XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
TRUNCATED = "\n[File preview limited; open the original for remaining content.]"

def limited(s):
    return s if len(s) <= MAX_TEXT else s[:MAX_TEXT] + TRUNCATED

def xml_member(z, name):
    info = z.getinfo(name)
    if info.file_size > MAX_XML:
        raise ValueError("This document section is too large for the lightweight reader.")
    with z.open(info) as f:
        data = f.read(MAX_XML+1)
    if len(data)>MAX_XML: raise ValueError("Document section too large.")
    # Office files do not require declarations or entities. Do not expand them.
    clean=data.replace(b"\x00",b"").upper()
    if b"<!DOCTYPE" in clean or b"<!ENTITY" in clean:
        raise ValueError("Unsupported XML declaration.")
    return ET.fromstring(data)

def text_read(path):
    p=Path(path); suffix=p.suffix.lower()
    if not p.is_file(): raise ValueError("Choose a regular file.")
    if suffix==".pdf":
        cmd=shutil.which("pdftotext")
        if not cmd: raise ValueError("PDF reading requires poppler-utils.")
        # Convert one bounded page range to a temporary file; avoid capturing unlimited output.
        with tempfile.TemporaryDirectory() as td:
            dest=Path(td)/"preview.txt"
            result=subprocess.run([cmd,"-f","1","-l","20","-layout",str(p.absolute()),str(dest)],capture_output=True,timeout=30)
            if result.returncode: raise ValueError("Could not extract PDF text (encrypted or unsupported PDF).")
            with dest.open("rb") as f: data=f.read(MAX_TEXT*4)
        text=data.decode("utf-8",errors="replace").strip()
        if not text: raise ValueError("No selectable PDF text found. Scanned PDFs require OCR.")
        return limited(text)+"\n[PDF preview: first 20 pages at most.]"
    if suffix in (".docx",".odt",".pptx",".xlsx"):
        with zipfile.ZipFile(p) as z:
            if suffix==".docx":
                root=xml_member(z,"word/document.xml")
                return limited("\n".join("".join(t.text or "" for t in para.iter("{"+WORD+"}t")) for para in root.iter("{"+WORD+"}p")))
            if suffix==".odt":
                root=xml_member(z,"content.xml")
                ns="{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
                return limited("\n".join("".join(e.itertext()) for e in root.iter() if e.tag in (ns+"p",ns+"h")))
            if suffix==".pptx":
                slides=sorted((n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide[0-9]+\.xml",n)),key=lambda n:int(re.search(r"(\d+)\.xml",n).group(1)))
                out=[]
                for i,n in enumerate(slides[:50],1):
                    root=xml_member(z,n)
                    out.append(f"Slide {i}\n"+"\n".join(t.text or "" for t in root.iter("{"+DRAW+"}t")))
                    if sum(map(len,out))>MAX_TEXT: break
                return limited("\n\n".join(out))+"\n[Slide text only; up to 50 slides.]"
            shared=[]
            if "xl/sharedStrings.xml" in z.namelist():
                root=xml_member(z,"xl/sharedStrings.xml")
                shared=["".join(t.text or "" for t in el.iter("{"+SHEET+"}t")) for el in root.iter("{"+SHEET+"}si")]
            ns="{"+SHEET+"}"
            worksheets=sorted((n for n in z.namelist() if re.fullmatch(r"xl/worksheets/sheet[0-9]+\.xml",n)),key=lambda n:int(re.search(r"(\d+)\.xml",n).group(1)))
            out=[]
            for name in worksheets[:20]:
                root=xml_member(z,name); out.append(name.rsplit("/",1)[-1])
                for row in list(root.iter(ns+"row"))[:500]:
                    cells=[]
                    for c in list(row.iter(ns+"c"))[:60]:
                        v=c.findtext(ns+"v",default="")
                        if c.get("t")=="s":
                            try: v=shared[int(v)]
                            except (ValueError,IndexError): v=""
                        elif c.get("t")=="inlineStr": v="".join(t.text or "" for t in c.iter(ns+"t"))
                        if c.find(ns+"f") is not None: v="[cached value] "+v
                        cells.append(f"{c.get('r','?')}: {v}")
                    out.append(" | ".join(cells))
                    if sum(map(len,out))>MAX_TEXT: break
                if sum(map(len,out))>MAX_TEXT: break
            return limited("\n".join(out))+"\n[Spreadsheet preview: up to 20 sheets, 500 rows and 60 cells per row. Formulas not executed.]"
    if suffix not in (".txt",".md",".csv",".json",".py",".log",".tsv",".xml",".html",".sh"):
        raise ValueError("Supported: PDF, DOCX, ODT, PPTX, XLSX and common text formats.")
    with p.open("rb") as f: raw=f.read(MAX_TEXT*4+1)
    return limited(raw.decode("utf-8-sig",errors="replace"))

def xtext(s):
    # XML 1.0 excludes these control characters, even when escaped.
    return escape(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]","",str(s)))

def write_zip(path, entries):
    path=Path(path)
    with tempfile.NamedTemporaryFile(dir=path.parent,prefix=".office-",delete=False) as f: tmp=Path(f.name)
    try:
        with zipfile.ZipFile(tmp,"w",zipfile.ZIP_DEFLATED) as z:
            for n,data in entries.items(): z.writestr(n,data)
        os.replace(tmp,path)
    finally: tmp.unlink(missing_ok=True)

def word_export(path,title,body):
    paras=[f'<w:p><w:r><w:rPr><w:b/><w:sz w:val="36"/></w:rPr><w:t xml:space="preserve">{xtext(title)}</w:t></w:r></w:p>']
    for line in body.splitlines():
        m=re.match(r"^(#{1,4})\s+(.*)$",line)
        content=m.group(2) if m else line
        style='<w:rPr><w:b/><w:sz w:val="28"/></w:rPr>' if m else ""
        paras.append(f'<w:p><w:r>{style}<w:t xml:space="preserve">{xtext(content)}</w:t></w:r></w:p>')
    write_zip(path,{
        "[Content_Types].xml":XML+f'<Types xmlns="{CONTENT}"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        "_rels/.rels":XML+f'<Relationships xmlns="{REL}"><Relationship Id="rId1" Type="{OFFREL}/officeDocument" Target="word/document.xml"/></Relationships>',
        "word/document.xml":XML+f'<w:document xmlns:w="{WORD}"><w:body>'+''.join(paras)+'<w:sectPr><w:pgSz w:w="12240" w:h="15840"/><w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440"/></w:sectPr></w:body></w:document>'})

def parse_table(text):
    text=text.strip()
    match=re.fullmatch(r"```(?:csv|tsv)?\s*\n(.*?)\n```",text,re.S|re.I)
    if match: text=match.group(1)
    lines=[x for x in text.splitlines() if x.strip()]
    if len(lines)<2 or len(lines)>501: raise ValueError("Use a table with a header and 1–500 data rows.")
    if lines[0].strip().startswith("|"):
        rows=[[v.strip() for v in line.strip().strip("|").split("|")] for line in lines]
        rows=[row for row in rows if not all(re.fullmatch(r":?-{2,}:?",v) for v in row)]
    else:
        delimiter="\t" if "\t" in lines[0] else ","
        rows=list(csv.reader(io.StringIO(text),delimiter=delimiter,strict=True))
    if not rows or len(rows[0])<2 or len(rows[0])>60 or len(rows)<2 or any(len(x)!=len(rows[0]) for x in rows):
        raise ValueError("Ask the AI for only a valid CSV or Markdown table, with equal-length rows.")
    return rows

def col(n):
    s=""
    while n:
        n,r=divmod(n-1,26); s=chr(65+r)+s
    return s

def sheet_export(path,text):
    rows=parse_table(text)
    output=[]
    for i,row in enumerate(rows,1):
        cells=[]
        for j,value in enumerate(row,1):
            ref=col(j)+str(i)
            # Store cells as text, including anything starting with '='. Never create active formulas.
            cells.append(f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{xtext(value)}</t></is></c>')
        output.append(f'<row r="{i}">'+''.join(cells)+'</row>')
    write_zip(path,{
        "[Content_Types].xml":XML+f'<Types xmlns="{CONTENT}"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>',
        "_rels/.rels":XML+f'<Relationships xmlns="{REL}"><Relationship Id="rId1" Type="{OFFREL}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml":XML+f'<workbook xmlns="{SHEET}" xmlns:r="{OFFREL}"><sheets><sheet name="Data" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels":XML+f'<Relationships xmlns="{REL}"><Relationship Id="rId1" Type="{OFFREL}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
        "xl/worksheets/sheet1.xml":XML+f'<worksheet xmlns="{SHEET}"><sheetData>'+''.join(output)+'</sheetData></worksheet>'})

def pdf_export(path,title,body):
    office=shutil.which("libreoffice") or shutil.which("soffice")
    if not office: raise ValueError("PDF export needs LibreOffice. Word export works without it.")
    path=Path(path)
    with tempfile.TemporaryDirectory() as td:
        folder=Path(td); doc=folder/"answer.docx"; word_export(doc,title,body)
        r=subprocess.run([office,"-env:UserInstallation="+(folder/"profile").as_uri(),"--headless","--convert-to","pdf","--outdir",td,str(doc)],capture_output=True,timeout=60)
        out=folder/"answer.pdf"
        if r.returncode or not out.exists(): raise ValueError("LibreOffice could not create a PDF.")
        # Atomic write from temporary conversion output.
        with tempfile.NamedTemporaryFile(dir=path.parent,prefix=".pdf-",delete=False) as f: tmp=Path(f.name)
        try: shutil.copyfile(out,tmp); os.replace(tmp,path)
        finally: tmp.unlink(missing_ok=True)

def calculate(source):
    if len(source)>200: raise ValueError("Expression too long.")
    tree=ast.parse(source,mode="eval")
    def run(n,depth=0):
        if depth>16: raise ValueError("Expression too complex.")
        if isinstance(n,ast.Constant) and type(n.value) in (int,float): result=n.value
        elif isinstance(n,ast.UnaryOp) and isinstance(n.op,(ast.UAdd,ast.USub)):
            result=run(n.operand,depth+1)*(-1 if isinstance(n.op,ast.USub) else 1)
        elif isinstance(n,ast.BinOp):
            a,b=run(n.left,depth+1),run(n.right,depth+1)
            if isinstance(n.op,ast.Add): result=a+b
            elif isinstance(n.op,ast.Sub): result=a-b
            elif isinstance(n.op,ast.Mult): result=a*b
            elif isinstance(n.op,ast.Div): result=a/b
            elif isinstance(n.op,ast.Mod): result=a%b
            elif isinstance(n.op,ast.Pow) and abs(b)<=16: result=a**b
            else: raise ValueError("Use +, -, *, /, %, ** (exponent at most 16) and parentheses.")
        else: raise ValueError("Only arithmetic is allowed.")
        if type(result) not in (int,float) or abs(result)>1e100 or not math.isfinite(result): raise ValueError("Result outside calculator range.")
        return result
    return run(tree.body)

def health_snapshot():
    import platform
    disk=shutil.disk_usage(Path.home())
    ram={}
    for line in Path("/proc/meminfo").read_text().splitlines():
        name,_,val=line.partition(":")
        if name in ("MemTotal","MemAvailable","SwapTotal","SwapFree"): ram[name]=int(val.split()[0])//1024
    lines=[f"Host: {platform.node()}",f"Kernel: {platform.release()}",f"CPU threads: {os.cpu_count()}",
           f"RAM available: {ram.get('MemAvailable','?')} / {ram.get('MemTotal','?')} MiB",
           f"Swap free: {ram.get('SwapFree','?')} / {ram.get('SwapTotal','?')} MiB",
           f"Home storage free: {disk.free/2**30:.1f} GiB"]
    if shutil.which("sensors"):
        try: lines.append(subprocess.run(["sensors"],capture_output=True,text=True,timeout=3).stdout[:2500])
        except subprocess.SubprocessError: pass
    return "\n".join(lines)

def add_tools(root, menu, bar, *, get_last, get_input, insert, status, busy, theme, make_button, on_close):
    """All file paths and actions are explicitly chosen by the operator."""
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox, simpledialog
    from tkinter.scrolledtext import ScrolledText
    import threading, queue
    events=queue.Queue(); speech=None; running=False
    def error(exc): messagebox.showerror("Assistant tools",str(exc),parent=root)
    def run_task(fn, done):
        nonlocal running
        if running: status.set("A tools operation is already running."); return
        running=True; status.set("Working locally…")
        def worker():
            try: events.put((done,fn(),None))
            except Exception as exc: events.put((done,None,exc))
        threading.Thread(target=worker,daemon=True).start()
    def poll():
        nonlocal running
        while True:
            try: done,value,exc=events.get_nowait()
            except queue.Empty: break
            running=False
            if exc: status.set("Tools operation failed."); error(exc)
            else:
                try: done(value)
                except Exception as e: error(e)
        root.after(120,poll)
    def open_doc():
        if busy(): return
        path=filedialog.askopenfilename(parent=root,filetypes=[("Documents and text","*.pdf *.docx *.odt *.pptx *.xlsx *.txt *.md *.csv *.tsv *.json *.log *.py"),("All files","*")])
        if not path: return
        def show(data):
            win=tk.Toplevel(root); win.title("Document preview — "+Path(path).name); win.geometry("760x570")
            ttk.Label(win,text="Select an excerpt (up to 4,000 UTF-8 bytes), then insert and review it before sending.").pack(fill="x",padx=10,pady=8)
            box=ScrolledText(win,wrap="word",height=20); box.pack(fill="both",expand=True,padx=10,pady=8)
            box.insert("1.0",data); box.configure(state="disabled")
            position=0
            def take(selected=False):
                nonlocal position
                if busy(): return
                if selected:
                    try: excerpt=box.get("sel.first","sel.last").strip()
                    except tk.TclError: error("Select some document text first."); return
                    if len(excerpt.encode())>4000: error("Select a smaller excerpt."); return
                else:
                    if position>=len(data): status.set("End of preview."); return
                    excerpt=data[position:].encode()[:3500].decode(errors="ignore")
                    position+=len(excerpt)
                payload=f"\n\n[Document excerpt: {Path(path).name}]\n{excerpt}\n[/Document excerpt]\n"
                if len((get_input()+payload).encode())>6200:
                    error("The draft is too large. Send or clear it before adding another excerpt.")
                    if not selected: position-=len(excerpt)
                    return
                insert(payload); status.set("Excerpt inserted. Review before sending to the selected model.")
                win.lift()
            actions=ttk.Frame(win); actions.pack(fill="x",padx=10,pady=10)
            ttk.Button(actions,text="Insert selected text",command=lambda:take(True)).pack(side="left")
            ttk.Button(actions,text="Insert next excerpt",command=take).pack(side="left",padx=6)
            ttk.Button(actions,text="Close preview",command=win.destroy).pack(side="right")
            status.set("Local document preview ready.")
        run_task(lambda:text_read(path),show)
    def export_answer(fmt):
        if busy(): return
        body=get_last()
        if not body: error("Generate an answer first."); return
        if fmt=="xlsx":
            try: parse_table(body)
            except Exception as exc: error(exc); return
        path=filedialog.asksaveasfilename(parent=root,initialfile="assistant-answer."+fmt,defaultextension="."+fmt,filetypes=[(fmt.upper(),"*."+fmt)])
        if not path: return
        def export():
            if fmt=="docx": word_export(path,"AI assistant — Draft",body)
            elif fmt=="xlsx": sheet_export(path,body)
            elif fmt=="pdf": pdf_export(path,"AI assistant — Draft",body)
            else: raise ValueError("Unsupported export")
        run_task(export,lambda _:status.set("Saved "+Path(path).name))
    def speak():
        nonlocal speech
        text=get_last()
        if not text: error("Generate an answer first."); return
        cmd=shutil.which("espeak-ng") or shutil.which("espeak")
        if not cmd: error("Offline speech needs eSpeak NG."); return
        stop_speech()
        # Pass text through stdin, not shell arguments. No microphone or online service.
        def play():
            return subprocess.Popen([cmd,"-v","en-us+m3","-s","165","--stdin"],stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            speech=play(); proc=speech
            def feed():
                try: proc.communicate(text[:10000].encode("utf-8"),timeout=600)
                except (OSError,subprocess.SubprocessError): 
                    if proc.poll() is None: proc.terminate()
            threading.Thread(target=feed,daemon=True).start()
            status.set("Speaking locally (male synthetic voice).")
        except OSError as exc: error(exc)
    def stop_speech():
        nonlocal speech
        if speech and speech.poll() is None: speech.terminate()
        speech=None
    def calculator():
        expr=simpledialog.askstring("Calculator","Enter an arithmetic expression, e.g. (285 * 5) / 3",parent=root)
        if expr is None: return
        try:
            result=calculate(expr); val=f"{expr} = {result}"
            if messagebox.askyesno("Calculator",val+"\n\nInsert result into the draft?",parent=root) and not busy(): insert("\n"+val+"\n")
        except Exception as exc: error(exc)
    def system_info():
        if busy(): return
        def show(data):
            if messagebox.askyesno("Local system snapshot",data+"\n\nInsert this read-only report into the draft?",parent=root) and not busy(): insert("\n"+data+"\n")
            status.set("System snapshot collected.")
        run_task(health_snapshot,show)
    def search_web():
        query=simpledialog.askstring("Web search","Enter only the search terms you want to send to your browser:",parent=root)
        if not query or not query.strip(): return
        if not messagebox.askyesno("Open web search","Send the entered search terms to DuckDuckGo in your default browser? Chat history is not sent.",parent=root): return
        if not shutil.which("xdg-open"): error("Default browser launcher unavailable."); return
        subprocess.Popen(["xdg-open","https://duckduckgo.com/?"+urlencode({"q":query})],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        status.set("Browser search opened. Paste relevant source text into the chat yourself.")
    m=tk.Menu(menu,tearoff=False)
    for title,fn in [
        ("Open document / PDF",open_doc),("Export last answer to Word (.docx)",lambda:export_answer("docx")),
        ("Export last table to Excel (.xlsx)",lambda:export_answer("xlsx")),("Export last answer to PDF",lambda:export_answer("pdf")),
        ("Read last answer aloud",speak),("Stop voice",stop_speech),("Calculator",calculator),
        ("System snapshot (read only)",system_info),("Open web search in browser",search_web)]:
        m.add_command(label=title,command=fn)
    menu.add_cascade(label="Tools",menu=m)
    make_button(bar,"Documents",open_doc).pack(side="left",padx=3)
    from voice_ui import add_voice
    add_voice(root,menu,bar,get_last,insert,status,busy,make_button,on_close)
    # Keep voice in the menu to avoid crowding small displays.
    on_close.append(stop_speech)
    root.after(120,poll)

def self_test():
    with tempfile.TemporaryDirectory() as td:
        p=Path(td)
        word_export(p/"test.docx","Title","## Heading\nHello & <world> \u00e9")
        assert "Hello & <world> \u00e9" in text_read(p/"test.docx")
        with zipfile.ZipFile(p/"test.docx") as z:
            for n in z.namelist(): ET.fromstring(z.read(n))
        sheet_export(p/"test.xlsx","Name,Value\nMarkel,12\nFormula,=1+2")
        assert "Markel" in text_read(p/"test.xlsx") and "=1+2" in text_read(p/"test.xlsx")
        with zipfile.ZipFile(p/"test.xlsx") as z:
            for n in z.namelist(): ET.fromstring(z.read(n))
            assert b'<f>' not in z.read("xl/worksheets/sheet1.xml")
        assert parse_table("|A|B|\n|---|---|\n|a|b|")==[["A","B"],["a","b"]]
        assert calculate("(285 * 5)/3")==475
        for bad in ("__import__('os')","2**999999","[1]","10/0"):
            try: calculate(bad)
            except Exception: pass
            else: raise AssertionError(bad)
    print("PASS: Word/Excel creation and readback, Office XML validation, safe arithmetic.")
if __name__=="__main__": self_test()
