# DB Migrator 프로그램 리뷰

2026-12-01 · 5년차 DBA, 10년차 DBA, 시니어 개발자 관점의 서브 에이전트 리뷰 및 실DB 검증

코드 검색 결과 `watermark`, `checkpoint`, `resume`, `delete_missing_rows`, `TargetSafetyGuard`, `create_column_plan`, `target_ref_for`, `_run_incremental`로 전량·증분·검증·GUI가 공유하는 경로와 별도 경로를 추적했다.

**판정 — 운영 전환 보류.** 신규 대상으로 전량 이관하고 샘플을 검증하는 기본 경로와 양방향 수동 증분 upsert는 실DB에서 동작했다. 전량 재개에서 원본에 살아 있는 행을 잃었고, 운영 보호가 켜진 구성에서 CLI 데이터 이관이 대상 행을 삭제했다. 증분에서는 비즈니스 키 충돌로 기존의 다른 행이 갱신됐다. 실패와 누락이 종료 코드 0으로 보고된 경우도 있었다.

## 검증 환경과 범위

- Windows, Python 3.14.7, PySide6 6.11.1. 작업본은 `6e79f43`과 실행 시점의 로컬 변경을 포함한다. 기존 단위 테스트 **229개 통과**.
- PostgreSQL **17.12**와 MariaDB **11.4.10**을 임시 디렉터리와 `127.0.0.1`의 전용 포트에서 기동했다. 합성 데이터와 자체 생성 설정으로 CLI, 애플리케이션 서비스, 실제 PySide6 버튼을 실행했다. Docker 기반 기본 self-test는 엔진이 꺼져 종료돼 로컬 바이너리로 대체했다. [Embedded Postgres Windows 배포](https://www.npmjs.com/package/@embedded-postgres/windows-x64) · [MariaDB 배포 아카이브](https://archive.mariadb.org/)
- 장애는 대상 제약 조건 또는 제어 가능한 테스트 어댑터로 주입했다. GUI는 headless Windows에서 Qt offscreen으로 검증했다. 운영 서버, SSH 터널, 별도 MySQL Server, 배포 EXE, 장시간 부하와 동시 사용자 환경은 평가 범위 밖이다.

## 전량 이관 실DB 확인

| 시나리오 | 관측 결과 | 판정 |
| --- | --- | --- |
| PostgreSQL → MariaDB `dry-run → apply-ddl → migrate-data → validate` | 검토 직후 대상 0개 테이블. 이관 후 3행과 PK 존재. 원본·대상 건수 3/3 및 샘플 체크섬 일치. | 통과 |
| MariaDB → PostgreSQL 기본 타입 | 정수·문자열·날짜시간 테이블 1행, 건수와 샘플 체크섬 일치. | 통과 |
| PostgreSQL → MariaDB, 테이블 2개 병렬 쓰기 | 테이블별 12,500행, 총 25,000행. 배치 500행, 커밋 간격 2,500행. 대상 건수 및 검증 결과 일치. | 통과 |
| 보조 인덱스와 외래 키 | dry-run에 보조 인덱스가 표시됐지만 대상 생성 후 인덱스 계획은 0건. 외래 키를 켠 부모·자식 이관에서 후속 FK 적용도 0건. 제약이 없는 대상에 `validate`는 `matched`를 반환했다. | 실패 |
| MariaDB `BIT(1)` → PostgreSQL | 대상은 `boolean`으로 생성됐다. 두 행 모두 이관되지 않았고 체크포인트에 `boolean … expression is of type bytea`가 기록됐다. CLI는 0으로 종료했다. | 실패 |
| `sync` 재개 | 원본 PK `[1,2,3]`. 1번 커밋 뒤 2번에서 실패. 제약을 해제하고 `resume` 실행 후 대상은 `[2,3]`. CLI는 0으로 종료했다. | 실패 |
| 커밋 전 일반 이관 재개 | 배치 1, 커밋 간격 3. 2번 쓰기 실패 시 대상은 비어 있었지만 체크포인트는 1번 다음을 가리켰다. 재개 후 대상은 `[2,3]`. | 실패 |
| 운영 보호 구성 | 합성 대상에 `environment: production`과 기본 보호값 적용. dry-run 파일이 없을 때 DDL은 종료 코드 2로 차단됐다. 같은 설정의 `migrate-data(sync)`는 대상 PK 9를 삭제하고 0으로 종료했다. | 실패 |
| 잘못된 컬럼 타입과 `overwrite` | `target_type: nonsense`를 설정했는데도 `DROP`과 새 `CREATE`가 모두 성공했다. 대상의 기존 1행이 사라졌다. | 실패 |
| MariaDB 원본에서 `source.schema`를 생략한 `sync` | 원본 DB에 `items`가 있었지만 dry-run은 테이블 0개·경고 0개를 표시했다. DDL 실행은 대상의 `items`와 `extra`를 모두 삭제하고 0으로 종료했다. | 실패 |

## 증분 이관 실DB 확인

| 시나리오 | 관측 결과 | 판정 |
| --- | --- | --- |
| PostgreSQL → MariaDB, 정해진 시간 범위 | `[01-02, 01-03)`에 기존 1행 갱신과 신규 1행 삽입이 반영됐다. 종료 경계인 01-03 행은 다음 구간에서 처리됐다. | 통과 |
| 같은 범위 재실행 | 다시 2건 upsert로 집계됐고 대상의 PK 집합과 값은 유지됐다. 이 수치는 신규 삽입 건수와 구분해 읽어야 한다. | 통과 |
| MariaDB → PostgreSQL 증분 | 기본 타입과 PK로 기존 1행 갱신, 신규 1행 삽입을 확인했다. | 통과 |
| 지연 도착 및 NULL 워터마크 | 첫 구간 실행 뒤 01-02 값으로 추가한 행은 다음 구간에서 빠졌다. NULL 워터마크의 기존 행에 적용한 수정도 빠졌다. | 누락 재현 |
| 원본 DELETE | 원본에서 지운 행이 대상에 남았다. 제품 범위에서 자동 삭제는 제외하며, 현재 삭제 파일은 안내 문구만 담고 있다. | 명세 범위 |
| 대상의 다른 UNIQUE 제약과 충돌 | PK 2 신규 행이 대상 PK 1의 이메일과 충돌했다. 대상 PK 1의 내용이 신규 행 값으로 바뀌고 PK 2는 생성되지 않았다. 리포트는 1행 완료였다. | 실패 |
| 잘못된 워터마크와 최종 검증 불일치 | 없는 워터마크 컬럼의 리포트는 `failed`, 건수 불일치의 검증은 `mismatched`. 두 명령의 종료 코드는 모두 0이었다. | 실패 |

워터마크는 각 실행에 제공한 범위를 사용한다. 마지막으로 안전하게 완료한 범위를 다음 실행에 자동 인계하는 상태가 없으므로 표에 나온 것처럼 지연 도착을 놓칠 수 있다. 변경 시각이 실제 커밋 순서를 항상 보장하지 않는 환경에서는 고정 경계 사용만으로 정합성을 확보하기 어렵다. [증분 정책](../../02-prd.md#L209) · [증분 실행 서비스](../../src/db_migrator/application/service.py#L586) · [PostgreSQL 조건 생성](../../src/db_migrator/adapters/postgres.py#L944) · [삭제 안내 결과](../../src/db_migrator/reports/incremental_report.py#L268)

## 5년차 DBA — GUI·운영자 경험

실제 GUI에서 양쪽 연결 테스트, 스키마 로드, 2개 중 1개 선택, 쓰기 없는 검토, 대상명 확인, 기본 이관, 자동 검증을 완료했다. 선택한 테이블의 한글·NULL 포함 3행이 대상에 들어갔고 미선택 테이블은 생성되지 않았다. 원본·대상 연결을 독립적으로 확인할 수 있고, 테이블 매핑과 선택이 한곳에 보이며, DDL·배치·체크포인트 로그가 단계 단위로 이어지는 점은 작업 추적에 도움이 됐다.

| 우선순위 | 발견 사항과 개선 방향 | 근거 |
| --- | --- | --- |
| P1 | **증분 스위치가 실행을 연결하지 않는다.** 스위치 ON 상태에서 네 가지 모드의 실제 버튼을 눌러도 증분 진입은 0회였다. 실행 방식에 증분을 명시하고, 설정 유무와 테이블별 예외를 실행 전에 표시한다. | [실행 방식](../../src/db_migrator/gui/main.py#L149) · [버튼 분기](../../src/db_migrator/gui/main.py#L623) · [미연결 증분 경로](../../src/db_migrator/gui/main.py#L766) |
| P1 | **이전 검토가 다른 대상에 유효하다.** A를 검토한 뒤 연결 설정을 B로 전환해도 선택과 검토가 남았다. 합성 B의 이름을 확인하면 GUI 쓰기 게이트를 통과했다. 검토 승인에 원본·대상 식별자, 테이블·매핑·정책을 묶고 변경 시 무효화한다. | [설정 전환](../../src/db_migrator/gui/main.py#L1154) · [GUI 게이트](../../src/db_migrator/gui/main.py#L1804) · [파일 존재 검사](../../src/db_migrator/application/safety.py#L38) |
| P1 | **부분 실패가 준비 상태로 끝난다.** 두 테이블 중 하나 쓰기 실패를 주입하자 오류가 로그와 JSON에 남았지만 후속 단계가 실행되고 화면은 `준비됨`, 복구 버튼은 숨김 상태였다. 집계 상태와 실패 테이블을 결과 화면에 표시한다. | [기본 이관 후속 단계](../../src/db_migrator/gui/main.py#L845) · [완료 처리](../../src/db_migrator/gui/main.py#L1055) |
| P1 | **작업 중 창 닫기가 프로세스를 비정상 종료시킨다.** 지연된 워커 실행 중 창을 닫을 때 종료 코드 `0xC0000409`를 관측했다. 쓰기 작업의 영향을 확인할 수 있도록 종료 대기와 안전한 취소를 제공한다. | [Qt 이벤트 루프](../../src/db_migrator/gui/main.py#L49) · [작업 스레드](../../src/db_migrator/gui/main.py#L986) |
| P2 | **세로 공간과 완료 상태의 가시성이 부족하다.** 글꼴을 등록한 실DB 실행 창의 최소 높이가 1194px이었다. 768px 및 1040px 높이에서 실행 버튼의 위치는 y=917, 로그 하단은 y=1156이었다. 전체 스크롤 또는 접을 수 있는 연결 영역과 고정 실행 영역을 제공한다. | [레이아웃](../../src/db_migrator/gui/main.py#L224) · [실제 실행 화면](db-migrator-gui-run.png) |
| P2 | **설정 저장과 테이블 설정 응답이 불안정하다.** 기존 YAML을 연 채 배치를 10,000에서 10,123으로 바꾸면 확인 직후 10,000으로 돌아왔다. 750ms 메타데이터 지연을 주입하면 미리보기가 UI 스레드를 막았다. 적용한 설정의 출처를 명확히 하고 미리보기를 워커로 옮긴다. | [설정 재로딩](../../src/db_migrator/gui/main.py#L1154) · [동기 미리보기](../../src/db_migrator/gui/main.py#L1679) |
| P2 | **이관한 테이블에 여전히 `신규` 표시가 남는다.** 실DB에 테이블 생성과 행 반영을 확인한 뒤에도 테이블 목록은 이전 상태를 보여줬다. 실행 후 대상 상태를 갱신하거나 조회 시점을 표시한다. | [목록 갱신](../../src/db_migrator/gui/main.py#L1060) · [실제 실행 화면](db-migrator-gui-run.png) |
| P2 | **검색과 선택 범위가 다르다.** 검색 후 `전체 선택`이 가려진 행도 체크했다. 표시 행과 전체 목록 중 어느 범위를 선택하는지 버튼과 실행 요약에 드러나야 한다. | [선택 처리](../../src/db_migrator/gui/main.py#L1373) · [검색 필터](../../src/db_migrator/gui/main.py#L1514) |
| P2 | **취소와 보고서 보존에 일관성이 부족하다.** 검토 중 취소를 요청해도 검토가 완료됐고, 기본 이관 취소 경로에서는 실패 팝업 뒤 복구가 숨겨지는 경우가 있었다. 검토·증분·최종 검증은 각각 같은 파일명을 사용하므로 동일 출력 폴더에서 앞선 산출물을 덮어쓸 수 있다. | [취소 처리](../../src/db_migrator/gui/main.py#L1019) · [증분 후 검증](../../src/db_migrator/gui/main.py#L979) · [검증 결과 파일](../../src/db_migrator/reports/final_report.py#L13) |

## 10년차 DBA — 정합성·복구·전환

| 우선순위 | 발견 사항과 개선 방향 | 근거 |
| --- | --- | --- |
| P0 | **`sync` 재개가 정상 행을 삭제한다.** 재개는 저장 지점 이후만 읽고 새 임시 키 집합을 채운 뒤 전체 대상과 비교한다. 재개된 테이블의 전체 원본 키 집합을 확정하기 전에는 대상 삭제를 실행하지 않는다. | 실DB · [재개 커서와 동기화 상태](../../src/db_migrator/core/dml_migration.py#L250) · [삭제 실행](../../src/db_migrator/core/dml_migration.py#L395) |
| P0 | **CLI `sync` DML이 운영 보호를 우회한다.** 동일 합성 대상에서 DDL은 차단되고 DML 삭제는 실행됐다. 쓰기 모드를 기준으로 공통 보호 결정을 내려 CLI·GUI·재개·재시도가 같은 검사를 사용하도록 한다. | 실DB · [DDL 게이트](../../src/db_migrator/core/ddl_execution.py#L78) · [DML 진입점](../../src/db_migrator/application/service.py#L656) |
| P1 | **롤백된 행까지 재개 커서가 건너뛴다.** 배치 1이 미커밋일 때 배치 2 실패가 배치 1 이후 커서를 남겼다. 체크포인트는 마지막 내구성 있는 대상 커밋으로만 이동시킨다. PK가 없는 UNIQUE 대체 키도 SQL 정렬 키와 재개 술어를 일치시켜야 한다. `ORDER BY email,id`와 `WHERE id > …` 조합의 누락은 SQLite로 재현했다. | 실DB 및 SQL 재현 · [실패 체크포인트](../../src/db_migrator/core/dml_migration.py#L293) · [키 선택](../../src/db_migrator/schema/table_selection.py#L10) |
| P1 | **증분 실패의 미커밋 행이 다른 테이블과 함께 커밋된다.** 실패한 테이블의 쓰기 이후 성공한 테이블에서 커밋까지 진행하는 트랜잭션 더블로 확인했다. 실패 시 pending 데이터를 롤백하고 리포트는 처리 시도와 커밋된 행을 구분한다. | 코어와 트랜잭션 더블 · [증분 실행 루프](../../src/db_migrator/core/incremental.py#L66) · [쓰기·예외 처리](../../src/db_migrator/core/incremental.py#L126) |
| P1 | **MariaDB 증분이 다른 UNIQUE 키의 행을 덮어쓸 수 있다.** 실DB에서 이메일 충돌로 다른 PK의 payload가 바뀌었다. 설정된 이관 키와 달리 충돌하는 제약을 사전 검사하고 충돌 행을 실패로 보고한다. 같은 upsert를 쓰는 경로도 회귀 검증 대상으로 둔다. | 실DB · [MariaDB/MySQL upsert](../../src/db_migrator/adapters/mysql.py#L535) |
| P1 | **증분 구간의 누락이 자동 차단되지 않는다.** 범위가 수동이며 NULL과 지연 도착이 빠질 수 있다. 테이블별 완료 경계, 재처리 범위, 키 기반 대조를 제공하고 전환 마지막 구간은 쓰기 정지나 일관된 변경 원천을 전제로 검증한다. | 실DB · [워터마크 범위 적용](../../src/db_migrator/adapters/postgres.py#L537) |

## 시니어 개발자 — 실행 계약·설계

Core와 Qt·CLI의 의존성을 분리하고, DBMS 어댑터 및 스트리밍 배치·SQLite 체크포인트를 둔 구조는 실제 이관과 장애 주입 양쪽에 활용됐다. 지금의 핵심 문제는 명령별로 같은 대상과 동작을 다른 스키마·컬럼 계획으로 해석하고, 실행 결과를 호출자에게 충분히 전달하지 않는 데 있다.

| 우선순위 | 발견 사항과 개선 방향 | 근거 |
| --- | --- | --- |
| P0 | **잘못된 컬럼 설정에도 `overwrite`가 기존 데이터가 있던 대상 테이블을 재생성한다.** 공통 컬럼 계획이 가진 차단 사유와 생성 DDL을 DROP 전에 검증한다. dry-run도 정책이 적용된 같은 실행 계획을 보여줘야 한다. 기존 LONGTEXT 대상 예에서는 검토 SQL과 실제 TINYINT 생성 계획이 달랐다. | 실DB 및 계획 더블 · [DROP과 CREATE 순서](../../src/db_migrator/core/ddl_execution.py#L196) · [컬럼 계획 차단](../../src/db_migrator/schema/column_plan.py#L52) · [검토 계획](../../src/db_migrator/application/service.py#L243) |
| P0 | **MariaDB 원본 스키마를 생략하니 `sync`가 대상 테이블을 모두 삭제했다.** 모델은 MySQL/MariaDB에서도 생략 시 `public` 기본값을 사용한다. 실DB에서 원본에 존재하는 테이블도 대상 전용으로 분류됐다. 스키마 기본값을 DBMS별로 해석하고, 원본 범위를 확인하기 전에는 대상 전용 테이블의 DROP을 차단한다. | 실DB · [원본 스키마 기본값](../../src/db_migrator/config/models.py#L85) · [대상 전용 테이블 삭제 계획](../../src/db_migrator/core/existing_table_policy.py#L164) |
| P1 | **기존 대상 스키마가 인덱스·FK 적용과 구조 검증의 기준을 가린다.** CREATE 후 다음 단계가 실제 대상 메타데이터를 기준으로 계획해 아직 미생성된 보조 인덱스와 FK를 잃는다. 열 길이·NULL 허용의 차이도 건수 일치 시 구조가 맞았다고 판단할 수 있다. 소스에서 산출한 기대 스키마와 실제 상태를 분리한다. | FK·인덱스는 실DB, 열 구조는 서비스 더블 · [스키마 짝짓기](../../src/db_migrator/schema/schema_pair.py#L64) · [인덱스 적용](../../src/db_migrator/application/service.py#L338) · [검증 기준](../../src/db_migrator/application/service.py#L557) |
| P1 | **전량과 증분의 테이블·컬럼 매핑이 다르다.** 증분은 원본 컬럼·키를 그대로 전달하고 전량은 컬럼 계획을 사용한다. PostgreSQL의 테이블별 대상 스키마 지정도 두 경로에서 다른 참조로 이어지는 것을 확인했다. 데이터 실행 모드는 분리하고 컬럼·참조 해석은 공유한다. | 소스 및 계획 재현 · [전량·증분 어댑터 선택](../../src/db_migrator/application/service.py#L610) · [스키마 재지정](../../src/db_migrator/schema/schema_pair.py#L89) |
| P1 | **업무 실패와 리포트 생성 성공을 같은 상태로 반환한다.** 내부 테이블 실패·검증 불일치가 있어도 서비스가 `success=True`를 반환한다. 부분 성공, 검증 실패, 취소를 공통 결과로 전달하고 CLI 종료 코드와 GUI의 후속 단계가 결과를 반영하도록 한다. | 실DB 및 Qt · [서비스 결과](../../src/db_migrator/application/service.py#L573) · [CLI 종료 판단](../../src/db_migrator/cli/main.py#L169) |
| P1 | **지원 타입 선언과 실제 데이터 변환이 어긋난다.** MariaDB `BIT(1)`은 DDL상 PostgreSQL `boolean`으로 바뀌지만 쓰기 값이 바이트로 남는다. MySQL의 명시적 `int unsigned`가 overwrite의 CREATE 계획에서 `bigint`로 바뀌는 것도 확인됐다. 공통 타입과 물리 DDL 타입을 구분하고 쓰기 변환을 어댑터에서 검증한다. | BIT은 실DB, 명시 타입은 생성기 재현 · [공통 타입 매핑](../../src/db_migrator/schema/type_mapping.py#L292) · [PostgreSQL 값 변환](../../src/db_migrator/adapters/postgres.py#L923) · [타입 오버라이드](../../src/db_migrator/schema/column_plan.py#L360) |
| P2 | **검증 옵션과 감사 연결의 마무리가 부족하다.** `pk_range_checksum` 설정은 실행 분기에 연결되지 않았다. Windows에서 overwrite 감사 SQLite 연결은 즉시 닫히지 않아 임시 디렉터리 정리 중 WinError 32가 발생했다. 지원 설정과 구현을 맞추고 연결은 명시적으로 닫는다. | 코드 및 파일 잠금 재현 · [검증 분기](../../src/db_migrator/core/validation.py#L219) · [감사 저장소](../../src/db_migrator/core/overwrite_audit.py#L18) |

## 개선 순서와 재검증 기준

1. **파괴 작업 차단과 복구부터 수정.** 보호가 설정된 대상은 진입점과 무관하게 차단되어야 한다. 잘못된 컬럼 계획과 빈 소스 범위의 DROP 후보도 쓰기 전에 차단한다. 동일한 실패를 주입해 `resume` 및 `retry-failed` 뒤 원본·대상 PK가 정확히 `[1,2,3]`인지 확인한다.
2. **실행 계획과 결과를 통일.** 검토와 실행에서 대상 참조·DDL이 일치하고, 대상에 없는 보조 인덱스와 FK가 적용돼야 한다. 불일치·부분 실패 시 CLI 종료 코드와 GUI 단계가 업무 결과를 반영하고, 검토·이관·검증 파일은 각각 보존되어야 한다.
3. **증분 정합성과 조작 흐름을 보완.** 매핑된 키·컬럼, 다른 UNIQUE 충돌, NULL·지연 도착, 실패 후 다음 테이블 진행을 양방향 실DB에서 검증한다. GUI에서 증분 실행·취소·복구를 작은 해상도에서도 찾을 수 있어야 한다.

### 증분 운영 방식 두 가지

- **현재 워터마크 방식 보강 — 먼저 권장.** 기존 배치·어댑터를 활용하고 구간 재실행을 단순하게 유지한다. 원본 변경 시각 관리, 겹치는 재실행 범위와 사후 대조가 필요하다.
- **변경 로그 기반 CDC — 요구 시 별도 설계.** 트랜잭션 순서와 DELETE까지 추적할 수 있다. 로그 보존·권한·장애 복구 관리가 추가되므로 지속적인 변경 추적이 필요한 경우에 적합하다.

사이드이펙트 점검 결과, 검증용 DB 프로세스와 포트는 테스트 실행에 한해 사용했다. 제품 코드와 기존 설정에는 변경이 없다.
