"""R081 的公共时钟和币对格式。R150 启动时按原序载入十币。"""
B=900000; DAY=96*B
NAMES=['1000PEPEUSDT','1000SHIBUSDT','DOGEUSDT','WIFUSDT']
def pair(s):return s[:-4]+'/USDT:USDT'
