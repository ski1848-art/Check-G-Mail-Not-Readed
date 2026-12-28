"""시험용 메모리 저장소 — Firestore의 create/precondition/범위 조회와 '저장 실패'를 흉내 낸다."""
import copy
import itertools
import threading

from google.api_core.exceptions import AlreadyExists, DeadlineExceeded, FailedPrecondition, NotFound, ServiceUnavailable
from google.cloud.firestore import DELETE_FIELD, ArrayUnion, Increment


class _Snap:
    def __init__(self, ref, row):
        self.reference, self.exists = ref, row is not None
        self._data, self.update_time = (copy.deepcopy(row[0]), row[1]) if row else (None, None)

    def to_dict(self):
        return self._data


class _Ref:
    def __init__(self, db, col, key):
        self.db, self.col, self.id = db, col, key

    def _write(self, op, data, check=lambda row: None):
        with self.db.lock:
            self.db.maybe_fail(op, self.col)
            row = self.db.rows.get((self.col, self.id))
            check(row)
            if data is None:
                self.db.rows.pop((self.col, self.id), None)
            else:
                self.db.rows[(self.col, self.id)] = (copy.deepcopy(data), next(self.db.clock))
            self.db.writes.append((op, self.col))

    def get(self, **_):
        with self.db.lock:
            self.db.maybe_fail("get", self.col)
            return _Snap(self, self.db.rows.get((self.col, self.id)))

    def create(self, data, **_):
        def check(row):
            if row:
                raise AlreadyExists("exists")
        self._write("create", data, check)

    def set(self, data, merge=False, **_):
        with self.db.lock:
            row = self.db.rows.get((self.col, self.id))
            self._write("set", {**row[0], **data} if merge and row else data)

    def update(self, data, option=None, **_):
        with self.db.lock:
            row = self.db.rows.get((self.col, self.id))

            def check(row):
                if not row:
                    raise NotFound("missing")
                if option is not None and row[1] != option:
                    raise FailedPrecondition("changed")
            old = row[0] if row else {}
            data = {k: [*(old.get(k) or []), *(x for x in v.values if x not in (old.get(k) or []))] if isinstance(v, ArrayUnion) else v
                    for k, v in data.items()}
            self._write("update", {k: v for k, v in {**old, **data}.items() if v is not DELETE_FIELD}, check)

    def delete(self, option=None):
        def check(row):
            if option is not None and (not row or row[1] != option):
                raise FailedPrecondition("changed")
        self._write("delete", None, check)


class _Query:
    def __init__(self, db, col, tests=()):
        self.db, self.col, self.tests = db, col, tests

    def document(self, key):
        return _Ref(self.db, self.col, key)

    def where(self, field, op, value):
        ops = {"<": lambda a: a < value, "==": lambda a: a == value}
        return _Query(self.db, self.col, (*self.tests, (field, ops[op])))

    def stream(self, **_):
        with self.db.lock:
            self.db.maybe_fail("query", self.col)
            return [_Snap(_Ref(self.db, c, k), row) for (c, k), row in list(self.db.rows.items())
                    if c == self.col and all(f in row[0] and t(row[0][f]) for f, t in self.tests)]


class _Batch:
    """여러 문서를 한 번에 적는다 (하나라도 실패하면 아무것도 적지 않음)."""

    def __init__(self, db):
        self.db, self.ops = db, []

    def set(self, ref, data, merge=False):
        self.ops.append((ref, data, merge))

    def create(self, ref, data):
        self.ops.append((ref, data, None))

    def commit(self, **_):
        with self.db.lock:
            for ref, data, merge in self.ops:
                self.db.maybe_fail("create" if merge is None else "set", ref.col)
                if merge is None and (ref.col, ref.id) in self.db.rows:
                    raise AlreadyExists(ref.id)
            for ref, data, merge in self.ops:
                row = self.db.rows.get((ref.col, ref.id))
                old = row[0] if row else {}
                new = {k: (old.get(k) or 0) + v.value if isinstance(v, Increment) else v for k, v in data.items()}
                self.db.rows[(ref.col, ref.id)] = ({**old, **new} if merge else new, next(self.db.clock))
                self.db.writes.append(("set", ref.col))
            for ref, *_rest in self.ops:
                self.db.answer_late(ref.col)


class FakeFirestore:
    def __init__(self):
        self.rows, self.writes, self.failing = {}, [], set()
        self.lock, self.clock = threading.RLock(), itertools.count(1)

    def batch(self):
        return _Batch(self)

    def answer_late(self, col):
        """저장은 됐는데 응답이 제한 시간 안에 오지 않은 경우."""
        if ("late", col) in self.failing:
            raise DeadlineExceeded("late")

    def maybe_fail(self, op, col):
        if (op, col) in self.failing or ("*", col) in self.failing or ("*", "*") in self.failing:
            raise ServiceUnavailable("down")

    def collection(self, name):
        return _Query(self, name)

    def get_all(self, refs):
        return [r.get() for r in refs]

    def write_option(self, last_update_time):
        return last_update_time

    def docs(self, col):
        return {k: v[0] for (c, k), v in self.rows.items() if c == col}
