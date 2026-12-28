"""
gunicorn.conf.py - 무거운 부품을 다 읽은 뒤에 문(포트)을 연다

기본 동작은 문부터 열고 나중에 프로그램을 읽는다. Cloud Run은 문이 열리면 준비가 끝난 줄 알고
  - 손님 요청을 보내 놓고 십몇 초를 기다리게 하고 (2026-12-28 [첨부 받기] 23초)
  - 요청이 없으면 CPU를 끊어, 다음 메일 확인이 올 때까지 몇 분씩 준비가 멈춰 있었다 (2026-12 실측 최대 415초).

여기서는 부품을 '읽기만' 한다. Firestore 연결 같은 것은 반드시 app.main(작업 프로세스)에서 만든다 —
연결을 만든 뒤 프로세스를 나누면 멈출 수 있다. 그래서 gunicorn의 --preload를 쓰지 않는다.
"""


def on_starting(server):
    import flask, flask_cors  # noqa: F401, E401
    import app.core.classifier, app.core.router  # noqa: F401, E401
    import app.services.gmail_service, app.services.slack_service, app.services.learning_store  # noqa: F401, E401
    import app.services.settings_store, app.services.routing_store, app.utils.state_store  # noqa: F401, E401
    from google.cloud import firestore  # noqa: F401
