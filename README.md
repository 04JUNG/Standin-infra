# Standin 운영 인프라

Contabo의 단일 Linux amd64 호스트에서 Docker Compose로 BFF, 추론, 변환기, PostgreSQL과 Caddy를 실행한다. 공개 API는 Caddy를 통해 BFF로 연결되고, 추론·변환·토큰 정산은 내부 네트워크에서 처리한다. 객체 저장소는 Cloudflare R2다. 외부 감시 워커는 [watchdog/cloudflare](watchdog/cloudflare)에 있다.

## 배포 흐름

- [Standin-app-server](https://github.com/04JUNG/Standin-app-server) main은 BFF를 배포한다. [Standin-server](https://github.com/04JUNG/Standin-server) main은 추론과 변환기를 함께 배포한다. 별도 장면 워커는 운영에 올리지 않는다.
- 두 저장소의 Contabo production 워크플로가 테스트, 현재 main 커밋 확인, git archive 전송을 수행한다. 배포를 미루려면 병합 커밋 메시지에 `[skip deploy]`를 넣는다. 수동 실행의 기본값 `build`는 이미지를 만들고 Compose 구성을 검사한다. `deploy`가 실제 교체를 실행한다.
- [release.py](deploy/vps/release.py)는 전송된 크기, 체크섬, 경로와 필수 Dockerfile을 검사한다. 호스트 잠금으로 두 저장소의 배포를 직렬화한다. 빌드에 운영 환경 파일을 전달하지 않는다. 이미지 태그에는 Git 커밋과 이미지 ID가 들어간다.
- 대상 서비스의 image와 DEPLOYMENT_VERSION만 바꾼다. `--no-deps --pull never`로 데이터베이스, 프록시, 초기화 작업과 볼륨을 그대로 둔다. 호스트가 기존에 사용하던 BFF용 compose.live.json과 추론·변환기용 compose.trial.json 오버레이를 유지한다. 후자의 파일명은 알림 설정을 구분하는 이름이며 두 서비스 모두 운영 서비스다.
- Compose가 최대 900초 동안 상태 검사를 기다린다. 단일 호스트이므로 교체 중 요청이 일시적으로 실패할 수 있다. 상태 검사 실패 시 직전 구성을 원자적으로 복원하고 이전 이미지로 다시 시작한다. 데이터베이스 변경이나 외부 API 호출은 되돌리지 않는다.
- 이 저장소 변경은 CI만 실행한다. 서버측 배포 프로그램은 호스트 관리자가 별도로 설치한다.

## 호스트 준비와 키 회전

기존 운영 호스트 또는 복구한 서버를 기준으로 한다. 저장소에는 비공개 Compose 번들, DB, 인증서, 모델 원본, 발급 코드, 비밀 환경 파일이 들어 있지 않다. 새 호스트는 검증된 백업과 초기화용 로컬 이미지, 모델 볼륨을 먼저 복구한다. Python 3.12, Docker Buildx, `--wait`와 raw env_file을 지원하는 Compose가 필요하다.

1. 호스트의 /opt/standin/runtime 아래 비공개 compose.json, 두 오버레이, storage.env, 서비스별 env와 볼륨을 확인한다. 액세스 코드 키, 운영자 목록, 정산용 공유 비밀과 미처리 사용량 기록을 보존한다. 두 구성 모두 `docker compose -f compose.json -f compose.live.json config -q`와 같은 방법으로 검사한다. R2 인증은 AWS_ENDPOINT_URL_S3, AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, 리전 auto를 쓰는 S3 호환 SDK로 처리한다.
2. 검증한 release.py를 /opt/standin/deploy/vps/release.py에 root 소유, 권한 0700으로 설치한다. 서비스마다 새 Ed25519 키 쌍을 만들고 서버에서 기존 관리 키를 유지하며 아래와 같은 제한 키 두 줄을 추가한다. 각 키는 해당 서비스의 운영 코드 배포 권한을 가진다.
3. 각 저장소의 GitHub 환경 contabo-production은 브랜치 main만 허용한다. CONTABO_HOST, 신뢰하는 경로로 검증한 CONTABO_KNOWN_HOSTS, 해당 저장소에만 배정한 CONTABO_DEPLOY_KEY를 환경 시크릿으로 설정한다. 일반 관리 키는 등록하지 않는다.
4. 두 저장소에서 각각 수동 build를 확인한 후 교체한 키만 폐기한다. 비밀 값은 로그나 PR에 남기지 않는다.

```text
restrict,command="/usr/bin/python3 -I /opt/standin/deploy/vps/release.py bff" ssh-ed25519 <BFF_PUBLIC_KEY>
restrict,command="/usr/bin/python3 -I /opt/standin/deploy/vps/release.py server" ssh-ed25519 <SERVER_PUBLIC_KEY>
```

## 운영 확인과 복구

`docker compose -f compose.json ps`로 대상 서비스의 건강 상태를 확인하고 공개 /healthz 응답에서 ok와 inference를 확인한다. 실패 상세 내용은 호스트의 비공개 .deployment-error.log에서만 확인한다. 빌드 중에는 현재 서비스가 유지된다.

수동 롤백은 해당 저장소에서 원인 커밋을 revert한 후 main CI를 거친다. 긴급 복구 시 releases 디렉터리의 해당 그룹 previous.json에서 **해당 서비스의 이미지와 배포 버전만** 가져온다. 다른 저장소가 더 최근에 배포했을 수 있다. 이전 이미지가 호스트에 남아 있는지 확인한다. 배포 직후 이전 이미지를 정리하지 않는다.

[backup.py](deploy/vps/backup.py) 및 standin-backup.timer는 PostgreSQL 덤프, 비공개 구성, 최신 소스 번들과 복구 도구를 암호화한 restic 저장소에 보관한다. 별도 비밀번호는 오프라인으로 관리한다. 격리된 DB 복원 검증을 통과한 뒤 7일 보존 정책을 적용한다. 데이터베이스 복구 전에는 운영 쓰기를 중지하고 별도 환경에서 검증한다. standin-health.timer는 내부 상태와 공개 접근을 확인한다.

## 테스트

```sh
python3 -m unittest discover -s deploy/vps -v
python3 scripts/test-production-assets.py
python3 scripts/test-scene-release.py
node --check scripts/body-assets-init.mjs
node --input-type=module --check < watchdog/cloudflare/worker.js
```

scripts의 R2 자산 검증과 초기화 도구는 배포와 별개다. 버킷 간 복사를 적용하려면 R2_PRODUCTION_BUCKET과 승인된 대상 버킷이 일치해야 한다. 일반 배포는 자산 복사나 코드 재발급을 수행하지 않는다.
