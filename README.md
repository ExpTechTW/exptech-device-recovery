# ExpTech Device Recovery

ExpTech 地震儀（ES-Pro、ES-Net）韌體燒錄工具

## 下載

從 [Releases](https://github.com/ExpTechTW/exptech-device-recovery/releases) 頁面下載對應平台的可執行檔：

| 平台 | 檔案 |
|------|------|
| Windows | `exptech-device-recovery-windows.exe` |
| macOS | `exptech-device-recovery-macos` |
| Linux | `exptech-device-recovery-linux` |

## 使用方式

### Windows

直接雙擊執行 `exptech-device-recovery-windows.exe`

### macOS

首次執行需要移除安全隔離屬性：

```bash
xattr -d com.apple.quarantine ./exptech-device-recovery-macos
chmod +x ./exptech-device-recovery-macos
./exptech-device-recovery-macos
```

### Linux

```bash
chmod +x ./exptech-device-recovery-linux
./exptech-device-recovery-linux
```

## 怎麼用

用 USB 線把地震儀接上電腦，打開程式就會自動開始：

1. **連接**：自動找到裝置。
2. **識別**：自動認出型號（ES-Pro／ES-Net）、硬體版本、目前的韌體，不用自己選。
3. **選版本**：預設停在建議的版本。
4. **檢查**：型號不符、檔案損毀、放不下都會擋下來；降版這類要注意的事會先問。
5. **燒錄**：寫到備用的系統槽，完成才切換。中途斷電或拔線，裝置照舊用原本的系統開機。
6. **完成**：等裝置重開，確認它真的跑起來、型號與版本都對。開不起來會自動切回原本的系統。

Wi-Fi、金鑰、校正值都會保留。按 Enter 或直接換線，就可以燒下一台。

其他功能：燒錄本機檔案、切換系統槽、備份／還原設定、清除設定、整顆清除。

### 型號怎麼認的

ESP32 在下載模式時，直接從 USB 讀版本電阻、問 I2C 上有沒有 OLED。不寫 flash，也不需要板子上有韌體，所以空白板和變磚的板子也認得。

| 版本電阻（GPIO32） | OLED | 型號 |
|---|---|---|
| 有（HW3.x） | 有 | ES-Pro |
| 有（HW3.x） | 沒有 | ES-Net |
| 沒有 | 有（HW2.0） | ES-Pro |
| 沒有 | 沒有（HW1.0） | ES-Net |

OLED 故障的 ES-Pro 看起來會像 ES-Net。這時如果裡面裝的是 ES-Pro 韌體，程式會發現對不上，請使用者指定型號。

## 命令列

產線或腳本用，不開介面：

```bash
exptech-device-recovery probe              # 只認裝置（--json 給程式讀）
exptech-device-recovery flash              # 燒最新的正式版
exptech-device-recovery flash --fw 26w49a  # 指定版本；latest 是最新版
exptech-device-recovery flash --dry-run    # 只檢查，不寫入
exptech-device-recovery list               # 列出版本
```

結束代碼：0 成功、1 失敗、2 檢查沒通過（沒有動到裝置）、3 寫好了但無法確認。

## 從原始碼執行

```bash
# 安裝依賴
pip install -r requirements.txt

# 執行
python main.py

# 用這個資料夾裡的韌體，不從 GitHub 下載
python main.py --catalog .

# 測試（不需要裝置）
pip install pytest
pytest
```

## 發布新韌體

把 `bootloader.bin`、`partitions.bin`、`firmware.bin` 放進 `firmware/es/<型號>/<版本>/`，在 `firmware.json` 加上版本，然後跑：

```bash
python check.py
```

它會檢查型號、壓縮檔案，並把 SHA-256 寫進 `firmware.json`（燒錄工具用來驗檔、認出裝置上裝的是哪一版）。

## 從原始碼打包

```bash
# macOS / Linux
./build.sh

# Windows
build.bat
```

輸出位置：`dist/exptech-device-recovery`
