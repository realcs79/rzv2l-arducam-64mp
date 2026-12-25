# rzv2l-arducam-64mp: Avnet RZBoard V2L용 Arducam 64MP (B0399)

<!-- SPDX-License-Identifier: GPL-2.0-only -->

[English](README.md) · [시험 결과](RESULTS.md) · [원본 출처와 저작권](NOTICE.md)

Linux 5.10 센서 드라이버, 디바이스 트리 오버레이, 초점 모터 드라이버, 한 줄 촬영 명령, 사진 8장을 9152x6944 한 장으로
합치는 PC 도구입니다. 보드 1대에서 한 실험이며 Avnet, Renesas, Arducam의 공식 제품이 아닙니다. 보증은 없습니다.

## 확인한 환경

| 항목 | 값 |
|---|---|
| 보드 | Avnet RZBoard V2L (1대) |
| 커널 | `5.10.175-cip29-gc197622df5`, Poky 3.1.21, Python 3.8 |
| 카메라 | Arducam 64MP, B0399, 2레인, 1개 |
| PC | Windows 11, PowerShell 5.1과 7, Python 3.14, numpy, opencv-python, WSL(시험용) |

다른 커널, 보드, 카메라는 시험하지 않았습니다. 커널 버전이 다르면 스크립트가 멈춥니다.

## 되는 것과 안 되는 것

| 기능 | 상태 |
|---|---|
| 2312x1736 RAW10과 컬러 정지 사진 | 보드에서 됨 |
| 1920x1080, 1280x720 RAW10과 컬러 | 정지 사진은 보드에서 됨 |
| 저장하지 않고 연속으로 받기 | 1280x720 컬러는 120fps까지, 2312x1736 RAW10은 30fps에서 10초 동안 누락 없음. **1920x1080과 2312x1736 컬러는 프레임이 빠지며, 비율은 잴 때마다 다름**(1080p: 30fps 6.0~20.8%, 60fps 2.1~12.5%). [RESULTS.md](RESULTS.md) 참고 |
| H.264 하드웨어 녹화 | GStreamer로 시험만 했고 넣지 않음. 1280x720 30fps는 정상(10초). **1080p는 1920x1056으로 줄이면 30fps에서 정상**(3초). 1920x1080 그대로는 색이 틀림. [RESULTS.md](RESULTS.md) 참고 |
| 9152x6944 (8장을 PC에서 합성) | 됨. 단, **촬영마다 성공이 보장되지 않음** |
| 자동 초점 1회 후 그 위치로 8장 촬영 | 보드에서 됨 (확인한 위치는 448 하나) |
| 촬영 중 SSH가 끊긴 뒤 이어받기 | 보드에서 됨 (PC의 ssh를 강제 종료한 시험). 촬영본을 지키는 기능이며, 타일 합성은 따로 거부될 수 있음 |
| 2312x1736의 `--autofocus` | 보드에서 됨 (기록한 실행의 렌즈 위치 432) |
| `rzcam-still --rmmod` | 초점 없는 오버레이에서 보드 확인. 다음 촬영 전에 재부팅해야 함 |
| 초점 오버레이로 부팅한 뒤 초점 옵션 없는 `rzcam-still` (2312x1736) | 보드에서 됨. 렌즈 위치는 고정하지 않음 |
| 초점 오버레이로 부팅한 뒤 `rzcam-raw` (2312x1736) | 보드 확인. 렌즈 위치는 유지되지 않음 |
| 9152x6944를 한 번에 촬영 | 안 됨. 커널의 CRU 드라이버가 한 줄에 2800화소까지만 받음 |
| 연속 자동 초점, 동영상 녹화 명령, 색 튜닝 | 없음 |

### 9152x6944 사진의 제한

- 차례로 찍은 8장입니다. 촬영에 약 30초, 보드 작업 전체에 약 4분이 걸립니다. 카메라를 단단히 고정하고 움직이지 않는
  것을 찍으세요.
- **통과하지 못하는 촬영이 많습니다.** 4x2 촬영 6회 중 2회는 미검증 이음새가 있는 좌표 기준 합성이었고, 4회는 이음새
  검사에서 불합격했습니다. 불합격 4회 중 1회만 보정됐고 3회는 거부됐습니다. 모든 이음새가 검증된 촬영은 없습니다.
- **미검증 이음새**: 벽이나 어두운 곳처럼 무늬가 없으면 이음새를 검사할 수 없습니다. 그래도 사진은 만들고, 이름을
  `stitched_coord_unverified_*`로 붙이고 해당 이음새를 적습니다. 눈으로 확인하세요.
- **보정 합성**(`stitched_corrected_*`): 화소를 옮겨 다시 계산한 사진이라 RAW가 없습니다. 측정에 쓰지 마세요. 합격
  기준은 촬영 5개로만 정했습니다.
- **작고 흐린 물체가 움직이면** 어긋난 채 경고 없이 통과할 수 있습니다(모의 시험 1,150회 중 3회).
- 촬영 사이에 타일이 1화소 미만에서 몇 화소까지 밀립니다. **물리적 원인은 모릅니다.**

사진마다 `stitch-summary.txt`를 읽으세요. 모든 이음새를 확인한 상태는 `SUCCESS_VERIFIED`뿐입니다.

## `/boot`를 바꾸기 전에 읽을 경고

카메라를 쓰려면 디바이스 트리 오버레이가 필요해서 `/boot/uEnv.txt` 한 줄을 바꿉니다. **잘못 쓰거나 쓰는 중에 전원이 끊기면
보드가 부팅되지 않을 수 있습니다.** `/boot`는 eMMC의 FAT 파티션입니다.

- 시리얼(UART) 콘솔을 먼저 연결해 동작을 확인하고, 안정된 전원을 쓰세요.
- 원래 `uEnv.txt`를 보드의 `/boot/uEnv.bak`과 **PC에 모두** 보관하세요(3번). 이 백업은 절대 덮어쓰지 마세요.
- **eMMC나 부팅 파티션이 손상됐을 때 검증된 복구 방법이 이 프로젝트에는 없습니다.** 파티션 이미지를 되쓰는 방법과 다른
  매체로 부팅하는 방법은 시험하지 않았습니다. 받아들일 수 없다면 설치하지 마세요.

이 저장소의 어떤 스크립트도 `/boot`에 쓰지 않습니다. 아래 3번, 4번, 7번을 직접 해야 합니다.

### 부팅되지 않을 때

1. **Linux가 켜짐**: 백업을 되돌리고 재부팅합니다.
   ```sh
   cp /boot/uEnv.bak /boot/uEnv.new && sync && cmp /boot/uEnv.bak /boot/uEnv.new && mv /boot/uEnv.new /boot/uEnv.txt && sync
   reboot
   ```
2. **Linux가 켜지지 않음**: 시리얼 콘솔에서 2초 카운트다운 중에 Enter를 누릅니다. `=>`가 나오면:
   ```
   setenv bootenvfile uEnv.bak
   boot
   ```
   `uEnv.txt` 없이 부팅하려면(오버레이가 없어 **카메라와 HDMI 화면이 나오지 않으며** 시리얼 콘솔로만 씀):
   ```
   run bootimage
   ```
   `saveenv`는 절대 입력하지 마세요. 카운트다운을 멈추는 것과 이 U-Boot 변수들은 보드에서 확인했습니다.
   **이 두 명령으로 실제 부팅하는 것은 시험하지 않았습니다.** U-Boot 설정은 한 번만 적용되므로 Linux가 켜지면 1번처럼
   파일을 되돌리세요.
3. **파티션 자체가 손상됨**: 검증된 방법이 없습니다. 무엇이든 쓰기 전에 Avnet 지원에 문의하세요.

## 설치

바이너리는 넣지 않았습니다. 정확히 같은 커널 빌드에만 맞기 때문에 직접 빌드해야 합니다.

아래 순서대로 하세요. **`powershell` 칸은 PC의 이 폴더(`rzv2l-arducam-64mp`)에서, `sh` 칸은 보드에서 root로 실행합니다.**
PowerShell 창 하나를 계속 쓰세요. 창을 닫으면 `$env:RZBOARD_IP`와 `$B`가 사라집니다. `/tmp`가 비워질 수 있으니 1번부터
4번까지는 보드를 재부팅하지 마세요. 오류가 나면 거기서 멈추세요.

이 명령 순서는 가짜 파일로만 시험했습니다. 이 폴더로 처음부터 끝까지 설치해 본 사람은 아직 없습니다.

### 1. 모듈과 오버레이 빌드 (보드에서)

커널 소스: <https://github.com/Avnet/renesas-linux-cip>, 커밋 `c197622df526c82ae9e3674e06b4092dac33eafa`. 보드에
`/lib/modules/$(uname -r)/build`가 있으면 내려받지 않아도 되지만, 그 폴더만으로는 빌드되지 않습니다. 저희 보드의 폴더는 준비가 안 된
커널 소스여서 `asm/unaligned.h` 같은 생성 헤더와 `modpost`, `dtc` 같은 도구가 없었습니다. `build-modules.sh`가 `/tmp`의 복사본에서
`make prepare0`으로 만든 뒤 빌드합니다. 원본 폴더는 바꾸지 않습니다.

```powershell
$env:RZBOARD_IP = "192.0.2.10"   # 보드 주소로 바꿈
$B = "root@$env:RZBOARD_IP"
ssh $B "mkdir /tmp/src"
scp -r af drivers dt-oneshot fullres tools "${B}:/tmp/src/"
```

```sh
cd /tmp/src
sha256sum "/lib/modules/$(uname -r)/build/Module.symvers"   # 확인한 값: e174b414ff6ce068...
cp -a "/lib/modules/$(uname -r)/build/." /tmp/kernel-build
sh tools/build-modules.sh /tmp/kernel-build /tmp/rzbuild
modinfo -F vermagic /tmp/rzbuild/build-tiles/mod/arducam_64mp.ko
# 출력이 같아야 함: 5.10.175-cip29-gc197622df5 SMP preempt mod_unload aarch64
D=/tmp/kernel-build/scripts/dtc/dtc
"$D" -@ -I dts -O dtb -o /tmp/arducam64mp-rzboard-gpio-confirmed.dtbo dt-oneshot/overlay/arducam64mp-rzboard-gpio-confirmed.dts
"$D" -@ -I dts -O dtb -o /tmp/arducam64mp-rzboard-gpio-af.dtbo af/overlay/arducam64mp-rzboard-gpio-af.dts
python3 tools/check_overlay.py /tmp/arducam64mp-rzboard-gpio-*.dtbo || { rm -f /tmp/arducam64mp-rzboard-gpio-*.dtbo; false; }
# OVERLAY_CHECK=PASS가 두 번 나와야 함. 아니면 두 파일을 지우므로 다음 단계로 가지 않음
```

- `Module.symvers`에는 실행 중인 커널의 심볼 버전이 있습니다. 보드에 있는 파일을 쓰세요. 저희 보드에서는
  `/lib/modules/$(uname -r)/build/`와 `/usr/src/kernel/`의 파일이 빌드에 쓴 것과 같았습니다.
- 준비에는 보드의 `gcc`, `make`, `flex`, `bison`, `bc`, OpenSSL 헤더 등이 필요합니다. 없는 것은 시작 전에 `MISSING=`으로 모두 나옵니다.
- 준비한 뒤 커널 버전, `Module.symvers`, `.config`나 폴더에 원래 있던 `bounds.h`, `timeconst.h`, `asm-offsets.h`, `vdso-offsets.h`가 달라졌으면 `KERNEL=CHANGED`로 멈춥니다. 예외는 컴파일러를 적은 `.config`
  줄(`CC_VERSION_TEXT`, `CC_CAN_LINK`, 꺼져 있는 `GCC_PLUGIN` 항목)입니다. 보드의 컴파일러로 빌드하면 바뀌는 줄이며, 바뀐 줄을 화면에
  보여 줍니다. 저희가 보드에서 쓴 모듈도 이 줄이 바뀐 설정으로 빌드했습니다. 켜진 플러그인이 없어질 때는 멈춥니다.
- 저희 보드의 폴더에는 `kernel/bounds.c`, `kernel/time/timeconst.bc`, `arch/arm64/kernel/asm-offsets.c`와 이를 읽는 최상위 `Kbuild`도
  없습니다. 이 소스로 만든 헤더가 이미 들어 있으므로 내려받지 않아도 됩니다.
- 저희 모듈은 이 폴더의 복사본에서 `make prepare`를 하고 GCC 9.3.0으로 빌드한 것입니다. `build-modules.sh`도
  저희 보드에서 이 방법으로 모듈 4개를 빌드했습니다. 그중 사진에 쓴 것은 `build-base`와 `build-vcm` 두 개이고, 이 방법으로 만든 `build-tiles`와 `build-L0`은 올린 적이 없습니다.
- `BUILD=OK`가 4번 나와야 합니다. GCC 9.3.0에서만 확인했으며, 다른 버전에서는 `KERNEL=CHANGED`로 멈출 수 있습니다.
- `dtc`가 `#address-cells/#size-cells are not necessary`라고 경고할 수 있지만 문제없습니다. `check_overlay.py`는 커널이 무시할 부분이
  오버레이에 있으면 멈춥니다. 오버레이에서 최상위 노드를 새로 넣을 때는 `/ { ... }`가 아니라 `&{/} { ... }`로 써야 합니다.
  구조만 검사하며, 핀이나 `status` 같은 값이 맞는지는 보지 않습니다.
- 다시 하려면 먼저 보드의 `/tmp/src`, `/tmp/kernel-build`, `/tmp/rzbuild`를 지웁니다. 재부팅해도 `/tmp`가 비워집니다.

결과를 PC로 가져옵니다. `retrieved/`는 git이 무시합니다.

```powershell
New-Item -ItemType Directory -Force retrieved | Out-Null
scp -r "${B}:/tmp/rzbuild/build-*" retrieved/
```

| 폴더 | 용도 |
|---|---|
| `build-base` | 일반 해상도 |
| `build-tiles` | 타일 8장 |
| `build-L0` | 업로드 전에 `build-tiles`와 비교만 함. 올리지 않음 |
| `build-vcm` | 초점 모터 |

### 2. 촬영 명령과 초점 도구 설치

스크립트는 `rzcam/rzcam-common.sh`에 적힌 해시의 초점 모듈만 받습니다. 첫 명령이 직접 빌드한 모듈의 해시를 거기에 적습니다.
둘째 명령은 초점 오버레이에 필요한 `af-tools`까지 모읍니다. `retrieved/upload`가 이미 있으면 멈추므로, 이 단계를 다시 할 때는
그 폴더와 보드의 `/tmp/rzcam-upload`를 먼저 지우세요.

```powershell
python tools/update_manifests.py --vcm-ko retrieved/build-vcm/mod/dw9807-vcm.ko
python rzcam/prepare_upload.py retrieved/upload   # 출력 확인: AF_TOOLS=staged
scp -r retrieved/upload/rzcam "${B}:/tmp/rzcam-upload"
scp retrieved/build-base/mod/arducam_64mp.ko "${B}:/home/root/arducam_64mp.ko"
```

```sh
sh /tmp/rzcam-upload/install.sh
```

### 3. `uEnv.txt` 백업 (한 번만)

위 경고를 먼저 읽으세요. 이미 있는 백업은 덮어쓰지 않으므로 다시 실행해도 됩니다.

```sh
[ -e /boot/uEnv.bak ] || { cp /boot/uEnv.txt /boot/uEnv.tmp && sync && cmp /boot/uEnv.txt /boot/uEnv.tmp && mv /boot/uEnv.tmp /boot/uEnv.bak && sync; }
if [ ! -s /boot/uEnv.bak ] || grep '^fdt_extra_overlays=' /boot/uEnv.bak; then echo "BACKUP=STOP"; else echo "BACKUP=OK"; fi
cmp /boot/uEnv.txt /boot/uEnv.bak   # 처음 설치할 때: 아무것도 출력되지 않아야 함
```

`BACKUP=OK`가 나올 때만 계속하세요. `BACKUP=STOP`이면 백업이 비었거나 이미 오버레이 줄이 있어 원본이 아닙니다. 처음 설치하는데
마지막 명령이 차이를 알리면 `uEnv.bak`은 다른 곳에서 온 파일입니다. 두 경우 모두 어느 파일이 원본인지 확인하기 전에는
아무것도 바꾸지 마세요.

```powershell
if (-not (Test-Path retrieved/uEnv.bak)) { scp "${B}:/boot/uEnv.bak" retrieved/uEnv.bak }
Get-Content retrieved/uEnv.bak
```

### 4. 초점 없는 오버레이로 시작

| 오버레이 | 용도 |
|---|---|
| `arducam64mp-rzboard-gpio-confirmed` | 초점 없는 카메라. 5번과 6번에 필요 |
| `arducam64mp-rzboard-gpio-af` | 초점 있는 카메라. 두 모듈을 모두 올려야 영상 장치가 생김 |

```sh
cp /tmp/arducam64mp-rzboard-gpio-confirmed.dtbo /tmp/arducam64mp-rzboard-gpio-af.dtbo /boot/overlays/ && sync
(cd /tmp && sha256sum arducam64mp-rzboard-gpio-confirmed.dtbo arducam64mp-rzboard-gpio-af.dtbo) > /home/root/overlays.sha256   # 7번에서 씀
DTBO=arducam64mp-rzboard-gpio-confirmed.dtbo
ls -l "/boot/overlays/$DTBO"
{ grep -v '^fdt_extra_overlays=' /boot/uEnv.bak; echo "fdt_extra_overlays=$DTBO"; } > /boot/uEnv.new && sync
diff /boot/uEnv.bak /boot/uEnv.new   # 마지막 줄 하나만 추가돼야 함
```

새 파일은 항상 백업에서 만들므로 오버레이 줄이 정확히 하나입니다. 카메라 오버레이 하나만 있는 경우만 시험했습니다.
비교 결과가 맞으면 실행합니다.

```sh
DTBO=arducam64mp-rzboard-gpio-confirmed.dtbo
if [ -s /boot/uEnv.bak ] && cmp "/tmp/$DTBO" "/boot/overlays/$DTBO"; then
    mv /boot/uEnv.new /boot/uEnv.txt && sync && echo "UENV=OK"
else echo "UENV=STOP"; fi
cat /boot/uEnv.txt
```

`UENV=OK`가 나오면 재부팅합니다. `UENV=STOP`이면 아무것도 바뀌지 않은 것입니다. 백업이나 오버레이 파일이 없거나 복사본이 `/tmp`의 파일과 다르니 1번이나 3번으로 돌아가세요.

```sh
reboot
```

### 5. 일반 해상도 사진 찍기

`export` 두 줄은 로그인할 때마다 사라지므로 다시 입력합니다. 자세한 사용법은 [rzcam/README.md](rzcam/README.md)에 있습니다(영어).

```sh
export RZCAM_KO=/home/root/arducam_64mp.ko
export RZCAM_KO_SHA=$(sha256sum "$RZCAM_KO" | cut -d ' ' -f1)
/home/root/rzcam/rzcam-still -o /home/root/photo.jpg
```

사진을 PC로 가져와 확인합니다. 명령이 오류로 멈췄다면 다음으로 넘어가지 마세요.

```powershell
scp "${B}:/home/root/photo.jpg" retrieved/photo.jpg
```

6번의 타일 모듈은 새로 부팅한 상태가 필요합니다.

```sh
reboot
```

### 6. 타일 좌표 확인 (모듈을 빌드할 때마다 1회)

초점 없는 오버레이에서만 됩니다. 초점 오버레이에서는 이 스크립트가 초점 모듈을 올리지 않아 영상 장치가 생기지 않습니다.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\run-tiles-calib-h3504.ps1
```

이제 자동 초점 없이 9152x6944를 찍을 수 있습니다. 재부팅한 뒤 8번 명령에서 `-Autofocus`를 빼고 실행하세요.

### 7. 초점 있는 오버레이로 바꾸기

```sh
DTBO=arducam64mp-rzboard-gpio-af.dtbo
ls -l "/boot/overlays/$DTBO"
{ grep -v '^fdt_extra_overlays=' /boot/uEnv.bak; echo "fdt_extra_overlays=$DTBO"; } > /boot/uEnv.new && sync
diff /boot/uEnv.bak /boot/uEnv.new   # 마지막 줄 하나만 추가돼야 함
```

비교 결과가 맞으면 실행합니다.

```sh
DTBO=arducam64mp-rzboard-gpio-af.dtbo
if [ -s /boot/uEnv.bak ] && (cd /boot/overlays && grep " $DTBO\$" /home/root/overlays.sha256 | sha256sum -c -); then
    mv /boot/uEnv.new /boot/uEnv.txt && sync && echo "UENV=OK"
else echo "UENV=STOP"; fi
cat /boot/uEnv.txt
```

`UENV=OK`가 나오면 재부팅합니다. `UENV=STOP`이면 아무것도 바뀌지 않은 것입니다. 백업이나 오버레이 파일이 없거나 오버레이가 4번에서 넣은 것과 다르니 1번과 4번의 첫 칸을 다시 하세요.

```sh
reboot
```

이 오버레이에서는 5번의 `rzcam-still` 명령에 `--autofocus`를 붙일 수도 있습니다(`export` 두 줄을 먼저 입력).

### 8. 자동 초점으로 9152x6944 촬영

**촬영할 때마다 먼저 보드를 재부팅하세요.** 촬영, 회수, 검사, 합성을 한 번에 합니다.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\run-rzcam-tiles-auto.ps1 -Autofocus
```

결과는 `retrieved/rzcam-tiles/`에 생깁니다. 연결이 끊기면 화면에 나온 `RESUME_COMMAND`를 실행하세요.
`tools/reverify-tiles-4x2.ps1`은 내려받은 촬영을 보드 없이 다시 검사하고 합성합니다. 선택 사항인
`tools/test-rzcam-focus-board.ps1`은 일부러 연결을 끊어 보는 같은 촬영입니다.

### RAW 파일

`rzcam-raw`와 타일은 카메라 인터페이스가 묶은 RAW10으로 저장합니다. PC에서 변환합니다.

```powershell
python rzcam/rzcam_convert.py unpack-raw --help
```

## 고정된 해시와 경로

일부러 만든 사람의 빌드에 고정했습니다. 직접 빌드한 모듈은 해시가 다릅니다.

| 고정된 값 | 직접 빌드하면 | 해결 |
|---|---|---|
| 일반 해상도 모듈의 경로와 SHA256 (`rzcam-common.sh`) | `rzcam-still`, `rzcam-raw`가 거부 | `RZCAM_KO`, `RZCAM_KO_SHA` (5번) |
| 초점 모듈의 SHA256 (`rzcam-common.sh`) | PC 업로드가 멈춤 | `tools/update_manifests.py --vcm-ko` (2번) |
| 타일 좌표 확인 보고서는 모듈 빌드 하나에만 유효 | build-id가 달라 촬영이 멈춤 | 좌표 확인을 다시 실행 (6번) |
| 커널 `5.10.175-cip29-gc197622df5` | 모두 거부 | 이식하고 다시 확인. 문자열만 바꾸지 말 것 |
| PC 폴더 `retrieved/` | 파일이 없다고 멈춤 | 1번, 또는 `-BuildDir`, `-RefL0Ko`, `-CalibReport` |
| 보드 폴더 `/home/root/rzcam` | 고정 | Avnet 이미지의 root 사용자로 실행 |

`SHA256SUMS`에 있는 파일을 고치면 `python tools/update_manifests.py`를 실행하세요.
해시 교체는 오프라인으로만 시험했습니다.

## 보드 없이 하는 시험

```powershell
python tools/run_offline_tests.py
```

Windows, WSL, PowerShell 5.1과 7, numpy, opencv-python이 필요합니다. 합성 모듈과 이미지를 씁니다. 실제 사진이 필요한 부분은
사진을 공개하지 않으므로 `SKIP`으로 표시합니다.

고친 폴더를 공개하기 전에 `python tools/check_release.py`를 실행하세요. 주소, 이름, 바이너리를 찾습니다.

## 라이선스

GPL-2.0-only입니다. [LICENSE](LICENSE)와 [NOTICE.md](NOTICE.md)를 보세요.
