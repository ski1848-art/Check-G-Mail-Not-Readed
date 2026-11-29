"""
cost.py - LLM 호출 비용 계산 (한 곳에서만 계산)

[배경 — 2026-11-29 점검]
운영 모델은 Claude Haiku 4.5인데 단가가 옛 모델 값(입력 0.80, 출력 4.00)으로 들어가 있어
화면·일일/월 한도·급증 감지가 실제보다 약 20% 낮게 계산됐다.
운영 모델 ID가 미국 지역(us.) 교차 리전 프로필이라 전역 단가($1/$5)에 10%가 붙는다.
기본 단가(100만 토큰당): 입력 $1.10, 출력 $5.50, 캐시 쓰기 $1.375(입력×1.25), 캐시 읽기 $0.11(입력×0.1).
Bedrock 청구 단가가 다르면 환경변수 LLM_PRICE_*_PER_1M 로 바꾼다(관리자 화면과 같은 이름).
"""
from typing import Optional

from app.config import Config


def compute_llm_cost_usd(
    input_tokens: Optional[int],
    output_tokens: Optional[int],
    cache_write_tokens: Optional[int] = None,
    cache_read_tokens: Optional[int] = None,
) -> float:
    return (
        (input_tokens or 0) * Config.LLM_PRICE_INPUT_PER_1M
        + (output_tokens or 0) * Config.LLM_PRICE_OUTPUT_PER_1M
        + (cache_write_tokens or 0) * Config.LLM_PRICE_CACHE_WRITE_PER_1M
        + (cache_read_tokens or 0) * Config.LLM_PRICE_CACHE_READ_PER_1M
    ) / 1_000_000
