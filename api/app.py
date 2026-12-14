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
OPEN, CLOSED = "영업중", "종료"

SCHEMA = """
CREATE TABLE IF NOT EXISTS breads (
  id SERIAL PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  remaining INT NOT NULL DEFAULT 0 CHECK (remaining >= 0)
);
ALTER TABLE breads ADD COLUMN IF NOT EXISTS image TEXT;                               -- S3 사진 파일 이름
ALTER TABLE breads ADD COLUMN IF NOT EXISTS on_sale BOOLEAN NOT NULL DEFAULT false;   -- 운영자가 등록한 빵인지
ALTER TABLE breads ADD COLUMN IF NOT EXISTS mobile_limit INT NOT NULL DEFAULT 0;      -- 운영자가 정한 모바일 판매 수량
ALTER TABLE breads ADD COLUMN IF NOT EXISTS mobile_used INT NOT NULL DEFAULT 0;       -- 모바일로 예약된 수량
ALTER TABLE breads ADD COLUMN IF NOT EXISTS per_person_limit INT NOT NULL DEFAULT 0;  -- 1인당 최대 개수 (0 = 제한 없음)
CREATE TABLE IF NOT EXISTS business_days (
  id SERIAL PRIMARY KEY,
  biz_date DATE NOT NULL UNIQUE,
  status TEXT NOT NULL DEFAULT '영업중',
  opened_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  closed_at TIMESTAMPTZ
);
ALTER TABLE business_days ADD COLUMN IF NOT EXISTS mobile_open_at TIMESTAMPTZ;
CREATE TABLE IF NOT EXISTS tickets (
  id SERIAL PRIMARY KEY,
  channel TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT '대기',
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS day_id INT REFERENCES business_days(id);
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS day_no INT;
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS name TEXT;
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS phone4 TEXT;                             -- 화면 표시용 뒷자리
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS phone TEXT;                              -- 전체 전화번호 (1인 구분용, 화면에 안 보냄)
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS paid BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS pay_deadline TIMESTAMPTZ;
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS approval_no TEXT;
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS token TEXT;                              -- 예약한 휴대폰에만 주는 비밀 값
CREATE UNIQUE INDEX IF NOT EXISTS tickets_day_no ON tickets (day_id, day_no);
CREATE TABLE IF NOT EXISTS reservations (
  id SERIAL PRIMARY KEY,
  ticket_id INT NOT NULL REFERENCES tickets(id),
  bread_id INT NOT NULL REFERENCES breads(id),
  qty INT NOT NULL CHECK (qty > 0)
);
ALTER TABLE reservations ADD COLUMN IF NOT EXISTS canceled BOOLEAN NOT NULL DEFAULT false;
INSERT INTO breads (name, image) VALUES
  ('튀김소보로', 'soboro.jpg'), ('판타롱부추빵', 'buchu.jpg'),
  ('명란바게트', 'myeongran.jpg'), ('보문산메아리', 'bomunsan.jpg')
ON CONFLICT (name) DO UPDATE SET image = EXCLUDED.image;
"""


def ticket_sql(where, order="t.id"):
    """대기 정보 + 예약 내용 (전체 전화번호·승인번호·토큰은 포함하지 않음)"""
    return f"""
SELECT t.id, t.day_id, t.day_no, t.channel, t.status, t.name, t.phone4, t.paid,
       to_char(t.created_at AT TIME ZONE 'Asia/Seoul', 'HH24:MI') AS time,
       to_char(t.pay_deadline AT TIME ZONE 'Asia/Seoul', 'HH24:MI') AS deadline,
       COALESCE(string_agg(b.name || ' ' || r.qty || '개'
                || CASE WHEN r.canceled THEN ' (현장 우선 품절)' ELSE '' END, ', ' ORDER BY b.id), '') AS items
FROM tickets t
LEFT JOIN reservations r ON r.ticket_id = t.id
LEFT JOIN breads b ON b.id = r.bread_id
WHERE {where}
GROUP BY t.id
ORDER BY {order}
"""


QUEUE_SQL = ticket_sql("t.day_id = %s")

# 노쇼 처리: 결제 마감이 지났는데 결제도 호출도 안 된 예약을 취소하고, 품절 처리 안 된 품목의 재고를 되돌림
EXPIRE_SQL = """
WITH expired AS (
  UPDATE tickets SET status = '취소'
  WHERE status = '대기' AND paid = false AND pay_deadline < now()
  RETURNING id
), restore AS (
  SELECT r.bread_id, SUM(r.qty) AS qty
  FROM reservations r JOIN expired e ON e.id = r.ticket_id
  WHERE NOT r.canceled
  GROUP BY r.bread_id
)
UPDATE breads b SET remaining = b.remaining + restore.qty,
                    mobile_used = GREATEST(b.mobile_used - restore.qty, 0)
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
                    FROM business_days WHERE status = %s""", (OPEN,), one=True)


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
        return jsonify(state=OPEN, biz_date=day["biz_date"],
                       mobile_ready=day["mobile_ready"], mobile_open=day["mobile_open"])
    closed = query("""SELECT to_char(biz_date, 'YYYY-MM-DD') AS biz_date FROM business_days
                      WHERE status = %s AND biz_date = (now() AT TIME ZONE 'Asia/Seoul')::date""", (CLOSED,), one=True)
    if closed:
        return jsonify(state=CLOSED, biz_date=closed["biz_date"])
    return jsonify(state="영업전")


@app.get("/api/days")
def list_days():
    return jsonify(query("""
        SELECT id, to_char(biz_date, 'YYYY-MM-DD') AS biz_date, status,
               to_char(opened_at AT TIME ZONE 'Asia/Seoul', 'HH24:MI') AS opened,
               to_char(closed_at AT TIME ZONE 'Asia/Seoul', 'HH24:MI') AS closed,
               to_char(mobile_open_at AT TIME ZONE 'Asia/Seoul', 'HH24:MI') AS mobile_open
        FROM business_days ORDER BY biz_date DESC"""))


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


# 영업 종료: 종료 + 남은 재고 정리를 한 번에 (1인당 한도 설정은 유지)
@app.post("/api/days/<int:day_id>/close")
def close_day(day_id):
    conn = connect()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""UPDATE business_days SET status = %s, closed_at = now()
                               WHERE id = %s AND status <> %s RETURNING id""", (CLOSED, day_id, CLOSED))
                if cur.fetchone() is None:
                    raise ValueError("이미 종료된 영업일입니다")
                cur.execute("UPDATE breads SET remaining = 0, on_sale = false, mobile_limit = 0, mobile_used = 0")
        return jsonify(id=day_id)
    except ValueError as e:
        return jsonify(error=str(e)), 409
    finally:
        conn.close()


@app.post("/api/days/skip")
def skip_mobile_wait():
    day = query("UPDATE business_days SET mobile_open_at = now() WHERE status = %s RETURNING id", (OPEN,), one=True)
    if day is None:
        return jsonify(error="영업 중인 날이 없습니다"), 409
    return jsonify(day)


@app.get("/api/days/<int:day_id>/report")
def day_report(day_id):
    breads = query("""
        SELECT b.name,
               COALESCE((SELECT SUM(r.qty) FROM reservations r JOIN tickets t ON t.id = r.ticket_id
                         WHERE r.bread_id = b.id AND t.day_id = %s AND t.status <> '취소' AND NOT r.canceled), 0) AS reserved
        FROM breads b ORDER BY b.id""", (day_id,))
    return jsonify(breads=breads, tickets=query(QUEUE_SQL, (day_id,)))


# ---------- 빵 ----------

@app.get("/api/breads")
def list_breads():
    expire_unpaid()
    if request.args.get("all"):
        return jsonify(query("""SELECT id, name, image, remaining, on_sale, mobile_limit, mobile_used, per_person_limit
                                FROM breads ORDER BY id"""))
    return jsonify(query("""SELECT id, name, image, remaining, per_person_limit,
                                   GREATEST(LEAST(remaining, mobile_limit - mobile_used), 0) AS mobile_left
                            FROM breads WHERE on_sale ORDER BY id"""))


# 운영자 등록: 생산 수량 + 그중 모바일 수량 + 1인당 최대 개수 (재고 없이 한도만 바꿔도 됨)
@app.post("/api/breads/<int:bread_id>/stock")
def add_stock(bread_id):
    data = request.get_json() or {}
    qty = int(data.get("qty") or 0)
    mobile = int(data.get("mobile") or 0)
    limit = data.get("limit")
    limit = None if limit in (None, "") else int(limit)
    if qty < 0 or (qty == 0 and limit is None):
        return jsonify(error="생산 수량 또는 1인당 최대 개수를 입력하세요"), 400
    if mobile < 0 or mobile > qty:
        return jsonify(error="모바일 수량은 0 이상, 생산 수량 이하로 입력하세요"), 400
    if limit is not None and limit < 0:
        return jsonify(error="1인당 최대 개수는 0(제한 없음) 이상이어야 합니다"), 400
    bread = query("""UPDATE breads SET remaining = remaining + %s, mobile_limit = mobile_limit + %s,
                            on_sale = on_sale OR %s > 0, per_person_limit = COALESCE(%s, per_person_limit)
                     WHERE id = %s RETURNING id, name, remaining, mobile_limit, per_person_limit""",
                  (qty, mobile, qty, limit, bread_id), one=True)
    if bread is None:
        return jsonify(error="없는 빵입니다"), 404
    return jsonify(bread)


# ---------- 현장 접수 ----------

@app.post("/api/walkin/start")
def walkin_start():
    if open_day() is None:
        return jsonify(error="지금은 영업 중이 아닙니다"), 409
    return jsonify(query("""SELECT to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"') AS started_at,
                                   to_char(now() AT TIME ZONE 'Asia/Seoul', 'HH24:MI:SS') AS label""", one=True))


def check_person_limit(cur, day_id, ticket_id, phone, bread_id, qty):
    """1인당 한도: 같은 전화번호로 오늘 이미 예약한 수량(취소·품절 제외)까지 합산해서 확인 (현장·모바일 공통)"""
    cur.execute("SELECT name, per_person_limit FROM breads WHERE id = %s", (bread_id,))
    row = cur.fetchone()
    if row is None or row[1] <= 0:
        return
    bread_name, limit = row
    cur.execute("""SELECT COALESCE(SUM(r.qty), 0) FROM reservations r JOIN tickets t ON t.id = r.ticket_id
                   WHERE t.day_id = %s AND t.id <> %s AND t.phone = %s
                     AND t.status <> '취소' AND NOT r.canceled AND r.bread_id = %s""",
                (day_id, ticket_id, phone, bread_id))
    already = cur.fetchone()[0]
    if already + qty > limit:
        raise ValueError(f"{bread_name}은(는) 1인당 {limit}개까지 구매할 수 있습니다 (이 전화번호로 오늘 이미 {already}개 예약)")


def take_stock(cur, channel, bread_id, qty, started_at):
    """재고 차감 (빵 행을 잠가서 동시 요청을 한 건씩 처리). 품절 처리한 모바일 품목 수를 돌려준다.
    모바일: 남은 수량 + 운영자가 정한 모바일 수량 안에서만
    현장: 부족하면 [접수 시작] 이후 들어온 모바일 예약(최근 것부터)을 해당 품목만 품절 처리하고 재고를 가져옴"""
    cur.execute("SELECT remaining, on_sale, mobile_limit, mobile_used FROM breads WHERE id = %s FOR UPDATE", (bread_id,))
    row = cur.fetchone()
    if row is None or not row[1]:
        raise ValueError("판매 중인 빵이 아닙니다")
    remaining, _, mobile_limit, mobile_used = row

    if channel == "모바일":
        if remaining < qty or mobile_used + qty > mobile_limit:
            raise ValueError("모바일 예약 수량이 마감되었거나 품절입니다 (현장 구매 가능)")
        cur.execute("UPDATE breads SET remaining = remaining - %s, mobile_used = mobile_used + %s WHERE id = %s",
                    (qty, qty, bread_id))
        return 0

    canceled = 0
    if remaining < qty:
        cur.execute("""SELECT r.id, r.qty FROM reservations r JOIN tickets t ON t.id = r.ticket_id
                       WHERE r.bread_id = %s AND NOT r.canceled AND t.channel = '모바일'
                         AND t.status IN ('대기', '호출') AND t.created_at > COALESCE(%s::timestamptz, now())
                       ORDER BY t.created_at DESC""", (bread_id, started_at))
        for res_id, res_qty in cur.fetchall():
            if remaining >= qty:
                break
            cur.execute("UPDATE reservations SET canceled = true WHERE id = %s", (res_id,))
            cur.execute("""UPDATE breads SET remaining = remaining + %s, mobile_used = GREATEST(mobile_used - %s, 0)
                           WHERE id = %s""", (res_qty, res_qty, bread_id))
            remaining += res_qty
            canceled += 1
        if remaining < qty:
            raise ValueError("품절이거나 남은 수량보다 많이 접수했습니다")
    cur.execute("UPDATE breads SET remaining = remaining - %s WHERE id = %s", (qty, bread_id))
    return canceled


# ---------- 대기·예약 ----------

@app.post("/api/tickets")
def create_ticket():
    data = request.get_json() or {}
    channel = data.get("channel")
    name = (data.get("name") or "").strip()
    phone = re.sub(r"\D", "", data.get("phone") or "")   # 010-1234-5678 -> 01012345678 (숫자만)
    started_at = data.get("started_at") if channel == "현장" else None
    try:
        items = [(int(i["bread_id"]), int(i["qty"])) for i in data.get("items", []) if int(i.get("qty") or 0) > 0]
    except (KeyError, ValueError, TypeError):
        return jsonify(error="예약 정보가 올바르지 않습니다"), 400
    if channel not in ("현장", "모바일") or not items:
        return jsonify(error="예약할 빵과 개수를 1개 이상 선택하세요"), 400
    if not name or not re.fullmatch(r"01\d{8,9}", phone):
        return jsonify(error="이름과 휴대폰 번호(예: 010-1234-5678)를 정확히 입력하세요"), 400
    phone4 = phone[-4:]
    day = open_day()
    if day is None:
        return jsonify(error="지금은 영업 중이 아닙니다"), 409
    if channel == "모바일" and not day["mobile_ready"]:
        return jsonify(error=f"모바일 예약은 {day['mobile_open']}부터 가능합니다 (오픈 후 20분은 현장 손님 우선)"), 409
    expire_unpaid()

    conn = connect()
    try:
        with conn:
            with conn.cursor() as cur:
                # 같은 날 대기 등록을 한 건씩 처리 -> 번호 중복·1인당 한도 동시 우회 방지
                cur.execute("SELECT id FROM business_days WHERE id = %s FOR UPDATE", (day["id"],))
                cur.execute("SELECT COALESCE(MAX(day_no), 0) + 1 FROM tickets WHERE day_id = %s", (day["id"],))
                day_no = cur.fetchone()[0]
                # token: 예약한 휴대폰만 가지는 무작위 값 -> 이 값이 있어야 내 예약 확인·결제 가능
                cur.execute("""INSERT INTO tickets (channel, day_id, day_no, name, phone4, phone, pay_deadline, token)
                               VALUES (%s, %s, %s, %s, %s, %s,
                                       CASE WHEN %s THEN now() + make_interval(mins => %s) END,
                                       md5(random()::text || clock_timestamp()::text))
                               RETURNING id, to_char(pay_deadline AT TIME ZONE 'Asia/Seoul', 'HH24:MI'), token""",
                            (channel, day["id"], day_no, name, phone4, phone, channel == "모바일", PAY_MINUTES))
                ticket_id, deadline, token = cur.fetchone()
                canceled = 0
                for bread_id, qty in items:
                    check_person_limit(cur, day["id"], ticket_id, phone, bread_id, qty)
                    canceled += take_stock(cur, channel, bread_id, qty, started_at)
                    cur.execute("INSERT INTO reservations (ticket_id, bread_id, qty) VALUES (%s, %s, %s)",
                                (ticket_id, bread_id, qty))
                if canceled:
                    cur.execute("""UPDATE tickets t SET status = '취소'
                                   WHERE t.day_id = %s AND t.channel = '모바일' AND t.status IN ('대기', '호출')
                                     AND NOT EXISTS (SELECT 1 FROM reservations r
                                                     WHERE r.ticket_id = t.id AND NOT r.canceled)""", (day["id"],))
        return jsonify(id=ticket_id, ticket_no=day_no, deadline=deadline, token=token, canceled=canceled), 201
    except ValueError as e:
        return jsonify(error=str(e)), 409
    finally:
        conn.close()


# 직원 화면용 대기열 (오늘 전체)
@app.get("/api/tickets")
def list_tickets():
    expire_unpaid()
    day = open_day()
    if day is None:
        return jsonify([])
    return jsonify(query(QUEUE_SQL, (day["id"],)))


# 호출 현황판: 번호만 공개 (이름·품목 없음) -> 현장 손님도 자기 차례 확인
@app.get("/api/board")
def board():
    expire_unpaid()
    day = open_day()
    if day is None:
        return jsonify(called=[], waiting=[])
    rows = query("""SELECT day_no, status FROM tickets
                    WHERE day_id = %s AND status IN ('대기', '호출') ORDER BY day_no""", (day["id"],))
    return jsonify(called=[r["day_no"] for r in rows if r["status"] == "호출"],
                   waiting=[r["day_no"] for r in rows if r["status"] == "대기"])


def ahead_of(t):
    """내 앞에 남은 대기 인원"""
    if t["status"] not in ("대기", "호출"):
        return 0
    return query("""SELECT COUNT(*) AS n FROM tickets
                    WHERE day_id = %s AND day_no < %s AND status IN ('대기', '호출')""",
                 (t["day_id"], t["day_no"]), one=True)["n"]


# 내 예약: 예약 번호(id) + 토큰이 둘 다 맞아야만 보여줌. 승인번호도 이 경우에만 돌려줌
@app.get("/api/tickets/<int:tid>/mine")
def my_ticket(tid):
    expire_unpaid()
    token = request.args.get("token", "")
    t = query(ticket_sql("t.id = %s AND t.token = %s"), (tid, token), one=True)
    if t is None:
        return jsonify(error="예약 정보를 찾을 수 없습니다"), 404
    approval = query("SELECT approval_no FROM tickets WHERE id = %s", (tid,), one=True)["approval_no"]
    return jsonify(dict(t, ahead=ahead_of(t), approval_no=approval))


# 모의 결제: 토큰이 맞을 때만 결제하고 승인번호를 만들어 DB에 저장
@app.post("/api/tickets/<int:tid>/pay")
def pay_ticket(tid):
    expire_unpaid()
    token = (request.get_json() or {}).get("token", "")
    t = query("""UPDATE tickets SET paid = true,
                        approval_no = lpad((floor(random() * 100000000))::bigint::text, 8, '0')
                 WHERE id = %s AND token = %s AND channel = '모바일' AND paid = false AND status IN ('대기', '호출')
                 RETURNING id, day_no, approval_no""", (tid, token), one=True)
    if t is None:
        return jsonify(error="결제할 수 없습니다 (이미 결제했거나 취소된 예약)"), 409
    return jsonify(t)


BEFORE = {"호출": "대기", "수령완료": "호출"}

# 상태 변경. 결제한 모바일 손님의 수령 완료는 승인번호가 DB 기록과 일치해야만 처리
@app.patch("/api/tickets/<int:tid>")
def change_status(tid):
    data = request.get_json() or {}
    status = data.get("status")
    code = (data.get("code") or "").strip()
    if status not in BEFORE:
        return jsonify(error="상태는 호출 또는 수령완료만 가능합니다"), 400
    if status == "수령완료":
        t = query("SELECT approval_no FROM tickets WHERE id = %s", (tid,), one=True)
        if t and t["approval_no"] and t["approval_no"] != code:
            return jsonify(error="승인번호가 일치하지 않습니다. 손님의 결제 완료 화면을 다시 확인하세요"), 403
    t = query("""UPDATE tickets SET status = %s, paid = CASE WHEN %s = '수령완료' THEN true ELSE paid END
                 WHERE id = %s AND status = %s RETURNING id, status""",
              (status, status, tid, BEFORE[status]), one=True)
    if t is None:
        return jsonify(error="순서대로만 바꿀 수 있습니다 (대기 -> 호출 -> 수령완료)"), 409
    return jsonify(t)


if __name__ == "__main__":
    query(SCHEMA)
    app.run(host="0.0.0.0", port=5000)