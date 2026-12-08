# -*- coding: utf-8 -*-
"""FiBu Mate E-Rechnungs-Helfer - Version 1.0.0."""
import os,re,json,hashlib,sqlite3,shutil,uuid,subprocess
from pathlib import Path
from datetime import datetime
from decimal import Decimal,InvalidOperation
import tkinter as tk
from tkinter import ttk,filedialog,messagebox
import fitz
from lxml import etree
from openpyxl import load_workbook
try: import pikepdf
except Exception: pikepdf=None

MODULE_VERSION="1.0.0"
NAVY="#183B5B";BLUE="#0F6CBD";BG="#E9EFF6";GREEN="#DFF0D8";RED="#F8D7DA";GRAY="#E5E7EB"
DB_DEFAULT=Path(r"G:\BUC\FM Anwendung\Fibu_Mate_Doc\Database\e_rechnungs_helfer.sqlite3")
CFG_DEFAULT=Path(r"G:\BUC\FM Anwendung\Fibu_Mate_Doc\Database\e_rechnungs_helfer_config.json")
DEFAULT_CFG={"supported_company_code":"0100","supported_company_name":"INTERSPORT Deutschland eG","original_invoice_path":r"G:\BUC\FM Anwendung\Rechnungsarchiv\Original-Rechnungen","zugferd_output_path":r"G:\BUC\FM Anwendung\Rechnungsarchiv\E-Rechnungen_erzeugt","test_output_path":r"G:\BUC\FM Anwendung\Rechnungsarchiv\Test_E-Rechnungs-Helfer","recipient_database_path":r"G:\BUC\FM Anwendung\Rechnungsarchiv\E_Rechnung_Empfaenger.xlsx","sender_email":"matthias.wagner@intersport.de","outlook_mode":"display","seller":{"name":"INTERSPORT Deutschland eG","street":"Wannenäckerstraße 50","postcode":"74078","city":"Heilbronn","country":"DE","vat_id":"DE145787599","email":"info@intersport.de","phone":"07131 288-0","iban":"DE04620500000000025470","bic":"HEISDE66XXX"}}

def _fallback(path):
 p=Path(path)
 if os.name!='nt' and str(p).startswith('G:'): return Path.home()/"FibuMate_EInvoice_Test"/p.name
 return p

def load_cfg():
 p=_fallback(CFG_DEFAULT);p.parent.mkdir(parents=True,exist_ok=True)
 if p.exists():
  try:return {**DEFAULT_CFG,**json.loads(p.read_text(encoding='utf-8'))}
  except Exception:pass
 p.write_text(json.dumps(DEFAULT_CFG,ensure_ascii=False,indent=2),encoding='utf-8');return dict(DEFAULT_CFG)
def save_cfg(c):
 p=_fallback(CFG_DEFAULT);p.parent.mkdir(parents=True,exist_ok=True);p.write_text(json.dumps(c,ensure_ascii=False,indent=2),encoding='utf-8')
def _db():
 p=_fallback(DB_DEFAULT);p.parent.mkdir(parents=True,exist_ok=True);con=sqlite3.connect(p);con.row_factory=sqlite3.Row
 con.executescript('''CREATE TABLE IF NOT EXISTS batches(id TEXT PRIMARY KEY,kind TEXT,status TEXT,created_at TEXT,created_by TEXT,total INTEGER DEFAULT 0,success INTEGER DEFAULT 0,failed INTEGER DEFAULT 0);CREATE TABLE IF NOT EXISTS invoices(id TEXT PRIMARY KEY,batch_id TEXT,seq INTEGER,source_path TEXT,source_hash TEXT,invoice_no TEXT,invoice_date TEXT,creditor_no TEXT,recipient TEXT,postcode_city TEXT,user_name TEXT,doc_type TEXT,net TEXT,vat TEXT,gross TEXT,tax_rates TEXT,status TEXT,error TEXT,zugferd_path TEXT,email TEXT,draft_status TEXT,created_at TEXT);CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT,entity_type TEXT,entity_id TEXT,action TEXT,details TEXT,created_at TEXT,created_by TEXT);CREATE TABLE IF NOT EXISTS counters(year INTEGER,kind TEXT,value INTEGER,PRIMARY KEY(year,kind));''');con.commit();return con
def next_batch(kind,user):
 con=_db();y=datetime.now().year;con.execute('BEGIN IMMEDIATE');r=con.execute('SELECT value FROM counters WHERE year=? AND kind=?',(y,kind)).fetchone();v=(r['value'] if r else 0)+1;con.execute('INSERT OR REPLACE INTO counters VALUES(?,?,?)',(y,kind,v));bid=f"{kind}-{y}-{v:06d}";con.execute('INSERT INTO batches VALUES(?,?,?,?,?,?,?,?)',(bid,kind,'ANGELEGT',datetime.now().isoformat(timespec='seconds'),user,0,0,0));con.commit();con.close();return bid
def audit(et,eid,action,details,user):
 con=_db();con.execute('INSERT INTO audit(entity_type,entity_id,action,details,created_at,created_by) VALUES(?,?,?,?,?,?)',(et,eid,action,json.dumps(details,ensure_ascii=False),datetime.now().isoformat(timespec='seconds'),user));con.commit();con.close()
def de(s):
 try:return Decimal(str(s).replace('.','').replace(',','.'))
 except:return Decimal('0')
def money(text,label):
 m=re.search(label+r'\s+([\d\.]+,\d{2})\s*EUR',text,re.I);return de(m.group(1)) if m else Decimal('0')
def parse_pdf(path):
 doc=fitz.open(path);text='\n'.join(p.get_text('text') for p in doc);norm=' '.join(text.split())
 nums=list(dict.fromkeys(re.findall(r'(?:Rechnung|Rechnungsnummer:)\s*(\d{5,12})',norm,re.I)))
 if len(nums)!=1:raise ValueError('Keine eindeutige Rechnungsnummer oder Sammel-PDF erkannt.')
 if 'INTERSPORT Deutschland eG' not in norm:raise ValueError('Nicht unterstützte Gesellschaft. Version 1 unterstützt nur IDE/BuKr 0100.')
 inv=nums[0];date=(re.search(r'Rechnungsdatum:\s*(\d{2}\.\d{2}\.\d{4})',norm,re.I) or re.search(r'Datum:\s*(\d{2}\.\d{2}\.\d{4})',norm,re.I))
 cred=re.search(r'(?:Kundennummer|Kreditorennummer|Lieferantennummer|Partnernummer)\s*:\s*([A-Za-z0-9-]+)',norm,re.I)
 if not date or not cred:raise ValueError('Rechnungsdatum oder Kreditorennummer nicht eindeutig erkannt.')
 first=text.splitlines();company_idx=next((i for i,x in enumerate(first) if 'INTERSPORT Deutschland eG' in x),0);recipient=[]
 for x in first[company_idx+1:company_idx+7]:
  x=x.strip()
  if x and not re.search(r'Seite|Ansprechpartner|Rechnungsdatum|Durchwahl',x,re.I):recipient.append(x)
 recipient_name=recipient[0] if recipient else ''
 pc='';
 for x in recipient:
  m=re.search(r'\b(\d{5})\s+(.+)',x)
  if m:pc=f'{m.group(1)} {m.group(2)}';break
 net=money(norm,r'Gesamtbetrag netto') or money(norm,r'(?:Summe netto|Rechnungsbetrag)');vat=Decimal('0');
 for m in re.finditer(r'(\d+(?:,\d+)?)\s*%\s+Mehrwertsteuer auf\s+[\d\.]+,\d{2}\s*EUR\s+([\d\.]+,\d{2})',norm,re.I):vat+=de(m.group(2))
 if not vat:vat=money(norm,r'zzgl\.\s*(?:0|7|19)%\s*MwSt\.?')
 gross=money(norm,r'Rechnungsbetrag') or money(norm,r'Gesamtbetrag');doc_type='GUTSCHRIFT' if re.search(r'\bGutschrift\b',norm,re.I) and not re.search(r'mit der Gutschrift',norm,re.I) else 'RECHNUNG'
 rates=sorted(set(re.findall(r'\b(0|7|19)\s*%',norm)))
 if not rates:rates=['19']
 return {'invoice_no':inv,'invoice_date':date.group(1),'creditor_no':cred.group(1).strip(),'recipient':recipient_name,'postcode_city':pc,'net':str(net),'vat':str(vat),'gross':str(gross),'tax_rates':rates,'doc_type':doc_type,'pages':len(doc),'text':text}
def recipient_lookup(cfg,creditor):
 p=Path(cfg['recipient_database_path'])
 if not p.exists():return None,'Empfängerdatenbank nicht gefunden.'
 wb=load_workbook(p,read_only=True,data_only=True);ws=wb['0100 - IDE'];hits=[]
 for row in ws.iter_rows(min_row=4,values_only=True):
  if row[0] is None:continue
  val=str(row[0]).strip()
  if val==str(creditor).strip() and str(row[4] or '').strip().lower()=='ja':hits.append(row)
 if len(hits)!=1:return None,('Kein aktiver Empfänger' if not hits else 'Mehrere aktive Empfänger')+' für Kreditorennummer.'
 r=hits[0];return {'name':str(r[1] or ''),'email':str(r[2] or ''),'cc':str(r[3] or '')},''
def xml_invoice(data,cfg):
 ns='urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100';r=etree.Element('{%s}CrossIndustryInvoice'%ns,nsmap={'rsm':ns});ctx=etree.SubElement(r,'ExchangedDocumentContext');etree.SubElement(ctx,'GuidelineSpecifiedDocumentContextParameter').text='urn:cen.eu:en16931:2017';doc=etree.SubElement(r,'ExchangedDocument');etree.SubElement(doc,'ID').text=data['invoice_no'];etree.SubElement(doc,'TypeCode').text='381' if data['doc_type']=='GUTSCHRIFT' else '380';etree.SubElement(doc,'IssueDateTime').text=data['invoice_date'];tx=etree.SubElement(r,'SupplyChainTradeTransaction');agree=etree.SubElement(tx,'ApplicableHeaderTradeAgreement');seller=etree.SubElement(agree,'SellerTradeParty');etree.SubElement(seller,'Name').text=cfg['seller']['name'];buyer=etree.SubElement(agree,'BuyerTradeParty');etree.SubElement(buyer,'Name').text=data['recipient'];etree.SubElement(buyer,'ID').text=data['creditor_no'];sett=etree.SubElement(tx,'ApplicableHeaderTradeSettlement');etree.SubElement(sett,'InvoiceCurrencyCode').text='EUR';tot=etree.SubElement(sett,'SpecifiedTradeSettlementHeaderMonetarySummation');etree.SubElement(tot,'TaxBasisTotalAmount',currencyID='EUR').text=f"{Decimal(data['net']):.2f}";etree.SubElement(tot,'TaxTotalAmount',currencyID='EUR').text=f"{Decimal(data['vat']):.2f}";etree.SubElement(tot,'GrandTotalAmount',currencyID='EUR').text=f"{Decimal(data['gross']):.2f}";return etree.tostring(r,xml_declaration=True,encoding='UTF-8',pretty_print=True)
def make_zugferd(src,dst,data,cfg):
 if pikepdf is None:raise RuntimeError('pikepdf fehlt.')
 xml=xml_invoice(data,cfg);dst.parent.mkdir(parents=True,exist_ok=True)
 with pikepdf.open(src) as pdf:
  pdf.attachments['factur-x.xml']=xml;pdf.docinfo['/Title']=f"ZUGFeRD {data['invoice_no']}";pdf.save(dst)
 with pikepdf.open(dst) as chk:
  if 'factur-x.xml' not in chk.attachments:raise RuntimeError('XML-Einbettung fehlgeschlagen.')
 return xml
class PDFView(tk.Frame):
 def __init__(self,parent):super().__init__(parent,bg='white');self.canvas=tk.Canvas(self,bg='#EFEFEF');self.canvas.pack(fill='both',expand=True);self.path=None;self.page=0;self.zoom=1.0;self.img=None;self.canvas.bind('<MouseWheel>',self._wheel)
 def set(self,path):self.path=path;self.page=0;self.zoom=1;self.draw()
 def _wheel(self,e):self.zoom=max(.4,min(3,self.zoom*(1.12 if e.delta>0 else .89)));self.draw()
 def draw(self):
  if not self.path:return
  try:
   from PIL import Image,ImageTk
   d=fitz.open(self.path);pix=d[self.page].get_pixmap(matrix=fitz.Matrix(self.zoom,self.zoom),alpha=False);im=Image.frombytes('RGB',[pix.width,pix.height],pix.samples);self.img=ImageTk.PhotoImage(im);self.canvas.delete('all');self.canvas.create_image(8,8,anchor='nw',image=self.img);self.canvas.config(scrollregion=self.canvas.bbox('all'))
  except Exception as e:self.canvas.delete('all');self.canvas.create_text(20,20,anchor='nw',text=str(e))
class App:
 def __init__(self,host):
  self.host=host;self.user=getattr(host,'current_user_display',None) or getattr(host,'current_user_key','Benutzer');self.cfg=load_cfg();self.items=[];self.win=tk.Toplevel(host.root);self.win.title('FiBu Mate E-Rechnungs-Helfer');self.win.state('zoomed');self.win.protocol('WM_DELETE_WINDOW',self.close);self.show_home()
 def clear(self):
  for w in self.win.winfo_children():w.destroy()
 def header(self,title):
  h=tk.Frame(self.win,bg=NAVY,height=58);h.pack(fill='x');tk.Label(h,text='FiBu Mate E-Rechnungs-Helfer',bg=NAVY,fg='white',font=('Segoe UI',18,'bold')).pack(side='left',padx=20,pady=12);tk.Label(h,text=title,bg=NAVY,fg='#CFE4F5',font=('Segoe UI',12)).pack(side='left');tk.Button(h,text='Startseite',command=self.show_home).pack(side='right',padx=16)
 def tile(self,p,title,text,cmd):
  f=tk.Frame(p,bg='white',bd=1,relief='solid',width=330,height=180);f.pack_propagate(False);tk.Label(f,text=title,bg='white',fg=NAVY,font=('Segoe UI',18,'bold')).pack(anchor='w',padx=18,pady=(18,8));tk.Label(f,text=text,bg='white',justify='left',font=('Segoe UI',12)).pack(anchor='w',padx=18);tk.Button(f,text='Öffnen',command=cmd,bg=BLUE,fg='white',bd=0,padx=18,pady=7).pack(anchor='w',padx=18,pady=14);return f
 def counts(self):
  con=_db();a=con.execute("SELECT COUNT(*) c FROM invoices WHERE status='VALIDIERT'").fetchone()['c'];d=con.execute("SELECT COUNT(*) c FROM invoices WHERE draft_status='ENTWURF_ERSTELLT'").fetchone()['c'];b=con.execute("SELECT COUNT(*) c FROM batches").fetchone()['c'];con.close();return a,d,b
 def show_home(self):
  self.clear();self.header('Startseite');a,d,b=self.counts();p=tk.Frame(self.win,bg=BG);p.pack(fill='both',expand=True,padx=45,pady=45)
  for i,(t,x,c) in enumerate([('Konvertierung',f'Arbeitskorb: {len(self.items)}\nValidierte Rechnungen: {a}',self.show_conversion),('Versand',f'Versandbereit: {a}\nOutlook-Entwürfe: {d}',self.show_shipping),('Audit',f'Gespeicherte Batches: {b}',self.show_audit),('Einstellungen','Pfade, Stammdaten und Versender',self.show_settings)]):self.tile(p,t,x,c).grid(row=i//2,column=i%2,padx=20,pady=20,sticky='nsew')
  p.grid_columnconfigure((0,1),weight=1);p.grid_rowconfigure((0,1),weight=1)
 def table(self,parent,cols):
  tr=ttk.Treeview(parent,columns=cols,show='headings');
  for c,w in cols:tr.heading(c,text=c);tr.column(c,width=w,anchor='w')
  tr.pack(fill='both',expand=True);return tr
 def show_conversion(self):
  self.clear();self.header('Konvertierung');bar=tk.Frame(self.win,bg=BG);bar.pack(fill='x',padx=12,pady=8);tk.Button(bar,text='PDFs importieren',command=self.import_files).pack(side='left',padx=4);tk.Button(bar,text='Entfernen',command=self.remove).pack(side='left',padx=4);tk.Button(bar,text='Konvertierung starten',command=self.convert,bg='#B7E1CD').pack(side='left',padx=4)
  self.conv=self.table(self.win,[('#',45),('RE-Nr.',110),('RE-Datum',100),('RE-Empfänger',260),('PLZ + Ort',180),('Benutzer',180),('Kreditorennummer',130),('Netto',100),('USt',90),('Brutto',100),('Status',150),('Fehler/Warnung',320)]);self.refresh_conv()
 def refresh_conv(self):
  if not hasattr(self,'conv'):return
  self.conv.delete(*self.conv.get_children())
  for i,x in enumerate(self.items,1):self.conv.insert('', 'end',iid=x['id'],values=(i,x.get('invoice_no'),x.get('invoice_date'),x.get('recipient'),x.get('postcode_city'),self.user,x.get('creditor_no'),x.get('net'),x.get('vat'),x.get('gross'),x.get('status'),x.get('error')))
 def import_files(self):
  for p in filedialog.askopenfilenames(filetypes=[('PDF','*.pdf')]):
   try:d=parse_pdf(p);d.update(id=uuid.uuid4().hex,path=p,status='IMPORTIERT',error='');self.items.append(d)
   except Exception as e:self.items.append({'id':uuid.uuid4().hex,'path':p,'status':'NICHT_UNTERSTÜTZT','error':str(e)})
  self.refresh_conv()
 def remove(self):
  ids=set(self.conv.selection());self.items=[x for x in self.items if x['id'] not in ids];self.refresh_conv()
 def convert(self):
  selected=[x for x in self.items if x.get('status')=='IMPORTIERT']
  if not selected:return messagebox.showwarning('E-Rechnungs-Helfer','Keine importierten Rechnungen vorhanden.')
  bid=next_batch('KB',self.user);base=_fallback(Path(self.cfg['test_output_path'])/bid/'ZUGFeRD');ok=bad=0;con=_db()
  for seq,x in enumerate(selected,1):
   try:
    rec,err=recipient_lookup(self.cfg,x['creditor_no']);
    if err:raise ValueError(err)
    dst=base/f"{x['invoice_no']}_{x['doc_type']}_ZUGFeRD.pdf";make_zugferd(Path(x['path']),dst,x,self.cfg);x.update(status='VALIDIERT',zugferd_path=str(dst),email=rec['email'],error='');ok+=1
   except Exception as e:x.update(status='FEHLERHAFT',error=str(e));bad+=1
   con.execute('INSERT OR REPLACE INTO invoices VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',(x['id'],bid,seq,x.get('path'),hashlib.sha256(Path(x['path']).read_bytes()).hexdigest(),x.get('invoice_no'),x.get('invoice_date'),x.get('creditor_no'),x.get('recipient'),x.get('postcode_city'),self.user,x.get('doc_type'),x.get('net'),x.get('vat'),x.get('gross'),json.dumps(x.get('tax_rates')),x.get('status'),x.get('error'),x.get('zugferd_path'),x.get('email'),'OFFEN',datetime.now().isoformat(timespec='seconds')))
  con.execute('UPDATE batches SET status=?,total=?,success=?,failed=? WHERE id=?',('ABGESCHLOSSEN' if not bad else 'ABGESCHLOSSEN_MIT_FEHLERN',len(selected),ok,bad,bid));con.commit();con.close();audit('batch',bid,'CONVERTED',{'success':ok,'failed':bad},self.user);self.refresh_conv();messagebox.showinfo('E-Rechnungs-Helfer',f'{bid}: {ok} erfolgreich, {bad} fehlerhaft.')
 def show_shipping(self):
  self.clear();self.header('Versand');top=tk.Frame(self.win,bg=BG);top.pack(fill='x',padx=10,pady=6);tk.Button(top,text='Outlook-Entwurf öffnen',command=self.create_draft,bg='#B7E1CD').pack(side='left')
  pan=tk.PanedWindow(self.win,orient='vertical',sashwidth=6);pan.pack(fill='both',expand=True);tf=tk.Frame(pan);pan.add(tf,height=280);self.ship=self.table(tf,[('Konvertierungs-Batch',160),('RE-Nr.',110),('RE-Datum',100),('RE-Empfänger',240),('PLZ + Ort',170),('Benutzer',170),('E-Mail',240),('Status',130)]);self.ship.bind('<<TreeviewSelect>>',self.ship_select)
  pv=tk.PanedWindow(pan,orient='horizontal',sashwidth=5);pan.add(pv);l=tk.LabelFrame(pv,text='Vorschau Original-PDF');r=tk.LabelFrame(pv,text='Vorschau E-Rechnung');pv.add(l);pv.add(r);self.left=PDFView(l);self.left.pack(fill='both',expand=True);self.right=PDFView(r);self.right.pack(fill='both',expand=True)
  con=_db();rows=con.execute("SELECT * FROM invoices WHERE status='VALIDIERT' ORDER BY created_at DESC").fetchall();con.close();self.ship_rows={r['id']:dict(r) for r in rows}
  for r in rows:self.ship.insert('','end',iid=r['id'],values=(r['batch_id'],r['invoice_no'],r['invoice_date'],r['recipient'],r['postcode_city'],r['user_name'],r['email'],r['draft_status']))
 def ship_select(self,e=None):
  s=self.ship.selection();
  if s:
   r=self.ship_rows[s[0]];self.left.set(r['source_path']);self.right.set(r['zugferd_path'])
 def create_draft(self):
  s=self.ship.selection();
  if not s:return
  r=self.ship_rows[s[0]]
  try:
   import win32com.client
   ol=win32com.client.Dispatch('Outlook.Application');mail=ol.CreateItem(0);mail.To=r['email'];mail.Subject=f"E-Rechnung {r['invoice_no']} - INTERSPORT Deutschland eG";mail.Body=f"Guten Tag,\n\nanbei erhalten Sie unsere Rechnung {r['invoice_no']} vom {r['invoice_date']} im ZUGFeRD-Format.\n\nMit freundlichen Grüßen\nINTERSPORT Deutschland eG";mail.Attachments.Add(r['zugferd_path']);mail.Display();con=_db();con.execute("UPDATE invoices SET draft_status='ENTWURF_GEÖFFNET' WHERE id=?",(r['id'],));con.commit();con.close();audit('invoice',r['id'],'OUTLOOK_DRAFT_OPENED',{'to':r['email']},self.user)
  except Exception as e:messagebox.showerror('Outlook',str(e))
 def show_audit(self):
  self.clear();self.header('Audit');tr=self.table(self.win,[('Batch',170),('Art',90),('Status',190),('Erstellt',170),('Benutzer',180),('Gesamt',80),('Erfolgreich',90),('Fehler',80)]);con=_db();rows=con.execute('SELECT * FROM batches ORDER BY created_at DESC').fetchall();con.close();
  for r in rows:tr.insert('','end',values=(r['id'],r['kind'],r['status'],r['created_at'],r['created_by'],r['total'],r['success'],r['failed']))
 def show_settings(self):
  self.clear();self.header('Einstellungen');f=tk.Frame(self.win,bg=BG);f.pack(fill='both',expand=True,padx=30,pady=25);self.vars={}
  fields=[('Original-Rechnungen','original_invoice_path'),('ZUGFeRD-Ausgabe','zugferd_output_path'),('Testausgabe','test_output_path'),('Empfängerdatenbank','recipient_database_path'),('Versender-E-Mail','sender_email')]
  for i,(label,key) in enumerate(fields):tk.Label(f,text=label,bg=BG,font=('Segoe UI',11,'bold')).grid(row=i,column=0,sticky='w',pady=8);v=tk.StringVar(value=self.cfg[key]);self.vars[key]=v;tk.Entry(f,textvariable=v,width=100).grid(row=i,column=1,sticky='ew',padx=10);tk.Button(f,text='...',command=lambda k=key:self.pick_setting(k)).grid(row=i,column=2)
  tk.Button(f,text='Speichern',command=self.save_settings,bg='#B7E1CD',padx=20,pady=7).grid(row=len(fields),column=1,sticky='w',pady=20);f.grid_columnconfigure(1,weight=1)
 def pick_setting(self,key):
  p=filedialog.askopenfilename(filetypes=[('Excel','*.xlsx')]) if key=='recipient_database_path' else filedialog.askdirectory()
  if p:self.vars[key].set(p)
 def save_settings(self):
  for k,v in self.vars.items():self.cfg[k]=v.get().strip();save_cfg(self.cfg);messagebox.showinfo('Einstellungen','Gespeichert.')
 def close(self):
  try:self.win.destroy()
  finally:setattr(self.host,'_e_invoice_window',None)
def render(app):
 w=getattr(app,'_e_invoice_window',None)
 if w:
  try:w.deiconify();w.lift();w.focus_force();return
  except Exception:pass
 ui=App(app);app._e_invoice_window=ui.win;app._e_invoice_ui=ui
