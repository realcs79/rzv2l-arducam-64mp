# Test results / 시험 결과

<!-- SPDX-License-Identifier: GPL-2.0-only -->

One RZBoard V2L, one B0399, kernel `5.10.175-cip29-gc197622df5`, December 2026. Photographs are not published.
보드 1대, 카메라 1개의 결과입니다. 촬영 사진은 공개하지 않습니다.

## On the board / 보드에서 확인

| Test / 시험 | Result / 결과 |
|---|---|
| 2312x1736 RAW10, colour / 컬러 | OK |
| 1920x1080 RAW10, colour stills / 컬러 정지 사진 | OK |
| 1280x720 RAW10, colour stills / 컬러 정지 사진 | OK |
| `--autofocus` at 2312x1736 / 2312x1736의 `--autofocus` | OK, lens position / 렌즈 위치 432 |
| 2312x1736 `rzcam-still` without a focus option on the focus overlay / 초점 오버레이에서 초점 옵션 없는 2312x1736 `rzcam-still` | OK, lens not held / 렌즈 위치는 고정하지 않음 |
| Tile coordinates (3 overlapping tiles) / 타일 좌표 | exact, error up to 0.03 px / 오차 최대 0.03 px |
| 9152x6944 tile capture / 타일 촬영 | 8 of 8 tiles, no camera-interface retries / 8장 모두, 재시도 0회 |
| Autofocus, then 8 tiles / 자동 초점 후 8장 | position 448 held for all tiles, twice / 두 번 모두 448 유지 |
| Connection drop during capture / 촬영 중 연결 끊김 | resumed twice, all file hashes OK, lens position 448. Joining is a separate result: one accepted, one refused / 두 번 이어받기 성공, 해시 모두 일치, 렌즈 위치 448. 합성은 별개로 한 번은 통과, 한 번은 거부 |
| README step 1 (kernel 5.10 `dtc`, GCC 9.3.0) / README 1번 | `BUILD=OK` 4, `OVERLAY_CHECK=PASS` 2; overlays byte for byte the ones we boot with / 오버레이는 부팅에 쓰는 파일과 바이트까지 같음 |

## Streaming / 연속으로 받기

About 10 s per row, nothing saved. Lost frames are counted from the frame times, because the sequence numbers do not show them.
줄마다 약 10초 동안 저장하지 않고 받았습니다. 순번에는 누락이 나타나지 않아 프레임 시각으로 셌습니다.

| Mode / 모드 | Set fps / 설정 | Real fps / 실제 | Lost frames / 누락 |
|---|---:|---:|---:|
| 1280x720 YUYV | 30 / 60 / 120 | 30.0 / 60.0 / 120.1 | 0% / 0% / 0% |
| 1920x1080 YUYV | 30 / 60 | 23.8–28.2 / 52.5–58.8 | **6.0–20.8% / 2.1–12.5%** (3 runs / 3회) |
| 2312x1736 YUYV | 20 / 27 | 17.0 / 23.0 | 15.0% / 14.9% |
| 2312x1736 YUYV | 30 | 23.9–29.3 | **2.3–20.4%** (3 runs / 3회) |
| 2312x1736 RAW10 | 30 | 30.0 | 0% |

- One run each unless noted. The share changes a lot from run to run with the same settings, so use the range, not one value. A lower
  frame rate did not remove the loss. The cause is not known.
  따로 적지 않은 줄은 한 번씩 잰 값입니다. 같은 설정에서도 실행마다 크게 달라지므로 한 값이 아니라 범위로 보세요. 속도를 낮춰도 누락은
  없어지지 않았습니다. 원인은 모릅니다.
- We also tried a longer AXI burst for the camera receiver (CRU register `AMnAXIATTR` 0x150 → 0x15f), 10 s per setting, two rounds:
  카메라 수신부(CRU)의 AXI 버스트를 늘려 보았습니다(`AMnAXIATTR` 레지스터 0x150 → 0x15f). 설정마다 10초씩 두 차례 쟀습니다.

  | Mode / 모드 | Round 1 / 1차: 0x150 → 0x15f | Round 2 / 2차: 0x150 → 0x15f |
  |---|---:|---:|
  | 1920x1080, 30 fps | 20.8% → 12.5% | 13.5% → 13.0% |
  | 1920x1080, 60 fps | 2.1% → 4.6% | 12.5% → 7.0% |
  | 2312x1736, 30 fps | 7.7% → 1.0% | 2.3% → 1.0% |

  No consistent improvement at 1080p. 2312x1736 was lower both times, but two rounds are too few to be sure. The FIFO overflow flag was
  never seen; it was read every 0.5 ms, so a short overflow can be missed. The change is not included.
  1080p에서는 일관된 개선이 없었습니다. 2312x1736은 두 번 모두 줄었지만 두 번으로는 단정할 수 없습니다. FIFO 넘침 표시는 한 번도 보이지
  않았으나 0.5 ms마다 읽어 짧은 것은 놓칠 수 있습니다. 이 변경은 넣지 않았습니다.
- Saving uncompressed frames to RAM reached only about 70 MB/s, so more frames were lost at every setting except 1280x720 at 30 fps.
  압축하지 않고 RAM에 저장하는 속도는 초당 약 70 MB였고, 1280x720 30fps를 뺀 모든 설정에서 누락이 더 늘었습니다.
- Hardware H.264 (GStreamer, 30 fps): 1280x720 correct (10 s). 1920x1080: the colours are shifted by 1024 bytes. **1920x1056: correct, all
  90 frames saved** (3 s).
  H.264 하드웨어 녹화(GStreamer, 30fps): 1280x720은 정상(10초), 1920x1080은 색이 1024바이트 밀림, **1920x1056은 정상이며 90장 모두 저장**(3초)입니다.
  - At every size measured, the shift equals width x height modulo 4096 (1080 lines: 1024, 1072: 2048, 1056 and 720: 0). The installed
    `vspmfilter` does not use the position inside the memory page; its exact source version is not known.
    밀린 양은 잰 크기 모두에서 폭 x 높이를 4096으로 나눈 나머지와 같습니다(1080줄: 1024, 1072줄: 2048, 1056줄과 720줄: 0). 설치된
    `vspmfilter`는 메모리 페이지 안의 위치를 쓰지 않으며, 정확한 소스 버전은 모릅니다.
  - Without DMA buffer sharing the colours at 1920x1080 are correct, but only at about 18 fps.
    DMA 버퍼 공유를 끄면 1920x1080의 색은 맞지만 약 18fps입니다.
  - A 1056-line video looks 2.2% flattened unless the MP4 pixel aspect ratio is set to 44:45.
    1056줄 영상은 MP4 화소 비율을 44:45로 표시하지 않으면 세로가 2.2% 눌려 보입니다.
- The video test tool is not included. / 동영상 시험 도구는 넣지 않았습니다.

## The six 9152x6944 captures / 9152x6944 촬영 6회

| Capture / 촬영 | Seam check / 이음새 검사 | Picture / 결과 |
|---|---|---|
| A | no failure, 11 of 16 seams unverified / 불합격 없음, 16곳 중 11곳 미검증 | joined by coordinates / 좌표 기준 합성 |
| B | no failure, 11 of 16 seams unverified / 불합격 없음, 16곳 중 11곳 미검증 | joined by coordinates / 좌표 기준 합성 |
| C | failed / 불합격 | corrected (shift, rotation, scale): worst seam 2.14 → 0.14 px / 보정 합성 |
| D | failed / 불합격 | refused: position of one tile not measurable / 거부: 타일 하나의 위치를 잴 수 없음 |
| E | failed / 불합격 | refused: too little evidence, content differs / 거부: 근거 부족, 내용이 다름 |
| F | failed / 불합격 | refused: remaining error too large / 거부: 남은 오차가 큼 |

A seventh capture stopped partway when the connection was lost and gave no picture.
일곱 번째 촬영은 연결이 끊겨 중간에 멈췄고 사진이 없습니다.

In C, one seam rests on a single measured block in one direction and one seam has no vertical evidence. The physical cause of
the drift, rotation and scale change is not known.
C도 이음새 하나는 한 방향의 근거가 한 구간뿐이고, 다른 하나는 세로 근거가 없습니다. 밀림, 회전, 배율 변화의 물리적 원인은 모릅니다.

## Simulated correction / 보정 모의 시험

1,150 cases made from scene C: 3 were accepted although a small dim object had moved (true error 0.65 to 3.69 px). In dark areas
without texture an error of up to 4.9 px was not reported. These rates do not carry over to other scenes.
C 장면으로 만든 1,150회 중 3회는 작고 흐린 물체가 움직였는데도 통과했습니다. 무늬 없는 어두운 곳은 최대 4.9 px 오차도 표시되지 않았습니다.

## Not confirmed on the board / 보드 미확인

- `--autofocus` at 1920x1080 and 1280x720 / 1920x1080, 1280x720의 `--autofocus`
- `--rmmod` in `rzcam-raw`, `rzcam-fulltest` and `uninstall.sh`, or on the focus overlay / `rzcam-raw`, `rzcam-fulltest`, `uninstall.sh`의 `--rmmod`, 초점 오버레이에서의 `--rmmod`
- 1920x1056 H.264 longer than 3 s, any recording longer than 10 s / 3초보다 긴 1920x1056 H.264, 10초보다 긴 모든 녹화
- recovery through U-Boot and from a damaged eMMC / U-Boot 복구, eMMC 손상 복구
- README steps 6 and 8 from this folder. The self-built `build-tiles` and `build-L0` were never loaded.
  이 폴더로 하는 README 6번과 8번. 직접 빌드한 `build-tiles`와 `build-L0`은 올린 적이 없습니다.

## README steps run on the board / 보드에서 실행한 README 단계

- Steps 1, 2 and 5: on a board that already used the focus overlay. The photo used the self-built `build-base` and `build-vcm`.
  1, 2, 5번: 이미 초점 오버레이를 쓰는 보드에서 실행했습니다. 사진에는 직접 빌드한 `build-base`와 `build-vcm`을 썼습니다.
- Steps 3, 4 and 7: started from a `uEnv.txt` without a camera overlay, one reboot per overlay. Both booted and took a photo.
  With the overlay files missing from `/tmp`, step 4 printed `UENV=STOP` and left `uEnv.txt` unchanged. The overlay files were
  copies of the installed ones, which are byte-identical to the output of step 1. The photos used an earlier installed `rzcam`
  whose executable code is the same except for status text.
  3, 4, 7번: 카메라 오버레이가 없는 `uEnv.txt`에서 시작해 오버레이마다 한 번 재부팅했고, 둘 다 부팅과 촬영에 성공했습니다.
  `/tmp`에 오버레이 파일이 없으면 4번이 `UENV=STOP`을 출력하고 `uEnv.txt`를 바꾸지 않았습니다. 오버레이 파일은 설치된 파일의
  복사본이며 1번의 결과와 바이트까지 같습니다. 사진은 상태 문구 외에 실행 코드가 같은, 먼저 설치된 `rzcam`으로 찍었습니다.

The normal-resolution driver has a later change (10 ms wait when power is switched off) that was never built or run. It is not included.
일반 해상도 드라이버에는 전원을 끌 때 10 ms를 기다리는 후속 수정이 있지만, 빌드하거나 실행한 적이 없어 넣지 않았습니다.

## Offline / 오프라인

`python tools/run_offline_tests.py`: see README. Synthetic modules and images; real-photograph parts are skipped.
합성 모듈과 이미지로 돕니다. 실제 촬영 자료가 필요한 부분은 건너뜁니다.
