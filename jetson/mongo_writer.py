"""
mongo_writer.py
---------------
把 set_recorder.SetRecorder 產出的 summary dict（含 samples）寫入 MongoDB。

設計選擇（見 CLAUDE.md 與設計討論）：
  - 連 localhost:27017，無驗證
  - database = smith_press
  - collection = sets
  - 嵌入式結構：summary + samples 都在同一個文件
    （每組 ~900 筆 samples × 13 欄 ≈ 100 KB，遠低於 16 MB 上限）

對外只暴露兩個東西：
  - get_collection()：拿 sets collection（重用 client）
  - write_set(doc)：寫一筆，回傳 inserted_id

寫入失敗時 raise pymongo 例外，由呼叫端（dashboard.reader_loop）決定要不要顯示警告。
"""

from pymongo import MongoClient
from pymongo.collection import Collection


MONGO_URI    = 'mongodb://localhost:27017'
DB_NAME      = 'smith_press'
COLLECTION   = 'sets'

# Lazy 初始化：避免 import 這個檔就嘗試連線
_client: MongoClient | None = None


def get_collection() -> Collection:
    """回傳 sets collection；第一次呼叫時建立 MongoClient。"""
    global _client
    if _client is None:
        # serverSelectionTimeoutMS：mongod 沒開時不要卡 30 秒
        _client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=2000)
    return _client[DB_NAME][COLLECTION]


def write_set(doc: dict) -> str:
    """
    寫一筆訓練組進 smith_press.sets。

    doc: SetRecorder._finalize() 回傳的 summary dict（含 samples）
    回傳：inserted_id 的字串形式

    失敗時 raise pymongo.errors.PyMongoError 子類別。
    """
    result = get_collection().insert_one(doc)
    return str(result.inserted_id)


# ── 自測：插假資料 → 印 _id → 刪掉，確認連線與 schema 正常 ─────────────────────
if __name__ == '__main__':
    from datetime import datetime, timezone

    fake_doc = {
        'timestamp_start':   datetime.now(timezone.utc),
        'timestamp_end':     datetime.now(timezone.utc),
        'duration_s':        1.2,
        'barbell_weight_kg': 60.0,
        'rep_count':         2,
        'rep_events':        [
            {'rep': 1, 't_offset_s': 0.6, 'assisted': False,
             'assist_peak_F': None,
             'assist_start_t_offset_s': None, 'assist_duration_s': 0.0},
            {'rep': 2, 't_offset_s': 1.1, 'assisted': True,
             'assist_peak_F': 5.0,
             'assist_start_t_offset_s': 1.0, 'assist_duration_s': 0.3},
        ],
        'pedal_events':      [{'t_offset_s': 1.0, 'during_rep': 2}],
        'end_reason':        '[CMD] PAUSE / IDLE',
        'samples':           [
            {'t_offset_s': 0.1, 'F': 0.3, 'st': 6, 'dac': 1300},
            {'t_offset_s': 0.2, 'F': 1.2, 'st': 5, 'dac': 1500},
        ],
        '_test_marker':      'mongo_writer_selftest',  # 待會用這個刪掉
    }

    print(f'[selftest] 連 {MONGO_URI} → {DB_NAME}.{COLLECTION}')
    inserted_id = write_set(fake_doc)
    print(f'[selftest] 寫入 OK，_id = {inserted_id}')

    # 讀回來確認
    col = get_collection()
    back = col.find_one({'_test_marker': 'mongo_writer_selftest'})
    print(f'[selftest] 讀回：rep_count={back["rep_count"]}  samples={len(back["samples"])} 筆')

    # 清掉測試資料
    n = col.delete_many({'_test_marker': 'mongo_writer_selftest'}).deleted_count
    print(f'[selftest] 已清除 {n} 筆測試文件')
    print('[selftest] PASS')
