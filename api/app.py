# 역할: 성심당 대기·픽업 API 서버 (Flask)
# nginx가 /api/ 요청을 이 서버(5000)로 보내고, 모든 데이터는 RDS PostgreSQL에 저장한다.
import os
import re
import psycopg2
import psycopg2.extras
from flask import Flask, jsonify, request

app = Flask(__name__)
DATABASE_URL = os.environ["DATABASE_URL"]
PAY_MINUTES = 10   # 모바일 예약 후 결제 제한 시간(분). 넘기면 노쇼로 보고 자동 취소

SCHEMA = """
CREATE TABLE IF NOT EXISTS breads (
  id SERIAL PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  remaining INT NOT NULL DEFAULT 0 CHECK (remaining >= 0)                  -- 남은 수량
);
ALTER TABLE breads ADD COLUMN IF NOT EXISTS image TEXT;                              -- S3에 올린 사진 파일 이름
ALTER TABLE breads ADD COLUMN IF NOT EXISTS on_sale BOOLEAN NOT NULL DEFAULT false;  -- 이번 영업일에 운영자가 등록한 빵인지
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
  status TEXT NOT NULL DEFAULT '대기',            -- 대기 -> 호출 -> 수령완료 (노쇼는 취소)
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS day_id INT REFERENCES business_days(id);  -- 어느 영업일의 손님인지
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS name TEXT;                                -- 손님 이름
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS phone4 TEXT;                              -- 전화번호 뒷자리 4자리
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS paid BOOLEAN NOT NULL DEFAULT false;      -- 결제 여부 (모의 결제)
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS pay_deadline TIMESTAMPTZ;                 -- 모바일 결제 마감 시각
CREATE TABLE IF NOT EXISTS reservations (
  id SERIAL PRIMARY KEY,
  ticket_id INT NOT NULL REFERENCES tickets(id),
  bread_id INT NOT NULL REFERENCES breads(id),
  qty INT NOT NULL CHECK (qty > 0)
);
INSERT INTO breads (name, image) VALUES
  ('튀김소보로', 'soboro.jpg'), ('판타롱부추빵', 'buchu.jpg'),
  ('명란바게트', 'myeongran.jpg'), ('보문산메아리', 'bomunsan.jpg')
ON CONFLICT (name) DO UPDATE SET image = EXCLUDED.image;
"""


def ticket_sql(where, order="t.id"):
    """대기 정보 + 예약 내용을 함께 가져오는 SQL"""
    return f"""
SELECT t.id, t.day_id, t.channel, t.status, t.name, t.phone4, t.paid,
       to_char(t.created_at AT TIME ZONE 'Asia/Seoul', 'HH24:MI') AS time,
       to_char(t.pay_deadline AT TIME ZONE 'Asia/Seoul', 'HH24:MI') AS deadline,
       COALESCE(string_agg(b.name || ' ' || r.qty || '개', ', ' ORDER BY b.id), '') AS items
FROM tickets t
LEFT JOIN reservations r ON r.ticket_id = t.id
LEFT JOIN breads b ON b.id = r.bread_id
WHERE {where}
GROUP BY t.id
ORDER BY {order}
"""


QUEUE_SQL = ticket_sql("t.day_id = %s")

# 노쇼 처리: 결제 마감이 지났는데 결제도 호출도 안 된 예약을 취소하고, 그 빵 수량을 되돌린다 (한 문장으로 처리)
EXPIRE_SQL = """
WITH expired AS (
  UPDATE tickets SET status = '취소'
  WHERE status = '대기' AND paid = false AND pay_deadline < now()
  RETURNING id
), restore AS (
  SELECT r.bread_id, SUM(r.qty) AS qty
  FROM reservations r JOIN expired e ON e.id = r.ticket_id
  GROUP BY r.bread_id
)
UPDATE breads b SET remaining = b.remaining + restore.qty
FROM restore WHERE b.id = restore.bread_id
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


def expire_unpaid():
    query(EXPIRE_SQL)


@app.get("/api/health")
def health():
    query("SELECT 1")
    return jsonify(status="ok", db="ok")


# ---------- 영업일 (운영자) ----------

# 손님·직원 화면용: 지금 영업 상태 (영업중 / 종료 / 영업전)
@app.get("/api/days/current")
def current_day():
    day = query("SELECT to_char(biz_date, 'YYYY-MM-DD') AS biz_date FROM business_days WHERE status = '영업중'", one=True)
    if day:
        return jsonify(state="영업중", biz_date=day["biz_date"])
    closed = query("""SELECT to_char(biz_date, 'YYYY-MM-DD') AS biz_date FROM business_days
                      WHERE status = '종료' AND biz_date = (now() AT TIME ZONE 'Asia/Seoul')::date""", one=True)
    if closed:
        return jsonify(state="종료", biz_date=closed["biz_date"])
    return jsonify(state="영업전")


@app.get("/api/days")
def list_days():
    return jsonify(query("""
        SELECT id, to_char(biz_date, 'YYYY-MM-DD') AS biz_date, status,
               to_char(opened_at AT TIME ZONE 'Asia/Seoul', 'HH24:MI') AS opened,
               to_char(closed_at AT TIME ZONE 'Asia/Seoul', 'HH24:MI') AS closed
        FROM business_days ORDER BY biz_date DESC"""))


# 영업 시작: 새 영업일을 열고, 빵은 모두 '미등록·0개'에서 시작 (운영자가 회차별로 등록)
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
    query("UPDATE breads SET remaining = 0, on_sale = false")
    return jsonify(day), 201


@app.post("/api/days/close")
def close_day():
    day = query("UPDATE business_days SET status = '종료', closed_at = now() WHERE status = '영업중' RETURNING id",
                one=True)
    if day is None:
        return jsonify(error="영업 중인 날이 없습니다"), 409
    return jsonify(day)


# 기능 5: 특정 영업일의 빵별 예약 수량(취소 제외) + 대기 번호별 최종 상태
@app.get("/api/days/<int:day_id>/report")
def day_report(day_id):
    breads = query("""
        SELECT b.name,
               COALESCE((SELECT SUM(r.qty) FROM reservations r JOIN tickets t ON t.id = r.ticket_id
                         WHERE r.bread_id = b.id AND t.day_id = %s AND t.status <> '취소'), 0) AS reserved
        FROM breads b ORDER BY b.id""", (day_id,))
    return jsonify(breads=breads, tickets=query(QUEUE_SQL, (day_id,)))


# ---------- 빵 ----------

# 기능 1: 손님·직원은 이번에 등록된 빵만, 운영자(?all=1)는 전체 빵 목록
@app.get("/api/breads")
def list_breads():
    expire_unpaid()
    if request.args.get("all"):
        return jsonify(query("SELECT id, name, image, remaining, on_sale FROM breads ORDER BY id"))
    return jsonify(query("SELECT id, name, image, remaining FROM breads WHERE on_sale ORDER BY id"))


# 기능 1: 운영자가 이번 회차 생산 수량 등록 -> 판매 시작 + 남은 수량에 더함
@app.post("/api/breads/<int:bread_id>/stock")
def add_stock(bread_id):
    if open_day() is None:
        return jsonify(error="먼저 영업을 시작하세요"), 409
    qty = int((request.get_json() or {}).get("qty") or 0)
    if qty <= 0:
        return jsonify(error="생산 수량은 1 이상이어야 합니다"), 400
    bread = query("""UPDATE breads SET remaining = remaining + %s, on_sale = true
                     WHERE id = %s RETURNING id, name, remaining""", (qty, bread_id), one=True)
    if bread is None:
        return jsonify(error="없는 빵입니다"), 404
    return jsonify(bread)


# ---------- 대기·예약 ----------

# 기능 2: 대기 등록 + 예약 (이름·전화 뒷자리 필수, 모바일은 결제 마감 시각 설정)
@app.post("/api/tickets")
def create_ticket():
    data = request.get_json() or {}
    channel = data.get("channel")
    name = (data.get("name") or "").strip()
    phone4 = (data.get("phone4") or "").strip()
    items = [(int(i["bread_id"]), int(i["qty"])) for i in data.get("items", []) if int(i.get("qty", 0)) > 0]
    if channel not in ("현장", "모바일") or not items:
        return jsonify(error="예약할 빵과 개수를 1개 이상 선택하세요"), 400
    if not name or not re.fullmatch(r"\d{4}", phone4):
        return jsonify(error="이름과 전화번호 뒷자리 4자리를 입력하세요"), 400
    day = open_day()
    if day is None:
        return jsonify(error="지금은 영업 중이 아닙니다"), 409
    expire_unpaid()

    conn = connect()
    try:
        with conn:  # 아래 작업을 하나로 묶음: 하나라도 실패하면 전부 취소
            with conn.cursor() as cur:
                cur.execute("""INSERT INTO tickets (channel, day_id, name, phone4, pay_deadline)
                               VALUES (%s, %s, %s, %s,
                                       CASE WHEN %s THEN now() + make_interval(mins => %s) END)
                               RETURNING id""",
                            (channel, day["id"], name, phone4, channel == "모바일", PAY_MINUTES))
                ticket_no = cur.fetchone()[0]
                for bread_id, qty in items:
                    # 판매 중이고 남은 수량이 충분할 때만 차감 -> 0이면(품절) 예약 불가
                    cur.execute("""UPDATE breads SET remaining = remaining - %s
                                   WHERE id = %s AND on_sale AND remaining >= %s""", (qty, bread_id, qty))
                    if cur.rowcount == 0:
                        raise ValueError("품절이거나 남은 수량보다 많이 예약했습니다")
                    cur.execute("INSERT INTO reservations (ticket_id, bread_id, qty) VALUES (%s, %s, %s)",
                                (ticket_no, bread_id, qty))
        return jsonify(ticket_no=ticket_no), 201
    except ValueError as e:
        return jsonify(error=str(e)), 409
    finally:
        conn.close()


# 기능 3: 영업 중인 날의 손님 전체 (화면에서 진행 중인 손님만 보여줌)
@app.get("/api/tickets")
def list_tickets():
    expire_unpaid()
    day = open_day()
    if day is None:
        return jsonify([])
    return jsonify(query(QUEUE_SQL, (day["id"],)))


def ticket_info(t):
    """대기 1건 + 내 앞 대기 인원 (같은 영업일에서 나보다 앞 번호이고 대기·호출 중인 손님)"""
    ahead = 0
    if t["status"] in ("대기", "호출"):
        ahead = query("""SELECT COUNT(*) AS n FROM tickets
                         WHERE id < %s AND day_id = %s AND status IN ('대기', '호출')""",
                      (t["id"], t["day_id"]), one=True)["n"]
    return jsonify(dict(t, ahead=ahead))


# 기능 4: 대기 번호로 조회
@app.get("/api/tickets/<int:no>")
def get_ticket(no):
    expire_unpaid()
    t = query(ticket_sql("t.id = %s"), (no,), one=True)
    if t is None:
        return jsonify(error="없는 대기 번호입니다"), 404
    return ticket_info(t)


# 기능 4: 전화번호 뒷자리로 조회 (오늘 영업일의 가장 최근 대기)
@app.get("/api/tickets/lookup")
def lookup_ticket():
    expire_unpaid()
    day = open_day()
    phone4 = request.args.get("phone4", "")
    t = None
    if day:
        t = query(ticket_sql("t.day_id = %s AND t.phone4 = %s", order="t.id DESC"), (day["id"], phone4), one=True)
    if t is None:
        return jsonify(error="해당 전화번호의 오늘 대기가 없습니다"), 404
    return ticket_info(t)


# 모의 결제: 결제 마감 전, 대기·호출 상태일 때만
@app.post("/api/tickets/<int:no>/pay")
def pay_ticket(no):
    expire_unpaid()
    t = query("""UPDATE tickets SET paid = true
                 WHERE id = %s AND paid = false AND status IN ('대기', '호출') RETURNING id""", (no,), one=True)
    if t is None:
        return jsonify(error="결제할 수 없습니다 (이미 결제했거나 취소된 예약)"), 409
    return jsonify(t)


# 기능 3: 상태 변경은 순서대로만 (대기 -> 호출 -> 수령완료). 수령완료 = 매장 결제 확인 포함
BEFORE = {"호출": "대기", "수령완료": "호출"}

@app.patch("/api/tickets/<int:no>")
def change_status(no):
    status = (request.get_json() or {}).get("status")
    if status not in BEFORE:
        return jsonify(error="상태는 호출 또는 수령완료만 가능합니다"), 400
    t = query("""UPDATE tickets SET status = %s, paid = CASE WHEN %s = '수령완료' THEN true ELSE paid END
                 WHERE id = %s AND status = %s RETURNING id, status""",
              (status, status, no, BEFORE[status]), one=True)
    if t is None:
        return jsonify(error="순서대로만 바꿀 수 있습니다 (대기 -> 호출 -> 수령완료)"), 409
    return jsonify(t)


if __name__ == "__main__":
    query(SCHEMA)   # 기능 6: 테이블이 없으면 만들고, 새 칸은 추가만 함 (기존 데이터 유지)
    app.run(host="0.0.0.0", port=5000)