# 역할: 성심당 대기·픽업 API 서버 (Flask)
# nginx가 /api/ 요청을 이 서버(5000)로 보내고, 모든 데이터는 RDS PostgreSQL에 저장한다.
import os
import re
import psycopg2
import psycopg2.extras
from flask import Flask, jsonify, request

app = Flask(__name__)
DATABASE_URL = os.environ["DATABASE_URL"]
PAY_MINUTES = 10           # 모바일 예약 후 결제 제한 시간(분). 넘기면 노쇼로 보고 자동 취소
MOBILE_WAIT_MINUTES = 20   # 오픈 후 이 시간 동안은 현장 손님만 받음
MOBILE_RATIO = 0.4         # 회차 생산량 중 모바일에 열어 주는 비율 (나머지는 현장 몫)

SCHEMA = """
CREATE TABLE IF NOT EXISTS breads (
  id SERIAL PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  remaining INT NOT NULL DEFAULT 0 CHECK (remaining >= 0)
);
ALTER TABLE breads ADD COLUMN IF NOT EXISTS image TEXT;                              -- S3 사진 파일 이름
ALTER TABLE breads ADD COLUMN IF NOT EXISTS on_sale BOOLEAN NOT NULL DEFAULT false;  -- 운영자가 등록한 빵인지
ALTER TABLE breads ADD COLUMN IF NOT EXISTS mobile_limit INT NOT NULL DEFAULT 0;  -- 모바일 예약 한도
ALTER TABLE breads ADD COLUMN IF NOT EXISTS mobile_used INT NOT NULL DEFAULT 0;   -- 모바일로 예약된 개수
CREATE TABLE IF NOT EXISTS business_days (
  id SERIAL PRIMARY KEY,
  biz_date DATE NOT NULL UNIQUE,
  status TEXT NOT NULL DEFAULT '영업중',          -- 영업중 / 종료
  opened_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  closed_at TIMESTAMPTZ
);
ALTER TABLE business_days ADD COLUMN IF NOT EXISTS mobile_open_at TIMESTAMPTZ;      -- 모바일 예약 시작 시각
CREATE TABLE IF NOT EXISTS tickets (
  id SERIAL PRIMARY KEY,                         -- 내부 번호
  channel TEXT NOT NULL,                         -- 현장 / 모바일
  status TEXT NOT NULL DEFAULT '대기',            -- 대기 -> 호출 -> 수령완료 (노쇼는 취소)
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS day_id INT REFERENCES business_days(id);
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS day_no INT;                              -- 그날의 대기 번호 (1번부터)
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS name TEXT;
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS phone4 TEXT;
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS paid BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS pay_deadline TIMESTAMPTZ;
CREATE UNIQUE INDEX IF NOT EXISTS tickets_day_no ON tickets (day_id, day_no);         -- 같은 날 같은 번호 금지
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
SELECT t.id, t.day_id, t.day_no, t.channel, t.status, t.name, t.phone4, t.paid,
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

# 노쇼 처리: 결제 마감이 지났는데 결제도 호출도 안 된 예약을 취소하고 빵 수량을 되돌림 (한 문장)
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
UPDATE breads b SET remaining = b.remaining + restore.qty, mobile_used = b.mobile_used - restore.qty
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
    """지금 영업 중인 날 + 모바일 예약 가능 여부 (없으면 None)"""
    return query("""SELECT id, to_char(biz_date, 'YYYY-MM-DD') AS biz_date,
                           COALESCE(now() >= mobile_open_at, true) AS mobile_ready,
                           to_char(mobile_open_at AT TIME ZONE 'Asia/Seoul', 'HH24:MI') AS mobile_open
                    FROM business_days WHERE status = '영업중'""", one=True)


def expire_unpaid():
    query(EXPIRE_SQL)


@app.get("/api/health")
def health():
    query("SELECT 1")
    return jsonify(status="ok", db="ok")


# ---------- 영업일 (운영자) ----------

@app.get("/api/days/current")
def current_day():
    day = open_day()
    if day:
        return jsonify(state="영업중", biz_date=day["biz_date"],
                       mobile_ready=day["mobile_ready"], mobile_open=day["mobile_open"])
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
               to_char(closed_at AT TIME ZONE 'Asia/Seoul', 'HH24:MI') AS closed,
               to_char(mobile_open_at AT TIME ZONE 'Asia/Seoul', 'HH24:MI') AS mobile_open
        FROM business_days ORDER BY biz_date DESC"""))


# 영업 시작: 미리 등록한 재고로 바로 시작, 모바일 예약은 20분 뒤부터
@app.post("/api/days")
def start_day():
    biz_date = (request.get_json() or {}).get("date")
    if not biz_date:
        return jsonify(error="영업 날짜를 선택하세요"), 400
    if open_day():
        return jsonify(error="이미 영업 중인 날이 있습니다. 먼저 영업을 종료하세요"), 409
    if not query("SELECT 1 FROM breads WHERE on_sale AND remaining > 0 LIMIT 1", one=True):
        return jsonify(error="먼저 빵 재고를 등록해야 영업을 시작할 수 있습니다"), 409
    if query("SELECT id FROM business_days WHERE biz_date = %s", (biz_date,), one=True):
        return jsonify(error="이미 영업한 날짜입니다"), 409
    day = query("""INSERT INTO business_days (biz_date, mobile_open_at)
                   VALUES (%s, now() + make_interval(mins => %s)) RETURNING id""",
                (biz_date, MOBILE_WAIT_MINUTES), one=True)
    return jsonify(day), 201


# 영업 종료: 그날을 종료로 바꾸고, 남은 재고를 정리(다음 영업 전에 새로 등록)
@app.post("/api/days/close")
def close_day():
    day = query("UPDATE breads SET remaining = 0, on_sale = false, mobile_limit = 0, mobile_used = 0")
    if day is None:
        return jsonify(error="영업 중인 날이 없습니다"), 409
    query("UPDATE breads SET remaining = 0, on_sale = false")
    return jsonify(day)


# 시연용: 모바일 예약 대기 20분 건너뛰기
@app.post("/api/days/skip")
def skip_mobile_wait():
    day = query("UPDATE business_days SET mobile_open_at = now() WHERE status = '영업중' RETURNING id", one=True)
    if day is None:
        return jsonify(error="영업 중인 날이 없습니다"), 409
    return jsonify(day)


@app.get("/api/days/<int:day_id>/report")
def day_report(day_id):
    breads = query("""
        SELECT b.name,
               COALESCE((SELECT SUM(r.qty) FROM reservations r JOIN tickets t ON t.id = r.ticket_id
                         WHERE r.bread_id = b.id AND t.day_id = %s AND t.status <> '취소'), 0) AS reserved
        FROM breads b ORDER BY b.id""", (day_id,))
    return jsonify(breads=breads, tickets=query(QUEUE_SQL, (day_id,)))


# ---------- 빵 ----------

@app.get("/api/breads")
def list_breads():
    expire_unpaid()
    if request.args.get("all"):
        return jsonify(query("SELECT id, name, image, remaining, on_sale FROM breads ORDER BY id"))
    return jsonify(query("""SELECT id, name, image, remaining,
                                   GREATEST(LEAST(remaining, mobile_limit - mobile_used), 0) AS mobile_left
                            FROM breads WHERE on_sale ORDER BY id"""))


# 운영자 재고 등록: 영업 전에도 가능 (오픈런 대비)
@app.post("/api/breads/<int:bread_id>/stock")
def add_stock(bread_id):
    qty = int((request.get_json() or {}).get("qty") or 0)
    if qty <= 0:
        return jsonify(error="생산 수량은 1 이상이어야 합니다"), 400
    bread = query("""UPDATE breads SET remaining = remaining + %s, mobile_limit = mobile_limit + %s, on_sale = true
                     WHERE id = %s RETURNING id, name, remaining""",
                  (qty, int(qty * MOBILE_RATIO), bread_id), one=True)
    if bread is None:
        return jsonify(error="없는 빵입니다"), 404
    return jsonify(bread)


# ---------- 대기·예약 ----------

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
    if channel == "모바일" and not day["mobile_ready"]:
        return jsonify(error=f"모바일 예약은 {day['mobile_open']}부터 가능합니다 (오픈 후 20분은 현장 손님 우선)"), 409
    expire_unpaid()

    conn = connect()
    try:
        with conn:  # 하나라도 실패하면 전부 취소
            with conn.cursor() as cur:
                # 같은 날 번호 발급을 한 건씩 처리 -> 동시에 와도 번호가 겹치지 않음
                cur.execute("SELECT id FROM business_days WHERE id = %s FOR UPDATE", (day["id"],))
                cur.execute("SELECT COALESCE(MAX(day_no), 0) + 1 FROM tickets WHERE day_id = %s", (day["id"],))
                day_no = cur.fetchone()[0]
                cur.execute("""INSERT INTO tickets (channel, day_id, day_no, name, phone4, pay_deadline)
                               VALUES (%s, %s, %s, %s, %s,
                                       CASE WHEN %s THEN now() + make_interval(mins => %s) END)
                               RETURNING id""",
                            (channel, day["id"], day_no, name, phone4, channel == "모바일", PAY_MINUTES))
                ticket_id = cur.fetchone()[0]
                for bread_id, qty in items:
                    if channel == "모바일":
                        # 모바일은 전체 재고와 모바일 한도를 둘 다 확인 -> 현장 몫은 남겨 둠
                        cur.execute("""UPDATE breads SET remaining = remaining - %s, mobile_used = mobile_used + %s
                                       WHERE id = %s AND on_sale AND remaining >= %s AND mobile_used + %s <= mobile_limit""",
                                    (qty, qty, bread_id, qty, qty))
                    else:
                        cur.execute("""UPDATE breads SET remaining = remaining - %s
                                       WHERE id = %s AND on_sale AND remaining >= %s""", (qty, bread_id, qty))
                    if cur.rowcount == 0:
                        raise ValueError("품절이거나 남은 수량보다 많이 예약했습니다" if channel == "현장"
                                         else "모바일 예약 한도가 마감되었거나 품절입니다 (현장 구매 가능)")
                    cur.execute("INSERT INTO reservations (ticket_id, bread_id, qty) VALUES (%s, %s, %s)",
                                (ticket_id, bread_id, qty))
        return jsonify(ticket_no=day_no), 201
    except ValueError as e:
        return jsonify(error=str(e)), 409
    finally:
        conn.close()


@app.get("/api/tickets")
def list_tickets():
    expire_unpaid()
    day = open_day()
    if day is None:
        return jsonify([])
    return jsonify(query(QUEUE_SQL, (day["id"],)))


def ticket_info(t):
    """대기 1건 + 내 앞 대기 인원 (같은 날, 앞 번호, 대기·호출 중)"""
    ahead = 0
    if t["status"] in ("대기", "호출"):
        ahead = query("""SELECT COUNT(*) AS n FROM tickets
                         WHERE day_id = %s AND day_no < %s AND status IN ('대기', '호출')""",
                      (t["day_id"], t["day_no"]), one=True)["n"]
    return jsonify(dict(t, ahead=ahead))


# 오늘 대기 번호로 조회
@app.get("/api/tickets/<int:no>")
def get_ticket(no):
    expire_unpaid()
    day = open_day()
    t = query(ticket_sql("t.day_id = %s AND t.day_no = %s"), (day["id"], no), one=True) if day else None
    if t is None:
        return jsonify(error="오늘 해당 대기 번호가 없습니다"), 404
    return ticket_info(t)


# 오늘 전화번호 뒷자리로 조회 (가장 최근)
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


# 모의 결제 (내부 번호 id 사용)
@app.post("/api/tickets/<int:tid>/pay")
def pay_ticket(tid):
    expire_unpaid()
    t = query("""UPDATE tickets SET paid = true
                 WHERE id = %s AND paid = false AND status IN ('대기', '호출') RETURNING id""", (tid,), one=True)
    if t is None:
        return jsonify(error="결제할 수 없습니다 (이미 결제했거나 취소된 예약)"), 409
    return jsonify(t)


BEFORE = {"호출": "대기", "수령완료": "호출"}

# 상태 변경 (내부 번호 id 사용). 수령완료 = 매장 결제 확인 포함
@app.patch("/api/tickets/<int:tid>")
def change_status(tid):
    status = (request.get_json() or {}).get("status")
    if status not in BEFORE:
        return jsonify(error="상태는 호출 또는 수령완료만 가능합니다"), 400
    t = query("""UPDATE tickets SET status = %s, paid = CASE WHEN %s = '수령완료' THEN true ELSE paid END
                 WHERE id = %s AND status = %s RETURNING id, status""",
              (status, status, tid, BEFORE[status]), one=True)
    if t is None:
        return jsonify(error="순서대로만 바꿀 수 있습니다 (대기 -> 호출 -> 수령완료)"), 409
    return jsonify(t)


if __name__ == "__main__":
    query(SCHEMA)
    app.run(host="0.0.0.0", port=5000)