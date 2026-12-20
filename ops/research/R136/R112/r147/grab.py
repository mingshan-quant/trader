"""日期函数摘自研究机下载程序。此处不发起下载。"""
import datetime
def day(t):
 return datetime.datetime.fromtimestamp(int(t)/1000,datetime.timezone.utc).date().isoformat()
