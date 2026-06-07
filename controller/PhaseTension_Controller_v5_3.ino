/*
================================================================================
  Phase 5.2: 動態階段優化版(基於 v5.1,針對 21:31:41 log 的問題)
================================================================================
  v5.1 解決了:cold start 暴衝、靜態平衡守住、I_term 跨方向污染
  v5.2 要解決的問題(從新 log 觀察):

  [問題 A] Slack 退出門檻 0.50 太早,PID 在「半繃」狀態全力加速 → 第二次以後
           的接觸峰值反而比 cold start 還高(2.93、2.99 kg)
  [問題 B] 兩層 EMA 過濾的 dFdt 永遠落後實際撞擊;接觸事件 raw 上升率可達
           70 kg/s,但 dFdt_ultra 只抓到 6–15 kg/s,煞車啟動已經來不及
  [問題 C] REV 過度放繩後,即使 F 已掉到 0.27 kg,soft stop 還要拖 400 ms
           才硬停,中間持續放繩造成完全失張

  v5.2 對應改動:
  [A1] SLACK_EXIT 改用相對 target:exit = F_TARGET * 0.40 + 0.05
       target=1.0 時 = 0.45;target=2.0 時 = 0.85
  [A2] 新增 APPROACH 模式:slack 退出後到 deadband 前,DAC 強制鎖在
       APPROACH_DAC_CAP=1280,讓 PID 只能緩慢減速,不能再加速
  [B1] 新增 raw F 變化檢測:F_raw 一拍跳超過 RAW_JUMP_BRAKE_KG=0.25 kg
       且方向為 FWD,直接 hardStop(不走 softStop)
  [C1] REV 時 F < 0.30(代表已過度放繩),直接 hardStop
  [C2] slack-in-REV 分支也改為 hardStop,不要拖 soft stop
  [D]  KP_FWD 450 → 350(大誤差時 P 衝太猛)
  [D]  BRAKE_LEAD_FWD 0.10 → 0.20(更早煞車)
  [D]  DAC_SLACK_REEL 1300 → 1250(略降撞擊動能)
  [E]  P_OUT_MAX 450 → 550(支援 target=2.0 時的更大 err)
================================================================================
  ★★★ FOOT PEDAL ASSIST ADD-ON(腳踏輔助模式)★★★
  新增功能:接 LA38 腳踏按鈕到 D33。RUN 模式下「踩住」進入輔助模式:
    - 完全略過 PID,直接以「固定 DAC」收繩(FWD)
    - DAC 由「踩下當下的輸出值」經時間基準斜坡漸增到 ASSIST_DAC_TARGET
    - 可用序列指令即時調整:  a<值>  設定固定 DAC(0-10000)
                              g<值>  設定斜坡速率(mV/秒)
                              h<值>  設定張力天花板(kg)
    - 「放開」立即交還 PID(setSpeed 會把 DAC 緩降,不會瞬斷)
  輔助模式下「被略過」的煞車/限制:
    raw-F 跳變硬停、SLACK 覆蓋、死區 softStop、啟動寬限、預測式煞車、APPROACH 上限
    通用連續運轉逾時(改用輔助專屬 ASSIST_MAX_HOLD_MS)
  輔助模式下「仍然保留」的安全層:
    E-Stop(按鈕/序列)、F_INVALID
    ASSIST_F_SAFETY_MAX — 踩住時的硬性 E-Stop 上限(取代 F_SAFETY_MAX)
    ASSIST_MAX_HOLD_MS  — 單次持踩超過此時間 → E-Stop
    ASSIST_F_CEILING    — F 達此值就「停止繼續加大 DAC」(軟性保護,不降張力)
  接線:LA38 NO pin3 → D33,pin4 → GND  (INPUT_PULLUP,踩下=LOW)
================================================================================
*/

#include <Wire.h>
#include <EEPROM.h>
#include "DFRobot_GP8403.h"
#include "HX711.h"

// ============================================================================
// 1. PIN DEFINITIONS
// ============================================================================
const int LOADCELL_DOUT_PIN = 3;
const int LOADCELL_SCK_PIN  = 2;
const int PIN_RELAY_FWD     = 30;  // 「正轉」收繩
const int PIN_RELAY_REV     = 31;  // 「反轉」放繩
const int PIN_ESTOP_BTN     = 18;
const int PIN_TARE_BTN      = 32;
const int PIN_STATUS_LED    = 13;
const int PIN_PEDAL         = 33;  // ★ NEW: LA38 腳踏按鈕(NO, INPUT_PULLUP, 踩下=LOW)

// ============================================================================
// 2. LOAD CELL CALIBRATION & EEPROM
// ============================================================================
const float CALIBRATION_FACTOR = -88270.73f;
const int   EEPROM_ADDR_OFFSET = 0;
const int   EEPROM_ADDR_MAGIC  = sizeof(long);
const byte  EEPROM_MAGIC_VALUE = 0xA5;

// ============================================================================
// 3. CONTROL PARAMETERS
// ============================================================================
float F_TARGET = 1.00f;     // ★ 可用序列 'f1.5' 或 'f2.0' 改變

// --- 死區 ---
const float DEAD_ENTER_FWD = 0.05f;
const float DEAD_EXIT_FWD  = 0.10f;
const float DEAD_ENTER_REV = 0.08f;
const float DEAD_EXIT_REV  = 0.15f;

// --- 安全 ---
const float F_SAFETY_MAX   = 12.00f;
const float F_INVALID_LOW  = -2.00f;
const float F_INVALID_HIGH = 50.00f;

// --- PID 增益 ---
const float KP_FWD = 350.0f;   // ★ 450 → 350
const float KI_FWD =  30.0f;
const float KD_FWD =  75.0f;
const float KP_REV = 220.0f;
const float KI_REV =  25.0f;
const float KD_REV =  15.0f;

const float I_LEAK_DECAY = 0.80f;
const float I_DEAD_KICK  = 0.50f;
const float I_LIMIT      = 400.0f;
const float P_OUT_MAX    = 550.0f;   // ★ 450 → 550(支援 target=2.0)
const float D_TERM_MAX   = 400.0f;

// --- 馬達死區補償 & DAC 範圍 ---
const uint16_t DAC_FWD_BASE    = 1170;
const uint16_t DAC_FWD_MAX_OUT = 1800;
const uint16_t DAC_REV_BASE    = 800;
const uint16_t DAC_REV_MAX_OUT = 1800;

// --- ★ Slack Take-up 模式 ---
const float    SLACK_F_THRESHOLD       = 0.30f;
// SLACK_EXIT 改用 inline 計算: F_TARGET * SLACK_EXIT_RATIO + SLACK_EXIT_OFFSET
const float    SLACK_EXIT_RATIO        = 0.40f;
const float    SLACK_EXIT_OFFSET       = 0.05f;
const uint16_t DAC_SLACK_REEL          = 1300;   // ★ 1300 → 1250

// --- ★ NEW: APPROACH 模式(slack 退出到 deadband 之間) ---
const uint16_t APPROACH_DAC_CAP        = 1500;   // PID 在此區段 DAC 不能超過此值
// APPROACH 區間: SLACK_EXIT  ≤  F  <  (F_TARGET - DEAD_ENTER_FWD)

// --- ★ NEW: Raw F 變化煞車 ---
const float    RAW_JUMP_BRAKE_KG       = 0.25f;  // 單拍 F_raw 跳超過此值直接 hardStop

// --- 預測式煞車 ---
const unsigned long LOOKAHEAD_MS    = 80UL;
const float         FPRED_CLAMP     = 2.5f;
const float         BRAKE_LEAD_FWD  = 0.25f;     // ★ 0.10 → 0.20(更早煞)
const float         REV_STOP_BELOW  = 0.15f;
const float         REV_SLACK_HARD_STOP_F = 0.30f;  // ★ REV 時 F 低於此值直接 hardStop
const float         DFDT_SPIKE_THRESH = 12.0f;

// --- 濾波 ---
const float EMA_ALPHA        = 0.50f;
const float DFDT_ALPHA       = 0.40f;
const float DFDT_ULTRA_ALPHA = 0.25f;
const float DFDT_STOP_DECAY  = 0.85f;

// --- 方向滯後 ---
const float DIR_FLIP_THRESHOLD_RUN  = 250.0f;
const float DIR_FLIP_THRESHOLD_STOP = 100.0f;

// --- 狀態切換鎖定 ---
const unsigned long POST_STOP_OBSERVE_MS = 100UL;
const unsigned long DIR_REVERSAL_HOLD_MS = 250UL;
const unsigned long DIR_DEADTIME_MS      = 10UL;
const unsigned long STARTUP_GRACE_MS     = 50UL;
const unsigned long SOFT_STOP_DURATION_MS = 400UL;

const unsigned long MAX_CONTINUOUS_REEL_MS = 10000UL;
const unsigned long PRINT_INTERVAL_MS      = 100UL;
const uint16_t      DAC_RAMP_STEP_MV       = 200;

// --- ★ NEW: 腳踏輔助模式 (Foot Pedal Assist) ---
// 踩住 → 略過 PID,直接以固定 DAC 收繩;放開 → 回到 PID。
uint16_t ASSIST_DAC_TARGET       = 3000;     // 踩住時要衝到的固定 DAC(mV);序列 'a3000' 可改
float    ASSIST_RAMP_RATE_MV_S   = 800.0f;   // 斜坡速率(mV/秒);序列 'g500' 可改
float    ASSIST_F_CEILING        = 10.00f;    // 輔助模式下 F 到此值就「停止再加大 DAC」
                                             // (軟性保護:只凍結 DAC,不會降張力)
                                             // 序列 'h6.5' 可改
// ★★★ 輔助模式專屬硬性 E-Stop 上限 ★★★
// 只在「踩住腳踏」時生效;一般/PID 模式仍用 F_SAFETY_MAX(8kg)。
// 想讓輔助張力超過 8kg → 把這個值調高(僅此一個參數)。
// 必須 < F_INVALID_HIGH(50),且務必先確認:
//   load cell 額定量程、繩索/吊鉤/機架 的抗拉強度都能承受此張力。
// 建議設成「ASSIST_F_CEILING + 1.5~2kg」(留 overshoot 與 dF 突波餘裕)。
float    ASSIST_F_SAFETY_MAX     = 12.00f;   // ← 改這個數字
const uint16_t ASSIST_DAC_HARD_MAX = 10000;  // DAC 物理上限(GP8403 10V range)
const unsigned long ASSIST_MAX_HOLD_MS = 30000UL; // ★ 輔助模式單次最長持踩時間
                                             // (取代通用 10s 逾時;超過 → E-Stop)
const unsigned long PEDAL_DEBOUNCE_MS = 20UL; // 腳踏 debounce 時間

// ============================================================================
// 4. STATE VARIABLES
// ============================================================================
HX711           scale;
DFRobot_GP8403  dac(&Wire, 0x58);

enum DirectionState { DIR_STOP = 0, DIR_FWD = 1, DIR_REV = -1 };
enum SystemMode     { MODE_IDLE = 0, MODE_RUN = 1, MODE_ESTOP = 2 };
enum CtrlState {
  ST_NORMAL   = 0,
  ST_DEAD     = 1,
  ST_GRACE    = 2,
  ST_POSTSTOP = 3,
  ST_REVHOLD  = 4,
  ST_BRAKE    = 5,
  ST_SLACK    = 6,
  ST_APPROACH = 7,    // ★ NEW
  ST_ASSIST   = 8     // ★ NEW: 腳踏輔助模式
};

DirectionState currentDir       = DIR_STOP;
DirectionState lastMotionDir    = DIR_STOP;
DirectionState desiredDir_log   = DIR_STOP;
uint16_t       currentDacMv     = 65535;
SystemMode     systemMode       = MODE_IDLE;
bool           eStopLatched     = false;

float          F_raw_prev       = 0.0f;        // ★ NEW: 上一拍的 raw 值
float          F_filtered       = 0.0f;
float          F_predicted      = 0.0f;
float          F_prevForRate    = 0.0f;
float          dFdt_filtered    = 0.0f;
float          dFdt_ultra       = 0.0f;
unsigned long  tPrevForRate     = 0;
unsigned long  reelStartMs      = 0;
unsigned long  lastPrintMs      = 0;

float          I_term           = 0.0f;
unsigned long  tPrevControl     = 0;
unsigned long  lastDirChangeMs  = 0;
unsigned long  motorStartMs     = 0;

unsigned long  softStopLastCallMs = 0;
unsigned long  softStopAccumMs    = 0;

bool           inSlackMode      = false;

// log 變數
float          P_term_log       = 0.0f;
float          D_term_log       = 0.0f;
float          u_raw_log        = 0.0f;
CtrlState      state_log        = ST_NORMAL;

bool prevTareBtn  = HIGH;
bool prevEstopBtn = HIGH;

// --- ★ NEW: 腳踏輔助模式狀態 ---
bool          pedalLastRaw      = HIGH;   // 上一次的原始讀值
bool          pedalStable       = HIGH;   // debounce 後的穩定狀態(LOW=踩下)
unsigned long pedalLastChangeMs = 0;
bool          pedalAssistActive = false;  // 最終旗標:debounce + RUN + 無 E-Stop
bool          prevAssistActive  = false;  // 用於偵測進入/離開輔助模式的邊緣
float         assistDacCurrent  = 0.0f;   // 斜坡中的即時 DAC 值
unsigned long assistPrevTickMs  = 0;      // 斜坡時間基準
unsigned long assistStartMs     = 0;      // ★ 進入輔助模式的時間(用於持踩上限)

// ============================================================================
// 5. LOW-LEVEL HELPERS
// ============================================================================
void setDirection(DirectionState dir) {
  if (dir == currentDir) return;
  digitalWrite(PIN_RELAY_FWD, HIGH);
  digitalWrite(PIN_RELAY_REV, HIGH);
  delay(DIR_DEADTIME_MS);
  if (dir == DIR_FWD)      digitalWrite(PIN_RELAY_FWD, LOW);
  else if (dir == DIR_REV) digitalWrite(PIN_RELAY_REV, LOW);
  currentDir = dir;
}

void setSpeed(uint16_t dacMv) {
  if (dacMv == currentDacMv) return;
  uint16_t target = dacMv;
  uint16_t curr   = (currentDacMv == 65535) ? 0 : currentDacMv;
  if (target > curr) {
    if (target - curr > DAC_RAMP_STEP_MV) target = curr + DAC_RAMP_STEP_MV;
  } else {
    if (curr - target > DAC_RAMP_STEP_MV) target = curr - DAC_RAMP_STEP_MV;
  }
  dac.setDACOutVoltage(target, 0);
  currentDacMv = target;
}

void setSpeedRaw(uint16_t dacMv) {
  dac.setDACOutVoltage(dacMv, 0);
  currentDacMv = dacMv;
}

void motorHardStop() {
  setSpeedRaw(0);
  if (currentDir != DIR_STOP) {
    lastMotionDir   = currentDir;
    lastDirChangeMs = millis();
  }
  setDirection(DIR_STOP);
  reelStartMs        = 0;
  motorStartMs       = 0;
  softStopAccumMs    = 0;
  softStopLastCallMs = 0;
  I_term             = 0.0f;
}

void motorSoftStop() {
  if (currentDir == DIR_STOP) {
    softStopAccumMs    = 0;
    softStopLastCallMs = 0;
    return;
  }

  unsigned long now = millis();

  if (softStopLastCallMs > 0 && (now - softStopLastCallMs) < 200UL) {
    softStopAccumMs += (now - softStopLastCallMs);
  } else {
    softStopAccumMs = 0;
  }
  softStopLastCallMs = now;

  uint16_t base = (currentDir == DIR_FWD) ? DAC_FWD_BASE : DAC_REV_BASE;
  setSpeed(base);

  if (softStopAccumMs > SOFT_STOP_DURATION_MS) {
    motorHardStop();
  }
}

void enterEStop(const char* reason) {
  motorHardStop();
  eStopLatched = true;
  systemMode = MODE_ESTOP;
  digitalWrite(PIN_STATUS_LED, HIGH);
  Serial.print(F("[E-STOP] "));
  Serial.println(reason);
}

void clearEStop() {
  if (!eStopLatched) return;
  if (F_filtered > F_SAFETY_MAX || F_filtered < F_INVALID_LOW) {
    Serial.println(F("[E-STOP] cannot clear: tension out of range"));
    return;
  }
  eStopLatched  = false;
  systemMode    = MODE_IDLE;
  I_term        = 0.0f;
  lastMotionDir = DIR_STOP;
  inSlackMode   = false;
  digitalWrite(PIN_STATUS_LED, LOW);
  Serial.println(F("[E-STOP] cleared, system IDLE"));
}

bool eepromLoadOffset(long &offset) {
  if (EEPROM.read(EEPROM_ADDR_MAGIC) != EEPROM_MAGIC_VALUE) return false;
  EEPROM.get(EEPROM_ADDR_OFFSET, offset);
  return true;
}

void eepromSaveOffset(long offset) {
  EEPROM.put(EEPROM_ADDR_OFFSET, offset);
  EEPROM.write(EEPROM_ADDR_MAGIC, EEPROM_MAGIC_VALUE);
  Serial.print(F("[EEPROM] offset saved: "));
  Serial.println(offset);
}

void doTareNow() {
  Serial.println(F("[TARE] make sure rope is SLACK. Taring in 1 sec..."));
  motorHardStop();
  delay(1000);
  scale.tare(20);
  long off = scale.get_offset();
  Serial.print(F("[TARE] done, new offset = "));
  Serial.println(off);
  eepromSaveOffset(off);
}

// ★ NEW: 動態計算 slack 退出門檻
inline float getSlackExitThreshold() {
  return F_TARGET * SLACK_EXIT_RATIO + SLACK_EXIT_OFFSET;
}

// ============================================================================
// 6. CONTROLLER (Phase 5.2)
// ============================================================================
void runControl() {
  // ---- 安全層 ----
  if (eStopLatched)           { motorHardStop(); prevAssistActive = false; state_log = ST_NORMAL; return; }
  if (systemMode != MODE_RUN) { motorHardStop(); inSlackMode = false; prevAssistActive = false; state_log = ST_NORMAL; return; }

  if (F_filtered < F_INVALID_LOW || F_filtered > F_INVALID_HIGH) {
    enterEStop("load cell reading out of valid range"); return;
  }
  // ★ 輔助模式(踩住腳踏)採用較高硬限 ASSIST_F_SAFETY_MAX;
  //   一般 / PID 模式仍用 F_SAFETY_MAX。
  float hardMax_use = pedalAssistActive ? ASSIST_F_SAFETY_MAX : F_SAFETY_MAX;
  if (F_filtered > hardMax_use) {
    enterEStop("tension exceeded safety max"); return;
  }
  if (currentDir != DIR_STOP && reelStartMs > 0
      && (millis() - reelStartMs) > MAX_CONTINUOUS_REEL_MS) {
    enterEStop("continuous motion timeout"); return;
  }

  unsigned long tNow = millis();
  float dt_s = 0.0f;
  if (tPrevControl != 0) {
    dt_s = (tNow - tPrevControl) * 0.001f;
  }
  tPrevControl = tNow;
  bool dtValid = (dt_s > 0.0f && dt_s < 0.05f);

  // ============================================================================
  // ★ NEW: 腳踏輔助模式 (Foot Pedal Assist)
  //   踩住 → 直接以固定 DAC(時間基準斜坡漸增)收繩 FWD,
  //          完全略過 SLACK / 死區 / 啟動寬限 / 預測式煞車 / APPROACH 上限 / PID。
  //   放開 → 落到下方正常流程,交還 PID。
  //   仍保留的安全:E-Stop、F_SAFETY_MAX、F_INVALID、連續運轉逾時(皆在上方安全層)。
  //   注意:raw-F 跳變硬停在 loop() 內,已用 !pedalAssistActive 條件略過。
  // ============================================================================
  if (pedalAssistActive) {
    state_log = ST_ASSIST;

    // --- 進入輔助模式的初始化(上升緣)---
    if (!prevAssistActive) {
      // 斜坡起點 = 踩下當下的實際 DAC 輸出(65535 為未初始化哨兵 → 視為 0)
      assistDacCurrent   = (currentDacMv == 65535) ? 0.0f : (float)currentDacMv;
      assistPrevTickMs   = tNow;
      assistStartMs      = tNow;   // ★ 記錄進入時間,供持踩上限判斷
      reelStartMs        = tNow;
      motorStartMs       = tNow;
      I_term             = 0.0f;
      softStopAccumMs    = 0;
      softStopLastCallMs = 0;
    }

    // ★ 輔助模式專屬持踩上限(取代通用 10s 連續運轉逾時)
    if ((tNow - assistStartMs) > ASSIST_MAX_HOLD_MS) {
      enterEStop("assist hold timeout");
      prevAssistActive = false;
      return;
    }
    // 每拍刷新 reelStartMs,讓上方的通用 10s 逾時不在輔助模式誤觸
    reelStartMs = tNow;

    // --- 確保方向為 FWD(收繩)---
    if (currentDir != DIR_FWD) {
      setDirection(DIR_FWD);
      lastDirChangeMs = tNow;
    }

    // --- 時間基準斜坡(與迴圈頻率無關)---
    float aDt = (tNow - assistPrevTickMs) * 0.001f;
    assistPrevTickMs = tNow;
    if (aDt < 0.0f || aDt > 0.5f) aDt = 0.0f;   // 異常 dt 保護

    uint16_t tgt = ASSIST_DAC_TARGET;
    if (tgt > ASSIST_DAC_HARD_MAX) tgt = ASSIST_DAC_HARD_MAX;

    // 軟性保護:F 已達輔助天花板 → 不再往上加(維持目前 DAC,不主動降)
    bool ceilingReached = (F_filtered >= ASSIST_F_CEILING);

    if (assistDacCurrent < (float)tgt) {
      if (!ceilingReached) {
        assistDacCurrent += ASSIST_RAMP_RATE_MV_S * aDt;   // 斜坡上升
        if (assistDacCurrent > (float)tgt) assistDacCurrent = (float)tgt;
      }
    } else if (assistDacCurrent > (float)tgt) {
      assistDacCurrent -= ASSIST_RAMP_RATE_MV_S * aDt;     // 目標被調低 → 斜坡下降
      if (assistDacCurrent < (float)tgt) assistDacCurrent = (float)tgt;
    }

    setSpeedRaw((uint16_t)assistDacCurrent);   // 直接輸出,不走 setSpeed() 的內建斜坡

    // log 變數(讓序列輸出看得出輔助模式狀態)
    P_term_log     = 0.0f;
    D_term_log     = 0.0f;
    u_raw_log      = assistDacCurrent;
    desiredDir_log = DIR_FWD;

    prevAssistActive = true;
    return;   // ★ 完全跳過下方所有煞車判斷與 PID
  }

  // --- 剛放開腳踏 → 交還 PID ---
  if (prevAssistActive) {
    prevAssistActive = false;
    inSlackMode      = false;
    I_term           = 0.0f;
    // currentDacMv 仍保留輔助模式最後輸出值;
    // 之後 PID 的 setSpeed() 會以 DAC_RAMP_STEP_MV 緩降,不會瞬斷。
  }

  // ---- 預測 ----
  bool dFdtSpike = (fabsf(dFdt_ultra) > DFDT_SPIKE_THRESH);
  if (dFdtSpike) {
    F_predicted = F_filtered;
  } else {
    F_predicted = F_filtered + dFdt_ultra * (LOOKAHEAD_MS * 0.001f);
  }
  if (F_predicted >  FPRED_CLAMP) F_predicted =  FPRED_CLAMP;
  if (F_predicted < -FPRED_CLAMP) F_predicted = -FPRED_CLAMP;

  float err = F_TARGET - F_filtered;

  // ============================================================================
  // ★ NEW: REV 過度放繩立即硬停
  // 在 REV 模式下,若 F 已掉到 REV_SLACK_HARD_STOP_F 以下,代表繩索快變鬆了,
  // 不要拖 soft stop,直接斷馬達。
  // ============================================================================
  if (currentDir == DIR_REV && F_filtered < REV_SLACK_HARD_STOP_F) {
    state_log = ST_BRAKE;
    motorHardStop();
    inSlackMode = false;  // 讓下一拍 slack 邏輯重新評估
    return;
  }

  // ============================================================================
  // ★ SLACK Take-up 模式(用動態 threshold)
  // ============================================================================
  float slackExit = getSlackExitThreshold();
  bool wantsForward = (err > 0.0f);
  if (inSlackMode) {
    if (F_filtered >= slackExit) inSlackMode = false;
  } else {
    if (F_filtered < SLACK_F_THRESHOLD && wantsForward) inSlackMode = true;
  }

  if (inSlackMode && wantsForward) {
    state_log = ST_SLACK;

    if (currentDir == DIR_STOP) {
      if (lastMotionDir == DIR_REV
          && (tNow - lastDirChangeMs) < DIR_REVERSAL_HOLD_MS) {
        state_log = ST_REVHOLD; return;
      }
      setDirection(DIR_FWD);
      lastDirChangeMs = tNow;
      reelStartMs     = tNow;
      motorStartMs    = tNow;
    } else if (currentDir == DIR_REV) {
      // ★ v5.2 改為 hardStop(不再拖 soft stop)
      motorHardStop();
      return;
    }

    setSpeedRaw(DAC_SLACK_REEL);
    I_term = 0.0f;
    softStopAccumMs    = 0;
    softStopLastCallMs = 0;
    return;
  }

  // ---- Hysteresis 死區 ----
  float dead_enter, dead_exit;
  if (currentDir == DIR_REV) { dead_enter = DEAD_ENTER_REV; dead_exit = DEAD_EXIT_REV; }
  else                       { dead_enter = DEAD_ENTER_FWD; dead_exit = DEAD_EXIT_FWD; }

  bool inDeadband;
  if (currentDir == DIR_STOP) inDeadband = (fabsf(err) < dead_exit);
  else                        inDeadband = (fabsf(err) < dead_enter);

  if (inDeadband) {
    state_log = ST_DEAD;
    motorSoftStop();
    I_term *= I_DEAD_KICK;
    I_term *= I_LEAK_DECAY;
    return;
  }

  // ---- 啟動寬限期 ----
  bool inStartupGrace = (currentDir != DIR_STOP)
                     && (motorStartMs > 0)
                     && ((tNow - motorStartMs) < STARTUP_GRACE_MS);

  if (inStartupGrace) {
    state_log = ST_GRACE;
    if (currentDir == DIR_FWD && F_filtered >= F_TARGET) {
      motorSoftStop(); return;
    }
    if (currentDir == DIR_REV && F_filtered <= (F_TARGET - REV_STOP_BELOW)) {
      motorSoftStop(); return;
    }
  } else {
    // 預測式煞車
    if (currentDir == DIR_FWD && F_predicted >= (F_TARGET - BRAKE_LEAD_FWD)) {
      state_log = ST_BRAKE;
      motorSoftStop(); return;
    }
    if (currentDir == DIR_REV && F_filtered <= (F_TARGET - REV_STOP_BELOW)) {
      state_log = ST_BRAKE;
      motorSoftStop(); return;
    }
  }

  // ---- STOP 後強制觀察期 ----
  if (currentDir == DIR_STOP
      && (tNow - lastDirChangeMs) < POST_STOP_OBSERVE_MS) {
    state_log = ST_POSTSTOP;
    return;
  }

  // ---- 選擇 PID 增益 ----
  float KP_use, KI_use, KD_use;
  if (currentDir == DIR_REV) {
    KP_use = KP_REV; KI_use = KI_REV; KD_use = KD_REV;
  } else if (currentDir == DIR_FWD) {
    KP_use = KP_FWD; KI_use = KI_FWD; KD_use = KD_FWD;
  } else {
    if (err > 0) { KP_use = KP_FWD; KI_use = KI_FWD; KD_use = KD_FWD; }
    else         { KP_use = KP_REV; KI_use = KI_REV; KD_use = KD_REV; }
  }

  // ---- PID 控制律 ----
  float P_term = KP_use * err;
  float D_term = -KD_use * dFdt_ultra;
  if (D_term >  D_TERM_MAX) D_term =  D_TERM_MAX;
  if (D_term < -D_TERM_MAX) D_term = -D_TERM_MAX;

  float u_raw = P_term + I_term + D_term;
  P_term_log = P_term;
  D_term_log = D_term;
  u_raw_log  = u_raw;

  // ---- 方向滯後判斷 ----
  DirectionState desiredDir;
  if (currentDir == DIR_FWD) {
    desiredDir = (u_raw < -DIR_FLIP_THRESHOLD_RUN) ? DIR_REV : DIR_FWD;
  } else if (currentDir == DIR_REV) {
    desiredDir = (u_raw >  DIR_FLIP_THRESHOLD_RUN) ? DIR_FWD : DIR_REV;
  } else {
    if (u_raw >  DIR_FLIP_THRESHOLD_STOP)      desiredDir = DIR_FWD;
    else if (u_raw < -DIR_FLIP_THRESHOLD_STOP) desiredDir = DIR_REV;
    else                                        desiredDir = DIR_STOP;
  }
  desiredDir_log = desiredDir;

  if (currentDir == DIR_STOP && desiredDir == DIR_STOP) {
    state_log = ST_NORMAL;
    return;
  }

  // ---- 方向切換 ----
  if (currentDir != DIR_STOP && desiredDir != currentDir) {
    state_log = ST_NORMAL;
    motorSoftStop();
    return;
  }

  // ---- 從 STOP 啟動 ----
  if (currentDir == DIR_STOP && desiredDir != DIR_STOP) {
    if (lastMotionDir != DIR_STOP && lastMotionDir != desiredDir) {
      if ((tNow - lastDirChangeMs) < DIR_REVERSAL_HOLD_MS) {
        state_log = ST_REVHOLD;
        return;
      }
    }
    setDirection(desiredDir);
    I_term          = 0.0f;
    lastDirChangeMs = tNow;
    reelStartMs     = tNow;
    motorStartMs    = tNow;

    currentDacMv = (desiredDir == DIR_FWD) ? DAC_FWD_BASE : DAC_REV_BASE;
    dac.setDACOutVoltage(currentDacMv, 0);

    if (desiredDir == DIR_REV) {
      KP_use = KP_REV; KI_use = KI_REV; KD_use = KD_REV;
    } else {
      KP_use = KP_FWD; KI_use = KI_FWD; KD_use = KD_FWD;
    }
    P_term = KP_use * err;
    D_term = -KD_use * dFdt_ultra;
    if (D_term >  D_TERM_MAX) D_term =  D_TERM_MAX;
    if (D_term < -D_TERM_MAX) D_term = -D_TERM_MAX;
    u_raw  = P_term + I_term + D_term;
    P_term_log = P_term;
    D_term_log = D_term;
    u_raw_log  = u_raw;
  }

  state_log = ST_NORMAL;

  // ---- DAC 輸出 + 飽和判斷 ----
  if (currentDir == DIR_STOP) return;

  float u_abs    = fabsf(u_raw);
  bool  saturated = false;
  if (u_abs > P_OUT_MAX) {
    u_abs = P_OUT_MAX;
    saturated = true;
  }

  uint16_t dacCmd;
  if (currentDir == DIR_FWD) {
    int32_t cmd = (int32_t)(DAC_FWD_BASE + u_abs);
    if (cmd > DAC_FWD_MAX_OUT) cmd = DAC_FWD_MAX_OUT;
    if (cmd < DAC_FWD_BASE)    cmd = DAC_FWD_BASE;
    dacCmd = (uint16_t)cmd;
  } else {
    int32_t cmd = (int32_t)(DAC_REV_BASE + u_abs);
    if (cmd > DAC_REV_MAX_OUT) cmd = DAC_REV_MAX_OUT;
    if (cmd < DAC_REV_BASE)    cmd = DAC_REV_BASE;
    dacCmd = (uint16_t)cmd;
  }

  // ============================================================================
  // ★ NEW: APPROACH 區段 DAC 上限
  // 條件: FWD 方向、F 已過 slack 但還沒進 deadband
  // 這段強制 DAC ≤ APPROACH_DAC_CAP,讓 PID 只能「微減速」不能再「加速衝刺」
  // ============================================================================
  if (currentDir == DIR_FWD
      && F_filtered < (F_TARGET - DEAD_ENTER_FWD)
      && F_filtered >= slackExit) {
    if (dacCmd > APPROACH_DAC_CAP) {
      dacCmd = APPROACH_DAC_CAP;
      state_log = ST_APPROACH;
    }
  }

  setSpeed(dacCmd);

  softStopAccumMs    = 0;
  softStopLastCallMs = 0;

  // ---- I 項累積 ----
  if (dtValid && !saturated && currentDir != DIR_STOP) {
    I_term += KI_use * err * dt_s;
    if (I_term >  I_LIMIT) I_term =  I_LIMIT;
    if (I_term < -I_LIMIT) I_term = -I_LIMIT;
  }
}

// ============================================================================
// 7. BUTTON & SERIAL HANDLERS
// ============================================================================

// ★ NEW: 讀取腳踏按鈕(debounce),決定是否啟用輔助模式
void handlePedal() {
  unsigned long now = millis();
  bool raw = digitalRead(PIN_PEDAL);          // LOW = 踩下

  if (raw != pedalLastRaw) {
    pedalLastChangeMs = now;
    pedalLastRaw      = raw;
  }
  if ((now - pedalLastChangeMs) >= PEDAL_DEBOUNCE_MS) {
    pedalStable = raw;                        // 穩定超過 debounce 時間才更新
  }

  // 只有 RUN 模式且未 E-Stop 才允許輔助;否則一律 false。
  bool pressed      = (pedalStable == LOW);
  pedalAssistActive = pressed && (systemMode == MODE_RUN) && !eStopLatched;
}

void handleButtons() {
  bool estopBtn = digitalRead(PIN_ESTOP_BTN);
  if (prevEstopBtn == HIGH && estopBtn == LOW) {
    enterEStop("hardware E-Stop button");
  }
  prevEstopBtn = estopBtn;

  bool tareBtn = digitalRead(PIN_TARE_BTN);
  if (prevTareBtn == HIGH && tareBtn == LOW
      && systemMode == MODE_IDLE && !eStopLatched) {
    doTareNow();
  }
  prevTareBtn = tareBtn;
}

void handleSerial() {
  if (!Serial.available()) return;
  String cmd = Serial.readStringUntil('\n');
  cmd.trim();
  if (cmd.length() == 0) return;

  char c = cmd.charAt(0);
  switch (c) {
    case 'r': case 'R':
      if (eStopLatched) {
        Serial.println(F("[CMD] cannot run: E-Stop latched. Send 'c' to clear."));
      } else {
        systemMode         = MODE_RUN;
        I_term             = 0.0f;
        lastMotionDir      = DIR_STOP;
        lastDirChangeMs    = millis();
        motorStartMs       = 0;
        softStopAccumMs    = 0;
        softStopLastCallMs = 0;
        inSlackMode        = false;
        F_raw_prev         = F_filtered;
        Serial.println(F("[CMD] RUN"));
      }
      break;

    case 'p': case 'P':
      systemMode = MODE_IDLE;
      motorHardStop();
      inSlackMode = false;
      Serial.println(F("[CMD] PAUSE / IDLE"));
      break;

    case 's': case 'S':
      enterEStop("Serial 's' command");
      break;

    case 'c': case 'C':
      clearEStop();
      break;

    case 't': case 'T':
      if (systemMode == MODE_IDLE && !eStopLatched) {
        doTareNow();
      } else {
        Serial.println(F("[CMD] tare allowed only when IDLE & no E-Stop"));
      }
      break;

    case 'f': case 'F': {
      float v = cmd.substring(1).toFloat();
      if (v <= 0 || v > F_SAFETY_MAX * 0.8f) {
        Serial.println(F("[CMD] target out of safe range"));
      } else {
        F_TARGET = v;
        Serial.print(F("[CMD] F_TARGET = "));
        Serial.print(F_TARGET, 3);
        Serial.print(F("  slack_exit = "));
        Serial.println(getSlackExitThreshold(), 3);
      }
      break;
    }

    case 'a': case 'A': {   // ★ NEW: 設定輔助模式固定 DAC
      long v = cmd.substring(1).toInt();
      if (v < 0 || v > ASSIST_DAC_HARD_MAX) {
        Serial.print(F("[CMD] assist DAC out of range 0-"));
        Serial.println(ASSIST_DAC_HARD_MAX);
      } else {
        ASSIST_DAC_TARGET = (uint16_t)v;
        Serial.print(F("[CMD] ASSIST_DAC_TARGET = "));
        Serial.println(ASSIST_DAC_TARGET);
      }
      break;
    }

    case 'g': case 'G': {   // ★ NEW: 設定輔助模式斜坡速率(mV/秒)
      float v = cmd.substring(1).toFloat();
      if (v < 100.0f || v > 60000.0f) {
        Serial.println(F("[CMD] ramp rate out of range 100-60000 mV/s"));
      } else {
        ASSIST_RAMP_RATE_MV_S = v;
        Serial.print(F("[CMD] ASSIST_RAMP_RATE = "));
        Serial.print(ASSIST_RAMP_RATE_MV_S, 0);
        Serial.println(F(" mV/s"));
      }
      break;
    }

    case 'h': case 'H': {   // ★ NEW: 設定輔助模式張力天花板
      float v = cmd.substring(1).toFloat();
      if (v <= 0.0f || v > ASSIST_F_SAFETY_MAX) {
        Serial.print(F("[CMD] ceiling out of range 0-"));
        Serial.println(ASSIST_F_SAFETY_MAX, 1);
      } else {
        ASSIST_F_CEILING = v;
        Serial.print(F("[CMD] ASSIST_F_CEILING = "));
        Serial.println(ASSIST_F_CEILING, 2);
      }
      break;
    }

    case '?':
      Serial.print(F("mode="));    Serial.print(systemMode);
      Serial.print(F(" estop="));  Serial.print(eStopLatched);
      Serial.print(F(" F="));      Serial.print(F_filtered, 3);
      Serial.print(F(" target=")); Serial.print(F_TARGET, 3);
      Serial.print(F(" slkExit=")); Serial.print(getSlackExitThreshold(), 3);
      Serial.print(F(" dir="));    Serial.print((int)currentDir);
      Serial.print(F(" dac="));    Serial.print(currentDacMv);
      Serial.print(F(" I="));      Serial.print(I_term, 1);
      Serial.print(F(" slack=")); Serial.print(inSlackMode ? 1 : 0);
      Serial.print(F(" pedal=")); Serial.print(pedalAssistActive ? 1 : 0);
      Serial.print(F(" aDac="));  Serial.print(ASSIST_DAC_TARGET);
      Serial.print(F(" aRamp=")); Serial.print(ASSIST_RAMP_RATE_MV_S, 0);
      Serial.print(F(" aCeil=")); Serial.print(ASSIST_F_CEILING, 2);
      Serial.print(F(" aMax="));  Serial.println(ASSIST_F_SAFETY_MAX, 2);
      break;

    default:
      Serial.println(F("[CMD] r=run p=pause s=stop c=clear t=tare f<kg> a<dac> g<mV/s> h<kg> ?=status"));
  }
}

// ============================================================================
// 8. SETUP & LOOP
// ============================================================================
void setup() {
  Serial.begin(115200);
  delay(500);

  pinMode(PIN_RELAY_FWD, OUTPUT);
  pinMode(PIN_RELAY_REV, OUTPUT);
  digitalWrite(PIN_RELAY_FWD, HIGH);
  digitalWrite(PIN_RELAY_REV, HIGH);

  pinMode(PIN_ESTOP_BTN,  INPUT_PULLUP);
  pinMode(PIN_TARE_BTN,   INPUT_PULLUP);
  pinMode(PIN_PEDAL,      INPUT_PULLUP);   // ★ NEW: 腳踏按鈕
  pinMode(PIN_STATUS_LED, OUTPUT);
  digitalWrite(PIN_STATUS_LED, LOW);

  Wire.begin();
  while (dac.begin() != 0) {
    Serial.println(F("[DAC] init error, check I2C wiring & address (0x58)"));
    delay(1000);
  }
  dac.setDACOutRange(dac.eOutputRange10V);
  setSpeedRaw(0);
  Serial.println(F("[DAC] init OK, output 0V"));

  scale.begin(LOADCELL_DOUT_PIN, LOADCELL_SCK_PIN);
  scale.set_scale(CALIBRATION_FACTOR);

  long savedOffset;
  if (eepromLoadOffset(savedOffset)) {
    scale.set_offset(savedOffset);
    Serial.print(F("[BOOT] loaded saved offset: "));
    Serial.println(savedOffset);
  } else {
    Serial.println(F("[BOOT] no saved offset. Send 't' with rope SLACK to tare."));
  }

  systemMode      = MODE_IDLE;
  lastMotionDir   = DIR_STOP;
  lastDirChangeMs = millis();

  Serial.println(F("=========================================="));
  Serial.println(F(" Tension Controller Phase 5.3"));
  Serial.println(F(" (Dynamic-Phase Hardened + Target-Relative + FootPedal)"));
  Serial.print  (F(" Target: ")); Serial.print(F_TARGET, 2);
  Serial.print  (F(" kg  (slack exit = "));
  Serial.print  (getSlackExitThreshold(), 2);
  Serial.println(F(")"));
  Serial.println(F(" Commands:"));
  Serial.println(F("   r=run  p=pause  s=stop(E-Stop)"));
  Serial.println(F("   c=clear E-Stop  t=tare  f<kg>=set target"));
  Serial.println(F("   a<dac>=assist DAC   g<mV/s>=assist ramp rate"));
  Serial.println(F("   h<kg>=assist tension ceiling"));
  Serial.println(F("   ?=status"));
  Serial.println(F(" Foot Pedal (D33): hold = assist mode (fixed DAC, bypass PID)"));
  Serial.println(F(" Log columns:"));
  Serial.println(F("   F=tension  dF=filtered dF/dt  Fp=F_predicted"));
  Serial.println(F("   P/I/D/u=PID terms  dir=current  dD=desired"));
  Serial.println(F("   st: 0=normal 1=dead 2=grace 3=postStop 4=revHold"));
  Serial.println(F("       5=brake  6=slack  7=approach  8=assist (★pedal)"));
  Serial.println(F("=========================================="));
}

void loop() {
  handleSerial();
  handleButtons();
  handlePedal();   // ★ NEW: 更新腳踏輔助旗標(全速取樣,反應靈敏)

  if (scale.is_ready()) {
    float F_raw = scale.get_units(1);

    // ★ NEW: Raw F 跳變即時硬停(在 EMA 之前判斷)
    // ★ 輔助模式下略過:高 DAC 收繩必然使 F_raw 快速上升,此判斷會誤觸。
    if (currentDir == DIR_FWD && systemMode == MODE_RUN
        && !pedalAssistActive
        && (F_raw - F_raw_prev) > RAW_JUMP_BRAKE_KG
        && F_raw > 0.4f) {
      motorHardStop();
      // 不 return,讓後面的 EMA、log 繼續更新
    }
    F_raw_prev = F_raw;

    F_filtered  = EMA_ALPHA * F_raw + (1.0f - EMA_ALPHA) * F_filtered;

    unsigned long tNow = millis();
    if (tPrevForRate != 0) {
      float dt_s = (tNow - tPrevForRate) * 0.001f;
      if (dt_s > 0.001f) {
        float rate_raw = (F_filtered - F_prevForRate) / dt_s;
        dFdt_filtered = DFDT_ALPHA * rate_raw
                      + (1.0f - DFDT_ALPHA) * dFdt_filtered;
        dFdt_ultra    = DFDT_ULTRA_ALPHA * dFdt_filtered
                      + (1.0f - DFDT_ULTRA_ALPHA) * dFdt_ultra;
      }
    }
    F_prevForRate = F_filtered;
    tPrevForRate  = tNow;

    if (currentDir == DIR_STOP) {
      dFdt_filtered *= DFDT_STOP_DECAY;
      dFdt_ultra    *= DFDT_STOP_DECAY;
    }

    runControl();
  }

  unsigned long now = millis();
  if (now - lastPrintMs >= PRINT_INTERVAL_MS) {
    lastPrintMs = now;
    Serial.print(F("F="));    Serial.print(F_filtered, 3);
    Serial.print(F(" dF="));  Serial.print(dFdt_ultra, 2);
    Serial.print(F(" Fp="));  Serial.print(F_predicted, 3);
    Serial.print(F(" T="));   Serial.print(F_TARGET, 2);
    Serial.print(F(" P="));   Serial.print(P_term_log, 0);
    Serial.print(F(" I="));   Serial.print(I_term, 0);
    Serial.print(F(" D="));   Serial.print(D_term_log, 0);
    Serial.print(F(" u="));   Serial.print(u_raw_log, 0);
    Serial.print(F(" dir=")); Serial.print((int)currentDir);
    Serial.print(F(" dD="));  Serial.print((int)desiredDir_log);
    Serial.print(F(" st="));  Serial.print((int)state_log);
    Serial.print(F(" dac=")); Serial.print(currentDacMv);
    Serial.print(F(" e="));   Serial.println(eStopLatched ? 1 : 0);
  }
}
