import sys,json,csv,collections
from pathlib import Path
from decimal import Decimal as D
sys.path.insert(0,'.')
from sources import *
rows=lambda fn:list(csv.DictReader(open(fn+'.csv')))
observed={s:frame(s)for s in TICKERS}
def sign(z):return int(z>0)-int(z<0)
def vote(s,j):
 a=observed[s][:,:j]
 legs=[(D(str(a[5,i]))/D(str(a[8,i])),i,D(str(a[3,i]))/D(str(a[3,i-1]))-1) for i in range(j-16,j)]
 r=[x[-1]for x in sorted(legs)]
 return sign(sum(r[8:])-sum(r[:8]))
intent=[]
for k in range(648):
 s=TICKERS[k%10]
 t=START+(193+12*k)*3600000
 i=(t-START)//900000-4
 a,b=(sign(sum(vote(x,j) for x in TICKERS if x!=s))for j in (i,i-96))
 if a!=0 and a==-b:intent.append([t,s,a])
assert intent==json.load(open('signals.json'))['SizeVoteA']
print('ok',len(intent))
