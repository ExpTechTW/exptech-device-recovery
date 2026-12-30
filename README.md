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

## 更新工具

1.9.0 起，打開程式時會自動檢查，有新版就下載、換掉自己再重開，不用操作。按 `Esc` 可以這次先不更新。

- 只在等待裝置時更新，不會打斷燒錄。還有別的視窗開著時先不更新。
- 新版會先比對 SHA-256 並試跑一次，通過才換；失敗就繼續用原本的版本，下次打開再試。
- 沒有網路，或沒有權限寫入工具所在的資料夾時，照常使用目前的版本。
- 命令列的 `flash`、`probe` 不會自動更新，要更新請跑 `exptech-device-recovery update`。

1.3.0 以前的版本不會自己更新，要手動下載一次。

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
exptech-device-recovery flash --fw 26w52a  # 指定版本；latest 是最新版
exptech-device-recovery flash --dry-run    # 只檢查，不寫入
exptech-device-recovery list               # 列出版本
exptech-device-recovery update             # 把工具更新到最新版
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

把 `bootloader.bin`、`partitions.bin`、`firmware.bin` 放進 `firmware/es/<型號>/<版本>/`，把 `firmware.json` 裡該型號的版本換成新的，然後跑：

```bash
python check.py
```

它會檢查型號、壓縮檔案，並更新兩份清單：

- `firmware.json`：可以燒的版本，只留最新的一版；SHA-256 用來驗檔。
- `firmware/known.json`：`firmware/` 裡所有版本的識別碼，用來認出裝置上裝的是哪個型號、哪一版。舊資料夾要留著，刪掉就認不出那個版本，也擋不住燒錯型號。

## 發布新版工具

1. 改 `recovery/__init__.py` 的 `VERSION`，合進 main。
2. 推同名的 tag：`git tag -a 2.1.0 -m "2.1.0" && git push origin 2.1.0`

CI 會測試、打包三個平台並發布成 Latest，另外附上 `update.json`（版本與每個檔案的 SHA-256），使用者的工具靠它看到新版。tag 和 `VERSION` 不一樣時 CI 會擋下來。

發布後 `verify-update` 會在三個平台打開上一版，確認它真的更新成新版。這一步失敗代表使用者也會更新失敗。

GitHub 沒有 macOS 機器可用時，`retry.yml` 會自動重跑排不到機器的工作，最多到第 6 次。

## 從原始碼打包

```bash
# macOS / Linux
./build.sh

# Windows
build.bat
```

輸出位置：`dist/exptech-device-recovery`
