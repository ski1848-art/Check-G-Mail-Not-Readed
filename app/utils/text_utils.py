"""text_utils.py - 이메일 본문 텍스트 유틸.

회신 메일에 누적되는 이전 대화 인용(quoted reply)을 제거하여 '이번에
새로 작성된 내용'만 남긴다. AI 요약이 답장에 딸려온 옛 대화를 새 내용으로
오인해 요약에 섞는 문제(운영 관찰: 긴 스레드 회신의 인용이 요약에 혼입)를
방지한다.

[ReDoS 방지 — 이중 방어]
  1) 탐지 범위를 본문 앞부분(_SCAN_LIMIT)으로 제한한다. 회신 경계는 사실상
     본문 상단에 있고 요약도 앞 LLM_SUMMARY_BODY_MAX_CHARS만 쓰므로, 전체
     (수백 KB 가능)를 스캔할 이유가 없다. 대용량/악성 본문에서의 백트래킹
     폭주(CPU-DoS)를 원천 차단한다.
  2) 패턴은 개행을 넘지 않고(\\s 대신 [ \\t]) 유계 수량자만 사용해, 창 안에서도
     2차 백트래킹이 발생하지 않도록 한다.
"""
import re
from typing import Optional

from app.config import Config

# 경계 탐지 범위 상한. 최종 출력은 LLM_SUMMARY_BODY_MAX_CHARS로 잘리므로 그 뒤
# (+여유 2000)의 마커는 결과에 영향이 없다. MAX와 커플링해 향후 상향에도 안전.
_SCAN_LIMIT = Config.LLM_SUMMARY_BODY_MAX_CHARS + 2000

# --- 강한 마커: 이메일 헤더/구분선 형태라 오탐 위험 사실상 0 → 남는 앞부분이 짧아도 절단 ---
_STRONG_PATTERNS = [
    r'-{2,80}[ \t]*(?:Original Message|원본 메시지)[ \t]*-{2,80}',                    # -----Original Message-----
    r'^[ \t]*From:[ \t].+\r?\n[ \t]*(?:Sent|Date|To|Cc|보낸 날짜|받는 사람)[ \t]*:',   # Outlook 헤더 블록(영/한)
    r'^[ \t]*보낸 사람[ \t]*:[ \t].+\r?\n[ \t]*(?:보낸 날짜|받는 사람|날짜|제목)[ \t]*:',  # 한글 Outlook 블록
    r'^[ \t]*On[ \t].{0,200}?\bwrote:[ \t]*$',                                        # Gmail 영문 'On ... wrote:'
    r'^[ \t]*(?:19|20)\d{2}[.\-/년].{0,80}?(?:<[^>\n]+>|님이)[ \t]*작성[ \t]*:',        # Gmail 한글(이메일/님이 + 콜론 필수)
]
# --- 약한 마커: 정상 본문에도 나타날 수 있어 → 남는 앞부분이 충분할 때만 절단 ---
_WEAK_PATTERNS = [
    r'^[ \t]*_{10,200}[ \t]*$',   # Outlook 밑줄 구분선(단독 라인)
    r'^[ \t]*>',                  # '>' 인용 라인
]

_STRONG_RE = re.compile('|'.join(f'(?:{p})' for p in _STRONG_PATTERNS), re.MULTILINE)
_WEAK_RE = re.compile('|'.join(f'(?:{p})' for p in _WEAK_PATTERNS), re.MULTILINE)

# 절단 후 남는 '새 내용'이 이 길이 미만이면, 약한 마커에 한해 과다절단으로 보고 원문을 유지.
_MIN_KEEP_CHARS = 15


def strip_quoted_reply(text: Optional[str]) -> Optional[str]:
    """회신 인용(이전 대화)을 제거하고 새로 작성된 앞부분만 반환.

    - 강한 마커(이메일 헤더/구분선): 위치와 무관하게 그 앞을 새 내용으로 채택.
    - 약한 마커('>' 인용, 밑줄선): 남는 앞부분이 _MIN_KEEP_CHARS 이상일 때만
      절단(정상 본문 오절단 방지).
    - 마커가 없거나, 절단하면 남는 게 없으면 원문 그대로 반환.
    - 탐지는 앞부분(_SCAN_LIMIT)으로 제한해 ReDoS를 방지한다.
    """
    if not text:
        return text
    limit = min(len(text), _SCAN_LIMIT)
    cut = None
    ms = _STRONG_RE.search(text, 0, limit)
    if ms:
        cut = ms.start()
    mw = _WEAK_RE.search(text, 0, limit)
    if mw and len(text[:mw.start()].strip()) >= _MIN_KEEP_CHARS:
        if cut is None or mw.start() < cut:
            cut = mw.start()
    if cut is None:
        return text
    head = text[:cut].strip()
    return head if head else text


# ─── AI 요약에 딸려 오는 '할 일' 줄 ───────────────────────────
_TODO_LINE = re.compile(r'^[ \t•\-*#\d.]*(할 ?일|기한)[ \t*]*[:：][ \t*]*(.*)$')
_NOTHING = re.compile(r'^(?:(?:없음|없습니다|해당 ?(?:사항 ?)?없음|명시되지 않음|미정|n/?a)(?![가-힣a-z]).*|.*(?:불필요|필요 ?없음)|-|\([^)]*\))?[.\s]*$', re.IGNORECASE)
# AI에게 빼라고 해도 가끔 나오는, 할 일이 아닌 문구. 링크를 누르라는 말은 사칭 메일을 거들 수 있어 싣지 않는다
_NOT_A_TASK = re.compile(r'(?:^|후 |고 |, )필요 ?시|인증 ?번호|인증 ?코드|코드.{0,12}입력|링크.{0,6}(?:클릭|누르|눌러)|아니요.{0,8}(?:클릭|누르|눌러|선택)')
# 자동이체되는 요금을 직접 내면 두 번 내게 된다 — 그런 메일에서는 '결제·납부하기'를 싣지 않는다 (결제 수단 변경 등은 그대로)
_PAY = re.compile(r'(?:결제|납부|입금|이체|송금)(?! ?(?:수단|정보|방법|카드|취소|내역))')
_AUTO_PAY = re.compile(r'자동 ?(?:이체|납부|결제|출금)(?! ?(?:신청|등록))|출금 ?(?:예정|일)|CMS')
# 이미 실패한 자동이체는 직접 내야 한다. '실패 시 연체료' 같은 안내 문구는 실패로 보지 않는다
_AUTO_PAY_FAILED = re.compile(r'(?:이체|납부|결제|출금).{0,20}(?:실패(?:했|하였|되었|됐|로|함)|(?:되지|하지) ?(?:않았|못했)|미처리|미출금)|잔액.{0,6}부족')
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
TODO_MAX_CHARS = 80
DUE_SEP = " — "


def _numbers(text: str) -> set:
    """글에 나온 숫자들. 1,200과 1200, 09와 9는 같은 숫자로 본다. (글자로 비교한다 — 수천 자리 숫자는 int()가 오류를 낸다)"""
    return {n.lstrip('0') or '0' for n in re.findall(r'\d+', re.sub(r'(?<=\d),(?=\d{3})', '', text or ''))}


# 할 일 문장 안에 섞여 나온 기한 ("12월 9일까지 제출") — 떼어 내 기한으로 다룬다
_DUE_IN_TODO = re.compile(r'(?:20\d\d(?:년 ?|[.\-/] ?))?\d{1,2}(?:월 ?|[.\-/] ?)\d{1,2}일?(?: ?\([^)]{1,3}\))?(?: ?\d{1,2}시(?: ?\d{1,2}분)?)? ?(?:까지|이전|전|안|이내|내)에?(?=\s|$) ?')
_TIME = re.compile(r' ?(?:오전|오후|낮|밤)? ?\d{1,2} ?(?:시|:\d).*$')
# 날짜와 '까지·마감' 같은 말이 한 문장 안에 있어야 한다 (마침표를 넘지 않음 — '2026. 12. 30.'의 점은 예외)
_SAME_SENTENCE = r'(?:(?!부터|~|(?<!\d)[.!?。] ).)'
_DUE_AFTER = _SAME_SENTENCE + r'{0,20}?(?:까지|이내|안에|내에|전에|이전|(?:종료|만료|만기)(?!되었|됐)|마감|まで|締|〆)'
_DUE_BEFORE = (r'(?:(?:까지 ?\(|마감|기한|(?:만료|종료|만기)(?!되었|됐)|期限|締切|\bdue\b|deadline|\bexpir(?:e|es|ing|y|ation)\b|\bends?\b)' + _SAME_SENTENCE + r'{0,25}?'
               r'|\b(?:by|before|until)\b(?:(?! on |[.!?] ).){0,14}?)')


def _real_deadline(due: str, source: str) -> Optional[str]:
    """그 날짜가 메일에서 '~까지', '마감', 'by'처럼 마감을 뜻하는 말과 함께 나올 때만 기한으로 돌려준다.
    발송일이나 결제를 다시 시도하는 날처럼 그냥 적힌 날짜를 AI가 기한으로 쓰는 일이 잦다(실제 메일 채점 결과)."""
    flat = re.sub(r'\s+', ' ', re.sub(r'「[^」]*」', ' ', source)).lower()  # 「」 안은 고쳐 달라는 문구라 마감이 아니다

    def near(date: str) -> bool:
        return bool(re.search(date + _DUE_AFTER, flat) or re.search(_DUE_BEFORE + date, flat))

    found = re.search(r'(?<!\d)(\d{1,2}) ?[월月./-] ?(\d{1,2})(?!\d)', re.sub(r'^20\d\d\D{1,2}', '', due))
    if not found or not 1 <= int(found.group(1)) <= 12:
        # 월·일이 아닌 기한('오후 6시', '10일', '5영업일 이내')은 메일에 적힌 그대로일 때만
        return due if near(r'(?<!\d)' + re.escape(re.sub(r' ?(?:까지|이내|전|안|내)$', '', due).strip().lower())) else None
    year = re.match(r'20\d\d', due)
    if year and not re.search(rf'(?<!\d){year.group()}(?!\d)', flat):
        due = re.sub(r'^\d+(?:년 ?|[.\-/] ?)', '', due)  # AI가 붙인 연도
    # 월과 일이 붙어 있어야 한다: 12월 9일·12/9·December 9·9th December
    month, day = int(found.group(1)), int(found.group(2))
    name = _MONTHS[month - 1] + '[a-z]*'
    date = rf'(?:(?<!\d)0?{month} ?[월月./-] ?0?{day}(?!\d)|{name}[. -]{{0,2}}0?{day}(?!\d)|(?<!\d)0?{day}(?:st|nd|rd|th)?[ -](?:of )?{name})'
    if near(date):
        # 시각은 메일의 그 날짜 바로 뒤에 적혀 있을 때만 믿고, 아니면 날짜만 남긴다
        hour = re.search(r'(\d{1,2}) ?(?:시|:\d)', due)
        return due if not hour or re.search(rf'{date}\D{{0,12}}0?{int(hour.group(1))}(?!\d)', flat) else _TIME.sub('', due)
    # 메일에 달 없이 '10일까지'만 있으면 AI가 붙인 달은 빼고 적힌 대로 쓴다
    return f"{day}일" if near(rf'(?<![월月./\-\d])(?<![월月] )0?{day}[일日]') else None


def split_todo(text: Optional[str], source: str):
    """AI 답에서 '할 일:'·'기한:' 줄을 떼어 (요약, 할 일)로 나눈다.

    AI가 지어낸 날짜·금액이 카드에 오르지 않도록, 메일 원문(source)에 없는 숫자가 든 할 일이나 기한은 버린다.
    할 일이 없으면 None — 카드에는 줄 자체가 나오지 않는다.
    """
    if not isinstance(text, str):
        return text, None
    source = re.sub(r'(?<!\d)(20\d\d)(\d\d)(\d\d)(?!\d)', r'\1-\2-\3', source or "")  # 20261129 → 2026-11-29
    rest, found = [], {}
    for line in text.splitlines():
        m = _TODO_LINE.match(line)
        if m and (m.group(1) != "기한" or found):  # '할 일' 앞에 나온 '기한: …'은 요약 내용이다
            found.setdefault("기한" if m.group(1) == "기한" else "할 일", m.group(2).strip(" *."))
        else:
            rest.append(line)
    summary = "\n".join(rest).strip() or None
    todo, due = (re.sub(r'\s+', ' ', found.get(k, "")).replace(DUE_SEP, ", ") for k in ("할 일", "기한"))
    inside = _DUE_IN_TODO.search(todo)
    # 할 일에 섞인 날짜는 '기한' 줄이 비었거나 같은 날짜일 때만 옮긴다. 다르면 '1월 15일까지 분량'처럼 기한이 아닌 말이다
    if inside and (_NOTHING.match(due) or _numbers(inside.group()) <= _numbers(due) or _numbers(due) <= _numbers(inside.group())):
        todo, due = (todo[:inside.start()] + todo[inside.end():]).strip(), re.sub(r'에$', '', inside.group().strip())
    due = re.sub(r'^(20\d\d)(\d\d)(\d\d)(?!\d)', r'\1-\2-\3', due)
    lowered = source.lower()
    known = _numbers(source) | {str(i) for i, m in enumerate(_MONTHS, 1) if re.search(rf'\b{m}', lowered)}
    # AI가 직접 센 개수("21개 주문")는 메일에 없는 숫자라 개수만 뺀다
    todo = re.sub(r' ?(\d+) ?(?:개|건|가지|곳)(?:(?=[에을를은는이가])|의?(?= |$))', lambda m: m.group() if _numbers(m.group(1)) <= known else '', todo).strip()
    if _PAY.search(todo) and _AUTO_PAY.search(source) and not _AUTO_PAY_FAILED.search(source):
        return summary, None
    if _NOTHING.match(todo) or _NOT_A_TASK.search(todo) or not _numbers(todo) <= known:
        return summary, None
    if len(todo) > TODO_MAX_CHARS:
        todo = todo[:TODO_MAX_CHARS - 1] + "…"
    if _NOTHING.match(due) or len(due) > 30 or re.sub(r'까지$', '', due).strip() in todo:
        return summary, todo
    # 숫자가 없는 기한("오늘 중", "금요일")은 메일에 그대로 적혀 있을 때만 믿는다
    if _numbers(due):
        due = _real_deadline(due, source)
    elif due.lower() not in lowered:
        due = None
    if due:
        todo += DUE_SEP + (due if due.endswith(("까지", "전", "중", "내")) else f"{due}까지")
    return summary, todo
