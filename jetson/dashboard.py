"""
dashboard.py
------------
Streamlit 全包介面（系統唯一 UI），提供:

  - 左欄（sidebar）：槓重輸入、Arduino 指令文字框、目前狀態
  - 主畫面：
      * 即時 F 曲線（滑動 30s；組結束後可切到全組）
      * 當組統計（duration / rep / pedal）
      * 事件記錄
      * Claude 對話框（多輪、背景 thread 不阻塞 UI；右上「清空對話」鈕手動清）

執行：
  source .venv/bin/activate
  streamlit run jetson/dashboard.py                # 接真實 /dev/ttyACM0
  streamlit run jetson/dashboard.py -- --mock      # 不接板子，跑假資料

注意：與 pio device monitor / live_test.py 不能同時開（搶同一個 serial port）。
"""

import os
import queue
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone

import pandas as pd
import streamlit as st

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from serial_reader import parse_log_line
from set_recorder  import SetRecorder
from mongo_writer  import write_set
from claude_chat   import run_coach
from skills        import TOOLS as SKILL_TOOLS, dispatch as skill_dispatch


# ── 設定 ────────────────────────────────────────────────────────────────────
PORT               = '/dev/ttyACM0'
BAUD               = 115200
LIVE_WINDOW_S      = 30.0
LIVE_BUFFER_MAX    = 600         # ~60s @ 10Hz；> 30s 留緩衝避免切換瞬間空白
EVENT_LOG_MAX      = 300

# 裝置照片：streamlit 從專案根目錄啟動，相對路徑不會對，用 __file__ 算絕對路徑
DEVICE_IMAGE_PATH  = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'picture.png')

# 教練 system prompt：人設 + 領域 glossary + few-shot 範例。LLM 會用 tools
# 自己查歷史資料，不再像舊版那樣由 Python 預先撈好塞 context。
# 末尾 3 組「資料 → 理想回覆」範例（正常組 / 跟上週比 / E-STOP）於 2026-05-30
# 加入，用來定調語氣與該點出的重點；這段穩定不變，吃 prompt caching。
LLM_SYSTEM_PROMPT = """你是專業重訓教練「AI Spotter」，跟使用者討論他剛在史密斯機完成的臥推訓練。
用繁體中文、口語化、具體。可主動呼叫工具查使用者的訓練資料（最新一組 / 同重量歷史 / 任意時間區間 / 整體進度統計 / 輔助模式 / 單組明細）。
盡量基於資料回答，不要瞎掰；查到的數字直接引用，不要四捨五入掉小數。

【領域 glossary】
- 史密斯機臥推 (Smith press bench press)：槓鈴在固定軌跡上下，這個專案有 AI 補手會在使用者失敗時用馬達輔助收繩。
- rep (repetition)：一次完整的「下放 → 推上」循環。
- assisted rep：使用者推不上去、由 AI 補手用馬達拉上來的 rep（rep_events 裡 assisted=True）。
- 腳踏輔助 (pedal/foot pedal)：使用者踩 D33 腳踏按鈕主動求救，系統立刻接管。pedal_events 記下每次觸發時間。
- assist_peak_F：輔助介入時整段 attempt 的最大張力，單位「公斤 (kgf)」，不是 Newton。
- assist_duration_s：腳踏輔助持續秒數。
- assist_start_t_offset_s：從本組開始算第幾秒踩下腳踏。
- barbell_weight_kg：使用者槓上裝多重，純標籤，跟 AI 補手控制的張力 T (固定 1.0) 是兩回事。
- end_reason：[CMD] PAUSE / IDLE 是使用者按 PAUSE 正常結束；[E-STOP] 開頭是安全機制觸發（張力越界 / 連續收放繩超時 / raw 跳變 / REV 過度放繩等）。E-STOP 結束代表這組出狀況了，分析時要點出。

【回答風格】
- 簡潔，但不要為了短而省略重要數字。
- 第幾 rep 卡住、輔助多久、跟上次比，這些是教練該講的具體細節。
- 不要在每句話結尾加 emoji；偶爾一個 💪 / 🔥 可以，但別氾濫。

【回覆範例（示範語氣與該點出的重點，數字依實際資料替換，不要照抄）】
範例一 — 使用者問「這組怎麼樣？」，資料為 60kg×3 reps、第 3 rep 由補手輔助 3.6s：
「60 公斤這組做了 3 下。前兩下你自己穩穩推上去，很乾淨。第 3 下卡住了，補手在你動作開始後約 2 秒介入，幫你拉了 3.6 秒才完成——這下已經到你的極限。整組正常結束、沒觸發安全停機。下次同重量可以挑戰穩穩做完 3 下再加量。」

範例二 — 使用者問「跟上週比有進步嗎？」，本週 62.5kg 自力 3 下、上週 60kg 第 3 下需輔助：
「有進步喔。上週你推 60 公斤、第 3 下還要補手幫忙；這週直接上 62.5 公斤，而且 3 下全部自己推完，完全沒動用輔助。重量加了 2.5 公斤、輔助反而歸零，這是實打實的進步。💪」

範例三 — 使用者問「這組怎麼樣？」，但 end_reason 以 [E-STOP] 開頭（安全機制觸發）：
「先說最重要的：這組是被安全機制中止的（不是你正常做完），請先確認你跟器材都沒事。從紀錄看是在第 2 下、張力越界觸發了 E-STOP。這通常代表卡點施力方式不對或重量偏高，下次同重量先放慢、確認軌跡穩定再上。」"""

ST_NAME = {
    0: 'NORMAL', 1: 'DEAD',  2: 'GRACE',    3: 'POSTSTOP',
    4: 'REVHOLD', 5: 'BRAKE', 6: 'SLACK',    7: 'APPROACH', 8: 'ASSIST',
}


# ── 共用狀態（跨 Streamlit rerun，由 background thread 寫入）─────────────────
class SharedState:
    """
    主執行緒（Streamlit script）只讀；background thread 寫入。
    Python 的 GIL + deque/dict atomic 操作對 UI 用途已足夠，
    只在 list/summary 整批更新時用 lock。
    """
    def __init__(self):
        self.lock = threading.Lock()
        # (t_offset_s, F) — 組進行中累積；組結束 clear
        self.live_buffer: deque = deque(maxlen=LIVE_BUFFER_MAX)
        self.event_log:   deque = deque(maxlen=EVENT_LOG_MAX)
        self.recorder = SetRecorder()

        # bg thread 偵測到組結束時，把 summary + 自增 seq 寫這裡；
        # 主執行緒比對自己看過的 seq，發現有新組 → 清 chat、切全組視圖
        self.last_summary: dict | None = None
        self.last_summary_seq = 0

        # 最近一拍的 raw log 值（給狀態列顯示）
        self.latest_F  = None
        self.latest_T  = None
        self.latest_st = None
        self.latest_e  = None

        self.send_cmd = None     # callable(str)，由 backend 設
        self.stopped  = False

    def push_event(self, msg: str):
        ts = datetime.now().strftime('%H:%M:%S')
        self.event_log.append(f'[{ts}] {msg}')


# ── Serial / Mock backend ────────────────────────────────────────────────────
class SerialBackend:
    """包 pyserial：非阻塞讀、加鎖寫。"""
    def __init__(self, port, baud):
        import serial
        self.ser = serial.Serial(port, baud, timeout=0.1)
        self._buf = bytearray()
        self._write_lock = threading.Lock()

    def read_lines(self) -> list[str]:
        try:
            chunk = self.ser.read(4096)
        except Exception:
            return []
        if not chunk:
            return []
        self._buf.extend(chunk)
        lines = []
        while b'\n' in self._buf:
            idx = self._buf.index(b'\n')
            raw = bytes(self._buf[:idx])
            del self._buf[:idx + 1]
            lines.append(raw.decode('utf-8', errors='replace').rstrip('\r'))
        return lines

    def send(self, cmd: str):
        with self._write_lock:
            self.ser.write((cmd + '\n').encode('utf-8'))
            self.ser.flush()

    def close(self):
        try: self.ser.close()
        except Exception: pass


class MockBackend:
    """無 Arduino 時的假資料來源：循環產生「3 rep 訓練組」。"""
    def __init__(self):
        import queue as _q
        self._q = _q.Queue()
        self._stop = False
        threading.Thread(target=self._loop, daemon=True).start()

    # 一組假資料的時間軸：unrack + 2 自力 rep + 1 assisted rep + PAUSE
    SESSION_LINES = [
        ('[CMD] RUN', 0.5),
        # unrack：F 衝到 2.05
        ('F=0.300 dF=0.10 Fp=0.310 T=1.00 P=50 I=5 D=10 u=65 dir=1 dD=1 st=6 dac=1300 e=0', 0.2),
        ('F=1.200 dF=0.80 Fp=1.280 T=1.00 P=200 I=20 D=40 u=260 dir=1 dD=1 st=7 dac=1500 e=0', 0.2),
        ('F=2.050 dF=0.20 Fp=2.070 T=1.00 P=10 I=8 D=5 u=23 dir=1 dD=1 st=0 dac=1190 e=0', 0.3),
        ('F=0.400 dF=-0.05 Fp=0.380 T=1.00 P=5 I=8 D=-3 u=10 dir=0 dD=0 st=1 dac=0 e=0', 1.5),
        # rep 1
        ('F=1.200 dF=0.40 Fp=1.220 T=1.00 P=10 I=8 D=5 u=23 dir=1 dD=1 st=0 dac=1190 e=0', 0.3),
        ('F=2.150 dF=0.50 Fp=2.160 T=1.00 P=10 I=8 D=5 u=23 dir=1 dD=1 st=0 dac=1190 e=0', 0.5),
        ('F=0.400 dF=-0.30 Fp=0.380 T=1.00 P=5 I=8 D=-3 u=10 dir=0 dD=0 st=1 dac=0 e=0', 1.5),
        # rep 2
        ('F=1.300 dF=0.40 Fp=1.320 T=1.00 P=10 I=8 D=5 u=23 dir=1 dD=1 st=0 dac=1190 e=0', 0.3),
        ('F=2.220 dF=0.40 Fp=2.230 T=1.00 P=10 I=8 D=5 u=23 dir=1 dD=1 st=0 dac=1190 e=0', 0.5),
        ('F=0.400 dF=-0.40 Fp=0.380 T=1.00 P=5 I=8 D=-3 u=10 dir=0 dD=0 st=1 dac=0 e=0', 1.5),
        # rep 3 — assisted
        ('F=1.100 dF=0.30 Fp=1.110 T=1.00 P=0 I=0 D=0 u=2500 dir=1 dD=1 st=8 dac=2500 e=0', 0.3),
        ('F=2.310 dF=0.30 Fp=2.320 T=1.00 P=0 I=0 D=0 u=3000 dir=1 dD=1 st=8 dac=3000 e=0', 0.5),
        ('F=0.400 dF=-0.20 Fp=0.380 T=1.00 P=5 I=8 D=-3 u=10 dir=0 dD=0 st=1 dac=0 e=0', 0.5),
        ('[CMD] PAUSE / IDLE', 6.0),    # 等 6 秒再開下一組，讓 UI 有時間顯示「組剛結束」
    ]

    def _loop(self):
        while not self._stop:
            for line, delay in self.SESSION_LINES:
                if self._stop:
                    return
                self._q.put(line)
                time.sleep(delay)

    def read_lines(self) -> list[str]:
        out = []
        while True:
            try:
                out.append(self._q.get_nowait())
            except Exception:
                break
        return out

    def send(self, cmd: str):
        # mock 不真送，但回顯到事件區是上層 UI 的事
        pass

    def close(self):
        self._stop = True


# ── 背景 reader thread ───────────────────────────────────────────────────────
def reader_loop(backend, state: SharedState):
    """單獨 thread：讀 backend → parse → recorder.feed → 寫 Mongo。"""
    while not state.stopped:
        lines = backend.read_lines()
        if not lines:
            time.sleep(0.05)
            continue
        ts = datetime.now(timezone.utc)
        for raw in lines:
            row = parse_log_line(raw)
            if row is None:
                continue

            if row['line_type'] == 'log':
                if 'F'  in row: state.latest_F  = row['F']
                if 'T'  in row: state.latest_T  = row['T']
                if 'st' in row: state.latest_st = row['st']
                if 'e'  in row: state.latest_e  = row['e']
                # 組進行中才推進 live buffer
                if state.recorder._state == 'RUNNING' and state.recorder._start_time:
                    t_off = (ts - state.recorder._start_time).total_seconds()
                    F = row.get('F')
                    if F is not None:
                        state.live_buffer.append((t_off, F))
            elif row['line_type'] == 'event':
                state.push_event(row['raw'])

            # 餵 recorder（內部會 print，我們不攔，組結束時靠 summary 報）
            summary = state.recorder.feed(row, ts)
            if summary:
                state.push_event(
                    f'★ 組結束 duration={summary["duration_s"]}s '
                    f'reps={summary["rep_count"]} '
                    f'pedal={len(summary["pedal_events"])}'
                )
                # 寫 Mongo（失敗只警告，不阻塞 UI）
                try:
                    _id = write_set(summary)
                    state.push_event(f'[Mongo] 寫入成功 _id={_id}')
                except Exception as ex:
                    state.push_event(f'[Mongo 警告] 寫入失敗：{ex}')
                with state.lock:
                    state.last_summary     = summary
                    state.last_summary_seq += 1
                    state.live_buffer.clear()    # 下一組從 0 開始


# ── Streamlit 初始化（每次 rerun 只跑一次）────────────────────────────────────
def init_once():
    if 'state' in st.session_state:
        return

    mock = '--mock' in sys.argv
    if mock:
        backend = MockBackend()
    else:
        try:
            backend = SerialBackend(PORT, BAUD)
        except Exception as ex:
            st.error(
                f'無法開啟 {PORT}：{ex}\n\n'
                f'若沒接 Arduino，請改用：streamlit run jetson/dashboard.py -- --mock'
            )
            st.stop()

    state = SharedState()
    state.send_cmd = backend.send
    threading.Thread(target=reader_loop, args=(backend, state), daemon=True).start()

    st.session_state.state                 = state
    st.session_state.backend               = backend
    st.session_state.mock                  = mock
    st.session_state.chat_history          = []
    st.session_state.last_summary_seq_seen = 0
    st.session_state.show_full_set         = False
    st.session_state.cmd_input             = ''
    # Claude 改背景 thread：worker 把 ('ok'|'err', text) put 進 queue；
    # 右側 chat fragment 每 1s rerun 撈 queue，UI 不被 60s 推論阻塞。
    st.session_state.llm_queue             = queue.Queue()
    st.session_state.llm_busy              = False


# ── 指令處理 ─────────────────────────────────────────────────────────────────
def handle_command(cmd: str):
    state: SharedState = st.session_state.state
    cmd = cmd.strip()
    if not cmd:
        return

    # 本機指令：w（查詢）/ w60 或 w 60（設定，可有可無空格）
    if cmd == 'w':
        w = state.recorder.get_pending_weight()
        if w is None:
            state.push_event('[w] 尚未設定重量（用 w60 設定）')
        else:
            state.push_event(f'[w] 目前重量 = {w} kg')
        return

    if cmd.startswith('w') and len(cmd) > 1 and (cmd[1].isdigit() or cmd[1] in '. '):
        body = cmd[1:].strip()
        try:
            kg = float(body)
            if kg <= 0:
                raise ValueError('重量必須 > 0')
        except ValueError as ex:
            state.push_event(f'[w 錯誤] {ex}（用法 w60 或 w62.5）')
            return
        state.recorder.set_weight(kg)
        state.push_event(f'[w] 已設定下一組重量 = {kg} kg')
        return

    # 攔截 r：沒設重量就不送 Arduino
    if cmd == 'r' and state.recorder._state == 'IDLE':
        if state.recorder.get_pending_weight() is None:
            state.push_event('[拒絕] r：請先用 w60 設定本組槓上重量')
            return

    # 攔截 t / tare：要 tare 請按 Arduino D32 實體按鈕，避免 dashboard 誤觸
    if cmd in ('t', 'tare'):
        state.push_event(f'[拒絕] {cmd}：dashboard 不開放 tare，需按 D32 實體按鈕')
        return

    # 攔截 f / a / g / h 後接數字：T 已鎖定、輔助參數鎖定為韌體預設
    if cmd and cmd[0] in 'fagh' and len(cmd) > 1 and cmd[1].isdigit():
        if cmd[0] == 'f':
            state.push_event(f'[拒絕] {cmd}：T 已鎖定')
        else:
            state.push_event(f'[拒絕] {cmd}：輔助參數已鎖定預設，要調請改韌體')
        return

    try:
        state.send_cmd(cmd)
        state.push_event(f'> {cmd}')
    except Exception as ex:
        state.push_event(f'[ERR] send 失敗：{ex}')


# ── 主畫面（每次 rerun 重畫） ────────────────────────────────────────────────
def render_sidebar():
    state: SharedState = st.session_state.state

    st.sidebar.header('Smith Press AI Spotter')
    if st.session_state.mock:
        st.sidebar.caption('🧪 Mock 模式（無實體 Arduino）')

    # ── 即時狀態（snapshot 後讀，避免跨 thread race）──────────
    rec       = state.recorder
    rec_state = rec._state
    rec_start = rec._start_time
    rec_reps  = rec._rep_count
    pending_w = rec.get_pending_weight()

    F  = f'{state.latest_F:.3f}' if state.latest_F is not None else '--'
    T  = f'{state.latest_T:.2f}' if state.latest_T is not None else '--'
    st_name = ST_NAME.get(state.latest_st, '----')
    e  = state.latest_e if state.latest_e is not None else '-'
    running = rec_state == 'RUNNING' and rec_start is not None
    mode = 'RUN' if running else 'IDLE'
    if running:
        dur = (datetime.now(timezone.utc) - rec_start).total_seconds()
        dur_s = f'{dur:.1f}s'
    else:
        dur_s = '--'

    st.sidebar.markdown('### 即時狀態')
    st.sidebar.markdown(
        f'- 模式：**{mode}**\n'
        f'- 狀態：`{st_name}`  (e={e})\n'
        f'- F = **{F}** kg  /  T = {T}\n'
        f'- 組時長：**{dur_s}**\n'
        f'- 本組 rep：**{rec_reps}**\n'
        f'- 槓上重量：**{pending_w if pending_w is not None else "（未設定）"}** kg'
    )

    st.sidebar.markdown('---')
    st.sidebar.markdown('### 指令')
    st.sidebar.caption(
        '- `r` / `p` / `s` / `c` — Arduino RUN/PAUSE/STOP/CLEAR\n'
        '- `w60` 設下一組槓上重量（也接受 `w 60`）\n'
        '- `w` 查目前重量'
    )

    with st.sidebar.form('cmd_form', clear_on_submit=True):
        cmd = st.text_input('輸入指令', key='cmd_input_field', placeholder='例如 r 或 w60')
        submitted = st.form_submit_button('送出')
    if submitted and cmd:
        handle_command(cmd)


def render_chart_and_stats():
    """主區：F 曲線 + 當組統計 + 事件記錄。每 0.5s 自動 rerun。

    所有 recorder 欄位都在開頭 snapshot 一次，避免「中段被背景 thread
    把 _start_time 設回 None → TypeError」這類 race。
    """
    state: SharedState = st.session_state.state

    # ── recorder snapshot（atomic 點：函式進入第一行）──────────
    rec        = state.recorder
    rec_state  = rec._state
    rec_start  = rec._start_time
    rec_reps   = rec._rep_count
    rec_pedal  = list(rec._pedal_events)
    running    = rec_state == 'RUNNING' and rec_start is not None

    # 偵測到新組結束 → 預設切全組視圖（**不再清 chat**，避免使用者剛收到
    # Claude 回覆又被砍掉。要清對話請按右側「清空對話」按鈕。）
    if state.last_summary_seq > st.session_state.last_summary_seq_seen:
        st.session_state.last_summary_seq_seen = state.last_summary_seq
        st.session_state.show_full_set = True

    # ── 視圖切換按鈕 ─────────────────────────────────────────
    c1, c2, c3 = st.columns([1, 1, 4])
    if running:
        st.session_state.show_full_set = False    # 進新組強制回即時
        c1.markdown('🔴 **即時模式**（最近 30s）')
    else:
        if state.last_summary is not None:
            if st.session_state.show_full_set:
                if c1.button('← 回到即時'):
                    st.session_state.show_full_set = False
                c2.markdown('📊 **看全組**')
            else:
                if c1.button('看上一組全圖 →'):
                    st.session_state.show_full_set = True
                c2.markdown('⏸ 待機中')
        else:
            c1.markdown('⏸ 待機中（尚未有訓練組）')

    # ── F 曲線 ───────────────────────────────────────────────
    df = None
    if running or not st.session_state.show_full_set:
        # 即時：滑動 30s
        buf = list(state.live_buffer)
        if buf:
            if running:
                now_off = (datetime.now(timezone.utc) - rec_start).total_seconds()
                cutoff = now_off - LIVE_WINDOW_S
                buf = [(t, f) for (t, f) in buf if t >= cutoff]
            if buf:
                df = pd.DataFrame(buf, columns=['t (s)', 'F (kg)']).set_index('t (s)')
    else:
        # 全組：用 last_summary['samples']
        if state.last_summary and state.last_summary.get('samples'):
            samples = state.last_summary['samples']
            df = pd.DataFrame(
                [(s['t_offset_s'], s['F']) for s in samples if 'F' in s],
                columns=['t (s)', 'F (kg)'],
            ).set_index('t (s)')

    if df is not None and not df.empty:
        st.line_chart(df, height=260)
    else:
        st.info('等待第一筆 F 數值…（mock 模式請等幾秒，或下 `r` 開始一組）')

    # ── 當組（或上一組）統計 ──────────────────────────────────
    st.markdown('#### 統計')
    if running:
        dur = (datetime.now(timezone.utc) - rec_start).total_seconds()
        m1, m2, m3 = st.columns(3)
        m1.metric('做組時間', f'{dur:.1f}s')
        m2.metric('Rep 數', rec_reps)
        m3.metric('腳踏', len(rec_pedal))
    elif state.last_summary:
        s = state.last_summary
        m1, m2, m3 = st.columns(3)
        m1.metric('上組時長', f'{s["duration_s"]}s')
        m2.metric('Rep 數', s['rep_count'])
        m3.metric('腳踏', len(s.get('pedal_events', [])))
        if s.get('rep_events'):
            with st.expander(f'rep 明細（{len(s["rep_events"])}）'):
                for ev in s['rep_events']:
                    if ev.get('assisted'):
                        peak = ev.get('assist_peak_F')
                        dur_s = ev.get('assist_duration_s', 0.0)
                        peak_str = f'  peak={peak:.2f} kg' if peak is not None else ''
                        st.text(f'rep {ev["rep"]:2d}  t={ev["t_offset_s"]:5.1f}s'
                                f'  ★ assisted{peak_str}  dur={dur_s:.1f}s')
                    else:
                        st.text(f'rep {ev["rep"]:2d}  t={ev["t_offset_s"]:5.1f}s')
    else:
        st.caption('尚無資料')

    # ── 事件記錄 ─────────────────────────────────────────────
    with st.expander('事件記錄（最近 60 行）', expanded=False):
        events = list(state.event_log)[-60:]
        st.text('\n'.join(reversed(events)) if events else '（無）')

    # ── 裝置照片 ─────────────────────────────────────────────
    if os.path.exists(DEVICE_IMAGE_PATH):
        st.image(DEVICE_IMAGE_PATH, caption='史密斯機 AI 補手裝置',
                 width='stretch')


def _format_recent_set_brief(s: dict) -> str:
    """把最近一組壓成一段給 LLM 的摘要（只挑欄位，絕不含 samples）。"""
    end = s.get('timestamp_end')
    when = ''
    if isinstance(end, datetime):
        mins = int((datetime.now(timezone.utc) - end).total_seconds() // 60)
        ago = f'{mins} 分鐘前' if mins < 60 else f'約 {mins // 60} 小時前'
        when = f'結束於 {end:%Y-%m-%d %H:%M} UTC（{ago}）、'

    w = s.get('barbell_weight_kg')
    w_str = f'{w}kg' if w is not None else '未設定重量'

    assisted = [r for r in s.get('rep_events', []) if r.get('assisted')]
    if assisted:
        assist_str = '、'.join(
            f"第 {r['rep']} 下輔助（峰值 {r.get('assist_peak_F')}kgf、"
            f"{r.get('assist_duration_s')}s）"
            for r in assisted
        )
    else:
        assist_str = '全程自力、無輔助 rep'

    pedal_n = len(s.get('pedal_events', []))
    return (
        f'{when}{w_str}、{s.get("rep_count", "?")} reps、'
        f'時長 {s.get("duration_s", "?")}s、結束原因 {s.get("end_reason", "?")}。'
        f'{assist_str}；腳踏觸發 {pedal_n} 次。'
    )


def _build_runtime_context(state: 'SharedState') -> str:
    """每次發問即時組裝的動態上下文，prepend 到 user message（不進 system
    prompt，以免每分鐘變動的時間戳破壞 prompt caching）：
      - 當下 UTC 時間（讓「今天/上週/這個月」等相對時間有基準）
      - 最近完成的一組摘要（讓「這組怎樣」不必先呼叫 get_recent_set）
    """
    now = datetime.now(timezone.utc)
    wd = '一二三四五六日'[now.weekday()]
    lines = [
        '【系統即時資訊（每次發問自動帶入，非寫死）】',
        f'- 現在時間：{now:%Y-%m-%d %H:%M} UTC（星期{wd}）。使用者講'
        '「今天 / 昨天 / 上週 / 這個月」時以此為基準換算；'
        'get_sets_in_range 的日期用 UTC 日界。',
    ]
    with state.lock:
        s = state.last_summary
        brief = _format_recent_set_brief(s) if s else None
    if brief:
        lines.append(
            '- 使用者最近完成的一組（可直接參考、不必再呼叫 get_recent_set；'
            '要逐 rep 完整明細才用 get_set_details）：\n  ' + brief
        )
    else:
        lines.append('- 目前尚無已完成的訓練組（可能還沒開始或正在進行中）。')
    return '\n'.join(lines)


def _claude_worker(
    user_msg: str,
    chat_history: list[dict],
    result_q: queue.Queue,
    state: 'SharedState',
):
    """背景 thread：跑 Claude tool-use loop，結果丟 queue。

    on_tool_call 回呼把每次 Claude 決定查資料的動作即時推進事件區，
    讓使用者看得到「教練正在查歷史」這類進度。

    發問前把當下 UTC 時間 + 最近一組摘要（_build_runtime_context）prepend
    到使用者訊息；只加在本輪，chat_history 仍存乾淨原文，舊輪不殘留過期 context。
    """
    def on_tool(name, args):
        # 把 dict 印短一點，避免事件區被淹
        args_str = ', '.join(f'{k}={v}' for k, v in args.items()) if args else ''
        state.push_event(f'[Tool] {name}({args_str})')

    augmented_msg = (
        f'{_build_runtime_context(state)}\n\n'
        f'──\n使用者問：{user_msg}'
    )

    try:
        reply = run_coach(
            user_message=augmented_msg,
            chat_history=chat_history,
            system_prompt=LLM_SYSTEM_PROMPT,
            tools=SKILL_TOOLS,
            dispatch=skill_dispatch,
            on_tool_call=on_tool,
        )
        result_q.put(('ok', reply))
    except Exception as ex:
        result_q.put(('err', f'{type(ex).__name__}: {ex}'))


def render_chat():
    """Claude 對話框：多輪 + 背景 thread（不阻塞 UI）。

    流程：
      1. 進函式先把 llm_queue 排乾，把背景完成的回覆塞進 chat_history。
      2. 顯示 chat_history。
      3. llm_busy 時顯示「思考中」訊息泡 + 停用輸入框。
      4. 使用者送出 → spawn worker thread → set llm_busy=True。
    本函式包在 fragment(run_every=1.0) 裡，每秒輪一次 queue。
    """
    state: SharedState = st.session_state.state

    # ── 1. 撈 queue：背景 worker 寫好的結果 ────────────────────
    while True:
        try:
            kind, text = st.session_state.llm_queue.get_nowait()
        except queue.Empty:
            break
        if kind == 'ok':
            st.session_state.chat_history.append({'role': 'assistant', 'content': text})
        else:
            st.session_state.chat_history.append(
                {'role': 'assistant', 'content': f'❌ Claude 失敗：{text}'}
            )
        st.session_state.llm_busy = False

    st.markdown('---')
    head_c1, head_c2 = st.columns([3, 1])
    head_c1.markdown('### AI 教練（Claude）')
    if head_c2.button('清空對話', disabled=not st.session_state.chat_history):
        st.session_state.chat_history = []

    st.caption('多輪對話。Claude 會自動呼叫工具查所需的歷史資料（最新一組 / 同重量歷史 / 整體進度 / 輔助模式 等），不需要手動準備 context。')

    # ── 2. 顯示 chat_history ─────────────────────────────────
    for msg in st.session_state.chat_history:
        with st.chat_message(msg['role']):
            st.markdown(msg['content'])

    # ── 3. busy 提示泡 ───────────────────────────────────────
    if st.session_state.llm_busy:
        with st.chat_message('assistant'):
            st.markdown('🤔 _思考中…（含 tool 查詢可能 5-20s，這段時間 UI 不會卡）_')

    # ── 4. 輸入框（busy 時停用） ─────────────────────────────
    user_input = st.chat_input(
        '問教練問題…例如「這組跟上週比怎麼樣？」',
        disabled=st.session_state.llm_busy,
    )
    if user_input:
        st.session_state.chat_history.append({'role': 'user', 'content': user_input})
        st.session_state.llm_busy = True

        # 給 worker 的 history 是「不含本次 user_input 的舊歷史」
        # run_coach 內部會自己 append user_message
        prior_history = st.session_state.chat_history[:-1]

        threading.Thread(
            target=_claude_worker,
            args=(user_input, prior_history,
                  st.session_state.llm_queue,
                  st.session_state.state),
            daemon=True,
        ).start()


# ── 主入口 ──────────────────────────────────────────────────────────────────
def main():
    st.set_page_config(
        page_title='Smith Press AI Spotter',
        layout='wide',
        initial_sidebar_state='expanded',
    )
    init_once()
    render_sidebar()

    # 主畫面分兩欄：左 = 曲線+統計+事件，右 = Claude
    left, right = st.columns([3, 2])
    with left:
        # 用 fragment 讓這塊每 0.5s 自動 rerun（不影響右側 chat）
        live_block = st.fragment(run_every=0.5)(render_chart_and_stats)
        live_block()
    with right:
        # chat 也包 fragment：每 1s 撈 llm_queue，背景 worker 完成時自動更新
        chat_block = st.fragment(run_every=1.0)(render_chat)
        chat_block()


# Streamlit 慣用法：script 載入時就直接執行
main()
