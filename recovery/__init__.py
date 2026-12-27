"""ExpTech 裝置燒錄工具。"""

VERSION = '2.0.0'

# 型號代碼 → 顯示名稱。firmware.json 的 model 用代碼；顯示名稱也是韌體裡的字串
MODELS = {'es-pro': 'ES-Pro', 'es-net': 'ES-Net'}


def model_name(model):
    return MODELS.get(model, model or '未知')
