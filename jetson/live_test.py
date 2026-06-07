"""
live_test.py
------------
真實 Serial 測試腳本（只讀，不寫 MongoDB）。
用來確認 rep 計數、腳踏觸發、組邊界偵測是否正確。

執行：
  source .venv/bin/activate
  python jetson/live_test.py

離開：Ctrl-C
"""

import sys
import json
import serial
from datetime import datetime, timezone

sys.path.insert(0, 'jetson')
from serial_reader import parse_log_line
from set_recorder  import SetRecorder

PORT      = '/dev/ttyACM0'
BAUD_RATE = 115200

# st 狀態碼對照表
ST_NAME = {
    0: 'NORMAL', 1: 'DEAD', 2: 'GRACE', 3: 'POSTSTOP',
    4: 'REVHOLD', 5: 'BRAKE', 6: 'SLACK', 7: 'APPROACH', 8: 'ASSIST',
}

def fmt_state(st):
    return ST_NAME.get(st, f'?{st}')

def main():
    print(f'[live_test] 開啟 {PORT}  baud={BAUD_RATE}')
    print('[live_test] 等待 Arduino 資料... (Ctrl-C 離開)')
    print('[live_test] 指令提示：送 r=開始  p=暫停  s=急停  f2.0=設張力目標')
    print('-' * 60)

    try:
        ser = serial.Serial(PORT, BAUD_RATE, timeout=1)
    except serial.SerialException as e:
        print(f'[錯誤] 無法開啟 {PORT}：{e}')
        sys.exit(1)

    recorder  = SetRecorder()
    prev_st   = None
    set_count = 0   # 跑了幾組

    try:
        while True:
            raw_bytes = ser.readline()
            if not raw_bytes:
                continue

            raw = raw_bytes.decode('utf-8', errors='replace').strip()
            ts  = datetime.now(timezone.utc)
            row = parse_log_line(raw)

            if row is None:
                continue

            # ── 事件行 ───────────────────────────────────────────────────
            if row['line_type'] == 'event':
                print(f'\n★  {row["raw"]}')

            # ── log 行 ───────────────────────────────────────────────────
            elif row['line_type'] == 'log':
                st = row.get('st', -1)

                # st 狀態改變時才多印一行（避免刷屏）
                state_changed = (st != prev_st)
                prev_st = st

                # 固定欄位
                line = (
                    f'F={row["F"]:6.3f}kg  '
                    f'dF={row["dF"]:+5.2f}  '
                    f'T={row["T"]:.2f}  '
                    f'st={fmt_state(st):9s}  '
                    f'dac={row["dac"]:5d}  '
                    f'e={row["e"]}'
                )
                if state_changed:
                    print(f'  {line}   ← 狀態變更')
                else:
                    print(f'  {line}')

            # ── 餵進 set_recorder ────────────────────────────────────────
            summary = recorder.feed(row, ts)
            if summary:
                set_count += 1
                print('\n' + '=' * 60)
                print(f'📦  第 {set_count} 組 Summary：')
                print(f'    時間：{summary["timestamp_start"]}')
                print(f'    時長：{summary["duration_s"]} 秒')
                print(f'    槓上重量：{summary.get("barbell_weight_kg")} kg')
                print(f'    Rep 數：{summary["rep_count"]}')
                print(f'    Rep 事件：')
                if summary["rep_events"]:
                    for ev in summary["rep_events"]:
                        if ev.get('assisted'):
                            peak = ev.get('assist_peak_F')
                            peak_str = f'  peak={peak:.2f}kg' if peak is not None else ''
                            print(f'      rep {ev["rep"]:2d}  t={ev["t_offset_s"]:.1f}s'
                                  f'  ★ assisted{peak_str}'
                                  f'  dur={ev.get("assist_duration_s", 0):.1f}s')
                        else:
                            print(f'      rep {ev["rep"]:2d}  t={ev["t_offset_s"]:.1f}s')
                else:
                    print('      （無）')
                print(f'    腳踏輔助：')
                if summary["pedal_events"]:
                    for ev in summary["pedal_events"]:
                        print(f'      t={ev["t_offset_s"]:.1f}s  '
                              f'(rep {ev["during_rep"]} 期間)')
                else:
                    print('      （無）')
                print(f'    結束原因：{summary["end_reason"]}')
                print('=' * 60 + '\n')

    except KeyboardInterrupt:
        print('\n[live_test] 結束')
    finally:
        ser.close()

if __name__ == '__main__':
    main()
