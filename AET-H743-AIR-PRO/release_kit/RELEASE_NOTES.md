# ArduRover V4.7.3 for AET-H743-AIR-PRO (Bidirectional DShot / BDShot600)

基于官方 **ArduPilot `Rover-4.7.3`** 构建的 **AeroEggTech AET-H743-AIR-PRO** 专用 ArduRover 固件，新增 **PWM1–PWM10 全通道双向 DShot（BDShot600）** 与电机定时器独占 DMA 配置，并包含专用 Bootloader（官方 Board ID `2508`）。

## 上游溯源与许可 / Upstream Provenance & License

- **License**: GNU General Public License v3.0 (**GPLv3**, 遵循 ArduPilot 上游许可)
- **Upstream Baseline**: [ArduPilot/ardupilot](https://github.com/ArduPilot/ardupilot) tag `Rover-4.7.3` (`d9c5097c3d8333435712ffed86bca8ce00c4bb46`)
- **Official Board ID**: `AP_HW_AET-H743-AIR-PRO = 2508`, backported from [ArduPilot/ardupilot#35137](https://github.com/ArduPilot/ardupilot/pull/35137) (`8d93a58fdb`)
- **Vendor Base Hardware Definition**: Imported from [MOS550/ardupilot@5290e85f](https://github.com/MOS550/ardupilot/commit/5290e85f3241801bc7218eb1ebf8e72deae4fd27) and cross-verified against official AeroEggTech `AET-H743-Air-pro` Rover 4.7.1 ROMFS `hwdef.dat`
- **Release Commit**: `6266d39db5` (branch `aet-h743-air-pro-bdshot-4.7.3`, tag `Rover-4.7.3-AET-H743-AIR-PRO-bdshot-v1`)

## 主要变更 / Changes Over Vendor Base `hwdef`

1. **启用双向 DShot（`HAL_WITH_BIDIR_DSHOT`）**：在 `TIM8`（OUT1=`PC6/CH1`、OUT3=`PC8/CH3`）、`TIM4`（OUT4=`PD12/CH1`、OUT6=`PD14/CH3`）、`TIM5`（OUT7=`PA0/CH1`、OUT9=`PA2/CH3`）配置成对 `BIDIR` 输入捕获 DMA，覆盖全部 10 路电机输出（OUT1–OUT10）。
2. **电机定时器独占 DMA（零锁共享 UP/IC 路径）**：`DMA_NOSHARE SPI1* SPI4* TIM8* TIM4* TIM5*`
   - `TIM8`（OUT1/2/3）→ 独占 `DMA2_STREAM2`
   - `TIM4`（OUT4/5/6）→ 独占 `DMA2_STREAM3`
   - `TIM5`（OUT7/8/9/10）→ 独占 `DMA2_STREAM4`
   - `SPI1`（ICM-45686）与 `SPI4`（BMI270）→ 独占 `DMA1_STREAM0..3`
3. **修复与清理**：
   - 修复 `HAL_BATT2_CURR_PIN`：`34` → `9`（`PB0` 实际映射 `ADC1_INP9`）
   - 移除 `defaults.parm` 中的 `ARMING_SKIPCHK 4`，保留外置罗盘解锁安全检查
   - 附带专用 Bootloader（`Tools/bootloaders/AET-H743-AIR-PRO_bl.{bin,hex}`，Board ID `2508`）

## 附件说明 / Release Assets

| 文件 | 用途 | 适用场景 |
|---|---|---|
| `ardurover_with_bl.hex` | 含 `2508` Bootloader + ArduRover 4.7.3 全量镜像 | **首次刷写推荐**（按住 `BOOT` 键进入 DFU，使用 STM32CubeProgrammer 烧录） |
| `ardurover.apj` | 地面站升级包（`board_id = 2508`） | 飞控已具备 `2508` Bootloader 后，在 Mission Planner / QGC 直接升级 |
| `ardurover.bin` | 原始应用程序镜像（`0x08020000`） | 校验或自定义烧录 |
| `AET-H743-AIR-PRO_bl.bin` / `.hex` | 独立 Bootloader（`0x08000000`，ID `2508`） | 仅更新 Bootloader |
| `SHA256SUMS.txt` | 产物校验文件 | 下载完整性验证 |

> **首次升级重要提示**：原厂下载站早期 4.6.3 / 4.7.1 固件内嵌的是 `AET-H743-Basic`（Board ID `2024`）Bootloader。若板卡当前为旧 Bootloader，直接用 Mission Planner 刷 `ardurover.apj`（`2508`）会报 Board ID 不匹配；请先备份参数，使用 DFU 烧录 `ardurover_with_bl.hex` 完成 Bootloader 升级，之后即可正常用 `.apj` 升级。

## ArduRover 双向 DShot600 参数参考（以 OUT1 + OUT3 双推 USV 为例）

> 注意：ArduRover 中 `MOT_PWM_TYPE = 7` 对应 **DShot600**（`6` 为 DShot300，`5` 为 DShot150），与 ArduCopter 枚举值不同。

- `MOT_PWM_TYPE = 7`（DShot600；若线缆较长或有丢包可改 `6` 即 DShot300）
- `SERVO_BLH_AUTO = 1`
- `SERVO_BLH_MASK = 5`（OUT1 + OUT3；确保未用的同组 `SERVO2_FUNCTION = 0`）
- `SERVO_BLH_BDMASK = 5`（OUT1 + OUT3 启用双向 DShot eRPM 遥测）
- `SERVO_BLH_3DMASK = 5`（若电调工作在双向正反转 3D 模式）
- `SERVO_BLH_POLES`：按电机实际磁极数设置（常见 `14` 或 `12`）
- `SERVO_DSHOT_ESC`：`1`（BLHeli32 / AM32）或 `2`（BLHeli_S / Bluejay）

修改后**重启飞控**，拆桨测试并通过 `ESC_TELEMETRY_1_TO_4` 检查转速与错误计数。

## 从源码复现编译 / Build From Source

```bash
git clone --branch Rover-4.7.3-AET-H743-AIR-PRO-bdshot-v1 --recursive \
  https://github.com/Trevor234/ardupilot.git
cd ardupilot
# 需要 gcc-arm-none-eabi 10-2020-q4-major (10.2.1)
./waf configure --board AET-H743-AIR-PRO
./waf rover
# 产物位于 build/AET-H743-AIR-PRO/bin/{ardurover.apj,ardurover_with_bl.hex,ardurover.bin}
```

## SHA-256 校验和

```text
b39cd11ccc04848ad936bc8f3540b643b6ba01a5793d3af1e384013bd32f6bb3  ardurover_with_bl.hex
c6a9d708ebd95e43c0db3cd1594e695eb48708d06fac4922cd0e46f0be7dd0f5  ardurover.apj
222f0525d2f29d187b6487d43e20d36402581a617749806ce15515a9c5ef2b7e  ardurover.bin
436a0e1c37d1d50be8007f3f06a3750a35fb6474d75cd872554d5fe2e19b9f25  AET-H743-AIR-PRO_bl.bin
2cb2e8009a88a031f8aa83bad6d8c89c1ee059064bf4ca3e41f087e8043ac9e0  AET-H743-AIR-PRO_bl.hex
```
