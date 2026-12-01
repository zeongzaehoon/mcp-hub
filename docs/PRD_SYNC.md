# 운영 DB 로컬 동기화 (prd-sync)

운영 PostgreSQL·ClickHouse를 이 Mac의 로컬 DB로 4시간마다 가져옵니다. 운영 DB에는 아무것도 설치·변경하지 않고(복제 슬롯·재시작 없음) 짧은 읽기 쿼리만 보냅니다. 로컬 테이블은 원본 카탈로그를 보고 자동으로 만들고, 원본 컬럼이 바뀌면 따라갑니다.

## 1. 쓰는 법
```bash
make up                 # 기본 스택 — 이미 떠 있으면 생략
make sync-up            # = sync-init(로컬 복제본 비밀번호·볼륨) + 복제본 2개 + 워커 기동
make sync-status        # 테이블별 모드·적재 완료 여부·마지막 성공 시각, 다음 실행까지 남은 시간
make sync-now           # 4시간을 기다리지 않고 지금 실행
make sync-logs          # 워커 로그
make sync-rebuild T=public.orders   # blocked 테이블을 처음부터 다시 받기(아래 4절)
make sync-down          # 정지(복제본 데이터는 남음)
```
원본은 `env/secrets/prd-sync.env`(git 제외, 키 목록은 `env/secrets/prd-sync.env.example`)에 넣고 `make sync-up`을 다시 실행하면 적용됩니다.
```bash
PG_SOURCE_DSN=postgresql://ftg_sync:<비밀번호>@<rds 엔드포인트>:5432/<db>
PG_SCHEMAS=public
CH_SOURCE_DSN=https://ftg_sync:<비밀번호>@<clickhouse 호스트>:8443
CH_DATABASES=<db>
# 개인정보 컬럼은 아예 읽지 않음
PG_EXCLUDE_COLUMNS=public.users.email,public.users.phone
CH_EXCLUDE_COLUMNS=<db>.events.ip
# SSM 포트포워딩·배스천 터널로 붙을 때: DSN에는 실제 호스트 이름을 그대로 두고 터널 주소만 따로
PG_SOURCE_TUNNEL=host.docker.internal:15432
CH_SOURCE_TUNNEL=host.docker.internal:18443
```
- 운영 PostgreSQL은 `sslmode=verify-full`(인증서와 호스트 이름 검증)만 허용합니다. 생략하면 자동으로 붙고, RDS 인증서 묶음은 이미지에 들어 있습니다. ClickHouse는 `https`만 허용합니다. 터널을 써도 인증서는 DSN의 실제 호스트 이름으로 검증합니다.
- 평문 허용(`SYNC_INSECURE_HOSTS`)은 개발 데모(샘플 DB)용입니다. 운영 값에는 넣지 않습니다.
- 비밀번호의 특수문자는 URL 인코딩합니다(`@` → `%40`).

로컬 복제본(이 Mac에서만 접속, 비밀번호는 `env/secrets/replica.env`의 `REPLICA_PASSWORD`):

| | 주소 | 사용자 / DB |
|---|---|---|
| PostgreSQL | `127.0.0.1:55433` | `replica` / `prd` (스키마·테이블 이름은 원본과 같음) |
| ClickHouse | `127.0.0.1:58124`(HTTP), `59001`(native) | `default` (데이터베이스·테이블 이름은 원본과 같음) |

동기화 상태는 각 복제본의 `_prd_sync.tables`·`_prd_sync.runs`에 있습니다(`last_ok_at`이 비어 있으면 아직 한 번도 다 받지 못한 테이블).

## 2. 운영 DB에 미리 해 둘 것 (DBA, 재시작 불필요)
**PostgreSQL** — 읽기 전용 전용 계정. 컬럼 단위로 줄 수도 있습니다.
```sql
CREATE ROLE ftg_sync LOGIN PASSWORD '<임의 값>' CONNECTION LIMIT 1;
ALTER ROLE ftg_sync SET default_transaction_read_only = on;
ALTER ROLE ftg_sync SET statement_timeout = '15s';
ALTER ROLE ftg_sync SET idle_in_transaction_session_timeout = '10s';
GRANT USAGE ON SCHEMA public TO ftg_sync;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO ftg_sync;
GRANT pg_monitor TO ftg_sync;   -- 선택: 바쁠 때 건너뛰기(아래)를 켬
```
**ClickHouse** — `readonly = 2`(읽기 전용이지만 워커가 쿼리마다 거는 제한 설정은 허용)와 상한 제약. `readonly = 1`이면 제한 설정을 걸 수 없어 워커가 읽기를 거부합니다.
```sql
CREATE USER ftg_sync IDENTIFIED BY '<임의 값>'
  SETTINGS readonly = 2, max_threads = 1 MAX 1, max_execution_time = 15 MAX 15;
GRANT SELECT ON <db>.* TO ftg_sync;
GRANT SELECT ON system.processes TO ftg_sync;   -- 선택: 바쁠 때 건너뛰기
```

## 3. 운영 DB 부하를 막는 장치
| 장치 | 내용 |
|---|---|
| 주기 | 4시간마다(`SYNC_INTERVAL_HOURS`). 시작 시각을 복제본에 먼저 기록하므로 워커가 재시작·충돌해도 일찍 다시 돌지 않습니다 |
| 짧은 쿼리 | 배치마다 5초 제한(`SYNC_STATEMENT_TIMEOUT_S`). 작은 테이블 통째 복사와 같은 커서 값 묶음 읽기만 15초. 시간이 다 되면 운영 DB가 스스로 끊습니다 |
| 작은 배치 + 휴식 | 기본 5000행(`SYNC_BATCH_ROWS`), 배치가 걸린 만큼 쉼(`SYNC_PAUSE_RATIO=1`). 느려지면 배치를 줄입니다 |
| 테이블별 포기 | 한 테이블에서 시간 초과가 3번이면 그 테이블만 이번 회차에서 포기하고 다음 테이블로 갑니다(위치는 저장). 통째 복사가 시간 초과면 다시 시도하지 않고 건너뜁니다 |
| 긴 트랜잭션 없음 | PG는 autocommit·읽기 전용 세션: 스냅샷이 쿼리 하나보다 오래 살지 않아 VACUUM을 막지 않습니다. `lock_timeout=1s`, 병렬 워커 0 |
| 인덱스 순서로만 읽기 | PG 배치는 커서 인덱스를 순서대로 읽고, 같은 커서 값 묶음은 ORDER BY 없이 읽어 정렬이 생기지 않게 짰습니다. 그 위에 모든 쿼리 형태를 처음 쓰기 전에 `EXPLAIN`(실행 안 함)으로 확인해 큰 테이블의 순차 스캔·조건 없는 인덱스 전체 스캔·큰 정렬이 보이면 그 테이블을 건너뜁니다(통계 추정 기반이라 보조 장치) |
| 큰 테이블은 통째로 안 읽음 | 커서 인덱스(PG)나 정렬 키 맨 앞 커서(ClickHouse)가 없는 테이블은 행 수와 디스크 크기가 모두 작을 때만(10만 행·64MiB 이하, `*_FULL_COPY_MAX_ROWS`·`*_FULL_COPY_MAX_BYTES`) 통째로 복사합니다 |
| ClickHouse 쿼리 설정 | 모든 쿼리에 `max_threads=1`, `max_execution_time`, `timeout_overflow_mode=throw`(잘린 결과 금지), 낮은 `priority`, `log_comment='ftg-prd-sync'`. 시간 창 크기는 DateTime 하루·Date 31일로 제한하고, 빈 구간은 다음 값으로 바로 건너뜁니다 |
| 바쁠 때 멈춤 | 테이블마다 시작 전에 실행 중 쿼리가 PG 20개(`PG_BUSY_ACTIVE_MAX`), ClickHouse 10개(`CH_BUSY_QUERIES_MAX`)를 넘는지 보고, 넘으면 그 회차를 멈춥니다. 권한이 없으면 이 점검만 빠지고 위 장치는 그대로 |
| 큰 재적재는 사람이 결정 | 원본 컬럼이 바뀌면 로컬 테이블을 다시 받는데, 로컬에 100만 행(`SYNC_REBUILD_MAX_ROWS`) 넘게 있으면 자동으로 하지 않고 `blocked`로 둡니다. 운영 부하가 괜찮을 때 `make sync-rebuild T=...` |
| 식별 | PG `application_name=ftg-prd-sync`, ClickHouse `log_comment`. DBA가 `pg_stat_activity`·`system.query_log`에서 바로 찾고 끊을 수 있습니다 |

첫 적재는 테이블 전체를 위 속도로 나눠 읽으므로 큰 테이블은 여러 회차에 걸칠 수 있습니다(진행률은 `make sync-status`).

## 4. 테이블별 동작
**PostgreSQL**
| 모드 | 조건 | 동작 |
|---|---|---|
| incremental | PK + 커서 컬럼(`updated_at`, `modified_at`, `updated` 중, `PG_CURSOR_COLUMNS`; timestamp·timestamptz, date는 제외)에 btree 인덱스 | 커서 인덱스 순서로 배치를 읽어 PK로 upsert. 매 회차 저장 위치 아래 10분(`PG_LOOKBACK_MINUTES`)을 다시 읽어 늦게 커밋된 행을 잡고, 그다음 저장 위치 이후를 `now() + 1일`까지 읽음(미래 시각 행이 위치를 끌고 가지 않음). 한 커서 값이 배치 하나를 다 채우면(대량 UPDATE) 그 값의 행을 한 번에 읽고, 10만 행이 넘으면 키 목록을 먼저 받아 키로 나눠 읽음. 7일마다(`PG_RECONCILE_DAYS`) PK 인덱스를 훑어 원본에서 지워진 행을 지우고 놓친 행을 가져옴 |
| full | 위 조건이 없고 작은 테이블(통계가 없으면 디스크 1MiB 이하) | 한 번에 복사해 트랜잭션 안에서 교체(삭제 반영) |
| skipped | 그 밖 | 읽지 않음. 이유는 `make sync-status` |

enum·도메인·확장 타입 컬럼은 로컬에 `text`로 들어옵니다.

**ClickHouse**
| 모드 | 조건 | 동작 |
|---|---|---|
| incremental | Date/DateTime 커서 컬럼(`updated_at`, `event_time`, `created_at`, `timestamp`, `ts`, `date`)이 **정렬 키 맨 앞** | `now() - 10분`(`CH_LAG_MINUTES`)까지 시간 창 단위로 추가 복사. 창 크기는 `count()`로 조절. Date 커서는 끝난 날짜만. 받은 행 수가 센 행 수보다 적으면 그 창을 지우고 오류 |
| full | 그 밖의 작은 MergeTree | 그림자 테이블에 복사 후 `EXCHANGE TABLES`로 교체(수정·삭제 반영) |
| skipped | 큰 테이블(파티션 키에만 커서가 있는 경우 포함), MergeTree 외 엔진(View, Distributed 등) | 읽지 않음 |

로컬 테이블은 원본 엔진 정의에서 복제(Replicated/Shared)·TTL·스토리지 설정만 뺀 것입니다.

**자동으로 처리되는 경우**: 로컬 테이블이 없거나 원본 컬럼·키·모드가 바뀌면 그 테이블만 다시 만들고 처음부터 받습니다(큰 테이블은 위 `blocked`). 인덱스 재생성처럼 잠깐 건너뛴 테이블은 로컬 사본을 그대로 두고 다음 회차에 이어 받습니다. 복사 중 멈추면(시간 초과·재시작) 저장된 위치에서 이어 받고, ClickHouse는 끝나지 않은 창을 지운 뒤 다시 받아 중복을 막습니다.

## 5. 알려진 한계
| 한계 | 대응 |
|---|---|
| PG: 룩백(10분)보다 늦게 커밋된 **수정** | 그 행이 다음에 수정될 때 반영(reconcile은 행 존재 여부만 비교). 삽입은 주간 reconcile이 잡음 |
| PG: 커서 컬럼을 앱이 갱신하지 않는 테이블 | 수정이 안 보임. 트리거로 `updated_at`을 갱신해야 정확 |
| PG: 커서 값이 지금보다 하루 넘게 미래인 행(`infinity` 등) | 증분으로는 안 옴. 삽입은 주간 reconcile이 잡음 |
| PG·ClickHouse: 바쁜지 점검은 테이블 사이에만 | 큰 테이블 하나의 첫 적재 도중에는 다시 보지 않음(배치 제한·시간 초과 장치는 그대로) |
| ClickHouse incremental: 이미 지난 시각으로 나중에 넣은 행(백필), 수정·삭제 | 반영 안 됨. 필요하면 `make sync-rebuild` |
| 큰 테이블에 인덱스된 커서 컬럼이 없음 | skipped. 운영 DB에 `CREATE INDEX CONCURRENTLY`(재시작 없음, DBA 판단) |
| 통째 복사(최대 15초)가 진행 중일 때 운영에서 `ALTER TABLE` 마이그레이션 | 마이그레이션이 그 15초 동안 대기. 마이그레이션은 `lock_timeout`을 걸고 실행 권장 |
| 동기화 도중 복제본 조회 | MCP는 적재 중인 테이블을 거부합니다(8절). DB에 직접 붙으면 적재 중(`make sync-status`가 `loading`)인 테이블은 일부만 있음. 증분 중인 테이블은 직전 회차 + 일부 신규 행 |

## 6. 보안
- 복제본에는 **운영 데이터**가 들어옵니다. 개인정보 컬럼은 `*_EXCLUDE_COLUMNS`로 처음부터 가져오지 않고, FileVault를 켭니다.
- 워커는 복제본과 함께 전용 네트워크(`prd-sync`)에만 있습니다. 워커가 운영 DB로 나가야 해서 이 네트워크는 외부 통신이 열려 있습니다. MCP 서버(mcp-postgres·mcp-clickhouse)는 외부 통신이 없는 `prd-sync-read` 네트워크로 복제본에만 닿고 워커에는 닿지 않습니다. 포트는 127.0.0.1 전용, 비밀번호는 `make sync-init`이 무작위로 만듭니다(다른 컨테이너가 `host.docker.internal`로 이 Mac의 포트에 닿을 수 있어 공개된 dev 비밀번호를 쓰지 않음).
- MCP는 읽기 전용 계정 `mcp_reader`로만 복제본에 붙습니다(8절). LAN 모드에서는 MCP가 직원에게 평문 HTTP로 열리므로, 복제본 서버의 접근 권한(ServerAccess)은 운영 데이터를 봐도 되는 사람에게만 줍니다.
- 볼륨은 external이라 `make down`(-v)으로 지워지지 않습니다. 완전히 지우려면 `make sync-down && docker rm -f mcp-cluster-pg-replica-1 mcp-cluster-ch-replica-1 mcp-cluster-prd-sync-1 && docker volume rm prd-sync-pg prd-sync-ch` — 다음 적재는 운영 DB 전체를 다시 읽습니다.
- 로그·상태에는 비밀번호와 행 값(오류 메시지 속 `Key (...)=(...)` 등)을 남기지 않습니다.
- 이미지: 베이스 이미지 digest·uv 버전 고정(uv 0.13.4 미만 CA 권고 GHSA-hq85-5cpj-mr62 회피), RDS 인증서 묶음 체크섬 고정(AWS가 묶음을 바꾸면 빌드가 실패하므로 체크섬을 갱신), Python 의존성 버전 고정.

## 7. 개발
- `make test-sync`: 샘플 DB(pg-sample·clickhouse)를 원본으로 쓰는 테스트. 실제 복제본은 건드리지 않습니다.
- 데모: `env/secrets/prd-sync.env`에 샘플 DB를 `host.docker.internal:55432`·`:58123`으로 넣고 `SYNC_INSECURE_HOSTS=host.docker.internal`을 주면 컨테이너 전체 경로를 돌려볼 수 있습니다.

## 8. MCP에서 복제본 조회
복제본을 MCP 서버로 등록하면 질의마다 `_prd_sync` 상태를 보고 답합니다(코드: `libs/common/mcpcluster_common/syncstate.py`, 각 서버의 `freshness.py`). 바인딩에 별도 설정은 없고, 연결한 DB에 `_prd_sync` 상태가 있으면 복제본으로 봅니다.

| 질의가 참조하는 테이블 | 응답 |
|---|---|
| 적재 완료 | 그대로 실행하고 결과에 `sync.as_of`(테이블별 마지막 동기화 시각)와 `sync.next_refresh`를 붙임 |
| 첫 적재·재적재 중 | `not ready:`로 거부. 진행률(받은 행 / 원본 추정 행)과, 이번 회차에서 적재 중이면 처리 속도로 계산한 예상 완료 시각, 아니면 다음 회차 시각을 알려 주고 그 뒤에 다시 물어보라고 안내 |
| 동기화 대상에서 빠짐(load guard) | 거부("not copied from production") |
| `blocked`(재적재 대기) | 이전 사본이 있으면 실행하고 경고를 붙임, 없으면 거부 |
| 상태에 없는 테이블, 상태가 없는 일반 DB | 지금과 같이 동작 |

- `list_tables`·`describe_table`은 거부하지 않고 테이블별 상태 한 줄(`complete, as of …` / `loading (42%: …)`)을 `sync`에 붙입니다.
- `run_insert`·`run_update`·`run_delete`는 복제본에서 항상 거부합니다(다음 동기화가 덮어씀).
- 상태 테이블은 있는데 읽을 수 없으면 거부합니다(fail-closed). 사용자 SQL로는 `_prd_sync`(PostgreSQL 스키마, ClickHouse `<접두어>_prd_sync` DB)를 읽을 수 없고, 응답에는 상태의 `detail`(오류 원문)을 넣지 않습니다.
- ClickHouse column 모드(여러 회사가 한 테이블을 나눠 씀)에서는 행 수를 빼고 진행률(%)만 알려 줍니다. 테이블 전체 행 수는 다른 회사 데이터까지 포함하기 때문입니다.
- 시각은 ISO 8601(UTC 오프셋 포함)입니다. 예상 완료 시각은 이번 회차의 처리 속도로만 계산하므로, 회차가 중간에 멈추면(부하 보호) 다음 회차로 넘어갑니다.

등록 방법(콘솔 → 서버 추가, `make sync-up` 이후):
- PostgreSQL: DSN `postgresql://mcp_reader:<MCP_READER_PASSWORD>@pg-replica:5432/prd`, 바인딩은 `database` 모드 `prd` 또는 `schema` 모드(원본 스키마 이름).
- ClickHouse: DSN `http://mcp_reader:<MCP_READER_PASSWORD>@ch-replica:8123/<접두어+원본 DB>`, 바인딩은 `database` 모드(복제본 DB 이름).
- 비밀번호는 `env/secrets/replica.env`의 `MCP_READER_PASSWORD`(`make sync-init`이 생성). PostgreSQL 계정은 워커가 시작할 때 만들고 기존·이후 스키마에 SELECT를 줍니다(`default_transaction_read_only=on`). ClickHouse 계정은 `deploy/docker/ch-replica.mcp-reader.xml`(`GRANT SELECT, SHOW ON *.*`)로 선언합니다.
- 한 ClickHouse에 접두어가 다른 복제본이 여럿이면 DB 이름에 맞는 가장 긴 접두어의 상태를 씁니다.
