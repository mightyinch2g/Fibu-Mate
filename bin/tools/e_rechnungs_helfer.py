# -*- coding: utf-8 -*-
"""FiBu Mate E-Rechnungs-Helfer - Version 1.0.0."""
import os,re,json,hashlib,sqlite3,shutil,uuid,subprocess
from pathlib import Path
from datetime import datetime
from decimal import Decimal,InvalidOperation
import tkinter as tk
from tkinter import ttk,filedialog,messagebox
import pymupdf as fitz
from lxml import etree
from openpyxl import load_workbook
try: import pikepdf
except Exception: pikepdf=None

MODULE_VERSION="1.1.3"
NAVY="#183B5B";BLUE="#0F6CBD";BG="#E9EFF6";GREEN="#DFF0D8";RED="#F8D7DA";GRAY="#E5E7EB"
DB_DEFAULT=Path(r"G:\BUC\FM Anwendung\Fibu_Mate_Doc\Database\e_rechnungs_helfer.sqlite3")
CFG_DEFAULT=Path(r"G:\BUC\FM Anwendung\Fibu_Mate_Doc\Database\e_rechnungs_helfer_config.json")
DEFAULT_CFG={"supported_company_code":"0100","supported_company_name":"INTERSPORT Deutschland eG","original_invoice_path":r"G:\BUC\FM Anwendung\Rechnungsarchiv\Original-Rechnungen","zugferd_output_path":r"G:\BUC\FM Anwendung\Rechnungsarchiv\E-Rechnungen_erzeugt","test_output_path":r"G:\BUC\FM Anwendung\Rechnungsarchiv\Test_E-Rechnungs-Helfer","recipient_database_path":r"G:\BUC\FM Anwendung\Rechnungsarchiv\E_Rechnung_Empfaenger.xlsx","sender_email":"matthias.wagner@intersport.de","outlook_mode":"display","zugferd_profile":"EN16931","require_schematron":True,"mustang_validator_jar":"","seller":{"name":"INTERSPORT Deutschland eG","street":"Wannenäckerstraße 50","postcode":"74078","city":"Heilbronn","country":"DE","vat_id":"DE145787599","email":"info@intersport.de","phone":"07131 288-0","iban":"DE04620500000000025470","bic":"HEISDE66XXX"}}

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
 con.executescript('''CREATE TABLE IF NOT EXISTS batches(id TEXT PRIMARY KEY,kind TEXT,status TEXT,created_at TEXT,created_by TEXT,total INTEGER DEFAULT 0,success INTEGER DEFAULT 0,failed INTEGER DEFAULT 0);CREATE TABLE IF NOT EXISTS invoices(id TEXT PRIMARY KEY,batch_id TEXT,seq INTEGER,source_path TEXT,source_hash TEXT,invoice_no TEXT,invoice_date TEXT,creditor_no TEXT,recipient TEXT,postcode_city TEXT,user_name TEXT,doc_type TEXT,net TEXT,vat TEXT,gross TEXT,tax_rates TEXT,status TEXT,error TEXT,zugferd_path TEXT,email TEXT,draft_status TEXT,created_at TEXT);CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT,entity_type TEXT,entity_id TEXT,action TEXT,details TEXT,created_at TEXT,created_by TEXT);CREATE TABLE IF NOT EXISTS counters(year INTEGER,kind TEXT,value INTEGER,PRIMARY KEY(year,kind));''')
 # Alte Testdatenbanken werden spaltenweise migriert, ohne Daten zu verlieren.
 expected={'draft_status':'TEXT','created_at':'TEXT'}
 existing={r['name'] for r in con.execute('PRAGMA table_info(invoices)').fetchall()}
 for name,typ in expected.items():
  if name not in existing: con.execute(f'ALTER TABLE invoices ADD COLUMN {name} {typ}')
 con.commit();return con
def next_batch(kind,user):
 con=_db();y=datetime.now().year;con.execute('BEGIN IMMEDIATE');r=con.execute('SELECT value FROM counters WHERE year=? AND kind=?',(y,kind)).fetchone();v=(r['value'] if r else 0)+1;con.execute('INSERT OR REPLACE INTO counters VALUES(?,?,?)',(y,kind,v));bid=f"{kind}-{y}-{v:06d}";con.execute('INSERT INTO batches VALUES(?,?,?,?,?,?,?,?)',(bid,kind,'ANGELEGT',datetime.now().isoformat(timespec='seconds'),user,0,0,0));con.commit();con.close();return bid
def audit(et,eid,action,details,user):
 con=_db();con.execute('INSERT INTO audit(entity_type,entity_id,action,details,created_at,created_by) VALUES(?,?,?,?,?,?)',(et,eid,action,json.dumps(details,ensure_ascii=False),datetime.now().isoformat(timespec='seconds'),user));con.commit();con.close()
def de(s):
 try:return Decimal(str(s).replace('.','').replace(',','.'))
 except:return Decimal('0')
def money(text,label):
 m=re.search(label+r'\s+([\d\.]+,\d{2})\s*EUR',text,re.I);return de(m.group(1)) if m else Decimal('0')
UNIT_CODE={'ST':'C62','STD':'HUR','M2':'MTK'}
def _decimal_text(value,places=2):
 return f"{Decimal(str(value)).quantize(Decimal('1.'+'0'*places))}"
def _split_postcode_city(value):
 m=re.match(r'^\s*(\d{4,5})\s+(.+?)\s*$',value or '')
 return (m.group(1),m.group(2)) if m else ('','')
def _pdf_layout_text(doc):
 rows=[]
 for page in doc:
  words=page.get_text('words')
  groups=[]
  for w in sorted(words,key=lambda z:(round(z[1]/3),z[0])):
   y=(w[1]+w[3])/2
   row=next((r for r in groups if abs(r[0]-y)<2.5),None)
   if row is None:row=[y,[]];groups.append(row)
   row[1].append((w[0],w[4]))
  rows.extend(' '.join(t for _,t in sorted(vals)) for _,vals in sorted(groups,key=lambda r:r[0]))
 return '\n'.join(rows)
def _extract_invoice_lines(text):
 """Extrahiert SAP-Positionszeilen; bricht bei unvollständiger Erkennung hart ab."""
 lines=[];pending=None
 row_re=re.compile(r'^\s*(\d{4,18})\s+(.+?)\s+([\d.,]+)\s+(ST|STD|M2)\s+([\d.]+,\d{2})\s+(?:([\d.,]+)\s+)?([\d.]+,\d{2})\s+EUR\s+(0|7|19)%\s*$')
 for raw in text.splitlines():
  line=' '.join(raw.split())
  m=row_re.match(line)
  if m:
   if pending:lines.append(pending)
   material,desc,qty,unit,price,discount,total,rate=m.groups()
   pending={'material':material,'description':desc,'quantity':str(de(qty)),'unit':UNIT_CODE[unit],'unit_label':unit,'unit_price':str(de(price)),'line_total':str(de(total)),'tax_rate':rate,'discount_percent':str(de(discount)) if discount else '0'}
  elif pending and line and not re.search(r'^(Material|Gesamtbetrag|\d+\s*%\s+Mehrwertsteuer|Rechnungsbetrag|Zahlbar|INTERSPORT|Telefon:|Vorstand:|Aufsichtsratsvorsitzender:|Amtsgericht:|Prüfungsverband|Kreissparkasse|BW Bank)',line,re.I):
   if len(line)<100 and not re.search(r'Seite \d+ von|Rechnungsnummer:|Rechnungsdatum:',line,re.I): pending['description']+=' '+line
 if pending:lines.append(pending)
 return lines
def _extract_buyer_address(text):
 ls=[x.strip() for x in text.splitlines()]
 start=next((i for i,x in enumerate(ls) if x.startswith('INTERSPORT Deutschland eG |')),None)
 block=[]
 if start is not None:
  for x in ls[start+1:start+12]:
   if not x or re.search(r'^(Seite|Ansprechpartner|Durchwahl|E-Mail)',x):continue
   block.append(x)
 name=block[0] if block else ''
 pc_idx=next((i for i,x in enumerate(block) if re.search(r'\b\d{5}\s+\S+',x)),None)
 pc=block[pc_idx] if pc_idx is not None else ''
 street=block[pc_idx-1] if pc_idx is not None and pc_idx>0 else ''
 extra=' '.join(block[1:pc_idx-1]) if pc_idx and pc_idx>1 else ''
 postcode,city=_split_postcode_city(pc)
 return {'name':name,'additional_name':extra,'street':street,'postcode':postcode,'city':city,'country':'DE'}
def parse_pdf(path):
 doc=fitz.open(path);plain_text='\n'.join(page.get_text('text') for page in doc);text=_pdf_layout_text(doc);norm=' '.join(text.split())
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
 lines=_extract_invoice_lines(text)
 if not lines:raise ValueError('Keine vollständigen Rechnungspositionen erkannt. ZUGFeRD-Erzeugung gesperrt.')
 line_sum=sum(Decimal(x['line_total']) for x in lines)
 if abs(line_sum-net)>Decimal('0.01'):raise ValueError(f'Positionssumme {line_sum:.2f} stimmt nicht mit Netto {net:.2f} überein.')
 buyer=_extract_buyer_address(plain_text);buyer['vat_id']=(re.search(r'Ihre UST-ID-Nr:?\s*([A-Z]{2}\s*\d+)',norm,re.I).group(1).replace(' ','') if re.search(r'Ihre UST-ID-Nr:?\s*([A-Z]{2}\s*\d+)',norm,re.I) else '')
 return {'invoice_no':inv,'invoice_date':date.group(1),'creditor_no':cred.group(1).strip(),'recipient':recipient_name,'postcode_city':pc,'net':str(net),'vat':str(vat),'gross':str(gross),'tax_rates':rates,'doc_type':doc_type,'pages':len(doc),'text':text,'lines':lines,'buyer':buyer}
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
def _facturx_data(data,cfg):
 """EN-16931-Datenmodell für den offiziellen factur-x XML-Generator."""
 issue=datetime.strptime(data['invoice_date'],'%d.%m.%Y')
 buyer=data['buyer'];seller=cfg['seller'];tax_groups={}
 invoice_lines=[]
 for idx,line in enumerate(data['lines'],1):
  rate=Decimal(line['tax_rate']);base=Decimal(line['line_total'])
  tax_groups[rate]=tax_groups.get(rate,Decimal('0'))+base
  invoice_lines.append({
   'BT-126':str(idx),'BT-127':line['description'],'BT-155':line['material'],
   'BT-153':line['description'],'BT-146':_decimal_text(line['unit_price']),
   'BT-129':str(Decimal(line['quantity'])),'BT-130':line['unit'],
   'BT-131':_decimal_text(line['line_total']),'BT-151':'S' if rate>0 else 'Z',
   'BT-152':str(rate),
  })
 tax_breakdown=[]
 for rate,base in sorted(tax_groups.items()):
  amount=(base*rate/Decimal('100')).quantize(Decimal('0.01'))
  tax_breakdown.append({'BT-116':_decimal_text(base),'BT-117':_decimal_text(amount),
   'BT-118':'S' if rate>0 else 'Z','BT-119':str(rate)})
 flat={
  'BT-1':data['invoice_no'],'BT-2':issue,'BT-3':'381' if data['doc_type']=='GUTSCHRIFT' else '380',
  'BT-5':'EUR','BT-20':'Zahlbar sofort nach Rechnungserhalt ohne Abzug.','BT-23':'S1',
  'BT-27':seller['name'],'BT-31':seller['vat_id'].replace(' ',''),'BT-35':seller['street'],
  'BT-37':seller['city'],'BT-38':seller['postcode'],'BT-40':seller['country'],
  'BT-42':seller.get('phone',''),'BT-43':seller.get('email',''),
  'BT-44':buyer['name'],'BT-45':buyer.get('additional_name',''),'BT-46':{None:data['creditor_no']},
  'BT-48':buyer.get('vat_id',''),'BT-50':buyer['street'],'BT-52':buyer['city'],
  'BT-53':buyer['postcode'],'BT-55':buyer['country'],
  'BT-72':issue,'BT-81':'58','BT-83':data['invoice_no'],'BT-84':seller['iban'].replace(' ',''),
  'BT-85':seller['name'],'BT-86':seller['bic'].replace(' ',''),
  'BG-23':tax_breakdown,'BT-106':_decimal_text(data['net']),'BT-107':'0.00','BT-108':'0.00',
  'BT-109':_decimal_text(data['net']),'BT-110':_decimal_text(data['vat']),'BT-110-1':'EUR',
  'BT-112':_decimal_text(data['gross']),'BT-115':_decimal_text(data['gross']),'BG-25':invoice_lines,
 }
 # Aktuelle und ältere factur-x-Versionen unterscheiden sich bei der erwarteten
 # Gruppierung. Explizite BG-Gruppen verhindern KeyError 'BG-4'.
 flat.update({
  'BG-4':{'BT-27':flat['BT-27'],'BT-31':flat['BT-31'],
          'BG-5':{'BT-35':flat['BT-35'],'BT-37':flat['BT-37'],'BT-38':flat['BT-38'],'BT-40':flat['BT-40']},
          'BG-6':{'BT-42':flat['BT-42'],'BT-43':flat['BT-43']}},
  'BG-7':{'BT-44':flat['BT-44'],'BT-45':flat['BT-45'],'BT-46':flat['BT-46'],'BT-48':flat['BT-48'],
          'BG-8':{'BT-50':flat['BT-50'],'BT-52':flat['BT-52'],'BT-53':flat['BT-53'],'BT-55':flat['BT-55']}},
  'BG-16':{'BT-81':flat['BT-81'],'BT-83':flat['BT-83'],
           'BG-17':[{'BT-84':flat['BT-84'],'BT-85':flat['BT-85'],'BT-86':flat['BT-86']}]},
  'BG-22':{'BT-106':flat['BT-106'],'BT-107':flat['BT-107'],'BT-108':flat['BT-108'],
           'BT-109':flat['BT-109'],'BT-110':flat['BT-110'],'BT-110-1':flat['BT-110-1'],
           'BT-112':flat['BT-112'],'BT-115':flat['BT-115']},
 })
 return flat
def xml_invoice(data,cfg):
 try:
  from facturx import generate_cii_xml
 except Exception as exc:
  raise RuntimeError('factur-x >= 7.8 mit generate_cii_xml wird benötigt.') from exc
 # Der offizielle Generator erzeugt eine zur mitgelieferten XSD passende Reihenfolge und Kardinalität.
 return generate_cii_xml(_facturx_data(data,cfg),level='en16931')
def _validate_pdf_container(path):
 with pikepdf.open(path) as pdf:
  if '/Metadata' not in pdf.Root:raise RuntimeError('PDF/A-XMP-Metadaten fehlen.')
  if '/OutputIntents' not in pdf.Root:raise RuntimeError('PDF/A-OutputIntent fehlt.')
  if '/AF' not in pdf.Root:raise RuntimeError('Associated Files fehlen.')
  if 'factur-x.xml' not in pdf.attachments:raise RuntimeError('factur-x.xml fehlt.')
  rel=getattr(pdf.attachments['factur-x.xml'],'relationship',None)
  if str(rel) not in ('/Alternative','Alternative'):raise RuntimeError(f'AFRelationship ist {rel}, erwartet /Alternative.')
def make_zugferd(src,dst,data,cfg):
 try:
  from facturx import generate_from_file,xml_check_xsd,get_xml_from_pdf
 except Exception as exc:
  raise RuntimeError('factur-x >= 7.8 ist nicht vollständig installiert.') from exc
 xml=xml_invoice(data,cfg);dst.parent.mkdir(parents=True,exist_ok=True)
 xml_check_xsd(xml,flavor='factur-x',level='en16931')
 generate_from_file(str(src),xml,output_pdf_file=str(dst),flavor='factur-x',level='en16931',check_xsd=True,check_schematron=True,lang='de-DE',afrelationship='alternative')
 _name,embedded=get_xml_from_pdf(str(dst),check_xsd=True,check_schematron=True)
 if not embedded:raise RuntimeError('Die eingebettete factur-x.xml konnte nicht erneut gelesen werden.')
 _validate_pdf_container(dst)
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
  self.host=host;self.user=getattr(host,'current_user_display',None) or getattr(host,'current_user_key','Benutzer');self.cfg=load_cfg();self.items=[];self.dirty=False;self.current_view='home';self.win=tk.Toplevel(host.root);self.win.title('FiBu Mate E-Rechnungs-Helfer');self.win.state('zoomed');self.win.protocol('WM_DELETE_WINDOW',self.close);self.win.bind('<Escape>',self.on_escape);self.apply_styles();self.show_home()
 def apply_styles(self):
  style=ttk.Style(self.win)
  style.configure('Treeview',font=('Segoe UI',11),rowheight=34)
  style.configure('Treeview.Heading',font=('Segoe UI',11,'bold'))
  style.configure('TNotebook.Tab',font=('Segoe UI',11,'bold'),padding=(14,8))
 def on_escape(self,event=None):
  # Escape darf niemals Navigation oder Zurücksetzen auslösen.
  return 'break'
 def has_unsaved(self):
  return bool(self.dirty)
 def confirm_leave(self):
  if not self.has_unsaved():return True
  answer=messagebox.askyesnocancel('Ungespeicherte Änderungen','Der Arbeitskorb enthält ungespeicherte Änderungen.\n\nJa = Änderungen verwerfen\nNein/Abbrechen = Ansicht beibehalten')
  if answer is True:self.dirty=False;return True
  return False
 def clear(self):
  for w in self.win.winfo_children():w.destroy()
 def header(self,title):
  h=tk.Frame(self.win,bg=NAVY,height=58);h.pack(fill='x');tk.Label(h,text='FiBu Mate E-Rechnungs-Helfer',bg=NAVY,fg='white',font=('Segoe UI',22,'bold')).pack(side='left',padx=20,pady=12);tk.Label(h,text=title,bg=NAVY,fg='#CFE4F5',font=('Segoe UI',13)).pack(side='left');tk.Button(h,text='Startseite',command=self.show_home).pack(side='right',padx=16)
 def tile(self,p,title,text,cmd):
  f=tk.Frame(p,bg='white',bd=1,relief='solid',width=330,height=180);f.pack_propagate(False);tk.Label(f,text=title,bg='white',fg=NAVY,font=('Segoe UI',22,'bold')).pack(anchor='w',padx=18,pady=(18,8));tk.Label(f,text=text,bg='white',justify='left',font=('Segoe UI',13)).pack(anchor='w',padx=18);tk.Button(f,text='Öffnen',command=cmd,bg=BLUE,fg='white',bd=0,padx=18,pady=7).pack(anchor='w',padx=18,pady=14);return f
 def counts(self):
  con=_db();a=con.execute("SELECT COUNT(*) c FROM invoices WHERE status='VALIDIERT'").fetchone()['c'];d=con.execute("SELECT COUNT(*) c FROM invoices WHERE draft_status='ENTWURF_ERSTELLT'").fetchone()['c'];b=con.execute("SELECT COUNT(*) c FROM batches").fetchone()['c'];con.close();return a,d,b
 def show_home(self):
  if getattr(self,'current_view','home')!='home' and not self.confirm_leave():return
  self.current_view='home';self.clear();self.header('Startseite');a,d,b=self.counts();p=tk.Frame(self.win,bg=BG);p.pack(fill='both',expand=True,padx=45,pady=45)
  for i,(t,x,c) in enumerate([('Konvertierung',f'Arbeitskorb: {len(self.items)}\nValidierte Rechnungen: {a}',self.show_conversion),('Versand',f'Versandbereit: {a}\nOutlook-Entwürfe: {d}',self.show_shipping),('Audit',f'Gespeicherte Batches: {b}',self.show_audit),('Einstellungen','Pfade, Stammdaten und Versender',self.show_settings)]):self.tile(p,t,x,c).grid(row=i//2,column=i%2,padx=20,pady=20,sticky='nsew')
  p.grid_columnconfigure((0,1),weight=1);p.grid_rowconfigure((0,1),weight=1)
 def table(self,parent,cols):
  frame=tk.Frame(parent,bg='white');frame.pack(fill='both',expand=True,padx=12,pady=(0,12))
  ids=[f'c{i}' for i in range(len(cols))]
  tr=ttk.Treeview(frame,columns=ids,show='headings',selectmode='extended')
  for cid,(label,width) in zip(ids,cols):
   tr.heading(cid,text=label);tr.column(cid,width=width,minwidth=45,anchor='w',stretch=True)
  y=ttk.Scrollbar(frame,orient='vertical',command=tr.yview);x=ttk.Scrollbar(frame,orient='horizontal',command=tr.xview)
  tr.configure(yscrollcommand=y.set,xscrollcommand=x.set);tr.grid(row=0,column=0,sticky='nsew');y.grid(row=0,column=1,sticky='ns');x.grid(row=1,column=0,sticky='ew');frame.rowconfigure(0,weight=1);frame.columnconfigure(0,weight=1)
  return tr
 def empty_row(self,tr,text,values_count):
  vals=[text]+['']*(values_count-1);tr.insert('','end',iid='__empty__',values=vals,tags=('empty',));tr.tag_configure('empty',foreground='#667085')
 def show_conversion(self):
  self.current_view='conversion';self.clear();self.header('Konvertierung');bar=tk.Frame(self.win,bg=BG);bar.pack(fill='x',padx=18,pady=14)
  btn={'font':('Segoe UI',12,'bold'),'padx':18,'pady':9}
  tk.Button(bar,text='PDFs importieren',command=self.import_files,**btn).pack(side='left',padx=6);tk.Button(bar,text='Markierte entfernen',command=self.remove,**btn).pack(side='left',padx=6);tk.Button(bar,text='Konvertierung starten',command=self.convert,bg='#B7E1CD',**btn).pack(side='left',padx=6)
  tk.Label(bar,text='Importierte PDFs werden zunächst im Arbeitskorb gesammelt. Die Batchnummer entsteht erst beim Start der Konvertierung.',bg=BG,font=('Segoe UI',11),fg='#344054').pack(side='left',padx=18)
  self.conv=self.table(self.win,[('#',45),('RE-Nr.',110),('RE-Datum',100),('RE-Empfänger',260),('PLZ + Ort',180),('Benutzer',180),('Kreditorennummer',130),('Netto',100),('USt',90),('Brutto',100),('Status',150),('Fehler/Warnung',320)]);self.refresh_conv()
 def refresh_conv(self):
  if not hasattr(self,'conv'):return
  self.conv.delete(*self.conv.get_children())
  if not self.items:self.empty_row(self.conv,'Noch keine PDFs importiert. Über „PDFs importieren“ Dateien zum Arbeitskorb hinzufügen.',12)
  for i,x in enumerate(self.items,1):self.conv.insert('', 'end',iid=x['id'],values=(i,x.get('invoice_no'),x.get('invoice_date'),x.get('recipient'),x.get('postcode_city'),self.user,x.get('creditor_no'),x.get('net'),x.get('vat'),x.get('gross'),x.get('status'),x.get('error')))
 def import_files(self):
  for p in filedialog.askopenfilenames(filetypes=[('PDF','*.pdf')]):
   try:d=parse_pdf(p);d.update(id=uuid.uuid4().hex,path=p,status='IMPORTIERT',error='');self.items.append(d)
   except Exception as e:self.items.append({'id':uuid.uuid4().hex,'path':p,'status':'NICHT_UNTERSTÜTZT','error':str(e)})
  if self.items:self.dirty=True
  self.refresh_conv()
 def remove(self):
  if not hasattr(self,'conv'):return
  ids={x for x in self.conv.selection() if x!='__empty__'}
  if ids:self.items=[x for x in self.items if x['id'] not in ids];self.dirty=True
  self.refresh_conv()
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
   con.execute('''INSERT OR REPLACE INTO invoices(id,batch_id,seq,source_path,source_hash,invoice_no,invoice_date,creditor_no,recipient,postcode_city,user_name,doc_type,net,vat,gross,tax_rates,status,error,zugferd_path,email,draft_status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',(x['id'],bid,seq,x.get('path'),hashlib.sha256(Path(x['path']).read_bytes()).hexdigest(),x.get('invoice_no'),x.get('invoice_date'),x.get('creditor_no'),x.get('recipient'),x.get('postcode_city'),self.user,x.get('doc_type'),x.get('net'),x.get('vat'),x.get('gross'),json.dumps(x.get('tax_rates')),x.get('status'),x.get('error'),x.get('zugferd_path'),x.get('email'),'OFFEN',datetime.now().isoformat(timespec='seconds')))
  con.execute('UPDATE batches SET status=?,total=?,success=?,failed=? WHERE id=?',('ABGESCHLOSSEN' if not bad else 'ABGESCHLOSSEN_MIT_FEHLERN',len(selected),ok,bad,bid));con.commit();con.close();self.dirty=False;audit('batch',bid,'CONVERTED',{'success':ok,'failed':bad},self.user);self.refresh_conv();messagebox.showinfo('E-Rechnungs-Helfer',f'{bid}: {ok} erfolgreich, {bad} fehlerhaft.')
 def show_shipping(self):
  self.current_view='shipping';self.clear();self.header('Versand');top=tk.Frame(self.win,bg=BG);top.pack(fill='x',padx=10,pady=6);tk.Button(top,text='Outlook-Entwurf öffnen',command=self.create_draft,bg='#B7E1CD',font=('Segoe UI',12,'bold'),padx=18,pady=9).pack(side='left');tk.Label(top,text='Wähle eine validierte Rechnung aus. Original und E-Rechnung werden darunter unabhängig angezeigt.',bg=BG,font=('Segoe UI',11)).pack(side='left',padx=18)
  pan=tk.PanedWindow(self.win,orient='vertical',sashwidth=6);pan.pack(fill='both',expand=True);tf=tk.Frame(pan);pan.add(tf,height=280);self.ship=self.table(tf,[('Konvertierungs-Batch',160),('RE-Nr.',110),('RE-Datum',100),('RE-Empfänger',240),('PLZ + Ort',170),('Benutzer',170),('E-Mail',240),('Status',130)]);self.ship.bind('<<TreeviewSelect>>',self.ship_select)
  pv=tk.PanedWindow(pan,orient='horizontal',sashwidth=5);pan.add(pv);l=tk.LabelFrame(pv,text='Vorschau Original-PDF');r=tk.LabelFrame(pv,text='Vorschau E-Rechnung');pv.add(l);pv.add(r);self.left=PDFView(l);self.left.pack(fill='both',expand=True);self.right=PDFView(r);self.right.pack(fill='both',expand=True)
  con=_db();rows=con.execute("SELECT * FROM invoices WHERE status='VALIDIERT' ORDER BY created_at DESC").fetchall();con.close();self.ship_rows={r['id']:dict(r) for r in rows}
  if not rows:self.empty_row(self.ship,'Noch keine validierten E-Rechnungen vorhanden. Schließe zuerst einen Konvertierungs-Batch erfolgreich ab.',8)
  for r in rows:self.ship.insert('','end',iid=r['id'],values=(r['batch_id'],r['invoice_no'],r['invoice_date'],r['recipient'],r['postcode_city'],r['user_name'],r['email'],r['draft_status']))
 def ship_select(self,e=None):
  s=self.ship.selection();
  if s:
   r=self.ship_rows[s[0]];self.left.set(r['source_path']);self.right.set(r['zugferd_path'])
 def create_draft(self):
  if not hasattr(self,'ship'):return
  s=[x for x in self.ship.selection() if x!='__empty__'];
  if not s:return messagebox.showwarning('Versand','Bitte eine validierte Rechnung auswählen.')
  r=self.ship_rows[s[0]]
  try:
   import win32com.client
   ol=win32com.client.Dispatch('Outlook.Application');mail=ol.CreateItem(0);mail.To=r['email'];mail.Subject=f"E-Rechnung {r['invoice_no']} - INTERSPORT Deutschland eG";mail.Body=f"Guten Tag,\n\nanbei erhalten Sie unsere Rechnung {r['invoice_no']} vom {r['invoice_date']} im ZUGFeRD-Format.\n\nMit freundlichen Grüßen\nINTERSPORT Deutschland eG";mail.Attachments.Add(r['zugferd_path']);mail.Display();con=_db();con.execute("UPDATE invoices SET draft_status='ENTWURF_GEÖFFNET' WHERE id=?",(r['id'],));con.commit();con.close();audit('invoice',r['id'],'OUTLOOK_DRAFT_OPENED',{'to':r['email']},self.user)
  except Exception as e:messagebox.showerror('Outlook',str(e))
 def show_audit(self):
  self.current_view='audit';self.clear();self.header('Audit');tr=self.table(self.win,[('Batch',170),('Art',90),('Status',190),('Erstellt',170),('Benutzer',180),('Gesamt',80),('Erfolgreich',90),('Fehler',80)]);con=_db();rows=con.execute('SELECT * FROM batches ORDER BY created_at DESC').fetchall();con.close();
  if not rows:self.empty_row(tr,'Noch keine Konvertierungs- oder Versand-Batches vorhanden.',8)
  for r in rows:tr.insert('','end',values=(r['id'],r['kind'],r['status'],r['created_at'],r['created_by'],r['total'],r['success'],r['failed']))
 def show_settings(self):
  self.current_view='settings';self.clear();self.header('Einstellungen')
  nb=ttk.Notebook(self.win);nb.pack(fill='both',expand=True,padx=18,pady=14)
  paths=tk.Frame(nb,bg=BG);master=tk.Frame(nb,bg=BG);nb.add(paths,text='Pfade und Versand');nb.add(master,text='IDE-Stammdaten')
  self.vars={};fields=[('Original-Rechnungen','original_invoice_path'),('ZUGFeRD-Ausgabe','zugferd_output_path'),('Testausgabe','test_output_path'),('Empfängerdatenbank','recipient_database_path'),('Versender-E-Mail','sender_email')]
  for i,(label,key) in enumerate(fields):
   tk.Label(paths,text=label,bg=BG,font=('Segoe UI',12,'bold')).grid(row=i,column=0,sticky='w',pady=10);v=tk.StringVar(value=self.cfg[key]);self.vars[key]=v;tk.Entry(paths,textvariable=v,font=('Segoe UI',11),width=95).grid(row=i,column=1,sticky='ew',padx=10,ipady=6);tk.Button(paths,text='Auswählen',font=('Segoe UI',10),command=lambda k=key:self.pick_setting(k)).grid(row=i,column=2,padx=5)
  paths.grid_columnconfigure(1,weight=1)
  self.seller_vars={};seller_fields=[('Organisation','name'),('Straße','street'),('PLZ','postcode'),('Ort','city'),('Land','country'),('USt-ID','vat_id'),('E-Mail','email'),('Telefon','phone'),('IBAN','iban'),('BIC','bic')]
  for i,(label,key) in enumerate(seller_fields):
   tk.Label(master,text=label,bg=BG,font=('Segoe UI',12,'bold')).grid(row=i,column=0,sticky='w',pady=8);v=tk.StringVar(value=self.cfg.get('seller',{}).get(key,''));self.seller_vars[key]=v;tk.Entry(master,textvariable=v,font=('Segoe UI',11),width=75).grid(row=i,column=1,sticky='ew',padx=10,ipady=6)
  master.grid_columnconfigure(1,weight=1)
  tk.Button(self.win,text='Einstellungen speichern',command=self.save_settings,bg='#B7E1CD',font=('Segoe UI',12,'bold'),padx=22,pady=10).pack(anchor='w',padx=22,pady=(0,18))
 def pick_setting(self,key):
  p=filedialog.askopenfilename(filetypes=[('Excel','*.xlsx')]) if key=='recipient_database_path' else filedialog.askdirectory()
  if p:self.vars[key].set(p);self.dirty=True
 def save_settings(self):
  for k,v in self.vars.items():self.cfg[k]=v.get().strip()
  self.cfg['seller']={k:v.get().strip() for k,v in self.seller_vars.items()};save_cfg(self.cfg);self.dirty=False;messagebox.showinfo('Einstellungen','Einstellungen und IDE-Stammdaten wurden gespeichert.')
 def close(self):
  if not self.confirm_leave():return
  try:self.win.destroy()
  finally:setattr(self.host,'_e_invoice_window',None)
def render(app):
 w=getattr(app,'_e_invoice_window',None)
 if w:
  try:w.deiconify();w.lift();w.focus_force();return
  except Exception:pass
 ui=App(app);app._e_invoice_window=ui.win;app._e_invoice_ui=ui
