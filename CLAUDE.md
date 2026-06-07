# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 專案性質

研究用「智能補手 (AI spotter) 史密斯握推系統」原型。

- **主要目標來源**：`Current_planning.txt` — 寫了「已完成」與「現在要做的事（一週內完成）」。動工前先讀這份，作為任務範圍依據。
- **背景參考**：`Project_background.txt` — 完整研究計畫書（動機、文獻、實驗設計、評估指標）。**僅作為背景理解，不必嚴格按章節執行**；遇到取捨時以 `Current_planning.txt` 為準。

當前一週要做的事（摘自 `Current_planning.txt`）+ 進度：

1. **資料擷取**：Jetson Orin NX 透過 Serial 接 Arduino 日誌 — ✅ 已完成並實機驗證
2. **資料儲存**：每組訓練結束後寫入 MongoDB（單組總時間、Rep 數、按鈕觸發時間點、張力曲線統計摘要） — ✅ 已完成（含 samples 完整存檔）
3. **AI 教練分析**：把訓練摘要送 LLM 取得文字回饋 — ✅ 已完成；2026-05-30 從遠端 Ollama 升級成 **Claude API (`claude-sonnet-4-6`) + native function calling**，LLM 自己用 6 個 tool 查 Mongo
4. **Streamlit Dashboard**：呈現曲線、歷史趨勢、教練回饋 — ✅ 已完成並通過畫面驗證（2026-05-28；mock 模式 + 多輪 chat 跑通，無錯誤）

**目前一週四項全部完成。** 2026-05-30 又補了 LLM 品質三項：①few-shot 範例（3 組）②每次發問動態帶入當下 UTC 時間 ③帶入最近一組摘要（問「這組怎樣」免再查 get_recent_set）。下一步候選（待使用者決定優先序）：實機收一輪訓練資料、Mock 模式收尾不污染 Mongo、自動觸發組結束第一句回饋。

**Schema / UI 已於 2026-05-28 第二輪整理**：移除 `f_target`、`tension_stats`；`rep_events[*].peak_F` 改名 `assist_peak_F` 且只在 `assisted=True` 時有值（normal rep 為 `None`）。UI 端：刪 `jetson/main.py`、`t` 改 `tare` 全字、攔 `a/g/h` 三個輔助參數指令、刪 `:w` alias。

## Repo layout

```
controller/          Arduino 韌體 + PlatformIO 設定
  platformio.ini     板子：megaatmega2560，src_dir=.（.ino 留原處）
  PhaseTension_Controller_v5_3.ino
  f1.0.txt           實機擷取的真實 log（T=1.0 推 3 個 rep + 末次腳踏輔助 → E-STOP）
                     set_recorder 的 __main__ 測試會 replay 這個檔案驗證 rep 演算法

jetson/              Jetson 上位端 Python（進行中）
  serial_reader.py   解析 Arduino 每行 log → dict（已完成，有離線測試）
  set_recorder.py    狀態機：偵測組邊界、rep 計數、累積 samples、輸出 summary
                     （rep 演算法 v5：向心 cycle 狀態機（IDLE/ATTEMPT/COOLDOWN）
                      + 離心觀察 + COOLDOWN merge，不依賴硬 F 閾值；
                      已用 controller/f1.0.txt replay 驗證 rep=3、失敗+輔助
                      自動 merge 成同一 rep；normal rep 不存 peak（PID overshoot
                      無物理意義），assist_peak_F 只在 assisted=True 時有值）
  mongo_writer.py    寫 summary（含 samples）進 smith_press.sets；lazy 連線、
                     失敗 raise 由呼叫端處理。也暴露 get_collection() 給
                     skills.py 用。
  live_test.py       接真實 /dev/ttyACM0 的簡易觀察腳本（只讀、無互動）
  claude_chat.py     Anthropic Claude API wrapper：run_coach(user_message,
                     chat_history, system_prompt, tools, dispatch,
                     on_tool_call=None) → str。內部跑手動 tool-use loop，
                     用 claude-sonnet-4-6 + adaptive thinking + prompt caching。
                     啟動會 load .env 讀 ANTHROPIC_API_KEY。
  skills.py          LLM 的 6 個 tool（function calling）+ JSON schema +
                     dispatch()。所有 tool 排除 samples 欄位。
                     - get_recent_set           最新一組
                     - get_history_same_weight  同重量 ±tol 過去 N 天
                     - get_sets_in_range        任意日期區間（可選重量過濾）
                     - get_progression_summary  N 天整體統計（次數/最大重量/輔助比例）
                     - get_assist_pattern       N 天輔助行為（疲勞節點/平均時長）
                     - get_set_details          依 ObjectId 鑽單組明細
                     selftest 用 _test_marker 插假資料 + delta 驗證（不依賴 DB 為空）。
  dashboard.py       Streamlit 全包介面（系統唯一互動 UI）：sidebar 指令輸入 + 即時 F
                     曲線 (30s 滑動 / 組結束切全組視圖) + 當組 metric (時長/rep/腳踏)
                     + 多輪 Claude 對話 (背景 thread + queue，UI 不阻塞)。共用
                     SetRecorder / mongo_writer / claude_chat / skills。
                     架構重點：
                       - 背景 reader_loop thread 讀 serial → 餵 recorder → 寫 Mongo
                       - 左側 fragment 每 0.5s rerun 畫曲線/metric；右側 chat
                         fragment 每 1s rerun 撈 llm_queue（不卡頁面）
                       - render 進函式先 snapshot recorder 私有欄位避免跨 thread race
                       - 組結束不再自動清 chat（保留多輪對話），改用「清空對話」按鈕
                       - 每次發問 _claude_worker 先 _build_runtime_context() 把
                         「當下 UTC 時間 + 最近一組摘要」prepend 到 user_msg，再連同
                         chat_history 餵 run_coach；on_tool_call 把 Claude 每次查資料
                         即時推進事件區（事件區看得到「[Tool]
                         get_history_same_weight(weight_kg=60)」）
                     ✅ 已通過 mock 模式畫面驗證（2026-05-28）。有 --mock 旗標可離線跑。
  .env               ANTHROPIC_API_KEY=sk-ant-... （在 .gitignore 內，不會 commit）
  .env.example       範本，給新環境參考

olllama/             舊 Ollama 範例（已不使用，留作參考）
  ollama_test.py     當時對遠端 Ollama 的最小 wrapper

.venv/               Python 虛擬環境（已建立）
requirements.txt     pyserial / pymongo / requests / streamlit / pandas / anthropic / python-dotenv
.gitignore           .venv / __pycache__ / .env
*.txt                中文研究計畫與進度
```

## 韌體（controller/）

### 燒錄

PlatformIO 專案就在 `controller/` 本身（`platformio.ini` 設定 `src_dir = .`，`.ino` 留在原處）。已驗證的環境：

- 板子：Arduino Mega 2560
- 裝置節點：`/dev/ttyACM0`
- PlatformIO CLI：`~/.platformio/penv/bin/pio`（已寫進 `~/.bashrc`，新 shell 直接 `pio` 可用）
- 相依函式庫：`bogde/HX711@^0.7.5`、`dfrobot/DFRobot_GP8403@^1.0.0`（**注意：registry 沒有 1.0.2，鎖 1.0.0 才抓得到**）

**每次燒錄流程（複製即用）**：

```bash
# 1. 確認板子有被偵測到
ls /dev/ttyACM0

# 2. 進專案目錄
cd /home/user/project/controller

# 3. 編譯 + 上傳(PlatformIO 會自動找 /dev/ttyACM0)
pio run -t upload

# 4. 開 Serial Monitor 看開機訊息與 100ms log
pio device monitor       # 退出: Ctrl-C
```

**常見狀況**：

- `Permission denied: /dev/ttyACM0` → `sudo usermod -aG dialout $USER` 後登出再登入，或暫時 `sudo chmod 666 /dev/ttyACM0`
- 同時插多個 USB 序列裝置 → `pio run -t upload --upload-port /dev/ttyACM0`
- 只想驗證程式碼能編過、不燒板子 → `pio run`（不加 `-t upload`）
- 改 `lib_deps` 版本後抓不到 → 用 `pio pkg search <name>` 確認 registry 上實際存在的版本

### 架構速覽（讀懂 `.ino` 之前先看這段）

- **硬體**：HX711 + S 型 load cell（張力）、GP8403 I²C DAC（馬達轉速）、兩顆繼電器（FWD 收繩 / REV 放繩）、E-Stop 按鈕、Tare 按鈕、**D33 LA38 腳踏按鈕**。
- **控制迴圈**：每 `scale.is_ready()` 取樣一次，EMA 兩層濾波得 `dFdt_ultra`，再進入 `runControl()` 跑 PID + 多狀態機。
- **狀態機 (`CtrlState`)**：`NORMAL / DEAD / GRACE / POSTSTOP / REVHOLD / BRAKE / SLACK / APPROACH / ASSIST`。狀態碼會印在日誌 `st=` 欄位。
- **多層安全機制**（v5.3 的設計重點）：
  1. `F_INVALID_*` 越界 → E-Stop
  2. `F_SAFETY_MAX`（一般）/ `ASSIST_F_SAFETY_MAX`（腳踏踩住時）超過 → E-Stop
  3. `MAX_CONTINUOUS_REEL_MS`（10 s 連續收／放繩）→ E-Stop（輔助模式改用 `ASSIST_MAX_HOLD_MS`）
  4. `RAW_JUMP_BRAKE_KG` raw 值單拍跳變 → 立即 hardStop（**輔助模式略過**）
  5. REV 過度放繩 (`F < REV_SLACK_HARD_STOP_F`) → hardStop
  6. SLACK / APPROACH 兩階段限速，避免冷啟動暴衝
- **腳踏輔助 (ST_ASSIST)**：D33 踩下 → **完全略過 PID**，直接以固定 DAC（時間基準斜坡）收繩；放開 → 交還 PID（`setSpeed()` 內建斜坡避免瞬斷）。改參數時要分清楚「一般模式」vs「輔助模式」常數，命名前綴 `ASSIST_` 的都是後者。
- **腳踏觸發是 AI 標註的關鍵時間點** — 每次踩下時間都會記在日誌，後續會成為 Ollama 分析訓練的依據之一。

### Serial 介面

115200 baud。指令：
- `r` run / `p` pause / `s` stop(E-Stop) / `c` clear E-Stop / `t` tare
- `f<kg>` 設目標張力（會檢查 ≤ `F_SAFETY_MAX * 0.8`）
- `a<dac>` 輔助固定 DAC / `g<mV/s>` 輔助斜坡速率 / `h<kg>` 輔助張力天花板
- `?` 列印狀態

每 100 ms 輸出一行 log，欄位順序：`F dF Fp T P I D u dir dD st dac e`。**這是 Jetson 端要解析的 schema** — 改欄位順序前先確認上位端會跟著改。

### Load cell 校準

`CALIBRATION_FACTOR = -88270.73f` 是當前 load cell 的固定值，**重新接線或換 cell 後必須重校**。開機時若 EEPROM 有存 offset 會自動載入（`[BOOT] loaded saved offset: <值>`），**不要隨意重新 tare**。Tare 用 `t` 指令或 D32 按鈕，offset 存 EEPROM（magic byte `0xA5` @ `sizeof(long)`）。

## 上位 Python（jetson/）

### 執行方式

第一次先確認 `jetson/.env` 有設定 `ANTHROPIC_API_KEY`（沒設的話 chat 一發問就會 401）。
`.env.example` 是範本，`cp .env.example .env` 後填 key 即可。

```bash
cd /home/user/project
source .venv/bin/activate

# 離線單元測試（不需接板子）
python jetson/serial_reader.py   # 測試行解析
python jetson/set_recorder.py    # 狀態機 + replay controller/f1.0.txt 驗證 rep=3
python jetson/skills.py          # 6 個 LLM tool；插假資料 + delta 驗證再清掉
python jetson/claude_chat.py     # 真的打 Anthropic API（會花一點點錢，~$0.001）

# Streamlit Dashboard（系統唯一互動 UI；曲線 + metric + 多輪 chat）
streamlit run jetson/dashboard.py             # 接真實 /dev/ttyACM0
streamlit run jetson/dashboard.py -- --mock   # 不接板子，跑假資料

# 接真實板子的純觀察腳本（不互動）
python jetson/live_test.py
```

`dashboard.py` / `live_test.py` / `pio device monitor` **三選一**，
都會搶 `/dev/ttyACM0`，同時開會失敗或互相吃 byte。

`dashboard.py` 操作：瀏覽器開 `http://localhost:8501`，sidebar 輸入指令、主畫面看 F 曲線
+ metric、右側欄跟 Ollama 對話。詳見 `jetson/dashboard.py` 開頭註解。

本機指令（不送 Arduino）：
- `w60` 或 `w 60`：設定下一組槓上重量（**必填**，沒設時送 `r` 會被攔下）。空格可有可無。
- `w`：顯示目前已設定的重量

被攔下的指令（保護用，不送 Arduino）：
- `t` / `tare`：dashboard 不開放 tare，要 tare 請按 Arduino D32 實體按鈕
- `f<數字>`：T 已鎖定 1.0；要改 T 需重新校 PEAK_FACTOR 並改韌體
- `a<數字>` / `g<數字>` / `h<數字>`：腳踏輔助參數已鎖定韌體預設，要調改 .ino 重燒

Arduino 直送指令：`r` `p` `s` `c`（RUN / PAUSE / STOP / CLEAR）。
Claude 教練分析：右側欄 chat 輸入框，使用者隨時可發問；Claude 自動呼叫 skills.py 的 tool 查所需資料（最新一組 / 同重量歷史 / 時間區間 / 整體統計 / 輔助模式 / 單組明細）。事件區會即時印出 `[Tool] xxx(args)`。

`barbell_weight_kg`（`w <kg>` 設定）跟 Arduino 的 T 是兩回事：T=1.0 是 AI 補手控張力，鎖死；`barbell_weight_kg` 是使用者實際槓上重量（純標籤，寫 MongoDB 給 LLM 比對用）。

### jetson/ 模組關係

```
serial_reader.parse_log_line(raw_str)
    ↓ dict（line_type='log' 或 'event'）
set_recorder.SetRecorder.feed(row, ts)
    ↓ summary dict（組結束時，含 samples 陣列）
mongo_writer.write_set(summary) → _id

# dashboard 右側 chat 發問觸發（背景 thread）
dashboard._claude_worker(user_msg, chat_history, queue, state)
    ↓ _build_runtime_context() prepend「當下 UTC 時間 + 最近一組摘要」到 user_msg
    ↓ 餵進 run_coach
claude_chat.run_coach(...)
    ├─ Claude (claude-sonnet-4-6) 決定要不要 / 用哪個 tool
    ├─ skills.dispatch(tool_name, args) → 查 Mongo → tool_result
    │     （on_tool_call 把 [Tool] xxx 推進事件區）
    └─ 迴圈直到 stop_reason == "end_turn"
    ↓ 最終文字 → push llm_queue → 下次 fragment rerun 顯示
```

- `serial_reader`：純解析，無狀態，可獨立測試。
- `set_recorder`：狀態機（IDLE ↔ RUNNING），不依賴 numpy（手算統計）。
  RUNNING 時把每筆 log（13 個 Arduino 欄位 + `t_offset_s`）append 進 `_samples`，
  組結束時整批塞進 summary['samples']。一組 ~30-90s → 300-900 筆 ≈ 100KB，
  遠低於 MongoDB 16MB 文件上限，嵌入式存最簡單。
- `mongo_writer`：lazy 初始化 MongoClient（`import` 不會嘗試連線，方便 `--mock`
  模式啟動）。失敗 raise，`dashboard.reader_loop` 接住印警告，不影響 UI。
- **Rep 計數邏輯（v5，2026-05-28）**：向心 cycle 狀態機 + 全域離心觀察 + COOLDOWN merge。**改動演算法前先讀 set_recorder.py 開頭那段註解（v1/v2/v3/v4 為什麼錯都在那邊）**。核心理念：rep = 「下放（離心）」+「推上（向心）」完整 cycle，不靠任何 F 絕對閾值。
  - **狀態機（per attempt）**：
    - `IDLE → ATTEMPT`：`F > ATTEMPT_ENTER_F (0.5)` 且 `dir==1`
    - `ATTEMPT → COOLDOWN`：`F < ATTEMPT_EXIT_F (0.4)` 連續 `SUSTAIN_K (3)` 拍 且 `st!=8`
    - `COOLDOWN → ATTEMPT`：`F > COOLDOWN_RESUME_F (0.8)` 或 `st==8`（同 rep 延續，例如腳踏接管）
    - `COOLDOWN → commit`：超過 `COOLDOWN_TIMEOUT_S (1.5s)` 沒回 ATTEMPT
  - **離心追蹤**：`dir==-1` 連續 3 拍 → `_had_eccentric=True`，組內**不重置**（每次離心物理上屬於下一個 rep，旗標留著等下次 commit 用）
  - **Commit 規則（v5）**：
    - `_att_had_eccentric==True`（ATTEMPT 進入瞬間的快照） → rep++，記 `assisted, assist_peak_F, assist_start_t_offset_s, assist_duration_s`
    - 否則 → 純向心 attempt（起槓 / 收槓 / 調整 / isometric hold），不計
  - **assist_peak_F 只在 assisted=True 時有值**：normal rep 的 peak 純屬 PID overshoot 沒物理意義（CALIBRATION_FACTOR 對 T=1.0 的補償延遲），不存
  - **失敗+輔助 = 同一 rep**：自力推不動 F 掉下來進 COOLDOWN，1.5s 內 `st=8` 接管 → 回 ATTEMPT 續同一 attempt，commit 時記 `assisted=True`、`assist_peak_F` 反映輔助馬達峰值張力
  - **每次 `[CMD] RUN` 會 `_reset()`** → 下一組重新起槓
  - **E-STOP / PAUSE 中斷正在進行的 attempt**：強制 commit（reason='set_end'）
  - 對 `controller/f1.0.txt` 標註結果：起槓不計（純向心無離心 credit）、rep 1/2 自力（不存 peak）、rep 3 assisted（peak=11.53kg, dur=3.6s，含自力 1.88 失敗 + 腳踏輔助合併）
  - ⚠️ **實機驗證待補**：v5 換掉 v4 演算法後尚未實機跑過，需收一輪訓練資料驗證 ATTEMPT_ENTER/EXIT/RESUME 與 COOLDOWN_TIMEOUT_S 是否需微調
  - ⚠️ **T 已鎖定**：v5 雖然不依賴 T 算閾值，但其他安全機制仍綁 T=1.0；`dashboard.handle_command` 會攔下 `f<kg>` 指令不送 Arduino
  - ℹ️ **起槓偵測改用「離心觀察」**：v5 不再用「組內第一個 attempt = 起槓」的 heuristic，改成「commit 前有沒有觀察過離心」物理規則，更 robust
- **腳踏事件**：`st` 0→8 上升緣記在獨立 `pedal_events`，作「使用者求救／疲勞」標記給 LLM，**不是** rep 指標。`during_rep` = `_rep_count + 1`（當下正在嘗試的 rep；起槓階段 = 1）。
- **rep_events 結構**：`[{rep, t_offset_s, assisted, assist_peak_F, assist_start_t_offset_s, assist_duration_s}]`。`t_offset_s` 是 attempt 啟動時間（向心開始）。`assist_*` 在 assisted=False 時皆為 None / 0.0；`assist_peak_F` 在 assisted=True 時為「整段 attempt 含輔助的最大 F」。

### Summary dict 結構（set_recorder 輸出 / MongoDB 文件）

```python
{
  "timestamp_start":   datetime(2026, 5, 25, ..., tzinfo=utc),  # datetime 物件，
  "timestamp_end":     datetime(...),                            #   PyMongo 自動轉 BSON Date
  "duration_s":        90.3,
  "barbell_weight_kg": 60.0,             # w <kg> 設定的槓上重量；None 表示未設定
  "rep_count":         3,
  "rep_events":      [{"rep": 1, "t_offset_s": 14.2, "assisted": False,
                       "assist_peak_F": None,
                       "assist_start_t_offset_s": None, "assist_duration_s": 0.0},
                      {"rep": 3, "t_offset_s": 31.2, "assisted": True,
                       "assist_peak_F": 11.53,
                       "assist_start_t_offset_s": 32.2, "assist_duration_s": 3.6}, ...],
  "pedal_events":    [{"t_offset_s": 32.2, "during_rep": 3}, ...],
  "end_reason":      "[CMD] PAUSE / IDLE",  # 或 [E-STOP] ...
  "samples":         [{"F": 0.30, "dF": 0.1, "Fp": 0.31, "T": 1.0,
                       "P": 50, "I": 5, "D": 10, "u": 65, "dir": 1, "dD": 1,
                       "st": 6, "dac": 1300, "e": 0, "t_offset_s": 0.1}, ...],
}
```

- 移除欄位（2026-05-28 schema 整理）：`f_target`（T 永遠 1.0 冗餘）、`tension_stats`（mean/std/max/min 在 T 鎖定下無物理意義）。原本的 `rep_events[*].peak_F` 改名為 `assist_peak_F`，並且**只在 assisted=True 時有值**。
- `pedal_events` 沒有 `rep` 欄位，而是 `during_rep` = 「踩腳踏當下正在嘗試的 rep 編號」。
- `timestamp_start/end` 存 datetime 物件，Mongo query 可直接用日期 operators
  （`{"timestamp_start": {"$gte": datetime.now() - timedelta(days=7)}}`）。
- `samples` 陣列每筆 = parse_log_line() 的完整 dict（去 `line_type`/`raw`）+ `t_offset_s`。
  送 Ollama 前要 `summary.pop('samples')` — LLM 不該看 900 筆數值，吃 token 又沒意義。
- 改 schema 前要先升級下游消費端（dashboard.py 與 mongo_writer 嵌入式存所以 schema 改動小但要同步）。

### LLM 用法：Claude API + native function calling（2026-05-30 起）

`jetson/claude_chat.py` + `jetson/skills.py` 兩檔搭配：
- `run_coach(user_msg, chat_history, system_prompt, tools, dispatch, on_tool_call) → str`
  - 模型 `claude-sonnet-4-6`（使用者指定；要改 Opus 一定要使用者明確同意，不要自己升級）
  - `thinking={"type": "adaptive"}`：讓 Claude 自己決定要不要思考、想多深；tool use 場景下會自動 interleaved thinking
  - Prompt caching：top-level `cache_control={"type":"ephemeral"}`，多輪對話自動 cache 前一輪 messages，降低 token 成本
  - 手動 tool-use loop（不用 SDK 的 `tool_runner`），方便用 `on_tool_call` callback 把每次 tool 呼叫推進事件區
  - 失敗 raise；dashboard 背景 thread 接住印警告，UI 不阻塞
- `skills.TOOLS` + `skills.dispatch(name, args)`：6 個 tool，定義 + 實作分開
- `dashboard.py` 右側 chat：多輪對話（messages 保留歷史；組結束**不自動清**，要靠「清空對話」按鈕）；
  發問時 `_claude_worker` thread 跑 `run_coach`，`on_tool_call` 把 `[Tool] xxx(args)` 推進 `state.event_log`
- **system prompt（`LLM_SYSTEM_PROMPT`）= 人設 + glossary + few-shot**（2026-05-30 加 3 組「資料 → 理想回覆」範例：正常組 / 跟上週比 / E-STOP 中止）。這段穩定不變，吃 prompt caching。
- **動態 runtime context（`_build_runtime_context`）**：每次發問即時組「當下 UTC 時間 + 最近一組摘要（結束時間/重量/reps/時長/結束原因/哪幾下輔助/腳踏次數，**不含 samples**）」，prepend 到**該輪 user_msg**（不進 system prompt，避免每分鐘變動的時間戳破壞快取；只加本輪，chat_history 仍存乾淨原文）。效果：相對時間查詢（上週/這個月）有 UTC 基準；問「這組怎樣」可直接答、免再呼叫 `get_recent_set`。

設定：
- API key：`jetson/.env` 內 `ANTHROPIC_API_KEY=sk-ant-...`（`.env` 在 `.gitignore`）
- claude_chat.py import 時用 `python-dotenv` 自動 load
- 成本：每次發問約 input 2-5K tokens + output 200-500 tokens，sonnet-4-6 約 $0.005-0.015/問；prompt caching 命中後更便宜

舊的 Ollama 整合（`jetson/ollama_chat.py`、`jetson/mongo_query.py`、`dashboard.build_chat_context()`）已全部移除，不要再參考；`olllama/` 資料夾的 `llava_anImage*.py` 跟 `ollama_test.py` 也都不再使用。

### LLM 未來可選擇性加強（目前不在範圍）

- ~~**Few-shot prompting**~~ ✅ 已於 2026-05-30 完成：`LLM_SYSTEM_PROMPT` 末尾已含 3 組「資料 → 理想回覆」範例（正常組 / 跟上週比 / E-STOP）。要再調語氣就改那段範例。

- **組結束自動觸發第一句回饋**
  - 現在 dashboard 組結束什麼都不做，要使用者主動發問才會跑 Claude。
  - 可在 `reader_loop` 偵測到 summary 時自動 spawn 一個 worker 跑 `run_coach("這組怎麼樣？", ...)`，把回覆塞進 chat_history。
  - 風險：每組就燒一次推論，可能講出使用者不想聽的話。

- **加新 tool / Mongo aggregation pipeline**
  - 目前 6 個 tool 涵蓋了「最新一組 / 歷史比對 / 區間查詢 / 整體統計 / 輔助模式 / 單組明細」。
  - 若要加（例如「跨設備比較」「分時段統計」），改 `skills.py`：寫 Python 函式 + 加進 `TOOLS` 跟 `_REGISTRY`，dispatch 自動撿到。

### 虛擬環境

`.venv/` 已建立，`requirements.txt` 目前：`pyserial`、`pymongo`、`requests`、`streamlit`、`pandas`、`anthropic`、`python-dotenv`。

```bash
source .venv/bin/activate   # 每次開新 shell 要執行
```

新增依賴時先裝再更新 `requirements.txt`：

```bash
pip install <套件>
echo "<套件>" >> requirements.txt
```

不要安裝 `openai`、`torch`、`numpy` 等與當前目標無關的套件（Claude 用官方 `anthropic` SDK，不要為了一致性換成 `openai` 的相容介面）。

### MongoDB

連線：`mongodb://localhost:27017`，無驗證；database=`smith_press`，目前 collection 只有 `sets`（將來加 `set_analyses` 存 Ollama 回覆）。文件結構就是上方 summary dict。

```bash
# 確認服務狀態
mongosh --eval 'db.adminCommand("listDatabases")'

# 看最新一筆摘要（不含 samples 太長）
mongosh --quiet smith_press --eval 'printjson(db.sets.findOne({}, {samples: 0}))'

# 看 samples 完整內容
mongosh --quiet smith_press --eval 'printjson(db.sets.findOne({}))'

# 清空 sets（之前的測試資料）
mongosh --quiet smith_press --eval 'db.sets.deleteMany({})'
```

寫入流程：`dashboard.reader_loop` 收到 SetRecorder summary → 呼叫 `mongo_writer.write_set(summary)`
→ 失敗時事件區顯示 `[Mongo 警告] 寫入失敗：...`，**reader thread 不中斷**（資料會丟，但 UI 還活著）。
mongod 沒開時 `serverSelectionTimeoutMS=2000` 會 2 秒失敗、不卡 30 秒。

讀取流程：`skills.py` 各 tool 也透過 `mongo_writer.get_collection()` 拿 collection（重用同一個 MongoClient），projection 一律排除 `samples` 欄位（LLM 不該看 900 筆數值）。

## 與使用者互動慣例

- 文件與註解多為繁體中文 — log 字串／註解／回覆保持中文一致性。
- 韌體變更要保留 v5.x 開頭那段「為什麼改、改了什麼」的變更說明區塊（除錯與審閱的主要線索）。
- 安全相關常數（`*_SAFETY_MAX`、`*_HARD_STOP_F`、`MAX_CONTINUOUS_REEL_MS`）改動前先確認 — 這些直接關係到受試者安全。
- 別擴充規格：除非使用者明確要求，不要順手加 streaming、agent framework、多模態、Managed Agents 等。目前 LLM 整合已包含 function calling + prompt caching + adaptive thinking，不要再升級到 Managed Agents 或加 Computer Use 等大型功能。
- 模型用 `claude-sonnet-4-6`，不要自作主張升 Opus；要改一定要使用者明確同意。
- 一步一步實作：每寫完一個檔案就先讓使用者確認輸出正確，再進下一步。
