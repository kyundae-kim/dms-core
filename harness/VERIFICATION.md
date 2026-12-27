# DMS Core 검증 기록

## 2026-12-27 비동기 SDK 검증 결과

| 검증 | 결과 |
| --- | --- |
| 기준선 `6792f6d` | 기본 159개, 실제 저장소를 연결한 Compose 전체 167개 통과 |
| `uv run --no-project python -m pytest test_dms -m 'not integration' -q` | 195개 통과, 통합 15개 제외 |
| Compose `app`에서 `uv run --no-project python -m pytest test_dms -m integration -v` | 실제 PostgreSQL·SQLite·MinIO 통합 15개 통과 |
| Compose `app`에서 `uv run --no-project python -m pytest test_dms -q` | 210개 통과, 건너뛴 테스트 0개 |
| 외부 저장소 네트워크를 분리한 `app`에서 통합 테스트 | 접속 불가 사유와 함께 15개를 건너뜀 |
| `uv run --no-project ruff check dms test_dms`, `uv run --no-project ruff format --check dms test_dms` | 린트 통과, Python 파일 52개 형식 확인 |
| `uv lock --check` | 잠금 파일의 패키지 29개 확인 |
| `git diff --check`, 문서 링크 및 Python 예제 구문 검사 | 통과 |
| 소스 배포본·wheel 빌드, 새 환경에 wheel 설치 | Python 3.14에서 의존성 검사 통과. 저장소 밖에서 비동기 SQLite·실제 MinIO에 스레드 기반 입력을 등록하고 본문 읽기·초기화·버킷 보존 확인 |

개발 Compose의 `app`은 Python 3.14.10에서 실행했다. PostgreSQL 17.5와 MinIO는 `healthy`였고 pgAdmin과 MinIO Console은 Chromium에서 접속했다. 검증 후 프로젝트의 컨테이너·네트워크·볼륨을 정리했다.

### Acceptance Criteria

| 목표 | 판정 | 확인한 동작 |
| --- | --- | --- |
| 1.1 저장소 주입과 소유권 | 충족 | 비동기 SQLAlchemy PostgreSQL·SQLite 및 동기 MinIO 클라이언트로 실제 조립, 비동기 저장소 직접 주입, 버킷 생성·재사용, SDK 초기화 후 호스트 자원 사용 |
| 1.2 비동기 호출과 이벤트 루프 격리 | 충족 | 등록·조회·목록·삭제·초기화·복구를 await로 실행, 목록·본문·복구 대상의 비동기 반복, MinIO의 블로킹 호출을 작업 스레드에서 검증 |
| 2.1 파티션 분리 | 충족 | 파티션 필수, 같은 `browser-team` 식별값의 개인과 그룹 격리, 교차 파티션 단건·삭제의 `DocumentNotFoundError` |
| 2.2 비동기 접근 판정 | 충족 | 호출별 `AccessContext`, 판정 거부·예외·잘못된 반환값에서 `AccessDeniedError`, 문서 정보·본문·멱등성 기록·출력 보존, 복구 일괄 판정 전 쓰기 방지 |
| 3.1 공통 크기·입력과 보상 | 충족 | 바이트·파일·비동기 스트림에 공통 상한, 양수 크기, 실제 MinIO 조기 EOF와 여분 입력 거부, 문서 정보 실패 때 업로드 객체 정리 |
| 3.2 자동 증가 ID와 전역 중복 | 충족 | SQL의 ID 발급, 교차 파티션 중복 거부, 동시 중복 등록 뒤 성공한 본문 유지 |
| 3.3 영속 멱등성 | 충족 | 파티션·범위·키 격리, 실제 SQL의 `PENDING`, 진행 중·충돌 오류, SDK 재조립 및 기존 동기 작업 기록의 완료 재생 |
| 4.1 목록·커서 | 충족 | 파티션 우선, 생성 시각·문서 ID 내림차순, 페이지 크기 1~1000과 기본 100, 파티션·상태·크기 커서 결합, 최종 `next_cursor=None` |
| 4.2 비동기 읽기 스트림 | 충족 | 완독·읽기 실패·취소·명시적 `aclose()`에서 SDK 자원 정리, 열기 도중 취소된 MinIO 응답 정리, 호출자가 제공한 입출력 소유권 확인 |
| 4.3 관리 키와 삭제 조회 | 충족 | 관리·복구 결과의 `storage_key`, 일반 조회·목록의 삭제 상태 제외와 `DocumentDeletedError` |
| 4.4 삭제 상태 | 충족 | 논리·완전 삭제, 본문 실패의 `FAILED`와 본문 제거 후 문서 정보 실패의 `DELETING`, 실제 저장소 상태 확인 |
| 5.1 초기화 범위 | 충족 | 파티션·전체·빈 범위, 업로드 기록과 `documents/` 아래 고아 본문 삭제, 초기화 범위 밖 본문 보존 |
| 5.2 초기화 오류 | 충족 | 다른 저장소 정리 시도, `DataResetError`에 삭제 건수·실패 저장소·적재 준비 불가 전달, 실패 원인 해제 후 재시도 |
| 5.3 점검과 복구 | 충족 | 미완료 삭제·누락·고아 검사, 미리보기와 항목별 결과, 잘못된 파티션의 계획 거부, 실행 직전 상태 재검증 |
| 5.4 변경 작업 취소 | 충족 | 등록·삭제·초기화·복구의 저장 중 취소를 주입해 정합성 확보 후 취소 전달 확인. 실제 PostgreSQL·MinIO에서도 본문을 지운 뒤에 취소한 요청의 최종 삭제 상태 확인 |

### 작업 스레드 회귀

호스트의 기본 작업 풀이 하나일 때 MinIO 업로드가 기본 작업 스레드를 잡은 채 비동기 입력을 기다리고, 입력은 같은 풀의 파일 읽기를 기다렸다. 수정을 적용하기 전에는 새 회귀 테스트가 업로드 시간 초과로 실패했다. 전용 MinIO 업로드 풀을 적용한 다음 같은 테스트와 실제 MinIO를 연결한 설치 wheel 실행을 통과했다.

### 기존 데이터와 Chromium

- 변경 전 동기 SDK로 PostgreSQL의 `dms_async_final` 스키마와 MinIO 버킷 `dms-async-browser-final`에 개인 문서 ID `1`을 등록했다. 최종 비동기 SDK가 같은 ID와 객체 키로 본문을 읽었고, 기존 영속 멱등성 결과를 `created=False`로 재생했다.
- Chromium 161.0.8219.4의 MinIO 콘솔에서 개인·그룹 경로를 열었다. `existing-personal.txt` 53바이트와 `browser-group.txt` 54바이트를 UI에서 각각 다운로드해 입력과 대조했다. [MinIO 화면](../evidence/minio-async-partitions.png)
- pgAdmin Query Tool에서 `dms_async_final.document_metadata`의 ID·파티션 종류·식별값·상태를 조회했다. 개인·그룹의 `available` 2행, 누락 본문의 `failed` 1행, 논리 삭제·복구 결과의 `deleted` 2행을 확인했다. 완전 삭제 문서와 고아 객체의 행은 조회되지 않았다. [pgAdmin 화면](../evidence/pgadmin-async-document-states.png)

최종 브라우저 재검증에서 등록된 pgAdmin 서버 그룹이 접힌 상태였고 연결 승인 창이 연달아 표시됐다. 서버 그룹을 펼치고 각 승인 창을 처리한 뒤 Query Tool 결과를 확인했다.

### 실제 저장소 초기화와 실패 재시도

| 범위 | 문서 정보 삭제 | 본문 삭제 | 업로드 작업 삭제 | 적재 준비 |
| --- | ---: | ---: | ---: | --- |
| 개인 파티션 | 4 | 1 | 1 | 가능 |
| 전체 | 1 | 2 | 0 | 가능 |
| 빈 범위 | 0 | 0 | 0 | 가능 |
| 객체 일부 삭제 실패 | 1 | 1 | 1 | 불가 |

개인 초기화 후 그룹 본문을 다시 읽었다. 전체 초기화는 `documents/` 아래 고아 본문을 삭제했고 범위 밖 객체를 보존했다. 객체 삭제 실패를 주입했을 때 `failed_stores`는 `objects`였고 재시도로 남은 본문 하나를 삭제했다.

## 2026-12-26 동기 전용 전환 결과

| 검증 | 결과 |
| --- | --- |
| 기준선 `8a72fbd` | 기본 테스트 194개, Compose 전체 테스트 206개 통과 |
| `uv run --no-project python -m pytest test_dms -m 'not integration' -q` | 159 통과, 통합 8 제외 |
| Compose `app`에서 `uv run --no-project python -m pytest test_dms -m integration -v` | 실제 PostgreSQL·SQLite·MinIO 통합 8개 통과 |
| 깨끗한 Compose `app`에서 `uv run --no-project python -m pytest test_dms -q` | 167 통과, 건너뛴 테스트 0 |
| 외부 서비스 네트워크를 분리한 `app`에서 동일 통합 테스트 | 통합 8개 모두 저장소 접속 불가 사유와 함께 건너뜀 |
| `ruff check dms test_dms`, `ruff format --check dms test_dms` | 통과, Python 파일 44개 형식 확인 |
| `uv lock --check`, `git diff --check`, 문서 링크와 Python 예제 구문 | 통과 |
| 소스와 wheel 검사 | 런타임 모듈 20개를 검사해 비동기 실행 구문·모듈 제거를 확인했다. wheel을 별도 Python 3.14 환경에 설치하고 드라이버·동기 SDK 계약과 SQLite·MinIO 등록·재생·목록·스트림·초기화를 실행했다. |
| Compose 서비스 | Python 3.14.10의 `app`, PostgreSQL 17.5와 MinIO의 `healthy`, pgAdmin의 UI 응답을 확인했다. |

### Acceptance Criteria

| 기준 | 판정 | 확인한 동작 |
| --- | --- | --- |
| 동기 전용 공개 경계 | 충족 | 비동기 공개 export와 구현·어댑터 제거, 동기 `AccessPolicy` 별칭, wheel 설치 및 동기 API 실행 |
| 1.1 저장소 주입과 소유권 | 충족 | SQLite·PostgreSQL 엔진과 MinIO client 주입, 버킷 생성·재사용, 초기화 뒤 버킷 보존 |
| 1.2 스트림 정리 | 충족 | 컨텍스트 종료, 완독, 읽기 예외 및 명시적 조기 종료 시 정리, 호출자 입력·출력 소유권 |
| 2.1 필수 파티션 및 교차 파티션 오류 | 충족 | 동일 `browser-team`의 개인·그룹 격리, 단건 조회·삭제의 교차 파티션 오류 |
| 2.2 접근 제어 | 충족 | 호출별 정책, 잘못된 판정과 예외를 `AccessDeniedError`로 반환, 거부 시 본문·문서 정보·출력 변경 방지 |
| 3.1 등록 크기와 실패 정리 | 충족 | 파일·바이트·스트림에 공통 상한 적용, 실제 MinIO에서 조기 EOF·여분 본문 정리, 메타데이터 저장 실패 보상 |
| 3.2 전역 중복과 ID | 충족 | 저장소 증가 ID와 전역 중복 확인, 동시 중복 등록 뒤 성공한 요청의 본문 보존 |
| 3.3 영속 멱등성 | 충족 | 파티션별 작업 기록, 진행 중·충돌 구분, 전환 전 기록으로 완료 결과 재생 |
| 4.1 목록 및 커서 | 충족 | 파티션 우선, 복합 내림차순, 페이지 크기 및 커서 조건·최종 `next_cursor` 확인 |
| 4.2 관리 키와 삭제 은닉 | 충족 | 공개 메타데이터 키 제외, 관리 메타데이터 조회, 삭제 상태 본문의 `DocumentDeletedError` 확인 |
| 4.3 삭제와 부분 실패 상태 | 충족 | 논리·완전 삭제, 저장소별 실패에서 `FAILED`·`DELETING` 보존, 실제 PostgreSQL 상태와 MinIO 목록 확인 |
| 5.1 초기화 범위 | 충족 | 파티션·전체·빈 범위, 고아 객체 정리, 범위 외 객체 보존 |
| 5.2 초기화 부분 실패 | 충족 | 객체 삭제 실패 주입 후 나머지 삭제, 실패 저장소·건수와 `ready_for_data_load=False` 확인, 재시도 성공 |
| 5.3 점검과 복구 | 충족 | 미완료 삭제·누락·고아 확인, 미리보기·항목별 결과, 다른 파티션의 계획 거부 및 상태 재검증 |

### 전환 전 데이터와 브라우저

화면 증거는 작업 공간의 로컬 `evidence/`에 보관했다.

- `8a72fbd`의 비동기 팩터리로 PostgreSQL의 `dms_sync_check` 스키마와 MinIO의 `dms-sync-browser` 버킷에 개인 문서 ID `1`을 등록했다. 현재 동기 SDK에서 같은 ID와 저장 키로 본문을 읽었고, 같은 요청의 영속 작업은 `created=False`로 재생됐다.
- Chromium 161.0.8219.4의 MinIO 콘솔에서 기존 개인 본문 `legacy-personal.txt`와 새 그룹 본문 `browser-group.txt`를 각각 다운로드해 41바이트 원본과 대조했다. 버킷 헤더 집계가 1개였으므로 파티션별 목록과 개별 다운로드를 직접 확인했다. [MinIO 화면](../evidence/minio-sync-partitions.png)
- 같은 브라우저의 pgAdmin Query Tool에서 `document_metadata` 결과를 조회했다. 같은 식별값의 개인·그룹 `available` 2행, 본문 누락을 표시한 `failed` 1행, 논리 삭제와 복구의 `deleted` 2행을 확인했다. 완전 삭제 및 고아 문서 행은 결과에서 제외됐다. [pgAdmin 화면](../evidence/pgadmin-sync-document-states.png)

### 실제 저장소 초기화와 부분 실패

| 범위 | 문서 정보 삭제 | 본문 삭제 | 업로드 작업 삭제 | 적재 준비 |
| --- | ---: | ---: | ---: | --- |
| 개인 파티션 | 4 | 1 | 1 | 가능 |
| 전체 범위 | 1 | 2 | 0 | 가능 |
| 빈 범위 | 0 | 0 | 0 | 가능 |
| 객체 일부 삭제 실패 | 1 | 1 | 1 | 불가 |

개인 파티션 초기화 후 그룹 본문을 다시 읽었다. 전체 초기화에서는 `documents/`의 고아 객체를 제거하고, 범위 밖의 객체를 보존했다. 일부 객체 실패 시 `failed_stores`는 `objects`였으며 재시도로 남은 객체 1개를 삭제했다.

## 2026-12-25 검증 이력

### 기준선

| 검증 | 결과 |
| --- | --- |
| `uv run --no-project python -V` | Python 3.14.10 |
| `uv run --no-project python -m pytest test_dms -m 'not integration' -q` | 188 통과, 통합 6 제외 |
| `uv run --no-project ruff check dms test_dms` | `UP040` 2건, `UP047` 1건 |
| `uv run --no-project ruff format --check dms test_dms` | 포맷 차이 4개 파일 |
| Docker Engine 및 Compose | 각각 29.10.2-3, 5.8.1. 개발 Compose 구성에서 `app`, `minio`, `postgres`, `pgadmin` 확인 |

### 재현

| 검증 | 기준선 결과 |
| --- | --- |
| MinIO·SQLite 스트림의 선언량보다 실제 입력이 긴 경우 | 등록 성공, 선언량까지만 보존 |
| MinIO·SQLite 스트림의 선언량보다 실제 입력이 짧은 경우 | `StorageError` |
| Docker MinIO 상태 점검 | HTTP 상태 경로는 성공. 컨테이너의 probe는 `curl` 미설치로 실패 |
| 신규 회귀 테스트를 기준선 `a2e5467`에서 실행 | 실제 저장소 5건 실패. 스트림 길이 4건과 성공한 동시 등록의 본문 유실 1건 재현 |
| 비동기 회귀 테스트를 기준선에서 실행 | 4건 실패. 파일·MinIO 응답 획득 중 취소 시 자원 미정리와 동기 `response.data`의 이벤트 루프 실행 재현 |
| 깨끗한 Docker 의존성 설치 | SQLAlchemy 2.1의 비동기 import에서 `greenlet` 누락. `sqlalchemy[asyncio]`로 해결 |

### 최종 명령 결과

| 명령 또는 환경 | 결과 |
| --- | --- |
| `uv run --no-project python -m pytest test_dms -m 'not integration' -q` | 194 통과, 통합 12 제외 |
| Compose `app`에서 `uv run --no-project python -m pytest test_dms -m integration -v` | 12 통과, 건너뛴 테스트 0 |
| Compose `app`에서 `uv run --no-project python -m pytest test_dms -q` | 206 통과, 건너뛴 테스트 0 |
| 외부 서비스 연결을 끊은 `app`에서 통합 테스트 | 12개 모두 서비스 연결 불가 사유와 함께 건너뜀 |
| `uv run --no-project ruff check dms test_dms` | 통과 |
| `uv run --no-project ruff format --check dms test_dms` | 52개 파일 형식 확인 |
| `uv lock --check`, `git diff --check` | 통과 |
| `uv build` 및 새 가상 환경에 wheel 설치 | 소스 배포본과 wheel 빌드 성공. SQLAlchemy 2.1.10과 `greenlet` 3.5.6 설치 및 비동기 SQLite·MinIO 흐름 통과 |

Docker의 Python은 3.14.10이었다. Compose에서 PostgreSQL 17.5와 MinIO는 `healthy`, pgAdmin과 `app`은 `Up` 상태를 확인했다. Docker의 pytest-asyncio 1.5.0은 fixture loop scope 기본값 변경 예정 경고를 표시했다.

### Acceptance Criteria 판정

| 기준 | 판정 | 근거 |
| --- | --- | --- |
| 1.1 저장소 주입 및 호스트 소유권 | 충족 | 팩터리·컴포넌트 테스트, PostgreSQL·SQLite·MinIO 실제 연결, 설치 wheel의 초기화 후 버킷 보존 |
| 1.2 비동기 일치, 루프 격리, 스트림 수명 | 충족 | 비동기 통합 테스트, 실제 Chromium에서 다운로드한 비동기 업로드 본문, 정상·오류·취소·조기 종료 및 동시 종료 회귀 테스트 |
| 2.1 필수 파티션 및 교차 파티션 오류 | 충족 | 공개 SDK 파티션 테스트, 동일 `browser-team` 식별값을 사용한 두 종류의 실제 저장소 격리 |
| 2.2 정책 허용·거부·판정 오류 | 충족 | 접근 제어 테스트의 문서·본문·작업 기록·출력 검증, 파일 등록 호출 수와 잘못된 정책 반환값 회귀 테스트 |
| 3.1 공통 크기와 업로드 정리 | 충족 | 바이트·파일·스트림 테스트, 실제 MinIO의 조기 EOF·여분 입력 4건과 저장 객체·문서 행 부재 확인 |
| 3.2 자동 증가 ID와 전역 중복 | 충족 | PostgreSQL·SQLite 자동 할당 및 전역 중복 테스트, 동시 등록 뒤 성공한 본문과 객체 1개 보존 |
| 3.3 파티션별 영속 멱등성 | 충족 | 실제 SQL 작업의 `PENDING`, 진행 중·충돌 오류, SDK 재조립 후 완료 재생과 파티션 격리 |
| 4.1 파티션 우선 페이지네이션 | 충족 | 공개 목록의 복합 정렬, 크기 경계, 상태·크기·파티션 커서 검증 및 최종 `next_cursor=None` |
| 4.2 공개 결과와 삭제 은닉 | 충족 | 공개·관리 결과 투영, 삭제 상태별 목록과 본문의 오류 계약 테스트 |
| 4.3 논리·완전 삭제 및 실패 상태 | 충족 | `FAILED`·`DELETING` 장애 테스트, 실제 삭제와 PostgreSQL 행 상태 확인 |
| 5.1 파티션·전체·빈 초기화 | 충족 | PostgreSQL·MinIO 실제 초기화, 전체 범위의 고아 본문 제거 및 DMS 외 객체 보존 |
| 5.2 초기화 부분 실패 | 충족 | 실제 저장소의 객체 삭제 실패 주입으로 세 저장소별 건수, `failed_stores` 및 `ready_for_data_load=False` 확인 후 재시도 성공 |
| 5.3 점검, 미리보기 및 복구 | 충족 | 누락·고아·미완료 삭제의 실제 점검, 파티션이 다른 계획의 거부, 일괄 계획 재검증 및 항목별 결과 테스트 |

### 브라우저 결과

- Chromium 161.0.8219.4에서 MinIO의 `group`·`personal` 객체 경로를 열었다. `browser-group.txt` 31바이트와 `browser-personal.txt` 33바이트를 UI에서 다운로드해 SDK 입력과 비교했다. 삭제·복구·누락·고아 예제의 제거된 본문은 개인 경로에서 조회되지 않았다. [MinIO 화면](../evidence/minio-partitions.png)
- pgAdmin Query Tool에서 `dms_goal_browser.document_metadata`의 문서 ID·파티션 종류·파티션 식별값·상태를 조회했다. `available` 2건, `failed` 1건, `deleted` 2건을 확인했고 완전 삭제 및 고아 예제의 행은 결과에 없었다. [pgAdmin 화면](../evidence/pgadmin-document-states.png)

### 실제 저장소 초기화 결과

| 시나리오 | 문서 정보 | 본문 | 업로드 작업 | 적재 준비 |
| --- | ---: | ---: | ---: | --- |
| 개인 파티션 초기화 | 4 | 1 | 1 | 가능 |
| 전체 초기화 | 1 | 2 | 0 | 가능 |
| 빈 범위 초기화 | 0 | 0 | 0 | 가능 |
| 객체 일부 삭제 실패 | 1 | 1 | 1 | 불가 |

개인 파티션 초기화 후 그룹 본문을 다시 읽었다. 전체 초기화는 `documents/`의 고아 객체를 정리했다. 부분 실패 시 `failed_stores=('objects',)`였으며, 재시도에서 남은 본문 1건을 제거했다. `documents/` 밖의 검증용 객체는 두 경우 모두 보존됐다.
