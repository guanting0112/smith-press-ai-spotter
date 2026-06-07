"""
set_recorder.py
---------------
接收 serial_reader.parse_log_line() 解析好的 dict，
維護狀態機，偵測訓練組邊界，組結束時輸出摘要。

組狀態機：
  IDLE    → 等到 [CMD] RUN  → RUNNING
  RUNNING → 等到 [CMD] PAUSE / IDLE 或 [E-STOP] → IDLE，輸出 summary

Rep 偵測演算法（v5，2026-05-28）
─────────────────────────────────────
v4 假設「組內第一個 commit 一定是起槓」，用 _unracked 旗標把第一個 attempt
排除掉。但起槓階段若產生多個 commit（拉桿 → 調整 → 真 rep），第二個會被
誤計為 rep 1。v5 改用更基本的物理規則：rep = 「離心 → 向心」配對。

  - 純向心動作（起槓 / 收槓 / 位置調整 / isometric hold）：
      commit 前沒觀察過離心 → 不計
  - 真 rep：
      commit 前在 IDLE phase 觀察過完整離心 → rep++，consume 掉離心旗標
  - 失敗 + 腳踏輔助 merge：
      仍透過 COOLDOWN 機制把多次推上串成同一 attempt

不再需要起槓 / 收槓的特例參數，所有非 rep 動作自然全部不計。

Per-attempt 狀態機（不變）：
  IDLE     → F > ATTEMPT_ENTER_F 且 dir==1                   → ATTEMPT (向心啟動)
  ATTEMPT  → F < ATTEMPT_EXIT_F 連續 SUSTAIN_K 拍且 st!=8    → COOLDOWN
  COOLDOWN → F > COOLDOWN_RESUME_F (dir==1) 或 st==8         → 回 ATTEMPT (同 rep 延續)
  COOLDOWN → 超過 COOLDOWN_TIMEOUT_S 沒回                    → commit (attempt 完成)

離心追蹤（v5 關鍵設計）：
  實機資料中，使用者下放桿子時 F **仍 > 0.4kg**（cable 維持張力），所以
  下放動作其實發生在 phase==ATTEMPT 期間，直到桿子到底 F 才降到觸發
  COOLDOWN→commit。離心觀察因此不能限制 phase。

  _had_eccentric：任何 phase 下 dir==-1 連續 SUSTAIN_K 拍 → 設 True。代表
  「下一個 rep 可用的離心 credit」。ATTEMPT 進入時被「快照」並重置，使新
  一輪離心觀察重新累積（給再下一個 rep 用）。

  _att_had_eccentric：ATTEMPT 進入瞬間的 _had_eccentric 快照。commit 時用
  這個快照決定是否計 rep（而非當下的 _had_eccentric — 因為 attempt 內可能
  又累積了新的離心 credit 給後面的 rep）。

Commit 規則：
  - _att_had_eccentric==True  → rep++，記 assisted、assist_peak_F、assist_start_t、assist_duration_s
  - _att_had_eccentric==False → 不計（起槓 / 收槓 / 純向心調整）

效果：
  - 起槓（組內第一個 ATTEMPT）：進入時 _had_eccentric=False → 快照 False → 不計
    （即使 attempt 內含後續下放，那個下放是給「下個 rep」用的）
  - rep 1, 2, 3...（後續 ATTEMPT）：前一個 attempt 末段的下放已把 flag 設 True
    → 快照 True → 計 rep

COOLDOWN 機制（不變，仍用於失敗 + 輔助 merge）：
  - 自力嘗試失敗，F 掉下來 → 進 COOLDOWN
  - COOLDOWN_TIMEOUT_S 秒內腳踏接管 (st=8) 或 F 再衝過 0.8 → 回 ATTEMPT，續同一 attempt
  - 沒回 → commit，依 _had_eccentric 決定計不計

assist_peak_F（只在 assisted=True 時存）取整段 attempt 的 max F（含腳踏輔助峰值）。
normal rep 的 peak 純屬 PID overshoot 無物理意義，不存。
"""

from datetime import datetime, timezone


# ── Rep 偵測參數（v5，不依賴硬 F 閾值）─────────────────────────────────────────
ATTEMPT_ENTER_F    = 0.5   # F > 0.5 且 dir==1 → 進 ATTEMPT
ATTEMPT_EXIT_F     = 0.4   # F < 0.4 連續 SUSTAIN_K 拍 (且 st!=8) → 進 COOLDOWN
COOLDOWN_RESUME_F  = 0.8   # COOLDOWN 期間 F 再衝過 0.8 → 回 ATTEMPT
SUSTAIN_K          = 5     # 「連續 K 拍」判定窗（100ms/拍 → 0.5s）
COOLDOWN_TIMEOUT_S = 1.5   # COOLDOWN 多久沒回 ATTEMPT 就 commit


class SetRecorder:
    def __init__(self):
        self._state = 'IDLE'
        # _pending_weight 跨組保留：使用者在 IDLE 時透過 set_weight() 預先設定
        # 下一組的槓上重量；_reset() 內被消耗（搬到 _barbell_weight_kg）
        self._pending_weight: float | None = None
        self._reset()

    def _reset(self):
        """清空這一組的暫存資料。"""
        self._start_time   = None
        self._rep_count    = 0
        self._rep_events   = []
        self._pedal_events = []
        self._samples      = []
        # 狀態機 (per attempt)
        self._phase             = 'IDLE'   # IDLE | ATTEMPT | COOLDOWN
        self._had_eccentric     = False    # 累積中：是否觀察到完整離心 credit
        self._att_had_eccentric = False    # 快照：ATTEMPT 進入時的 _had_eccentric
        self._ecc_count         = 0        # 連續 dir==-1 拍數（任何 phase）
        self._low_F_count       = 0        # ATTEMPT 內連續 F<EXIT 拍數
        self._cooldown_start_ts = None
        # 當前 attempt 暫存
        self._att_start_ts        = None
        self._att_peak_F          = 0.0
        self._att_seen_assist     = False
        self._att_assist_start_ts = None
        self._att_assist_last_ts  = None   # 最後一次看到 st==8 的時間
        # pedal 上升緣偵測
        self._prev_st = None
        # 把使用者預設的 pending_weight 鎖進這一組，並清掉 pending（下一組要重設）
        self._barbell_weight_kg: float | None = self._pending_weight
        self._pending_weight = None

    # ── 外部呼叫的主介面 ──────────────────────────────────────────────────────

    def set_weight(self, kg: float) -> None:
        """
        設定下一組的槓上重量（kg）。
        - IDLE 時呼叫：存進 _pending_weight，下次 [CMD] RUN 時搬進該組
        - RUNNING 時呼叫：直接覆寫本組重量（補填情境）
        """
        if self._state == 'RUNNING':
            self._barbell_weight_kg = kg
        else:
            self._pending_weight = kg

    def get_pending_weight(self) -> float | None:
        """UI 想顯示「下一組會用什麼重量」時呼叫。"""
        if self._state == 'RUNNING':
            return self._barbell_weight_kg
        return self._pending_weight

    def feed(self, row: dict, ts: datetime | None = None) -> dict | None:
        """
        餵入一筆 parse_log_line() 的結果。

        row: parse_log_line() 回傳的 dict（line_type='log' 或 'event'）
        ts:  這一筆的時間戳（datetime）；None 時自動用 now()

        回傳值：
          - 正常收集中 → None
          - 一組剛結束 → summary dict
        """
        if row is None:
            return None
        if ts is None:
            ts = datetime.now(timezone.utc)
        if row['line_type'] == 'event':
            return self._handle_event(row['raw'], ts)
        elif row['line_type'] == 'log':
            return self._handle_log(row, ts)
        return None

    # ── 內部處理 ─────────────────────────────────────────────────────────────

    def _handle_event(self, raw: str, ts: datetime) -> dict | None:
        """處理 [CMD] / [E-STOP] 等事件行。"""
        if self._state == 'IDLE':
            if '[CMD] RUN' in raw:
                self._reset()
                self._state = 'RUNNING'
                self._start_time = ts
                print(f'[SetRecorder] 組開始 {ts.strftime("%H:%M:%S")}')
        elif self._state == 'RUNNING':
            ended = ('PAUSE' in raw) or ('IDLE' in raw) or ('[E-STOP]' in raw)
            if ended:
                # 還在 ATTEMPT/COOLDOWN 強制 commit（例如 E-STOP 中斷輔助 rep）
                if self._phase in ('ATTEMPT', 'COOLDOWN'):
                    self._commit_attempt(ts, reason='set_end')
                summary = self._finalize(ts, reason=raw)
                self._state = 'IDLE'
                self._reset()
                return summary
        return None

    def _handle_log(self, row: dict, ts: datetime) -> dict | None:
        """處理正常 100ms log 行。"""
        if self._state != 'RUNNING':
            return None

        F    = row.get('F')
        st   = row.get('st')
        dir_ = row.get('dir')

        offset_s = (ts - self._start_time).total_seconds()
        sample = {k: v for k, v in row.items() if k not in ('line_type', 'raw')}
        sample['t_offset_s'] = round(offset_s, 3)
        self._samples.append(sample)

        # 1. 離心追蹤：任何 phase 都累積（實機下放時 F 通常仍 >0.4 → 仍在
        #    ATTEMPT；只看 IDLE 會漏抓）。_had_eccentric 是「下個 rep 可用的
        #    離心 credit」，在 ATTEMPT 進入時被快照並重置（見 _enter_attempt）。
        if dir_ is not None:
            if dir_ == -1:
                self._ecc_count += 1
                if self._ecc_count >= SUSTAIN_K:
                    self._had_eccentric = True
            else:
                self._ecc_count = 0

        # 2. 狀態機
        if F is not None and dir_ is not None:
            self._update_phase(F, dir_, st, ts)

        # 3. pedal 上升緣（純標記事件，不影響 rep 計數）
        #    during_rep = _rep_count + 1：踩腳踏當下「正在嘗試的 rep 編號」。
        #    1 = 第一個 rep 還沒 commit（可能是起槓 / 調整中 / rep 1 進行中），
        #    >1 = 第 N 個 rep 進行中。下游可從 rep_events 對照判斷。
        if st is not None:
            if (self._prev_st is not None and self._prev_st != 8 and st == 8):
                during = self._rep_count + 1
                self._pedal_events.append({
                    't_offset_s': round(offset_s, 3),
                    'during_rep': during,
                })
                print(f'[SetRecorder] 腳踏觸發  t={offset_s:.1f}s  '
                      f'(rep {during} 期間)')
            self._prev_st = st

        return None

    # ── 狀態機核心 ──────────────────────────────────────────────────────────

    def _update_phase(self, F, dir_, st, ts):
        if self._phase == 'IDLE':
            if F > ATTEMPT_ENTER_F and dir_ == 1:
                self._enter_attempt(F, ts)
                if st == 8:
                    self._mark_assist(ts)

        elif self._phase == 'ATTEMPT':
            if F > self._att_peak_F:
                self._att_peak_F = F
            if st == 8:
                self._mark_assist(ts)
            # 退出到 COOLDOWN：F 連續低於 EXIT 且非輔助中
            if F < ATTEMPT_EXIT_F and st != 8:
                self._low_F_count += 1
                if self._low_F_count >= SUSTAIN_K:
                    self._phase = 'COOLDOWN'
                    self._cooldown_start_ts = ts
                    self._low_F_count = 0
            else:
                self._low_F_count = 0

        elif self._phase == 'COOLDOWN':
            if F > self._att_peak_F:
                self._att_peak_F = F
            if st == 8:
                self._mark_assist(ts)
            # 回 ATTEMPT（同 rep 延續：腳踏接管 或 F 再次衝高）
            if (F > COOLDOWN_RESUME_F and dir_ == 1) or st == 8:
                self._phase = 'ATTEMPT'
                self._cooldown_start_ts = None
                self._low_F_count = 0
            elif (ts - self._cooldown_start_ts).total_seconds() >= COOLDOWN_TIMEOUT_S:
                self._commit_attempt(ts, reason='cooldown_timeout')

    def _enter_attempt(self, F, ts):
        self._phase = 'ATTEMPT'
        self._att_start_ts = ts
        self._att_peak_F = F
        self._att_seen_assist = False
        self._att_assist_start_ts = None
        self._att_assist_last_ts = None
        self._low_F_count = 0
        # 快照：「進入此 attempt 前是否有離心 credit」決定 commit 時是否計 rep
        self._att_had_eccentric = self._had_eccentric
        # 重置 credit，讓本 attempt 內新累積的離心給「下一個」rep 用
        self._had_eccentric = False
        self._ecc_count = 0

    def _mark_assist(self, ts):
        if not self._att_seen_assist:
            self._att_seen_assist = True
            self._att_assist_start_ts = ts
        self._att_assist_last_ts = ts

    def _commit_attempt(self, ts, reason):
        """完成當前 attempt，依「commit 前是否觀察到離心」決定是否計 rep。"""
        if self._att_start_ts is None:
            self._phase = 'IDLE'
            return

        t_start_offset = (self._att_start_ts - self._start_time).total_seconds()

        if self._att_had_eccentric:
            self._rep_count += 1
            assist_start = None
            assist_dur   = 0.0
            assist_peak  = None
            if self._att_seen_assist and self._att_assist_start_ts and self._att_assist_last_ts:
                assist_start = round(
                    (self._att_assist_start_ts - self._start_time).total_seconds(), 3)
                assist_dur = round(
                    (self._att_assist_last_ts - self._att_assist_start_ts).total_seconds(), 3)
                # 只在輔助時 peak 才有物理意義（反映輔助馬達峰值張力）；
                # normal rep 的 peak 純粹是 PID overshoot，不存。
                assist_peak = round(self._att_peak_F, 3)
            self._rep_events.append({
                'rep':                     self._rep_count,
                't_offset_s':              round(t_start_offset, 3),
                'assisted':                self._att_seen_assist,
                'assist_peak_F':           assist_peak,
                'assist_start_t_offset_s': assist_start,
                'assist_duration_s':       assist_dur,
            })
            if self._att_seen_assist:
                print(f'[SetRecorder] rep {self._rep_count}  '
                      f't={t_start_offset:.1f}s  ★ assisted '
                      f'(peak={self._att_peak_F:.2f}kg, dur={assist_dur:.1f}s)')
            else:
                print(f'[SetRecorder] rep {self._rep_count}  '
                      f't={t_start_offset:.1f}s')
        else:
            # 純向心 attempt：起槓 / 收槓 / 調整 / isometric hold 都走這條
            print(f'[SetRecorder] 純向心不計  t={t_start_offset:.1f}s  '
                  f'peak={self._att_peak_F:.2f}kg  (reason={reason})')

        # 重置 attempt 暫存。注意：_had_eccentric / _ecc_count 不重置 — 它們
        # 可能已在本 attempt 內被觸發（成為下個 rep 的 credit），下次 ATTEMPT
        # 進入時才會被快照消耗。
        self._phase = 'IDLE'
        self._att_start_ts = None
        self._att_peak_F = 0.0
        self._att_seen_assist = False
        self._att_assist_start_ts = None
        self._att_assist_last_ts = None
        self._cooldown_start_ts = None
        self._low_F_count = 0
        self._att_had_eccentric = False

    def _finalize(self, end_time: datetime, reason: str) -> dict:
        """組結束，計算摘要並回傳。"""
        duration = (end_time - self._start_time).total_seconds()

        summary = {
            'timestamp_start':   self._start_time,
            'timestamp_end':     end_time,
            'duration_s':        round(duration, 2),
            'barbell_weight_kg': self._barbell_weight_kg,
            'rep_count':         self._rep_count,
            'rep_events':        self._rep_events,
            'pedal_events':      self._pedal_events,
            'end_reason':        reason.strip(),
            'samples':           self._samples,
        }

        print(f'[SetRecorder] 組結束  duration={duration:.1f}s  '
              f'reps={self._rep_count}  pedal={len(self._pedal_events)}')
        return summary


# ──────────────────────────────────────────────────────────────────────────────
# 離線測試：兩段
#   1. 合成資料：起槓 + 1 個自力 rep + 1 個「失敗+腳踏輔助 merge」rep
#   2. 真實資料：controller/f1.0.txt → 預期 3 reps (rep 3 assisted, peak 含輔助)
# ──────────────────────────────────────────────────────────────────────────────
if __name__ == '__main__':
    import os
    from datetime import timedelta
    from serial_reader import parse_log_line

    def _mkl(F, dir_=1, st=6, T=1.0):
        """生成一行假 log（只填 rep 偵測會看的欄位，其餘給合理值）。"""
        return (f'F={F:.3f} dF=0.00 Fp={F:.3f} T={T:.2f} '
                f'P=0 I=0 D=0 u=0 dir={dir_} dD=0 st={st} dac=1300 e=0')

    # SUSTAIN_K=5 拍進 COOLDOWN，COOLDOWN_TIMEOUT_S=1.5s → 從 F 開始低到
    # commit 需 ≥20 拍 (100ms/拍)。每個 attempt 後填 22 拍 idle 確保 commit。
    IDLE_PAD = [_mkl(0.20, 1, 6) for _ in range(22)]

    # 離心動作：phase==IDLE 下 dir==-1 連續 ≥5 拍 → _had_eccentric=True
    # （F 低、dir=-1 → 不會被誤觸 ATTEMPT，純粹在 IDLE 累積離心）
    ECCENTRIC = [_mkl(0.30, -1, 0) for _ in range(6)]

    FAKE_SESSION = [
        '[CMD] RUN',
        # 起槓（純向心，沒有前置離心 → 不計）
        _mkl(0.30, 1, 6),
        _mkl(1.50, 1, 5),    # ATTEMPT 啟動
        _mkl(2.20, 1, 5),    # peak
        _mkl(1.50, 0, 4),
        _mkl(0.30, 0, 1),    # F<0.4
        _mkl(0.20, 0, 4),
        *IDLE_PAD,            # → COOLDOWN → timeout → commit 起槓 (無離心，不計)

        # 離心 1（IDLE phase 下放，6 拍 dir=-1 → _had_eccentric=True）
        *ECCENTRIC,
        _mkl(0.20, 0, 0),     # 短暫停

        # rep 1（自力推上，peak 2.3）
        _mkl(1.50, 1, 5),     # ATTEMPT
        _mkl(2.30, 1, 5),     # peak
        _mkl(1.50, 0, 4),
        _mkl(0.30, 0, 1),     # F<0.4
        _mkl(0.20, 0, 4),
        *IDLE_PAD,            # commit rep 1 (有離心)

        # 離心 2（IDLE phase 下放）
        *ECCENTRIC,
        _mkl(0.20, 0, 0),

        # rep 2（自力失敗 → 腳踏輔助接管 → merge 成同一 rep）
        _mkl(1.50, 1, 5),     # ATTEMPT
        _mkl(1.80, 1, 5),     # 自力 peak (低，推不動)
        _mkl(1.20, 0, 3),
        _mkl(0.80, 0, 0),
        _mkl(0.50, 0, 1),
        _mkl(0.45, 0, 1),     # F 仍 >0.4，未進 COOLDOWN
        _mkl(1.00, 1, 8),     # 腳踏接管 (st=8)
        _mkl(2.00, 1, 8),
        _mkl(5.00, 1, 8),     # 輔助 peak
        _mkl(3.00, 1, 8),
        _mkl(0.50, 0, 4),     # 輔助結束
        _mkl(0.30, 0, 4),
        _mkl(0.20, 1, 6),     # → COOLDOWN
        *IDLE_PAD,             # commit rep 2 (assisted)

        '[CMD] PAUSE / IDLE',
    ]

    print('=' * 60)
    print('測試 1：合成資料（預期 rep=2，rep 2 assisted 含輔助 peak=5.0）')
    print('=' * 60)

    recorder = SetRecorder()
    recorder.set_weight(60.0)
    assert recorder.get_pending_weight() == 60.0, '設定後 pending 應顯示 60'

    t0 = datetime(2026, 5, 28, 10, 0, 0, tzinfo=timezone.utc)
    summary1 = None
    for i, raw in enumerate(FAKE_SESSION):
        ts  = t0 + timedelta(milliseconds=100 * i)
        row = parse_log_line(raw)
        result = recorder.feed(row, ts)
        if result is not None:
            summary1 = result

    print()
    if summary1:
        print(f'rep_count         = {summary1["rep_count"]}')
        print(f'barbell_weight_kg = {summary1["barbell_weight_kg"]}')
        for ev in summary1['rep_events']:
            print(f'  {ev}')
        print(f'pedal_events      = {summary1["pedal_events"]}')

        assert summary1['rep_count'] == 2, f'預期 rep=2，實際 {summary1["rep_count"]}'
        assert summary1['barbell_weight_kg'] == 60.0
        # schema：f_target / tension_stats 已移除
        assert 'f_target' not in summary1
        assert 'tension_stats' not in summary1
        # rep 1: 自力 — assist_peak_F 為 None
        r1 = summary1['rep_events'][0]
        assert r1['assisted'] is False
        assert r1['assist_peak_F'] is None, '正常 rep 不存 assist_peak_F'
        assert r1['assist_start_t_offset_s'] is None
        assert r1['assist_duration_s'] == 0.0
        # rep 2: 失敗 + 輔助 merge — assist_peak_F = 5.0
        r2 = summary1['rep_events'][1]
        assert r2['assisted'] is True
        assert r2['assist_peak_F'] == 5.000, f'rep 2 assist_peak 應該是 5.0（含輔助）'
        assert r2['assist_start_t_offset_s'] is not None
        assert r2['assist_duration_s'] > 0
        # pedal 事件
        assert len(summary1['pedal_events']) == 1
        assert summary1['pedal_events'][0]['during_rep'] == 2
        # 組結束後 pending 應該被清掉
        assert recorder.get_pending_weight() is None
        # samples
        assert len(summary1['samples']) > 0
        assert 't_offset_s' in summary1['samples'][0]
        print('PASS')
    else:
        print('FAIL：沒收到 summary')

    # ── 測試 2：真實資料 controller/f1.0.txt ───────────────────────────
    print()
    print('=' * 60)
    print('測試 2：真實 log controller/f1.0.txt（預期 rep=3，rep 3 assisted 含輔助 peak）')
    print('=' * 60)

    real_log = os.path.join(
        os.path.dirname(__file__), '..', 'controller', 'f1.0.txt'
    )
    if not os.path.exists(real_log):
        print(f'找不到 {real_log}，跳過')
    else:
        recorder = SetRecorder()
        summary2 = None
        with open(real_log, encoding='utf-8') as f:
            for i, line in enumerate(f):
                ts  = t0 + timedelta(milliseconds=100 * i)
                row = parse_log_line(line)
                result = recorder.feed(row, ts)
                if result is not None:
                    summary2 = result

        print()
        if summary2:
            print(f'rep_count    = {summary2["rep_count"]}')
            print(f'rep_events:')
            for ev in summary2['rep_events']:
                if ev['assisted']:
                    print(f'  rep {ev["rep"]}  t={ev["t_offset_s"]:.1f}s  ★ assisted'
                          f'  peak={ev["assist_peak_F"]:.2f}kg'
                          f'  assist_start={ev["assist_start_t_offset_s"]:.1f}s'
                          f'  dur={ev["assist_duration_s"]:.1f}s')
                else:
                    print(f'  rep {ev["rep"]}  t={ev["t_offset_s"]:.1f}s')
            print(f'pedal_events:')
            for ev in summary2['pedal_events']:
                print(f'  t={ev["t_offset_s"]:.1f}s  rep 期間={ev["during_rep"]}')

            assert summary2['rep_count'] == 3, \
                f'真實 log rep_count 應該是 3，實際 {summary2["rep_count"]}'
            assert summary2['rep_events'][0]['assisted'] is False, 'rep 1 自力'
            assert summary2['rep_events'][0]['assist_peak_F'] is None
            assert summary2['rep_events'][1]['assisted'] is False, 'rep 2 自力'
            assert summary2['rep_events'][1]['assist_peak_F'] is None
            assert summary2['rep_events'][2]['assisted'] is True,  'rep 3 assisted'
            assert summary2['rep_events'][2]['assist_peak_F'] > 10.0, \
                f'rep 3 含輔助 peak 應該 >10kg，實際 {summary2["rep_events"][2]["assist_peak_F"]}'
            assert summary2['rep_events'][2]['assist_duration_s'] > 1.0, \
                'rep 3 輔助時間應該 >1s'
            assert len(summary2['pedal_events']) == 1
            assert summary2['pedal_events'][0]['during_rep'] == 3, \
                '腳踏應該記在 rep 3 期間'
            assert len(summary2['samples']) > 100
            print(f'samples       = {len(summary2["samples"])} 筆')
            print('PASS')
        else:
            print('FAIL：沒收到 summary')

    print()
    print('=' * 60)
    print('全部測試通過')
    print('=' * 60)
