# 역할: 성심당 대기·픽업 API 서버 (Flask)
# nginx가 /api/ 요청을 이 서버(5000)로 보내고, 모든 데이터는 RDS PostgreSQL에 저장한다.
import os
import psycopg2
import psycopg2.extras
from flask import Flask, jsonify, request

app = Flask(__name__)
DATABASE_URL = os.environ["DATABASE_URL"]

# 오늘(한국 시간) 등록된 대기만 고르는 조건
TODAY = "(t.created_at AT TIME ZONE 'Asia/Seoul')::date = (now() AT TIME ZONE 'Asia/Seoul')::date"

SCHEMA = """
CREATE TABLE IF NOT EXISTS breads (
  id SERIAL PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  remaining INT NOT NULL DEFAULT 0 CHECK (remaining >= 0)    -- 남은 수량
);
CREATE TABLE IF NOT EXISTS tickets (
  id SERIAL PRIMARY KEY,                       -- 대기 번호
  channel TEXT NOT NULL,                       -- 현장 / 모바일
  status TEXT NOT NULL DEFAULT '대기',          -- 대기 -> 호출 -> 수령완료
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS reservations (
  id SERIAL PRIMARY KEY,
  ticket_id INT NOT NULL REFERENCES tickets(id),
  bread_id INT NOT NULL REFERENCES breads(id),
  qty INT NOT NULL CHECK (qty > 0)
);
INSERT INTO breads (name) VALUES ('튀김소보로'), ('판타롱부추빵'), ('명란바게트'), ('보문산메아리')
ON CONFLICT (name) DO NOTHING;
"""

QUEUE_SQL = f"""
SELECT t.id, t.channel, t.status,
       to_char(t.created_at AT TIME ZONE 'Asia/Seoul', 'HH24:MI') AS time,
       COALESCE(string_agg(b.name || ' ' || r.qty || '개', ', ' ORDER BY b.id), '') AS items
FROM tickets t
LEFT JOIN reservations r ON r.ticket_id = t.id
LEFT JOIN breads b ON b.id = r.bread_id
WHERE {TODAY}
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


@app.get("/api/health")
def health():
    query("SELECT 1")
    return jsonify(status="ok", db="ok")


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


# 기능 2: 대기 등록 + 예약 (현장/모바일 두 경로가 같은 API 사용)
@app.post("/api/tickets")
def create_ticket():
    data = request.get_json() or {}
    channel = data.get("channel")
    items = [(int(i["bread_id"]), int(i["qty"])) for i in data.get("items", []) if int(i.get("qty", 0)) > 0]
    if channel not in ("현장", "모바일") or not items:
        return jsonify(error="예약할 빵과 개수를 1개 이상 선택하세요"), 400

    conn = connect()
    try:
        with conn:  # 아래 작업을 하나로 묶음: 하나라도 실패하면 전부 취소
            with conn.cursor() as cur:
                cur.execute("INSERT INTO tickets (channel) VALUES (%s) RETURNING id", (channel,))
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


# 기능 3: 두 경로의 손님을 한 목록에서 번호 순으로
@app.get("/api/tickets")
def list_tickets():
    return jsonify(query(QUEUE_SQL))


# 기능 4: 손님이 대기 번호로 내 상태와 앞 대기 인원 확인
@app.get("/api/tickets/<int:no>")
def get_ticket(no):
    t = query("SELECT id, status FROM tickets WHERE id = %s", (no,), one=True)
    if t is None:
        return jsonify(error="없는 대기 번호입니다"), 404
    ahead = 0
    if t["status"] != "수령완료":
        ahead = query(f"SELECT COUNT(*) AS n FROM tickets t WHERE t.id < %s AND t.status <> '수령완료' AND {TODAY}",
                      (no,), one=True)["n"]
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


# 기능 5: 영업 종료 후 당일 빵별 예약 수량 + 대기 번호별 최종 상태
@app.get("/api/report")
def report():
    breads = query(f"""
        SELECT b.name, b.remaining,
               COALESCE((SELECT SUM(r.qty) FROM reservations r JOIN tickets t ON t.id = r.ticket_id
                         WHERE r.bread_id = b.id AND {TODAY}), 0) AS reserved
        FROM breads b ORDER BY b.id""")
    return jsonify(breads=breads, tickets=query(QUEUE_SQL))


if __name__ == "__main__":
    query(SCHEMA)   # 기능 6: 테이블이 없으면 만들고 빵 4종 등록 (있으면 그대로 유지)
    app.run(host="0.0.0.0", port=5000)