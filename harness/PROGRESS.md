# DMS Core 진행 기록

## 1차 분석

- [x] 목표, 프로젝트 구조, 저장 모델, 공개 기능, 테스트와 배포 구성 확인
- [x] 기준선 수집 및 [PLANS.md](PLANS.md) 작성
- [x] 확인된 미충족 조건 수정 및 회귀 테스트
- [x] Compose 실제 저장소 통합 검증
- [x] 브라우저 관리 콘솔 동작 검증
- [x] 전체 재검증과 최종 보고

## 2차 재현

- 실제 MinIO에서 `b"abcdef"`에 선언량 3을 지정하면 `b"abc"`만 등록됐고, 선언량 7은 `StorageError`로 분류됐다. 어댑터가 선언량만 읽고 조기 EOF는 자체 예외로 반환한다.
- 개발 Compose의 MinIO API 응답은 정상이었으나 이미지에 `curl`이 없어 Docker 상태 점검이 실패했다. 이미지에 포함된 `mc ready local`은 정상 응답했다. Compose의 MinIO probe를 교체하고 PostgreSQL probe에 서비스 계정·DB 설정을 사용했다.
- 깨끗한 Docker 환경에서 `uv pip install -r pyproject.toml --group dev`로 설치한 SQLAlchemy 2.1은 `greenlet`을 설치하지 않아 비동기 SDK import가 실패했다. 런타임 의존성에 `sqlalchemy[asyncio]`를 명시했다.

## 3차 수정 및 회귀 검증

- 선언량만 보낸 후 EOF를 확인하고, 조기 EOF와 여분 입력을 공통 `ValidationError`로 처리했다. 실제 MinIO에서 동기·비동기 각 두 경우의 객체와 메타데이터 정리를 검증했다.
- 새 업로드에 시도별 객체 키를 배정했다. PostgreSQL과 MinIO에서 동일 ID의 두 등록을 겹치게 실행해 한 요청의 중복 오류와 성공한 본문의 보존을 검증했다.
- MinIO 동기 응답의 지연 읽기를 이벤트 루프 밖으로 옮기고, 비동기 파일·MinIO 응답 획득 및 읽기 중의 취소와 겹치는 종료를 정리했다.
- 파일 등록의 정책 이중 호출을 제거했다. 정책 반환 타입이 계약을 벗어나면 `AccessDeniedError`로 거부한다.
- 복구에서 삭제 중인 상태와 단순 본문 누락을 구분하고, 명시한 고아 본문의 미리보기 및 제거 결과에 확인한 객체 상태를 제공한다.

## 4차 종합 검증

- 실제 PostgreSQL·MinIO를 사용해 테스트 206개를 통과했다. 영속 멱등성 테스트에서 첫 등록을 잠시 기다리게 해 `PENDING`, 동일 요청의 진행 중 오류, 다른 본문의 충돌, SDK를 다시 조립한 뒤의 완료 재생을 확인했다.
- MinIO 콘솔에서 개인·그룹 객체의 원본 바이트를 다운로드했다. pgAdmin에서는 개인·그룹의 `available` 문서, 본문 누락으로 `failed`가 된 문서, 논리 삭제·복구로 `deleted`가 된 문서와 완전 삭제 후 행 제거를 확인했다.
- 검증용 실제 데이터로 파티션 초기화, 전체 초기화, 빈 범위, 객체 저장소 부분 실패 및 재시도를 확인했다.
- 소스 배포본과 wheel을 빌드했다. 깨끗한 Python 3.14 환경에 wheel을 설치하고 비동기 SQLite·MinIO 등록, 조회, 멱등성 재생 및 초기화를 실행했다.
- 외부 저장소와 연결을 끊은 상태에서 통합 테스트 12개가 사유와 함께 건너뛰어지는 것을 확인했다.
- 검증 화면을 보관하고 이 작업에서 만든 Compose 프로젝트의 컨테이너와 볼륨을 정리했다.

[GOAL.md](GOAL.md)의 다섯 절과 [PLANS.md](PLANS.md)의 완료 조건을 검증했다. 최종 수치와 화면 증거는 [VERIFICATION.md](VERIFICATION.md)에 있다.
