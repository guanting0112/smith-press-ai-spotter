"""
serial_reader.py
----------------
把 Arduino 吐的每一行字串解析成 Python dict。

純解析，無狀態。離線可直接 parse 字串測試；上游消費端
（dashboard.reader_loop / live_test）負責讀 serial 並把 raw line 丟進來。

Log 行範例：
  F=1.234 dF=0.12 Fp=1.230 T=2.00 P=234 I=12 D=-45 u=201 dir=1 dD=1 st=0 dac=1234 e=0

事件行範例：
  [CMD] RUN
  [CMD] PAUSE / IDLE
  [E-STOP] tension exceeded safety max
"""

import re

# ── 正規表達式：比對每個 key=value 對 ──────────────────────────────────────
_KV_PATTERN = re.compile(r'(\w+)=([-\d.]+)')

# 整數欄位名稱（其餘視為 float）
_INT_FIELDS = {'dir', 'dD', 'st', 'dac', 'e', 'P', 'I', 'D', 'u'}


def parse_log_line(line: str) -> dict | None:
    """
    解析一行 log。

    回傳值：
      - 正常 log 行 → dict，包含所有欄位（加上 line_type='log'）
      - 事件行（[CMD] / [E-STOP] / [TARE] 等）→ dict，line_type='event'，raw=原始字串
      - 空行或無法辨識 → None
    """
    line = line.strip()
    if not line:
        return None

    # ── 事件行（以 [ 開頭）─────────────────────────────────────────────────
    if line.startswith('['):
        return {'line_type': 'event', 'raw': line}

    # ── 正常 log 行（含 key=value）─────────────────────────────────────────
    pairs = _KV_PATTERN.findall(line)
    if not pairs:
        return None

    row = {'line_type': 'log'}
    for key, val in pairs:
        try:
            row[key] = int(val) if key in _INT_FIELDS else float(val)
        except ValueError:
            row[key] = val   # 解析失敗就保留字串

    # 最少要有 F 欄位才算合法 log 行
    if 'F' not in row:
        return None

    return row


# ──────────────────────────────────────────────────────────────────────────────
# 以下是測試用：直接執行這個檔案就會跑示範
# ──────────────────────────────────────────────────────────────────────────────
if __name__ == '__main__':
    # 幾行真實 Arduino log 樣本（離線測試用）
    SAMPLE_LINES = [
        'F=1.234 dF=0.12 Fp=1.230 T=2.00 P=234 I=12 D=-45 u=201 dir=1 dD=1 st=0 dac=1234 e=0',
        'F=0.050 dF=-0.03 Fp=0.045 T=2.00 P=10 I=5 D=-2 u=13 dir=0 dD=0 st=1 dac=0 e=0',
        'F=9.800 dF=2.10 Fp=9.900 T=2.00 P=500 I=100 D=80 u=680 dir=1 dD=1 st=8 dac=3000 e=0',
        '[CMD] RUN',
        '[CMD] PAUSE / IDLE',
        '[E-STOP] tension exceeded safety max',
        '',           # 空行，應回傳 None
        'garbage!!!', # 無效行，應回傳 None
    ]

    print('=' * 60)
    print('serial_reader.py 離線測試')
    print('=' * 60)
    for raw in SAMPLE_LINES:
        result = parse_log_line(raw)
        print(f'\n原始: {repr(raw)}')
        print(f'解析: {result}')
    print('\n' + '=' * 60)
    print('測試完成')
