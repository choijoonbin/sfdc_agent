# Kiro–Figma MCP 연결

Kiro API 키는 모델 실행 인증이며 Figma 파일 접근 승인을 대신하지 않습니다. 각 연결은 BACK이 서명한 테넌트·작업공간·사용자 UUID에 묶입니다. 다른 앱의 로그인이나 운영체제 사용자의 전역 Kiro 설정을 복사하지 않습니다.

## 최초 설정과 승인

Agent 프로젝트의 가상환경을 활성화한 실제 터미널에서 실행합니다. UUID는 연결할 NOVA 사용자의 BACK 식별자를 사용합니다.

```sh
.venv/bin/sfdc-agent figma-mcp configure \
  --tenant-id <tenant-uuid> \
  --workspace-id <workspace-uuid> \
  --user-id <user-uuid>

.venv/bin/sfdc-agent figma-mcp authorize \
  --tenant-id <tenant-uuid> \
  --workspace-id <workspace-uuid> \
  --user-id <user-uuid>
```

`configure`는 연결을 만들며 인증 완료를 의미하지 않습니다. `authorize`는 Kiro ACP를 시작하고 공식 Figma 승인 페이지를 엽니다. 본인 계정으로 승인하면 명령이 연결 상태를 확인하고 종료합니다. 인증 URL이나 client secret을 채팅·로그에 붙여 넣지 않습니다. 승인 중에는 콜백 수신기를 최대 3분 동안 유지하고 모델 요청을 보내지 않습니다.

기본값은 지원되는 Kiro 클라이언트의 등록·OAuth 흐름입니다. 처음부터 별도 OAuth 앱이 필요하다고 가정하지 않습니다. 고정 콜백 기본값은 `http://localhost:7778/oauth/callback`입니다. 포트 사용 중이면 최초 설정에서 `--redirect-uri`를 지정합니다.

이 어댑터는 `mcp:connect`를 요청하며 REST용 권한 문자열을 대신 사용하지 않습니다. 조직 정책이나 제공자 오류로 등록이 거부되면 실제 오류를 확인한 후 승인된 연결 방식을 설정합니다. MCP는 REST 제한을 우회하기 위한 인증 수단이 아닙니다.

승인 화면의 실제 범위를 확인해야 합니다. `mcp:connect`는 읽기와 쓰기를 포함할 수 있으며 OAuth 범위 자체를 읽기 전용으로 간주하지 않습니다. Agent는 승인 토큰의 범위와 별도로 다섯 읽기 도구·정확한 파일·노드 입력을 검사하고 쓰기·셸·파일시스템 도구 실행을 차단합니다.

## 조직에서 자체 OAuth 앱을 요구하는 경우

[Kiro 공식 OAuth 설정](https://kiro.dev/docs/mcp/configuration/)과 Figma의 현재 개발자 설정을 확인합니다. client ID·secret·정확한 콜백을 발급하고 0600 파일에 저장합니다. 값을 소스나 셸 명령 인수에 넣지 않습니다.

```json
{
  "clientId": "<approved-client-id>",
  "clientSecret": "<secret>",
  "redirectUri": "http://localhost:7778/oauth/callback"
}
```

```sh
chmod 600 /absolute/private/figma-oauth.json
.venv/bin/sfdc-agent figma-mcp configure \
  --tenant-id <tenant-uuid> \
  --workspace-id <workspace-uuid> \
  --user-id <user-uuid> \
  --oauth-config /absolute/private/figma-oauth.json
```

고정 콜백은 Figma 앱에 등록한 값과 같아야 합니다. Figma의 승인된 MCP 클라이언트 정책을 따라야 하며, 다른 클라이언트의 ID나 로그인 토큰을 가져오지 않습니다.

## 인증 재사용·만료·철회

```sh
.venv/bin/sfdc-agent figma-mcp status \
  --tenant-id <tenant-uuid> \
  --workspace-id <workspace-uuid> \
  --user-id <user-uuid>
```

`status`는 같은 연결의 Kiro 저장소로 MCP 연결을 확인합니다. 모델 요청과 Figma 화면 조회는 수행하지 않습니다. `CONNECTED`는 현재 연결 인증 상태이며, 원본 확보 완료나 동일 리비전 증명이 아닙니다. 최초 승인 뒤 별도 프로세스로 두 번 확인하여 재사용을 검증합니다.

Kiro가 OAuth 프로토콜과 자동 갱신을 관리하며, Agent는 ACP의 인증 저장 콜백을 사용자·연결 세대별 전용 저장소에 제공합니다. 지원하는 Kiro CLI의 ACP V3는 이 저장 기능을 제공하지 않으면 새 프로세스에서 인증을 재사용하지 못합니다. 일반 Kiro 터미널의 로그인 파일을 복사하지 않습니다. 갱신 실패·만료·제공자 철회는 재인증 필요로 반환되며 NOVA/REST로 자동 전환되지 않습니다. 다시 `authorize`를 실행합니다. 원격 접근을 해제하려면 Figma 계정의 앱 접근 권한을 철회하고 로컬 연결도 끕니다.

```sh
.venv/bin/sfdc-agent figma-mcp revoke \
  --tenant-id <tenant-uuid> \
  --workspace-id <workspace-uuid> \
  --user-id <user-uuid>
```

`revoke`는 NOVA에서 즉시 연결을 차단하고 Agent 전용 ACP 인증 값을 제거합니다. 진행 중 수집은 인증 범위 검사·폴링에서 종료되고 완료 체크포인트를 만들지 않습니다. 제공자 토큰의 원격 철회까지 완료했다고 보고하지 않습니다. 다시 설정하면 새 인증 세대를 사용하므로 이전 연결의 Kiro HOME를 재사용하지 않습니다.

## 저장·수집 보안과 완료 조건

기본 경로는 `.figma-mcp/`이며 Git에서 제외됩니다. 서비스 계정의 영구 저장소로 바꾸려면 절대 경로 `SFDC_AGENT_FIGMA_MCP_ROOT`를 지정합니다. 폴더는 0700, 파일은 0600입니다. 서버 실행 계정과 승인 명령 실행 계정이 같고 같은 저장 경로를 사용해야 합니다.

분석·생성용 기존 도구 없는 headless 세션과 별도로 ACP V3 수집기를 사용합니다. 승인하는 도구는 Figma 읽기 도구뿐이며, 호스트가 해석한 서버·도구 식별자와 실제 입력의 파일·노드 범위를 매 호출 확인합니다. 파일시스템·터미널·다른 MCP 서버는 허용하지 않습니다. 원본 데이터가 지시문을 포함해도 실행 권한을 추가하지 않습니다.

수집 결과는 원문 도구 입력·출력과 호출 기록으로 저장합니다. 모델이 요약한 답변은 원본으로 채택하지 않습니다. 메타데이터·디자인 컨텍스트·캡처 원문이 없거나 전송이 잘리면 완료 처리하지 않습니다. 원본 리비전·전체 속성·동일 리비전 1× PNG가 증명되지 않으면 `PARTIAL`/`REFERENCE_ONLY`로 남습니다.

Kiro가 원문을 분리 저장하면서 도구 완료 알림을 파일 생성보다 먼저 보내는 경우, 메타데이터 또는 디자인 컨텍스트의 정확한 같은 세션 경로에서 발생한 `ENOENT`만 같은 프롬프트의 `end_turn` 경계까지 보류할 수 있습니다. 수집 전체에서 한 번만, 원래 입력·출력·경로 선언·세션·권한 집합이 바뀌지 않았을 때 기존 파일 검증을 다시 수행합니다. 추가 모델 요청·네트워크 재시도·임의 경로 검색은 없습니다. 파일이 계속 없거나 전체 바이트·UTF-8·UTF-16 길이·소유자·일반 파일·링크 검증이 실패하면 수집을 중단합니다. 검증된 메타데이터만 기존 노드 발견을 이어갈 수 있고 디자인 컨텍스트의 재검증은 노드 권한을 늘리지 않습니다.

Figma MCP도 계정의 시트·플랜별 호출 한도가 있습니다. `FIGMA_MCP_RATE_LIMITED`는 수집을 즉시 중단하며 자동 반복 호출, REST 전환, 다른 클라이언트 인증으로의 전환을 하지 않습니다. 한도가 복구되거나 적절한 시트 접근이 제공되면 사용자가 명시적으로 재시도합니다. 제공자가 초기화 시각을 주지 않으면 임의의 재시도 날짜를 표시하지 않습니다.

완료 체크포인트는 사용자·작업공간·작업 ID·파일·노드에 묶습니다. 같은 작업 재시도는 완료된 수집 결과를 재사용하며, 다른 작업의 변동 가능한 최신 원본을 암묵적으로 재사용하지 않습니다. 취소·실패한 부분 수집은 재개 가능한 완료 인덱스를 만들지 않습니다. 정리 시 폐기할 작업의 체크포인트와 실제 사용자 OAuth 연결을 구분합니다. 인증 저장소는 private 복구 자료이며 일반 scratch와 함께 삭제하거나 다른 사용자 HOME로 복원하지 않습니다.

## 수집 방식 전후 비교

2026-12-03 후속 분석은 별도 `screenAnalysisProtocolCapability`로 등록 ID·원문 해시 계약과 최대 한 번의 부분 보정을 협상한다. 이 기능은 원본 수집 recipe와 별개이며 core 기본값을 바꾸지 않는다. 기존 Agent와 저장 분석의 제목 계약은 유지한다. 새 protocol은 도구 없는 MCP `screen.review-plan`에만 허용되며 생성 승인·REST/LOCAL 입력에 재사용하지 않는다. 자세한 설계와 실제 전후 검증은 [MCP 분석 보정 설계](https://github.com/choijoonbin/sfdc_ui/blob/dev/docs/mcp-analysis-refinement.md)에 있다.

내부 `/internal/v1/figma-mcp/collect`의 선택적 `recipeId`는 `mcp-core-v1`(기본) 또는 `mcp-enriched-v1`입니다. 기본은 기존 메타데이터·디자인 컨텍스트·PNG 수집 3단계를 유지합니다. 후보 방식은 같은 3개 작업 고정 프롬프트 뒤에 추가 프롬프트 1회로 선택 루트의 `get_variable_defs`와 `get_code_connect_map`을 읽습니다. 기존 프롬프트 릴리스·본문·DB를 변경하지 않습니다. 수집 방식의 계획과 추가 프롬프트는 `mcp_collection_recipe.py`에서 버전·SHA256으로 고정합니다.

후보 체크포인트는 동일 작업의 기본 체크포인트와 별도 키를 쓰므로 전후 결과를 혼동하지 않습니다. 반환된 `provenance.collectionRecipe`와 `coverage.enrichment`는 같은 수집 방식·출력 해시 영수증입니다. 추가 도구마다 `NOT_REQUESTED`, `OBSERVED`, `OBSERVED_EMPTY`, `NOT_SUPPORTED`, `NOT_OBSERVED`를 구분합니다. 빈 결과는 받은 응답이 비었다는 관측이며 전체 원본에 변수가 없다는 증명은 아닙니다. `NOT_SUPPORTED`는 원문 전송과 일치하는 호스트 스키마 로더의 정확한 `not_found` 응답으로만 기록합니다. 모델의 "도구 없음" 설명은 `NOT_OBSERVED`로 남으며 후보 수집은 완료 처리하지 않습니다. 후보는 두 도구 모두 관측 또는 엄격한 미지원 근거가 있어야 완료되고, 기본 수집 및 기존 캐시에는 이 조건을 소급 적용하지 않습니다. 기존 캐시는 `LEGACY_UNPINNED`이며 새 수집 방식으로 소급 표시하지 않습니다.

추가 읽기도 파일·루트 노드·권한·호출 한도·잘림·오프로드 검증을 따릅니다. 인증/쿼터/실패 응답을 빈 성공 결과로 바꾸거나 다른 노드·REST로 전환하지 않습니다. 추가 정보는 AI의 분석 근거이며 게시키·전체 속성·동작·저장 버전의 완전성 또는 NextBSS 적용 승인을 대신하지 않습니다. 같은 원본에서 기본/후보의 실제 AI 입력과 분석 결과, 지연·호출량을 검증한 후 호출자가 후보 방식을 명시 선택합니다.

이전 기본 수집에서 원본 메타데이터가 발견한 같은 파일의 자식에 대해 읽은 추가 도구 원문은 계속 보존합니다. 이런 응답은 `rawOnlySupplemental`의 `NON_ROOT_RAW_ONLY`로 별도 집계하며 선택 루트 도구의 통계·성공 조건·정규화 사실에 합산하지 않습니다. 다른 파일 또는 메타데이터에 없는 노드는 허용하지 않습니다. 후보의 추가 수집 단계에서는 정확한 루트 입력만 허용하고, 기존 core 단계에서 발생한 합법적 자식 원문도 후보의 두 루트 읽기를 대신하지 않습니다.

서버 이미지는 이 로컬 CLI/loopback 승인 방식으로 MCP를 제공하지 않습니다. HTTPS 사용자 동의·공유 credential·rotation·분산 잠금과 복구를 구현·인수하기 전까지 `NOT_READY`이며 자세한 경계는 [서버 배포](../deployment/README.md)를 따릅니다.
