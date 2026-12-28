import json, subprocess, threading, tempfile, queue, os, signal
from pathlib import Path
import tkinter as tk
from tkinter import ttk,messagebox
V=Path(__file__).parent/'voice'
VOICES=['en_US-ryan-medium','en_GB-alan-medium']
def add_voice(root,menu,bar,get_last,insert,status,busy,make_button,on_close):
 cfg=V/'settings.json'; s={'voice':VOICES[0 if 'adam-native' in str(V) else 1],'speed':1.0,'volume':1.0,'seconds':8,'auto':False}
 try: s.update(json.loads(cfg.read_text()))
 except (OSError,ValueError): pass
 events=queue.Queue(); proc=None; generation=0; last=get_last(); recording=False
 def stop():
  nonlocal generation,proc,recording
  generation+=1; recording=False
  if proc and proc.poll() is None:
   try: os.killpg(proc.pid,signal.SIGTERM)
   except ProcessLookupError: pass
  proc=None
 def launch(kind,text=''):
  nonlocal proc,recording
  stop(); token=generation; settings=dict(s); recording=kind=='mic'
  status.set('Recording microphone…' if recording else 'Generating natural speech…')
  def worker():
   nonlocal proc
   def run(args,data=None):
    nonlocal proc
    if token!=generation: raise InterruptedError()
    proc=subprocess.Popen(args,stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
    p=proc; out,err=p.communicate(data,timeout=180)
    if p.returncode: raise RuntimeError(err.decode(errors='replace')[-500:] or 'Audio command failed')
    return out.decode(errors='replace')
   try:
    with tempfile.TemporaryDirectory() as tmp:
     wav=str(Path(tmp)/'audio.wav'); py=str(V/'venv/bin/python'); script=str(V/'worker.py')
     if kind=='mic':
      run(['arecord','-q','-D','default','-f','S16_LE','-r','16000','-c','1','-d',str(settings['seconds']),wav]); result=run([py,script,'mic',wav]); events.put((token,'text',result))
     else:
      run([py,script,'speak',settings['voice'],str(1/settings['speed']),str(settings['volume']),wav],text[:10000].encode()); run(['aplay','-q',wav]); events.put((token,'done','Voice finished.'))
   except Exception as e: events.put((token,'error',str(e)))
  threading.Thread(target=worker,daemon=True).start()
 def speak():
  text=get_last()
  if text: launch('speak',text)
  else: status.set('Generate an answer first.')
 def mic():
  if not busy(): launch('mic')
 def settings():
  win=tk.Toplevel(root); win.title('Voice settings'); win.transient(root)
  voice=tk.StringVar(value=s['voice']); speed=tk.DoubleVar(value=s['speed']); volume=tk.DoubleVar(value=s['volume']); seconds=tk.IntVar(value=s['seconds']); auto=tk.BooleanVar(value=s['auto'])
  ttk.Label(win,text='Male voice: Ryan (US) / Alan (UK)').pack(padx=16,pady=8); ttk.Combobox(win,textvariable=voice,values=VOICES,state='readonly',width=30).pack()
  for label,var,lo,hi in [('Speed',speed,.65,1.5),('Volume',volume,.1,1.5)]:
   ttk.Label(win,text=label).pack(); tk.Scale(win,variable=var,from_=lo,to=hi,resolution=.05,orient='horizontal').pack(fill='x',padx=16)
  ttk.Label(win,text='Microphone recording seconds').pack(); ttk.Spinbox(win,from_=3,to=30,textvariable=seconds).pack(); ttk.Checkbutton(win,text='Automatically read new answers',variable=auto).pack(pady=8)
  def save(preview=False):
   try:
    n=seconds.get(); assert 3<=n<=30
    s.update(voice=voice.get(),speed=speed.get(),volume=volume.get(),seconds=n,auto=auto.get()); cfg.write_text(json.dumps(s))
    if preview: launch('speak','Hello Markel. This is your personal offline assistant.')
    else: win.destroy()
   except Exception as e: messagebox.showerror('Voice settings',str(e),parent=win)
  ttk.Button(win,text='Save and preview',command=lambda:save(True)).pack(pady=4); ttk.Button(win,text='Save and close',command=save).pack(pady=8)
 def poll():
  nonlocal last,recording
  while True:
   try: token,kind,value=events.get_nowait()
   except queue.Empty: break
   if token!=generation: continue
   recording=False
   if kind=='text':
    if value and not busy(): insert(value+' '); status.set('Transcript inserted. Review before sending.')
    else: status.set('No speech inserted.')
   elif kind=='error': status.set('Voice error: '+value)
   else: status.set(value)
  text=get_last()
  if text!=last:
   last=text
   if text and s['auto'] and not recording: launch('speak',text)
  root.after(250,poll)
 m=tk.Menu(menu,tearoff=False)
 for label,fn in [('Voice settings',settings),('Read last answer',speak),('Record microphone',mic),('Stop audio',stop)]: m.add_command(label=label,command=fn)
 make_button(bar,'Voice Settings',settings).pack(side='left',padx=3); menu.add_cascade(label='Voice',menu=m); make_button(bar,'Mic',mic).pack(side='left',padx=3); on_close.append(stop); root.after(250,poll)
