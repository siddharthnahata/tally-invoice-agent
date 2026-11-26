"""Template parser for Tally-style GST e-invoices (tuned on Kestrel Chemicals invoices).
Uses OCR boxes + arithmetic cross-checks; amount-in-words is used as an independent check."""
import re, json, sys
from gstin import repair, valid, STATES
NUMW={w:i for i,w in enumerate('zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen'.split())}
NUMW.update({'twenty':20,'thirty':30,'forty':40,'fourty':40,'fifty':50,'sixty':60,'seventy':70,'eighty':80,'ninety':90})
SCALE={'hundred':100,'thousand':1000,'lakh':100000,'lakhs':100000,'crore':10**7}
FIX={'palse':'paise','paisa':'paise','pase':'paise','oniy':'only','onty':'only','slx':'six','sixly':'sixty','thousend':'thousand','hundrod':'hundred','fourty':'forty','elght':'eight','nlne':'nine','flve':'five','fve':'five','tnree':'three'}
def words2num(s):
    s=re.sub(r'(?<=[a-z])(?=[A-Z])',' ',s); s=s.split('INR')[-1].split('Rupees')[-1]; s=re.sub(r'(?i)(one|two|three|four|five|six|seven|eight|nine|ten|ty|teen|hundred|thousand)and(?=[\sA-Z])',r'\1 and ',s); s=s.lower(); s=re.sub(r'([a-z])(?=(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|lakh|only|paise)\b)',r'\1 ',s)
    toks=[FIX.get(t,t) for t in re.findall(r'[a-z]+',s)]
    rup,pai,cur,tot,in_paise=0,0,0,0,False
    for t in toks:
        if t=='only': break
        if t=='and':
            rup=tot+cur; tot=cur=0; in_paise=True; continue
        if t in NUMW: cur+=NUMW[t]
        elif t=='hundred': cur*=100
        elif t in SCALE: tot+=cur*SCALE[t]; cur=0
    if in_paise: return round(rup+(tot+cur)/100,2)
    return tot+cur
def num(t):
    t=re.sub(r'^[^\d(\-C]+','',t.replace(' ','').replace('O','0').replace('o','0'))
    m=re.fullmatch(r'[(\-C]*(\d{1,3}(?:[.,]\d{3})*|\d+)[.,](\d{2})\)?',t)
    if not m: return None
    return float(re.sub(r'[.,]','',m.group(1))+'.'+m.group(2))
MON='Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()
def date(t):
    t=t.replace('0ct','Oct').replace('Oc1','Oct').replace('Ocl','Oct').replace('0c1','Oct')
    m=re.search(r'(\d{1,2})\s*-\s*([A-Za-z0-9]{3})\s*-\s*(\d{2})',t)
    if not m: return None
    mon=m.group(2).capitalize().replace('0','O')
    return f"{int(m.group(1)):02d}-{mon}-20{m.group(3)}" if mon in MON else None
def parse(boxes):
    W=max(b[1][0] for b,t,c in boxes); H=max(b[2][1] for b,t,c in boxes)
    L=sorted(([b[0][0]/W*1100,b[0][1]/H*1800,t,c] for b,t,c in boxes), key=lambda x:(x[1],x[0]))
    # group into visual rows
    rows=[];
    for x in L:
        if rows and abs(rows[-1][0]-x[1])<12: rows[-1][1].append(x)
        else: rows.append([x[1],[x]])
    rowtxt=[' '.join(t[2] for t in sorted(r[1],key=lambda z:z[0])) for r in rows]
    txt=[x[2] for x in L]; all_=' \n'.join(txt)
    r={'flags':[]}
    # invoice no / dates
    inv=[t for t in txt if re.search(r'\d{3,4}/26-27',t)]
    r['invoice_no']=re.search(r'(\d{3,4}/26-27)',inv[0]).group(1) if inv else None
    ds=[(x[1],x[0],date(x[2])) for x in L if date(x[2])]
    ack=[d for y,x,d in ds if x<400 and y<400]; invd=[d for y,x,d in ds if x>800 and y<450]
    r['ack_date']=ack[0] if ack else None
    r['invoice_date']=invd[0] if invd else (ds[1][2] if len(ds)>1 else None)
    # ack no (15 digits), eway (12 digits)
    digs=[re.sub(r'\D','',t) for t in txt]
    r['ack_no']=next((d for d in digs if len(d)==15),None)
    ew=[x for x in L if 700<x[0]<850 and x[1]<450 and len(re.sub(r'\D','',x[2]))>=11]
    r['eway_bill_no']=re.sub(r'\D','',ew[0][2])[:12] if ew else None
    if ew and len(re.sub(r'\D','',ew[0][2]))!=12: r['eway_bill_no']=None
    # IRN: hex lines after IRN label
    irn_lines=[x[2] for x in L if x[1]<330 and 200<x[0]<300 and re.fullmatch(r'[0-9a-zA-Z.\-]{15,}',x[2].replace(' ',''))]
    irn=re.sub(r'[^0-9a-f]','',''.join(irn_lines).lower())
    r['irn']=irn if len(irn)==64 else None
    # GSTINs
    g=[]
    for x in L:
        for m in re.finditer(r'[0-9OE][0-9A-Z]{12,15}',x[2].replace(' ','').upper()):
            fx=repair(m.group(0))
            raw=m.group(0)
            if fx and fx[2:7].isalpha() and 1<=int(fx[:2])<=38 and sum(a!=b for a,b in zip(raw,fx))<=3 and ('GST' in x[2].upper() or re.match(r'^[0-9OE]{2}[A-Z]{5}',raw)): g.append((x[1],fx))
    sel=[v for y,v in g if 'CRLCA' in v]; buy=[v for y,v in g if 'CRLCA' not in v]
    r['seller_gstin']=sel[0] if sel else None
    r['buyer_gstin']=max(set(buy),key=buy.count) if buy else None
    if len(set(buy))>1: r['flags'].append('consignee/buyer GSTIN OCR disagree: '+','.join(sorted(set(buy))))
    # vehicle
    v=re.search(r'\b([A-Z]{2}\s?\d{2}\s?[A-Z]{1,2}\s?\d{4})\b',all_.upper().replace('RJ2I','RJ21'))
    r['vehicle_no']=v.group(1).replace(' ','') if v else None
    # amount in words
    tw=[t for t in rowtxt if 'thousand' in t.lower() and not re.search(r'pa[il1]s[ea]',t,re.I) and 'tax' not in t.lower()]
    xw=[t for t in rowtxt if re.search(r'pa[il1]s[ea]',t,re.I) or ('tax' in t.lower() and 'thousand' in t.lower())]
    r['total_words']=words2num(tw[0]) if tw else None
    r['tax_words']=words2num(xw[0]) if xw else None
    # numbers
    nums=[(x[0],x[1],num(x[2]),x[2]) for x in L]; nums=[n for n in nums if n[2] is not None]
    qty=[]
    for x in L:
        m=re.search(r'(\d{1,2})[.,](\d{3})\s*[MN][T7I]?',x[2].replace('25210090',''))
        if m and 10<=int(m.group(1))<=45: qty.append(float(m.group(1)+'.'+m.group(2)))
    rates=[n[2] for n in nums if 700<=n[2]<=1100]
    big=[n[2] for n in nums if 5000<n[2]<200000]
    best=None
    for T in sorted(set(big),key=big.count,reverse=True):
        c=round(T*0.025+1e-9,2); tot=round(T+2*c); ro=round(tot-T-2*c,2)
        score=big.count(T)+(3 if r['tax_words'] and abs(2*c-r['tax_words'])<0.02 else 0)+(3 if r['total_words']==tot else 0)+(2 if any(abs(q*rt-T)<0.6 for q in qty for rt in rates) else 0)
        if best is None or score>best[0]: best=(score,T,c,tot,ro)
    if best:
        s,T,c,tot,ro=best; r.update(taxable_value=T,cgst_rate=2.5,cgst=c,sgst_rate=2.5,sgst=c,igst=0.0,round_off=ro,invoice_total=float(tot))
        qr=[(q,rt) for q in qty for rt in rates if abs(q*rt-T)<0.6]
        if qr: r['quantity_mt'],r['rate']=qr[0]
        else:
            r['quantity_mt']=qty[0] if qty else None; r['rate']=rates[0] if rates else None; r['flags'].append('qty x rate != taxable (check qty/rate)')
        if r['total_words']!=tot: r['flags'].append(f'total in words ({r["total_words"]}) != computed total {tot}')
        if not(r['tax_words'] and abs(2*c-r['tax_words'])<0.02): r['flags'].append(f'tax in words ({r["tax_words"]}) != 2x{c}')
        # printed total present?
        if not any(abs(n[2]-tot)<0.01 for n in nums): r['flags'].append('printed grand total not found by OCR')
    else: r['flags'].append('amounts not found')
    if not r['invoice_no']: r['flags'].append('invoice no. not read')
    if not r['invoice_date']: r['flags'].append('invoice date not read')
    if not r['buyer_gstin']: r['flags'].append('buyer GSTIN not read/failed checksum')
    r['hsn']='25210090' if '25210090' in all_ else next((m for m in re.findall(r'\b\d{8}\b',all_)),None)
    r['description']='Lime Stone Chips (Loose)' if re.search(r'lime\s*stone',all_,re.I) else None
    r['confidence']='High' if not r['flags'] else 'Review'
    return r
if __name__=='__main__':
    o=json.load(open(sys.argv[1]))
    for k in sorted(o,key=int)[: int(sys.argv[2]) if len(sys.argv)>2 else None]:
        print(k, json.dumps(parse(o[k])))
