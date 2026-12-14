# 역할: 성심당 대기·픽업 API 서버 (Flask)
# nginx가 /api/ 요청을 이 서버(5000)로 보내고, 모든 데이터는 RDS PostgreSQL에 저장한다.
import os
import psycopg2
import psycopg2.extras
from flask import Flask, jsonify, request

app = Flask(__name__)
DATABASE_URL = os.environ["DATABASE_URL"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS breads (
  id SERIAL PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  remaining INT NOT NULL DEFAULT 0 CHECK (remaining >= 0)    -- 남은 수량
);
CREATE TABLE IF NOT EXISTS business_days (
  id SERIAL PRIMARY KEY,
  biz_date DATE NOT NULL UNIQUE,                 -- 영업 날짜
  status TEXT NOT NULL DEFAULT '영업중',          -- 영업중 / 종료
  opened_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  closed_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS tickets (
  id SERIAL PRIMARY KEY,                         -- 대기 번호
  channel TEXT NOT NULL,                         -- 현장 / 모바일
  status TEXT NOT NULL DEFAULT '대기',            -- 대기 -> 호출 -> 수령완료
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS day_id INT REFERENCES business_days(id);  -- 어느 영업일의 손님인지
CREATE TABLE IF NOT EXISTS reservations (
  id SERIAL PRIMARY KEY,
  ticket_id INT NOT NULL REFERENCES tickets(id),
  bread_id INT NOT NULL REFERENCES breads(id),
  qty INT NOT NULL CHECK (qty > 0)
);
INSERT INTO breads (name) VALUES ('튀김소보로'), ('판타롱부추빵'), ('명란바게트'), ('보문산메아리')
ON CONFLICT (name) DO NOTHING;
"""

# 한 영업일의 대기 목록 (번호 순)
QUEUE_SQL = """
SELECT t.id, t.channel, t.status,
       to_char(t.created_at AT TIME ZONE 'Asia/Seoul', 'HH24:MI') AS time,
       COALESCE(string_agg(b.name || ' ' || r.qty || '개', ', ' ORDER BY b.id), '') AS items
FROM tickets t
LEFT JOIN reservations r ON r.ticket_id = t.id
LEFT JOIN breads b ON b.id = r.bread_id
WHERE t.day_id = %s
GROUP BY t.id
ORDER BY t.id
"""


def connect():
    return psycopg2.connect(DATABASE_URL, connect_timeout=5)


def query(sql, params=(), one=False):
    """SQL 한 번 실행. 성공하면 저장(commit), 오류면 취소(rollback)."""
    conn = connect()
    try:
        with conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(sql, params)
                if cur.description is None:
                    return None
                return cur.fetchone() if one else cur.fetchall()
    finally:
        conn.close()


def open_day():
    """지금 영업 중인 날 (없으면 None)"""
    return query("SELECT id FROM business_days WHERE status = '영업중'", one=True)


@app.get("/api/health")
def health():
    query("SELECT 1")
    return jsonify(status="ok", db="ok")


# ---------- 영업일 관리 ----------

# 영업일 목록 (최근 날짜부터)
@app.get("/api/days")
def list_days():
    return jsonify(query("""
        SELECT id, to_char(biz_date, 'YYYY-MM-DD') AS biz_date, status,
               to_char(opened_at AT TIME ZONE 'Asia/Seoul', 'HH24:MI') AS opened,
               to_char(closed_at AT TIME ZONE 'Asia/Seoul', 'HH24:MI') AS closed
        FROM business_days ORDER BY biz_date DESC"""))


# 영업 시작: 날짜를 정해 새 영업일을 열고, 빵 남은 수량은 0부터 (새 날의 생산 등록부터 시작)
@app.post("/api/days")
def start_day():
    biz_date = (request.get_json() or {}).get("date")
    if not biz_date:
        return jsonify(error="영업 날짜를 선택하세요"), 400
    if open_day():
        return jsonify(error="이미 영업 중인 날이 있습니다. 먼저 영업을 종료하세요"), 409
    if query("SELECT id FROM business_days WHERE biz_date = %s", (biz_date,), one=True):
        return jsonify(error="이미 영업한 날짜입니다"), 409
    day = query("INSERT INTO business_days (biz_date) VALUES (%s) RETURNING id", (biz_date,), one=True)
    query("UPDATE breads SET remaining = 0")
    return jsonify(day), 201


# 영업 종료: 영업 중인 날을 '종료'로 바꿈 (데이터는 지우지 않고 내역으로 남김)
@app.post("/api/days/close")
def close_day():
    day = query("UPDATE business_days SET status = '종료', closed_at = now() WHERE status = '영업중' RETURNING id",
                one=True)
    if day is None:
        return jsonify(error="영업 중인 날이 없습니다"), 409
    return jsonify(day)


# 기능 5: 특정 영업일의 빵별 예약 수량 + 대기 번호별 최종 상태
@app.get("/api/days/<int:day_id>/report")
def day_report(day_id):
    breads = query("""
        SELECT b.name,
               COALESCE((SELECT SUM(r.qty) FROM reservations r JOIN tickets t ON t.id = r.ticket_id
                         WHERE r.bread_id = b.id AND t.day_id = %s), 0) AS reserved
        FROM breads b ORDER BY b.id""", (day_id,))
    return jsonify(breads=breads, tickets=query(QUEUE_SQL, (day_id,)))


# ---------- 빵 ----------

# 기능 1: 빵별 남은 수량 조회
@app.get("/api/breads")
def list_breads():
    return jsonify(query("SELECT id, name, remaining FROM breads ORDER BY id"))


# 기능 1: 운영자가 이번 회차 생산 수량 등록 -> 남은 수량에 더함
@app.post("/api/breads/<int:bread_id>/stock")
def add_stock(bread_id):
    qty = int((request.get_json() or {}).get("qty") or 0)
    if qty <= 0:
        return jsonify(error="생산 수량은 1 이상이어야 합니다"), 400
    bread = query("UPDATE breads SET remaining = remaining + %s WHERE id = %s RETURNING id, name, remaining",
                  (qty, bread_id), one=True)
    if bread is None:
        return jsonify(error="없는 빵입니다"), 404
    return jsonify(bread)


# ---------- 대기·예약 ----------

# 기능 2: 대기 등록 + 예약 (현장/모바일 두 경로가 같은 API 사용, 영업 중일 때만)
@app.post("/api/tickets")
def create_ticket():
    data = request.get_json() or {}
    channel = data.get("channel")
    items = [(int(i["bread_id"]), int(i["qty"])) for i in data.get("items", []) if int(i.get("qty", 0)) > 0]
    if channel not in ("현장", "모바일") or not items:
        return jsonify(error="예약할 빵과 개수를 1개 이상 선택하세요"), 400
    day = open_day()
    if day is None:
        return jsonify(error="지금은 영업 중이 아닙니다"), 409

    conn = connect()
    try:
        with conn:  # 아래 작업을 하나로 묶음: 하나라도 실패하면 전부 취소
            with conn.cursor() as cur:
                cur.execute("INSERT INTO tickets (channel, day_id) VALUES (%s, %s) RETURNING id", (channel, day["id"]))
                ticket_no = cur.fetchone()[0]
                for bread_id, qty in items:
                    # 남은 수량이 충분할 때만 차감 -> 0이면(품절) 예약 불가
                    cur.execute("UPDATE breads SET remaining = remaining - %s WHERE id = %s AND remaining >= %s",
                                (qty, bread_id, qty))
                    if cur.rowcount == 0:
                        raise ValueError("품절이거나 남은 수량보다 많이 예약했습니다")
                    cur.execute("INSERT INTO reservations (ticket_id, bread_id, qty) VALUES (%s, %s, %s)",
                                (ticket_no, bread_id, qty))
        return jsonify(ticket_no=ticket_no), 201
    except ValueError as e:
        return jsonify(error=str(e)), 409
    finally:
        conn.close()


# 기능 3: 영업 중인 날의 손님을 한 목록에서 번호 순으로
@app.get("/api/tickets")
def list_tickets():
    day = open_day()
    if day is None:
        return jsonify([])
    return jsonify(query(QUEUE_SQL, (day["id"],)))


# 기능 4: 손님이 대기 번호로 내 상태와 앞 대기 인원 확인 (같은 영업일 안에서)
@app.get("/api/tickets/<int:no>")
def get_ticket(no):
    t = query("SELECT id, status, day_id FROM tickets WHERE id = %s", (no,), one=True)
    if t is None:
        return jsonify(error="없는 대기 번호입니다"), 404
    ahead = 0
    if t["status"] != "수령완료":
        ahead = query("SELECT COUNT(*) AS n FROM tickets WHERE id < %s AND status <> '수령완료' AND day_id = %s",
                      (no, t["day_id"]), one=True)["n"]
    items = query("""SELECT COALESCE(string_agg(b.name || ' ' || r.qty || '개', ', '), '') AS items
                     FROM reservations r JOIN breads b ON b.id = r.bread_id WHERE r.ticket_id = %s""",
                  (no,), one=True)["items"]
    return jsonify(ticket_no=no, status=t["status"], ahead=ahead, items=items)


# 기능 3: 상태 변경은 순서대로만 (대기 -> 호출 -> 수령완료)
BEFORE = {"호출": "대기", "수령완료": "호출"}   # 바꿀 상태: 지금 있어야 하는 상태

@app.patch("/api/tickets/<int:no>")
def change_status(no):
    status = (request.get_json() or {}).get("status")
    if status not in BEFORE:
        return jsonify(error="상태는 호출 또는 수령완료만 가능합니다"), 400
    t = query("UPDATE tickets SET status = %s WHERE id = %s AND status = %s RETURNING id, status",
              (status, no, BEFORE[status]), one=True)
    if t is None:
        return jsonify(error="순서대로만 바꿀 수 있습니다 (대기 -> 호출 -> 수령완료)"), 409
    return jsonify(t)


if __name__ == "__main__":
    query(SCHEMA)   # 기능 6: 테이블이 없으면 만들고 빵 4종 등록 (있으면 그대로 유지)
    app.run(host="0.0.0.0", port=5000)