"""研究复核。复用同目录的交易与全停回调。"""
from FailedBounce import FailedBounce

class SP02(FailedBounce):
    def signal(self, dataframe):
        c=dataframe.close
        r=c.pct_change()
        test=False
        for i in range(12,24):
            test=test|((r.shift(i)==r.rolling(24).min())&(c.rolling(i).max()<(c.shift(i)+dataframe.open.shift(i))/2))
        dataframe['entry']=test & (c<c.shift(24)) & (dataframe.date.dt.hour==0) & (dataframe.volume>0)
        return dataframe
