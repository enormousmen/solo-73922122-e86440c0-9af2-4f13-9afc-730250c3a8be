"""运行期配置，均可通过环境变量覆盖。"""
import os

# 持久化数据目录：内置源备份、交付文件、平台库都放在这里
DATA_DIR = os.environ.get("DATA_DIR", "/data")
SOURCE_DIR = os.path.join(DATA_DIR, "sources")
DELIVERY_DIR = os.path.join(DATA_DIR, "deliveries")
TMP_DIR = os.path.join(DATA_DIR, "tmp")
PLATFORM_DB = os.path.join(DATA_DIR, "platform.db")

# 生成时每批拷贝的行数，以及每批之间的停顿秒数（便于观察暂停/继续）
BATCH_SIZE = int(os.environ.get("BATCH_SIZE", "20"))
BATCH_DELAY = float(os.environ.get("BATCH_DELAY", "0.15"))

# 测试用：生成过程中主动失败，验证“失败不发布半成品”
# 取值：none / customers / numbers / verify
FAIL_POINT = os.environ.get("FAIL_POINT", "none")

for _d in (DATA_DIR, SOURCE_DIR, DELIVERY_DIR, TMP_DIR):
    os.makedirs(_d, exist_ok=True)
