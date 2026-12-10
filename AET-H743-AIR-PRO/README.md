# AET-H743-AIR-PRO ArduRover 4.7.3 固件（已启用双向 DShot）

## 1. 构建信息

- **固件版本**：`ArduRover V4.7.3 (6266d39d)`（基于官方稳定版标签 `Rover-4.7.3` `d9c5097c`，Fork 分支 `aet-h743-air-pro-bdshot-4.7.3`，Tag `Rover-4.7.3-AET-H743-AIR-PRO-bdshot-v1`）
- **板卡目标**：`AET-H743-AIR-PRO`
- **Board ID**：`2508`（`AP_HW_AET-H743-AIR-PRO`，对应 ArduPilot 已合并 PR #35137）
- **硬件定义来源**：
  - `MOS550/ardupilot` 历史提交 `5290e85f`（原已删除分支 `AET-H743-AIR-Por` 的最终重命名提交）
  - 与飞蛋科技官方下载中心 `ardurover_with_bl 4.7.1.hex` 中内嵌的 ROMFS `hwdef.dat` / `defaults.parm` 逐行核对一致
  - 硬件核对：STM32H743 @ **480 MHz**，主 IMU `ICM-45686`（SPI1，PA4 CS），副 IMU `BMI270`（SPI4，PE11 CS），气压计 `SPA06-003`（I2C2，SPL06/DPS310），OSD `AT7456E`（SPI2），板载 SD NAND `CSNP1GCR01-BOW`（SPI3）
- **工具链**：`arm-none-eabi-gcc 10.2.1`（`gcc-arm-none-eabi-10-2020-q4-major`）
- **Flash 占用**：`1,377,528 B`（剩余 `326,396 B`）

## 2. 双向 DShot（BDShot）与 DMA 修改说明

在原厂 `AET-H743-AIR-PRO/hwdef.dat` 基础上启用了全部 10 路电机输出（OUT1–OUT10）的双向 DShot 支持，并验证了 DMA 独占分配：

| 输出分组 | 定时器 | PWM 通道 / 引脚 | `BIDIR` 配置 | 独占 DMA Stream | 说明 |
|---|---|---|---|---|---|
| Group 1 | `TIM8` | OUT1=`PC6(CH1)`, OUT2=`PC7(CH2)`, OUT3=`PC8(CH3)` | **OUT1 (`CH1`)、OUT3 (`CH3`)** | `DMA2_STREAM2`（独占，非共享） | OUT1/OUT2 共享 CH1 IC，OUT3 独立 CH3 IC；UP 与 IC 同流零锁切换 |
| Group 2 | `TIM4` | OUT4=`PD12(CH1)`, OUT5=`PD13(CH2)`, OUT6=`PD14(CH3)` | OUT4 (`CH1`)、OUT6 (`CH3`) | `DMA2_STREAM3`（独占，非共享） | 覆盖 OUT4–OUT6 |
| Group 3 | `TIM5` | OUT7=`PA0(CH1)`, OUT8=`PA1(CH2)`, OUT9=`PA2(CH3)`, OUT10=`PA3(CH4)` | OUT7 (`CH1`)、OUT9 (`CH3`) | `DMA2_STREAM4`（独占，非共享） | 覆盖 OUT7–OUT10 |
| Group 4 | `TIM1` | OUT11=`PA8(CH1)`（WS2812 LED） | 否 | `DMA2_STREAM7`（共享池） | 默认 `SERVO11_FUNCTION=120` |

额外修正项：
- `DMA_NOSHARE SPI1* SPI4* TIM8* TIM4* TIM5*`：确保两路 IMU SPI 与 3 组电机定时器完全不与 UART/OSD/SD 争用 DMA。
- `HAL_BATT2_CURR_PIN` 由 `34` 修正为 `9`（`PB0` 实际为 `ADC1_INP9`，与 `hwdef.h` 的 `HAL_ANALOG_PINS` 及 `AET_H743_Air` 一致）。
- `defaults.parm` 保留 `SERVO11_FUNCTION 120` 与 `NTF_LED_TYPES 257`，未跳过罗盘解锁检查（保持外置 GPS/罗盘安全自检）。

## 3. 目录文件说明

- `ardurover_with_bl.hex`：**推荐首次烧录使用**。内含本板专用 `AET-H743-AIR-PRO`（Board ID `2508`）Bootloader（`0x08000000`）与 ArduRover 4.7.3 双向 DShot 固件（`0x08020000`）。
- `ardurover.apj`：Mission Planner / QGC 地面站升级固件（`board_id = 2508`）。
- `ardurover.bin`：原始应用程序二进制镜像。
- `AET-H743-AIR-PRO_bl.bin` / `AET-H743-AIR-PRO_bl.hex`：独立 Bootloader 镜像（`board_id = 2508`）。
- `hwdef/`：本次编译使用的 `hwdef.dat`、`hwdef-bl.dat`、`defaults.parm` 与生成的 `hwdef.h`。
- `SHA256SUMS.txt`：所有产物 SHA-256 校验值。

## 4. 刷写步骤（重要提醒）

> **注意**：实测飞蛋科技下载中心早期发布的 `AET-H743-Air-pro` 4.6.3 / 4.7.1 固件内嵌的是 `AET-H743-Basic`（Board ID `2024`）Bootloader。若你的飞控当前仍为旧 Bootloader，直接在 Mission Planner 刷 `ardurover.apj`（Board ID `2508`）会报 **Board ID 不匹配**。

1. **首次刷写（更新至官方 2508 Bootloader + 本固件）**：
   - 先备份飞控当前全部参数（`.param`）。
   - 按住飞控 `BOOT` 按钮插入 USB-C，进入 STM32 DFU 模式。
   - 使用 **STM32CubeProgrammer** 烧录 `ardurover_with_bl.hex`（地址自动识别为 `0x08000000`）。
   - 重新上电后，飞控即切换为官方 `AET-H743-AIR-PRO`（Board ID `2508`）Bootloader 并运行 `ArduRover V4.7.3`。
2. **后续升级**：
   - 升级完成后，今后可直接在 Mission Planner / QGC 中通过 USB 选择 `ardurover.apj` 更新固件。

## 5. ArduRover 双向 DShot600 参数配置参考（以 OUT1、OUT3 双推进器为例）

> **注意枚举值差异**：ArduRover 的 `MOT_PWM_TYPE` 与 ArduCopter 不同，Rover 中 **`7 = DShot600`**（`6` 是 DShot300，`5` 是 DShot150）。

修改以下参数后**重启飞控**生效（先拆桨或在水中/安全限流环境下测试）：

| 参数 | 推荐值 | 说明 |
|---|---|---|
| `MOT_PWM_TYPE` | `7` | DShot600（ArduRover 枚举：`5=DShot150, 6=DShot300, 7=DShot600`） |
| `SERVO_BLH_AUTO` | `1` | 自动启用电机通道的 BLHeli/AM32 直通与 DShot 支持 |
| `SERVO_BLH_MASK` | `5` | 通道掩码：OUT1 (bit0=1) + OUT3 (bit2=4) = `5`（若启用 OUT1–OUT3 全组则为 `7`） |
| `SERVO_BLH_BDMASK` | `5` | 双向 DShot 遥测掩码：OUT1 + OUT3 = `5`（注意：同一 Timer 组内所有已激活的 DShot 通道都必须包含在 `BDMASK` 内，确认 `SERVO2_FUNCTION = 0`） |
| `SERVO_BLH_3DMASK` | `5` | 若推进器电调需正反转（3D 双向模式，常见于差速 USV），设 OUT1 + OUT3 = `5`（须与电调 3D 设置匹配） |
| `SERVO_BLH_POLES` | 按实测电机磁极数（常见 `14` 或 `12`） | 用于将 eRPM 换算为真实 RPM |
| `SERVO_DSHOT_ESC` | `1`（BLHeli32/AM32）或 `2`（BLHeli_S/Bluejay） | 按实际电调固件类型选择 |
| `SERVO_DSHOT_RATE` | `1` 或 `2` | DShot 发送倍频（Rover 默认控制环 50 Hz，设为 `2` 或保持默认即可；如遥测有丢包可先试 DShot300 即 `MOT_PWM_TYPE=6`） |

上电后可通过 Mission Planner / MAVProxy 查看 `ESC_TELEMETRY_1_TO_4`（或日志 `ESC` 消息）确认 OUT1、OUT3 的实时转速（RPM）与错误率（ErrorCount）。
