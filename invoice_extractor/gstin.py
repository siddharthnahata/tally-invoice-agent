import re
CH="0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
PAT=re.compile(r'^\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]$')
STATES={'08':'Rajasthan','27':'Maharashtra','07':'Delhi','24':'Gujarat','09':'Uttar Pradesh','06':'Haryana','23':'Madhya Pradesh','03':'Punjab','29':'Karnataka','33':'Tamil Nadu','36':'Telangana','19':'West Bengal'}
def check_char(g14):
    s=0
    for i,c in enumerate(g14):
        v=CH.index(c)*(2 if i%2 else 1); s+=v//36+v%36
    return CH[(36-s%36)%36]
def valid(g): return bool(g) and bool(PAT.match(g)) and check_char(g[:14])==g[14]
# OCR confusions by position type
D2A={'0':'O','1':'I','2':'Z','5':'S','8':'B','6':'G','4':'A'}; A2D={v:k for k,v in D2A.items()}; A2D.update({'O':'0','D':'0','Q':'0','I':'1','L':'1','Z':'2','S':'5','B':'8','G':'6','E':'8','T':'7'})
SHAPE='DDAAAAADDDDAXZX'  # D digit, A alpha, X any
def repair(raw):
    g=re.sub(r'[^0-9A-Z]','',raw.upper())
    if len(g)==14: g=g  # missing check char handled below
    if len(g) not in (14,15): return None
    out=[]
    for c,t in zip(g,SHAPE):
        if t=='D' and not c.isdigit(): c=A2D.get(c,c)
        elif t=='A' and c.isdigit(): c=D2A.get(c,c)
        elif t=='Z': c='Z'
        out.append(c)
    g=''.join(out)
    if len(g)==14: return None
    return g if valid(g) else None   # never 'invent' a check digit: a recomputed checksum makes any misread look valid
if __name__=='__main__':
    for g in ['08CRLCA7343Q1ZX','08WKTPB2389Q1ZN','08NRKPW3472F1ZZ','08NWKFT4719H1Z9','08VRMPK5307W1Z8','08MWOPT3614K1ZX','0EWKTPB2389Q1ZN','08WKTPB2389Q1Z']:
        print(g, valid(g), check_char(re.sub('[^0-9A-Z]','',g)[:14]), repair(g))
