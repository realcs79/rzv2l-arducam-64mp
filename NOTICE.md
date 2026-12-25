# Origin and copyright / 원본 출처와 저작권

<!-- SPDX-License-Identifier: GPL-2.0-only -->

Everything here is under GPL-2.0. The full text is in `LICENSE`. / 모든 파일은 GPL-2.0입니다. 전문은 `LICENSE`에 있습니다.

| File / 파일 | Origin / 출처 | Copyright / 저작권 |
|---|---|---|
| `drivers/media/i2c/arducam_64mp.c` | `raspberrypi/linux` commit `14b35093ca68bf2c81bbc90aace5007142b40b40`, `drivers/media/i2c/arducam_64mp.c` (SHA256 `e3749cae…`), changed for Linux 5.10 / 5.10용으로 수정 | (C) 2021 Arducam Technology co., Ltd.; based on the Sony IMX477 driver, (C) 2020 Raspberry Pi (Trading) Ltd |
| `fullres/trial-L0/arducam_64mp.c`, `fullres/trial-tiles/arducam_64mp.c` | made from the file above / 위 파일에서 만듦 | same / 같음 |
| `drivers/media/i2c/dw9807-vcm.c` | Linux 5.10 `drivers/media/i2c/dw9807-vcm.c` (blob `438a44b76da8…`), DW9817 values from `raspberrypi/linux` `rpi-6.1.y` / DW9817 값은 `rpi-6.1.y` | (C) 2018 Intel Corporation |
| `dt-oneshot/overlay/*.dts`, `af/overlay/*.dts` | written for this board; node layout follows the Raspberry Pi `arducam-64mp` overlay / 이 보드용으로 작성, 노드 구성은 Raspberry Pi 오버레이를 따름 | (C) 2026 realcs79 |
| everything else / 나머지 | this project / 이 프로젝트 | (C) 2026 realcs79 |

The four driver files above were changed by realcs79 in December 2026. The driver files themselves carry only the original notices;
their changes are described here and in `patches/`.
위 드라이버 파일 4개는 2026년 12월에 realcs79가 고쳤습니다. 드라이버 파일에는 원본 표시만 있고, 바뀐 내용은 여기와 `patches/`에 있습니다.

## Patches / 패치

- `patches/0001-…`: original Raspberry Pi driver → normal-resolution driver / 원본 → 일반 해상도 드라이버
- `patches/0002-…`: normal-resolution driver → tile driver / 일반 해상도 → 타일 드라이버
- There is **no patch for `dw9807-vcm.c`**: the original file was not available offline when this folder was made.
  Compare it with blob `438a44b76da80f1155fe7c4ec45f43e883e5fde1` of the Linux 5.10 tree.
  `dw9807-vcm.c`의 원본 대비 패치는 없습니다. 이 폴더를 만들 때 원본 파일이 PC에 없었습니다.

The comments at the top of the driver files ("review-only", "not validated") are older than the board tests. They are kept
so that the sources stay byte-identical to the modules that ran on the board.
드라이버 앞부분의 "review-only", "not validated" 주석은 보드 시험 전에 쓴 것입니다. 보드에서 실행한 모듈의 소스와
바이트까지 같게 두려고 남겼습니다.

The author address in `MODULE_AUTHOR` belongs to the original driver and is part of its attribution.
`MODULE_AUTHOR`의 메일 주소는 원 저작자 표시입니다.

Product names belong to their owners. / 제품 이름은 각 소유자의 것입니다.
