"""
skills.py
---------
給 LLM 教練呼叫的工具集（function calling）。把 MongoDB 查詢與輕量統計包成
6 個 tool，定義 JSON schema 給 Claude，並提供 dispatch 把 tool 名稱對應到
實際 Python 函式。

設計重點：
  - 所有查詢都排除 samples 欄位（LLM 不需要 900 筆原始張力值）
  - 時間參數一律用 ISO 8601 日期字串（YYYY-MM-DD）；UTC 半夜為界
  - 回傳一律 JSON-serializable；datetime / ObjectId 由 claude_chat 的
    _stringify_tool_result 統一序列化
  - 失敗 raise；claude_chat 會把錯誤訊息塞回 Claude 並標 is_error=True
  - 工具描述（description / parameters.description）對 LLM 決策很關鍵 —
    要寫清楚「何時用這個 tool」，否則 LLM 會亂選

6 個 tool：
  - get_recent_set:           最新一組（最常用，「我剛做完那組怎樣？」）
  - get_history_same_weight:  同重量歷史比對
  - get_sets_in_range:        任意時間區間查詢（彈性查詢）
  - get_progression_summary:  進度聚合統計（最大重量、訓練頻率、輔助比例）
  - get_assist_pattern:       輔助模式分析（疲勞節點、平均輔助時長）
  - get_set_details:          單組鑽取（含完整 rep_events / pedal_events）
"""

from datetime import datetime, timedelta, timezone

from bson import ObjectId

from mongo_writer import get_collection


# ── 共用 ────────────────────────────────────────────────────────────────────
_EXCLUDE_SAMPLES = {'samples': 0}


def _parse_iso_date(s: str) -> datetime:
    """YYYY-MM-DD → datetime（UTC 00:00）。LLM 給的字串可能含時間，盡量寬容。"""
    try:
        return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)
    except ValueError:
        raise ValueError(f'日期格式錯誤：{s!r}（應為 YYYY-MM-DD）')


def _cutoff(days: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


# ── Tool 實作 ────────────────────────────────────────────────────────────────

def _get_recent_set() -> dict | None:
    return get_collection().find_one(
        {}, projection=_EXCLUDE_SAMPLES,
        sort=[('timestamp_start', -1)],
    )


def _get_history_same_weight(
    weight_kg: float, days: int = 7, tol_kg: float = 2.5,
) -> list[dict]:
    query = {
        'timestamp_start':   {'$gte': _cutoff(days)},
        'barbell_weight_kg': {
            '$gte': weight_kg - tol_kg,
            '$lte': weight_kg + tol_kg,
        },
    }
    cursor = get_collection().find(
        query, projection=_EXCLUDE_SAMPLES,
    ).sort('timestamp_start', -1)
    return list(cursor)


def _get_sets_in_range(
    start_date: str, end_date: str,
    weight_min: float | None = None, weight_max: float | None = None,
) -> list[dict]:
    start = _parse_iso_date(start_date)
    # end_date 的「當天」要含到 23:59:59，所以 +1 天用 $lt
    end = _parse_iso_date(end_date) + timedelta(days=1)

    query: dict = {'timestamp_start': {'$gte': start, '$lt': end}}
    if weight_min is not None or weight_max is not None:
        w: dict = {}
        if weight_min is not None: w['$gte'] = weight_min
        if weight_max is not None: w['$lte'] = weight_max
        query['barbell_weight_kg'] = w

    cursor = get_collection().find(
        query, projection=_EXCLUDE_SAMPLES,
    ).sort('timestamp_start', -1)
    return list(cursor)


def _get_progression_summary(days: int = 30) -> dict:
    """聚合：訓練量、強度、輔助比例的整體趨勢摘要。"""
    sets = list(get_collection().find(
        {'timestamp_start': {'$gte': _cutoff(days)}},
        projection=_EXCLUDE_SAMPLES,
    ))

    if not sets:
        return {
            'days_window':       days,
            'total_sets':        0,
            'note':              f'過去 {days} 天無訓練紀錄',
        }

    weights = [s['barbell_weight_kg'] for s in sets
               if s.get('barbell_weight_kg') is not None]
    total_reps     = sum(s.get('rep_count', 0) for s in sets)
    assisted_reps  = sum(
        sum(1 for r in s.get('rep_events', []) if r.get('assisted'))
        for s in sets
    )
    unique_days = len({
        s['timestamp_start'].date()
        for s in sets if s.get('timestamp_start')
    })

    return {
        'days_window':         days,
        'total_sets':          len(sets),
        'days_trained':        unique_days,
        'max_weight_kg':       max(weights) if weights else None,
        'min_weight_kg':       min(weights) if weights else None,
        'avg_weight_kg':       round(sum(weights) / len(weights), 1) if weights else None,
        'total_reps':          total_reps,
        'avg_reps_per_set':    round(total_reps / len(sets), 1),
        'assisted_reps':       assisted_reps,
        'assisted_ratio_pct':  round(100 * assisted_reps / total_reps, 1) if total_reps else 0.0,
    }


def _get_assist_pattern(days: int = 30) -> dict:
    """聚合輔助行為：通常第幾 rep 開始借輔助、平均輔助時長等疲勞特徵。"""
    sets = list(get_collection().find(
        {'timestamp_start': {'$gte': _cutoff(days)}},
        projection=_EXCLUDE_SAMPLES,
    ))

    sets_with_assist = []
    first_assist_reps = []      # 每組「第幾個 rep 第一次借輔助」
    assist_durations  = []
    assist_peaks      = []
    pedal_total       = 0

    for s in sets:
        pedal_total += len(s.get('pedal_events', []))
        assisted = [r for r in s.get('rep_events', []) if r.get('assisted')]
        if not assisted:
            continue
        sets_with_assist.append(s)
        first_assist_reps.append(assisted[0]['rep'])
        for r in assisted:
            if r.get('assist_duration_s'): assist_durations.append(r['assist_duration_s'])
            if r.get('assist_peak_F'):     assist_peaks.append(r['assist_peak_F'])

    if not sets_with_assist:
        return {
            'days_window':       days,
            'total_sets':        len(sets),
            'sets_with_assist':  0,
            'note':              '此區間沒有任何 rep 觸發腳踏輔助',
        }

    return {
        'days_window':                 days,
        'total_sets':                  len(sets),
        'sets_with_assist':            len(sets_with_assist),
        'sets_with_assist_ratio_pct':  round(100 * len(sets_with_assist) / len(sets), 1),
        'avg_first_assist_rep':        round(sum(first_assist_reps) / len(first_assist_reps), 1),
        'avg_assist_duration_s':       round(sum(assist_durations) / len(assist_durations), 2)
                                       if assist_durations else None,
        'max_assist_peak_kg':          max(assist_peaks) if assist_peaks else None,
        'total_pedal_events':          pedal_total,
    }


def _get_set_details(set_id: str) -> dict | None:
    """單組鑽取（含完整 rep_events 與 pedal_events）；samples 仍不回。"""
    try:
        oid = ObjectId(set_id)
    except Exception:
        raise ValueError(f'set_id 不是合法 ObjectId：{set_id!r}')
    return get_collection().find_one({'_id': oid}, projection=_EXCLUDE_SAMPLES)


# ── Tool schema（給 Claude）─────────────────────────────────────────────────
TOOLS: list[dict] = [
    {
        'name': 'get_recent_set',
        'description':
            '取得使用者最近一組訓練資料（含 rep 數、輔助 rep 明細、腳踏觸發時間等）。'
            '當使用者問「我剛剛那組怎樣」「上一組」「最新一次」時呼叫。',
        'input_schema': {'type': 'object', 'properties': {}, 'required': []},
    },
    {
        'name': 'get_history_same_weight',
        'description':
            '查過去 N 天內同重量（±tol_kg 容差）的所有訓練組。'
            '當需要比較「同重量這次跟上次差別」或「同重量趨勢」時呼叫。',
        'input_schema': {
            'type': 'object',
            'properties': {
                'weight_kg': {'type': 'number',
                              'description': '槓上重量 kg，例如 60.0'},
                'days':      {'type': 'integer', 'default': 7,
                              'description': '回溯天數，預設 7'},
                'tol_kg':    {'type': 'number', 'default': 2.5,
                              'description': '重量容差 ±kg，預設 2.5'},
            },
            'required': ['weight_kg'],
        },
    },
    {
        'name': 'get_sets_in_range',
        'description':
            '查指定日期區間（含可選重量範圍）內的所有訓練組。'
            '當使用者問「上個月」「上週」「X 月 X 日到 Y 月 Y 日」時呼叫。'
            '日期格式 YYYY-MM-DD，含 end_date 當天。',
        'input_schema': {
            'type': 'object',
            'properties': {
                'start_date': {'type': 'string',
                               'description': '起始日 YYYY-MM-DD（含當天）'},
                'end_date':   {'type': 'string',
                               'description': '結束日 YYYY-MM-DD（含當天）'},
                'weight_min': {'type': 'number',
                               'description': '可選：最低重量 kg'},
                'weight_max': {'type': 'number',
                               'description': '可選：最高重量 kg'},
            },
            'required': ['start_date', 'end_date'],
        },
    },
    {
        'name': 'get_progression_summary',
        'description':
            '彙整過去 N 天的訓練整體統計：訓練次數、訓練天數、最大/平均重量、'
            '總 rep 數、輔助 rep 比例。'
            '當使用者問「最近進步如何」「這個月做了多少」「整體狀況」時呼叫。',
        'input_schema': {
            'type': 'object',
            'properties': {
                'days': {'type': 'integer', 'default': 30,
                         'description': '回溯天數，預設 30'},
            },
            'required': [],
        },
    },
    {
        'name': 'get_assist_pattern',
        'description':
            '分析過去 N 天的腳踏輔助模式：通常第幾個 rep 開始需要輔助、'
            '平均輔助時長、輔助峰值張力等疲勞特徵。'
            '當使用者問「我什麼時候會卡」「腳踏踩太多嗎」「疲勞狀況」時呼叫。',
        'input_schema': {
            'type': 'object',
            'properties': {
                'days': {'type': 'integer', 'default': 30,
                         'description': '回溯天數，預設 30'},
            },
            'required': [],
        },
    },
    {
        'name': 'get_set_details',
        'description':
            '依 _id 取單一組的完整明細（含每個 rep 的時間點、是否輔助、'
            '輔助峰值與時長、腳踏觸發時間）。'
            '通常在其他 tool 回傳 _id 後，需要深入該組細節時才呼叫。',
        'input_schema': {
            'type': 'object',
            'properties': {
                'set_id': {'type': 'string',
                           'description': 'MongoDB ObjectId 字串'},
            },
            'required': ['set_id'],
        },
    },
]


# tool name → Python callable
_REGISTRY = {
    'get_recent_set':           _get_recent_set,
    'get_history_same_weight':  _get_history_same_weight,
    'get_sets_in_range':        _get_sets_in_range,
    'get_progression_summary':  _get_progression_summary,
    'get_assist_pattern':       _get_assist_pattern,
    'get_set_details':          _get_set_details,
}


def dispatch(name: str, args: dict) -> object:
    """由 claude_chat.run_coach 呼叫。失敗 raise。"""
    if name not in _REGISTRY:
        raise ValueError(f'未知 tool: {name!r}（有效：{list(_REGISTRY)}）')
    return _REGISTRY[name](**args)


# ── 自測：插假資料 → 跑 6 個 tool → 清掉 ──────────────────────────────────────
if __name__ == '__main__':
    col = get_collection()
    now = datetime.now(timezone.utc)
    MARKER = 'skills_selftest'

    fake_docs = [
        # 35 天前 — 應排除在 days=30 之外
        {
            '_test_marker': MARKER,
            'timestamp_start': now - timedelta(days=35),
            'timestamp_end':   now - timedelta(days=35),
            'duration_s': 60.0, 'barbell_weight_kg': 50.0, 'rep_count': 5,
            'rep_events': [], 'pedal_events': [], 'end_reason': '[CMD] PAUSE',
        },
        # 10 天前 60kg 3 rep — 第 3 rep 輔助
        {
            '_test_marker': MARKER,
            'timestamp_start': now - timedelta(days=10),
            'timestamp_end':   now - timedelta(days=10),
            'duration_s': 88.0, 'barbell_weight_kg': 60.0, 'rep_count': 3,
            'rep_events': [
                {'rep': 1, 't_offset_s': 14.0, 'assisted': False,
                 'assist_peak_F': None, 'assist_start_t_offset_s': None,
                 'assist_duration_s': 0.0},
                {'rep': 2, 't_offset_s': 30.0, 'assisted': False,
                 'assist_peak_F': None, 'assist_start_t_offset_s': None,
                 'assist_duration_s': 0.0},
                {'rep': 3, 't_offset_s': 50.0, 'assisted': True,
                 'assist_peak_F': 11.5, 'assist_start_t_offset_s': 52.0,
                 'assist_duration_s': 3.6},
            ],
            'pedal_events': [{'t_offset_s': 52.0, 'during_rep': 3}],
            'end_reason': '[CMD] PAUSE',
        },
        # 3 天前 60kg 4 rep — 第 4 rep 輔助
        {
            '_test_marker': MARKER,
            'timestamp_start': now - timedelta(days=3),
            'timestamp_end':   now - timedelta(days=3),
            'duration_s': 95.0, 'barbell_weight_kg': 60.0, 'rep_count': 4,
            'rep_events': [
                {'rep': 1, 't_offset_s': 12.0, 'assisted': False,
                 'assist_peak_F': None, 'assist_start_t_offset_s': None,
                 'assist_duration_s': 0.0},
                {'rep': 2, 't_offset_s': 28.0, 'assisted': False,
                 'assist_peak_F': None, 'assist_start_t_offset_s': None,
                 'assist_duration_s': 0.0},
                {'rep': 3, 't_offset_s': 45.0, 'assisted': False,
                 'assist_peak_F': None, 'assist_start_t_offset_s': None,
                 'assist_duration_s': 0.0},
                {'rep': 4, 't_offset_s': 70.0, 'assisted': True,
                 'assist_peak_F': 10.2, 'assist_start_t_offset_s': 72.0,
                 'assist_duration_s': 2.8},
            ],
            'pedal_events': [{'t_offset_s': 72.0, 'during_rep': 4}],
            'end_reason': '[CMD] PAUSE',
        },
        # 1 小時前 62.5kg 3 rep 純自力 — 「最新一組」
        {
            '_test_marker': MARKER,
            'timestamp_start': now - timedelta(hours=1),
            'timestamp_end':   now - timedelta(hours=1),
            'duration_s': 82.0, 'barbell_weight_kg': 62.5, 'rep_count': 3,
            'rep_events': [
                {'rep': 1, 't_offset_s': 10.0, 'assisted': False,
                 'assist_peak_F': None, 'assist_start_t_offset_s': None,
                 'assist_duration_s': 0.0},
                {'rep': 2, 't_offset_s': 25.0, 'assisted': False,
                 'assist_peak_F': None, 'assist_start_t_offset_s': None,
                 'assist_duration_s': 0.0},
                {'rep': 3, 't_offset_s': 50.0, 'assisted': False,
                 'assist_peak_F': None, 'assist_start_t_offset_s': None,
                 'assist_duration_s': 0.0},
            ],
            'pedal_events': [],
            'end_reason': '[CMD] PAUSE',
        },
    ]
    # 先 snapshot 既有資料（DB 可能有過去測試殘留），測試用 delta 比較
    baseline_summary = dispatch('get_progression_summary', {'days': 30})
    baseline_sets = baseline_summary['total_sets']
    baseline_reps = baseline_summary.get('total_reps', 0)
    baseline_assist_pat = dispatch('get_assist_pattern', {'days': 30})
    baseline_assist_sets = baseline_assist_pat.get('sets_with_assist', 0)
    baseline_pedal = baseline_assist_pat.get('total_pedal_events', 0)

    col.insert_many(fake_docs)
    inserted_ids = [d['_id'] for d in fake_docs]

    try:
        print('=' * 60)
        print('測試 1：get_recent_set')
        print('=' * 60)
        recent = dispatch('get_recent_set', {})
        print(f'最新組 weight={recent["barbell_weight_kg"]}kg '
              f'rep={recent["rep_count"]}')
        assert recent['barbell_weight_kg'] == 62.5
        assert 'samples' not in recent
        print('PASS')

        print('\n' + '=' * 60)
        print('測試 2：get_history_same_weight(60, days=7, tol=2.5)')
        print('=' * 60)
        hist = dispatch('get_history_same_weight',
                        {'weight_kg': 60.0, 'days': 7, 'tol_kg': 2.5})
        print(f'結果 {len(hist)} 筆')
        # 預期：3 天前 60kg、1 小時前 62.5kg（在 ±2.5 容差） 共 2 筆
        # 排除：10 天前（>7 天）、35 天前（>>7 天）、50kg（差太多）
        assert len(hist) == 2, f'預期 2 筆，實際 {len(hist)}'
        print('PASS')

        print('\n' + '=' * 60)
        print('測試 3：get_sets_in_range（過去 14 天，60kg only）')
        print('=' * 60)
        end_date = now.strftime('%Y-%m-%d')
        start_date = (now - timedelta(days=14)).strftime('%Y-%m-%d')
        sets = dispatch('get_sets_in_range', {
            'start_date': start_date, 'end_date': end_date,
            'weight_min': 59.0, 'weight_max': 61.0,
        })
        print(f'結果 {len(sets)} 筆（{start_date} ~ {end_date}, 59-61kg）')
        # 預期：10 天前 60kg、3 天前 60kg 共 2 筆（62.5 在範圍外，35 天太舊）
        assert len(sets) == 2, f'預期 2 筆，實際 {len(sets)}'
        print('PASS')

        print('\n' + '=' * 60)
        print('測試 4：get_progression_summary(days=30) — delta 驗證')
        print('=' * 60)
        summary = dispatch('get_progression_summary', {'days': 30})
        new_sets = summary['total_sets'] - baseline_sets
        new_reps = summary['total_reps'] - baseline_reps
        print(f'  total_sets   {baseline_sets} → {summary["total_sets"]} (Δ {new_sets})')
        print(f'  total_reps   {baseline_reps} → {summary["total_reps"]} (Δ {new_reps})')
        print(f'  max_weight   = {summary["max_weight_kg"]}kg')
        print(f'  assisted_reps= {summary["assisted_reps"]}（baseline 不一定 0，這裡只看絕對值）')
        # 我插的 4 筆中 35 天前那筆會被 30 天窗濾掉，剩 3 筆 / 10 rep
        assert new_sets == 3, f'預期新增 3 筆 (10/3 天前 + 1 小時前)，實際 Δ {new_sets}'
        assert new_reps == 10, f'預期新增 10 rep (3+4+3)，實際 Δ {new_reps}'
        # max_weight 應該至少是我插的 62.5（除非 baseline 有更重的）
        assert summary['max_weight_kg'] >= 62.5
        print('PASS')

        print('\n' + '=' * 60)
        print('測試 5：get_assist_pattern(days=30) — delta 驗證')
        print('=' * 60)
        ap = dispatch('get_assist_pattern', {'days': 30})
        new_assist_sets = ap['sets_with_assist'] - baseline_assist_sets
        new_pedal = ap['total_pedal_events'] - baseline_pedal
        print(f'  sets_with_assist  {baseline_assist_sets} → {ap["sets_with_assist"]} (Δ {new_assist_sets})')
        print(f'  total_pedal       {baseline_pedal} → {ap["total_pedal_events"]} (Δ {new_pedal})')
        print(f'  avg_first_assist  = {ap.get("avg_first_assist_rep")}（含 baseline）')
        # 我插的有 2 組含輔助（10/3 天前），各 1 個 pedal event
        assert new_assist_sets == 2, f'預期新增 2 組含輔助，實際 Δ {new_assist_sets}'
        assert new_pedal == 2, f'預期新增 2 個 pedal，實際 Δ {new_pedal}'
        print('PASS')

        print('\n' + '=' * 60)
        print('測試 6：get_set_details（用最新一組的 _id）')
        print('=' * 60)
        recent = dispatch('get_recent_set', {})
        details = dispatch('get_set_details', {'set_id': str(recent['_id'])})
        print(f'  weight={details["barbell_weight_kg"]}kg '
              f'rep={details["rep_count"]} '
              f'rep_events={len(details["rep_events"])}')
        assert details['barbell_weight_kg'] == 62.5
        assert len(details['rep_events']) == 3
        print('PASS')

        print('\n' + '=' * 60)
        print('全部測試通過')
        print('=' * 60)

    finally:
        n = col.delete_many({'_test_marker': MARKER}).deleted_count
        print(f'\n[cleanup] 已清除 {n} 筆測試文件')
