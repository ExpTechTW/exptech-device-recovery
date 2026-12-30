#!/usr/bin/env python3
"""
Firmware 檢查與壓縮工具
1. 檢查 firmware.bin 內容是否與資料夾型號一致
2. 壓縮 .bin 為 .bin.zst（已存在則跳過）
3. 把 SHA-256 與 App 的 ELF SHA-256 寫進 firmware.json（燒錄工具用來驗檔）
4. 把所有資料夾的 ELF SHA-256 寫進 firmware/known.json（燒錄工具用來認裝置上的舊版本）
"""

import os
import sys
import glob
import hashlib
import json

try:
    import zstandard as zstd
except ImportError:
    print("Please install zstandard: pip install zstandard")
    sys.exit(1)

FIRMWARE_DIR = 'firmware'
FIRMWARE_JSON = 'firmware.json'
KNOWN_JSON = 'firmware/known.json'
COMPRESSION_LEVEL = 22

# firmware.bin 檢查規則
RULES = {
    'es-pro': {
        'must_contain': [b'ES-Pro'],
        'must_not_contain': [b'ES-Net'],
    },
    'es-net': {
        'must_contain': [b'ES-Net'],
        'must_not_contain': [b'ES-Pro'],
    },
}


def get_version_from_path(bin_path):
    """從路徑提取版本號 (資料夾名)，如 firmware/es/es-pro/26w09a/firmware.bin -> 26w09a"""
    parts = bin_path.replace('\\', '/').split('/')
    # firmware.bin 的上一層資料夾即為版本號
    idx = len(parts) - 2
    return parts[idx] if idx >= 0 else None


def check_firmware(firmware_path, model):
    """檢查 firmware.bin 內容是否符合型號規則與版本號"""
    rule = RULES.get(model)
    if rule is None:
        return True, []

    with open(firmware_path, 'rb') as f:
        data = f.read()

    # 跳過 ESP-IDF app header (esp_app_desc_t)
    # 前 0x20 是 image header，接著 256 bytes 是 app_desc（含 project name = 資料夾名）
    # 資料夾名 "ES-Net" 會被嵌入 header，導致誤判，所以只檢查 0x120 之後的內容
    data = data[0x120:]

    errors = []
    for pattern in rule['must_contain']:
        if pattern not in data:
            errors.append(f"missing '{pattern.decode()}'")
    for pattern in rule['must_not_contain']:
        if pattern in data:
            errors.append(f"should not contain '{pattern.decode()}'")

    # 驗證版本號是否存在於 firmware 內容中
    version = get_version_from_path(firmware_path)
    if version and version.encode() not in data:
        errors.append(f"version mismatch: '{version}' not found in firmware")

    return len(errors) == 0, errors


def compress_file(input_path, output_path, level=COMPRESSION_LEVEL):
    """壓縮單一檔案"""
    cctx = zstd.ZstdCompressor(level=level)

    with open(input_path, 'rb') as f_in:
        data = f_in.read()

    compressed = cctx.compress(data)

    with open(output_path, 'wb') as f_out:
        f_out.write(compressed)

    return len(data), len(compressed)


def get_model_from_path(bin_path):
    """從路徑提取型號 (es-pro / es-net)"""
    parts = bin_path.replace('\\', '/').split('/')
    for model in RULES:
        if model in parts:
            return model
    return None


def check_consistency():
    """檢查 firmware.json 與實際資料夾/firmware.bin 的一致性"""
    with open(FIRMWARE_JSON, 'r', encoding='utf-8') as f:
        data = json.load(f)

    errors = []

    # 從 firmware.json 收集所有已登錄的版本路徑
    json_entries = set()
    for product in data.get('product', []):
        path = product['path']
        for ver in product.get('versions', []):
            version_path = os.path.join(path, ver['version'])
            json_entries.add(version_path)

    # 檢查 firmware.json 有記錄，但資料夾或 firmware.bin 不存在
    for entry in sorted(json_entries):
        firmware_bin = os.path.join(entry, 'firmware.bin')
        if not os.path.isdir(entry):
            errors.append(f"firmware.json 有記錄但資料夾不存在: {entry}")
        elif not os.path.isfile(firmware_bin):
            errors.append(f"firmware.json 有記錄但 firmware.bin 不存在: {firmware_bin}")

    # firmware.json 只列要給人燒的版本，舊資料夾可以不在上面；但比清單還新的資料夾一定是忘了加
    for product in data.get('product', []):
        path = product['path']
        if not os.path.isdir(path):
            continue
        newest = max((ver['version'] for ver in product.get('versions', [])), default='')
        for version_dir in sorted(os.listdir(path)):
            version_path = os.path.join(path, version_dir)
            if not os.path.isdir(version_path):
                continue
            firmware_bin = os.path.join(version_path, 'firmware.bin')
            if os.path.isfile(firmware_bin) and version_dir > newest:
                errors.append(f"比 firmware.json 的版本新，但沒有記錄: {version_path}")

    return errors


def read_elf(content):
    """App 的 ELF SHA-256（esp_app_desc_t.app_elf_sha256）"""
    return content[0x20 + 144:0x20 + 176].hex()


def update_known(products):
    """列出每個型號所有版本的 ELF SHA-256，有變才寫檔"""
    known = {}
    for product in products:
        versions = known[product['model']] = {}
        for path in sorted(glob.glob(os.path.join(product['path'], '*', 'firmware.bin'))):
            with open(path, 'rb') as f:
                versions[get_version_from_path(path)] = read_elf(f.read(0x120))
    text = json.dumps(known, indent=2, ensure_ascii=False) + '\n'
    if os.path.isfile(KNOWN_JSON):
        with open(KNOWN_JSON, 'r', encoding='utf-8') as f:
            if f.read() == text:
                return False
    with open(KNOWN_JSON, 'w', encoding='utf-8') as f:
        f.write(text)
    return True


def update_hashes():
    """補上 firmware.json 每個版本的雜湊，有變才寫檔。回傳改了幾個版本"""
    with open(FIRMWARE_JSON, 'r', encoding='utf-8') as f:
        data = json.load(f)
    changed = 0
    for product in data.get('product', []):
        for ver in product.get('versions', []):
            folder = os.path.join(product['path'], ver['version'])
            sha256, elf = {}, ''
            for name in ('bootloader', 'partitions', 'firmware'):
                with open(os.path.join(folder, name + '.bin'), 'rb') as f:
                    content = f.read()
                sha256[name] = hashlib.sha256(content).hexdigest()
                if name == 'firmware':
                    elf = read_elf(content)
            if ver.get('sha256') != sha256 or ver.get('elf') != elf:
                ver['elf'], ver['sha256'] = elf, sha256
                changed += 1
    if changed:
        with open(FIRMWARE_JSON, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    return changed


def main():
    # 一致性檢查
    consistency_errors = check_consistency()
    if consistency_errors:
        print("Consistency errors:")
        for e in consistency_errors:
            print(f"  ERROR  {e}")
        print()
        sys.exit(1)

    bin_files = glob.glob(f'{FIRMWARE_DIR}/**/*.bin', recursive=True)

    if not bin_files:
        print(f"No .bin files found in {FIRMWARE_DIR}/")
        return

    total_original = 0
    total_compressed = 0
    skipped = 0
    compressed_count = 0
    errors_found = False

    for bin_file in sorted(bin_files):
        zst_file = bin_file + '.zst'
        filename = os.path.basename(bin_file)
        model = get_model_from_path(bin_file)

        # 檢查 firmware.bin 內容
        if filename == 'firmware.bin' and model:
            ok, errs = check_firmware(bin_file, model)
            if not ok:
                print(f"  ERROR  {bin_file}")
                for e in errs:
                    print(f"         {e}")
                errors_found = True
                continue

        # 已壓縮則跳過
        if os.path.isfile(zst_file):
            skipped += 1
            continue

        original_size, compressed_size = compress_file(bin_file, zst_file)
        ratio = (1 - compressed_size / original_size) * 100 if original_size > 0 else 0

        total_original += original_size
        total_compressed += compressed_size
        compressed_count += 1

        print(f"  OK     {bin_file}  {original_size:,} -> {compressed_size:,} ({ratio:.1f}%)")

    # 總結
    print()
    if errors_found:
        print("Some firmware files failed validation, not compressed.")
        sys.exit(1)

    with open(FIRMWARE_JSON, 'r', encoding='utf-8') as f:
        if update_known(json.load(f).get('product', [])):
            print(f"Updated {KNOWN_JSON}.")

    hashed = update_hashes()
    if hashed:
        print(f"Updated hashes of {hashed} versions in {FIRMWARE_JSON}.")

    if compressed_count == 0 and skipped > 0:
        print(f"All {skipped} files already compressed, nothing to do.")
    elif compressed_count > 0:
        print(f"Compressed {compressed_count} files, skipped {skipped}.")
        if total_original > 0:
            total_ratio = (1 - total_compressed / total_original) * 100
            print(f"Total: {total_original:,} -> {total_compressed:,} bytes ({total_ratio:.1f}%)")


if __name__ == '__main__':
    main()
