"""
claude_chat.py
--------------
Anthropic Claude API 的薄封裝，提供「教練對話 + 工具呼叫」單一進入點。

對外只暴露：
  - run_coach(user_message, chat_history, system_prompt, tools, dispatch,
              on_tool_call=None, max_iterations=8) → str

設計重點：
  - 模型：claude-sonnet-4-6（使用者明確指定；不要改成 Opus）
  - 採用 adaptive thinking：讓 Claude 自己決定是否要思考；tool use 場景下
    會自動 interleaved thinking（每次拿到 tool_result 後可再思考）
  - 手動 tool-use loop：
      1. 把 user_message append 進 messages 副本
      2. 呼叫 client.messages.create(system, tools, messages)
      3. 若 stop_reason == "end_turn"：取最後一個 text block 回傳
      4. 若 stop_reason == "tool_use"：對每個 tool_use block 呼叫 dispatch()，
         response.content 整包以 assistant 角色 append（含 thinking blocks，
         否則 interleaved thinking 會壞掉），tool_result 以 user 角色 append
      5. 重複；超過 max_iterations 視為失敗
  - prompt caching：用 top-level auto-caching（cache_control 套在最後一個
    可 cache 的 block），多輪對話會自動把前一輪的 messages 也 cache 起來
  - 失敗 raise：呼叫端（dashboard 背景 thread）接住、印警告，不阻塞 UI
"""

import os
from typing import Callable, Iterable

import anthropic
from dotenv import load_dotenv


# .env 在 jetson/ 內，與本檔同層
_ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env')
load_dotenv(_ENV_PATH)


MODEL       = 'claude-sonnet-4-6'
MAX_TOKENS  = 8192
TIMEOUT_S   = 90.0    # 含 adaptive thinking + 多輪 tool call，要拉寬一點


# Lazy client：import 不會立刻嘗試連線，方便 dashboard --mock 啟動
_client: anthropic.Anthropic | None = None


def _get_client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic(timeout=TIMEOUT_S)
    return _client


def run_coach(
    user_message: str,
    chat_history: list[dict],
    system_prompt: str,
    tools: list[dict],
    dispatch: Callable[[str, dict], object],
    on_tool_call: Callable[[str, dict], None] | None = None,
    max_iterations: int = 8,
) -> str:
    """
    執行一輪「教練對話」：把 user_message + chat_history 送進 Claude，
    讓它自己決定要不要呼叫 tools，跑完整 tool-use loop 直到拿到最終文字回覆。

    參數：
      user_message:   這一輪使用者輸入
      chat_history:   過去的對話歷史 [{"role": "user"|"assistant", "content": str}, ...]
                      （只讀；不會被本函式 mutate）
      system_prompt:  教練人設 + 領域 glossary 等
      tools:          [{"name", "description", "input_schema"}, ...]
      dispatch:       (tool_name, args_dict) → 任意 JSON-serializable 結果。
                      tool 失敗時應 raise；本函式會把 exception 字串
                      塞回 Claude 並標 is_error=True
      on_tool_call:   每次 Claude 決定呼叫 tool 時觸發 (name, args)。
                      給 UI 即時顯示「[Tool] xxx 查詢中...」用
      max_iterations: 安全上限；超過視為失敗（通常 2-4 輪就會 end_turn）

    回傳：
      最終 assistant 文字回覆字串

    例外：
      - anthropic.APIError 及子類別（網路 / 認證 / rate limit / 5xx）
      - RuntimeError: 超過 max_iterations 仍未收斂
      - RuntimeError: 收到 end_turn 但沒有 text block（理論上不會發生）
    """
    client = _get_client()

    # 副本，避免 mutate 呼叫端的 chat_history
    messages: list[dict] = list(chat_history) + [
        {'role': 'user', 'content': user_message},
    ]

    for iteration in range(max_iterations):
        response = client.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            thinking={'type': 'adaptive'},
            system=system_prompt,
            tools=tools,
            messages=messages,
            cache_control={'type': 'ephemeral'},
        )

        if response.stop_reason == 'end_turn':
            text = _extract_text(response.content)
            if not text:
                raise RuntimeError('Claude 回 end_turn 但沒有 text block')
            return text

        if response.stop_reason != 'tool_use':
            raise RuntimeError(
                f'非預期 stop_reason={response.stop_reason!r}；'
                f'content={response.content!r}'
            )

        # 整包 response.content 以 assistant 角色 append
        # （含 thinking blocks — 不能拆掉，否則下次 interleaved thinking 會壞）
        messages.append({'role': 'assistant', 'content': response.content})

        # 收集所有 tool_use blocks，依序執行
        tool_results = []
        for block in response.content:
            if block.type != 'tool_use':
                continue

            if on_tool_call is not None:
                try:
                    on_tool_call(block.name, dict(block.input))
                except Exception:
                    pass    # callback 失敗不該炸主流程

            try:
                result = dispatch(block.name, dict(block.input))
                tool_results.append({
                    'type': 'tool_result',
                    'tool_use_id': block.id,
                    'content': _stringify_tool_result(result),
                })
            except Exception as ex:
                tool_results.append({
                    'type': 'tool_result',
                    'tool_use_id': block.id,
                    'content': f'{type(ex).__name__}: {ex}',
                    'is_error': True,
                })

        messages.append({'role': 'user', 'content': tool_results})

    raise RuntimeError(
        f'tool-use loop 超過 {max_iterations} 輪仍未 end_turn'
    )


def _extract_text(content: Iterable) -> str:
    """從 response.content 拼出純文字（多個 text block 用換行串）。"""
    parts = []
    for block in content:
        if block.type == 'text':
            parts.append(block.text)
    return '\n'.join(parts).strip()


def _stringify_tool_result(result: object) -> str:
    """tool_result.content 必須是字串或 block list；統一序列化成 JSON。"""
    import json
    from datetime import datetime
    from bson import ObjectId

    def _default(o):
        if isinstance(o, datetime):
            return o.isoformat()
        if isinstance(o, ObjectId):
            return str(o)
        raise TypeError(f'無法序列化 {type(o).__name__}: {o!r}')

    return json.dumps(result, ensure_ascii=False, default=_default, indent=2)


# ── 自測：1. 純文字 chat；2. 工具呼叫迴圈 ────────────────────────────────────
if __name__ == '__main__':
    import time

    # ─ 測試 1：純文字（無 tools）─
    print('=' * 60)
    print('測試 1：純文字 chat（無 tools）')
    print('=' * 60)
    t0 = time.time()
    reply = run_coach(
        user_message='用 10 個字以內說一句鼓勵健身的話。',
        chat_history=[],
        system_prompt='你是健身教練，用繁體中文簡潔回答。',
        tools=[],
        dispatch=lambda n, a: 'unreachable',
    )
    print(f'回覆 ({time.time()-t0:.1f}s): {reply}')
    assert reply, '回覆不該為空'
    print('PASS')

    # ─ 測試 2：工具呼叫（mock dispatch）─
    print()
    print('=' * 60)
    print('測試 2：tool use loop（mock dispatch）')
    print('=' * 60)

    fake_tools = [{
        'name': 'get_user_weight',
        'description': '查詢使用者最近一次記錄的訓練重量（kg）',
        'input_schema': {
            'type': 'object',
            'properties': {},
            'required': [],
        },
    }]

    call_log = []
    def fake_dispatch(name, args):
        assert name == 'get_user_weight', f'非預期 tool: {name}'
        return {'weight_kg': 60.0, 'date': '2026-05-29'}

    def on_call(name, args):
        call_log.append((name, args))
        print(f'  [Tool] {name}({args})')

    t0 = time.time()
    reply = run_coach(
        user_message='幫我查我最近一次推幾公斤，然後說一句評論就好。',
        chat_history=[],
        system_prompt='你是健身教練，會用工具查資料後回答。用繁體中文。',
        tools=fake_tools,
        dispatch=fake_dispatch,
        on_tool_call=on_call,
    )
    print(f'回覆 ({time.time()-t0:.1f}s): {reply}')
    assert len(call_log) >= 1, f'預期至少呼叫一次 tool，實際 {len(call_log)} 次'
    assert call_log[0][0] == 'get_user_weight'
    print('PASS')

    print()
    print('=' * 60)
    print('全部測試通過')
    print('=' * 60)
