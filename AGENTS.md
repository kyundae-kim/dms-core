# Repository Guidelines

## 프로젝트 구조

- `dms/sdk/`에는 DocMesh의 동기·비동기 SDK와 팩터리가 있습니다. 공개 API는 `from dms import ...`로 가져오세요.
- `dms/domain/`은 문서 모델과 저장소 인터페이스를 정의합니다. `dms/infrastructure/`는 SQLite, PostgreSQL, MinIO 어댑터를 제공하며, 데이터베이스 엔진과 MinIO 클라이언트는 호스트 애플리케이션이 전달합니다.
- `test_dms/`에는 테스트와 공용 테스트 대역이 있습니다. 사용 예시는 `README.md`, 제품 요구사항은 `docs/prd.md`, 소프트웨어 요구사항은 `docs/srs.md`를 참고하세요.

## 로컬 개발

저장소 루트에서 Python 3.14와 `uv`를 사용하세요. 처음 체크아웃했다면 가상 환경을 만들고 `pyproject.toml`에 정의된 런타임 및 개발 의존성을 설치하세요.

```sh
uv venv --python 3.14
uv pip install -r pyproject.toml --group dev
```

체크아웃한 소스에서 SDK를 실행하세요. `uv run --no-project ruff check dms test_dms`로 린트 검사를 실행하고, `uv run --no-project ruff format --check dms test_dms`로 코드 형식을 확인하세요.

## 개발 컨테이너

VS Code의 Dev Containers 환경을 제공.

- MinIO API는 `minio:9000`, 콘솔은 `minio:9001`에 있습니다. 서비스 정의는 `.devcontainer/docker-compose.minio.yml`에 있습니다.
- PostgreSQL은 `postgres:5432`에서 `dms` 데이터베이스를 제공하며, pgAdmin은 `pgadmin:80`에 있습니다. 서비스 정의는 `.devcontainer/docker-compose.postgres.yml`에 있습니다.

이 주소들은 개발 컨테이너와 서비스가 공유하는 Compose 네트워크에서 사용합니다.

## 코딩 스타일

들여쓰기는 공백 4칸을 사용하세요. 모듈과 함수 이름은 `snake_case`, 클래스 이름은 `PascalCase`로 작성하세요. 기존 타입 표기 방식을 따르고 import 문은 모듈 상단에 두세요. 데이터베이스 접근에는 SQLAlchemy ORM 모델과 세션을 사용하세요. 런타임 의존성은 `pyproject.toml`에 직접 선언하고, 호출자가 기본값을 바꿀 수 있는 옵션은 키워드 매개변수로 명시하세요.

## 테스트

pytest와 pytest-asyncio를 사용하세요. 테스트 파일은 `test_*.py`, 테스트 함수는 `test_*` 형식으로 이름을 붙이세요. 파티션 격리와 동기·비동기 동작의 일관성을 포함해 공개 SDK 계약을 검증하세요. 문서만 수정한 경우에는 링크와 예시를 확인하세요.

- `uv run --no-project python -m pytest test_dms -m "not integration" -q`로 외부 서비스에 의존하지 않는 테스트를 실행하세요.
- `uv run --no-project python -m pytest test_dms -m integration -v`로 실제 저장소에 연결하는 통합 테스트를 실행하세요.

MinIO와 PostgreSQL이 실행된 후 개발 컨테이너 터미널에서 통합 테스트 명령을 실행하세요.

## 커밋과 풀 리퀘스트

커밋 제목은 `Refactor SDK metadata handling`처럼 짧은 명령형으로 작성하세요. 풀 리퀘스트에는 변경 내용과 영향을 설명하고, 관련 이슈가 있다면 링크를 첨부하세요. 실행한 검증 항목도 기록하세요.
