# Document Management Service

호스트 애플리케이션이 제공하는 문서 정보 저장소와 본문 저장소로 문서를 등록·조회·삭제·복구하는 Python SDK입니다. 동기와 네이티브 비동기 API를 제공합니다.

`dms`는 독립 실행형 API 서버가 아니라 다른 프로젝트에서 import 해서 사용하는 라이브러리입니다.

## Installation

```bash
uv add dms-core
```
## Quick start

호스트 애플리케이션이 생성한 SQLAlchemy Engine과 MinIO client를 `DocumentManagementSDKFactory`에 전달하는 방식으로 조립합니다. SDK는 저장소 연결이나 인프라 client를 생성하지 않습니다.

SQL dialect에 맞는 adapter와 업로드 작업 저장소는 자동으로 조립됩니다.

```python
from dms import DocumentManagementSDKFactory, DocumentPartition, UploadDocumentRequest

sdk = DocumentManagementSDKFactory(
    engine=engine,
    minio_client=minio_client,
    bucket_name="documents",
).create()
partition = DocumentPartition.personal("user-123")
result = sdk.upload_document(
    UploadDocumentRequest(
        content=b"hello world",
        filename="hello.txt",
        content_type="text/plain",
    ),
    partition=partition,
)
```

`document_id`를 생략하면 문서 정보 저장소의 데이터베이스 자동 증가 식별자가 등록 시 발급되어 결과에 반환됩니다. 호출자가 `document_id`를 지정한 경우에는 해당 식별자를 그대로 사용합니다.

업로드 요청의 `metadata`는 호출자가 문서와 함께 보존하는 애플리케이션 소유의 부가 정보입니다. DMS는 그 형식, 업무 스키마, 보안, 정규화 및 직렬화 규칙을 정의하거나 검증하지 않으며, 제공된 값을 문서 정보에 연결해 저장하고 반환합니다. 해당 값의 보안 및 외부 직렬화 가능성은 호출자가 책임집니다.

주입된 저장소와 연결의 생성·readiness 확인·종료는 호스트 애플리케이션 또는 별도 인프라 통합 계층이 담당합니다. SDK는 호출자가 제공한 저장소를 종료하지 않습니다.

## 문서 파티션과 접근 제어 책임

- 모든 문서는 `personal` 또는 `group` 중 정확히 하나의 파티션에 속합니다.
- 일반 문서 등록·조회·목록·본문·삭제·복구 작업에는 `partition=`을 필수로 전달합니다. 업로드 요청 안에 파티션을 중복해서 넣지 않습니다.
- 개인 파티션에는 호스트의 사용자 식별값을, 그룹 파티션에는 호스트의 그룹 식별값을 사용합니다. 식별값은 비어 있지 않은 불투명 문자열입니다.
- DMS는 전달받은 파티션을 문서 정보, 본문 경로, 커서, 멱등성 작업, 삭제 및 복구의 관리 범위로 사용합니다. 같은 식별값이어도 `personal`과 `group`은 서로 다른 파티션입니다.
- 인증과 그룹 구성원 확인은 호스트 애플리케이션이 수행합니다. DMS는 사용자·그룹 디렉터리나 구성원 정보를 저장·관리하지 않습니다.
- 호스트는 `DocumentAccessPolicy`와 호출별 `AccessContext`를 제공하여 문서 작업의 접근 제어를 DMS에 위임할 수 있습니다. 정책이 제공되면 DMS는 등록·조회·목록·본문·삭제·복구·초기화 작업 전에 정책을 실행합니다.
- `AccessContext`의 사용자·그룹·역할 값은 호스트가 인증하고 구성원 관계를 해석한 뒤 전달하는 불투명한 값입니다. DMS는 해당 값의 진위를 재검증하지 않습니다.
- `access_policy`가 없는 기존 조립은 현재와 같은 신뢰 파티션 동작을 유지합니다. 외부 요청자가 SDK를 직접 호출할 수 있는 경우에는 호스트가 정책을 반드시 주입해야 합니다.
- 다른 파티션에만 존재하는 문서를 단건 조회·삭제하거나 문서 정보가 필요한 단건 복구를 실행하면 `DocumentNotFoundError`가 발생합니다. 접근 정책이 제공된 경우 정책의 거부 결과는 `AccessDeniedError`로 구분됩니다.
- 문서 목록과 복구 대상 목록은 다른 파티션의 항목을 페이지 제한 전에 제외합니다. 문서 점검은 실제 부재와 다른 파티션을 구분하지 않고 문서 정보 없음 결과를 반환하며, 다른 파티션에서 커서를 재사용하면 `ValidationError`가 발생합니다.
- 이 변경은 이전 사용자 범위 스키마, 본문 경로, 커서 및 멱등성 기록과 호환되지 않습니다. 기존 데이터 이전은 제공하지 않으므로 새 빈 스키마와 저장 범위로 시작해야 합니다.

### 호스트 제공 접근 정책

- `DocumentAccessPolicy.allows(operation=..., context=..., metadata=...)`는 호스트의 인증·구성원 확인 결과를 바탕으로 작업 허용 여부를 반환합니다.
- `metadata`는 항상 공개 문서 정보이며 `storage_key`를 포함하지 않습니다. 업로드, 목록, 데이터 초기화처럼 특정 문서가 없는 작업에서는 `None`입니다.
- 정책이 `False`를 반환하거나 판정 중 오류가 발생하면 `AccessDeniedError`가 발생합니다. 정책 오류의 상세 내용은 외부 오류 메시지에 노출되지 않습니다.
- 논리 삭제와 완전 삭제는 각각 `document.delete`와 `document.hard_delete` 작업으로 정책에 전달되어 서로 다른 권한을 부여할 수 있습니다.
- 정책 규칙의 저장·변경, 사용자 인증, 그룹 구성원 추가·삭제는 호스트 애플리케이션의 책임입니다. DMS는 정책을 실행하고 결과를 문서 작업에 적용하는 역할만 담당합니다.

## Public API overview

공개 API는 package root의 export와 공개 계약 테스트를 기준으로 관리합니다.

기본 import 경계는 `from dms import ...`입니다. 요구사항별 검증 결과는 [검증 기록](harness/VERIFICATION.md)에 있습니다.

## Integration boundary

- 저장소 연결 생성, 환경변수 해석, database 준비, readiness 및 운영용 health endpoint는 호스트 애플리케이션 또는 별도 인프라 패키지가 담당합니다.
- `DocumentManagementSDKFactory.create()`에는 호스트가 생성한 동기 SQLAlchemy `Engine`과 MinIO client를 전달합니다. 이미 구현한 저장소는 `DefaultDocumentManagementSDK`에 직접 주입할 수 있습니다.
- SDK 조립 시 지정한 MinIO bucket이 없으면 SDK가 생성하며, 생성한 bucket을 자동으로 삭제하지 않습니다.
- 주입된 저장소 연결과 버킷의 수명은 호스트가 관리합니다.
- SDK가 문서 처리 중 직접 연 파일·본문 스트림은 SDK가 닫고, 호출자가 제공한 스트림과 출력 대상은 닫지 않습니다.

### 비동기 SDK

`sqlalchemy.ext.asyncio.create_async_engine()`으로 생성한 엔진과 MinIO 클라이언트를 `AsyncDocumentManagementSDKFactory`에 전달합니다. PostgreSQL은 `postgresql+asyncpg`, SQLite는 `sqlite+aiosqlite`를 사용할 수 있습니다. MinIO의 블로킹 작업은 작업 스레드에서 실행합니다. 동기 SDK에서 만든 문서·객체·업로드 기록은 같은 스키마와 버킷에서 읽을 수 있습니다.

```python
from dms import AsyncDocumentManagementSDKFactory, AsyncUploadDocumentStreamRequest
from dms import DocumentPartition


async def register_and_read(engine, minio_client, reader, size, sink):
    sdk = await AsyncDocumentManagementSDKFactory(
        engine=engine,
        minio_client=minio_client,
        bucket_name="documents",
    ).create()
    partition = DocumentPartition.personal("user-123")
    result = await sdk.upload_document_stream(
        AsyncUploadDocumentStreamRequest(
            stream=reader,
            size=size,
            filename="report.pdf",
            content_type="application/pdf",
        ),
        partition=partition,
    )
    async with await sdk.get_document_content_stream(
        result.document_id, partition=partition
    ) as content:
        async for chunk in content:
            await sink.write(chunk)
    return result
```

- `reader`는 `await reader.read(size)`로 바이트를 제공하는 호출자 소유 입력입니다. 이미 구현한 비동기 저장소는 `AsyncDocumentManagementSDK.from_async_components()`에 주입할 수 있습니다.
- 비동기 접근 정책은 `AsyncDocumentAccessPolicy`의 `allows()`로 구현하고 호출별 `AccessContext`를 전달합니다.
- 목록과 복구 대상 전체는 `async for`로 `iter_documents()`와 `iter_recovery_candidates()`를 순회할 수 있습니다.
- SDK가 연 본문은 소진·읽기 실패·읽기 취소 시 정리합니다. 조기 종료에는 `async with` 또는 `await stream.aclose()`를 사용합니다.
- 접근 판정 뒤 시작한 변경 작업이 취소되면 저장 작업과 실패 정리를 마친 뒤 `CancelledError`를 전달합니다. 재호출 시 문서나 업로드 상태를 확인할 수 있습니다.

### 검색, 휴지통과 버전

- `search_documents(partition=..., filename=..., metadata=...)`는 파일명을 대소문자 구분 없이 부분 일치시키고, 지정한 모든 메타데이터 키의 JSON 값을 일치시킵니다. 다음 페이지에는 `next_cursor`와 같은 검색 조건을 전달합니다.
- `get_document_extra_metadata()`로 호출자 메타데이터를 읽고, `update_document_extra_metadata(metadata=...)`로 키를 추가하거나 바꾸며, `delete_document_extra_metadata(keys=...)`로 선택한 키를 삭제합니다.
- 논리 삭제는 본문과 버전을 유지한 채 휴지통으로 이동합니다. 비동기 `list_trash()`에서 조회하고 `restore_document()`로 복원할 수 있습니다. 완전 삭제는 모든 버전의 정보와 본문을 제거합니다.
- `list_document_versions()`와 `get_document_version()`으로 버전 정보를 조회합니다. `get_document_version_content()`와 `get_document_version_content_stream()`으로 이전 본문을 읽습니다. 이전 버전을 복원하면 그 본문과 메타데이터를 사용하는 새 버전이 추가됩니다.
- 기존 문서는 첫 버전으로 읽을 수 있습니다. 저장소 포트를 직접 구현하는 호스트는 이력에 `AsyncVersionMetadataStore`, 업로드 정리에 `AsyncRecoverableUploadOperationStore`를 사용합니다.

```python
async def update_report(sdk, document_id, partition, revised_content):
    await sdk.update_document_extra_metadata(
        document_id, partition=partition, metadata={"category": "report"}
    )
    version = await sdk.upload_document_version(
        document_id, partition=partition, content=revised_content
    )
    await sdk.soft_delete_document(document_id, partition=partition)
    await sdk.restore_document(document_id, partition=partition)
    return await sdk.get_document_version(document_id, version.number, partition=partition)
```

### 중단된 업로드 복구

영속 멱등성 키가 있는 바이트 등록은 `get_upload_operation()`으로 확인합니다. 동일한 파티션·범위·키로 `reconcile_upload_operation()`을 호출하면 대상 상태와 본문·메타데이터 상태를 미리 확인할 수 있습니다. `dry_run=False`로 실행하면 커밋된 작업을 확정하거나 중단된 작업을 다시 시도할 수 있게 정리합니다. `requires_abandoned`가 참이면 이전 작업자가 종료됐음을 확인하고 `abandoned=True`를 전달합니다. 재등록에는 같은 키와 요청을 사용합니다.

## 공개 문서 정보와 삭제 조회

- 업로드, 일반 문서 정보 조회, 목록 및 커서 페이지는 파티션 정보는 포함하고 내부 저장 위치는 제외한 `PublicDocumentMetadata`를 반환합니다.
- 저장 위치가 필요한 복구·관리 작업만 `get_internal_document_metadata()`를 명시적으로 사용해야 합니다.
- 일반 단건·목록·검색은 논리 삭제 및 삭제 진행 상태의 문서를 숨깁니다. 삭제 상태는 휴지통, `get_internal_document_metadata()`, 복구 API에서 확인합니다.
- 삭제된 문서의 본문 및 본문 스트림 조회는 `DocumentDeletedError`를 발생시킵니다.
- `PublicDocumentMetadata.to_dict()`는 v0.6 호환 필드명을 유지하고, 외부 응답용 `to_public_dict()`는 부가 정보를 `metadata` 필드로 노출합니다. 부가 정보의 외부 직렬화 가능성은 호출자가 책임집니다.
- `PublicDocumentMetadata.json_schema()`와 `model_json_schema()`는 공개 문서 정보의 필드 구조를 설명합니다. `metadata`의 속성은 호출자가 정의합니다.
- 모든 `DmsError` 하위 오류는 안정적인 `code`, 상위 `category`, `retryable` 값을 제공합니다. 문서 관련 오류는 가능한 경우 `document_id`도 제공합니다.
- `DocumentContentStream`은 컨텍스트 관리자로 사용할 수 있습니다. `iter_chunks_closing()`은 정상 소진, 읽기 오류 및 반복자 명시 종료에서 SDK 소유 스트림을 정리합니다.

## 목록 페이지네이션

- `list_documents(partition=..., cursor=None, limit=100, status=None)`는 기본 목록 API이며 `DocumentPage`를 반환합니다.
- 다음 페이지는 반환된 `next_cursor`를 같은 파티션, 상태 필터 및 페이지 크기로 전달하여 조회합니다. 마지막 페이지에서는 `next_cursor`가 `None`입니다.
- 커서는 파티션 종류·식별값, 상태 필터 및 페이지 크기에 결합됩니다. 변조된 커서나 다른 조건에 재사용한 커서는 `ValidationError`로 거부됩니다.
- 목록 조회는 커서 방식만 지원합니다. 기존 오프셋 기반 목록 API는 제거되었습니다.

## 전체 데이터 삭제와 신규 적재 초기화

- `clear_all_data()`는 DMS가 관리하는 문서 본문(`documents/` prefix), 모든 버전의 정보 및 업로드 작업 기록을 완전 삭제하고 `DataResetResult`로 저장소별 삭제 건수를 반환합니다. 문서 정보가 없는 고아 본문도 함께 정리합니다.
- `initialize_for_data_load()`는 같은 범위를 비운 뒤 새 데이터 적재를 시작할 수 있는 빈 상태를 반환합니다. 이미 빈 상태에서 호출해도 성공하는 멱등 작업입니다.
- `clear_partition_data(partition=...)`와 `initialize_partition_for_data_load(partition=...)`는 지정된 파티션의 문서 정보, 본문 및 업로드 작업 기록만 정리합니다.
- 전체 범위와 파티션 범위는 별도 관리 작업입니다. 일반 문서 작업에서 `partition=None`을 전체 범위로 해석하지 않습니다. 접근 정책이 제공되면 해당 관리 작업에도 정책이 적용되며, 정책이 없으면 호출자가 실행 권한을 보장해야 합니다.
- 문서 정보 저장소, 문서 본문 저장소 및 업로드 작업 저장소는 분산 트랜잭션으로 묶이지 않습니다. 한 저장소가 실패해도 나머지 저장소 정리를 시도하며, 전체 완료가 되지 않으면 부분 삭제 건수와 `failed_stores`를 가진 `DataResetError`를 발생시킵니다. 이때 `error.result.ready_for_data_load`는 `False`입니다.

## 업로드와 본문 스트리밍

- 업로드는 메모리 바이트, 파일 경로 및 정확한 크기를 선언한 바이너리 스트림을 받습니다. 파일 경로는 SDK가 열고 닫으며, 제공된 스트림은 호출자가 관리합니다.
- 스트림 등록은 선언된 양수 크기까지 읽은 뒤 입력이 끝났는지 확인합니다. 일찍 끝나거나 여분의 데이터가 있으면 생성된 객체를 정리하고 `ValidationError`를 반환합니다. 최대 파일 크기는 조립 시 설정한 공통 정책으로 적용합니다.
- 새 등록 시 내부 저장 키는 등록 시도별로 발급됩니다. 관리·복구에 필요한 키는 문서 정보에서 조회할 수 있습니다.
- 본문은 `get_document_content_stream(...)`에서 청크로 읽습니다. 조기 종료에는 컨텍스트 관리자 또는 동기의 `close()`와 비동기의 `aclose()`를 사용합니다.

### 업로드 API 축소 이전 안내

- 크기를 알 수 없는 입력은 파일 등으로 크기를 확정한 뒤 등록합니다.
- `UploadDocumentStreamRequest` 및 `AsyncUploadDocumentStreamRequest`에는 정확한 `size`를 제공합니다.

## v0.4 공개 반환값 이전 안내

- 기존 `result.storage_key` 사용 코드는 관리 작업에 한해 `sdk.get_internal_document_metadata(result.document_id, partition=partition).storage_key`로 이전해야 합니다.
- 기존 일반 조회와 목록에서 `storage_key`를 읽던 코드는 공개 반환값에서 해당 필드를 제거해야 합니다.
- 내부 저장 위치를 외부 응답이나 업무 메타데이터로 전달하지 말고, 명시적 관리·복구 경로 안에서만 사용해야 합니다.

## Document guide

- [개발 목표와 요구사항](harness/GOAL.md)

## Integration tests

저장소 adapter와 실제 외부 서비스 readiness 검증은 호스트 애플리케이션 또는 별도 인프라 패키지의 책임입니다. 이 저장소의 핵심 테스트는 포트 구현 대역을 주입하여 문서 서비스 계약을 검증합니다.
테스트가 Docker Compose를 생성하거나 실행하지 않습니다.

Factory가 실제 PostgreSQL·MinIO client를 통해 문서를 등록하고 조회하는 통합 테스트를
제공합니다. MinIO bucket은 SDK 조립 과정에서 없으면 생성되며, 테스트는 전용 bucket과
고유 문서 ID를 사용하고 종료 시 생성한 자원을 정리합니다.

```bash
# 기본 테스트(통합 테스트 제외)
uv run pytest test_dms -m "not integration" -q

# 사전에 실행 중인 PostgreSQL·MinIO를 사용하는 Factory 통합 테스트
uv run pytest test_dms/test_sdk_factory_integration.py -m integration -v

# 전체 테스트
uv run pytest test_dms -q
```

## Out of scope

현재 범위 밖 항목:
- 인증 helper
- presigned URL 발급
- 문서 검색/필터링
- 독립 실행형 작업 처리 서비스
- 메시지 브로커 연계 API
- 사용자 인증 및 인증 토큰 검증
- 사용자·그룹·구성원 정보와 접근 정책 규칙의 저장·관리
- PostgreSQL·SQLite·MinIO client 생성 및 client lifecycle 관리
- 인프라 readiness 또는 운영용 health endpoint
