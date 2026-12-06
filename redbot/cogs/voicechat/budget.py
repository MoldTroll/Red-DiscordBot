"""같은 호스트의 Red 인스턴스가 사용하는 월간 Responses API 원장."""

import errno
import json
import os
import re
import sqlite3
import stat
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from uuid import uuid4


class BudgetError(ValueError):
    """공유 예산 설정이나 새 요청을 거부한 이유를 운영자에게 알린다."""


_RESTORE = "기존 공유 예산 원장을 확인할 수 없습니다. 운영 가이드에 따라 원래 DB를 복원하세요."
_NOT_STARTED = "이 그룹은 초기화되지 않았습니다. 봇 오너가 VoiceChat을 로드해야 합니다."
_FINALIZE_TIMEOUT = 0.25
# OpenAI 표준 요금(마이크로달러). 검색은 호출당, 모델은 백만 토큰당이다.
_WEB_SEARCH_FEE = 10_000
_SOL_LOOKUP_RATES = (2_000_000, 100_000, 10_000_000)


def is_busy(error):
    code = getattr(error, "sqlite_errorcode", None)
    return (
        isinstance(error, sqlite3.OperationalError)
        and code is not None
        and (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    )


def _valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value) is not None


def utc_month():
    return datetime.now(timezone.utc).strftime("%Y-%m")


def budget_directory(config_dir: Path) -> Path:
    # Linux 서비스 계정들은 같은 Red 설정 디렉터리를 읽을 수 있다.
    suffix = f"-{os.geteuid()}" if hasattr(os, "geteuid") else ""
    return Path(config_dir) / f"voicechat-budget{suffix}"


def validate_group(group):
    if not isinstance(group, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", group):
        raise BudgetError("예산 그룹에는 영문, 숫자, 밑줄, 하이픈을 1~64자 사용하세요.")
    return group


def valid_model(model):
    return (
        isinstance(model, str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", model) is not None
        and not model.lower().startswith("sk-")
    )


def _count(value, maximum):
    return type(value) is int and 0 <= value <= maximum


def _usage(model, inputs, outputs, cached, standard, writes, web_calls=None):
    if web_calls is not None and not _count(web_calls, 2**31 - 1):
        raise BudgetError("검색 도구 호출 횟수를 확인하세요.")
    search = () if web_calls is None else (web_calls,)
    model = model if valid_model(model) else None
    standard = standard if type(standard) is bool else None
    if not all(_count(n, 2**31 - 1) for n in (inputs, outputs)) or (
        cached is not None and not _count(cached, inputs)
    ):
        return (model, None, None, None, standard, None, *search)
    if (
        isinstance(writes, (tuple, list))
        and len(writes) == 2
        and all(_count(n, inputs) for n in writes)
        and sum(writes) + (cached or 0) <= inputs
    ):
        writes = tuple(writes)
    else:
        writes = None
    return (model, inputs, outputs, cached, standard, writes, *search)


def _usage_bytes(usage):
    return json.dumps(usage, separators=(",", ":")).encode("ascii")


def _money(value, maximum):
    # 문자열에서 정수 마이크로달러로 변환해 부동소수점 오차와 지수 표기를 피한다.
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,6})?", value):
        raise BudgetError("달러 금액은 음이 아닌 수로 소수점 아래 여섯 자리까지 입력하세요.")
    micros = int(Decimal(value) * 1_000_000)
    if micros > maximum * 1_000_000:
        raise BudgetError("달러 금액이 지원 범위를 초과했습니다.")
    return micros


def _usd(value):
    return format(Decimal(value).scaleb(-6), "f").rstrip("0").rstrip(".") or "0"


def validate_request_limit(requests):
    if isinstance(requests, str):
        if requests.lower() == "off":
            return None
        if re.fullmatch(r"[0-9]{1,5}", requests):
            requests = int(requests)
    if not _count(requests, 20_000):
        raise BudgetError("월 요청 한도는 0~20000회 또는 off(무제한)로 지정하세요.")
    return requests


def dollar_limit_micros(usd):
    return None if usd is None else _money(usd, 1_000_000_000)


_ANY_LIMIT = object()
# 기존 원장의 NOT NULL 열을 유지한다. 구버전 봇은 이 값에서 새 요청을 차단한다.
_UNLIMITED_REQUESTS = -1


_PAID_WRITES = frozenset(
    "gpt-6.2-astra gpt-6.2-sol gpt-6-astra gpt-6.1-sol gpt-6.1-terra gpt-6-luna gpt-6-sol "
    "gpt-5.6-sol gpt-5.6-terra gpt-5.6-luna".split()
)
_ORDINARY_WRITES = frozenset(
    "gpt-5.5 gpt-5.5-pro gpt-5.4 gpt-5.4-pro gpt-5.4-mini gpt-5.4-nano gpt-5.2 gpt-5.2-pro "
    "gpt-5.1 gpt-5 gpt-5-mini gpt-5-nano gpt-5-pro gpt-4.1 gpt-4.1-mini gpt-4o gpt-4o-mini "
    "o3-pro o3".split()
)


def paid_cache_writes(model):
    # 표준 요금표에서 확인한 텍스트 모델과 해당 모델의 날짜별 스냅샷만 정산한다.
    base = re.sub(r"-[0-9]{4}-[0-9]{2}-[0-9]{2}$", "", model or "")
    if base in _PAID_WRITES:
        return True
    if base in _ORDINARY_WRITES:
        return False
    return None


def _cost(rates, input_tokens, output_tokens, cached_tokens, writes=(0, 0)):
    regular, cached, output = rates
    short, long = writes
    # 캐시 쓰기는 일반 입력에 포함돼 있다. 총 단가 1.25배·2.5배가 되도록 차액만 더한다.
    quarters = (
        4
        * (
            (input_tokens - cached_tokens) * regular
            + cached_tokens * cached
            + output_tokens * output
        )
        + (short + 6 * long) * regular
    )
    return (quarters + 3_999_999) // 4_000_000


def _bound(rates, input_tokens, output_tokens, paid_writes):
    return max(
        _cost(rates, input_tokens, output_tokens, input_tokens),
        _cost(rates, input_tokens, output_tokens, 0, (0, input_tokens if paid_writes else 0)),
    )


_SCHEMA = """
CREATE TABLE identity (singleton INTEGER PRIMARY KEY CHECK(singleton=1), generation TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS groups (
    name TEXT PRIMARY KEY, request_limit INTEGER NOT NULL DEFAULT 300,
    limit_source TEXT NOT NULL DEFAULT 'default', dollar_limit INTEGER,
    latest_month TEXT NOT NULL DEFAULT '', started INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE migrations (id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS live (
    run TEXT PRIMARY KEY, grp TEXT NOT NULL, instance TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS prices (
    revision INTEGER PRIMARY KEY, grp TEXT NOT NULL, model TEXT NOT NULL,
    input INTEGER NOT NULL, cached INTEGER NOT NULL, output INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS model_price ON prices(grp, model, revision);
CREATE TABLE IF NOT EXISTS calls (
    ticket TEXT PRIMARY KEY, grp TEXT NOT NULL, month TEXT NOT NULL, instance TEXT NOT NULL,
    run TEXT, requested_model TEXT, model TEXT, requests INTEGER NOT NULL DEFAULT 1,
    state TEXT NOT NULL, revision INTEGER, input INTEGER, output INTEGER, cached INTEGER,
    cost INTEGER, hold INTEGER, max_input INTEGER, max_output INTEGER
);
CREATE INDEX IF NOT EXISTS monthly_calls ON calls(grp, month);
CREATE INDEX IF NOT EXISTS pending_calls ON calls(run) WHERE state = 'pending';
"""


class _PresenceLock:
    """프로세스 종료 시 운영체제가 해제하는 실행별 파일 잠금."""

    def __init__(self, path):
        self.file = path.open("a+b")

    def acquire(self):
        try:
            if os.name == "nt":
                import msvcrt

                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            return False
        return True

    def close(self):
        self.file.close()


class BudgetLedger:
    def __init__(
        self, directory: Path, group="default", *, expected_generation=None, require_started=False
    ):
        self.group = validate_group(group)
        self.directory = Path(directory)
        self.path = self.directory / "usage.sqlite3"
        allow_create = expected_generation is None and not require_started
        if expected_generation is not None and not _valid_id(expected_generation):
            raise BudgetError(_RESTORE)
        if allow_create:
            try:
                self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            except PermissionError as exc:
                raise BudgetError(
                    "Red 설정 경로 아래에 운영 가이드의 예산 디렉터리를 서비스 계정 소유와 0700 권한으로 미리 생성하세요."
                ) from exc
        elif not self.path.is_file():
            raise BudgetError(_NOT_STARTED if require_started else _RESTORE)
        self._admin_file = self.path.stat() if require_started else None
        if os.name == "posix":
            details = self.directory.lstat()
            if (
                not stat.S_ISDIR(details.st_mode)
                or details.st_uid != os.geteuid()
                or details.st_mode & 0o077
            ):
                raise BudgetError("예산 디렉터리는 실행 계정만 접근할 수 있어야 합니다.")
        self._run = None
        self._presence = None
        self._settlement_lock = Lock()
        mode = "rwc" if allow_create else "rw"
        with closing(self._connect(mode)) as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                if (
                    allow_create
                    and not db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
                ):
                    # 최초 두 실행의 세대 발급과 스키마 게시도 같은 쓰기 트랜잭션으로 묶는다.
                    for statement in _SCHEMA.strip().rstrip(";").split(";"):
                        db.execute(statement)
                    db.execute("INSERT INTO identity VALUES (1, ?)", (uuid4().hex,))
                self.generation = self._read_generation(db)
                if expected_generation is not None and self.generation != expected_generation:
                    raise BudgetError(_RESTORE)
                self._check_started(db)
                # 이전 버전도 명시한 열에만 INSERT하므로 기존 호출은 검색료 0으로 유지된다.
                if not any(col[1] == "web_fee" for col in db.execute("PRAGMA table_info(calls)")):
                    db.execute("ALTER TABLE calls ADD COLUMN web_fee INTEGER NOT NULL DEFAULT 0")
                if allow_create:
                    db.execute("INSERT OR IGNORE INTO groups(name) VALUES (?)", (self.group,))

    def _check_started(self, db):
        if self._admin_file is None:
            return
        # 같은 세대의 백업으로 파일 자체를 교체해도 진행 중인 CLI는 변경을 중단한다.
        if not os.path.samestat(self._admin_file, self.path.stat()):
            raise BudgetError(_RESTORE)
        started = db.execute(
            "SELECT 1 FROM groups WHERE name=? AND started=1", (self.group,)
        ).fetchone()
        if started is None:
            raise BudgetError(_NOT_STARTED)

    def _connect(self, mode, timeout=10):
        return sqlite3.connect(
            self.path.resolve().as_uri() + f"?mode={mode}", uri=True, timeout=timeout
        )

    @staticmethod
    def _read_generation(db):
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='identity'"
        ).fetchone():
            row = db.execute("SELECT generation FROM identity WHERE singleton=1").fetchone()
            if row and _valid_id(row[0]):
                return row[0]
        raise BudgetError(_RESTORE)

    @contextmanager
    def _write(self, *, timeout=10):
        # 로드 후 원장이 삭제되거나 다른 파일로 교체되어도 빈 원장을 만들지 않는다.
        with closing(self._connect("rw", timeout=timeout)) as db:
            db.row_factory = sqlite3.Row
            with db:
                db.execute("BEGIN IMMEDIATE")
                if self._read_generation(db) != self.generation:
                    raise BudgetError(_RESTORE)
                self._check_started(db)
                receipts = self._recover_settlements(db)
                yield db
            # 롤백한 거래는 표식을 남긴다. 커밋 뒤에 중단되더라도 완료된 예약은 다시 정산되지 않는다.
            for receipt in receipts:
                try:
                    receipt.unlink(missing_ok=True)
                except OSError:
                    # 이미 커밋한 예약은 호출자에게 돌려주고, 파일 삭제는 다음 거래에서 재시도한다.
                    pass

    def _save_settlement(self, ticket, usage):
        # 검색 횟수가 미확인인 표식도 이전 버전이 검색료를 빼고 정산하지 않도록 구분한다.
        receipt = self.directory / f"{self.generation}.{self.group}.{self._run}.{ticket}.v2.usage"
        # 실행 ID마다 작성자가 하나다. 같은 실행에서 재시도해도 처음 게시한 결과를 유지한다.
        with self._settlement_lock:
            if receipt.exists():
                return
            temporary = NamedTemporaryFile(dir=self.directory, suffix=".tmp", delete=False)
            try:
                with temporary:
                    temporary.write(_usage_bytes(usage))
                    temporary.flush()
                    os.fsync(temporary.fileno())
                os.replace(temporary.name, receipt)
                if os.name == "posix":
                    directory_fd = os.open(self.directory, os.O_RDONLY)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
            finally:
                Path(temporary.name).unlink(missing_ok=True)

    def _recover_settlements(self, db):
        receipts = []
        prefix = f"{self.generation}.{self.group}."
        for path in self.directory.glob(prefix + "*.usage"):
            ids = path.stem.removeprefix(prefix).split(".")
            v2 = len(ids) == 3 and ids[-1] == "v2"
            if v2:
                ids.pop()
            if len(ids) != 2 or not all(_valid_id(v) for v in ids):
                continue
            run, ticket = ids
            row = self._pending_call(db, ticket, run)
            if row is None:
                receipts.append(path)
                continue
            try:
                flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
                with os.fdopen(os.open(path, flags | getattr(os, "O_BINARY", 0)), "rb") as stream:
                    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                        raise BudgetError("보류된 예산 정산 표식은 일반 파일이어야 합니다.")
                    data = stream.read(513)
            except FileNotFoundError:
                continue
            try:
                if len(data) > 512:
                    raise ValueError
                fields = json.loads(data)
                if not isinstance(fields, list) or len(fields) not in ((6, 7) if v2 else (6,)):
                    raise ValueError
                usage = _usage(*fields)
                if _usage_bytes(usage) != data:
                    raise ValueError
            except (ValueError, RecursionError):
                raise BudgetError("보류된 예산 정산 표식을 확인하세요.") from None
            self._finish(db, row, *usage)
            receipts.append(path)
        return receipts

    def _lock_path(self, run):
        return self.directory / f"live-{run}.lock"

    @staticmethod
    def _end_run(db, run):
        # 전송 표식 전에는 반환하고, 전송 가능 상태까지 간 호출만 보류한다.
        db.execute("DELETE FROM calls WHERE run=? AND state='reserved'", (run,))
        db.execute("UPDATE calls SET state='interrupted' WHERE run=? AND state='pending'", (run,))
        db.execute("DELETE FROM live WHERE run=?", (run,))

    def _recover_releases(self, db):
        # SQLite가 잠겼을 때 확인한 미전송은 다른 인스턴스도 다음 거래에서 회수한다.
        for path in self.directory.glob(f"{self.generation}-*.refund"):
            parts = path.stem.split("-")
            if len(parts) != 3 or not all(_valid_id(v) for v in parts):
                continue
            _, run, ticket = parts
            removed = db.execute(
                "DELETE FROM calls WHERE ticket=? AND run=? AND state IN ('reserved','pending','interrupted')",
                (ticket, run),
            )
            # 이 거래의 후속 작업이 실패해도 반환 표식은 다음 거래까지 보존한다.
            if not removed.rowcount:
                path.unlink(missing_ok=True)

    def _reap(self, db):
        self._recover_releases(db)
        for (run,) in db.execute("SELECT run FROM live WHERE grp=?", (self.group,)).fetchall():
            if run == self._run and self._presence is not None:
                continue
            path = self._lock_path(run)
            with closing(_PresenceLock(path)) as probe:
                if not probe.acquire():
                    continue
                self._end_run(db, run)
            path.unlink(missing_ok=True)

    @staticmethod
    def _check_instance(instance):
        if not isinstance(instance, str) or not instance.strip():
            raise BudgetError("Red 인스턴스 이름을 확인하세요.")

    def prepare_migration(self, instance: str, legacy: dict, *, migration_id: str):
        """Red 설정에 저장한 이관 ID와 이전 사용량을 한 트랜잭션으로 기록한다."""
        self._check_instance(instance)
        if not _valid_id(migration_id):
            raise BudgetError("이전 사용량 이관 ID를 확인하세요.")
        with self._write() as db:
            return self._migrate(db, instance, legacy, migration_id)

    def start(self, instance: str, legacy: dict, *, migration_id=None):
        self._check_instance(instance)
        run = uuid4().hex
        path = self._lock_path(run)
        presence = None
        try:
            with self._write() as db:
                if self._presence is not None:
                    raise BudgetError("이 원장의 실행이 이미 등록되었습니다.")
                if migration_id is None:
                    self._migrate(db, instance, legacy, uuid4().hex)
                elif (
                    not _valid_id(migration_id)
                    or not db.execute(
                        "SELECT 1 FROM migrations WHERE id=?", (migration_id,)
                    ).fetchone()
                ):
                    raise BudgetError(_RESTORE)
                self._reap(db)
                presence = _PresenceLock(path)
                if not presence.acquire():
                    raise BudgetError("예산 실행 잠금을 획득할 수 없습니다.")
                db.execute("INSERT OR IGNORE INTO groups(name) VALUES (?)", (self.group,))
                db.execute("INSERT INTO live VALUES (?,?,?)", (run, self.group, instance))
                db.execute("UPDATE groups SET started=1 WHERE name=?", (self.group,))
        except BaseException:
            if presence is not None:
                presence.close()
                path.unlink(missing_ok=True)
            raise
        self._run, self._presence = run, presence

    def _migrate(self, db, instance, legacy, migration_id):
        if not db.execute("INSERT OR IGNORE INTO migrations VALUES (?)", (migration_id,)).rowcount:
            return migration_id
        month, used, limit = legacy.get("month"), legacy.get("used"), legacy.get("limit")
        if (
            not _count(limit, 20_000)
            or not _count(used, 20_000)
            or not isinstance(month, str)
            or (month and not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", month))
            or (not month and used)
        ):
            raise BudgetError("이전 월 사용량 설정을 확인하세요.")
        # 첫 실행의 상한만 가져온다. 이후 참여하는 인스턴스는 사용량만 보탠다.
        db.execute("INSERT OR IGNORE INTO groups(name) VALUES (?)", (self.group,))
        db.execute(
            """UPDATE groups SET request_limit=?,limit_source='legacy'
               WHERE name=? AND limit_source='default' AND started=0""",
            (limit, self.group),
        )
        db.execute(
            "UPDATE groups SET latest_month=MAX(latest_month, ?) WHERE name=?", (month, self.group)
        )
        if used:
            db.execute(
                """INSERT INTO calls(ticket,grp,month,instance,requests,state)
                   VALUES (?,?,?,?,?,'legacy')""",
                (uuid4().hex, self.group, month, instance, used),
            )
        return migration_id

    def close(self):
        if self._presence is None:
            return
        unregistered = False
        try:
            with self._write(timeout=_FINALIZE_TIMEOUT) as db:
                self._recover_releases(db)
                self._end_run(db, self._run)
            unregistered = True
        except sqlite3.OperationalError as exc:
            # 쓰기 경합 중에도 종료한다. 다음 시작·조회가 실행 잠금으로 남은 예약을 회수한다.
            if not is_busy(exc):
                raise
        finally:
            self._presence.close()
            self._presence = None
            # 행이 남았다면 그 행을 회수한 프로세스만 잠금 파일을 지운다.
            if unregistered:
                self._lock_path(self._run).unlink(missing_ok=True)

    def _check_limit(self, db, field, expected):
        # 다른 인스턴스나 CLI의 변경을 덮어쓰지 않도록 같은 쓰기 트랜잭션에서 비교한다.
        row = db.execute(
            "SELECT request_limit,dollar_limit FROM groups WHERE name=?", (self.group,)
        ).fetchone()
        if not row or row[field] != expected:
            raise BudgetError("공유 예산 한도가 먼저 바뀌었습니다. 현재 한도를 확인하고 다시 요청하세요.")

    def set_limit(self, requests, *, expected=_ANY_LIMIT):
        limit = validate_request_limit(requests)
        with self._write() as db:
            if expected is not _ANY_LIMIT:
                self._check_limit(
                    db, "request_limit", _UNLIMITED_REQUESTS if expected is None else expected
                )
            db.execute(
                "UPDATE groups SET request_limit=?,limit_source='owner' WHERE name=?",
                (_UNLIMITED_REQUESTS if limit is None else limit, self.group),
            )

    def set_dollar_limit(self, usd, *, expected=_ANY_LIMIT):
        amount = dollar_limit_micros(usd)
        with self._write() as db:
            if expected is not _ANY_LIMIT:
                self._check_limit(db, "dollar_limit", dollar_limit_micros(expected))
            db.execute("UPDATE groups SET dollar_limit=? WHERE name=?", (amount, self.group))

    def set_price(self, model, input_usd, cached_usd, output_usd):
        if not valid_model(model):
            raise BudgetError("유효한 모델 식별자를 입력하세요.")
        rates = [_money(v, 10_000) for v in (input_usd, cached_usd, output_usd)]
        with self._write() as db:
            db.execute(
                "INSERT INTO prices(grp,model,input,cached,output) VALUES (?,?,?,?,?)",
                (self.group, model, *rates),
            )

    def _rates(self, db, revision):
        rows = db.execute(
            """SELECT model,input,cached,output FROM prices
               WHERE grp=? AND revision<=? ORDER BY revision""",
            (self.group, revision),
        )
        return {r["model"]: (r["input"], r["cached"], r["output"]) for r in rows}

    @staticmethod
    def _snapshot(model, requested):
        return model.startswith(requested + "-") and re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}", model[len(requested) + 1 :]
        )

    def reserve(self, model, max_input_tokens, max_output_tokens, web=False, lookup=False):
        if type(web) is not bool or type(lookup) is not bool:
            raise BudgetError("검색·조회 예약 설정을 확인하세요.")
        if not valid_model(model) or not all(
            _count(v, 2**31 - 1) for v in (max_input_tokens, max_output_tokens)
        ):
            raise BudgetError("모델 또는 토큰 예약량을 확인하세요.")
        with self._write() as db:
            instance = db.execute("SELECT instance FROM live WHERE run=?", (self._run,)).fetchone()
            if self._presence is None or not instance:
                raise BudgetError("예산 원장에 등록된 실행이 없습니다.")
            self._reap(db)
            month = utc_month()
            group = db.execute("SELECT * FROM groups WHERE name=?", (self.group,)).fetchone()
            if month < group["latest_month"]:
                raise BudgetError("UTC 월이 마지막으로 기록한 월보다 이릅니다.")
            request_limit = group["request_limit"]
            limit = group["dollar_limit"]
            if request_limit != _UNLIMITED_REQUESTS or limit is not None:
                totals = db.execute(
                    """SELECT COALESCE(SUM(requests),0), COALESCE(SUM(cost),0)+COALESCE(SUM(hold),0),
                       SUM(CASE WHEN cost IS NULL AND hold IS NULL THEN 1 ELSE 0 END)
                       FROM calls WHERE grp=? AND month=?""",
                    (self.group, month),
                ).fetchone()
                if request_limit != _UNLIMITED_REQUESTS and totals[0] >= request_limit:
                    raise BudgetError("이번 UTC 월의 공유 GPT 요청 한도에 도달했습니다.")
            if lookup and model == "gpt-6.2-sol":
                # 오너가 등록한 단가와 이전 요청의 요금 버전은 그대로 둔다.
                db.execute(
                    """INSERT INTO prices(grp,model,input,cached,output)
                       SELECT ?,?,?,?,? WHERE NOT EXISTS
                       (SELECT 1 FROM prices WHERE grp=? AND model=?)""",
                    (self.group, model, *_SOL_LOOKUP_RATES, self.group, model),
                )
            revision = db.execute(
                "SELECT COALESCE(MAX(revision),0) FROM prices WHERE grp=?", (self.group,)
            ).fetchone()[0]
            prices = self._rates(db, revision)
            web_fee = _WEB_SEARCH_FEE if web else 0
            hold = None
            paid_writes = paid_cache_writes(model)
            if model in prices and paid_writes is not None:
                # 별도 단가가 있는 날짜별 모델이 응답할 경우까지 예약한다.
                hold = web_fee + max(
                    _bound(rates, max_input_tokens, max_output_tokens, paid_writes)
                    for name, rates in prices.items()
                    if name == model or self._snapshot(name, model)
                )
            if limit is not None:
                if paid_writes is None:
                    raise BudgetError("이 모델의 표준 캐시 쓰기 과금 방식을 확인할 수 없어 달러 예산으로 예약할 수 없습니다.")
                if totals[2]:
                    raise BudgetError(
                        "이번 달에 금액을 산정할 수 없는 요청이 있습니다. 다음 UTC 월의 단가를 "
                        "준비하거나 voicechat usd off로 달러 상한을 해제하세요."
                    )
                if hold is None:
                    raise BudgetError("이 모델의 백만 토큰당 입력·캐시·출력 단가를 먼저 설정하세요.")
                if totals[1] >= limit or totals[1] + hold > limit:
                    raise BudgetError("이번 UTC 월의 공유 달러 예산으로 요청을 예약할 수 없습니다.")
            ticket = uuid4().hex
            db.execute(
                """INSERT INTO calls(ticket,grp,month,instance,run,requested_model,state,revision,hold,
                                     max_input,max_output,web_fee)
                   VALUES (?,?,?,?,?,?,'reserved',?,?,?,?,?)""",
                (
                    ticket,
                    self.group,
                    month,
                    instance[0],
                    self._run,
                    model,
                    revision,
                    hold,
                    max_input_tokens,
                    max_output_tokens,
                    web_fee,
                ),
            )
            db.execute("UPDATE groups SET latest_month=? WHERE name=?", (month, self.group))
            return ticket

    def dispatch(self, ticket, month):
        """허가를 받은 호출에 이번 UTC 월의 전송 표식을 남긴다."""
        with self._write(timeout=_FINALIZE_TIMEOUT) as db:
            row = db.execute(
                "SELECT month FROM calls WHERE ticket=? AND run=? AND state IN ('reserved','pending')",
                (ticket, self._run),
            ).fetchone()
            if row is None or self._presence is None:
                raise BudgetError("유효한 요청 예약이 없습니다.")
            if row[0] != month or month != utc_month():
                return False
            db.execute("UPDATE calls SET state='pending' WHERE ticket=?", (ticket,))
            return True

    def release(self, ticket):
        """전송하지 않은 요청의 예약만 반환한다."""
        if not _valid_id(ticket) or not _valid_id(self._run):
            raise BudgetError("유효한 요청 예약이 없습니다.")
        flag = self.directory / f"{self.generation}-{self._run}-{ticket}.refund"
        try:
            with self._write(timeout=_FINALIZE_TIMEOUT) as db:
                db.execute(
                    "DELETE FROM calls WHERE ticket=? AND run=? AND state IN ('reserved','pending','interrupted')",
                    (ticket, self._run),
                )
        except sqlite3.OperationalError as exc:
            if is_busy(exc):
                flag.touch()
            raise
        flag.unlink(missing_ok=True)

    def finish(
        self,
        ticket,
        model=None,
        input_tokens=None,
        output_tokens=None,
        cached_tokens=None,
        standard_tier=None,
        writes=None,
        web_calls=None,
    ):
        if not _valid_id(ticket) or not _valid_id(self._run):
            raise BudgetError("유효한 요청 예약이 없습니다.")
        usage = _usage(
            model, input_tokens, output_tokens, cached_tokens, standard_tier, writes, web_calls
        )
        try:
            with self._write(timeout=_FINALIZE_TIMEOUT) as db:
                row = self._pending_call(db, ticket, self._run)
                if row is not None:
                    self._finish(db, row, *usage)
        except sqlite3.OperationalError as exc:
            if is_busy(exc):
                self._save_settlement(ticket, usage)
            raise

    def _pending_call(self, db, ticket, run):
        return db.execute(
            "SELECT * FROM calls WHERE ticket=? AND run=? AND grp=? AND state IN ('pending','interrupted')",
            (ticket, run, self.group),
        ).fetchone()

    def _finish(
        self,
        db,
        row,
        actual,
        input_tokens,
        output_tokens,
        cached_tokens,
        standard_tier,
        writes,
        web_calls=None,
    ):
        counts = input_tokens is not None
        web_fee = row["web_fee"]
        cost = None
        hold = row["hold"] - web_fee if row["hold"] is not None else None
        prices = self._rates(db, row["revision"])
        requested = row["requested_model"]
        rates = prices.get(actual)
        if actual and self._snapshot(actual, requested) and rates is None:
            rates = prices.get(requested)
        paid_writes = paid_cache_writes(actual)
        if standard_tier is not None and (rates is None or paid_writes is None):
            hold = None
        elif standard_tier is False or (counts and standard_tier is not True):
            hold = None
        elif rates and not counts:
            hold = _bound(rates, row["max_input"], row["max_output"], paid_writes)
        elif counts and rates:
            if paid_writes is False and writes != (0, 0):
                hold = None
            elif not (
                isinstance(writes, tuple)
                and len(writes) == 2
                and all(_count(n, input_tokens) for n in writes)
                and sum(writes) + (cached_tokens or 0) <= input_tokens
            ) or (cached_tokens is None and rates[0] != rates[1] and input_tokens):
                hold = _bound(rates, input_tokens, output_tokens, paid_writes)
            else:
                cost = _cost(rates, input_tokens, output_tokens, cached_tokens or 0, writes)
                hold = None
        # 토큰 금액이 불명확한 행은 미산정 상태를 유지해 이후 달러 예약을 차단한다.
        if web_fee and (hold is not None or cost is not None):
            if web_calls is None:
                hold = (hold or 0) + web_fee
            else:
                cost = (cost or 0) + web_fee * web_calls
        db.execute(
            """UPDATE calls SET state=?,model=?,input=?,output=?,cached=?,cost=?,hold=?
               WHERE ticket=?""",
            (
                "complete" if counts else "unknown",
                actual,
                input_tokens,
                output_tokens,
                cached_tokens,
                cost,
                hold,
                row["ticket"],
            ),
        )

    def report(self):
        with self._write() as db:
            self._reap(db)
            group = db.execute("SELECT * FROM groups WHERE name=?", (self.group,)).fetchone()
            month = utc_month()
            live = [
                r[0]
                for r in db.execute(
                    "SELECT instance FROM live WHERE grp=? ORDER BY instance", (self.group,)
                )
            ]
            # 1행에 여러 건인 이관 사용량도 같은 합계에 넣는다.
            rows = db.execute(
                """SELECT instance,
                   COALESCE(model, '(요청 모델) ' || requested_model, '(이전 원장)') AS model_name,
                   SUM(requests) AS requests, COALESCE(SUM(input),0) AS input_tokens,
                   COALESCE(SUM(output),0) AS output_tokens, COALESCE(SUM(cached),0) AS cached_tokens,
                   SUM(CASE WHEN input IS NULL THEN requests ELSE 0 END) AS unknown_usage,
                   SUM(CASE WHEN input IS NOT NULL AND cached IS NULL THEN requests ELSE 0 END)
                   AS unknown_cached,
                   SUM(CASE WHEN cost IS NULL AND hold IS NULL THEN requests ELSE 0 END) AS unpriced,
                   COALESCE(SUM(cost),0) AS known_usd, COALESCE(SUM(hold),0) AS held_usd,
                   SUM(CASE WHEN state IN ('reserved','pending') THEN 1 ELSE 0 END) AS pending
                   FROM calls WHERE grp=? AND month=? GROUP BY instance,model_name""",
                (self.group, month),
            )
            totals = dict.fromkeys([c[0] for c in rows.description[2:]], 0)
            instances, models = {}, {}
            for row in rows:
                for target in (
                    totals,
                    instances.setdefault(row["instance"], dict.fromkeys(totals, 0)),
                    models.setdefault(row["model_name"], dict.fromkeys(totals, 0)),
                ):
                    for key in totals:
                        target[key] += row[key]
            for target in (totals, *instances.values(), *models.values()):
                for key in ("known_usd", "held_usd"):
                    target[key] = _usd(target[key])
            prices = {
                model: dict(zip(("input", "cached", "output"), map(_usd, rates)))
                for model, rates in self._rates(db, 2**63 - 1).items()
            }
            limit = group["dollar_limit"]
            request_limit = group["request_limit"]
            return {
                "group": self.group,
                "month": month,
                "limit": None if request_limit == _UNLIMITED_REQUESTS else request_limit,
                "dollar_limit": _usd(limit) if limit is not None else None,
                "live": live,
                "totals": totals,
                "instances": instances,
                "models": models,
                "prices": prices,
            }
