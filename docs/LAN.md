# 사내망(LAN) 모드

운영자 Mac 한 대에서 띄운 스택을 같은 사내 Wi-Fi의 직원이 MCP로 쓰는 방법입니다. 운영(ECS)은 [DEPLOY.md](DEPLOY.md), 고객 연결은 [CLIENTS.md](CLIENTS.md)를 보세요.

## 1. 운영자

### 기동
```bash
(cd ~/dev/aws-local && docker compose up -d)
make lan-up        # = lan-init(시크릿 생성) + compose up(LAN overlay) + lan-status
make lan-status    # 직원에게 줄 주소와 LAN 이름·IP 도달 여부
make lan-smoke     # LAN 주소로 전 과정 점검(아래)
```
- 주소: `http://<Mac 이름>.local:19000` (콘솔), `http://<Mac 이름>.local:19000/mcp` (MCP). Mac 이름은 `scutil --get LocalHostName`.
- 공개 포트는 지금처럼 nginx `gateway` 19000 하나입니다. Redis·샘플 DB·aws-local은 127.0.0.1 전용 그대로입니다.
- `docker-compose.lan.yml`이 바꾸는 것: 콘솔을 Vite 개발 서버 대신 **정적 빌드**(ECS와 같은 `serve` 이미지)로 제공(개발 서버는 소스·설정·e2e 픽스처를 그대로 내줌), API는 같은 origin 호출(어느 호스트 이름으로 접속해도 동작), 모든 서비스 `restart: unless-stopped`(Docker가 다시 뜨면 스택도 복구).
- LAN 모드에서는 `make up` 대신 `make lan-up`을 씁니다. `make up`으로 다시 올리면 overlay가 빠져 개발 서버 콘솔이 됩니다. 콘솔 화면을 고친 뒤에는 `make lan-up`으로 다시 빌드해야 반영됩니다.

### 점검 (`make lan-smoke`)
LAN IP로 접속해 직원이 겪는 경로를 그대로 확인합니다: 헬스·콘솔(IP와 `.local` 이름 모두), dev 마스터 비밀번호 거부, 키 없는 `/mcp`·`/metrics` 401, loopback 전용 포트(Redis·샘플 DB·DynamoDB·MinIO 등)가 LAN에서 닫힘, 비밀번호 없는 직원 계정 → 서버 접근 → 키 → MCP 조회 성공, 키 정지 즉시 차단.
점검용 회사 `lan-smoke`(샘플 `acme` 스키마)가 하나 남으며 끝나면 정지 상태입니다. 재부팅·Docker 재시작 직후에도 기동을 기다렸다가 돌아갑니다.

### 시크릿
추적되는 `env/*.env`의 dev 비밀번호·JWT 키는 저장소를 본 누구나 압니다. `make lan-init`(lan-up이 먼저 실행)은 `env/secrets/`(gitignore, 0600)에 비어 있는 키만 난수로 채웁니다: `JWT_SECRET`, `TENANT_SECRET_KEY`, `METRICS_TOKEN`, `REDIS_PASSWORD`, `MASTER_PASSWORD`, `SSO_HANDOFF_SECRET`. 기존 값은 바꾸지 않으므로 다시 실행해도 세션·키가 유지됩니다.
- **마스터 비밀번호**: `env/secrets/backend.env`의 `MASTER_PASSWORD`. 콘솔 첫 로그인 후 운영자 개인 계정을 만들어 쓰는 것을 권장합니다.
- DynamoDB에 이미 dev 키로 암호화된 데이터가 있으면 `lan-init`은 아무것도 쓰지 않고 멈춥니다(새 `TENANT_SECRET_KEY`로는 저장된 DSN을 못 읽음). 메시지의 두 선택지 중 하나를 고르세요.
- `make e2e`는 이 값들과 무관하게 dev 값으로 돕니다(`docker-compose.e2e.yml`이 고정).

### 직원 등록 (콘솔)
회사 → 사용자 → 서버 접근(허용 도구) → API 키 순서입니다. 키는 직원 본인 명의로 발급하고, 발급 화면에서 한 번만 보이는 키를 직원에게 직접 전달하세요(메신저 채널·메일 본문에 남기지 않기).
- 퇴사·분실: 키 또는 사용자를 정지하면 즉시 끊깁니다.
- 키 scope는 필요한 서버만으로 좁히세요.
- 직원(member) 계정은 비밀번호 없이 만들면 콘솔에 로그인할 수 없고 키로만 씁니다. 회사 admin에게만 비밀번호를 주세요.

### 이 Mac을 서버로 쓸 때
- 잠자기 끄기: 시스템 설정 → 에너지 → "디스플레이가 꺼져 있을 때 자동으로 잠자기 방지" 켜기. Docker Desktop → Settings → General → "Start Docker Desktop when you sign in".
- IP는 DHCP라 바뀔 수 있습니다. 직원에게는 IP 말고 `.local` 이름을 주세요. 정식 운영은 IT에 DHCP 고정 예약 + 사내 DNS 레코드를 요청합니다.
- 동료 PC에서 `ping <Mac 이름>.local`이 안 되면 Wi-Fi가 기기 간 통신을 막는 것(AP 격리)일 수 있습니다. 이 경우 IT 요청이 필요합니다.
- 회사 정책상 개인 장비에서 서비스를 여는 것이 허용되는지 먼저 확인하세요.
- 이 스택은 19000만 열지만, **같은 Mac의 다른 컨테이너가 `0.0.0.0`에 연 포트도 같은 Wi-Fi에 노출**됩니다. `docker ps --format '{{.Names}}\t{{.Ports}}' | grep 0.0.0.0`로 확인하고 필요 없으면 `127.0.0.1:` 바인딩으로 바꾸세요.
- `make e2e`의 격리 스택(29000, dev 마스터 비밀번호)은 loopback에만 엽니다. CI(Linux)만 `E2E_GATEWAY_BIND=0.0.0.0`.

### 알려진 제약
| 항목 | 상태 | 이유 |
|---|---|---|
| 전송 암호화 | **평문 HTTP** | 같은 Wi-Fi에서 트래픽을 볼 수 있는 사람은 API 키·조회 결과를 볼 수 있습니다. 민감 데이터 서버는 연결하지 말고, 정식 운영은 TLS(ECS/ALB)로 옮기세요 |
| OAuth·커넥터 SSO | 운영자 Mac(localhost)에서만 | OAuth 발급자는 https 또는 loopback만 허용(MCP 사양) — LAN 직원은 API 키 헤더 사용 |
| ChatGPT·Claude.ai 커스텀 커넥터 | 불가 | 그 서비스의 클라우드가 접속하는 구조라 사내 사설 IP에 닿지 않습니다 |
| 2MB 초과 export·보고서 다운로드 링크 | 운영자 Mac에서만 | presigned URL이 `localhost:9000`(MinIO, loopback 전용)을 가리킵니다. 2MB 이하는 응답에 base64로 옵니다 |

## 2. 직원

운영자에게 받을 것: **API 키**(`mcpk_…`)와 **주소** `http://<Mac 이름>.local:19000/mcp`.
키는 본인 권한을 대리합니다. 저장소·채팅·공유 문서에 붙이지 말고, 유출되면 운영자에게 정지를 요청하세요.

**Claude Code**
```bash
export FTG_MCP_KEY=mcpk_...     # 셸 프로필 대신 키체인/비밀 관리 도구 권장
claude mcp add --transport http ftg http://<Mac 이름>.local:19000/mcp --header "Authorization: Bearer $FTG_MCP_KEY"
claude mcp list                 # ftg: ✓ Connected
```

**Claude Desktop** (stdio 브리지 `mcp-remote`, Node 필요)
```bash
FTG_ALLOW_LAN_HTTP=1 scripts/claude-desktop-register.sh http://<Mac 이름>.local:19000/mcp
```
연결을 먼저 확인한 뒤 설정에 추가합니다. 수동 등록은 아래와 같고, 사내망 평문 HTTP라 `--allow-http`가 필요합니다.
```jsonc
{
  "mcpServers": {
    "ftg": {
      "command": "npx",
      "args": ["-y", "mcp-remote@0.16.6", "http://<Mac 이름>.local:19000/mcp", "--allow-http", "--header", "Authorization:${FTG_AUTH}"],
      "env": { "FTG_AUTH": "Bearer <발급받은 키>" }
    }
  }
}
```

**Cursor / VS Code 등 Streamable HTTP를 지원하는 클라이언트**: URL `http://<Mac 이름>.local:19000/mcp`, 헤더 `Authorization: Bearer <키>`.

**안 될 때**
| 증상 | 확인 |
|---|---|
| 이름을 못 찾음 | Windows는 `ping <Mac 이름>.local` 실패 시 운영자에게 IP 주소를 받아 대신 사용(IP는 바뀔 수 있음) |
| 접속 시간 초과 | 같은 Wi-Fi인지, 운영자 Mac이 켜져 있는지, Wi-Fi AP 격리 여부 |
| 401 / 도구 0개 | 키 오타·정지, 또는 서버 접근이 아직 없음 → 운영자 |
| 브라우저 콘솔 로그인 불가 | 콘솔은 비밀번호를 받은 계정(운영자·회사 admin)만 씁니다. 직원은 MCP 클라이언트만 있으면 됩니다 |
