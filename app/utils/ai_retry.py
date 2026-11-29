"""
ai_retry.py - AI 판단 실패 메일의 재시도 횟수 기록

[배경 — 2026-11-29 점검]
AI(Bedrock/Token-Watcher) 고장 시 '안전하게 알림'(점수 0.5)으로 돌려주지만, 운영 임계값(0.7)
때문에 무시(SILENT)로 뒤집혀 저장·캐시되고 다시 판단하지 않아 영구 누락됐다(90일간 3통).

[동작]
- 실패한 메일은 저장하지 않아 다음 5분 배치에서 AI가 다시 판단한다.
- 같은 메일이 max_failures회 연속 실패하면 원래 의도대로 '안전을 위해 알림'을 보낸다
  (계속 고장인 동안 메일이 영영 묻히지 않도록).
- 프로세스 메모리 + Firestore(ai_failure_retries, 실패 시에만 기록)에 함께 센다.
  재시작·다중 인스턴스에서도 횟수가 이어진다. Firestore를 못 쓰면 메모리만으로 센다.
"""
import threading
from collections import OrderedDict


class AiFailureTracker:
    def __init__(self, max_failures: int = 3, max_entries: int = 2000):
        self.max_failures = max(1, int(max_failures))
        self.max_entries = max(1, int(max_entries))
        self._counts: "OrderedDict[str, int]" = OrderedDict()
        self._lock = threading.Lock()

    def record_failure(self, message_id: str, persisted_count: "int | None" = None) -> bool:
        """실패 1회를 기록하고, 이번에 '안전을 위해 알림'으로 넘길 차례면 True.

        persisted_count: Firestore에 누적된 실패 횟수(이번 실패 포함). 프로세스가 재시작되거나
        다른 인스턴스가 처리해도 횟수가 이어지도록, 메모리 값과 비교해 큰 쪽을 쓴다.
        """
        with self._lock:
            count = self._counts.pop(message_id, 0) + 1
            if persisted_count:
                count = max(count, int(persisted_count))
            if count >= self.max_failures:
                return True  # 넘긴 뒤에는 기록을 지운다(저장되면 다시 판단하지 않음)
            self._counts[message_id] = count
            while len(self._counts) > self.max_entries:
                self._counts.popitem(last=False)
            return False

    def clear(self, message_id: str) -> None:
        with self._lock:
            self._counts.pop(message_id, None)

    def __len__(self) -> int:
        with self._lock:
            return len(self._counts)
